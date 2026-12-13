"""「更新」 selects unbacked, failed, and changed Mods. A cloud archive keeps Deploy on."""
import shutil
import sqlite3

from services.cloud_backup.controller import Controller
from services.cloud_backup.current_index import library_cloud_flags
from services.cloud_backup.freshness import mark_local_content_changed
from services.mod_presence import deployment_capability
from tests.test_cloud_backup import make_mod, worlds

HINT = "本地源文件已清理，点击将从云端拉取归档部署"
MISSING = "本地源目录缺失，且无可用云端备份"


def _finish(store, batch_id, state, *, error_code=""):
    with sqlite3.connect(store.path) as conn:
        conn.execute(
            "UPDATE backup_tasks SET task_state=?, current_phase=?, error_code=? WHERE batch_id=?",
            (state, state, error_code, batch_id),
        )
        conn.execute("UPDATE backup_batches SET state=? WHERE batch_id=?", (state, batch_id))


def _ids(store, batch_id):
    with sqlite3.connect(store.path) as conn:
        rows = conn.execute(
            "SELECT mod_id FROM backup_tasks WHERE batch_id=? ORDER BY mod_id",
            (batch_id,),
        ).fetchall()
    return [row[0] for row in rows]


def test_update_selects_unbacked_failed_and_changed_mods(worlds):
    source, _ = worlds
    _, _, pending_id = make_mod(source, "PendingMod", "nexus", {"a.bin": b"pending"}, app=480)
    _, _, failed_id = make_mod(source, "FailedMod", "nexus", {"a.bin": b"failed"}, app=480)
    _, changed_root, changed_id = make_mod(
        source, "ChangedMod", "nexus", {"a.bin": b"old"}, app=480,
    )
    _, _, current_id = make_mod(source, "CurrentMod", "nexus", {"a.bin": b"current"}, app=480)
    _, missing_root, missing_id = make_mod(source, "MissingMod", "nexus", {"a.bin": b"gone"}, app=480)

    ctrl = Controller(source)
    try:
        store = ctrl._v2_engine().store
        _finish(store, store.create("account", 480, "req-failed", mod_ids=[failed_id], mode="selected"),
                "FAILED", error_code="ARCHIVE_INVALID")
        _finish(store, store.create("account", 480, "req-changed", mod_ids=[changed_id], mode="selected"),
                "COMPLETED")
        _finish(store, store.create("account", 480, "req-current", mod_ids=[current_id], mode="selected"),
                "COMPLETED")
        same = "a" * 64
        source.db.set_cloud_backup_tokens(
            changed_id, cloud_backed_up_hash=same, local_archive_token=same,
        )
        source.db.set_cloud_backup_tokens(
            current_id, cloud_backed_up_hash=same, local_archive_token=same,
        )
        (changed_root / "a.bin").write_bytes(b"replaced-zip")
        token = mark_local_content_changed(source.db, source.path("mod"), changed_id)
        assert token and token != same
        shutil.rmtree(missing_root)

        update_id = store.create("account", 480, "req-update", mode="update")
        selected = set(_ids(store, update_id))
        assert selected == {pending_id, failed_id, changed_id}
        assert current_id not in selected
        assert missing_id not in selected

        upload_id = store.create("account", 480, "req-upload", mode="upload")
        uploaded = set(_ids(store, upload_id))
        assert uploaded == {pending_id, failed_id, changed_id, current_id}
        assert missing_id not in uploaded
    finally:
        ctrl.stop()
        ctrl.idle(2)


def test_deleted_local_source_with_cloud_archive_stays_deployable(worlds):
    source, _ = worlds
    uid, root, mod_id = make_mod(source, "CloudOnly", "nexus", {"a.bin": b"archived"}, app=480)
    source.db.set_cloud_backup_tokens(
        mod_id, cloud_backed_up_hash="c" * 64, local_archive_token="c" * 64,
    )
    with source.db._conn:
        source.db._conn.execute(
            "UPDATE mods SET content_status='content_missing' WHERE mod_id=?",
            (mod_id,),
        )
    shutil.rmtree(root)

    flags = library_cloud_flags(source.db, mod_id, uid, str(root))
    assert flags["local_dir_exists"] is False
    assert flags["has_valid_cloud_backup"] is True
    assert flags["is_cloud_backed"] is True
    assert flags["can_deploy"] is True

    cap = deployment_capability(mod_id, db=source.db)
    assert cap.allowed is True
    assert cap.source_kind == "cloud"
    assert cap.reason == HINT
    assert "local_mod_folder_missing" not in cap.reason
    row = source.db._conn.execute(
        "SELECT content_status FROM mods WHERE mod_id=?", (mod_id,),
    ).fetchone()
    content_blocks = (
        row["content_status"] == "content_missing"
        and cap.source_kind not in ("workshop", "cloud")
    )
    assert cap.allowed and not content_blocks


def test_missing_local_source_without_cloud_archive_stays_blocked(worlds):
    source, _ = worlds
    _, root, mod_id = make_mod(source, "Gone", "nexus", {"a.bin": b"local"}, app=480)
    shutil.rmtree(root)
    cap = deployment_capability(mod_id, db=source.db)
    assert cap.allowed is False
    assert cap.reason == MISSING
    assert "local_mod_folder_missing" not in cap.reason
