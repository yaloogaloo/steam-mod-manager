"""Measure one Inspector file-type save. Isolated data only."""
import cProfile
import json
import pstats
import time
import zipfile
from pathlib import Path

import pytest
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication

from core.db_manager import DatabaseManager
from core.game_info import GameInfo
from core.mod_platform import (
    FILE_ROLE_NEXUS_MAIN,
    FILE_ROLE_NEXUS_OPTIONAL,
    FILE_ROLE_UNKNOWN,
    FILE_TYPE_OPTIONAL,
    PLATFORM_NEXUS,
    SOURCE_TYPE_NEXUS,
    ModFileEntry,
    ModFilesBundle,
)
from frontend.library_adapter import LibraryAdapter
from frontend.web_bridge import _CommandTask
from frontend.web_window import WebLibraryWindow
from services.business_resources import BusinessResources
from tests.helpers.identity import create_test_mod_identity, prove_managed_folder

APP_ID = 515151
EVIDENCE = Path(__file__).resolve().parents[1] / '_tmp' / 'agent_runs' / 'file-type-latency'


def _entry(filename, *, role, selected, category):
    return ModFileEntry(
        id=filename, filename=filename, path=filename, file_role=role,
        source_type=SOURCE_TYPE_NEXUS,
        type=FILE_TYPE_OPTIONAL, selected_for_deploy=selected, enabled=selected,
        metadata={'category': category, 'note': 'keep'},
    )


def _seed(root: Path):
    (root / 'data').mkdir(parents=True)
    (root / 'config').mkdir()
    library = root / 'mod' / 'LatencyGame'
    game = root / 'games' / 'LatencyGame'
    mods = game / 'mods'
    library.mkdir(parents=True)
    mods.mkdir(parents=True)
    capabilities = Path(__file__).resolve().parents[1] / 'config' / 'game_capabilities.json'
    (root / 'config' / 'game_capabilities.json').write_bytes(capabilities.read_bytes())
    db = DatabaseManager(root / 'data' / 'mod_manager.db')
    db.upsert_game(GameInfo(app_id=APP_ID, name='Latency Game', folder_name='LatencyGame'))
    db.update_game_deploy_config(
        APP_ID, name='Latency Game', install_path=str(game), mod_path=str(mods), deploy_type='folder_copy',
    )
    folder = library / 'SixFiles'
    folder.mkdir()
    names = ['A-Main.zip', 'B-Main.zip', 'C-Opt.zip', 'D-Opt.zip', 'E-Other.zip', 'F-Other.zip']
    roles = [FILE_ROLE_NEXUS_MAIN, FILE_ROLE_NEXUS_MAIN, FILE_ROLE_NEXUS_OPTIONAL, FILE_ROLE_NEXUS_OPTIONAL, FILE_ROLE_UNKNOWN, FILE_ROLE_UNKNOWN]
    categories = ['Main', 'Main', 'Optional', 'Optional', 'Other', 'Other']
    selected = [True, False, True, False, True, False]
    for name, payload in zip(names, [f'payload-{i}'.encode() for i in range(6)]):
        with zipfile.ZipFile(folder / name, 'w') as archive:
            archive.writestr('DroneScanEffectExtend_P.pak', payload)
    # Same folder, large stored bytes. A type edit must not read this.
    blob = folder / 'unused-payload.bin'
    with blob.open('wb') as handle:
        handle.seek(64 * 1024 * 1024 - 1)
        handle.write(b'\0')
    created = create_test_mod_identity(
        db, platform=PLATFORM_NEXUS, title='SixFiles', external_id='51515101', app_id=APP_ID,
        game_name='Latency Game', source_url='https://www.nexusmods.com/latency/mods/51515101',
    )
    prove_managed_folder(
        db, folder, handle=created.mod_id, title='SixFiles', app_id=APP_ID,
        game_name='Latency Game', platform=PLATFORM_NEXUS,
    )
    db.set_mod_files(created.mod_id, ModFilesBundle(files=[
        _entry(name, role=role, selected=flag, category=category)
        for name, role, flag, category in zip(names, roles, selected, categories)
    ]))
    return db, str(created.mod_id), folder, names


def _evaluate(window, script):
    result = []
    window.page.runJavaScript(script, result.append)
    for _ in range(200):
        if result:
            return result[0]
        QTest.qWait(20)
    raise AssertionError('JavaScript callback timed out')


def _wait(window, condition, rounds=400):
    for _ in range(rounds):
        if _evaluate(window, condition):
            return
        time.sleep(0.01)
        QTest.qWait(20)
    raise AssertionError(condition)


@pytest.mark.timeout(180)
def test_file_type_change_stage_timing(tmp_path, monkeypatch):
    db, pk, folder, names = _seed(tmp_path / 'latency')
    resources = BusinessResources(tmp_path / 'latency', db)
    profiles = []
    original = _CommandTask.run

    def profiled(self):
        if self.action not in {'file-category', 'file-select', 'file-role'}:
            return original(self)
        profiler = cProfile.Profile()
        started = time.perf_counter()
        profiler.enable()
        try:
            return original(self)
        finally:
            profiler.disable()
            profiles.append({
                'action': self.action,
                'request': self.request_id,
                'wall_ms': (time.perf_counter() - started) * 1000,
                'profiler': profiler,
            })

    monkeypatch.setattr(_CommandTask, 'run', profiled)
    app = QApplication.instance() or QApplication([])
    window = WebLibraryWindow(LibraryAdapter(db, writable=True), resources=resources)
    window.resize(1280, 800)
    window.show()
    evidence = []
    try:
        _wait(window, 'typeof S!=="undefined" && S.assets.length===1')
        _evaluate(window, """
          window.__trace = [];
          const orig = rpc;
          rpc = (operation, args={}, writable=false) => {
            const id = 'js-' + (window.__trace.length + 1);
            const mark = {id, operation, writable: !!writable, at: performance.now()};
            window.__trace.push(mark);
            const started = performance.now();
            return orig(operation, args, writable).then(result => {
              mark.ms = performance.now() - started;
              mark.ok = true;
              return result;
            }, error => {
              mark.ms = performance.now() - started;
              mark.ok = false;
              mark.error = String(error && error.message || error);
              throw error;
            });
          };
        """)
        _evaluate(window, "inspect(S.assets[0])")
        _wait(window, "!!S.details && S.current && S.current.name==='SixFiles'")
        _evaluate(window, "$('inspector-file-toggle').click()")
        _wait(window, "!$('inspector-files').hidden && document.querySelectorAll('.inspector-file-row').length===6")
        before_bytes = {name: (folder / name).read_bytes() for name in names}
        before_blob = (folder / 'unused-payload.bin').stat().st_size
        checks = {name: selected for name, selected in zip(names, [True, False, True, False, True, False])}
        plan = [('A-Main.zip', 'Optional'), ('A-Main.zip', 'Other'), ('A-Main.zip', 'Main')]
        for name, value in plan:
            _evaluate(window, "window.__trace.length=0")
            profiles.clear()
            click = time.perf_counter()
            _evaluate(window, (
                "(()=>{const row=[...document.querySelectorAll('.inspector-file-row')]"
                f".find(r=>r.dataset.fileName==={json.dumps(name)});row.querySelector('.inspector-file-type').click();}})()"
            ))
            _wait(window, "$('file-type-menu').matches(':popover-open')")
            _evaluate(window, "document.querySelector('#file-type-menu [data-value=' + JSON.stringify(" + json.dumps(value) + ") + ']').click()")
            _wait(window, "!S.busy && !$('file-type-menu').matches(':popover-open') && !($('inspector-files-status') && $('inspector-files-status').textContent)")
            wall = (time.perf_counter() - click) * 1000
            trace = json.loads(_evaluate(window, "JSON.stringify(window.__trace)"))
            stages = []
            for item in profiles:
                stats = pstats.Stats(item['profiler'])
                rows = []
                for (file, line, func), data in stats.stats.items():
                    cc, nc, tt, ct, callers = data
                    watched = {'execute', 'state', 'set_nexus_file_category', 'set_file_selection', 'set_mod_files', 'write_sidecar_for_mod', 'sync_after_metadata_change', '_sync_backup_now', 'sync_metadata_backup', 'directory_size', 'sha256_file', 'snapshot_offline_closure', 'snapshot_from_mod_folder'}
                    if ct < 0.001 and func not in watched:
                        continue
                    rows.append({'file': Path(file).name, 'line': line, 'func': func, 'calls': nc, 'cum_ms': round(ct * 1000, 2)})
                rows.sort(key=lambda row: row['cum_ms'], reverse=True)
                stages.append({'action': item['action'], 'request': item['request'], 'wall_ms': round(item['wall_ms'], 2), 'top': rows[:12]})
            label = _evaluate(window, (
                "(()=>{const row=[...document.querySelectorAll('.inspector-file-row')]"
                f".find(r=>r.dataset.fileName==={json.dumps(name)});return row.querySelector('.inspector-file-type-label').textContent;}})()"
            ))
            checked = _evaluate(window, (
                "(()=>{const row=[...document.querySelectorAll('.inspector-file-row')]"
                f".find(r=>r.dataset.fileName==={json.dumps(name)});return row.querySelector('[data-file-select]').checked;}})()"
            ))
            evidence.append({'value': value, 'label': label, 'checked': checked, 'ui_wall_ms': round(wall, 2), 'rpc': trace, 'python': stages})
        bundle = {entry.filename: entry for entry in db.get_mod_files(pk).files}
        assert bundle['A-Main.zip'].metadata.get('category') == 'Main'
        assert bundle['A-Main.zip'].file_role == FILE_ROLE_NEXUS_MAIN
        assert bundle['A-Main.zip'].selected_for_deploy is True
        assert bundle['A-Main.zip'].metadata.get('note') == 'keep'
        for name, flag in checks.items():
            if name == 'A-Main.zip':
                continue
            assert bundle[name].selected_for_deploy is flag
        assert {name: (folder / name).read_bytes() for name in names} == before_bytes
        assert (folder / 'unused-payload.bin').stat().st_size == before_blob
        again = WebLibraryWindow(LibraryAdapter(db, writable=True), resources=resources)
        again.resize(1280, 800)
        again.show()
        try:
            _wait(again, 'S.assets.length===1')
            _evaluate(again, "inspect(S.assets[0])")
            _wait(again, "!!S.details")
            _evaluate(again, "$('inspector-file-toggle').click()")
            _wait(again, "!$('inspector-files').hidden")
            restored = _evaluate(again, "(()=>{const row=[...document.querySelectorAll('.inspector-file-row')].find(r=>r.dataset.fileName==='A-Main.zip');return row.querySelector('.inspector-file-type-label').textContent + '|' + row.querySelector('[data-file-select]').checked;})()")
            assert restored == 'Main|true'
        finally:
            again.close()
            again.deleteLater()
        EVIDENCE.mkdir(parents=True, exist_ok=True)
        (EVIDENCE / 'result.json').write_text(json.dumps(evidence, ensure_ascii=False, indent=2), encoding='utf-8')
        from services.file_ops import read_info_metadata_dict
        sidecar = read_info_metadata_dict(folder) or {}
        roles = sidecar.get('file_roles') or {}
        assert roles.get('A-Main.zip') == 'Main'
        heavy = {'_sync_backup_now', 'sync_metadata_backup', 'snapshot_from_mod_folder', 'directory_size', 'sha256_file'}
        for item in evidence:
            assert item['ui_wall_ms'] < 1000
            assert not any(call['operation'] in {'library', 'detail', 'file-select'} for call in item['rpc'])
            seen = {row['func'] for stage in item['python'] for row in stage['top']}
            assert not (seen & heavy)
    finally:
        window.close()
        window.deleteLater()
        db.close()
