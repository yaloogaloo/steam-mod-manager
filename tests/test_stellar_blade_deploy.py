"""Stellar Blade deploy: configured mod directory, markers, ownership."""

from __future__ import annotations

import zipfile
from pathlib import Path

import pytest

from core.db_manager import (
    DEPLOY_STATUS_NOT_DEPLOYED,
    DEPLOY_TYPE_FOLDER_COPY,
    DEPLOY_TYPE_PALWORLD_PAK,
    DatabaseManager,
)
from core.mod_platform import FILE_TYPE_MAIN, FILE_TYPE_OPTIONAL, ModFileEntry, ModFilesBundle
from services.deploy import ModDeployer
from services.deploy_rules import (
    DEPLOY_TYPE_STELLAR_BLADE,
    resolve_deploy_type,
)
from services.deploy_rules.game_capabilities import (
    reset_game_capabilities_cache,
    set_game_capabilities_config_path,
)
from services.deploy_rules.manifest import load_manifest
from services.deploy_rules.stellar_blade import (
    STELLAR_BLADE_APP_ID,
    split_install_marker,
)
from tests.helpers.identity import create_steam_test_mod, prove_managed_folder

GAME = "Stellar Blade"
PAK = b"pak"
UTOC = b"utoc"
UCAS = b"ucas"


@pytest.fixture(autouse=True)
def _capability_cache() -> None:
    set_game_capabilities_config_path(None)
    reset_game_capabilities_cache()
    yield
    set_game_capabilities_config_path(None)
    reset_game_capabilities_cache()


@pytest.fixture()
def db(tmp_path: Path) -> DatabaseManager:
    DatabaseManager.reset_instance()
    manager = DatabaseManager(tmp_path / "stellar_blade.db")
    yield manager
    manager.close()
    DatabaseManager.reset_instance()


def _layout(tmp_path: Path, db: DatabaseManager, *, mod_path: Path | None = None) -> tuple[Path, Path]:
    install = tmp_path / "Game"
    (install / "SB" / "Binaries" / "Win64").mkdir(parents=True)
    (install / "SB" / "Content" / "Paks").mkdir(parents=True)
    default_mods = install / "SB" / "Content" / "Paks" / "~mods"
    default_mods.mkdir()
    mods = mod_path if mod_path is not None else default_mods
    mods.mkdir(parents=True, exist_ok=True)
    db.update_game_deploy_config(
        STELLAR_BLADE_APP_ID,
        name=GAME,
        install_path=str(install),
        mod_path=str(mods),
        deploy_type=DEPLOY_TYPE_FOLDER_COPY,
    )
    return install, mods


def _zip(path: Path, files: dict[str, bytes]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(path, "w") as handle:
        for name, data in files.items():
            handle.writestr(name.replace("\\", "/"), data)


def _seed(
    library: Path,
    db: DatabaseManager,
    *,
    folder: str,
    external_id: str,
    archive_name: str,
    files: dict[str, bytes],
) -> tuple[Path, str]:
    created = create_steam_test_mod(
        db,
        external_id=external_id,
        title=folder,
        app_id=STELLAR_BLADE_APP_ID,
        game_name=GAME,
    )
    mod_dir = library / GAME / folder
    mod_dir.mkdir(parents=True)
    _zip(mod_dir / archive_name, files)
    prove_managed_folder(
        db,
        mod_dir,
        handle=created.mod_id,
        title=folder,
        app_id=STELLAR_BLADE_APP_ID,
        game_name=GAME,
    )
    return mod_dir, str(created.internal_id)


def _pak_group(prefix: str = "") -> dict[str, bytes]:
    root = f"{prefix}/" if prefix else ""
    return {
        f"{root}outfit.pak": PAK,
        f"{root}outfit.utoc": UTOC,
        f"{root}outfit.ucas": UCAS,
    }


def _deploy(library: Path, db: DatabaseManager, frozen: str) -> dict:
    return ModDeployer(library_root=library, db=db).deploy_mod(frozen)


def _assert_pak_group(folder: Path, body: bytes = PAK) -> None:
    assert (folder / "outfit.pak").read_bytes() == body
    assert (folder / "outfit.utoc").read_bytes() == UTOC
    assert (folder / "outfit.ucas").read_bytes() == UCAS
    assert not (folder / "MyOutfit").exists()


def test_loose_pak_group_uses_archive_stem(tmp_path: Path, db: DatabaseManager) -> None:
    library = tmp_path / "mod"
    _install, mods = _layout(tmp_path, db)
    _mod, frozen = _seed(
        library,
        db,
        folder="Loose Record",
        external_id="81001",
        archive_name="MyOutfit.zip",
        files=_pak_group(),
    )
    result = _deploy(library, db, frozen)
    assert result["success"] is True, result
    assert result["deploy_type"] == DEPLOY_TYPE_STELLAR_BLADE
    _assert_pak_group(mods / "MyOutfit")
    manifest = load_manifest(library / GAME / "Loose Record")
    assert manifest is not None
    assert manifest.deploy_type == DEPLOY_TYPE_STELLAR_BLADE
    assert {Path(item.target).name for item in manifest.files} == {
        "outfit.pak",
        "outfit.utoc",
        "outfit.ucas",
    }


def test_single_inner_directory_is_kept(tmp_path: Path, db: DatabaseManager) -> None:
    library = tmp_path / "mod"
    _install, mods = _layout(tmp_path, db)
    _mod, frozen = _seed(
        library,
        db,
        folder="Wrapped Record",
        external_id="81002",
        archive_name="Archive.zip",
        files=_pak_group("MyOutfit"),
    )
    result = _deploy(library, db, frozen)
    assert result["success"] is True, result
    _assert_pak_group(mods / "MyOutfit")
    assert not (mods / "Archive").exists()
    assert not (mods / "MyOutfit" / "MyOutfit").exists()


def test_tilde_mods_wrapper_is_stripped(tmp_path: Path, db: DatabaseManager) -> None:
    library = tmp_path / "mod"
    _install, mods = _layout(tmp_path, db)
    _mod, frozen = _seed(
        library,
        db,
        folder="Marked Mods",
        external_id="81003",
        archive_name="MyOutfit.zip",
        files=_pak_group("SB/Content/Paks/~mods/Outfit"),
    )
    result = _deploy(library, db, frozen)
    assert result["success"] is True, result
    _assert_pak_group(mods / "Outfit")
    assert not (mods / "MyOutfit").exists()
    assert not (mods / "SB").exists()


def test_logicmods_maps_to_game_root(tmp_path: Path, db: DatabaseManager) -> None:
    library = tmp_path / "mod"
    install, mods = _layout(tmp_path, db)
    _mod, frozen = _seed(
        library,
        db,
        folder="Logic Record",
        external_id="81004",
        archive_name="Logic.zip",
        files={"Content/Paks/LogicMods/MyLogic/mod.pak": b"logic"},
    )
    deployer = ModDeployer(library_root=library, db=db)
    result = deployer.deploy_mod(frozen)
    assert result["success"] is True, result
    paks = install / "SB" / "Content" / "Paks"
    target = paks / "LogicMods" / "MyLogic" / "mod.pak"
    assert target.read_bytes() == b"logic"
    assert not (mods / "LogicMods").exists()
    assert not (mods / "Content").exists()
    assert not (mods / "MyLogic").exists()
    assert deployer.undeploy_mod(frozen)["success"] is True
    assert not target.exists()
    assert paks.is_dir()
    assert mods.is_dir()


def test_ue4ss_maps_to_win64(tmp_path: Path, db: DatabaseManager) -> None:
    library = tmp_path / "mod"
    install, mods = _layout(tmp_path, db)
    _mod, frozen = _seed(
        library,
        db,
        folder="UE4SS Record",
        external_id="81005",
        archive_name="Script.zip",
        files={"SB/Binaries/Win64/ue4ss/Mods/Nice/Scripts/main.lua": b"print(1)"},
    )
    deployer = ModDeployer(library_root=library, db=db)
    result = deployer.deploy_mod(frozen)
    assert result["success"] is True, result
    win64 = install / "SB" / "Binaries" / "Win64"
    target = win64 / "ue4ss" / "Mods" / "Nice" / "Scripts" / "main.lua"
    assert target.read_bytes() == b"print(1)"
    assert not (mods / "SB").exists()
    assert not (mods / "ue4ss").exists()
    assert deployer.undeploy_mod(frozen)["success"] is True
    assert not target.exists()
    assert win64.is_dir()
    assert not (mods / "Script").exists()


def test_one_archive_splits_pak_and_win64(tmp_path: Path, db: DatabaseManager) -> None:
    library = tmp_path / "mod"
    install, mods = _layout(tmp_path, db)
    files = _pak_group()
    files["SB/Binaries/Win64/ue4ss/Mods/Nice/Scripts/main.lua"] = b"lua"
    files["SB/Content/Paks/~mods/Outfit/marked.pak"] = b"marked"
    _mod, frozen = _seed(
        library,
        db,
        folder="Split Record",
        external_id="81006",
        archive_name="MyOutfit.zip",
        files=files,
    )
    result = _deploy(library, db, frozen)
    assert result["success"] is True, result
    _assert_pak_group(mods / "MyOutfit")
    assert (mods / "Outfit" / "marked.pak").read_bytes() == b"marked"
    assert (
        install / "SB" / "Binaries" / "Win64" / "ue4ss" / "Mods" / "Nice" / "Scripts" / "main.lua"
    ).read_bytes() == b"lua"
    assert not (mods / "SB").exists()


def test_cns_maps_under_configured_mod_path(tmp_path: Path, db: DatabaseManager) -> None:
    library = tmp_path / "mod"
    _install, mods = _layout(tmp_path, db)
    _mod, frozen = _seed(
        library,
        db,
        folder="CNS Record",
        external_id="81007",
        archive_name="Nano.zip",
        files={"CustomNanosuitSystem/Json/outfit.json": b"{}"},
    )
    result = _deploy(library, db, frozen)
    assert result["success"] is True, result
    assert (mods / "CustomNanosuitSystem" / "Json" / "outfit.json").read_bytes() == b"{}"
    assert not (mods / "Nano").exists()


def test_checkbox_deploys_only_selected_files(tmp_path: Path, db: DatabaseManager) -> None:
    library = tmp_path / "mod"
    install, mods = _layout(tmp_path, db)
    mod_dir, frozen = _seed(
        library,
        db,
        folder="Multi File",
        external_id="81008",
        archive_name="Main-1.zip",
        files=_pak_group(),
    )
    _zip(
        mod_dir / "Optional-Logic.zip",
        {"Content/Paks/LogicMods/OptLogic/mod.pak": b"opt"},
    )
    _zip(
        mod_dir / "Other-Win64.zip",
        {"SB/Binaries/Win64/ue4ss/Mods/Skip/Scripts/main.lua": b"nope"},
    )
    db.set_mod_files(
        _pk(db, frozen),
        ModFilesBundle(
            files=[
                ModFileEntry(
                    id="main",
                    filename="Main-1.zip",
                    path="Main-1.zip",
                    type=FILE_TYPE_MAIN,
                    selected_for_deploy=True,
                ),
                ModFileEntry(
                    id="opt",
                    filename="Optional-Logic.zip",
                    path="Optional-Logic.zip",
                    type=FILE_TYPE_OPTIONAL,
                    selected_for_deploy=True,
                ),
                ModFileEntry(
                    id="other",
                    filename="Other-Win64.zip",
                    path="Other-Win64.zip",
                    type=FILE_TYPE_OPTIONAL,
                    selected_for_deploy=False,
                ),
            ]
        ),
    )
    result = _deploy(library, db, frozen)
    assert result["success"] is True, result
    _assert_pak_group(mods / "Main-1")
    assert (
        install / "SB" / "Content" / "Paks" / "LogicMods" / "OptLogic" / "mod.pak"
    ).read_bytes() == b"opt"
    assert not (install / "SB" / "Binaries" / "Win64" / "ue4ss" / "Mods" / "Skip").exists()


def test_overwrite_then_undeploy_keeps_current_owner(
    tmp_path: Path, db: DatabaseManager
) -> None:
    library = tmp_path / "mod"
    _install, mods = _layout(tmp_path, db)
    shared = {"SB/Content/Paks/~mods/Outfit/outfit.pak": b"AAA"}
    _mod_a, frozen_a = _seed(
        library,
        db,
        folder="Mod A",
        external_id="81009",
        archive_name="A.zip",
        files=dict(shared),
    )
    shared["SB/Content/Paks/~mods/Outfit/outfit.pak"] = b"BBB"
    _mod_b, frozen_b = _seed(
        library,
        db,
        folder="Mod B",
        external_id="81010",
        archive_name="B.zip",
        files=shared,
    )
    deployer = ModDeployer(library_root=library, db=db)
    assert deployer.deploy_mod(frozen_a)["success"] is True
    assert (mods / "Outfit" / "outfit.pak").read_bytes() == b"AAA"
    assert deployer.deploy_mod(frozen_b)["success"] is True
    assert (mods / "Outfit" / "outfit.pak").read_bytes() == b"BBB"

    removed_a = deployer.undeploy_mod(frozen_a)
    assert removed_a["success"] is True, removed_a
    assert (mods / "Outfit" / "outfit.pak").read_bytes() == b"BBB"
    assert load_manifest(library / GAME / "Mod A") is None
    assert load_manifest(library / GAME / "Mod B") is not None

    removed_b = deployer.undeploy_mod(frozen_b)
    assert removed_b["success"] is True, removed_b
    assert not (mods / "Outfit" / "outfit.pak").exists()
    assert load_manifest(library / GAME / "Mod B") is None

    again = deployer.deploy_mod(frozen_a)
    assert again["success"] is True, again
    assert (mods / "Outfit" / "outfit.pak").read_bytes() == b"AAA"
    again_b = deployer.deploy_mod(frozen_b)
    assert again_b["success"] is True, again_b
    assert (mods / "Outfit" / "outfit.pak").read_bytes() == b"BBB"


def test_loose_name_collision_does_not_merge(tmp_path: Path, db: DatabaseManager) -> None:
    library = tmp_path / "mod"
    _install, mods = _layout(tmp_path, db)
    _mod_a, frozen_a = _seed(
        library,
        db,
        folder="First Outfit",
        external_id="81011",
        archive_name="MyOutfit.zip",
        files=_pak_group(),
    )
    files_b = _pak_group()
    files_b["outfit.pak"] = b"BBB"
    _mod_b, frozen_b = _seed(
        library,
        db,
        folder="Second Outfit",
        external_id="81012",
        archive_name="MyOutfit.zip",
        files=files_b,
    )
    deployer = ModDeployer(library_root=library, db=db)
    assert deployer.deploy_mod(frozen_a)["success"] is True
    assert deployer.deploy_mod(frozen_b)["success"] is True
    assert (mods / "MyOutfit" / "outfit.pak").read_bytes() == PAK
    other = mods / "mod_81012" / "outfit.pak"
    assert other.read_bytes() == b"BBB"
    assert deployer.undeploy_mod(frozen_a)["success"] is True
    assert other.read_bytes() == b"BBB"
    assert not (mods / "MyOutfit").exists()


def test_redeploy_does_not_nest_directories(tmp_path: Path, db: DatabaseManager) -> None:
    library = tmp_path / "mod"
    _install, mods = _layout(tmp_path, db)
    mod_dir, frozen = _seed(
        library,
        db,
        folder="Repeat",
        external_id="81013",
        archive_name="MyOutfit.zip",
        files=_pak_group(),
    )
    deployer = ModDeployer(library_root=library, db=db)
    assert deployer.deploy_mod(frozen)["success"] is True
    assert deployer.deploy_mod(frozen)["success"] is True
    _assert_pak_group(mods / "MyOutfit")
    redeployed = deployer.redeploy_mod(frozen)
    assert redeployed["success"] is True, redeployed
    _assert_pak_group(mods / "MyOutfit")
    manifest = load_manifest(mod_dir)
    assert manifest is not None
    assert len(manifest.files) == 3
    removed = deployer.undeploy_mod(frozen)
    assert removed["success"] is True, removed
    assert not (mods / "MyOutfit").exists()
    info = db.get_mod_deploy_info(_pk(db, frozen))
    assert info is not None
    assert info.deploy_status == DEPLOY_STATUS_NOT_DEPLOYED
    assert load_manifest(mod_dir) is None


def test_changed_mod_path_is_used(tmp_path: Path, db: DatabaseManager) -> None:
    library = tmp_path / "mod"
    install, mods = _layout(tmp_path, db)
    _mod, frozen = _seed(
        library,
        db,
        folder="Moved",
        external_id="81014",
        archive_name="MyOutfit.zip",
        files=_pak_group(),
    )
    deployer = ModDeployer(library_root=library, db=db)
    assert deployer.deploy_mod(frozen)["success"] is True
    assert (mods / "MyOutfit" / "outfit.pak").is_file()
    assert deployer.undeploy_mod(frozen)["success"] is True
    custom = tmp_path / "custom_mods"
    custom.mkdir()
    db.update_game_deploy_config(
        STELLAR_BLADE_APP_ID,
        name=GAME,
        install_path=str(install),
        mod_path=str(custom),
        deploy_type=DEPLOY_TYPE_FOLDER_COPY,
    )
    assert deployer.deploy_mod(frozen)["success"] is True
    _assert_pak_group(custom / "MyOutfit")
    assert not (mods / "MyOutfit").exists()


def test_unresolved_special_target_is_not_guessed(
    tmp_path: Path, db: DatabaseManager
) -> None:
    library = tmp_path / "mod"
    mods = tmp_path / "custom_mods"
    mods.mkdir()
    db.update_game_deploy_config(
        STELLAR_BLADE_APP_ID,
        name=GAME,
        install_path="",
        mod_path=str(mods),
        deploy_type=DEPLOY_TYPE_FOLDER_COPY,
    )
    _mod, frozen = _seed(
        library,
        db,
        folder="No Root",
        external_id="81015",
        archive_name="Logic.zip",
        files={"Content/Paks/LogicMods/MyLogic/mod.pak": b"logic"},
    )
    result = _deploy(library, db, frozen)
    assert result["success"] is False
    assert "未猜测" in str(result.get("error") or "")
    assert list(mods.rglob("*")) == []


def test_ambiguous_dll_is_refused(tmp_path: Path, db: DatabaseManager) -> None:
    library = tmp_path / "mod"
    install, mods = _layout(tmp_path, db)
    _mod, frozen = _seed(
        library,
        db,
        folder="Bare Dll",
        external_id="81016",
        archive_name="Plugin.zip",
        files={"plugin.dll": b"MZ"},
    )
    result = _deploy(library, db, frozen)
    assert result["success"] is False
    assert "plugin.dll" in str(result.get("error") or "")
    win64 = install / "SB" / "Binaries" / "Win64"
    assert list(win64.iterdir()) == []
    assert list(mods.iterdir()) == []


def test_marker_accepts_backslash_and_prefers_longest() -> None:
    kind, remainder = split_install_marker(
        "Wrapper\\SB\\Content\\Paks\\~mods\\Outfit\\outfit.pak"
    )
    assert kind == "mods"
    assert remainder == "Outfit/outfit.pak"
    kind, remainder = split_install_marker(
        "SB/Binaries/Win64/ue4ss/Mods/Nice/Scripts/main.lua"
    )
    assert kind == "ue4ss"
    assert remainder == "Nice/Scripts/main.lua"
    kind, remainder = split_install_marker("Paks/LogicMods/MyLogic/mod.pak")
    assert kind == "logic"
    assert remainder == "MyLogic/mod.pak"
    assert split_install_marker("plugin.dll") is None


def test_other_games_keep_their_deploy_type() -> None:
    assert resolve_deploy_type(1623730, "folder_copy") == DEPLOY_TYPE_PALWORLD_PAK
    assert resolve_deploy_type(100, "folder_copy") == DEPLOY_TYPE_FOLDER_COPY
    assert resolve_deploy_type(1771300, "folder_copy") == "kcd2_mod_manifest"
    assert resolve_deploy_type(STELLAR_BLADE_APP_ID, "folder_copy") == (
        DEPLOY_TYPE_STELLAR_BLADE
    )


def test_strategy_ignores_source_platform() -> None:
    text = Path("services/deploy_rules/stellar_blade.py").read_text(encoding="utf-8")
    lowered = text.casefold()
    for token in ("nexus", "patreon", "ayaka", "github", "source_url"):
        assert token not in lowered


def _pk(db: DatabaseManager, frozen: str) -> str:
    from services.identity_service import resolve_mod_pk

    return resolve_mod_pk(frozen, db=db)
