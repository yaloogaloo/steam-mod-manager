"""Isolated Stage 2+3 vertical slice through the production business layer."""

from contextlib import closing
import ctypes
from ctypes import wintypes
import hashlib
import json
from io import BytesIO
from pathlib import Path
import os
import subprocess
import sys
from threading import Event
import time
from zipfile import ZipFile

import pytest

from core.db_manager import DatabaseManager
from services.business_resources import BusinessResources
from services.cloud_backup.batch_store import BatchError
from services.cloud_backup.controller import Controller
from services.cloud_backup.repository_v2 import TransferBlocked, TransferError
from services.mutation_context import activate_test_context
from tests.test_cloud_backup import FakeDrive, make_mod, worlds


def zipped(name, payload):
    buffer = BytesIO()
    with ZipFile(buffer, "w") as archive:
        archive.writestr(name, payload)
    return buffer.getvalue()


class ControlledDrive(FakeDrive):
    namespace = "stage23-fixture"

    def __init__(self):
        super().__init__()
        self.on_upload = lambda *_: None
        self.archive_puts = []

    def upload(self, path, metadata, file_id, url, persist, progress):
        kind = metadata["appProperties"]["type"]
        self.on_upload(kind, path)
        row = super().upload(path, metadata, file_id, url, persist, progress)
        if kind == "archive":
            self.archive_puts.append(file_id)
        return row


def engine(source, drive, *, lease_seconds=30):
    return Controller(source).stage23_engine(
        drive_factory=lambda _, cancelled: drive, lease_seconds=lease_seconds)


def _contents(root):
    return {path.relative_to(root).as_posix(): path.read_bytes() for path in root.rglob("*") if path.is_file()}


def test_full_game_with_failure_retry_history_and_restore(worlds, tmp_path):
    source, _ = worlds
    cases = [
        ("Steam directory", "steam", {"Data/deep/mod.ini": b"steam"}, False),
        ("Nexus optional", "nexus", {"Main.zip": zipped("main.bin", b"main"),
                                     "Optional.zip": zipped("optional.txt", b"optional")}, True),
        ("GitHub release", "github", {"release.zip": zipped("release.txt", b"release")}, True),
        ("GitHub source", "github", {"source.zip": zipped("src/code.py", b"source")}, True),
        ("Other", "other", {"Data/loose.cfg": b"other"}, False),
    ]
    originals = {}
    for title, platform, files, listed in cases:
        uid, _, _ = make_mod(source, title, platform, files, listed=listed)
        originals[uid] = files
    make_mod(source, "Waiting game", "steam", {"different.txt": b"waiting"}, app=900, listed=False)
    _, _, _ = make_mod(source, "Mixed game", "other", {"Original.zip": zipped("base.txt", b"base"),
                                                       "Loose/Config.txt": b"mixed"}, app=-1)
    drive = ControlledDrive()
    first = engine(source, drive)
    second = engine(source, drive)
    batch_id = first.store.create("account", 480, "main")
    waiting = first.store.create("account", 900, "waiting")
    mixed = first.store.create("account", -1, "mixed")
    scanned = []

    def fail_one(kind, _):
        if kind == "archive":
            assert second.run_next("account") is None
            assert first.store.batch(waiting)["state"] == "QUEUED"
            scanned.append(kind)
            if len(scanned) == 2:
                raise TransferError("synthetic isolated failure", code="REMOTE_VERIFY_FAILED")

    drive.on_upload = fail_one
    partial = first.run_next("account")
    assert partial["batch_id"] == batch_id and partial["state"] == "PARTIAL"
    assert partial["manifest_state"] == "VERIFIED"
    failed = next(row for row in first.store.tasks(batch_id) if row["task_state"] == "FAILED")
    assert len(drive.archive_puts) == 4
    assert len(list(first.work.glob("*.zip"))) == 1
    initial_events = first.store.events(batch_id)
    assert any(row["new_state"] == "MANIFEST_COMMITTING" for row in initial_events)
    assert {row["new_state"] for row in initial_events}.issuperset(
        {"PACKAGING", "VERIFYING", "UPLOADING", "REMOTE_VERIFYING", "COMMITTING"})
    assert first.manifest("account", partial["game_key"], partial["manifest_ref"])["batch_id"] == batch_id

    drive.on_upload = lambda *_: None
    first.store.resume("account", batch_id, retry_failed=True, task_ids=[failed["task_id"]])
    restarted = engine(source, drive)
    outcome = restarted.run_next("account")
    assert outcome["state"] == "COMPLETED" and outcome["manifest_ref"] != partial["manifest_ref"]
    assert len(drive.archive_puts) == 5 and len(set(drive.archive_puts)) == 5
    assert not list(first.work.glob("*.zip"))
    retried_events = restarted.store.events(batch_id)[len(initial_events):]
    assert not any(row["task_id"] == failed["task_id"] and row["new_state"] == "PACKAGING" for row in retried_events)
    assert len(restarted.history("account", outcome["game_key"])) == 2
    manifest = restarted.manifest("account", outcome["game_key"], outcome["manifest_ref"])
    for row in manifest["tasks"]:
        directory = tmp_path / ("r" + str(row["task_id"]))
        restored = restarted.restore_version("account", outcome["game_key"], row["mod_uuid"],
                                             row["version_ref"], directory)
        assert _contents(restored) == originals[row["mod_uuid"]]
    assert restarted.run_next("account")["batch_id"] == waiting
    mixed_done = restarted.run_next("account")
    assert mixed_done["batch_id"] == mixed and mixed_done["state"] == "COMPLETED"
    assert len(drive.archive_puts) == 7


def test_manifest_retry_keeps_verified_mod_and_remote_loss_is_an_error(worlds):
    source, _ = worlds
    make_mod(source, "Loose", "steam", {"file.txt": b"bytes"}, listed=False)
    drive = ControlledDrive()
    service = engine(source, drive)
    batch_id = service.store.create("account", 480, "manifest")

    def fault(kind, _):
        if kind == "manifest":
            raise TransferBlocked("synthetic quota", code="QUOTA_EXHAUSTED")

    drive.on_upload = fault
    blocked = service.run_next("account")
    assert blocked["state"] == "BLOCKED" and blocked["error_code"] == "QUOTA_EXHAUSTED"
    assert blocked["manifest_state"] == "COMMITTING" and not blocked["manifest_ref"]
    assert service.store.tasks(batch_id)[0]["task_state"] == "COMPLETED"
    assert len(drive.archive_puts) == 1
    drive.on_upload = lambda *_: None
    restarted = engine(source, drive)
    restarted.store.resume("account", batch_id)
    done = restarted.run_next("account")
    assert done["state"] == "COMPLETED" and len(drive.archive_puts) == 1
    del drive.rows[drive.archive_puts[0]]
    with pytest.raises(TransferError) as error:
        restarted.manifest("account", done["game_key"], done["manifest_ref"])
    assert error.value.code == "REMOTE_OBJECT_MISSING"
    assert restarted.history("account", done["game_key"])[0]["recoverability"] == "UNVERIFIED"


def test_invalid_cache_is_rebuilt_for_a_jar_payload(worlds):
    from io import BytesIO
    from zipfile import ZipFile, ZipInfo
    source, _ = worlds
    jar = BytesIO()
    with ZipFile(jar, "w") as archive:
        entry = ZipInfo("com/megacrit/cardcrawl/mod.class")
        entry.create_system = 0
        entry.external_attr = (0o120777 << 16) | 0x400
        archive.writestr(entry, b"cafebabe")
    make_mod(source, "BaseMod", "steam", {"BaseMod.jar": jar.getvalue()}, app=646570, listed=False)
    drive = ControlledDrive()
    service = engine(source, drive)
    batch_id = service.store.create("account", 646570, "sts")
    batch = service.store.batch(batch_id)
    task, = service.store.tasks(batch_id)
    archive_id = service._local_archive_id(batch, task)
    stale = service.work / f"{archive_id}.zip"
    stale.parent.mkdir(parents=True, exist_ok=True)
    stale.write_bytes(b"")
    (service.work / f"{archive_id}.json").write_text("{", encoding="utf-8")
    done = service.run_next("account")
    assert done["state"] == "COMPLETED"
    uploaded = drive.bytes[drive.archive_puts[-1]]
    assert uploaded.startswith(b"PK")
    with ZipFile(BytesIO(uploaded)) as archive:
        payload = archive.read("payload/BaseMod.jar")
    assert payload == jar.getvalue()
    assert not list(service.work.glob("*.zip"))


def test_pause_cancel_and_corrupt_staging(worlds):
    source, _ = worlds
    make_mod(source, "Loose", "steam", {"file.txt": b"bytes"}, listed=False)
    drive = ControlledDrive()
    service = engine(source, drive)
    batch_id = service.store.create("account", 480, "pause")

    def pause(kind, _):
        if kind == "archive":
            service.store.request_stop("account", batch_id)
            from services.cloud_backup.google_drive import check_cancel
            # The actual worker observes it at the next checkpoint.
            time.sleep(.22)
            check_cancel(drive.cancelled)

    drive.on_upload = pause
    paused = service.run_next("account")
    assert paused["state"] == "PAUSED"
    (archive,) = service.work.glob("*.zip")
    archive.write_bytes(b"corrupt")
    drive.on_upload = lambda *_: None
    service.store.resume("account", batch_id)
    recovered = service.run_next("account")
    assert recovered["state"] == "COMPLETED"
    assert not list(service.work.glob("*.zip"))
    uploaded = drive.bytes[drive.archive_puts[-1]]
    assert uploaded.startswith(b"PK") and b"corrupt" not in uploaded[:16]
    another = service.store.create("account", 480, "cancel")
    service.store.request_stop("account", another, cancel=True)
    assert service.run_next("account") is None
    assert service.store.batch(another)["state"] == "CANCELLED"


def _crash_worker(root, ready):
    activate_test_context([root.parent])
    with closing(DatabaseManager.open_existing(root / "data/mod_manager.db", read_only=False)) as db:
        source = BusinessResources(root, db)
        drive = ControlledDrive()
        service = engine(source, drive, lease_seconds=.45)

        def stop_at_upload(kind, _):
            if kind == "archive":
                ready.write_text(str(os.getpid()), encoding="ascii")
                Event().wait(16)

        drive.on_upload = stop_at_upload
        service.run_next("account")


def test_killed_worker_reuses_sealed_zip_and_rejects_old_epoch(worlds, tmp_path):
    source, _ = worlds
    make_mod(source, "Crash fixture", "steam", {"file.txt": b"on disk"}, listed=False)
    service = engine(source, ControlledDrive(), lease_seconds=.45)
    batch_id = service.store.create("account", 480, "kill")
    ready = tmp_path / "ready"
    project = Path(__file__).resolve().parents[1]
    command = [sys.executable, "-B", str(Path(__file__).resolve()), str(source.root), str(ready)]
    with (tmp_path / "child.log").open("w", encoding="utf-8") as output:
        worker = subprocess.Popen(command, cwd=project, stdout=output, stderr=output,
                                  env=dict(os.environ, PYTHONPATH=str(project)))
        try:
            deadline = time.monotonic() + 12
            while not ready.exists() and worker.poll() is None and time.monotonic() < deadline:
                time.sleep(.04)
            assert ready.exists(), (tmp_path / "child.log").read_text(encoding="utf-8")
            assert service.run_next("account") is None
        finally:
            if worker.poll() is None:
                worker.kill()
            worker.wait(timeout=5)

    before = service.store.batch(batch_id)
    assert len(list(service.work.glob("*.zip"))) == 1
    end = time.monotonic() + 4
    while service.store.batch(batch_id)["state"] == "RUNNING" and time.monotonic() < end:
        assert service.run_next("account") is None
        time.sleep(.04)
    assert service.store.batch(batch_id)["state"] == "PAUSED"
    service.store.resume("account", batch_id)
    with pytest.raises(BatchError, match="本次运行已经结束"):
        service.store._intent(before["run_epoch"], "late", {"id": "stale"})
    done = service.run_next("account")
    assert done["state"] == "COMPLETED" and done["run_epoch"] != before["run_epoch"]
    events = service.store.events(batch_id)
    assert sum(event["new_state"] == "PACKAGING" for event in events) == 1


@pytest.mark.skipif(os.environ.get("SMM_STAGE23_SCALE_1000") != "1", reason="Opt-in 1000-mod scale test")
def test_1000_mod_game_scale_and_retry_cost(worlds, tmp_path):
    from services.cloud_backup.archive_v2 import build_archive
    from services.cloud_backup.assets import inventory

    source, _ = worlds
    payload = (b"SMM-STAGE23-SCALE-PAYLOAD-" * 160)[:4096]
    total_source_bytes = 0
    for i in range(1000):
        make_mod(source, f"ScaleMod-{i:04d}", "steam", {f"data/mod_{i:04d}.bin": payload}, listed=False)
        total_source_bytes += len(payload)

    drive = ControlledDrive()
    service = engine(source, drive, lease_seconds=60)
    db_path = service.store.path
    db_before = db_path.stat().st_size if db_path.exists() else 0

    t_scan0 = time.perf_counter()
    scanned = inventory(service.resources.db, service.library, app_id=480, for_archive=True)
    scan_s = time.perf_counter() - t_scan0
    assert len(scanned) == 1000

    # Measure isolated SHA-256 baseline throughput
    t_sha0 = time.perf_counter()
    h = hashlib.sha256()
    for _ in range(2500):
        h.update(payload)
    _ = h.hexdigest()
    sha_s = max(time.perf_counter() - t_sha0, 1e-6)
    sha_mb_s = (len(payload) * 2500 / (1024 * 1024)) / sha_s

    batch_id = service.store.create("account", 480, "scale-1000")
    fail_once = {"done": False, "count": 0}
    total_archive_bytes = {"n": 0}
    max_temp_bytes = {"n": 0}
    upload_time = {"s": 0.0}

    orig_upload = drive.upload

    def timed_upload(path, metadata, file_id, url, persist, progress):
        t_u0 = time.perf_counter()
        try:
            return orig_upload(path, metadata, file_id, url, persist, progress)
        finally:
            upload_time["s"] += time.perf_counter() - t_u0

    drive.upload = timed_upload

    def on_upload(kind, path):
        if kind == "archive":
            size = Path(path).stat().st_size
            total_archive_bytes["n"] += size
            cur_temp = sum(p.stat().st_size for p in service.work.rglob("*") if p.is_file())
            if cur_temp > max_temp_bytes["n"]:
                max_temp_bytes["n"] = cur_temp
            fail_once["count"] += 1
            if fail_once["count"] == 500 and not fail_once["done"]:
                fail_once["done"] = True
                raise TransferError("synthetic scale failure at 500", code="REMOTE_VERIFY_FAILED")

    drive.on_upload = on_upload
    t_run0 = time.perf_counter()
    partial = service.run_next("account")
    run_s = time.perf_counter() - t_run0
    assert partial["state"] == "PARTIAL"
    assert len(drive.archive_puts) == 999
    failed = next(row for row in service._tasks(batch_id) if row["task_state"] == "FAILED")

    drive.on_upload = lambda *_: None
    service.store.resume("account", batch_id, retry_failed=True, task_ids=[failed["task_id"]])
    t_retry0 = time.perf_counter()
    done = service.run_next("account")
    retry_s = time.perf_counter() - t_retry0
    assert done["state"] == "COMPLETED"
    assert len(drive.archive_puts) == 1000

    manifest = service.manifest("account", done["game_key"], done["manifest_ref"])
    assert len(manifest["tasks"]) == 1000
    t_restore0 = time.perf_counter()
    for row in manifest["tasks"][:50]:
        service.restore_version("account", done["game_key"], row["mod_uuid"], row["version_ref"],
                                tmp_path / f"restore_{row['task_id']}")
    restore_s = time.perf_counter() - t_restore0

    class _PMC(ctypes.Structure):
        _fields_ = [
            ("cb", wintypes.DWORD), ("PageFaultCount", wintypes.DWORD),
            ("PeakWorkingSetSize", ctypes.c_size_t), ("WorkingSetSize", ctypes.c_size_t),
            ("QuotaPeakPagedPoolUsage", ctypes.c_size_t), ("QuotaPagedPoolUsage", ctypes.c_size_t),
            ("QuotaPeakNonPagedPoolUsage", ctypes.c_size_t), ("QuotaNonPagedPoolUsage", ctypes.c_size_t),
            ("PagefileUsage", ctypes.c_size_t), ("PeakPagefileUsage", ctypes.c_size_t),
        ]

    pmc = _PMC()
    pmc.cb = ctypes.sizeof(_PMC)
    ctypes.windll.kernel32.GetCurrentProcess.restype = wintypes.HANDLE
    ctypes.windll.psapi.GetProcessMemoryInfo.argtypes = [wintypes.HANDLE, ctypes.POINTER(_PMC), wintypes.DWORD]
    ctypes.windll.psapi.GetProcessMemoryInfo(ctypes.windll.kernel32.GetCurrentProcess(), ctypes.byref(pmc), pmc.cb)
    db_after = db_path.stat().st_size

    metrics = {
        "mods": 1000,
        "scan_seconds": round(scan_s, 3),
        "scan_mods_per_sec": round(1000 / max(scan_s, 1e-6), 1),
        "e2e_run_seconds": round(run_s, 3),
        "e2e_mods_per_sec": round(1000 / max(run_s, 1e-6), 1),
        "total_source_bytes": total_source_bytes,
        "total_archive_bytes": total_archive_bytes["n"],
        "compression_ratio": round(total_archive_bytes["n"] / max(total_source_bytes, 1), 3),
        "sha256_mb_per_sec": round(sha_mb_s, 1),
        "fakedrive_upload_seconds": round(upload_time["s"], 3),
        "fakedrive_upload_mods_per_sec": round(1000 / max(upload_time["s"], 1e-6), 1),
        "restore_50_mods_seconds": round(restore_s, 3),
        "restore_mods_per_sec": round(50 / max(restore_s, 1e-6), 1),
        "peak_working_set_mb": round(pmc.PeakWorkingSetSize / (1024 * 1024), 2),
        "peak_temp_disk_bytes": max_temp_bytes["n"],
        "db_before_bytes": db_before,
        "db_after_bytes": db_after,
        "db_growth_bytes": db_after - db_before,
        "retry_1_failed_mod_seconds": round(retry_s, 3),
        "retry_archive_puts_total": len(drive.archive_puts),
    }
    out = Path(__file__).resolve().parents[1] / "_tmp" / "agent_runs" / "stage23_takeover" / "scale_1000_metrics.json"
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(metrics, indent=2), encoding="utf-8")


_REFUSED = "任务当前状态不允许此操作。"


def _retry_selected(service, batch_id, task_ids):
    try:
        service.retry_failed("account", batch_id, task_ids=list(task_ids))
    except BatchError as exc:
        assert str(exc) != _REFUSED
        raise


def _fail_packs(monkeypatch, limit):
    import services.cloud_backup.pipeline as pipeline
    from services.cloud_backup.archive_v2 import ArchiveError

    real = pipeline.build_archive
    calls = {"n": 0}

    def fail_first(*args, **kwargs):
        calls["n"] += 1
        if calls["n"] <= limit:
            raise ArchiveError("ARCHIVE_INVALID", "synthetic sealed cache is unusable")
        return real(*args, **kwargs)

    monkeypatch.setattr(pipeline, "build_archive", fail_first)
    return calls


def _invalid_batch(source, drive, monkeypatch):
    payloads = {}
    for index in range(3):
        name = f"piece-{index}.txt"
        body = f"payload-{index}".encode()
        payloads[name] = body
        make_mod(source, f"Invalid {index}", "steam", {name: body}, listed=False)
    service = engine(source, drive)
    batch_id = service.store.create("account", 480, "rearchive-all")
    calls = _fail_packs(monkeypatch, 3)
    failed = service.run_next("account")
    assert failed["state"] == "FAILED"
    tasks = service.store.tasks(batch_id)
    assert [row["error_code"] for row in tasks] == ["ARCHIVE_INVALID"] * 3
    batch = service.store.batch(batch_id)
    stale = []
    for task in tasks:
        archive_id = service._local_archive_id(batch, task)
        zip_path = service.work / f"{archive_id}.zip"
        zip_path.write_bytes(b"STALE")
        (service.work / f"{archive_id}.json").write_text("{", encoding="utf-8")
        stale.append(zip_path)
    return service, batch_id, tasks, stale, payloads, calls


def test_batch_retry_repacks_every_selected_invalid_archive(worlds, monkeypatch):
    source, _ = worlds
    drive = ControlledDrive()
    service, batch_id, tasks, stale, payloads, calls = _invalid_batch(source, drive, monkeypatch)
    ids = [row["task_id"] for row in tasks]
    # The failure tab used to post one retry per selected row. After the first
    # row the batch is already queued, and the rest must still be accepted.
    _retry_selected(service, batch_id, [ids[0]])
    assert service.store.batch(batch_id)["state"] == "QUEUED"
    _retry_selected(service, batch_id, ids[1:])
    assert service.store.batch(batch_id)["state"] == "QUEUED"
    assert [row["task_state"] for row in service.store.tasks(batch_id)] == ["PENDING"] * 3
    assert all(not path.exists() for path in stale)
    done = service.run_next("account")
    assert done["state"] == "COMPLETED"
    assert calls["n"] == 6
    assert len(drive.archive_puts) == 3
    found = set()
    for file_id in drive.archive_puts:
        blob = drive.bytes[file_id]
        assert blob.startswith(b"PK") and blob != b"STALE"
        with ZipFile(BytesIO(blob)) as archive:
            for info in archive.infolist():
                data = archive.read(info)
                for name, body in payloads.items():
                    if data == body:
                        found.add(name)
    assert found == set(payloads)


def test_batch_retry_appends_invalid_tasks_while_another_is_running(worlds, monkeypatch):
    source, _ = worlds
    drive = ControlledDrive()
    service, batch_id, tasks, stale, _payloads, _calls = _invalid_batch(source, drive, monkeypatch)
    ids = [row["task_id"] for row in tasks]
    _retry_selected(service, batch_id, [ids[0]])
    with service.scheduler.claim_next("account") as run:
        active = run.next_task()
        assert active["task_id"] == ids[0]
        assert service.store.batch(batch_id)["state"] == "RUNNING"
        _retry_selected(service, batch_id, ids[1:])
        assert service.store.batch(batch_id)["state"] == "RUNNING"
        states = {row["task_id"]: row["task_state"] for row in service.store.tasks(batch_id)}
        assert states[ids[0]] == "SCANNING"
        assert states[ids[1]] == "PENDING" and states[ids[2]] == "PENDING"
    assert all(not path.exists() for path in stale)


if __name__ == "__main__":
    _crash_worker(Path(sys.argv[1]), Path(sys.argv[2]))
