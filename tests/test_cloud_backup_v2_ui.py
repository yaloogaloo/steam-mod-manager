"""Stage 4 P0/V2: Game-first Cloud Backup V2 UI + Controller integration tests."""
import time
import pytest

from frontend.cloud_backup import cloud_command, cloud_state
from services.cloud_backup.cloud_auth import CloudError
from services.cloud_backup.controller import Controller
from services.cloud_backup.repository_v2 import TransferError
from tests.test_cloud_backup import make_mod, worlds
from tests.test_game_backup_pipeline import ControlledDrive


def test_v2_enabled_by_default_and_can_be_disabled(worlds):
    source, _ = worlds
    make_mod(source, 'DefaultMod', 'steam', {'a.bin': b'abc'}, app=480, listed=False)
    ctrl = Controller(source)
    try:
        assert ctrl.v2_enabled is True
        st = ctrl.state({})
        assert 'v2' in st
        assert st['v2']['enabled'] is True
        assert st['v2']['global_mod_total'] == 1
        assert st['local_count'] == 1
    finally:
        ctrl.stop()
        ctrl.idle(2)

    disabled = Controller(source, v2_enabled=False)
    try:
        assert disabled.v2_enabled is False
        assert 'v2' not in disabled.state({})
    finally:
        disabled.stop()
        disabled.idle(2)


def test_v2_ui_game_batch_queue_retry_history_restore_and_restart(worlds):
    source, _ = worlds
    make_mod(source, 'Alpha', 'steam', {'a.bin': b'alpha'}, listed=False)
    make_mod(source, 'Beta', 'steam', {'b.bin': b'beta'}, listed=False)
    make_mod(source, 'Gamma', 'steam', {'g.bin': b'gamma'}, listed=False)
    make_mod(source, 'OtherGameMod', 'steam', {'o.bin': b'other'}, app=900, listed=False)

    drive = ControlledDrive()
    seen = {'n': 0}

    def fail_second(kind, _):
        if kind == 'archive':
            seen['n'] += 1
            if seen['n'] == 2:
                raise TransferError('synthetic ui failure', code='REMOTE_VERIFY_FAILED')

    drive.on_upload = fail_second
    ctrl = Controller(source, v2_drive_factory=lambda *_: drive)
    bridge_stub = type('BridgeStub', (), {'cloud': ctrl, 'resources': source})()

    noop = lambda **_: None
    try:
        cloud_command(bridge_stub, {'action': 'v2-create', 'app_id': 480}, noop)
        cloud_command(bridge_stub, {'action': 'v2-create', 'app_id': 900}, noop)
        b480 = b900 = None
        deadline = time.monotonic() + 20
        while time.monotonic() < deadline:
            v2_480 = cloud_state(bridge_stub, {'app_id': 480})['v2']
            v2_900 = cloud_state(bridge_stub, {'app_id': 900})['v2']
            b480 = v2_480['batches'][0] if v2_480['batches'] else None
            b900 = v2_900['batches'][0] if v2_900['batches'] else None
            if b480 and b900 and b480['state'] == 'PARTIAL' and b900['state'] == 'COMPLETED':
                break
            time.sleep(0.05)

        assert b480 is not None and b480['state'] == 'PARTIAL'
        assert b900 is not None and b900['state'] == 'COMPLETED'
        assert b480['total'] == 3 and b480['completed'] == 2 and b480['failed'] == 1

        v2 = cloud_state(bridge_stub, {'app_id': 480, 'v2_batch_id': b480['batch_id'], 'v2_task_filter': 'failed'})['v2']
        assert v2['active_batch'] is None
        assert v2['selected_batch'] is None
        assert v2['tasks'] == []
        assert len(v2['failed_tasks']) == 1
        assert v2['failed_tasks'][0]['error_code'] == 'REMOTE_VERIFY_FAILED'
        assert v2['failed_tasks'][0]['error_reason'] == 'synthetic ui failure'
        assert v2['failed_tasks'][0]['failed_stage'] == 'UPLOADING'
        assert v2['failed_tasks'][0]['batch_id'] == b480['batch_id']
        assert v2['game']['failed_count'] == 1
        assert v2['game']['backed_up_count'] == 2
        assert v2['game']['pending_count'] == sum(m['cloud_state'] == 'pending' for m in v2['game_mods'])
        pure_failed = sum(m['cloud_state'] == 'failed' for m in v2['game_mods'])
        assert v2['game']['backed_up_count'] + v2['game']['pending_count'] + pure_failed == v2['game']['local_total']

        failed_id = v2['failed_tasks'][0]['task_id']
        puts_before_retry = len(drive.archive_puts)

        drive.on_upload = lambda *_: None
        cloud_command(bridge_stub, {'action': 'v2-retry-task', 'batch_id': b480['batch_id'], 'task_id': failed_id}, noop)
        deadline = time.monotonic() + 15
        completed_b480 = None
        while time.monotonic() < deadline:
            v2 = cloud_state(bridge_stub, {'app_id': 480, 'v2_batch_id': b480['batch_id']})['v2']
            completed_b480 = next((b for b in v2['history_batches'] if b['batch_id'] == b480['batch_id']), None)
            if completed_b480 and completed_b480['state'] == 'COMPLETED':
                break
            time.sleep(0.05)
        assert completed_b480 is not None and completed_b480['state'] == 'COMPLETED'
        assert len(drive.archive_puts) == puts_before_retry + 1
        assert v2['failed_tasks'] == []
        assert v2['game']['failed_count'] == 0
        assert v2['game']['backed_up_count'] == 3
        assert v2['game']['coverage_pct'] == 100.0

        cloud_command(bridge_stub, {'action': 'v2-history', 'game_key': completed_b480['game_key']}, noop)
        deadline = time.monotonic() + 10
        while time.monotonic() < deadline:
            v2 = cloud_state(bridge_stub, {'app_id': 480, 'v2_batch_id': b480['batch_id']})['v2']
            if v2['history']:
                break
            time.sleep(0.05)
        assert len(v2['history']) == 2

        t0 = completed_b480['items'][0]
        cloud_command(bridge_stub, {'action': 'v2-restore', 'game_key': completed_b480['game_key'],
                                    'mod_uuid': t0['mod_uuid'], 'version_ref': t0['version_ref']}, noop)
        deadline = time.monotonic() + 10
        while time.monotonic() < deadline:
            st = cloud_state(bridge_stub, {'app_id': 480})
            if st['restore_output']:
                break
            time.sleep(0.05)
        assert st['restore_output']
    finally:
        ctrl.stop()
        ctrl.idle(5)

    restarted = Controller(source, v2_drive_factory=lambda *_: drive)
    try:
        st2 = restarted.state({'app_id': 480})['v2']
        assert any(b['local_game_id'] == 480 and b['state'] == 'COMPLETED' for b in st2['batches'])
    finally:
        restarted.stop()
        restarted.idle(5)


def test_v2_game_first_counts_display_name_fallback_and_storage_separation(worlds):
    source, _ = worlds
    _, _, m1 = make_mod(source, 'NamedMod', 'steam', {'a.bin': b'a' * 128}, app=480, listed=False)
    _, _, m2 = make_mod(source, 'Fallback Title', 'nexus', {'b.bin': b'b' * 256}, app=480, listed=False)
    make_mod(source, 'Game900Mod', 'steam', {'c.bin': b'c' * 512}, app=900, listed=False)
    # Clear display_name for m2 to verify COALESCE(NULLIF(TRIM(display_name),''), NULLIF(TRIM(title),''), internal_id)
    with source.db._conn:
        source.db._conn.execute("UPDATE mods SET display_name = '', title = 'Fallback Title' WHERE mod_id = ?", (m2,))

    drive = ControlledDrive()
    ctrl = Controller(source, v2_drive_factory=lambda *_: drive)
    bridge_stub = type('BridgeStub', (), {'cloud': ctrl, 'resources': source})()
    noop = lambda **_: None
    try:
        v2_before = cloud_state(bridge_stub, {'app_id': 480})['v2']
        assert v2_before['global_mod_total'] == 3
        assert v2_before['game']['local_total'] == 2
        assert v2_before['game']['backed_up_count'] == 0
        assert v2_before['game']['pending_count'] == 2
        assert v2_before['game']['failed_count'] == 0
        assert v2_before['game']['coverage_pct'] == 0.0
        names = {m['mod_id']: m['name'] for m in v2_before['game_mods']}
        assert names[m2] == 'Fallback Title'

        # Filter by source & search
        v2_nexus = cloud_state(bridge_stub, {'app_id': 480, 'mod_source': 'nexus', 'mod_search': 'fallback'})['v2']
        assert v2_nexus['game_mods_total'] == 1
        assert v2_nexus['game_mods'][0]['mod_id'] == m2

        # Back up both games
        cloud_command(bridge_stub, {'action': 'v2-create', 'app_id': 480}, noop)
        cloud_command(bridge_stub, {'action': 'v2-create', 'app_id': 900}, noop)
        deadline = time.monotonic() + 20
        while time.monotonic() < deadline:
            s480 = cloud_state(bridge_stub, {'app_id': 480})['v2']
            s900 = cloud_state(bridge_stub, {'app_id': 900})['v2']
            if (s480['batches'] and s480['batches'][0]['state'] == 'COMPLETED'
                    and s900['batches'] and s900['batches'][0]['state'] == 'COMPLETED'):
                break
            time.sleep(0.05)

        s480 = cloud_state(bridge_stub, {'app_id': 480})['v2']
        s900 = cloud_state(bridge_stub, {'app_id': 900})['v2']
        assert s480['game']['backed_up_count'] == 2
        assert s480['game']['coverage_pct'] == 100.0
        assert s480['storage']['game_cloud_bytes'] > 0
        assert s900['storage']['game_cloud_bytes'] > 0
        assert s480['storage']['smm_total_bytes'] == (
            s480['storage']['game_cloud_bytes'] + s900['storage']['game_cloud_bytes']
        )
        assert s480['storage']['active_batch_added_bytes'] == 0
        assert s480['active_global_batch'] is None
    finally:
        ctrl.stop()
        ctrl.idle(5)


def test_v2_incremental_backup_and_cross_game_mod_rejection(worlds):
    source, _ = worlds
    _, _, m1 = make_mod(source, 'Mod1', 'steam', {'a.bin': b'one'}, app=480, listed=False)
    _, _, m2 = make_mod(source, 'Mod2', 'steam', {'b.bin': b'two'}, app=480, listed=False)
    _, _, m900 = make_mod(source, 'OtherMod', 'steam', {'o.bin': b'other'}, app=900, listed=False)

    drive = ControlledDrive()
    ctrl = Controller(source, v2_drive_factory=lambda *_: drive)
    bridge_stub = type('BridgeStub', (), {'cloud': ctrl, 'resources': source})()
    noop = lambda **_: None
    try:
        # Cross-game mod_ids must be rejected
        with pytest.raises(CloudError):
            cloud_command(bridge_stub, {'action': 'v2-create', 'app_id': 480, 'mode': 'selected', 'mod_ids': [m1, m900]}, noop)

        # Full backup of game 480 (m1, m2)
        cloud_command(bridge_stub, {'action': 'v2-create', 'app_id': 480, 'mode': 'full'}, noop)
        deadline = time.monotonic() + 15
        while time.monotonic() < deadline:
            v2 = cloud_state(bridge_stub, {'app_id': 480})['v2']
            if v2['batches'] and v2['batches'][0]['state'] == 'COMPLETED':
                break
            time.sleep(0.05)
        assert v2['batches'][0]['total'] == 2
        assert v2['batches'][0]['state'] == 'COMPLETED'

        # Incremental when nothing changed raises CloudError (EMPTY_GAME)
        with pytest.raises(CloudError):
            cloud_command(bridge_stub, {'action': 'v2-create', 'app_id': 480, 'mode': 'incremental'}, noop)

        # Add a 3rd mod to game 480 -> incremental should ONLY include the 1 new mod
        _, _, m3 = make_mod(source, 'Mod3', 'steam', {'c.bin': b'three'}, app=480, listed=False)
        puts_before_inc = len(drive.archive_puts)
        cloud_command(bridge_stub, {'action': 'v2-create', 'app_id': 480, 'mode': 'incremental'}, noop)
        deadline = time.monotonic() + 15
        while time.monotonic() < deadline:
            v2 = cloud_state(bridge_stub, {'app_id': 480})['v2']
            if len(v2['batches']) == 2 and v2['batches'][0]['state'] == 'COMPLETED':
                break
            time.sleep(0.05)
        inc_batch = v2['history_batches'][0]
        assert inc_batch['state'] == 'COMPLETED'
        assert inc_batch['batch_type'] == 'incremental'
        assert inc_batch['total'] == 1
        assert len(drive.archive_puts) == puts_before_inc + 1
        assert len(inc_batch['items']) == 1 and inc_batch['items'][0]['mod_name'] == 'Mod3'
        assert v2['active_batch'] is None and v2['tasks'] == []
    finally:
        ctrl.stop()
        ctrl.idle(5)


def test_v2_archive_drive_id_per_batch_items_and_restore_batch_with_conflict(worlds, tmp_path):
    source, _ = worlds
    make_mod(source, 'Alpha Mod', 'steam', {'a.bin': b'alpha-payload'}, app=480, listed=False)
    make_mod(source, 'Beta Mod', 'steam', {'b.bin': b'beta-payload'}, app=480, listed=False)

    drive = ControlledDrive()
    ctrl = Controller(source, v2_drive_factory=lambda *_: drive)
    bridge_stub = type('BridgeStub', (), {'cloud': ctrl, 'resources': source})()
    noop = lambda **_: None
    try:
        cloud_command(bridge_stub, {'action': 'v2-create', 'app_id': 480}, noop)
        deadline = time.monotonic() + 15
        v2 = None
        while time.monotonic() < deadline:
            v2 = cloud_state(bridge_stub, {'app_id': 480})['v2']
            if v2['batches'] and v2['batches'][0]['state'] == 'COMPLETED':
                break
            time.sleep(0.05)

        batch = v2['batches'][0]
        assert batch['state'] == 'COMPLETED'
        assert 'items' in batch and len(batch['items']) == 2
        for item in batch['items']:
            assert item['mod_name'] in ('Alpha Mod', 'Beta Mod')
            assert item['version_ref']
            assert item['archive_drive_id'] and item['archive_drive_id'] in drive.rows
            assert item['archive_bytes'] > 0
            assert item['content_sha256']
            assert item['stage']

        # Sidecars game.json and mod.json were upserted during backup
        sidecar_names = [r['name'] for r in drive.rows.values() if (r.get('appProperties') or {}).get('sidecar')]
        assert 'game.json' in sidecar_names
        assert sidecar_names.count('mod.json') == 2

        # Direct restore_batch into clean target succeeds
        restore_dir = tmp_path / 'batch_restore_out'
        engine = ctrl._v2_engine()
        res1 = engine.restore_batch(
            account='account',
            game_key=batch['game_key'],
            batch_id=batch['batch_id'],
            target_dir=restore_dir,
            overwrite=False,
        )
        assert res1['ok'] is True and res1['restored_count'] == 2 and res1['failed_count'] == 0
        restored_files = {p.name: p.read_bytes() for p in restore_dir.rglob('*.bin')}
        assert restored_files == {'a.bin': b'alpha-payload', 'b.bin': b'beta-payload'}

        # Conflict pre-check when overwrite=False on non-empty target
        conflict = engine.restore_batch(
            account='account',
            game_key=batch['game_key'],
            batch_id=batch['batch_id'],
            target_dir=restore_dir,
            overwrite=False,
        )
        assert conflict['ok'] is False and conflict['code'] == 'RESTORE_CONFLICT'
        assert len(conflict['conflicts']) == 2

        # Controller action v2-restore-batch with overwrite=True succeeds
        cloud_command(
            bridge_stub,
            {
                'action': 'v2-restore-batch',
                'game_key': batch['game_key'],
                'batch_id': batch['batch_id'],
                'target_dir': str(restore_dir),
                'overwrite': True,
            },
            noop,
        )
        deadline = time.monotonic() + 10
        st = None
        while time.monotonic() < deadline:
            st = cloud_state(bridge_stub, {'app_id': 480})
            if st['v2']['last_restore'] and st['v2']['last_restore'].get('ok') is True:
                break
            time.sleep(0.05)
        assert st['v2']['last_restore']['ok'] is True
        assert st['v2']['last_restore']['restored_count'] == 2
        assert st['restore_output'] == str(restore_dir.absolute())
    finally:
        ctrl.stop()
        ctrl.idle(5)


def test_v2_p0_state_consistency_paused_task_and_accounting(worlds):
    from services.cloud_backup.google_drive import check_cancel

    source, _ = worlds
    _, _, m1 = make_mod(source, 'ModA', 'steam', {'a.bin': b'a' * 256}, app=480, listed=False)
    _, _, m2 = make_mod(source, 'ModB', 'steam', {'b.bin': b'b' * 512}, app=480, listed=False)

    drive = ControlledDrive()
    ctrl = Controller(source, v2_drive_factory=lambda *_: drive)
    bridge_stub = type('BridgeStub', (), {'cloud': ctrl, 'resources': source})()
    noop = lambda **_: None
    try:
        engine = ctrl._v2_engine()
        # Batch 1: complete ModA, pause mid-UPLOADING on ModB
        b1_id = engine.store.create('account', 480, 'p0-b1', mode='full')
        archive_uploads = {'n': 0}

        def pause_on_second_archive(kind, _):
            if kind == 'archive':
                archive_uploads['n'] += 1
                if archive_uploads['n'] == 2:
                    engine.store.request_stop('account', b1_id)
                    time.sleep(0.22)
                    check_cancel(drive.cancelled)

        drive.on_upload = pause_on_second_archive
        b1_out = engine.run_next('account')
        assert b1_out is not None and b1_out['state'] == 'PAUSED'

        v2 = cloud_state(bridge_stub, {'app_id': 480, 'v2_batch_id': b1_id})['v2']
        # P0-1: authoritative active_batch and selected_batch agree on PAUSED
        assert v2['selected_batch']['batch_id'] == b1_id
        assert v2['selected_batch']['state'] == 'PAUSED'
        assert v2['active_batch'] is not None
        assert v2['active_batch']['batch_id'] == b1_id
        assert v2['active_batch']['state'] == 'PAUSED'
        assert v2['selected_batch']['completed'] == 1
        assert v2['selected_batch']['sealed_count'] >= 1

        # P0-2: current_task is the PAUSED mod (ModB) mid-UPLOADING, never the COMPLETED mod
        cur = v2['current_task']
        assert cur is not None
        assert cur['mod_id'] == m2
        assert cur['task_state'] == 'PAUSED'
        assert cur['display_stage'] == 'UPLOADING'
        by_mod = {t['mod_id']: t for t in v2['tasks']}
        assert by_mod[m1]['task_state'] == 'COMPLETED'
        assert by_mod[m1]['display_stage'] == 'COMPLETED'
        assert by_mod[m2]['task_state'] == 'PAUSED'
        assert by_mod[m2]['display_stage'] == 'UPLOADING'

        # P1-3: active_batch_added_bytes remains > 0 while paused with completed task
        assert v2['storage']['active_batch_added_bytes'] > 0

        # Resume Batch 1 to COMPLETED -> current_task MUST be None
        drive.on_upload = lambda *_: None
        engine.store.resume('account', b1_id)
        b1_done = engine.run_next('account')
        assert b1_done is not None and b1_done['state'] == 'COMPLETED'

        v2_done = cloud_state(bridge_stub, {'app_id': 480, 'v2_batch_id': b1_id})['v2']
        assert v2_done['active_batch'] is None
        assert v2_done['selected_batch'] is None
        assert v2_done['current_task'] is None
        assert v2_done['tasks'] == []
        b1_hist = next(b for b in v2_done['history_batches'] if b['batch_id'] == b1_id)
        assert b1_hist['state'] == 'COMPLETED'
        assert all(it['task_state'] == 'COMPLETED' for it in b1_hist['items'])
        assert v2_done['game']['backed_up_count'] == 2
        assert v2_done['game']['pending_count'] == 0
        assert v2_done['game']['backed_up_count'] + v2_done['game']['pending_count'] == v2_done['game']['local_total']

        # P0-3: Start Batch 2 (full) and pause on 1st mod (1 PAUSED + 1 PENDING)
        # backed_up_count must stay 2 and never drop to 0!
        b2_id = engine.store.create('account', 480, 'p0-b2', mode='full')

        def pause_on_first_archive(kind, _):
            if kind in ('archive', 'receipt'):
                engine.store.request_stop('account', b2_id)
                time.sleep(0.22)
                check_cancel(drive.cancelled)

        drive.on_upload = pause_on_first_archive
        b2_out = engine.run_next('account')
        assert b2_out is not None and b2_out['state'] == 'PAUSED'

        v2_b2 = cloud_state(bridge_stub, {'app_id': 480, 'v2_batch_id': b2_id})['v2']
        assert v2_b2['selected_batch']['state'] == 'PAUSED'
        assert v2_b2['active_batch']['batch_id'] == b2_id
        assert v2_b2['active_batch']['state'] == 'PAUSED'
        assert v2_b2['current_task'] is not None
        assert v2_b2['current_task']['mod_id'] == m1
        assert v2_b2['current_task']['task_state'] == 'PAUSED'
        assert v2_b2['current_task']['display_stage'] in ('UPLOADING', 'COMMITTING')
        assert v2_b2['game']['backed_up_count'] == 2
        assert v2_b2['game']['pending_count'] == 0
        assert v2_b2['game']['backed_up_count'] + v2_b2['game']['pending_count'] == v2_b2['game']['local_total']
    finally:
        ctrl.stop()
        ctrl.idle(5)
