"""WH3 non-Workshop (Other) .pack lifecycle under isolated roots.

Proves register → deploy → order projection → undeploy → redeploy for
supported Case B (library archive → workshop unzip). Also documents the
loose-library-.pack gap and that games.deploy_type=folder_copy is remapped.
"""
from __future__ import annotations

import hashlib
import zipfile
from pathlib import Path

import pytest

from core.db_manager import DatabaseManager
from core.mod_platform import PLATFORM_OTHER
from services.deploy import ModDeployer
from services.deploy_rules import (
    DEPLOY_TYPE_WARHAMMER3,
    WARHAMMER3_APP_ID,
    resolve_deploy_type,
)
from services.importers.importer_base import ImportContext
from services.importers.other import OtherImporter
from services.mutation_context import activate_test_context
from services.wh3_activation import (
    WH3_CANONICAL_ORDER_FILENAME,
    WH3_WORKSHOP_MOD_MISSING,
    load_saved_order,
    persist_load_order,
    sync_used_mods_txt,
)

WH3 = WARHAMMER3_APP_ID


@pytest.fixture()
def env(tmp_path: Path):
    activate_test_context([tmp_path])
    DatabaseManager.reset_instance()
    db = DatabaseManager(tmp_path / "data" / "mod_manager.db")
    library = tmp_path / "library"
    library.mkdir(parents=True)
    install = tmp_path / "WH3Install"
    install.mkdir(parents=True)
    mod_path = tmp_path / "Warhammer3Data"
    mod_path.mkdir(parents=True)
    workshop = tmp_path / "steamapps" / "workshop" / "content" / str(WH3)
    workshop.mkdir(parents=True)
    db.update_game_deploy_config(
        WH3,
        name="Total War: WARHAMMER III",
        install_path=str(install),
        mod_path=str(mod_path),
        workshop_path=str(workshop),
        deploy_type="folder_copy",
    )
    yield {
        "root": tmp_path,
        "db": db,
        "library": library,
        "install": install,
        "mod_path": mod_path,
        "workshop": workshop,
    }
    db.close()
    DatabaseManager.reset_instance()


def _zip(path: Path, files: dict[str, bytes]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(path, "w") as zf:
        for name, data in files.items():
            zf.writestr(name, data)


def _sha(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _internal_id(db: DatabaseManager, mod_pk: str | int) -> str:
    row = db._conn.execute(
        "SELECT internal_id FROM mods WHERE mod_id = ?",
        (int(mod_pk),),
    ).fetchone()
    assert row is not None
    return str(row[0])


def _deploy_status(db: DatabaseManager, mod_pk: str | int) -> str:
    row = db._conn.execute(
        "SELECT deploy_status FROM mods WHERE mod_id = ?",
        (int(mod_pk),),
    ).fetchone()
    assert row is not None
    return str(row[0] or "")


def test_resolve_deploy_type_folder_copy_is_safe_compat(env):
    assert resolve_deploy_type(WH3, "folder_copy") == DEPLOY_TYPE_WARHAMMER3
    assert resolve_deploy_type(WH3, "palworld_pak") == DEPLOY_TYPE_WARHAMMER3
    assert resolve_deploy_type(WH3, DEPLOY_TYPE_WARHAMMER3) == DEPLOY_TYPE_WARHAMMER3


def test_other_loose_pack_folder_deploy_fails_without_workshop_presence(env):
    """Product contract: library path never becomes used_mods load directory."""
    src = env["root"] / "incoming" / "LoosePackMod"
    src.mkdir(parents=True)
    (src / "manual.pack").write_bytes(b"PACK")
    result = OtherImporter(db=env["db"]).import_mod(
        source_folder=src,
        title="LoosePackMod",
        app_id=WH3,
        library_root=env["library"],
        game_name="Total War: WARHAMMER III",
        context=ImportContext(game_id=WH3, game_name="Total War: WARHAMMER III"),
    )
    assert result.success is True, result.error
    assert result.managed_path
    iid = _internal_id(env["db"], result.mod_id)
    deploy = ModDeployer(library_root=env["library"], db=env["db"]).deploy_mod(iid)
    assert deploy["success"] is False
    err = str(deploy.get("error") or "")
    assert WH3_WORKSHOP_MOD_MISSING in err or "Workshop" in err
    used = env["install"] / "used_mods.txt"
    if used.is_file():
        text = used.read_text(encoding="utf-8")
        assert str(result.managed_path) not in text
        assert "manual.pack" not in text


def test_other_archive_register_deploy_order_undeploy_redeploy(env):
    src = env["root"] / "incoming" / "ManualArchive"
    src.mkdir(parents=True)
    _zip(
        src / "payload.zip",
        {"nested/manual_a.pack": b"A", "nested/manual_b.pack": b"B"},
    )
    imported = OtherImporter(db=env["db"]).import_mod(
        source_folder=src,
        title="ManualArchive",
        app_id=WH3,
        library_root=env["library"],
        game_name="Total War: WARHAMMER III",
        context=ImportContext(game_id=WH3, game_name="Total War: WARHAMMER III"),
    )
    assert imported.success is True, imported.error
    pk = str(imported.mod_id)
    managed = Path(imported.managed_path)
    assert (managed / "payload.zip").is_file()
    info = env["db"].get_mod_display_info(pk)
    assert info is not None
    assert str(info.platform or "") == PLATFORM_OTHER
    iid = _internal_id(env["db"], pk)
    assert iid

    deployer = ModDeployer(library_root=env["library"], db=env["db"])
    first = deployer.deploy_mod(iid)
    assert first["success"] is True, first
    assert first.get("deploy_type") == DEPLOY_TYPE_WARHAMMER3
    assert list(env["mod_path"].glob("*.pack")) == []
    unzip = env["workshop"] / "ManualArchive_unzip"
    packs = {p.name.lower() for p in unzip.rglob("*.pack")}
    assert packs == {"manual_a.pack", "manual_b.pack"}
    used = env["install"] / "used_mods.txt"
    text = used.read_text(encoding="utf-8")
    assert "ManualArchive_unzip" in text
    assert 'mod "manual_a.pack";' in text
    assert 'mod "manual_b.pack";' in text
    assert str(managed) not in text
    assert _deploy_status(env["db"], pk) == "deployed"

    # Order JSON must stay under the pytest-isolated load_order_dir (conftest),
    # never the production config/load_order path.
    from core.paths import load_order_dir

    persist_load_order([iid], db=env["db"], library_root=env["library"])
    sync_used_mods_txt(env["db"], library_root=env["library"])
    order = load_saved_order(env["db"])
    assert order == [iid]
    isolated_order = load_order_dir() / WH3_CANONICAL_ORDER_FILENAME
    assert isolated_order.is_file()
    prod_order = (
        Path(__file__).resolve().parents[1] / "config" / "load_order" / "wh3.json"
    )
    assert isolated_order.resolve() != prod_order.resolve()
    assert "_tmp" in str(isolated_order.resolve())
    text2 = used.read_text(encoding="utf-8")
    assert "ManualArchive_unzip" in text2

    before_zip = _sha(managed / "payload.zip")
    undeploy = deployer.undeploy_mod(iid)
    assert undeploy["success"] is True, undeploy
    assert _sha(managed / "payload.zip") == before_zip
    assert _deploy_status(env["db"], pk) != "deployed"
    text3 = used.read_text(encoding="utf-8") if used.is_file() else ""
    assert 'mod "manual_a.pack";' not in text3
    assert 'mod "manual_b.pack";' not in text3

    second = deployer.deploy_mod(iid)
    assert second["success"] is True, second
    text4 = used.read_text(encoding="utf-8")
    assert 'mod "manual_a.pack";' in text4
    assert 'mod "manual_b.pack";' in text4
    assert _deploy_status(env["db"], pk) == "deployed"

    DatabaseManager.reset_instance()
    db2 = DatabaseManager(env["root"] / "data" / "mod_manager.db")
    assert _deploy_status(db2, pk) == "deployed"
    db2.close()
    DatabaseManager.reset_instance()


def test_other_archive_does_not_write_through_workshop_to_library(env):
    """Ownership: workshop unzip is a staging copy; library zip stays authoritative."""
    src = env["root"] / "incoming" / "Owned"
    src.mkdir(parents=True)
    _zip(src / "owned.zip", {"owned.pack": b"OWN"})
    imported = OtherImporter(db=env["db"]).import_mod(
        source_folder=src,
        title="OwnedMod",
        app_id=WH3,
        library_root=env["library"],
        game_name="Total War: WARHAMMER III",
        context=ImportContext(game_id=WH3, game_name="Total War: WARHAMMER III"),
    )
    assert imported.success
    managed = Path(imported.managed_path)
    zip_sha = _sha(managed / "owned.zip")
    iid = _internal_id(env["db"], imported.mod_id)
    deployer = ModDeployer(library_root=env["library"], db=env["db"])
    assert deployer.deploy_mod(iid)["success"] is True
    unzip_pack = next((env["workshop"] / "OwnedMod_unzip").rglob("*.pack"))
    unzip_pack.write_bytes(b"TAMPER")
    assert _sha(managed / "owned.zip") == zip_sha
    assert deployer.undeploy_mod(iid)["success"] is True
    assert deployer.deploy_mod(iid)["success"] is True
    assert _sha(managed / "owned.zip") == zip_sha
