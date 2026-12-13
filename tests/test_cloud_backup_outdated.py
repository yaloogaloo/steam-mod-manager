"""Sync archive updates become cloud「待更新」, and explicit selection always uploads."""

import time

from frontend.cloud_backup import cloud_command, cloud_state
from services.sync import ModSyncService
from tests.test_cloud_backup import make_mod, worlds
from tests.test_game_backup_pipeline import ControlledDrive
from services.cloud_backup.controller import Controller


def _tokens(resources, mod_id):
    with resources.db._lock:
        row = resources.db._conn.execute(
            "SELECT cloud_backed_up_hash, local_archive_token FROM mods WHERE mod_id = ?",
            (mod_id,),
        ).fetchone()
    return str(row["cloud_backed_up_hash"] or ""), str(row["local_archive_token"] or "")


def _wait(bridge, app_id, predicate, timeout=20):
    deadline = time.monotonic() + timeout
    last = None
    while time.monotonic() < deadline:
        last = cloud_state(bridge, {"app_id": app_id})["v2"]
        if predicate(last):
            return last
        time.sleep(0.05)
    return last


def _finish_sync_update(resources, root, workshop_id="4242"):
    service = ModSyncService.__new__(ModSyncService)
    service.resources = resources
    service._active_app_id = 480
    service.queue_stats = {"subscribed": 1, "skipped": 0, "due": 1, "done": 0, "queue": ""}
    service.completed_items = []
    service.queue_items = [{
        "id": workshop_id,
        "name": "Alpha",
        "state": "queued",
        "bytes": 10,
        "percent": 0,
    }]
    service._complete_queue_item(
        workshop_id,
        "UPDATED",
        managed_path=str(root),
    )


def test_sync_update_becomes_outdated_and_selected_backup_overwrites(worlds):
    source, _ = worlds
    _, root, alpha = make_mod(source, "Alpha", "steam", {"a.bin": b"alpha-v1"}, app=480, listed=False)
    _, _, beta = make_mod(source, "Beta", "steam", {"b.bin": b"beta"}, app=480, listed=False)
    with source.db._lock:
        source.db._conn.execute(
            "UPDATE mods SET workspace_id = ?, external_id = ? WHERE mod_id = ?",
            ("4242", "4242", alpha),
        )
        source.db._conn.commit()

    drive = ControlledDrive()
    ctrl = Controller(source, v2_drive_factory=lambda *_: drive)
    bridge = type("BridgeStub", (), {"cloud": ctrl, "resources": source})()
    noop = lambda **_: None
    try:
        cloud_command(bridge, {"action": "v2-create", "app_id": 480, "mode": "full"}, noop)
        first = _wait(
            bridge,
            480,
            lambda v2: bool(v2["batches"])
            and v2["batches"][0]["state"] == "COMPLETED"
            and _tokens(source, alpha)[0]
            and _tokens(source, alpha)[0] == _tokens(source, alpha)[1],
        )
        assert first["batches"][0]["state"] == "COMPLETED"
        assert first["batches"][0]["total"] == 2
        backed = {row["mod_id"]: row for row in first["game_mods"]}
        assert backed[alpha]["cloud_state"] == "backed_up"
        assert backed[beta]["cloud_state"] == "backed_up"
        assert first["game"]["coverage_pct"] == 100.0
        original_hash, _ = _tokens(source, alpha)
        puts_after_full = len(drive.archive_puts)

        (root / "a.bin").write_bytes(b"alpha-v2-from-sync")
        _finish_sync_update(source, root)
        cloud_hash, local_token = _tokens(source, alpha)
        assert cloud_hash == original_hash
        assert local_token and local_token != original_hash

        stale = cloud_state(bridge, {"app_id": 480})["v2"]
        by_id = {row["mod_id"]: row for row in stale["game_mods"]}
        assert by_id[alpha]["cloud_state"] == "outdated"
        assert by_id[beta]["cloud_state"] == "backed_up"
        assert stale["game"]["outdated_count"] == 1
        assert stale["game"]["backed_up_count"] == 1
        assert stale["game"]["pending_count"] == 0
        assert stale["game"]["coverage_pct"] == 50.0
        only_stale = cloud_state(bridge, {"app_id": 480, "mod_status": "outdated"})["v2"]
        assert [row["mod_id"] for row in only_stale["game_mods"]] == [alpha]

        cloud_command(bridge, {"action": "v2-create", "app_id": 480, "mode": "incremental"}, noop)
        incremental = _wait(
            bridge,
            480,
            lambda v2: any(
                batch["batch_id"] != first["batches"][0]["batch_id"] and batch["state"] == "COMPLETED"
                for batch in v2["batches"]
            ),
        )
        incremental_batch = next(
            batch for batch in incremental["batches"]
            if batch["batch_id"] != first["batches"][0]["batch_id"]
        )
        assert incremental_batch["total"] == 1
        assert incremental_batch["state"] == "COMPLETED"
        assert len(drive.archive_puts) > puts_after_full
        refreshed_hash, refreshed_local = _tokens(source, alpha)
        assert refreshed_hash == refreshed_local
        assert refreshed_hash != original_hash
        assert {row["mod_id"]: row["cloud_state"] for row in incremental["game_mods"]}[alpha] == "backed_up"

        (root / "a.bin").write_bytes(b"alpha-v3-selected")
        _finish_sync_update(source, root)
        assert _tokens(source, alpha)[0] == refreshed_hash
        assert _tokens(source, alpha)[1] != refreshed_hash
        before_selected = cloud_state(bridge, {"app_id": 480})["v2"]
        previous_backup_at = next(row for row in before_selected["game_mods"] if row["mod_id"] == alpha)["last_backup_at"]
        puts_before_selected = len(drive.archive_puts)
        known = {batch["batch_id"] for batch in before_selected["batches"]}

        cloud_command(
            bridge,
            {"action": "v2-create", "app_id": 480, "mode": "selected", "mod_ids": [alpha, beta]},
            noop,
        )
        selected = _wait(
            bridge,
            480,
            lambda v2: any(
                batch["batch_id"] not in known and batch["state"] == "COMPLETED" for batch in v2["batches"]
            )
            and _tokens(source, alpha)[0] != refreshed_hash,
        )
        selected_batch = next(batch for batch in selected["batches"] if batch["batch_id"] not in known)
        assert selected_batch["total"] == 2
        assert selected_batch["state"] == "COMPLETED"
        assert len(drive.archive_puts) > puts_before_selected
        uploaded_hash, uploaded_local = _tokens(source, alpha)
        assert uploaded_hash == uploaded_local
        assert uploaded_hash != refreshed_hash
        after = {row["mod_id"]: row for row in selected["game_mods"]}
        assert after[alpha]["cloud_state"] == "backed_up"
        assert after[beta]["cloud_state"] == "backed_up"
        assert after[alpha]["last_backup_at"] >= previous_backup_at
        assert selected["game"]["outdated_count"] == 0
        assert selected["game"]["coverage_pct"] == 100.0
    finally:
        ctrl.stop()
        ctrl.idle(2)
