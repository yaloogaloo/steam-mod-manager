"""Startup binding: a configured library uploads itself, and an empty library pulls it back."""
import time
from uuid import uuid4

from core.db_manager import DatabaseManager
from frontend.library_adapter import LibraryAdapter
from frontend.readonly_metadata import resolve_cover
from services.cloud_metadata_sync import SqliteCloudBackend, start_metadata_runtime, stop_metadata_runtime
from services.offline.paths import resolve_offline_page


APP_ID = 4348910
WORKSHOP_ID = "9000118"
COVER = b"\xff\xd8\xff\xd9deep-space-cover"
HTML = "<html>深空当铺离线页</html>"


def _settings(root):
    return {
        "enabled": "true",
        "postgres_dsn": f"sqlite:{root / 'cloud.db'}",
        "s3_endpoint": f"mock:{root / 'blobs'}",
        "s3_bucket": "metadata",
        "s3_access_key": "test",
        "s3_secret_key": "test",
    }


def _wait(predicate, timeout=6):
    deadline = time.time() + timeout
    last = None
    while time.time() < deadline:
        last = predicate()
        if last:
            return last
        time.sleep(0.05)
    raise AssertionError("cloud metadata sync did not finish")


def _library(path, folder, entity):
    database = DatabaseManager(path)
    database._conn.execute(
        "INSERT INTO games(app_id, name, updated_at) VALUES(?, ?, ?)",
        (APP_ID, "深空当铺", "2026-12-11T00:00:00Z"),
    )
    info = folder / ".info"
    info.mkdir(parents=True)
    (info / "cover.jpg").write_bytes(COVER)
    (info / "index.html").write_bytes(HTML.encode("utf-8"))
    database._conn.execute(
        """
        INSERT INTO mods(
            mod_id, app_id, title, user_notes, favorite, platform,
            external_id, workspace_id, internal_id, last_known_path,
            cover_path, updated_at
        ) VALUES (?, ?, ?, ?, ?, 'steam', ?, ?, ?, ?, ?, ?)
        """,
        (
            17, APP_ID, "深空当铺", "旧备注", 0, WORKSHOP_ID, WORKSHOP_ID,
            entity, str(folder), ".info/cover.jpg", "2026-12-11T00:00:00Z",
        ),
    )
    database._conn.commit()
    return database


def test_disabled_or_incomplete_config_stays_local(tmp_path):
    database = DatabaseManager(tmp_path / "local.db")
    try:
        assert start_metadata_runtime(database, settings={"enabled": "false"}) is None
        assert start_metadata_runtime(database, settings={"enabled": "true"}) is None
    finally:
        stop_metadata_runtime()
        database.close()


def test_edit_uploads_and_empty_library_reads_cover_and_offline_page(tmp_path):
    cloud_root = tmp_path / "cloud"
    cloud_root.mkdir()
    entity = str(uuid4())
    folder = tmp_path / "device-a" / "mod"
    first = _library(tmp_path / "device-a" / "library.db", folder, entity)
    second = None
    try:
        started = start_metadata_runtime(
            first, settings=_settings(cloud_root), interval=0.05,
        )
        assert started is not None
        cloud = SqliteCloudBackend(cloud_root / "cloud.db")

        def uploaded():
            document = cloud.get(f"steam:{APP_ID}:{WORKSHOP_ID}")
            if not document or not document.get("cover_sha256") or not document.get("snapshot_sha256"):
                return None
            return document

        initial = _wait(uploaded)
        assert "source_path" not in initial
        assert "cover_path" not in initial
        assert "last_known_path" not in initial
        assert initial["user_notes"] == "旧备注"

        first.update_mod_user_metadata(17, {
            "display_name": "深空当铺·修订",
            "user_notes": "跨设备备注",
            "favorite": 1,
        })
        first.add_category_tag(17, "剧情")
        collection = first.create_collection(APP_ID, "当铺精选")
        first.add_mods_to_collection(collection.collection_id, [17])
        assert first.commit_workshop_sync_item(
            APP_ID, WORKSHOP_ID,
            time_updated=20, source_mtime=20, managed_path=str(folder),
            pending=[], done=[WORKSHOP_ID], changes=[],
            skipped=0, total=1, message="done", state="success",
        )

        def edited():
            document = cloud.get(f"steam:{APP_ID}:{WORKSHOP_ID}")
            if document is None or document.get("user_notes") != "跨设备备注":
                return None
            if document.get("favorite") != 1 or "剧情" not in (document.get("tags") or []):
                return None
            if "当铺精选" not in (document.get("collections") or []):
                return None
            return document

        revised = _wait(edited)
        assert revised["title"] == "深空当铺·修订"
        assert "source_path" not in revised
        stop_metadata_runtime()

        second = DatabaseManager(tmp_path / "device-b" / "library.db")
        restored = start_metadata_runtime(
            second, settings=_settings(cloud_root), interval=0.05,
        )
        assert restored is not None

        def projected():
            row = second._conn.execute(
                "SELECT mod_id, user_notes, favorite, title, display_name, last_known_path FROM mods WHERE external_id = ?",
                (WORKSHOP_ID,),
            ).fetchone()
            if row is None or row["user_notes"] != "跨设备备注":
                return None
            return row

        row = _wait(projected)
        assert int(row["favorite"]) == 1
        assert row["display_name"] == "深空当铺·修订"
        names = second._conn.execute(
            """
            SELECT c.name FROM collections c
            JOIN collection_mods m ON m.collection_id = c.collection_id
            WHERE m.mod_id = ?
            """,
            (int(row["mod_id"]),),
        ).fetchall()
        assert [item["name"] for item in names] == ["当铺精选"]
        tags = second.get_category_tags(int(row["mod_id"]))
        assert tags == ["剧情"]

        asset = LibraryAdapter(second).assets(APP_ID)[0]
        cover = resolve_cover(second, asset)
        page = resolve_offline_page(asset.managed_path)
        assert cover is not None and cover.read_bytes() == COVER
        assert page is not None and page.read_text(encoding="utf-8") == HTML

        cover.unlink()
        page.unlink()
        assert resolve_cover(second, asset).read_bytes() == COVER
        assert resolve_offline_page(asset.managed_path).read_text(encoding="utf-8") == HTML
        assert not (tmp_path / "device-b" / "library.db").samefile(tmp_path / "device-a" / "library.db")
    finally:
        stop_metadata_runtime()
        first.close()
        if second is not None:
            second.close()
