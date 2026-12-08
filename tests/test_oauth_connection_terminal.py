import sys
from threading import Event, RLock
from types import SimpleNamespace

import pytest

from desktop.smm_runtime.winpipe import PIPE_CLIENT_ACCESS, full_name
from frontend.cloud_backup import cloud_command
from services.cloud_backup.cloud_auth import CloudError
from services.cloud_backup.controller import Controller
from tests.test_cloud_backup import FakeDrive, worlds
from tests.test_oauth_json_import import client_file


def test_windows_pipe_client_does_not_request_create_instance():
    path = "\\\\.\\pipe\\smm-oauth-fixture"
    assert full_name("smm-oauth-fixture") == path
    assert full_name(path) == path
    assert PIPE_CLIENT_ACCESS & 0x4 == 0


def test_connection_has_correlated_cancellation_and_one_terminal():
    work = []
    bridge = SimpleNamespace(_lock=RLock(), _oauth_import=None, _oauth_cancel=None,
                             cloud=SimpleNamespace(start=lambda action, args: work.append((action, args))))
    first, other = [], []
    args = {'action': 'connect'}
    cloud_command(bridge, args, lambda **event: first.append(event), request_id='oauth-first')
    cloud_command(bridge, args, lambda **event: other.append(event), request_id='oauth-second')
    assert len(work) == 1 and other[0]['code'] == 'import_busy'
    operation = work[0][1]
    assert cloud_command(bridge, {'action': 'cancel-connect', 'oauth_id': 'stale'}, None) == {'cancel_requested': False}
    assert not operation['cancel'].is_set()
    assert cloud_command(bridge, {'action': 'cancel-connect', 'oauth_id': 'oauth-first'}, None) == {'cancel_requested': True}
    assert operation['cancel'].is_set()
    operation['complete'](result={'status': 'cancelled'})
    operation['complete'](error='late error')
    assert first == [{'result': {'status': 'cancelled'}}]
    assert bridge._oauth_import is None


@pytest.mark.parametrize('discover_fails', [False, True])
def test_connection_reports_success_only_after_drive_discovery(worlds, tmp_path, monkeypatch, discover_fails):
    source, _ = worlds
    controller = Controller(source, launch_browser=lambda _: pytest.fail('Resume opened a browser'))
    controller.vault.set_client(client_file(tmp_path / 'desktop.json'))
    controller.vault.update('authorization', {'fixture': True})
    drive = FakeDrive()
    if discover_fails:
        def failed_discovery():
            raise CloudError('Drive 目录读取失败')
        monkeypatch.setattr(drive, 'root', failed_discovery)
    monkeypatch.setattr('services.cloud_backup.controller.open_drive', lambda *_, **__: drive)
    outcomes, phases = [], []
    repository = controller._connect_request('connect', {
        'request_id': 'oauth-connect-fixture',
        'cancel': Event(),
        'complete': lambda **outcome: outcomes.append(outcome),
        'progress': phases.append,
    }, None)
    assert phases[:2] == ['connect-request-started', 'drive-identity-verified']
    assert controller.vault.load()['authorization'] == {'fixture': True}
    if discover_fails:
        assert repository is None and controller.connection == 'disconnected'
        assert outcomes == [{'error': 'Drive 目录读取失败', 'code': 'connect_failed'}]
        assert 'drive-api-verified' not in phases
    else:
        assert repository is not None and controller.connection == 'connected'
        assert phases[-1] == 'drive-api-verified'
        assert outcomes == [{'result': {'status': 'connected', 'connection': 'connected', 'user': ''}}]


def test_missing_sdk_finishes_and_keeps_the_saved_client(worlds, tmp_path, monkeypatch):
    source, _ = worlds
    controller = Controller(source)
    controller.vault.set_client(client_file(tmp_path / 'desktop.json'))
    original = controller.vault.path.read_bytes()
    monkeypatch.setitem(sys.modules, 'google_auth_oauthlib.flow', None)
    results = []
    assert controller._connect_request('connect', {
        'request_id': 'oauth-missing-sdk',
        'cancel': Event(),
        'complete': lambda **result: results.append(result),
        'progress': lambda _: None,
    }, None) is None
    assert results[0]['code'] == 'sdk_missing'
    assert controller.connection == 'disconnected' and controller.vault.path.read_bytes() == original
