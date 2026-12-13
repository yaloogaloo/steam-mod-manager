"""Contract tests for unified single-task retry, single-task cancel, and Cloud Backup UI polish."""

from pathlib import Path

from services.cloud_backup.controller import Controller
from tests.test_cloud_backup import FakeDrive, make_mod, worlds

REPO_ROOT = Path(__file__).resolve().parents[1]


def _engine(source):
    drive = FakeDrive()
    return Controller(source).stage23_engine(drive_factory=lambda _, cancelled: drive, lease_seconds=30)


def test_single_retry_resets_archive_invalid_error_and_paused_batch(worlds):
    source, _ = worlds
    make_mod(source, "Alpha", "steam", {"a.txt": b"alpha"})
    make_mod(source, "Beta", "steam", {"b.txt": b"beta"})
    make_mod(source, "Gamma", "steam", {"c.txt": b"gamma"})
    svc = _engine(source)
    batch_id = svc.store.create("acct", 480, "req-retry-states")
    tasks = svc.store.tasks(batch_id)
    assert len(tasks) == 3

    batch = svc.store.batch(batch_id)
    stale_zip = svc.work / (svc._local_archive_id(batch, tasks[0]) + ".zip")
    stale_zip.parent.mkdir(parents=True, exist_ok=True)
    stale_zip.write_bytes(b"corrupt-zip")

    with svc.store.transaction() as conn:
        conn.execute(
            "UPDATE backup_tasks SET task_state='FAILED', error_code='ARCHIVE_INVALID', "
            "checkpoint='upload:123', confirmed_bytes=123 WHERE task_id=?",
            (tasks[0]["task_id"],),
        )
        conn.execute(
            "UPDATE backup_tasks SET task_state='PAUSED', error_code='ARCHIVE_INVALID' WHERE task_id=?",
            (tasks[1]["task_id"],),
        )
        conn.execute(
            "UPDATE backup_tasks SET task_state='FAILED', error_code='NETWORK_ERROR' WHERE task_id=?",
            (tasks[2]["task_id"],),
        )
        conn.execute("UPDATE backup_batches SET state='PAUSED' WHERE batch_id=?", (batch_id,))

    for t in tasks:
        svc.retry_failed("acct", batch_id, task_ids=[t["task_id"]])

    assert not stale_zip.exists()
    refreshed = {t["task_id"]: t for t in svc.store.tasks(batch_id)}
    for t in tasks:
        row = refreshed[t["task_id"]]
        assert row["task_state"] == "PENDING"
        assert row["error_code"] == ""
        assert row["checkpoint"] == ""
        assert int(row["confirmed_bytes"] or 0) == 0
    assert svc.store.batch(batch_id)["state"] == "QUEUED"


def test_single_retry_allows_repeated_retries_like_update(worlds):
    source, _ = worlds
    make_mod(source, "Alpha", "steam", {"a.txt": b"alpha"})
    svc = _engine(source)
    batch_id = svc.store.create("acct", 480, "req-repeat")
    tid = svc.store.tasks(batch_id)[0]["task_id"]

    for _ in range(3):
        with svc.store.transaction() as conn:
            conn.execute(
                "UPDATE backup_tasks SET task_state='FAILED', error_code='ARCHIVE_INVALID' WHERE task_id=?",
                (tid,),
            )
            conn.execute("UPDATE backup_batches SET state='FAILED' WHERE batch_id=?", (batch_id,))
        svc.retry_failed("acct", batch_id, task_ids=[tid])
        assert svc.store.tasks(batch_id)[0]["task_state"] == "PENDING"
        assert svc.store.batch(batch_id)["state"] == "QUEUED"


def test_cancel_single_task_cleans_staging_and_recomputes_batch(worlds):
    source, _ = worlds
    make_mod(source, "Alpha", "steam", {"a.txt": b"alpha"})
    make_mod(source, "Beta", "steam", {"b.txt": b"beta"})
    svc = _engine(source)
    batch_id = svc.store.create("acct", 480, "req-cancel-one")
    tasks = svc.store.tasks(batch_id)
    batch = svc.store.batch(batch_id)
    staging = svc.work / (svc._local_archive_id(batch, tasks[0]) + ".zip")
    staging.parent.mkdir(parents=True, exist_ok=True)
    staging.write_bytes(b"partial")

    svc.cancel_task("acct", batch_id, tasks[0]["task_id"])
    assert not staging.exists()
    states = {t["task_id"]: t["task_state"] for t in svc.store.tasks(batch_id)}
    assert states[tasks[0]["task_id"]] == "CANCELLED"
    assert states[tasks[1]["task_id"]] == "PENDING"
    assert svc.store.batch(batch_id)["state"] == "QUEUED"

    svc.cancel_task("acct", batch_id, tasks[1]["task_id"])
    assert svc.store.batch(batch_id)["state"] == "CANCELLED"


def test_cloud_backup_ui_polish_contracts():
    js = (REPO_ROOT / "frontend" / "web" / "cloud_backup.js").read_text(encoding="utf-8")
    css = (REPO_ROOT / "frontend" / "web" / "cloud_backup.css").read_text(encoding="utf-8")
    assert "data-v2-cancel-task" in js
    assert "v2-cancel-task" in js
    assert "MB/s" in js
    assert "新增未备份" in js and "失败重传" in js and "内容已变更" in js
    assert "#cloud-space #v2-failed-sheet" in css and "padding-right: 16px" in css
    assert "border-radius: var(--radius-badge)" in css and "border: none; box-shadow: none;" in css
