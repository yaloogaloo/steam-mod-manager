"""Metadata sync restores a library with no local mod files."""
from __future__ import annotations

import json
from pathlib import Path

from core.cas_blob_store import DirectoryBlobStore, cover_object_key, snapshot_object_key
from services.cloud_metadata_sync import (
    LocalMetadataStore,
    MetadataSyncEngine,
    SqliteCloudBackend,
    _cycle_failure_message,
    _verify_summary,
    cloud_document,
    load_settings,
    metadata_yields_to_backup,
)


APP_ID = 4348910
WORKSHOP_ID = "9000118"
COVER = b"\xff\xd8\xff\xdbcover-bytes-dangpu"
HTML = "<html><body>深空当铺离线页</body></html>"


def _engine(root: Path, cloud: SqliteCloudBackend, blobs: DirectoryBlobStore, name: str) -> MetadataSyncEngine:
    return MetadataSyncEngine(
        LocalMetadataStore(root / f"{name}.db"),
        cloud,
        blobs,
        root / f"{name}-cache",
    )


def test_settings_read_env_over_config(tmp_path, monkeypatch):
    path = tmp_path / "config.json"
    path.write_text(json.dumps({"cloud_metadata": {"postgres_dsn": "from-file", "s3_bucket": "bucket"}}), encoding="utf-8")
    monkeypatch.setenv("SMM_METADATA_POSTGRES_DSN", "from-env")
    settings = load_settings(path)
    assert settings["postgres_dsn"] == "from-env"
    assert settings["s3_bucket"] == "bucket"


def test_new_device_restores_metadata_cover_and_offline_page_without_source_files(tmp_path):
    cloud = SqliteCloudBackend(tmp_path / "cloud.db")
    blobs = DirectoryBlobStore(tmp_path / "s3")
    source = tmp_path / "mod-source"
    source.mkdir()
    (source / "payload.txt").write_text("local-only", encoding="utf-8")
    device_a = _engine(tmp_path, cloud, blobs, "device-a")
    entity = device_a.register(
        platform="steam",
        app_id=APP_ID,
        game_name="深空当铺",
        title="Dangpu Plus",
        workshop_id=WORKSHOP_ID,
        description="商店描述",
        user_notes="亲手写的备注",
        favorite=1,
        tags=["任务"],
        collections=["常驻"],
        cover=COVER,
        snapshot_html=HTML.encode("utf-8"),
        source_path=str(source),
    )
    assert entity == f"steam:{APP_ID}:{WORKSHOP_ID}"
    pushed = device_a.push()
    assert pushed.committed == 1 and pushed.stalled is None

    stored = cloud.get(entity)
    assert stored is not None
    assert "source_path" not in stored
    assert "archive_path" not in stored
    assert stored["user_notes"] == "亲手写的备注"
    assert stored["collections"] == ["常驻"]
    cover_key = cover_object_key(stored["cover_sha256"])
    page_key = snapshot_object_key(stored["snapshot_sha256"])
    assert blobs.exists(cover_key)
    assert blobs.exists(page_key)
    assert (blobs.root / cover_key).is_file()

    for child in source.iterdir():
        child.unlink()
    source.rmdir()
    device_a.local.refresh_availability()
    assert device_a.library()[0]["availability"] == "missing_local"
    assert device_a.serve_cover(entity) == COVER

    device_b = _engine(tmp_path, cloud, blobs, "device-b")
    assert device_b.pull() == 1
    cards = device_b.library()
    assert len(cards) == 1
    card = cards[0]
    assert card["title"] == "Dangpu Plus"
    assert card["user_notes"] == "亲手写的备注"
    assert card["favorite"] == 1
    assert card["collections"] == ["常驻"]
    assert card["tags"] == ["任务"]
    assert card["game_name"] == "深空当铺"
    assert card["availability"] == "missing_local"
    assert card["source_path"] == ""
    assert device_b.serve_cover(entity) == COVER
    assert device_b.serve_snapshot(entity) == HTML
    assert "source_path" not in cloud_document(card)


def test_metadata_is_not_committed_when_the_blob_upload_fails(tmp_path):
    cloud = SqliteCloudBackend(tmp_path / "cloud.db")
    blobs = DirectoryBlobStore(tmp_path / "s3", fail_puts=2)
    device = _engine(tmp_path, cloud, blobs, "device")
    entity = device.register(
        platform="steam",
        app_id=APP_ID,
        game_name="深空当铺",
        title="Needs a cover",
        workshop_id="42",
        cover=COVER,
        snapshot_html=HTML.encode("utf-8"),
    )
    result = device.push()
    assert result.committed == 0
    assert result.stalled is not None
    assert cloud.get(entity) is None
    assert device.local.pending()
    assert not blobs.exists(cover_object_key(device.local.get_mod(entity)["cover_sha256"]))
    error = device.local.read_state("last_error", "")
    assert "Needs a cover" in error
    assert entity in error
    assert "blob upload failed" in error
    assert "上传中断" not in error


def test_notes_favorite_and_soft_delete_follow_the_revision_cursor(tmp_path):
    cloud = SqliteCloudBackend(tmp_path / "cloud.db")
    blobs = DirectoryBlobStore(tmp_path / "s3")
    device_a = _engine(tmp_path, cloud, blobs, "a")
    entity = device_a.register(
        platform="custom",
        app_id=APP_ID,
        game_name="深空当铺",
        title="手工资产",
        entity_uuid="6f0c2a1e-1b2c-4d5e-8f90-aabbccddeeff",
        user_notes="初稿",
        favorite=0,
        collections=["待整理"],
    )
    assert entity == "custom:4348910:6f0c2a1e-1b2c-4d5e-8f90-aabbccddeeff"
    device_a.push()

    device_b = _engine(tmp_path, cloud, blobs, "b")
    device_b.pull()
    device_b.edit(entity, user_notes="第二台电脑改过", favorite=1, collections=["常驻"])
    device_b.push()

    device_a.pull()
    card = device_a.library()[0]
    assert card["user_notes"] == "第二台电脑改过"
    assert card["favorite"] == 1
    assert card["collections"] == ["常驻"]

    device_a.soft_delete(entity)
    device_a.push()
    device_b.pull()
    assert device_b.library() == []
    hidden = device_b.local.get_mod(entity)
    assert hidden is not None and int(hidden["is_deleted"]) == 1


def test_unsent_queue_is_waiting_not_a_cloud_loss(tmp_path):
    cloud = SqliteCloudBackend(tmp_path / "cloud.db")
    blobs = DirectoryBlobStore(tmp_path / "s3")
    device = _engine(tmp_path, cloud, blobs, "queue")
    entity = device.register(
        platform="steam",
        app_id=APP_ID,
        game_name="深空当铺",
        title="还在本地队列",
        workshop_id="77",
    )
    waiting = device.verify_against_cloud()
    assert waiting["ok"] is True
    assert waiting["missing_count"] == 0
    assert waiting["pending_unsent"] >= 1
    assert entity not in waiting["missing"]
    waiting_text = _verify_summary(waiting)
    assert waiting_text == "已上云数据完整（零缺失）· 另有 " + str(waiting["pending_unsent"]) + " 项校准任务正在同步中"
    assert "核对未通过" not in waiting_text
    device.push()
    clean = device.verify_against_cloud()
    assert clean["missing_count"] == 0
    assert clean["hash_missing_count"] == 0
    assert clean["pending_unsent"] == 0
    assert _verify_summary(clean) == "核对通过：全库结构化元数据与 " + str(clean["blob_count"]) + " 个 Blob 完整无缺失"
    cloud.conn.execute("DELETE FROM cloud_objects")
    cloud.conn.commit()
    lost = device.verify_against_cloud()
    assert lost["ok"] is False
    assert lost["missing_count"] == 1
    assert lost["pending_unsent"] == 0
    assert entity in lost["missing"]


def test_pause_holds_background_upload_until_resume(tmp_path):
    cloud = SqliteCloudBackend(tmp_path / "cloud.db")
    blobs = DirectoryBlobStore(tmp_path / "s3")
    device = _engine(tmp_path, cloud, blobs, "pause")
    entity = device.register(
        platform="steam",
        app_id=APP_ID,
        game_name="深空当铺",
        title="暂停期间不上云",
        workshop_id="78",
    )
    device._paused = True
    device._pause_loaded = True
    device.cycle()
    assert cloud.get(entity) is None
    assert device.local.pending()
    device._paused = False
    device.cycle()
    assert cloud.get(entity) is not None
    assert device.local.pending() == []


def test_heavy_backup_keeps_live_edits_and_lowers_concurrency(tmp_path):
    cloud = SqliteCloudBackend(tmp_path / "cloud.db")
    blobs = DirectoryBlobStore(tmp_path / "s3")
    device = _engine(tmp_path, cloud, blobs, "yield")
    live = f"steam:{APP_ID}:live"
    device.local.upsert_mod({
        "canonical_id": live, "kind": "mod", "title": "实时编辑", "app_id": APP_ID,
    }, source_path="")
    device.local.enqueue("mod", {"canonical_id": live, "kind": "mod", "title": "实时编辑", "app_id": APP_ID}, priority=0)
    for index in range(5):
        entity = f"steam:{APP_ID}:bulk{index}"
        document = {"canonical_id": entity, "kind": "mod", "title": f"存量 {index}", "app_id": APP_ID}
        device.local.upsert_mod(document, source_path="")
        device.local.enqueue("mod", document, priority=10)
    with metadata_yields_to_backup():
        device.cycle()
        assert device._next_wait_extra == 0
        assert device._active_workers == 2
    pending = {row["canonical_id"] for row in device.local.pending()}
    assert pending == set()
    assert cloud.get(live)["title"] == "实时编辑"
    for index in range(5):
        assert cloud.get(f"steam:{APP_ID}:bulk{index}")["title"] == f"存量 {index}"


def test_pull_merges_same_workshop_across_source_and_canonical_spelling(tmp_path):
    from core.db_manager import DatabaseManager, GameInfo
    from services.cloud_metadata_sync import _project_card

    DatabaseManager.reset_instance()
    db = DatabaseManager(tmp_path / "library.db")
    try:
        db.upsert_game(GameInfo(app_id=APP_ID, name="深空当铺"))
        db._conn.execute(
            """
            INSERT INTO mods(
                app_id, title, platform, external_id, workspace_id, internal_id,
                updated_at, last_known_path
            ) VALUES (?, ?, 'local', ?, ?, ?, ?, ?)
            """,
            (
                APP_ID, "旧标题", "3833522385", "3833522385",
                "40b35d32-dd78-4f4d-949a-a527cecb4761",
                "2026-12-01T00:00:00Z", str(tmp_path / "old"),
            ),
        )
        db._conn.commit()
        engine = type("Engine", (), {"cache": tmp_path / "cache"})()
        assert _project_card(db, {
            "canonical_id": f"Steam:{APP_ID}.0:3833522385",
            "app_id": f"{APP_ID}.0",
            "platform": "custom",
            "workshop_id": "3833522385",
            "entity_uuid": "ffffffff-ffff-ffff-ffff-ffffffffffff",
            "title": "Probably Flyers",
            "kind": "mod",
        }, engine)
        rows = db._conn.execute(
            "SELECT title, internal_id FROM mods WHERE app_id = ?",
            (APP_ID,),
        ).fetchall()
        assert len(rows) == 1
        assert rows[0]["title"] == "Probably Flyers"
        assert rows[0]["internal_id"] == "40b35d32-dd78-4f4d-949a-a527cecb4761"
    finally:
        db.close()
        DatabaseManager.reset_instance()


def test_library_list_and_sidebar_count_skip_tombstones_and_blank_rows(tmp_path):
    from core.db_manager import DatabaseManager, GameInfo

    DatabaseManager.reset_instance()
    db = DatabaseManager(tmp_path / "library.db")
    try:
        db.upsert_game(GameInfo(app_id=APP_ID, name="深空当铺"))
        db._conn.executemany(
            """
            INSERT INTO mods(
                app_id, title, platform, external_id, workspace_id, internal_id,
                updated_at, is_invalid, invalid_reason
            ) VALUES (?, ?, 'steam', ?, ?, ?, ?, ?, ?)
            """,
            [
                (APP_ID, "可见", "1", "1", "11111111-1111-1111-1111-111111111111", "2026-12-01T00:00:00Z", 0, ""),
                (APP_ID, "已删除", "2", "2", "22222222-2222-2222-2222-222222222222", "2026-12-01T00:00:00Z", 1, "cloud_deleted"),
                (APP_ID, "空身份", "", "", "", "2026-12-01T00:00:00Z", 0, ""),
                (APP_ID, "失效仍可见", "3", "3", "33333333-3333-3333-3333-333333333333", "2026-12-01T00:00:00Z", 1, "已标记失效"),
            ],
        )
        db._conn.commit()
        listed = db.list_mod_list_items(game_id=APP_ID)
        counted = next(row["mod_count"] for row in db.list_game_sidebar_aggregates() if row["app_id"] == APP_ID)
        assert [row["name"] for row in listed] == ["失效仍可见", "可见"]
        assert counted == 2
    finally:
        db.close()
        DatabaseManager.reset_instance()


def test_allocate_destination_does_not_create_a_second_folder_for_the_same_mod(tmp_path):
    from core.models import ModMetadata
    from services.file_ops import ModFileManager

    meta = ModMetadata(
        published_file_id="3833522385",
        app_id=APP_ID,
        title="Probably Flyers",
        game_name="深空当铺",
        internal_id="40b35d32-dd78-4f4d-949a-a527cecb4761",
    )
    manager = ModFileManager(tmp_path / "lib")
    folder = manager.target_root / manager.game_folder_name(meta) / "Probably Flyers"
    info = folder / ".info"
    info.mkdir(parents=True)
    (info / "metadata.json").write_text(json.dumps({
        "title": "Probably Flyers",
        "published_file_id": "3833522385",
        "internal_id": meta.internal_id,
    }), encoding="utf-8")
    dest = manager.allocate_destination(meta)
    assert dest == folder.resolve()
    assert not (folder.parent / "Probably Flyers_3833522385").exists()
    other = manager.allocate_destination(ModMetadata(
        published_file_id="999",
        app_id=APP_ID,
        title="Probably Flyers",
        game_name="深空当铺",
    ))
    assert other.name == "Probably Flyers_999"


def test_zero_missing_is_not_a_failed_check_while_a_pack_is_queued():
    queued = _verify_summary({
        "ok": False,
        "missing_count": 0,
        "hash_missing_count": 0,
        "pending_unsent": 5,
        "blob_count": 6886,
        "path_leaks": ["steam:1:1"],
    })
    assert queued == "已上云数据完整（零缺失）· 另有 5 项校准任务正在同步中"
    clear = _verify_summary({
        "missing_count": 0,
        "hash_missing_count": 0,
        "pending_unsent": 0,
        "blob_count": 6886,
    })
    assert clear == "核对通过：全库结构化元数据与 6886 个 Blob 完整无缺失"
    lost = _verify_summary({"missing_count": 2, "hash_missing_count": 1, "pending_unsent": 0})
    assert lost.startswith("核对未通过：已上云项缺失 2，Blob 缺失 1")


def test_cycle_failure_log_names_the_exception():
    assert _cycle_failure_message(TimeoutError("deadline")) == "同步循环失败 (TimeoutError: deadline)"


def test_full_calibration_resets_a_stale_failure_count(tmp_path):
    cloud = SqliteCloudBackend(tmp_path / "cloud.db")
    blobs = DirectoryBlobStore(tmp_path / "s3")
    device = _engine(tmp_path, cloud, blobs, "settle")
    device.register(
        platform="steam",
        app_id=APP_ID,
        game_name="深空当铺",
        title="校准后清零",
        workshop_id="90",
        cover=COVER,
        snapshot_html=HTML.encode("utf-8"),
    )
    device.push()
    device.local.conn.execute(
        """
        INSERT INTO local_sync_outbox(
            canonical_id, kind, document, cover_sha256, snapshot_sha256, sent, priority
        ) VALUES (?, 'mod', '{}', ?, '', 0, 0)
        """,
        ("steam:1:dead", "ab" * 32),
    )
    device.local.conn.commit()
    device.local.write_state("sync_failures", "1")
    device.local.write_state("last_error", "同步失败：旧死信")
    device._sync_requested = True
    device.cycle()
    status = device.status()
    assert status["failed"] == 0
    assert status["pending"] == 0
    assert device.local.read_state("sync_failures") == "0"
    assert device.local.read_state("last_error") == ""
    dead = device.local.conn.execute(
        "SELECT sent FROM local_sync_outbox WHERE canonical_id = ?",
        ("steam:1:dead",),
    ).fetchone()
    assert int(dead["sent"]) == 1
    sentence = "核对通过：全库结构化元数据与 2 个 Blob 完整无缺失"
    assert sentence in "\n".join(status["log"])
    assert status["verify"]["blob_count"] == 2
    assert status["verify"]["pending_unsent"] == 0
