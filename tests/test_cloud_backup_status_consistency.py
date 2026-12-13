"""Backup counts, paused speed, and failure copy share one projection."""
import sqlite3
import time
from pathlib import Path

from frontend.cloud_backup import cloud_state
from services.cloud_backup.batch_store import _public_task_detail
from services.cloud_backup.controller import Controller
from tests.test_cloud_backup import make_mod, worlds


def test_public_task_detail_drops_traceback_and_keeps_exception_text():
    assert _public_task_detail('MOD_FAILED') == 'MOD_FAILED'
    assert _public_task_detail('  archive\nmember missing  ') == 'archive member missing'
    assert _public_task_detail('Traceback (most recent call last): boom') == ''
    assert len(_public_task_detail('x' * 400)) == 241


def test_failure_counts_ignore_stale_sync_status_and_paused_speed_is_cleared(worlds):
    source, _ = worlds
    _, _, failed_id = make_mod(source, 'FailedMod', 'steam', {'a.bin': b'a'}, app=480, listed=False)
    _, _, backed_id = make_mod(source, 'BackedMod', 'steam', {'b.bin': b'b'}, app=480, listed=False)
    _, _, stale_id = make_mod(source, 'StaleMod', 'steam', {'c.bin': b'c'}, app=480, listed=False)
    _, _, pending_id = make_mod(source, 'PendingMod', 'steam', {'d.bin': b'd'}, app=480, listed=False)
    identities = {
        row['mod_id']: row['internal_id']
        for row in source.db._conn.execute('SELECT mod_id, internal_id FROM mods')
    }
    ctrl = Controller(source)
    try:
        store = ctrl._v2_engine().store
        failed_batch = store.create('account', 480, 'req-failed', mod_ids=[failed_id], mode='selected')
        backed_batch = store.create('account', 480, 'req-backed', mod_ids=[backed_id], mode='selected')
        paused_batch = store.create('account', 480, 'req-paused', mod_ids=[pending_id], mode='selected')
        now = time.time()
        with sqlite3.connect(store.path) as conn:
            conn.execute(
                "UPDATE backup_tasks SET task_state='FAILED', current_phase='PACKAGING', "
                "error_code='MOD_FAILED', error_reason='Mod 任务执行失败。', updated_at=? "
                "WHERE batch_id=?",
                (now, failed_batch),
            )
            conn.execute(
                "UPDATE backup_batches SET state='PARTIAL', error_code='MOD_FAILURES' WHERE batch_id=?",
                (failed_batch,),
            )
            conn.execute(
                "UPDATE backup_tasks SET task_state='COMPLETED', current_phase='COMPLETED', updated_at=? "
                "WHERE batch_id=?",
                (now, backed_batch),
            )
            conn.execute(
                "UPDATE backup_batches SET state='COMPLETED' WHERE batch_id=?",
                (backed_batch,),
            )
            conn.execute(
                "UPDATE backup_tasks SET task_state='PAUSED', current_phase='UPLOADING', updated_at=? "
                "WHERE batch_id=?",
                (now, paused_batch),
            )
            conn.execute(
                "UPDATE backup_batches SET state='PAUSED', error_code='APP_SHUTDOWN' WHERE batch_id=?",
                (paused_batch,),
            )
        with source.db._conn:
            source.db._conn.executemany(
                "INSERT INTO cloud_current_assets(internal_id, mod_id, status, error) VALUES (?, ?, 'SYNC_FAILED', ?)",
                [
                    (identities[failed_id], failed_id, 'old failed sync'),
                    (identities[backed_id], backed_id, 'old success sync'),
                    (identities[stale_id], stale_id, 'historical sync'),
                ],
            )
        ctrl._v2_speed = {'task_id': 1, 'bytes': 100, 'ts': time.monotonic(), 'bps': 2.2 * 1024 * 1024}
        bridge = type('BridgeStub', (), {'cloud': ctrl, 'resources': source})()
        v2 = cloud_state(bridge, {'app_id': 480})['v2']
        mods = {row['mod_id']: row for row in v2['game_mods']}
        assert mods[failed_id]['cloud_state'] == 'failed'
        assert mods[backed_id]['cloud_state'] == 'backed_up'
        assert mods[stale_id]['cloud_state'] == 'pending'
        assert mods[pending_id]['cloud_state'] == 'pending'
        assert v2['game']['local_total'] == 4
        assert v2['game']['backed_up_count'] == 1
        assert v2['game']['pending_count'] == 2
        assert v2['game']['failed_count'] == 1
        assert len(v2['failed_tasks']) == v2['game']['failed_count']
        assert v2['failed_tasks'][0]['mod_id'] == failed_id
        assert v2['failed_tasks'][0]['error_code'] == 'MOD_FAILED'
        filtered = cloud_state(bridge, {'app_id': 480, 'mod_status': 'failed'})['v2']
        assert filtered['game_mods_total'] == v2['game']['failed_count']
        assert {row['mod_id'] for row in filtered['game_mods']} == {failed_id}
        assert v2['speed_bps'] == 0
        assert ctrl._v2_speed['bps'] == 0.0
        assert v2['active_batch']['state'] == 'PAUSED'
        assert v2['active_batch']['eta_seconds'] is None
    finally:
        ctrl.stop()
        ctrl.idle(2)


def test_upload_body_reports_bytes_before_the_chunk_finishes():
    from requests import Request
    from services.cloud_backup.google_drive import PROGRESS_SLICE, _ReportingBody
    seen = []
    payload = b'a' * (PROGRESS_SLICE + 3)
    body = _ReportingBody(payload, 10, seen.append)
    prepared = Request(
        'PUT', 'https://upload.googleapis.com/upload/drive/v3/files', data=body,
        headers={'Content-Type': 'application/zip', 'Content-Range': f'bytes 10-{9 + len(payload)}/99'},
    ).prepare()
    assert prepared.headers['Content-Length'] == str(len(payload))
    assert prepared.headers.get('Transfer-Encoding') != 'chunked'
    assert b''.join(prepared.body) == payload
    assert seen == [10 + PROGRESS_SLICE, 10 + len(payload)]


def test_cloud_backup_ui_hides_debug_chrome_and_maps_failure_codes():
    root = Path(__file__).resolve().parents[1]
    script = (root / 'frontend/web/cloud_backup.js').read_text(encoding='utf-8')
    css = (root / 'frontend/web/cloud_backup.css').read_text(encoding='utf-8')
    assert 'cloud-history-tree-head' not in script
    assert 'batch_id.slice' not in script
    assert '支持断点续传或归档复用' not in script
    assert "MOD_FAILED: '归档或上传过程中失败'" in script
    assert 'cloudFailurePresentation' in script
    html = (root / 'frontend/web/index.html').read_text(encoding='utf-8')
    assert '复用能力' not in html
    assert '继续方式' in html
    assert 'id="cloud-selection-bar"' in html
    assert '当前云端暂无该游戏的备份清单' in script
    assert '#cloud-selection-backup' in script
    assert 'position: fixed' in css and '#cloud-selection-bar' in css
    assert 'data-v2-failed-expand' in script
    assert 'sel.state === \'RUNNING\' && !sel.stop_action' in script
    assert 'height: 44px; min-height: 44px; max-height: 44px' in css
