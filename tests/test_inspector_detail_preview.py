"""Inspector detail-preview is DB-local; full detail skips file-list reconcile."""
from __future__ import annotations

from pathlib import Path

import pytest

from frontend.library_adapter import Asset, LibraryAdapter
from frontend.web_bridge import LibraryBridge


def test_detail_handler_does_not_reconcile_files():
    text = Path("frontend/web_bridge.py").read_text(encoding="utf-8")
    marker = "if operation == 'detail':"
    start = text.index(marker)
    end = text.index("if operation == 'cover':", start)
    body = text[start:end]
    assert "ensure_other_file_list" not in body
    assert "detail-preview" in text
    assert "inspector_actions_preview" in text


def test_detail_preview_payload_and_disabled_actions(tmp_path: Path):
    from core.db_manager import DatabaseManager
    from core.mod_platform import PLATFORM_OTHER
    from services.identity_service import create_mod_identity, identity_create_scope

    DatabaseManager.reset_instance()
    db = DatabaseManager(tmp_path / "preview.db")
    folder = tmp_path / "mod"
    folder.mkdir()
    with identity_create_scope():
        created = create_mod_identity(
            db,
            platform=PLATFORM_OTHER,
            external_id="local/preview-test",
            title="Preview Mod",
            app_id=1623730,
            game_name="Palworld",
            operation="import",
        )
    db.update_mod_identity_fields(
        created.mod_id, last_known_path=str(folder), folder_present=True
    )
    db.update_mod_user_metadata(
        created.mod_id,
        {
            "display_name": "Preview Mod",
            "custom_description": "LOCAL DB DESCRIPTION",
            "user_notes": "",
            "favorite": False,
        },
    )
    adapter = LibraryAdapter(db, writable=False)
    bridge = LibraryBridge.__new__(LibraryBridge)
    bridge.adapter = adapter
    bridge.resources = None
    asset = Asset(
        internal_id=str(created.internal_id),
        workspace_id=str(created.workspace_id or ""),
        mod_pk=int(created.mod_id),
        managed_path=str(folder),
        name="Preview Mod",
        platform="other",
        deployed=False,
        favorite=False,
        category="",
        cover="",
        status="",
        app_id=1623730,
        game_name="Palworld",
    )
    info = db.get_mod_display_info(asset.mod_pk)
    preview = bridge._inspector_detail_payload(
        asset,
        info,
        description="LOCAL DB DESCRIPTION",
        source="db.custom_description",
        size=None,
        evidence={"state": "preview", "message": "x"},
        actions=bridge.inspector_actions_preview(asset),
        preview=True,
    )
    assert preview["preview"] is True
    assert preview["description"] == "LOCAL DB DESCRIPTION"
    assert "LOCAL DB DESCRIPTION" in preview["html"]
    assert preview["actions"]["primary"]["enabled"] is False
    assert preview["actions"]["edit"]["enabled"] is False
    db.close()
    DatabaseManager.reset_instance()


def test_local_size_uses_cache(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    from core.db_manager import DatabaseManager
    from core.mod_platform import PLATFORM_OTHER
    from services.identity_service import create_mod_identity, identity_create_scope

    DatabaseManager.reset_instance()
    db = DatabaseManager(tmp_path / "size.db")
    folder = tmp_path / "sized"
    folder.mkdir()
    (folder / ".info").mkdir()
    (folder / ".info" / "internal_id").write_text("x", encoding="utf-8")
    with identity_create_scope():
        created = create_mod_identity(
            db,
            platform=PLATFORM_OTHER,
            external_id="local/size-test",
            title="Size Mod",
            app_id=1623730,
            game_name="Palworld",
            operation="import",
        )
    # Prove folder identity for adapter.folder()
    (folder / ".info" / "internal_id").write_text(
        str(created.internal_id), encoding="utf-8"
    )
    db.update_mod_identity_fields(
        created.mod_id, last_known_path=str(folder), folder_present=True
    )
    adapter = LibraryAdapter(db, writable=False)
    asset = Asset(
        internal_id=str(created.internal_id),
        workspace_id=str(created.workspace_id or ""),
        mod_pk=int(created.mod_id),
        managed_path=str(folder),
        name="Size Mod",
        platform="other",
        deployed=False,
        favorite=False,
        category="",
        cover="",
        status="",
        app_id=1623730,
    )
    seen: list[bool] = []

    def fake_size(root, use_cache=True):
        seen.append(bool(use_cache))
        return 5

    monkeypatch.setattr(adapter, "folder", lambda _asset: folder)
    monkeypatch.setattr("services.dir_size.directory_size", fake_size)
    assert adapter.local_size(asset) == 5
    assert seen == [True]
    db.close()
    DatabaseManager.reset_instance()


def test_app_js_inspect_uses_preview_and_cache():
    text = Path("frontend/web/app.js").read_text(encoding="utf-8")
    assert "detailCache" in text
    assert "detail-preview" in text
    assert "rememberDetail" in text
    assert "cachedDetail" in text
    # Must not blank size on every click anymore.
    assert "a.size = null" not in text.split("async function inspect")[1].split(
        "function manageableModFiles"
    )[0]
