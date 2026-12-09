"""Wave 2 P0-03 tests: graceful shutdown during active backup, cooperative APP_SHUTDOWN pause,
resumable recovery, startup crash reconciliation, Drive abort, and Bridge shutdown readiness."""
from __future__ import annotations

from contextlib import closing
import json
from pathlib import Path
from threading import Event
import time

import pytest
import requests

from services.cloud_backup.batch_store import ERROR_REASONS, TASK_PHASES
from services.cloud_backup.cloud_auth import CloudCancelled
from services.cloud_backup.controller import Controller
from services.cloud_backup.google_drive import Drive, check_cancel
from tests.test_cloud_backup import FakeDrive, make_mod, worlds


class _AbortableFakeDrive(FakeDrive):
    namespace = "p0-03-shutdown"

    def __init__(self):
        super().__init__()
        self.abort_event = Event()
        self.archive_uploads: list[tuple[str, int]] = []
        self.partial_store: dict[str, bytearray] = {}
        self.partial_urls: dict[str, str] = {}
        self.on_archive_upload = None

    def abort(self):
        self.abort_event.set()
        try:
            self.session.close()
        except Exception:
            pass

    def upload(self, path, metadata, file_id, url, persist, progress):
        check_cancel(self.cancelled)
        kind = metadata["appProperties"]["type"]
        if kind == "archive" and self.on_archive_upload is not None:
            return self.on_archive_upload(self, path, metadata, file_id, url, persist, progress)
        row = super().upload(path, metadata, file_id, url, persist, progress)
        if kind == "archive":
            self.archive_uploads.append((metadata["appProperties"]["asset"], 0))
        return row


def _slot_row(store):
    with closing(store._connect()) as conn:
        return dict(conn.execute("SELECT * FROM backup_execution_slot WHERE slot_id=1").fetchone())


@pytest.mark.parametrize("target_phase", TASK_PHASES)
def test_shutdown_during_every_phase_pauses_cleanly_and_releases_slot(worlds, target_phase):
    source, _ = worlds
    make_mod(source, "ShutdownMod", "steam", {"Data/mod.bin": b"x" * 8192}, listed=False)
    drive = _AbortableFakeDrive()
    entered = Event()
    release = Event()

    ctrl = Controller(
        source,
        v2_enabled=True,
        v2_drive_factory=lambda _acct, _cancelled: drive,
    )
    ctrl.account = "account"
    engine = ctrl._v2_engine()
    batch_id = engine.store.create("account", 480, f"shutdown-{target_phase}")

    orig_next_task = engine.store._next_task
    orig_phase = engine.store._phase

    def _hook_next_task(epoch):
        task, active = orig_next_task(epoch)
        if target_phase == "SCANNING" and task is not None and not entered.is_set():
            entered.set()
            release.wait(3.0)
        return task, active

    def _hook_phase(epoch, task_id, phase):
        orig_phase(epoch, task_id, phase)
        if phase == target_phase and not entered.is_set():
            entered.set()
            release.wait(3.0)

    engine.store._next_task = _hook_next_task
    engine.store._phase = _hook_phase

    ctrl._v2_start_worker()
    try:
        assert entered.wait(5.0), f"worker never reached {target_phase}"

        t0 = time.monotonic()
        ctrl.stop()
        release.set()
        assert ctrl.idle(3.0), f"_v2_worker did not exit within 3s during {target_phase}"
        elapsed = time.monotonic() - t0
        assert elapsed < 3.0
    finally:
        release.set()
        ctrl.stop()
        ctrl.idle(3.0)

    batch = engine.store.batch(batch_id)
    assert batch["state"] == "PAUSED"
    assert batch["state"] != "CANCELLED"
    assert batch["error_code"] == "APP_SHUTDOWN"
    assert batch["error_reason"] == ERROR_REASONS["APP_SHUTDOWN"]

    tasks = engine.store.tasks(batch_id)
    assert len(tasks) == 1
    task = tasks[0]
    assert task["task_state"] == "PAUSED"
    assert task["current_phase"] == target_phase
    cp = json.loads(task["checkpoint"])
    assert cp["reason"] == "APP_SHUTDOWN"
    assert cp["phase"] == target_phase
    assert isinstance(cp["confirmed_bytes"], int)
    assert isinstance(cp["paused_at"], (int, float))

    slot = _slot_row(engine.store)
    assert slot["batch_id"] is None
    assert slot["run_epoch"] is None


def test_shutdown_aborts_blocking_upload_and_resumes_without_reupload(worlds):
    source, _ = worlds
    uid_a, _, _ = make_mod(source, "ModA", "steam", {"a.bin": b"A" * 4096}, listed=False)
    uid_b, _, _ = make_mod(source, "ModB", "steam", {"b.bin": b"B" * 16384}, listed=False)

    drive = _AbortableFakeDrive()
    b_uploading = Event()
    partial_offset_holder = {}
    resumed_offsets = []

    def _chunked_archive_upload(drv, path, metadata, file_id, url, persist, progress):
        name = str(metadata.get("name") or "")
        asset_key = metadata["appProperties"]["asset"]
        raw = Path(path).read_bytes()
        if name.startswith("ModA--"):
            drv.archive_uploads.append(("ModA", 0))
            return FakeDrive.upload(drv, path, metadata, file_id, url, persist, progress)

        # Mod B: resumable two-part upload
        session_url = url or f"https://www.googleapis.com/upload/drive/v3/files?upload_id={file_id}"
        if not url:
            persist(session_url)
            drv.partial_store[session_url] = bytearray()
        buf = drv.partial_store.setdefault(session_url, bytearray())
        start_offset = len(buf)
        resumed_offsets.append(start_offset)
        progress(start_offset)

        if start_offset == 0:
            half = max(1, len(raw) // 2)
            buf.extend(raw[:half])
            partial_offset_holder["offset"] = half
            progress(half)
            b_uploading.set()
            # Simulate an in-flight blocking HTTP request aborted by Controller.stop() -> drive.abort()
            drv.abort_event.wait(5.0)
            if drv.cancelled():
                raise CloudCancelled("aborted during upload")
            raise RuntimeError("expected abort during upload")

        # Resumed upload: only transfer remaining bytes [start_offset:]
        buf.extend(raw[start_offset:])
        assert bytes(buf) == raw
        drv.archive_uploads.append(("ModB", start_offset))
        return FakeDrive.upload(drv, path, metadata, file_id, url, persist, progress)

    drive.on_archive_upload = _chunked_archive_upload

    ctrl1 = Controller(source, v2_enabled=True, v2_drive_factory=lambda _a, _c: drive)
    ctrl1.account = "account"
    engine1 = ctrl1._v2_engine()
    batch_id = engine1.store.create("account", 480, "resume-after-shutdown")
    ctrl1._v2_start_worker()
    try:
        assert b_uploading.wait(5.0), "Mod B never reached mid-upload"
        t0 = time.monotonic()
        ctrl1.stop()
        assert ctrl1.idle(3.0)
        assert (time.monotonic() - t0) < 3.0
    finally:
        drive.abort_event.set()
        ctrl1.stop()
        ctrl1.idle(3.0)

    batch = engine1.store.batch(batch_id)
    assert batch["state"] == "PAUSED"
    assert batch["error_code"] == "APP_SHUTDOWN"
    tasks = {t["mod_uuid"]: t for t in engine1.store.tasks(batch_id)}
    assert tasks[uid_a]["task_state"] == "COMPLETED"
    assert tasks[uid_b]["task_state"] == "PAUSED"
    assert tasks[uid_b]["current_phase"] == "UPLOADING"
    expected_offset = partial_offset_holder["offset"]
    assert tasks[uid_b]["confirmed_bytes"] == expected_offset
    cp = json.loads(tasks[uid_b]["checkpoint"])
    assert cp["reason"] == "APP_SHUTDOWN"
    assert cp["confirmed_bytes"] == expected_offset
    assert _slot_row(engine1.store)["batch_id"] is None

    # Simulate app restart with fresh Controller + resume
    drive.abort_event.clear()
    ctrl2 = Controller(source, v2_enabled=True, v2_drive_factory=lambda _a, _c: drive)
    ctrl2.account = "account"
    engine2 = ctrl2._v2_engine()
    engine2.store.resume("account", batch_id)
    finished = engine2.run_next("account")
    assert finished["state"] == "COMPLETED"

    # Zero re-upload of Mod A; Mod B resumed from confirmed remote offset
    a_uploads = [u for u in drive.archive_uploads if u[0] == "ModA"]
    b_uploads = [u for u in drive.archive_uploads if u[0] == "ModB"]
    assert len(a_uploads) == 1
    assert b_uploads == [("ModB", expected_offset)]
    assert resumed_offsets == [0, expected_offset]


def test_reconcile_startup_batches_recovers_crash_and_clears_slot_immediately(worlds):
    source, _ = worlds
    make_mod(source, "CrashMod", "steam", {"c.bin": b"C" * 1024}, listed=False)
    drive = _AbortableFakeDrive()
    ctrl = Controller(source, v2_enabled=True, v2_drive_factory=lambda _a, _c: drive)
    engine = ctrl._v2_engine()
    store = engine.store

    b_run = store.create("account", 480, "crash-running")
    b_cancel = store.create("account", 480, "crash-cancel")
    b_app = store.create("account", 480, "crash-appshutdown")

    # Simulate abnormal crash leaving b_run in RUNNING with active 30s lease & confirmed_bytes=12345
    now = time.time()
    with store.transaction() as conn:
        conn.execute(
            "UPDATE backup_batches SET state='RUNNING', run_epoch='ep-crash', started_at=? WHERE batch_id=?",
            (now, b_run),
        )
        conn.execute(
            "UPDATE backup_tasks SET task_state='UPLOADING', current_phase='UPLOADING', "
            "run_epoch='ep-crash', confirmed_bytes=12345 WHERE batch_id=?",
            (b_run,),
        )
        conn.execute(
            "UPDATE backup_execution_slot SET batch_id=?, run_epoch='ep-crash', heartbeat_at=?, lease_until=? "
            "WHERE slot_id=1",
            (b_run, now, now + 30.0),
        )
        conn.execute(
            "UPDATE backup_batches SET state='PAUSING', stop_action='CANCEL', run_epoch='ep-c' WHERE batch_id=?",
            (b_cancel,),
        )
        conn.execute(
            "UPDATE backup_batches SET state='PAUSING', stop_action='PAUSE', error_code='APP_SHUTDOWN', "
            "run_epoch='ep-a' WHERE batch_id=?",
            (b_app,),
        )

    # Fresh Controller startup reconciles automatically without waiting 30s
    ctrl2 = Controller(source, v2_enabled=True, v2_drive_factory=lambda _a, _c: drive)
    engine2 = ctrl2._v2_engine()

    r_run = engine2.store.batch(b_run)
    assert r_run["state"] == "PAUSED"
    assert r_run["error_code"] == "WORKER_LOST"
    t_run = engine2.store.tasks(b_run)[0]
    assert t_run["task_state"] == "PAUSED"
    assert t_run["current_phase"] == "UPLOADING"
    assert t_run["confirmed_bytes"] == 12345

    r_cancel = engine2.store.batch(b_cancel)
    assert r_cancel["state"] == "CANCELLED"
    assert engine2.store.tasks(b_cancel)[0]["task_state"] == "CANCELLED"

    r_app = engine2.store.batch(b_app)
    assert r_app["state"] == "PAUSED"
    assert r_app["error_code"] == "APP_SHUTDOWN"

    slot = _slot_row(engine2.store)
    assert slot["batch_id"] is None
    assert slot["run_epoch"] is None

    # Idempotent on second call
    assert engine2.store.reconcile_startup_batches() == []


def test_drive_abort_raises_cloud_cancelled_and_bridge_shutdown_defers_closed(worlds):
    source, _ = worlds
    closed_flag = Event()

    class _FakeSession:
        def request(self, *args, **kwargs):
            raise requests.ConnectionError("socket aborted on shutdown")

        def close(self):
            closed_flag.set()

    is_cancelled = Event()
    drv = Drive(_FakeSession(), cancelled=is_cancelled.is_set)
    drv.abort()
    assert closed_flag.is_set()

    is_cancelled.set()
    with pytest.raises(CloudCancelled):
        drv.request("GET", "https://www.googleapis.com/drive/v3/about")

    # Verify LibraryBridge.shutdown() only sets _closed=True when cloud_idle is True
    from frontend.library_adapter import LibraryAdapter
    from frontend.web_bridge import LibraryBridge

    adapter = LibraryAdapter(source.db, writable=True)
    bridge = LibraryBridge(adapter, resources=source)
    stop_called = []
    idle_results = [False, True]

    class _StubCloud:
        def stop(self):
            stop_called.append(True)

        def idle(self, timeout):
            assert timeout == 0.25
            return idle_results.pop(0)

    bridge.cloud = _StubCloud()
    assert bridge.shutdown() is False
    assert bridge._closed is False
    assert bridge.shutdown() is True
    assert bridge._closed is True
    assert len(stop_called) == 2
