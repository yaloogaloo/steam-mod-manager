"""Full metadata migration must not rewrite the catalog per blob or probe Drive per hash."""
from __future__ import annotations

import json
import time
from concurrent.futures import ThreadPoolExecutor

from core.cas_blob_store import cover_object_key, decompress_snapshot, sha256_hex
from services.cloud_metadata_sync import (
    BLOB_WORKERS,
    CATALOG_NAME,
    GoogleDriveMetadataBackend,
    LocalMetadataStore,
    MetadataSyncEngine,
    YIELD_WORKERS,
    metadata_yields_to_backup,
)
from tests.test_cloud_metadata_drive import MockDrive


class CountingDrive(MockDrive):
    def __init__(self) -> None:
        super().__init__()
        self.find_calls = 0

    def find_child(self, parent: str, name: str):
        self.find_calls += 1
        return super().find_child(parent, name)


class LatencyDrive(CountingDrive):
    """Each network call waits. Listing a folder is one call, not one call per file."""

    def __init__(self, delay: float) -> None:
        super().__init__()
        self.delay = delay
        self.list_calls = 0
        self.catalog_writes = 0

    def find_child(self, parent: str, name: str):
        time.sleep(self.delay)
        return super().find_child(parent, name)

    def list_child_names(self, parent: str):
        self.list_calls += 1
        time.sleep(self.delay)
        return super().list_child_names(parent)

    def upload_new(self, parent: str, name: str, data: bytes) -> str:
        time.sleep(self.delay)
        if name == CATALOG_NAME:
            self.catalog_writes += 1
        return super().upload_new(parent, name, data)

    def update_file(self, file_id: str, data: bytes) -> None:
        time.sleep(self.delay)
        self.catalog_writes += 1
        return super().update_file(file_id, data)


class _SelectiveDrive(MockDrive):
    def __init__(self, bad_name: str, message: str) -> None:
        super().__init__()
        self.bad_name = bad_name
        self.message = message
        self.attempts: dict[str, int] = {}

    def upload_new(self, parent: str, name: str, data: bytes) -> str:
        if name == self.bad_name:
            self.attempts[name] = self.attempts.get(name, 0) + 1
            raise OSError(self.message)
        return super().upload_new(parent, name, data)


def _engine(tmp_path, drive) -> tuple[MetadataSyncEngine, GoogleDriveMetadataBackend]:
    backend = GoogleDriveMetadataBackend(drive)
    engine = MetadataSyncEngine(
        LocalMetadataStore(tmp_path / "local.db"),
        backend,
        backend.blobs,
        tmp_path / "cache",
    )
    return engine, backend


def _queue(engine: MetadataSyncEngine, count: int, *, bad_index: int | None = None) -> str:
    bad = ""
    for index in range(count):
        payload = f"cover-{index}".encode()
        digest = sha256_hex(payload)
        engine._write_cache(cover_object_key(digest), payload)
        canonical = f"steam:1:{index}"
        document = {
            "canonical_id": canonical,
            "kind": "mod",
            "title": f"mod {index}",
            "app_id": 1,
            "cover_sha256": digest,
            "human_updated_at": "2026-12-12T00:00:00Z",
        }
        engine.local.upsert_mod(document, source_path="")
        engine.local.enqueue("mod", document, priority=10)
        if bad_index is not None and index == bad_index:
            bad = digest
    return bad


def test_known_remote_hash_skips_per_file_lookup():
    drive = CountingDrive()
    vault = drive.ensure_folder(drive.smm_root(), "SMM_Metadata_Vault")
    blobs = drive.ensure_folder(vault, "blobs")
    covers = drive.ensure_folder(blobs, "covers")
    drive.ensure_folder(blobs, "snapshots")
    digest = "ab" * 32
    drive.upload_new(covers, digest, b"\xff\xd8\xff\xd9already")
    backend = GoogleDriveMetadataBackend(drive)
    before = drive.find_calls
    assert backend.put_blob(digest, "covers", b"\xff\xd8\xff\xd9already")
    assert backend.put_blob(digest, "covers", b"\xff\xd8\xff\xd9already")
    assert digest in backend.known_remote_blobs
    assert drive.find_calls == before
    assert len(drive.files_named(digest)) == 1


def test_full_migration_writes_catalog_once_and_beats_serial(tmp_path):
    delay = 0.2
    count = 200
    drive = LatencyDrive(delay)
    engine, backend = _engine(tmp_path, drive)
    _queue(engine, count)
    started = time.perf_counter()
    result = engine.push()
    elapsed = time.perf_counter() - started
    serial = count * delay * 3
    assert result.stalled is None
    assert result.committed == count
    assert backend.catalog_writes <= 2
    assert drive.catalog_writes <= 2
    assert drive.list_calls == 2
    assert drive.find_calls < 10
    assert engine._active_workers == BLOB_WORKERS
    assert elapsed < serial / 3, f"elapsed {elapsed:.1f}s, serial estimate {serial:.1f}s"
    manifest = drive.files_named(CATALOG_NAME)
    assert len(manifest) == 1
    stored = json.loads(decompress_snapshot(manifest[0]["data"]).decode("utf-8"))
    assert len(stored["objects"]) == count
    assert len(drive.files_named(sha256_hex(b"cover-0"))) == 1
    assert len(drive.files_named(sha256_hex(f"cover-{count - 1}".encode()))) == 1


def test_one_blob_failure_does_not_stall_the_batch(tmp_path):
    bad_index = 1
    drive = _SelectiveDrive("", "connection reset")
    engine, backend = _engine(tmp_path, drive)
    drive.bad_name = _queue(engine, 4, bad_index=bad_index)
    result = engine.push()
    failed = f"steam:1:{bad_index}"
    pending = {row["canonical_id"] for row in engine.local.pending()}
    assert result.committed == 3
    assert pending == {failed}
    assert failed in engine.status()["message"]
    assert "connection reset" in engine.status()["message"]
    assert backend.catalog_writes == 1
    for index in range(4):
        if index == bad_index:
            continue
        assert engine.cloud.get(f"steam:1:{index}")["title"] == f"mod {index}"
    assert drive.attempts[drive.bad_name] == 2


def test_rate_limit_backs_off_one_item_only(tmp_path, monkeypatch):
    slept: list[float] = []

    def _sleep(seconds: float) -> None:
        slept.append(seconds)

    monkeypatch.setattr("services.cloud_metadata_sync.time.sleep", _sleep)
    bad_digest = sha256_hex(b"cover-2")
    drive = _SelectiveDrive(bad_digest, "HTTP 429 rate limit")
    engine, _backend = _engine(tmp_path, drive)
    _queue(engine, 4, bad_index=2)
    result = engine.push()
    assert slept == [3.0, 6.0, 15.0]
    assert drive.attempts[bad_digest] == 4
    assert result.committed == 3
    pending = {row["canonical_id"] for row in engine.local.pending()}
    assert pending == {"steam:1:2"}
    assert "steam:1:2" in engine.status()["message"]
    assert engine.cloud.get("steam:1:0")["title"] == "mod 0"
    assert engine.cloud.get("steam:1:3")["title"] == "mod 3"


def test_backup_upload_uses_two_blob_workers(tmp_path, monkeypatch):
    seen: list[int] = []
    real = ThreadPoolExecutor

    class RecordingExecutor(real):
        def __init__(self, max_workers=None, **kwargs):
            seen.append(int(max_workers))
            super().__init__(max_workers=max_workers, **kwargs)

    monkeypatch.setattr("services.cloud_metadata_sync.ThreadPoolExecutor", RecordingExecutor)
    drive = MockDrive()
    engine, _backend = _engine(tmp_path, drive)
    _queue(engine, 4)
    with metadata_yields_to_backup():
        result = engine.push()
        assert engine._active_workers == YIELD_WORKERS
    assert result.committed == 4
    assert seen == [YIELD_WORKERS]
    assert engine.local.pending() == []


def test_large_backlog_folds_fragments_into_one_catalog(tmp_path):
    drive = MockDrive()
    engine, backend = _engine(tmp_path, drive)
    for index in range(120):
        document = {
            "canonical_id": f"steam:1:{index}",
            "kind": "mod",
            "title": f"mod {index}",
            "app_id": 1,
            "human_updated_at": "2026-12-12T00:00:00Z",
        }
        engine.local.upsert_mod(document, source_path="")
        engine.local.enqueue("mod", document, priority=0)
    older = {
        "canonical_id": "steam:1:0",
        "kind": "mod",
        "title": "旧碎片",
        "app_id": 1,
        "human_updated_at": "2026-12-11T00:00:00Z",
    }
    engine.local.enqueue("mod", older, priority=0)
    newest = {
        "canonical_id": "steam:1:0",
        "kind": "mod",
        "title": "折叠后的标题",
        "app_id": 1,
        "human_updated_at": "2026-12-12T08:00:00Z",
    }
    engine.local.upsert_mod(newest, source_path="")
    engine.local.enqueue("mod", newest, priority=0)
    receipt = {
        "canonical_id": "steam:1:receipt",
        "kind": "mod",
        "title": "已发送碎片",
        "app_id": 1,
        "human_updated_at": "2026-12-10T00:00:00Z",
    }
    engine.local.upsert_mod(receipt, source_path="")
    receipt_id = engine.local.enqueue("mod", receipt, priority=0)
    engine.local.mark_sent(receipt_id)
    engine.local.write_state("last_error", "同步循环失败")
    engine.cycle()
    pending = engine.local.pending()
    assert pending == []
    assert engine.cloud.get("steam:1:0")["title"] == "折叠后的标题"
    assert engine.cloud.get("steam:1:119")["title"] == "mod 119"
    assert backend.catalog_writes == 1
    text = "\n".join(engine.status()["log"])
    assert "已折叠" in text
    assert "开始全量打包" in text
    assert "catalog_manifest.json.zst 已打包" in text
    assert engine.status()["message"] == ""
    left = engine.local.conn.execute(
        "SELECT COUNT(*) FROM local_sync_outbox WHERE canonical_id = ?",
        ("steam:1:receipt",),
    ).fetchone()[0]
    assert left == 0
    dupes = engine.local.conn.execute(
        "SELECT COUNT(*) FROM local_sync_outbox WHERE canonical_id = ?",
        ("steam:1:0",),
    ).fetchone()[0]
    assert dupes == 1


def test_short_queue_keeps_sent_receipts(tmp_path):
    drive = MockDrive()
    engine, backend = _engine(tmp_path, drive)
    for index in range(4):
        document = {
            "canonical_id": f"steam:1:{index}",
            "kind": "mod",
            "title": f"mod {index}",
            "app_id": 1,
            "human_updated_at": "2026-12-12T00:00:00Z",
        }
        engine.local.upsert_mod(document, source_path="")
        engine.local.enqueue("mod", document, priority=0)
    receipt = {
        "canonical_id": "steam:1:done",
        "kind": "mod",
        "title": "已发送",
        "app_id": 1,
    }
    engine.local.upsert_mod(receipt, source_path="")
    receipt_id = engine.local.enqueue("mod", receipt, priority=0)
    engine.local.mark_sent(receipt_id)
    engine.cycle()
    assert engine.local.pending() == []
    still = engine.local.conn.execute(
        "SELECT sent FROM local_sync_outbox WHERE id = ?",
        (receipt_id,),
    ).fetchone()[0]
    assert still == 1
    assert "已折叠" not in "\n".join(engine.status()["log"])
