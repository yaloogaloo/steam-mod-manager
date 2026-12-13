"""Game covers are one durable file and one catalog hash."""
from core.cas_blob_store import DirectoryBlobStore, game_cover_object_key, sha256_hex
from services.cloud_metadata_sync import MetadataSyncEngine, SqliteCloudBackend
from services.game_cover import GameCoverService
from services.mutation_context import activate_test_context, reset_mutation_context
from tests.test_cloud_metadata_migration import _engine

PAYLOAD = b"\xff\xd8\xff\xd9" + b"game-cover-bytes-0123456789abcdef"
APP_ID = 4348910


def test_local_file_is_reused_without_network(tmp_path):
    token = activate_test_context([tmp_path])
    try:
        service = GameCoverService(tmp_path / "game_covers")
        assert service.ensure(APP_ID, network=False) is None
        stored = service.store_bytes(APP_ID, PAYLOAD)
        assert stored == service.path_for(APP_ID)
        assert service.ensure(APP_ID, network=False) == stored
        assert service.digest(APP_ID) == sha256_hex(PAYLOAD)
        assert service.data_url(APP_ID).startswith("data:image/jpeg;base64,")
    finally:
        reset_mutation_context(token)


def test_librarycache_is_copied_into_the_durable_cover(tmp_path):
    token = activate_test_context([tmp_path])
    try:
        steam = tmp_path / "Steam"
        folder = steam / "appcache" / "librarycache"
        folder.mkdir(parents=True)
        blob = b"\xff\xd8\xff" + b"library-header" + b"\x00" * 16
        (folder / f"{APP_ID}_header.jpg").write_bytes(blob)
        service = GameCoverService(tmp_path / "game_covers")
        stored = service.ensure(APP_ID, False, steam)
        assert stored is not None
        assert stored.read_bytes() == blob
        assert service.digest(APP_ID) == sha256_hex(blob)
    finally:
        reset_mutation_context(token)


def test_catalog_uploads_game_cover_and_restores_it(tmp_path, monkeypatch):
    token = activate_test_context([tmp_path])
    try:
        _catalog_roundtrip(tmp_path, monkeypatch)
    finally:
        reset_mutation_context(token)


def _catalog_roundtrip(tmp_path, monkeypatch):
    root = tmp_path / "data" / "game_covers"
    monkeypatch.setattr("services.game_cover.game_covers_dir", lambda: root)
    service = GameCoverService()
    service.store_bytes(APP_ID, PAYLOAD)
    cloud = SqliteCloudBackend(tmp_path / "cloud.db")
    blobs = DirectoryBlobStore(tmp_path / "s3")
    device = _engine(tmp_path, cloud, blobs, "covers")
    card = device._game_card(APP_ID, "深空当铺")
    assert card["game_cover_sha256"] == sha256_hex(PAYLOAD)
    assert "cover_sha256" not in card
    device.local.upsert_mod(card, source_path="")
    device.local.enqueue("game", card)
    pushed = device.push()
    assert pushed.committed == 1
    assert blobs.exists(game_cover_object_key(card["game_cover_sha256"]))
    service.path_for(APP_ID).unlink()
    assert service.cached(APP_ID) is None
    device._restore_game_cover(card)
    assert service.cached(APP_ID).read_bytes() == PAYLOAD
    return device
