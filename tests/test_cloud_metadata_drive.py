"""Metadata sync reuses the connected Google Drive account. No second database or bucket."""
import hashlib
import threading
import time
from uuid import uuid4

from core.cas_blob_store import decompress_snapshot
from core.db_manager import DatabaseManager
from frontend.library_adapter import LibraryAdapter
from frontend.readonly_metadata import resolve_cover
from services.cloud_backup.cloud_auth import CloudError
from services.cloud_metadata_sync import (
    GoogleDriveMetadataBackend,
    current_engine,
    google_drive_metadata_backend,
    metadata_command,
    remember_load_order,
    start_metadata_runtime,
    stop_metadata_runtime,
)
from services.offline.paths import resolve_offline_page


APP_ID = 4348910
WORKSHOP_ID = "9000118"
COVER = b"\xff\xd8\xff\xd9deep-space-cover"
HTML = "<html>深空当铺离线页</html>"


class MockDrive:
    """In-memory Drive. Folder ids and file ids behave like the real client."""

    def __init__(self) -> None:
        self.nodes: dict[str, dict] = {}
        self._seq = 0
        self._io = threading.Lock()

    def smm_root(self) -> str:
        return "smm-root"

    def ensure_folder(self, parent: str, name: str) -> str:
        with self._io:
            found = self._folder(parent, name)
            if found is not None:
                return found["id"]
            return self._add(parent, name, folder=True, data=b"")

    def find_child(self, parent: str, name: str):
        with self._io:
            for node in self.nodes.values():
                if node["parent"] == parent and node["name"] == name and not node["folder"]:
                    return node
            return None

    def list_child_names(self, parent: str) -> list[tuple[str, str]]:
        with self._io:
            return [
                (node["name"], node["id"])
                for node in self.nodes.values()
                if node["parent"] == parent and not node["folder"]
            ]

    def upload_new(self, parent: str, name: str, data: bytes) -> str:
        with self._io:
            return self._add(parent, name, folder=False, data=bytes(data))

    def update_file(self, file_id: str, data: bytes) -> None:
        with self._io:
            self._stamp(self.nodes[file_id], data)

    def download(self, file_id: str) -> bytes:
        with self._io:
            return bytes(self.nodes[file_id]["data"])

    def child(self, parent: str, name: str) -> dict:
        with self._io:
            for node in self.nodes.values():
                if node["parent"] == parent and node["name"] == name:
                    return node
            raise AssertionError(name)

    def files_named(self, name: str) -> list[dict]:
        with self._io:
            return [node for node in self.nodes.values() if node["name"] == name and not node["folder"]]

    def _folder(self, parent: str, name: str):
        for node in self.nodes.values():
            if node["parent"] == parent and node["name"] == name and node["folder"]:
                return node
        return None

    def _add(self, parent: str, name: str, *, folder: bool, data: bytes) -> str:
        self._seq += 1
        file_id = f"id-{self._seq}"
        self.nodes[file_id] = {
            "id": file_id, "parent": parent, "name": name, "folder": folder, "data": b"",
        }
        self._stamp(self.nodes[file_id], data)
        return file_id

    def _stamp(self, node: dict, data: bytes) -> None:
        payload = bytes(data)
        node["data"] = payload
        node["md5Checksum"] = hashlib.md5(payload).hexdigest()
        node["modifiedTime"] = f"2026-12-13T00:00:{self._seq:02d}.000Z"


class SlowDrive(MockDrive):
    """Upload and catalog writes pause for 3s unless the test cancels them."""

    def __init__(self) -> None:
        super().__init__()
        self.started = threading.Event()
        self.cancel = threading.Event()

    def upload_new(self, parent: str, name: str, data: bytes) -> str:
        self._block()
        return super().upload_new(parent, name, data)

    def update_file(self, file_id: str, data: bytes) -> None:
        self._block()
        return super().update_file(file_id, data)

    def _block(self) -> None:
        self.started.set()
        deadline = time.monotonic() + 3
        while time.monotonic() < deadline:
            if self.cancel.is_set():
                return
            time.sleep(0.02)


def _wait(predicate, timeout=6):
    deadline = time.time() + timeout
    while time.time() < deadline:
        found = predicate()
        if found:
            return found
        time.sleep(0.05)
    raise AssertionError("Google Drive metadata sync did not finish")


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


def test_missing_drive_account_stays_local():
    class Empty:
        def load(self):
            return {}

    class Unreadable:
        def load(self):
            raise CloudError("无法读取加密的云端凭证存储。")

    assert google_drive_metadata_backend(vault=Empty()) is None
    assert google_drive_metadata_backend(vault=Unreadable()) is None


def test_catalog_merges_fields_and_blob_hash_is_uploaded_once():
    drive = MockDrive()
    backend = GoogleDriveMetadataBackend(drive)
    entity = f"steam:{APP_ID}:{WORKSHOP_ID}"
    backend.commit_document("mod", entity, {
        "canonical_id": entity,
        "title": "深空当铺",
        "user_notes": "备注",
        "human_updated_at": "2026-12-11T01:00:00Z",
        "description": "旧描述",
        "collected_updated_at": "2026-12-11T01:00:00Z",
        "is_deleted": 0,
        "source_path": r"E:\mod\should-not-upload",
    })
    catalog_id = drive.child("smm-root", "SMM_Metadata_Vault")
    blobs = drive.child(catalog_id["id"], "blobs")
    assert drive.child(blobs["id"], "covers")["folder"] is True
    assert drive.child(blobs["id"], "snapshots")["folder"] is True
    manifest = drive.child(catalog_id["id"], "catalog_manifest.json.zst")
    stored = decompress_snapshot(manifest["data"]).decode("utf-8")
    assert "source_path" not in stored
    assert "should-not-upload" not in stored

    backend.commit_document("mod", entity, {
        "description": "新描述",
        "cover_sha256": "abc",
        "collected_updated_at": "2026-12-11T02:00:00Z",
        "human_updated_at": "2026-12-11T00:00:00Z",
        "user_notes": "过期备注",
        "is_deleted": 0,
    })
    revised = backend.get(entity)
    assert revised["user_notes"] == "备注"
    assert revised["description"] == "新描述"
    assert drive.child(catalog_id["id"], "catalog_manifest.json.zst")["id"] == manifest["id"]

    backend.commit_document("mod", entity, {
        "user_notes": "备注",
        "human_updated_at": "2026-12-11T03:00:00Z",
        "is_deleted": 1,
        "collected_updated_at": "2026-12-11T01:00:00Z",
        "description": "更旧描述",
    })
    tombstone = backend.get(entity)
    assert tombstone["is_deleted"] == 1
    assert tombstone["description"] == "新描述"
    assert drive.files_named("catalog_manifest.json.zst")[0]["id"] == manifest["id"]

    digest = "ab" * 32
    assert backend.put_blob(digest, "covers", COVER) == backend.put_blob(digest, "covers", COVER)
    assert len(drive.files_named(digest)) == 1
    assert backend.get_blob(digest, "covers") == COVER


def test_registered_mod_roundtrips_through_the_same_drive_account(tmp_path):
    drive = MockDrive()
    entity = str(uuid4())
    folder = tmp_path / "device-a" / "mod"
    first = _library(tmp_path / "device-a" / "library.db", folder, entity)
    second = None
    canonical = f"steam:{APP_ID}:{WORKSHOP_ID}"
    try:
        assert start_metadata_runtime(first, drive=drive, interval=0.05) is not None
        backend = GoogleDriveMetadataBackend(drive)

        def uploaded():
            document = backend.get(canonical)
            if not document or not document.get("cover_sha256") or not document.get("snapshot_sha256"):
                return None
            return document

        initial = _wait(uploaded)
        assert initial["user_notes"] == "旧备注"
        assert "source_path" not in initial
        first.update_mod_user_metadata(17, {
            "display_name": "深空当铺·修订",
            "user_notes": "跨设备备注",
            "favorite": 1,
        })
        first.add_category_tag(17, "剧情")
        collection = first.create_collection(APP_ID, "当铺精选")
        first.add_mods_to_collection(collection.collection_id, [17])
        first.update_mod_cover_path(17, ".info/cover.jpg")

        def edited():
            document = backend.get(canonical)
            if document is None or document.get("user_notes") != "跨设备备注":
                return None
            if "剧情" not in (document.get("tags") or []) or "当铺精选" not in (document.get("collections") or []):
                return None
            return document

        revised = _wait(edited)
        assert revised["favorite"] == 1
        assert revised["title"] == "深空当铺·修订"
        vault = drive.child("smm-root", "SMM_Metadata_Vault")
        blobs = drive.child(vault["id"], "blobs")
        covers = drive.child(blobs["id"], "covers")
        snapshots = drive.child(blobs["id"], "snapshots")
        assert drive.files_named(revised["cover_sha256"])[0]["parent"] == covers["id"]
        assert drive.files_named(revised["snapshot_sha256"])[0]["parent"] == snapshots["id"]
        assert len(drive.files_named("catalog_manifest.json.zst")) == 1
        folder.joinpath(".info", "cover.jpg").unlink()
        folder.joinpath(".info", "index.html").unlink()
        stop_metadata_runtime()

        second = DatabaseManager(tmp_path / "device-b" / "library.db")
        assert start_metadata_runtime(second, drive=drive, interval=0.05) is not None

        def projected():
            row = second._conn.execute(
                """
                SELECT mod_id, user_notes, favorite, display_name, last_known_path
                FROM mods WHERE external_id = ?
                """,
                (WORKSHOP_ID,),
            ).fetchone()
            if row is None or row["user_notes"] != "跨设备备注":
                return None
            return row

        row = _wait(projected)
        assert int(row["favorite"]) == 1
        assert row["display_name"] == "深空当铺·修订"
        asset = LibraryAdapter(second).assets(APP_ID)[0]
        cover = resolve_cover(second, asset)
        page = resolve_offline_page(asset.managed_path)
        assert cover is not None and cover.read_bytes() == COVER
        assert page is not None and page.read_text(encoding="utf-8") == HTML
        cover.unlink()
        page.unlink()
        assert resolve_cover(second, asset).read_bytes() == COVER
        assert resolve_offline_page(asset.managed_path).read_text(encoding="utf-8") == HTML
        assert len(drive.files_named("catalog_manifest.json.zst")) == 1
    finally:
        stop_metadata_runtime()
        first.close()
        if second is not None:
            second.close()


def test_type_order_and_snapshot_roundtrip_without_local_paths(tmp_path):
    drive = MockDrive()
    entity_a = str(uuid4())
    entity_b = str(uuid4())
    folder = tmp_path / "device-a" / "mod"
    other = tmp_path / "device-a" / "mod-b"
    other.mkdir(parents=True)
    first = _library(tmp_path / "device-a" / "library.db", folder, entity_a)
    first._conn.execute(
        """
        INSERT INTO mods(
            mod_id, app_id, title, platform, external_id, workspace_id,
            internal_id, last_known_path, updated_at
        ) VALUES (?, ?, ?, 'steam', ?, ?, ?, ?, ?)
        """,
        (18, APP_ID, "当铺灯", "9000119", "9000119", entity_b, str(other), "2026-12-11T00:00:00Z"),
    )
    first._conn.commit()
    second = None
    canonical_a = f"steam:{APP_ID}:{WORKSHOP_ID}"
    canonical_b = f"steam:{APP_ID}:9000119"
    try:
        assert start_metadata_runtime(first, drive=drive, interval=0.05) is not None
        first.update_mod_user_metadata(17, {"category": "任务", "type_id": 4, "user_notes": "已分类"})
        first.add_category_tag(17, "剧情")
        collection = first.create_collection(APP_ID, "当铺精选")
        first.add_mods_to_collection(collection.collection_id, [17])
        first.update_mod_deploy_status(17, deploy_status="deployed")
        first.update_mod_deploy_status(18, deploy_status="deployed")
        first.disable_mod(17)
        assert remember_load_order(first, APP_ID, [entity_b, entity_a]) == f"order:{APP_ID}"
        record = first.create_deployment_record(APP_ID, "雨夜部署", [17, 18], note="雨夜备注")
        assert record.name == "雨夜部署"
        backend = GoogleDriveMetadataBackend(drive)

        def landed():
            engine = current_engine()
            if engine is None or engine.status()["pending"]:
                return None
            mod = backend.get(canonical_a)
            order = backend.get(f"order:{APP_ID}")
            profile = backend.get(f"profile:{APP_ID}:雨夜部署")
            if not mod or not order or not profile:
                return None
            if mod.get("category") != "任务" or mod.get("type_id") != 4:
                return None
            if "剧情" not in (mod.get("tags") or []) or "当铺精选" not in (mod.get("collections") or []):
                return None
            if int(mod.get("enabled", 1)) != 0 or mod.get("deploy_status") != "deployed":
                return None
            if order.get("members") != [canonical_b, canonical_a]:
                return None
            if profile.get("members") != [canonical_a, canonical_b] or profile.get("note") != "雨夜备注":
                return None
            return True

        assert _wait(landed, timeout=8) is True
        manifest = drive.files_named("catalog_manifest.json.zst")[0]["data"]
        stored = decompress_snapshot(manifest).decode("utf-8")
        assert str(folder) not in stored
        assert "last_known_path" not in stored
        assert "deploy_path" not in stored
        report = current_engine().verify_against_cloud()
        assert report["ok"] is True, report
        assert report["path_leaks"] == []
        listed = metadata_command("log")
        assert listed["success"] is True
        assert listed["mods"] >= 2
        assert listed["profiles"] >= 1
        stop_metadata_runtime()

        second = DatabaseManager(tmp_path / "device-b" / "library.db")
        assert start_metadata_runtime(second, drive=drive, interval=0.05) is not None

        def restored():
            rows = second._conn.execute(
                """
                SELECT external_id, category, type_id, enabled, deploy_status, deploy_time
                FROM mods ORDER BY deploy_time, external_id
                """
            ).fetchall()
            if len(rows) < 2:
                return None
            by_external = {row["external_id"]: row for row in rows}
            if WORKSHOP_ID not in by_external or "9000119" not in by_external:
                return None
            if by_external[WORKSHOP_ID]["category"] != "任务" or int(by_external[WORKSHOP_ID]["type_id"] or 0) != 4:
                return None
            if int(by_external[WORKSHOP_ID]["enabled"] or 0) != 0:
                return None
            record_row = second._conn.execute(
                "SELECT id, name, note FROM deployment_records WHERE app_id = ?",
                (APP_ID,),
            ).fetchone()
            if record_row is None or record_row["name"] != "雨夜部署" or record_row["note"] != "雨夜备注":
                return None
            members = second._conn.execute(
                """
                SELECT m.external_id FROM deployment_record_items i
                JOIN mods m ON m.mod_id = i.mod_id
                WHERE i.record_id = ?
                ORDER BY i.id
                """,
                (int(record_row["id"]),),
            ).fetchall()
            if [item["external_id"] for item in members] != [WORKSHOP_ID, "9000119"]:
                return None
            deployed = [row["external_id"] for row in rows if row["deploy_status"] == "deployed"]
            if deployed != ["9000119", WORKSHOP_ID]:
                return None
            tag = second._conn.execute(
                """
                SELECT tag_value FROM mod_tags t
                JOIN mods m ON m.mod_id = t.mod_id
                WHERE m.external_id = ? AND t.tag_value = '剧情'
                """,
                (WORKSHOP_ID,),
            ).fetchone()
            return tag is not None

        assert _wait(restored, timeout=8) is True
        restored_path = second._conn.execute(
            "SELECT last_known_path FROM mods WHERE external_id = ?",
            (WORKSHOP_ID,),
        ).fetchone()["last_known_path"]
        assert str(folder) not in str(restored_path)
    finally:
        stop_metadata_runtime()
        first.close()
        if second is not None:
            second.close()


def test_save_returns_while_drive_upload_is_delayed(tmp_path):
    drive = SlowDrive()
    folder = tmp_path / "mod"
    database = _library(tmp_path / "library.db", folder, str(uuid4()))
    try:
        assert start_metadata_runtime(database, drive=drive, interval=30) is not None
        assert drive.started.wait(2)
        started = time.perf_counter()
        database.update_mod_user_metadata(17, {
            "display_name": "深空当铺",
            "user_notes": "即时保存",
            "favorite": 1,
        })
        elapsed = time.perf_counter() - started
        assert elapsed < 0.1
        row = database._conn.execute(
            "SELECT user_notes, favorite FROM mods WHERE mod_id = 17"
        ).fetchone()
        assert row["user_notes"] == "即时保存"
        assert int(row["favorite"]) == 1
        import sqlite3
        deadline = time.perf_counter() + 5
        queued = []
        while time.perf_counter() < deadline:
            queued = sqlite3.connect(tmp_path / "metadata_sync.db").execute(
                "SELECT document FROM local_sync_outbox"
            ).fetchall()
            if any("即时保存" in item[0] for item in queued):
                break
            time.sleep(0.05)
        assert any("即时保存" in item[0] for item in queued)
    finally:
        drive.cancel.set()
        stop_metadata_runtime()
        database.close()
