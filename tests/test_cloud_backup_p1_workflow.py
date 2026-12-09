"""Wave 3 P1 + P0-04: Active vs History split, single authoritative batch state, and Mod status distinction."""
import sqlite3
import time

from frontend.cloud_backup import cloud_state
from services.cloud_backup.controller import Controller
from services.cloud_backup.repository_v2 import TransferError
from tests.test_cloud_backup import make_mod, worlds
from tests.test_game_backup_pipeline import ControlledDrive


def _count_backup_batches(db_path):
    with sqlite3.connect(str(db_path)) as conn:
        return conn.execute("SELECT COUNT(*) FROM backup_batches").fetchone()[0]


def test_p1_five_batch_active_history_split_and_mod_update_failed(worlds):
    source, _ = worlds
    _, m1_path, m1 = make_mod(source, "AlphaMod", "steam", {"a.bin": b"alpha-v1"}, app=480, listed=False)
    _, m2_path, m2 = make_mod(source, "BetaMod", "steam", {"b.bin": b"beta-v1"}, app=480, listed=False)
    _, _, m3 = make_mod(source, "GammaMod", "steam", {"g.bin": b"gamma-v1"}, app=480, listed=False)

    drive = ControlledDrive()
    ctrl = Controller(source, v2_drive_factory=lambda *_: drive)
    bridge = type("BridgeStub", (), {"cloud": ctrl, "resources": source})()
    try:
        engine = ctrl._v2_engine()
        store = engine.store

        # 1) COMPLETED batch: commits m1, m2 (m3 remains pending)
        b_completed = store.create("account", 480, "req-completed", mod_ids=[m1, m2], mode="selected")
        out_c = engine.run_next("account")
        assert out_c is not None and out_c["state"] == "COMPLETED"

        # 2) PARTIAL batch: update m1 and m2 payloads so both upload; m1 succeeds and m2 fails after ALREADY having a committed version!
        (m1_path / "a.bin").write_bytes(b"alpha-v2-changed")
        (m2_path / "b.bin").write_bytes(b"beta-v2-changed")
        with source.db._conn:
            source.db._conn.execute("UPDATE mods SET mod_version = '2.0' WHERE mod_id IN (?, ?)", (m1, m2))

        seen = {"n": 0}

        def fail_second_archive(kind, _):
            if kind == "archive":
                seen["n"] += 1
                if seen["n"] == 2:
                    raise TransferError("simulated update failure", code="REMOTE_VERIFY_FAILED")

        drive.on_upload = fail_second_archive
        b_partial = store.create("account", 480, "req-partial", mod_ids=[m1, m2], mode="selected")
        out_p = engine.run_next("account")
        assert out_p is not None and out_p["state"] == "PARTIAL"
        drive.on_upload = lambda *_: None

        # 3) CANCELLED batch (with a sealed archive that gets cleaned & marked INVALID)
        b_cancelled = store.create("account", 480, "req-cancelled", mod_ids=[m3], mode="selected")
        t_cancel = store.tasks(b_cancelled)[0]
        with store.transaction() as conn:
            conn.execute(
                "INSERT INTO backup_archives(task_id,archive_id,game_key,mod_uuid,source_revision,"
                "source_bytes,archive_bytes,member_count,archive_sha256,archive_format_version,"
                "archive_path,archive_state,verified_at) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (t_cancel["task_id"], f"arch-cancel-{t_cancel['task_id']}", t_cancel["game_key"],
                 t_cancel["mod_uuid"], t_cancel["source_revision"], 64, 128, 1, "abc", 1,
                 "stage.zip", "SEALED", time.time()),
            )
        store.request_stop("account", b_cancelled, cancel=True)
        engine._clean_cancelled(store.batch(b_cancelled))
        b_cancel_row = store.batches("account", game_key="steam:480", limit=10)
        cancel_enriched = next(b for b in b_cancel_row if b["batch_id"] == b_cancelled)
        assert cancel_enriched["state"] == "CANCELLED"
        assert cancel_enriched["sealed_count"] == 0
        assert cancel_enriched["archived_count"] == 0
        with sqlite3.connect(str(store.path)) as conn:
            arch_state = conn.execute(
                "SELECT archive_state FROM backup_archives WHERE task_id=?", (t_cancel["task_id"],)
            ).fetchone()[0]
            assert arch_state == "INVALID"

        # 4) PAUSED batch
        b_paused = store.create("account", 480, "req-paused", mod_ids=[m3], mode="selected")
        store.request_stop("account", b_paused, cancel=False, error_code="APP_SHUTDOWN")

        # 5) RUNNING batch (claim via scheduler so it is genuinely RUNNING with an active task)
        b_running = store.create("account", 480, "req-running", mod_ids=[m1, m3], mode="selected")
        run = engine.scheduler.claim_next("account")
        assert run is not None and run.batch_id == b_running
        first_task = run.next_task()
        assert first_task is not None
        run.phase(first_task["task_id"], "PACKAGING")

        # All 5 batches remain intact in SQLite
        assert _count_backup_batches(store.path) == 5

        v2 = cloud_state(bridge, {"app_id": 480})["v2"]
        active_ids = {b["batch_id"] for b in v2["active_batches"]}
        history_ids = {b["batch_id"] for b in v2["history_batches"]}
        assert active_ids == {b_running, b_paused}
        assert history_ids == {b_completed, b_partial, b_cancelled}
        # Single authoritative batch invariant
        assert v2["active_batch"] is not None
        assert v2["selected_batch"] is not None
        assert v2["selected_batch_id"] == v2["active_batch"]["batch_id"] == v2["selected_batch"]["batch_id"]
        assert v2["active_batch"]["batch_id"] == b_running
        assert v2["current_task"] is not None
        assert v2["current_task"]["batch_id"] == b_running
        assert all(t["batch_id"] == b_running for t in v2["tasks"])

        # Passing a terminal batch_id MUST NOT select a terminal batch into active_batch / selected_batch
        v2_term = cloud_state(bridge, {"app_id": 480, "v2_batch_id": b_completed})["v2"]
        assert v2_term["active_batch"]["batch_id"] == b_running
        assert v2_term["selected_batch"]["batch_id"] == b_running
        assert v2_term["selected_batch_id"] == b_running

        # Selecting the PAUSED active batch switches atomically
        v2_p = cloud_state(bridge, {"app_id": 480, "v2_batch_id": b_paused})["v2"]
        assert v2_p["active_batch"]["batch_id"] == b_paused
        assert v2_p["selected_batch"]["batch_id"] == b_paused
        assert v2_p["selected_batch_id"] == b_paused
        assert v2_p["active_batch"]["error_code"] == "APP_SHUTDOWN"
        assert all(t["batch_id"] == b_paused for t in v2_p["tasks"])
        assert v2_p["current_task"] is not None and v2_p["current_task"]["batch_id"] == b_paused

        # Mod status distinction: m2 has prior committed archive + latest task FAILED
        mods_by_id = {m["mod_id"]: m for m in v2["game_mods"]}
        assert mods_by_id[m1]["cloud_state"] == "backed_up"
        assert mods_by_id[m2]["cloud_state"] == "backed_up_update_failed"
        assert mods_by_id[m2]["has_committed"] is True
        assert mods_by_id[m2]["last_backup_at"] is not None
        assert mods_by_id[m2]["version_ref"]
        assert mods_by_id[m2]["archive_bytes"] > 0
        assert mods_by_id[m2]["error_code"] == "REMOTE_VERIFY_FAILED"
        assert mods_by_id[m3]["cloud_state"] == "pending"

        # KPI counts consistent
        assert v2["game"]["local_total"] == 3
        assert v2["game"]["backed_up_count"] == 2
        assert v2["game"]["pending_count"] == 1
        assert v2["game"]["failed_count"] == 1

        # Filters: backed_up includes m1 + m2; failed includes m2
        v2_bu = cloud_state(bridge, {"app_id": 480, "mod_status": "backed_up"})["v2"]
        assert {m["mod_id"] for m in v2_bu["game_mods"]} == {m1, m2}
        v2_fl = cloud_state(bridge, {"app_id": 480, "mod_status": "failed"})["v2"]
        assert {m["mod_id"] for m in v2_fl["game_mods"]} == {m2}

        # Failed Management independently lists m2 from ended PARTIAL batch
        assert any(ft["mod_id"] == m2 and ft["batch_id"] == b_partial for ft in v2["failed_tasks"])

        # End both remaining active batches -> active_batch is None, tasks == [], current_task is None, history_batches has all 5
        store.request_stop("account", b_running, cancel=True)
        run.checkpoint()
        store.request_stop("account", b_paused, cancel=True)
        assert _count_backup_batches(store.path) == 5

        v2_empty = cloud_state(bridge, {"app_id": 480})["v2"]
        assert v2_empty["active_batches"] == []
        assert v2_empty["active_batch"] is None
        assert v2_empty["selected_batch"] is None
        assert v2_empty["selected_batch_id"] == ""
        assert v2_empty["tasks"] == []
        assert v2_empty["task_total"] == 0
        assert v2_empty["current_task"] is None
        assert len(v2_empty["history_batches"]) == 5
        assert {b["batch_id"] for b in v2_empty["history_batches"]} == {
            b_completed, b_partial, b_cancelled, b_paused, b_running
        }
    finally:
        ctrl.stop()
        ctrl.idle(5)
