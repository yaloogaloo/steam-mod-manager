"""Durable covers stay in data/; cache/cloud_meta can be deleted and rebuilt."""
import shutil

from core.cas_blob_store import game_cover_object_key, sha256_hex
from services.cloud_metadata_sync import GoogleDriveMetadataBackend, bind_engine, current_engine
from services.game_cover import GameCoverService, migrate_header_cache
from services.mutation_context import activate_test_context, reset_mutation_context
from tests.test_cloud_metadata_drive import MockDrive
from tests.test_game_cover_service import PAYLOAD, _catalog_roundtrip


def test_header_cache_moves_into_game_covers_and_removes_the_old_directory(tmp_path):
    token = activate_test_context([tmp_path])
    try:
        headers = tmp_path / "cache" / "headers"
        covers = tmp_path / "data" / "game_covers"
        headers.mkdir(parents=True)
        covers.mkdir(parents=True)
        better = b"\xff\xd8\xff" + b"sharper-header" + b"\x00" * 32
        kept = b"\xff\xd8\xff" + b"already-durable-and-larger" + b"\x00" * 64
        (headers / "779340.jpg").write_bytes(better)
        (headers / "292030.jpg").write_bytes(b"\xff\xd8\xff" + b"older-small")
        (covers / "292030.jpg").write_bytes(kept)
        (headers / "100.jpg").write_bytes(b"")
        moved = migrate_header_cache(covers, headers)
        assert moved == 1
        assert (covers / "779340.jpg").read_bytes() == better
        assert (covers / "292030.jpg").read_bytes() == kept
        assert not headers.exists()
    finally:
        reset_mutation_context(token)


def test_deleted_game_cover_restores_from_the_vault_hash(tmp_path, monkeypatch):
    token = activate_test_context([tmp_path])
    previous = current_engine()
    try:
        device = _catalog_roundtrip(tmp_path, monkeypatch)
        bind_engine(device)
        service = GameCoverService()
        service.path_for(4348910).unlink()
        assert service.cached(4348910) is None
        restored = service.ensure(4348910, network=False)
        assert restored is not None
        assert restored.read_bytes() == PAYLOAD
        assert service.digest(4348910) == sha256_hex(PAYLOAD)
    finally:
        bind_engine(previous)
        reset_mutation_context(token)


def test_catalog_fingerprint_skips_download_and_cache_deletion_rebuilds(tmp_path):
    class CountingDrive(MockDrive):
        def __init__(self) -> None:
            super().__init__()
            self.downloads = 0
            self.list_calls = 0

        def download(self, file_id: str) -> bytes:
            self.downloads += 1
            return super().download(file_id)

        def list_child_names(self, parent: str):
            self.list_calls += 1
            return super().list_child_names(parent)

    drive = CountingDrive()
    cache = tmp_path / "cache"
    meta = cache / "cloud_meta"
    backend = GoogleDriveMetadataBackend(drive, cache_dir=meta)
    backend.commit_documents([("game", "game:779340", {
        "canonical_id": "game:779340",
        "kind": "game",
        "app_id": 779340,
        "game_name": "全面战争：三国",
        "game_cover_sha256": "ab" * 32,
    })])
    digest = "cd" * 32
    backend.put_blob(digest, "covers", b"\xff\xd8\xffcover")
    listed = drive.list_calls
    downloaded = drive.downloads
    again = GoogleDriveMetadataBackend(drive, cache_dir=meta)
    catalog = again._load_catalog()
    assert catalog["objects"]["game:779340"]["document"]["game_name"] == "全面战争：三国"
    assert drive.downloads == downloaded
    again.ensure_remote_blob_index()
    assert drive.list_calls == listed
    assert digest in again.known_remote_blobs
    shutil.rmtree(cache)
    rebuilt = GoogleDriveMetadataBackend(drive, cache_dir=meta)
    assert rebuilt._load_catalog()["objects"]["game:779340"]["document"]["app_id"] == 779340
    rebuilt.ensure_remote_blob_index()
    assert digest in rebuilt.known_remote_blobs
    assert rebuilt.blob_exists(digest, "covers")
    assert drive.files_named(digest)
    assert game_cover_object_key("ab" * 32)
