"""The OAuth picker, local import result, vault, and browser authorization are separate gates."""
from __future__ import annotations

import json
import socket
import sys
import time
from threading import Event, Thread

import pytest
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication, QFileDialog

from desktop.smm_runtime.pipe_session import IpcHostOps, PipeSession
from desktop.smm_runtime.protocol import decode_body, decode_header, encode
from frontend.library_adapter import LibraryAdapter
from frontend.web_window import WebLibraryWindow
from services.cloud_backup.cloud_auth import AUTH, TOKEN, CloudError, CredentialVault, authorize, read_client
from services.cloud_backup.controller import Controller
from services.cloud_backup.session import open_drive
from tests.test_cloud_backup import make_mod, worlds  # pytest fixture
from tools.cover_visual_probe import evaluate, wait_until


def client_file(path, kind='installed', client='fixture'):
    path.write_text(json.dumps({kind: {
        'client_id': client + '.apps.googleusercontent.com',
        'client_secret': 'synthetic-placeholder',
        'auth_uri': AUTH,
        'token_uri': TOKEN,
    }}), encoding='utf-8')
    return path


def test_validation_preserves_encrypted_client_on_all_failures(worlds, tmp_path, monkeypatch):
    resources, _ = worlds
    vault = CredentialVault(resources.path('data/cloud-backup'))
    first = client_file(tmp_path / 'desktop.json')
    assert vault.set_client(first) is True
    original = vault.path.read_bytes()
    assert b'synthetic-placeholder' not in original

    assert vault.set_client(first) is False
    assert vault.path.read_bytes() == original
    broken = tmp_path / 'invalid.json'
    broken.write_text('{ invalid json', encoding='utf-8')
    for path, reason in [
        (client_file(tmp_path / 'web.json', 'web'), 'Web Application'),
        (broken, '不是有效的 JSON'),
        (tmp_path / 'missing.json', '已不存在'),
    ]:
        with pytest.raises(CloudError, match=reason):
            vault.set_client(path)
        assert vault.path.read_bytes() == original
    replacement = client_file(tmp_path / 'replacement.json', client='replacement')
    with monkeypatch.context() as patch:
        patch.setattr('services.cloud_backup.cloud_auth.open',
                      lambda *_: (_ for _ in ()).throw(PermissionError('synthetic')), raising=False)
        with pytest.raises(CloudError, match='文件读取权限'):
            read_client(first)
    with monkeypatch.context() as patch:
        patch.setattr('services.cloud_backup.cloud_auth.os.replace',
                      lambda *_: (_ for _ in ()).throw(PermissionError('synthetic')))
        with pytest.raises(CloudError, match='无法安全写入'):
            vault.set_client(replacement)
    assert vault.path.read_bytes() == original
    assert Controller(resources).state({})['client']


def test_reimport_same_client_retains_existing_authorization(worlds, tmp_path):
    source, _ = worlds
    path = client_file(tmp_path / 'same.json')
    vault = CredentialVault(source.path('data/cloud-backup'))
    vault.set_client(path)
    vault.update('authorization', {'fixture': True})
    saved = vault.path.read_bytes()
    assert vault.set_client(path) is False
    assert vault.path.read_bytes() == saved
    assert vault.load()['authorization'] == {'fixture': True}
    assert vault.set_client(client_file(tmp_path / 'another.json', client='another')) is True
    assert 'authorization' not in vault.load()


def test_local_import_without_google_dependencies(worlds, tmp_path, monkeypatch):
    source, _ = worlds
    path = client_file(tmp_path / 'desktop.json')
    monkeypatch.setitem(sys.modules, 'google_auth_oauthlib.flow', None)
    monkeypatch.setitem(sys.modules, 'google.auth.exceptions', None)
    controller = Controller(source, launch_browser=lambda _: pytest.fail('Import launched a browser'))
    result = []
    done = Event()
    def complete(**payload):
        result.append(payload)
        done.set()
    try:
        controller.start('client', {'path': str(path), 'complete': complete})
        assert done.wait(4)
        assert result[0]['result']['status'] == 'imported'
        assert controller.vault.load()['client']
        assert not controller.vault.load().get('authorization')
        with pytest.raises(CloudError, match='无法加载 Google 授权依赖'):
            authorize(controller.vault, controller.launch_browser)
        with pytest.raises(CloudError, match='无法加载 Google 授权依赖'):
            open_drive(controller.vault)
    finally:
        controller.stop()
        assert controller.idle(4)


def test_expired_import_does_not_replace_a_saved_client(worlds, tmp_path):
    source, _ = worlds
    controller = Controller(source)
    controller.vault.set_client(client_file(tmp_path / 'old.json'))
    original = controller.vault.path.read_bytes()
    result = []
    controller._import_client({
        'path': str(client_file(tmp_path / 'new.json', client='second')),
        'request_id': 'oauth-expired-test',
        'expires_at': time.monotonic() - 1,
        'complete': lambda **outcome: result.append(outcome),
    }, None)
    assert result[0]['code'] == 'import_expired'
    assert controller.vault.path.read_bytes() == original


def test_host_file_path_frame_roundtrip(tmp_path):
    picked = str(tmp_path / '桌面 OAuth 示例.json')
    ui_side, py_side = socket.socketpair()
    with ui_side, py_side, ui_side.makefile('rwb', buffering=0) as ui, py_side.makefile('rwb', buffering=0) as py:
        session = PipeSession(py, lambda _: None)
        session.start()
        host = IpcHostOps(session)
        results = []
        def exchange(result):
            def caller():
                try:
                    results.append(host.pick_open_file('Fixture', '*.json'))
                except RuntimeError:
                    results.append('host-error')
            worker = Thread(target=caller, daemon=True)
            worker.start()
            raw = decode_body(ui.read(decode_header(ui.read(4))))
            assert raw['cmd'] == 'dialog.file' and raw['params']['multiple'] is False
            ui.write(encode({'v': 1, 'type': 'host_res', 'id': raw['id'], 'result': result}))
            worker.join(4)
            assert not worker.is_alive()
        for reply in [
            {'cancelled': False, 'path': picked},
            {'cancelled': True, 'path': ''},
            {'cancelled': False, 'path': None},
            {'cancelled': True, 'error': 'fixture error'},
        ]:
            exchange(reply)
        assert results == [picked, '', 'host-error', 'host-error']
        ui_side.shutdown(socket.SHUT_RDWR)
        session.close()


def test_qt_picker_import_feedback_and_reload(worlds, tmp_path, monkeypatch):
    source, _ = worlds
    make_mod(source, 'Isolated asset', 'other', {'fixture.zip': b'data'})
    desktop = client_file(tmp_path / '客户端 fixture.json')
    web = client_file(tmp_path / 'web.json', 'web')
    app = QApplication.instance() or QApplication([])
    choices = iter([str(desktop), str(web), '', str(desktop)])
    monkeypatch.setattr(QFileDialog, 'getOpenFileName', staticmethod(lambda *_: (next(choices), '')))
    write_started, allow_write = Event(), Event()
    original = CredentialVault.save
    def wait_for_release(self, value):
        write_started.set()
        if not allow_write.wait(6):
            raise OSError('synthetic test storage timeout')
        return original(self, value)
    monkeypatch.setattr(CredentialVault, 'save', wait_for_release)
    window = WebLibraryWindow(LibraryAdapter(source.db, writable=True), resources=source)
    window.show()
    try:
        wait_until(window, "typeof S!=='undefined' && !!S.snapshot")
        evaluate(window, "$('cloud-nav').click()")
        wait_until(window, "cloudView.state?.connection==='disconnected'")
        evaluate(window, "$('cloud-link-actions').querySelector('details').open=true;$('cloud-import').click()")
        for _ in range(150):
            if write_started.is_set():
                break
            QTest.qWait(20)
        assert write_started.is_set()
        assert evaluate(window, "$('cloud-import').disabled && $('cloud-client-status').dataset.state==='pending'")
        assert not window.bridge.cloud.vault.path.is_file()
        evaluate(window, "$('cloud-import').click()")
        allow_write.set()
        wait_until(window, "$('cloud-client-status').dataset.state==='success' && !$('cloud-connect').hidden && !$('cloud-import').disabled")
        assert evaluate(window, "$('cloud-account').textContent.includes('尚未授权')")
        before = window.bridge.cloud.vault.path.read_bytes()
        evaluate(window, "$('cloud-import').click()")
        wait_until(window, "$('cloud-client-status').dataset.state==='error' && !$('cloud-import').disabled")
        assert evaluate(window, "$('cloud-client-status').textContent.includes('Web Application') && !$('cloud-connect').hidden")
        evaluate(window, "$('cloud-import').click()")
        wait_until(window, "!$('cloud-import').disabled && !$('cloud-client-status').textContent")
        evaluate(window, "$('cloud-import').click()")
        wait_until(window, "$('cloud-client-status').textContent.includes('已配置') && !$('cloud-import').disabled")
        assert window.bridge.cloud.vault.path.read_bytes() == before
        QTest.qWait(50)
    finally:
        allow_write.set()
        window.close()
        window.deleteLater()
        app.processEvents()
    state = Controller(source).state({})
    assert state['client'] and state['connection'] == 'disconnected'


def test_oauth_import_preempts_slow_scan(worlds, tmp_path, monkeypatch):
    source, _ = worlds
    import services.cloud_backup.controller as ctrl_mod

    scan_entered = Event()
    release_scan = Event()
    real_inventory = ctrl_mod.inventory

    def slow_inventory(db, library, *, app_id=None, selected=None, cancelled=lambda: False):
        scan_entered.set()
        for _ in range(200):
            if cancelled() or release_scan.is_set():
                from services.cloud_backup.cloud_auth import CloudCancelled
                if cancelled():
                    raise CloudCancelled('cancelled')
                break
            time.sleep(0.02)
        return real_inventory(db, library, app_id=app_id, selected=selected, cancelled=cancelled)

    monkeypatch.setattr(ctrl_mod, 'inventory', slow_inventory)
    controller = Controller(source)
    controller.start('scan')
    assert scan_entered.wait(2), 'scan did not start'

    done = Event()
    outcomes = []
    json_path = client_file(tmp_path / 'desktop.json', client='preempt-client')
    controller.start('client', {
        'path': str(json_path),
        'request_id': 'oauth-preempt-1',
        'expires_at': time.monotonic() + 5,
        'complete': lambda **kw: (outcomes.append(kw), done.set()),
    })
    try:
        assert done.wait(3), 'client import starved behind slow scan'
        assert outcomes and outcomes[0].get('result', {}).get('status') == 'imported'
        assert controller.state({})['client'] is True
    finally:
        release_scan.set()
        controller.stop()
        assert controller.idle(5)


