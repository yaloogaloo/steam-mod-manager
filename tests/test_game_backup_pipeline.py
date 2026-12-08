"""Isolated Stage 2+3 vertical slice through the production business layer."""

from contextlib import closing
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
    failed = service.run_next("account")
    assert failed["state"] == "FAILED" and failed["manifest_state"] == "VERIFIED"
    assert not list(service.work.glob("*.zip"))
    task, = service.store.tasks(batch_id)
    assert task["error_code"] in {"VERIFY_FAILED", "ARCHIVE_INVALID"}
    service.store.resume("account", batch_id, retry_failed=True, task_ids=[task["task_id"]])
    assert service.run_next("account")["state"] == "COMPLETED"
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


if __name__ == "__main__":
    _crash_worker(Path(sys.argv[1]), Path(sys.argv[2]))
