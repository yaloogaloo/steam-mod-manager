"""Side-effect contract after Inspector click-latency ownership move."""
from __future__ import annotations

import zipfile
from pathlib import Path
from core.db_manager import DatabaseManager
from core.mod_platform import PLATFORM_OTHER, ModFileEntry, ModFilesBundle, SOURCE_TYPE_OTHER
from frontend.asset_management import state as asset_state
from frontend.library_adapter import Asset, LibraryAdapter
from frontend.web_bridge import LibraryBridge, ensure_other_file_list
from services.identity_service import create_mod_identity, identity_create_scope
from services.mutation_context import activate_test_context


def _zip(path: Path, inner: str, payload: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(path, "w") as archive:
        archive.writestr(inner, payload.encode("utf-8"))


def _seed_other(tmp_path: Path):
    DatabaseManager.reset_instance()
    db = DatabaseManager(tmp_path / "side.db")
    folder = tmp_path / "mod" / "Pack"
    folder.mkdir(parents=True)
    _zip(folder / "a.zip", "a.txt", "A")
    _zip(folder / "b.zip", "b.txt", "B")
    with identity_create_scope():
        created = create_mod_identity(
            db,
            platform=PLATFORM_OTHER,
            external_id="local/side-effect",
            title="Side Pack",
            app_id=1623730,
            game_name="Palworld",
            operation="import",
        )
    db.update_mod_identity_fields(
        created.mod_id, last_known_path=str(folder), folder_present=True
    )
    (folder / ".info").mkdir(exist_ok=True)
    (folder / ".info" / "internal_id").write_text(
        str(created.internal_id), encoding="utf-8"
    )
    db.set_mod_files(
        created.mod_id,
        ModFilesBundle(
            files=[
                ModFileEntry(
                    id="keep-a",
                    filename="a.zip",
                    path="a.zip",
                    source_type=SOURCE_TYPE_OTHER,
                    selected_for_deploy=True,
                    enabled=True,
                    metadata={"description": "KEEP"},
                )
            ]
        ),
    )
    activate_test_context([tmp_path])
    adapter = LibraryAdapter(db, writable=True)
    asset = Asset(
        internal_id=str(created.internal_id),
        workspace_id=str(created.workspace_id or ""),
        mod_pk=int(created.mod_id),
        managed_path=str(folder),
        name="Side Pack",
        platform=PLATFORM_OTHER,
        deployed=False,
        favorite=False,
        category="",
        cover="",
        status="",
        app_id=1623730,
        game_name="Palworld",
    )
    return db, adapter, asset, folder


def _bridge(adapter, asset, *, snapshot: int = 1):
    bridge = LibraryBridge.__new__(LibraryBridge)
    bridge.adapter = adapter
    bridge.resources = None
    bridge._lock = __import__("threading").RLock()
    bridge._assets = {"t-side": asset}
    bridge._snapshots = {"t-side": snapshot}
    bridge._generation = snapshot
    bridge._game = "1623730"
    bridge._closed = False
    return bridge


def test_detail_still_skips_reconcile_and_preview_disables_writes(tmp_path: Path):
    text = Path("frontend/web_bridge.py").read_text(encoding="utf-8")
    body = text[text.index("if operation == 'detail':") : text.index("if operation == 'cover':")]
    assert "ensure_other_file_list" not in body
    assert "ensure-managed-files" in text

    db, adapter, asset, _folder = _seed_other(tmp_path)
    bridge = _bridge(adapter, asset)
    preview = bridge.inspector_actions_preview(asset)
    assert preview["primary"]["enabled"] is False
    assert preview["edit"]["enabled"] is False
    assert len(db.get_mod_files(asset.mod_pk).files) == 1
    db.close()
    DatabaseManager.reset_instance()


def test_file_management_entry_reconciles_incomplete_other(tmp_path: Path):
    db, adapter, asset, folder = _seed_other(tmp_path)
    bridge = _bridge(adapter, asset)
    assert len(db.get_mod_files(asset.mod_pk).files) == 1

    synced = bridge.execute("ensure-managed-files", {"token": "t-side"})
    assert synced["count"] == 2
    files = db.get_mod_files(asset.mod_pk).files
    assert len(files) == 2
    assert files[0].id == "keep-a"
    assert files[0].selected_for_deploy is True
    assert (files[0].metadata or {}).get("description") == "KEEP"

    db.set_mod_files(
        asset.mod_pk,
        ModFilesBundle(
            files=[
                ModFileEntry(
                    id="keep-a",
                    filename="a.zip",
                    path="a.zip",
                    source_type=SOURCE_TYPE_OTHER,
                    selected_for_deploy=True,
                    enabled=True,
                    metadata={"description": "KEEP"},
                )
            ]
        ),
    )
    # Direct ownership helper used by asset-management.state
    ensure_other_file_list(bridge, asset)
    assert len(db.get_mod_files(asset.mod_pk).files) == 2

    data = asset_state(
        bridge,
        {
            "token": "t-side",
            "internal_id": asset.internal_id,
            "game": "1623730",
            "snapshot": 1,
        },
    )
    assert len(data["files"]["files"]) == 2
    db.close()
    DatabaseManager.reset_instance()


def test_app_js_cache_invalidation_hooks():
    text = Path("frontend/web/app.js").read_text(encoding="utf-8")
    assert "S.detailCache.clear()" in text
    assert "S.detailCache.delete" in text
    assert "rememberDetail(asset.internal_id, S.details)" in text
    assert "syncManagedFilesForInspector" in text
    assert "ensure-managed-files" in text
    assert "epoch !== S.detailEpoch || S.current?.token !== a.token" in text
