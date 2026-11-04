"""Cyberpunk 2077 deploy: configured mod directory plus explicit game-root trees.

Isolated only — every path lives under pytest ``tmp_path``. No real game
installation, production library, or ``E:\\mod`` is touched.
"""

from __future__ import annotations

import json
import zipfile
from pathlib import Path

import pytest

from core.db_manager import (
    DEPLOY_STATUS_NOT_DEPLOYED,
    DEPLOY_TYPE_FOLDER_COPY,
    DatabaseManager,
)
from core.mod_platform import (
    FILE_TYPE_MAIN,
    FILE_TYPE_OPTIONAL,
    ModFileEntry,
    ModFilesBundle,
)
from services.deploy import ModDeployer
from services.deploy_rules import (
    DEPLOY_TYPE_CYBERPUNK_2077,
    resolve_deploy_type,
)
from services.deploy_rules.base import DeployContext
from services.deploy_rules.cyberpunk_2077 import (
    CYBERPUNK_2077_APP_ID,
    split_install_marker,
)
from services.deploy_rules.game_capabilities import (
    reset_game_capabilities_cache,
    set_game_capabilities_config_path,
)
from services.deploy_rules.manifest import DeployManifest, load_manifest
from services.deploy_security import (
    ManifestSecurityError,
    collect_allowed_target_roots,
    validate_manifest_targets,
)
from tests.helpers.identity import create_steam_test_mod, prove_managed_folder

GAME = "Cyberpunk 2077"
ARCHIVE = b"archive-body"
XL = b"xl-body"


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
    manager = DatabaseManager(tmp_path / "cyberpunk_2077.db")
    yield manager
    manager.close()
    DatabaseManager.reset_instance()


def _layout(
    tmp_path: Path,
    db: DatabaseManager,
    *,
    mod_path: Path | None = None,
    install_path: str | None = None,
) -> tuple[Path, Path]:
    """Isolated Cyberpunk 2077 install root + configured mod directory."""
    install = tmp_path / "Game"
    (install / "archive" / "pc" / "mod").mkdir(parents=True, exist_ok=True)
    (install / "bin" / "x64").mkdir(parents=True, exist_ok=True)
    (install / "r6" / "scripts").mkdir(parents=True, exist_ok=True)
    (install / "r6" / "tweaks").mkdir(parents=True, exist_ok=True)
    (install / "red4ext" / "plugins").mkdir(parents=True, exist_ok=True)
    (install / "engine" / "config").mkdir(parents=True, exist_ok=True)
    (install / "mods").mkdir(parents=True, exist_ok=True)
    # Default mod_path is intentionally NOT archive/pc/mod so tests prove
    # loose .archive targeting is independent of the user-configured path.
    default_mods = tmp_path / "configured_mod_path"
    mods = mod_path if mod_path is not None else default_mods
    mods.mkdir(parents=True, exist_ok=True)
    db.update_game_deploy_config(
        CYBERPUNK_2077_APP_ID,
        name=GAME,
        install_path=str(install) if install_path is None else install_path,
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
        app_id=CYBERPUNK_2077_APP_ID,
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
        app_id=CYBERPUNK_2077_APP_ID,
        game_name=GAME,
    )
    return mod_dir, str(created.internal_id)


def _deploy(library: Path, db: DatabaseManager, frozen: str) -> dict:
    return ModDeployer(library_root=library, db=db).deploy_mod(frozen)


def _deployer(library: Path, db: DatabaseManager) -> ModDeployer:
    return ModDeployer(library_root=library, db=db)


def _pk(db: DatabaseManager, frozen: str) -> str:
    from services.identity_service import resolve_mod_pk

    return resolve_mod_pk(frozen, db=db)


# --- Rule 2: plain .archive → <game root>/archive/pc/mod (not mod_path) ----


def test_plain_archive_lands_in_game_archive_pc_mod(
    tmp_path: Path, db: DatabaseManager
) -> None:
    library = tmp_path / "mod"
    install, mods = _layout(tmp_path, db)
    archive_mod = install / "archive" / "pc" / "mod"
    _mod, frozen = _seed(
        library,
        db,
        folder="Body Textures",
        external_id="2077001",
        archive_name="BodyTextures.zip",
        files={
            "BodyTextures.archive": ARCHIVE,
            "BodyTextures.archive.xl": XL,
        },
    )
    result = _deploy(library, db, frozen)
    assert result["success"] is True, result
    assert result["deploy_type"] == DEPLOY_TYPE_CYBERPUNK_2077
    assert (archive_mod / "BodyTextures.archive").read_bytes() == ARCHIVE
    # Non-.archive loose sidecars still follow configured mod_path.
    assert (mods / "BodyTextures.archive.xl").read_bytes() == XL
    assert not (mods / "BodyTextures.archive").exists()
    assert not (mods / "BodyTextures").exists()
    assert not (install / "BodyTextures.archive").exists()


def test_loose_archive_ignores_mod_path_equal_to_game_root(
    tmp_path: Path, db: DatabaseManager
) -> None:
    """Even when mod_path is wrongly set to the game root, .archive goes to
    archive/pc/mod — never the game root."""
    library = tmp_path / "mod"
    install, _wrong = _layout(tmp_path, db, mod_path=tmp_path / "Game")
    assert Path(db.get_game_deploy_config(CYBERPUNK_2077_APP_ID).mod_path) == install
    _mod, frozen = _seed(
        library,
        db,
        folder="2B Voice",
        external_id="207710715",
        archive_name="2B.zip",
        files={
            "2B_basegame.archive": ARCHIVE,
            "2B_PhantomLiberty.archive": b"pl-archive",
        },
    )
    result = _deploy(library, db, frozen)
    assert result["success"] is True, result
    archive_mod = install / "archive" / "pc" / "mod"
    assert (archive_mod / "2B_basegame.archive").read_bytes() == ARCHIVE
    assert (archive_mod / "2B_PhantomLiberty.archive").read_bytes() == b"pl-archive"
    assert not (install / "2B_basegame.archive").exists()
    assert not (install / "2B_PhantomLiberty.archive").exists()
    man = load_manifest(library / GAME / "2B Voice")
    assert man is not None
    targets = {Path(item.target).resolve() for item in man.files}
    assert (archive_mod / "2B_basegame.archive").resolve() in targets
    assert all("2B_basegame.archive" not in str(t) or "archive" in str(t).replace("\\", "/") for t in targets)


def test_imported_archive_file_is_not_extracted(
    tmp_path: Path, db: DatabaseManager
) -> None:
    """A native ``.archive`` payload file is a file, never a packaging archive."""
    library = tmp_path / "mod"
    install, mods = _layout(tmp_path, db)
    created = create_steam_test_mod(
        db,
        external_id="2077002",
        title="Loose Native",
        app_id=CYBERPUNK_2077_APP_ID,
        game_name=GAME,
    )
    mod_dir = library / GAME / "Loose Native"
    mod_dir.mkdir(parents=True)
    (mod_dir / "Loose.body.archive").write_bytes(ARCHIVE)
    prove_managed_folder(
        db,
        mod_dir,
        handle=created.mod_id,
        title="Loose Native",
        app_id=CYBERPUNK_2077_APP_ID,
        game_name=GAME,
    )
    result = _deploy(library, db, str(created.internal_id))
    assert result["success"] is True, result
    assert (
        install / "archive" / "pc" / "mod" / "Loose.body.archive"
    ).read_bytes() == ARCHIVE
    assert not (mods / "Loose.body.archive").exists()
    assert not (mods / "Loose").exists()


# --- Rule 3/4: packaging wrappers are dropped, never nested ----------------


def test_single_wrapper_folder_is_stripped(
    tmp_path: Path, db: DatabaseManager
) -> None:
    library = tmp_path / "mod"
    install, mods = _layout(tmp_path, db)
    _mod, frozen = _seed(
        library,
        db,
        folder="Wrapped Body",
        external_id="2077003",
        archive_name="Body.zip",
        files={"Body/Body.archive": ARCHIVE},
    )
    result = _deploy(library, db, frozen)
    assert result["success"] is True, result
    assert (install / "archive" / "pc" / "mod" / "Body.archive").read_bytes() == ARCHIVE
    assert not (mods / "Body.archive").exists()
    assert not (mods / "Body").exists()


def test_archive_pc_mod_structure_uses_game_root(
    tmp_path: Path, db: DatabaseManager
) -> None:
    library = tmp_path / "mod"
    install, mods = _layout(tmp_path, db)
    custom = tmp_path / "custom_mod_dir"
    custom.mkdir()
    db.update_game_deploy_config(
        CYBERPUNK_2077_APP_ID,
        name=GAME,
        install_path=str(install),
        mod_path=str(custom),
        deploy_type=DEPLOY_TYPE_FOLDER_COPY,
    )
    _mod, frozen = _seed(
        library,
        db,
        folder="Marker Archive",
        external_id="2077004",
        archive_name="Marked.zip",
        files={"archive/pc/mod/Marked.archive": ARCHIVE},
    )
    result = _deploy(library, db, frozen)
    assert result["success"] is True, result
    assert (install / "archive" / "pc" / "mod" / "Marked.archive").read_bytes() == ARCHIVE
    assert not (custom / "Marked.archive").exists()
    assert not (mods / "Marked.archive").exists()
    assert not (custom / "archive").exists()


def test_wrapped_archive_pc_mod_is_stripped(
    tmp_path: Path, db: DatabaseManager
) -> None:
    library = tmp_path / "mod"
    install, mods = _layout(tmp_path, db)
    _mod, frozen = _seed(
        library,
        db,
        folder="Game Folder Wrapper",
        external_id="2077005",
        archive_name="Wrapped.zip",
        files={"Cyberpunk 2077/archive/pc/mod/A.archive": ARCHIVE},
    )
    result = _deploy(library, db, frozen)
    assert result["success"] is True, result
    assert (install / "archive" / "pc" / "mod" / "A.archive").read_bytes() == ARCHIVE
    assert not (mods / "A.archive").exists()
    assert not (mods / "Cyberpunk 2077").exists()
    assert not (mods / "archive").exists()


# --- Rule 4: one package, several explicit game-root targets ---------------


def test_mixed_package_splits_across_game_root(
    tmp_path: Path, db: DatabaseManager
) -> None:
    library = tmp_path / "mod"
    install, mods = _layout(tmp_path, db)
    _mod, frozen = _seed(
        library,
        db,
        folder="Mixed Multi Target",
        external_id="2077006",
        archive_name="MyMod.zip",
        files={
            "archive/pc/mod/outfit.archive": ARCHIVE,
            "r6/scripts/MyMod/main.reds": b"reds",
            "r6/tweaks/mymod.yaml": b"yaml",
            "bin/x64/plugins/cyber_engine_tweaks/mods/MyMod/init.lua": b"lua",
            "red4ext/plugins/MyPlugin/MyPlugin.dll": b"dll",
            "engine/config/platform/pc/input.ini": b"ini",
        },
    )
    result = _deploy(library, db, frozen)
    assert result["success"] is True, result

    archive_mod = install / "archive" / "pc" / "mod"
    assert (archive_mod / "outfit.archive").read_bytes() == ARCHIVE
    assert (install / "r6" / "scripts" / "MyMod" / "main.reds").read_bytes() == b"reds"
    assert (install / "r6" / "tweaks" / "mymod.yaml").read_bytes() == b"yaml"
    assert (
        install
        / "bin"
        / "x64"
        / "plugins"
        / "cyber_engine_tweaks"
        / "mods"
        / "MyMod"
        / "init.lua"
    ).read_bytes() == b"lua"
    assert (
        install / "red4ext" / "plugins" / "MyPlugin" / "MyPlugin.dll"
    ).read_bytes() == b"dll"
    assert (
        install / "engine" / "config" / "platform" / "pc" / "input.ini"
    ).read_bytes() == b"ini"

    # Never flattened into the mod directory, never double-prefixed.
    assert not (mods / "outfit.archive").exists()
    assert not (mods / "r6").exists()
    assert not (mods / "bin").exists()
    assert not (mods / "red4ext").exists()
    assert not (mods / "engine").exists()
    assert not (mods / "MyMod").exists()

    manifest = load_manifest(library / GAME / "Mixed Multi Target")
    assert manifest is not None
    targets = {Path(item.target).as_posix() for item in manifest.files}
    assert len(targets) == 6
    assert (archive_mod / "outfit.archive").as_posix() in targets
    assert (
        install / "r6" / "scripts" / "MyMod" / "main.reds"
    ).as_posix() in targets

    # Undeploy removes exactly the recorded targets and keeps game structure.
    removed = _deployer(library, db).undeploy_mod(frozen)
    assert removed["success"] is True, removed
    assert not (archive_mod / "outfit.archive").exists()
    assert not (install / "r6" / "scripts" / "MyMod").exists()
    assert not (install / "red4ext" / "plugins" / "MyPlugin").exists()
    assert not (install / "engine" / "config" / "platform" / "pc" / "input.ini").exists()
    assert not (
        install / "bin" / "x64" / "plugins" / "cyber_engine_tweaks" / "mods" / "MyMod"
    ).exists()
    assert (install / "r6" / "scripts").is_dir()
    assert (install / "r6" / "tweaks").is_dir()
    assert (install / "bin" / "x64").is_dir()
    assert (install / "red4ext" / "plugins").is_dir()
    assert (install / "engine" / "config").is_dir()
    assert (install / "archive" / "pc" / "mod").is_dir()
    assert mods.is_dir()


# --- Rule 5: REDmod keeps its own folder under <game root>/mods ------------


def test_redmod_folder_is_kept_under_mods(
    tmp_path: Path, db: DatabaseManager
) -> None:
    library = tmp_path / "mod"
    install, mods = _layout(tmp_path, db)
    info = json.dumps({"name": "MyREDmod", "version": "1.0.0"}).encode("utf-8")
    _mod, frozen = _seed(
        library,
        db,
        folder="REDmod Package",
        external_id="2077007",
        archive_name="MyREDmod.zip",
        files={
            "MyREDmod/info.json": info,
            "MyREDmod/archives/myredmod.archive": ARCHIVE,
            "MyREDmod/tweaks/myredmod.yaml": b"yaml",
        },
    )
    result = _deploy(library, db, frozen)
    assert result["success"] is True, result
    target = install / "mods" / "MyREDmod"
    assert (target / "info.json").read_bytes() == info
    assert (target / "archives" / "myredmod.archive").read_bytes() == ARCHIVE
    assert (target / "tweaks" / "myredmod.yaml").read_bytes() == b"yaml"
    # REDmod .archive must not be split into the legacy mod directory.
    assert not (mods / "myredmod.archive").exists()
    assert not (mods / "MyREDmod").exists()
    assert not (install / "mods" / "MyREDmod" / "MyREDmod").exists()


def test_redmod_already_under_mods_is_not_double_wrapped(
    tmp_path: Path, db: DatabaseManager
) -> None:
    library = tmp_path / "mod"
    install, _mods = _layout(tmp_path, db)
    info = json.dumps({"name": "WrappedREDmod", "version": "2.0.0"}).encode("utf-8")
    _mod, frozen = _seed(
        library,
        db,
        folder="REDmod Under Mods",
        external_id="2077008",
        archive_name="WrappedREDmod.zip",
        files={
            "mods/WrappedREDmod/info.json": info,
            "mods/WrappedREDmod/archives/wrapped.archive": ARCHIVE,
        },
    )
    result = _deploy(library, db, frozen)
    assert result["success"] is True, result
    target = install / "mods" / "WrappedREDmod"
    assert (target / "archives" / "wrapped.archive").read_bytes() == ARCHIVE
    assert not (install / "mods" / "mods").exists()


def test_redmod_without_wrapper_uses_info_name(
    tmp_path: Path, db: DatabaseManager
) -> None:
    """A zip whose root holds ``info.json`` uses the REDmod name, not the zip name."""
    library = tmp_path / "mod"
    install, mods = _layout(tmp_path, db)
    info = json.dumps({"name": "RootNamedREDmod", "version": "1.0.0"}).encode("utf-8")
    _mod, frozen = _seed(
        library,
        db,
        folder="REDmod No Wrapper",
        external_id="2077016",
        archive_name="v1.2.3-release.zip",
        files={
            "info.json": info,
            "archives/rootnmed.archive": ARCHIVE,
        },
    )
    result = _deploy(library, db, frozen)
    assert result["success"] is True, result
    target = install / "mods" / "RootNamedREDmod"
    assert (target / "info.json").read_bytes() == info
    assert (target / "archives" / "rootnmed.archive").read_bytes() == ARCHIVE
    assert not (install / "mods" / "v1.2.3-release").exists()
    assert not (mods / "rootnmed.archive").exists()


def test_plain_info_json_is_not_treated_as_redmod(
    tmp_path: Path, db: DatabaseManager
) -> None:
    library = tmp_path / "mod"
    install, mods = _layout(tmp_path, db)
    _mod, frozen = _seed(
        library,
        db,
        folder="Not A REDmod",
        external_id="2077009",
        archive_name="Tool.zip",
        files={
            "RandomTool/info.json": b'{"note": "no name field"}',
            "RandomTool/readme.txt": b"hello",
        },
    )
    result = _deploy(library, db, frozen)
    assert result["success"] is True, result
    # No validated REDmod folder is created under the game root.
    assert not (install / "mods" / "RandomTool").exists()
    # No recognizable structure → configured mod directory, by basename.
    assert (mods / "info.json").read_bytes() == b'{"note": "no name field"}'
    assert (mods / "readme.txt").read_bytes() == b"hello"


# --- Rule 8: only checked file packages are deployed ----------------------


def test_checkbox_deploys_only_selected_files(
    tmp_path: Path, db: DatabaseManager
) -> None:
    library = tmp_path / "mod"
    install, mods = _layout(tmp_path, db)
    mod_dir, frozen = _seed(
        library,
        db,
        folder="Multi File Asset",
        external_id="2077010",
        archive_name="Main-1.zip",
        files={"Body.archive": ARCHIVE},
    )
    _zip(mod_dir / "Optional-A.zip", {"r6/scripts/OptA/opt.reds": b"opt"})
    _zip(
        mod_dir / "Optional-B.zip",
        {"bin/x64/plugins/cyber_engine_tweaks/mods/Skip/init.lua": b"nope"},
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
                    filename="Optional-A.zip",
                    path="Optional-A.zip",
                    type=FILE_TYPE_OPTIONAL,
                    selected_for_deploy=True,
                ),
                ModFileEntry(
                    id="other",
                    filename="Optional-B.zip",
                    path="Optional-B.zip",
                    type=FILE_TYPE_OPTIONAL,
                    selected_for_deploy=False,
                ),
            ]
        ),
    )
    result = _deploy(library, db, frozen)
    assert result["success"] is True, result
    assert (
        install / "archive" / "pc" / "mod" / "Body.archive"
    ).read_bytes() == ARCHIVE
    assert (install / "r6" / "scripts" / "OptA" / "opt.reds").read_bytes() == b"opt"
    assert not (mods / "Body.archive").exists()
    assert not (
        install
        / "bin"
        / "x64"
        / "plugins"
        / "cyber_engine_tweaks"
        / "mods"
        / "Skip"
    ).exists()


# --- Lifecycle: redeploy, undeploy, no nesting or residue ----------------


def test_redeploy_and_undeploy_leave_no_residue(
    tmp_path: Path, db: DatabaseManager
) -> None:
    library = tmp_path / "mod"
    install, mods = _layout(tmp_path, db)
    archive_mod = install / "archive" / "pc" / "mod"
    mod_dir, frozen = _seed(
        library,
        db,
        folder="Repeat",
        external_id="2077011",
        archive_name="Repeat.zip",
        files={
            "archive/pc/mod/Repeat.archive": ARCHIVE,
            "r6/scripts/Repeat/main.reds": b"reds",
        },
    )
    deployer = ModDeployer(library_root=library, db=db)
    assert deployer.deploy_mod(frozen)["success"] is True
    assert deployer.deploy_mod(frozen)["success"] is True
    redeployed = deployer.redeploy_mod(frozen)
    assert redeployed["success"] is True, redeployed

    assert (archive_mod / "Repeat.archive").read_bytes() == ARCHIVE
    assert (install / "r6" / "scripts" / "Repeat" / "main.reds").read_bytes() == b"reds"
    assert not (mods / "Repeat").exists()
    assert not (mods / "Repeat.archive").exists()
    assert not (mods / "archive").exists()
    manifest = load_manifest(mod_dir)
    assert manifest is not None
    assert len(manifest.files) == 2

    removed = deployer.undeploy_mod(frozen)
    assert removed["success"] is True, removed
    assert not (archive_mod / "Repeat.archive").exists()
    assert not (install / "r6" / "scripts" / "Repeat").exists()
    # Game structure folders survive empty-parent pruning.
    assert (install / "r6" / "scripts").is_dir()
    assert archive_mod.is_dir()
    assert mods.is_dir()
    assert load_manifest(mod_dir) is None
    info = db.get_mod_deploy_info(_pk(db, frozen))
    assert info is not None
    assert info.deploy_status == DEPLOY_STATUS_NOT_DEPLOYED


# --- Rule 7: same-name overwrite, ownership survives --------------------


def test_overwrite_then_undeploy_keeps_current_owner(
    tmp_path: Path, db: DatabaseManager
) -> None:
    library = tmp_path / "mod"
    install, mods = _layout(tmp_path, db)
    archive_mod = install / "archive" / "pc" / "mod"
    _mod_a, frozen_a = _seed(
        library,
        db,
        folder="Mod A",
        external_id="2077012",
        archive_name="A.zip",
        files={"Body.archive": b"AAA"},
    )
    _mod_b, frozen_b = _seed(
        library,
        db,
        folder="Mod B",
        external_id="2077013",
        archive_name="B.zip",
        files={"Body.archive": b"BBB"},
    )
    deployer = ModDeployer(library_root=library, db=db)
    assert deployer.deploy_mod(frozen_a)["success"] is True
    assert (archive_mod / "Body.archive").read_bytes() == b"AAA"
    assert deployer.deploy_mod(frozen_b)["success"] is True
    assert (archive_mod / "Body.archive").read_bytes() == b"BBB"

    removed_a = deployer.undeploy_mod(frozen_a)
    assert removed_a["success"] is True, removed_a
    # A's undeploy must not delete B's live file.
    assert (archive_mod / "Body.archive").read_bytes() == b"BBB"
    assert load_manifest(library / GAME / "Mod A") is None
    assert load_manifest(library / GAME / "Mod B") is not None

    removed_b = deployer.undeploy_mod(frozen_b)
    assert removed_b["success"] is True, removed_b
    assert not (archive_mod / "Body.archive").exists()
    assert not (mods / "Body.archive").exists()
    assert load_manifest(library / GAME / "Mod B") is None


# --- Rule 6: non-archive loose files follow configured mod_path ------------


def test_changed_mod_path_is_used_for_non_archive(
    tmp_path: Path, db: DatabaseManager
) -> None:
    library = tmp_path / "mod"
    install, mods = _layout(tmp_path, db)
    _mod, frozen = _seed(
        library,
        db,
        folder="Moved Mod",
        external_id="2077014",
        archive_name="Moved.zip",
        files={
            "tool/info.json": b'{"note": "loose tool"}',
            "tool/readme.txt": b"notes",
        },
    )
    deployer = ModDeployer(library_root=library, db=db)
    assert deployer.deploy_mod(frozen)["success"] is True
    assert (mods / "readme.txt").read_bytes() == b"notes"
    assert deployer.undeploy_mod(frozen)["success"] is True

    custom = tmp_path / "custom_mod_dir"
    custom.mkdir()
    db.update_game_deploy_config(
        CYBERPUNK_2077_APP_ID,
        name=GAME,
        install_path=str(install),
        mod_path=str(custom),
        deploy_type=DEPLOY_TYPE_FOLDER_COPY,
    )
    assert deployer.deploy_mod(frozen)["success"] is True
    assert (custom / "readme.txt").read_bytes() == b"notes"
    assert not (mods / "readme.txt").exists()


def test_loose_archive_never_follows_custom_mod_path(
    tmp_path: Path, db: DatabaseManager
) -> None:
    library = tmp_path / "mod"
    install, _mods = _layout(tmp_path, db)
    custom = tmp_path / "custom_mod_dir"
    custom.mkdir()
    db.update_game_deploy_config(
        CYBERPUNK_2077_APP_ID,
        name=GAME,
        install_path=str(install),
        mod_path=str(custom),
        deploy_type=DEPLOY_TYPE_FOLDER_COPY,
    )
    _mod, frozen = _seed(
        library,
        db,
        folder="Archive Ignores Custom",
        external_id="20770141",
        archive_name="Moved.zip",
        files={"Moved.archive": ARCHIVE},
    )
    deployer = ModDeployer(library_root=library, db=db)
    assert deployer.deploy_mod(frozen)["success"] is True
    assert (
        install / "archive" / "pc" / "mod" / "Moved.archive"
    ).read_bytes() == ARCHIVE
    assert not (custom / "Moved.archive").exists()


def test_red4ext_plugin_archive_stays_under_red4ext(
    tmp_path: Path, db: DatabaseManager
) -> None:
    """Plugin-bundled .archive must not be relocated to archive/pc/mod."""
    library = tmp_path / "mod"
    install, mods = _layout(tmp_path, db)
    _mod, frozen = _seed(
        library,
        db,
        folder="ArchiveXL Plugin",
        external_id="20774198",
        archive_name="AXL.zip",
        files={
            "red4ext/plugins/ArchiveXL/ArchiveXL.dll": b"dll",
            "red4ext/plugins/ArchiveXL/bundle.archive": ARCHIVE,
        },
    )
    result = _deploy(library, db, frozen)
    assert result["success"] is True, result
    plugin = install / "red4ext" / "plugins" / "ArchiveXL"
    assert (plugin / "ArchiveXL.dll").read_bytes() == b"dll"
    assert (plugin / "bundle.archive").read_bytes() == ARCHIVE
    assert not (install / "archive" / "pc" / "mod" / "bundle.archive").exists()
    assert not (mods / "bundle.archive").exists()


def test_red4ext_loader_files_land_under_red4ext_not_game_root(
    tmp_path: Path, db: DatabaseManager
) -> None:
    """Nexus 2380 shape: red4ext/RED4ext.dll + bin/x64/winmm.dll.

    Old split_install_marker required red4ext/<plugins|mods|logs>/..., so the
    loader DLL was treated as loose and written to mod_path/basename (game root
    when misconfigured). This is the regression the prior plugin-only tests
    never caught.
    """
    library = tmp_path / "mod"
    # Reproduce production: mod_path == install root.
    install, _wrong = _layout(tmp_path, db, mod_path=tmp_path / "Game")
    assert Path(db.get_game_deploy_config(CYBERPUNK_2077_APP_ID).mod_path) == install

    dll = b"RED4EXT-DLL-BODY"
    winmm = b"WINMM-BODY"
    license_txt = b"LICENSE-BODY"
    third = b"THIRD-BODY"
    mod_dir, frozen = _seed(
        library,
        db,
        folder="RED4ext Loader",
        external_id="20772380",
        archive_name="RED4ext.zip",
        files={
            "bin/x64/winmm.dll": winmm,
            "red4ext/LICENSE.txt": license_txt,
            "red4ext/RED4ext.dll": dll,
            "red4ext/THIRD_PARTY_LICENSES.txt": third,
        },
    )
    # Pre-existing winmm → backup/restore path on undeploy.
    preexisting = install / "bin" / "x64" / "winmm.dll"
    preexisting.write_bytes(b"OLD-WINMM")

    deployer = ModDeployer(library_root=library, db=db)
    result = deployer.deploy_mod(frozen)
    assert result["success"] is True, result

    assert (install / "red4ext" / "RED4ext.dll").read_bytes() == dll
    assert (install / "red4ext" / "LICENSE.txt").read_bytes() == license_txt
    assert (install / "red4ext" / "THIRD_PARTY_LICENSES.txt").read_bytes() == third
    assert (install / "bin" / "x64" / "winmm.dll").read_bytes() == winmm
    # Must not flatten onto the game root (the production defect).
    assert not (install / "RED4ext.dll").exists()
    assert not (install / "LICENSE.txt").exists()
    assert not (install / "THIRD_PARTY_LICENSES.txt").exists()

    man = load_manifest(mod_dir)
    assert man is not None
    targets = {Path(item.target).resolve() for item in man.files}
    assert (install / "red4ext" / "RED4ext.dll").resolve() in targets
    assert (install / "bin" / "x64" / "winmm.dll").resolve() in targets
    assert len(man.files) == 4

    removed = deployer.undeploy_mod(frozen)
    assert removed["success"] is True, removed
    assert not (install / "red4ext" / "RED4ext.dll").exists()
    assert not (install / "red4ext" / "LICENSE.txt").exists()
    assert not (install / "red4ext" / "THIRD_PARTY_LICENSES.txt").exists()
    # Preexisting winmm restored; red4ext folder structure kept.
    assert preexisting.read_bytes() == b"OLD-WINMM"
    assert (install / "red4ext").is_dir()
    assert (install / "bin" / "x64").is_dir()


def test_real_nexus_2380_zip_deploys_red4ext_dll(
    tmp_path: Path, db: DatabaseManager
) -> None:
    """Deploy a byte-copy of the user's real 2380 ZIP under ``tmp_path``."""
    src_zip = (
        Path(r"E:\mod")
        / "赛博朋克2077"
        / "REDengine 4 的脚本扩展器"
        / "RED4ext 2380 1.31.0 2026-10-24T17-28Z zhqmhWWqS.zip"
    )
    if not src_zip.is_file():
        pytest.skip(f"real 2380 zip unavailable: {src_zip}")

    library = tmp_path / "mod"
    install, mods = _layout(tmp_path, db, mod_path=tmp_path / "Game")
    created = create_steam_test_mod(
        db,
        external_id="207723801",
        title="RED4ext Real Zip",
        app_id=CYBERPUNK_2077_APP_ID,
        game_name=GAME,
    )
    mod_dir = library / GAME / "RED4ext Real Zip"
    mod_dir.mkdir(parents=True)
    (mod_dir / "RED4ext-real.zip").write_bytes(src_zip.read_bytes())
    prove_managed_folder(
        db,
        mod_dir,
        handle=created.mod_id,
        title="RED4ext Real Zip",
        app_id=CYBERPUNK_2077_APP_ID,
        game_name=GAME,
    )
    frozen = str(created.internal_id)
    result = _deploy(library, db, frozen)
    assert result["success"] is True, result

    dll = install / "red4ext" / "RED4ext.dll"
    winmm = install / "bin" / "x64" / "winmm.dll"
    assert dll.is_file() and dll.stat().st_size == 1241088
    assert winmm.is_file() and winmm.stat().st_size == 213504
    assert (install / "red4ext" / "LICENSE.txt").is_file()
    assert (install / "red4ext" / "THIRD_PARTY_LICENSES.txt").is_file()
    assert not (install / "RED4ext.dll").exists()
    assert not (mods / "RED4ext.dll").exists()

    man = load_manifest(mod_dir)
    assert man is not None
    assert len(man.files) == 4
    by_name = {Path(e.target).name: Path(e.target) for e in man.files}
    assert by_name["RED4ext.dll"] == dll
    assert by_name["winmm.dll"] == winmm

    removed = _deployer(library, db).undeploy_mod(frozen)
    assert removed["success"] is True, removed
    assert not dll.exists()
    assert not winmm.exists()
    assert load_manifest(mod_dir) is None


def test_undeploy_after_mod_path_fix_uses_historical_targets(
    tmp_path: Path, db: DatabaseManager
) -> None:
    """Deploy with mod_path=game root still records correct absolute targets.

    Loose ``.archive`` and explicit archive/pc/mod trees land under the game
    archive/pc/mod folder. Changing mod_path afterward must still undeploy
    those historical absolute paths; external orphans survive.
    """
    library = tmp_path / "mod"
    install, _wrong_mods = _layout(tmp_path, db, mod_path=tmp_path / "Game")
    assert Path(db.get_game_deploy_config(CYBERPUNK_2077_APP_ID).mod_path) == install
    archive_mod = install / "archive" / "pc" / "mod"

    mod_dir, frozen = _seed(
        library,
        db,
        folder="ValbyLike",
        external_id="2077090",
        archive_name="ValbyLike.zip",
        files={
            "archive/pc/mod/Sub_ValbyLike.archive": ARCHIVE,
            "archive/pc/mod/Sub_ValbyLike.xl": XL,
            "r6/tweaks/Sub_ValbyLike.yaml": b"yaml-body",
            "CODE.txt": b"code",
        },
    )
    deployer = ModDeployer(library_root=library, db=db)
    assert deployer.deploy_mod(frozen)["success"] is True, frozen

    managed_archive = archive_mod / "Sub_ValbyLike.archive"
    managed_xl = archive_mod / "Sub_ValbyLike.xl"
    root_code = install / "CODE.txt"
    tweak = install / "r6" / "tweaks" / "Sub_ValbyLike.yaml"
    assert managed_archive.read_bytes() == ARCHIVE
    assert managed_xl.read_bytes() == XL
    assert root_code.read_bytes() == b"code"
    assert tweak.read_bytes() == b"yaml-body"
    assert not (install / "Sub_ValbyLike.archive").exists()

    orphan = archive_mod / "OrphanExternal.archive"
    orphan.write_bytes(b"orphan-external")
    foreign = install / "red4ext" / "plugins" / "ACU" / "acu_rs.dll"
    foreign.parent.mkdir(parents=True, exist_ok=True)
    foreign.write_bytes(b"external-acu")

    # Change mod_path only — undeploy must still hit historical absolutes.
    custom = tmp_path / "custom_mod_dir"
    custom.mkdir()
    db.update_game_deploy_config(
        CYBERPUNK_2077_APP_ID,
        name=GAME,
        install_path=str(install),
        mod_path=str(custom),
        deploy_type=DEPLOY_TYPE_FOLDER_COPY,
    )

    removed = deployer.undeploy_mod(frozen)
    assert removed["success"] is True, removed
    assert not managed_archive.exists()
    assert not managed_xl.exists()
    assert not root_code.exists()
    assert not tweak.exists()
    assert orphan.read_bytes() == b"orphan-external"
    assert foreign.read_bytes() == b"external-acu"
    assert load_manifest(mod_dir) is None
    info = db.get_mod_deploy_info(_pk(db, frozen))
    assert info is not None
    assert info.deploy_status == DEPLOY_STATUS_NOT_DEPLOYED


def test_undeploy_restores_preexisting_targets_like_codeware(
    tmp_path: Path, db: DatabaseManager
) -> None:
    """Real-condition: deploy over existing game files, then undeploy.

    Mirrors production Codeware (7780): targets already on disk → backup on
    deploy → undeploy deletes the managed copy and restores the originals.
    Remaining files are expected, not a failed unlink. ``restored_files`` must
    be reported so callers do not treat residue as undeploy failure.
    """
    library = tmp_path / "mod"
    install, _mods = _layout(tmp_path, db, mod_path=tmp_path / "Game")
    plugin = install / "red4ext" / "plugins" / "Codeware"
    plugin.mkdir(parents=True, exist_ok=True)
    dll = plugin / "Codeware.dll"
    script = plugin / "Scripts" / "Codeware.reds"
    script.parent.mkdir(parents=True, exist_ok=True)
    dll.write_bytes(b"OLD-DLL-PREEXISTING")
    script.write_bytes(b"OLD-REDS")

    mod_dir, frozen = _seed(
        library,
        db,
        folder="CodewareLike",
        external_id="2077092",
        archive_name="CodewareLike.zip",
        files={
            "red4ext/plugins/Codeware/Codeware.dll": b"NEW-DLL-FROM-SMM",
            "red4ext/plugins/Codeware/Scripts/Codeware.reds": b"NEW-REDS",
        },
    )
    deployer = ModDeployer(library_root=library, db=db)
    deployed = deployer.deploy_mod(frozen)
    assert deployed["success"] is True, deployed
    assert dll.read_bytes() == b"NEW-DLL-FROM-SMM"
    assert script.read_bytes() == b"NEW-REDS"
    manifest = load_manifest(mod_dir)
    assert manifest is not None
    assert all(entry.backup is not None for entry in manifest.files)

    removed = deployer.undeploy_mod(frozen)
    assert removed["success"] is True, removed
    assert int(removed.get("restored_files") or 0) == 2
    # Originals are back — this is successful undeploy, not residue from a miss.
    assert dll.read_bytes() == b"OLD-DLL-PREEXISTING"
    assert script.read_bytes() == b"OLD-REDS"
    assert load_manifest(mod_dir) is None
    info = db.get_mod_deploy_info(_pk(db, frozen))
    assert info is not None
    assert info.deploy_status == DEPLOY_STATUS_NOT_DEPLOYED


def test_undeploy_removes_smm_only_targets_without_backup(
    tmp_path: Path, db: DatabaseManager
) -> None:
    """Contrasting real-condition: no pre-existing file → undeploy must delete."""
    library = tmp_path / "mod"
    install, mods = _layout(tmp_path, db)
    mod_dir, frozen = _seed(
        library,
        db,
        folder="FreshOnly",
        external_id="2077093",
        archive_name="Fresh.zip",
        files={
            "archive/pc/mod/FreshOnly.archive": ARCHIVE,
            "r6/tweaks/FreshOnly.yaml": b"yaml",
        },
    )
    deployer = ModDeployer(library_root=library, db=db)
    assert deployer.deploy_mod(frozen)["success"] is True
    archive = install / "archive" / "pc" / "mod" / "FreshOnly.archive"
    tweak = install / "r6" / "tweaks" / "FreshOnly.yaml"
    assert archive.is_file() and tweak.is_file()
    assert not (mods / "FreshOnly.archive").exists()
    man = load_manifest(mod_dir)
    assert man is not None
    assert all(entry.backup is None for entry in man.files)

    removed = deployer.undeploy_mod(frozen)
    assert removed["success"] is True, removed
    assert int(removed.get("restored_files") or 0) == 0
    assert not archive.exists()
    assert not tweak.exists()
    assert load_manifest(mod_dir) is None


def test_undeploy_locked_target_does_not_clear_status(
    tmp_path: Path, db: DatabaseManager, monkeypatch: pytest.MonkeyPatch
) -> None:
    library = tmp_path / "mod"
    install, mods = _layout(tmp_path, db)
    mod_dir, frozen = _seed(
        library,
        db,
        folder="Locked",
        external_id="2077091",
        archive_name="Locked.zip",
        files={"Locked.archive": ARCHIVE},
    )
    deployer = ModDeployer(library_root=library, db=db)
    assert deployer.deploy_mod(frozen)["success"] is True
    target = install / "archive" / "pc" / "mod" / "Locked.archive"
    assert target.is_file()
    assert not (mods / "Locked.archive").exists()

    original_unlink = Path.unlink

    def _busy(self: Path, *args: object, **kwargs: object) -> None:
        if self.resolve() == target.resolve():
            raise PermissionError("file in use")
        return original_unlink(self, *args, **kwargs)

    monkeypatch.setattr(Path, "unlink", _busy)
    result = deployer.undeploy_mod(frozen)
    assert result["success"] is False
    assert target.is_file()
    assert load_manifest(mod_dir) is not None
    info = db.get_mod_deploy_info(_pk(db, frozen))
    assert info is not None
    assert info.deploy_status == "deployed"


# --- Rule 2/5: unverified game root refuses instead of guessing ---------


def test_game_root_targets_refused_without_verified_install_path(
    tmp_path: Path, db: DatabaseManager
) -> None:
    library = tmp_path / "mod"
    mods = tmp_path / "custom_mod_dir"
    mods.mkdir()
    db.update_game_deploy_config(
        CYBERPUNK_2077_APP_ID,
        name=GAME,
        install_path="",
        mod_path=str(mods),
        deploy_type=DEPLOY_TYPE_FOLDER_COPY,
    )
    _mod, frozen = _seed(
        library,
        db,
        folder="No Game Root",
        external_id="2077015",
        archive_name="Script.zip",
        files={"r6/scripts/NoRoot/main.reds": b"reds"},
    )
    result = _deploy(library, db, frozen)
    assert result["success"] is False
    assert "未猜测" in str(result.get("error") or "")
    assert list(mods.rglob("*")) == []


# --- Rule 7: target boundary stays inside the verified roots -------------


def test_target_boundary_is_enforced(tmp_path: Path, db: DatabaseManager) -> None:
    install, mods = _layout(tmp_path, db)
    cfg = db.get_game_deploy_config(CYBERPUNK_2077_APP_ID)
    assert cfg is not None
    ctx = DeployContext(
        internal_id="2077999",
        app_id=CYBERPUNK_2077_APP_ID,
        source=tmp_path / "mod" / GAME / "Boundary",
        deploy_type=DEPLOY_TYPE_CYBERPUNK_2077,
        config=cfg,
        managed_path=tmp_path / "mod" / GAME / "Boundary",
    )
    roots = collect_allowed_target_roots(ctx)
    resolved_roots = {str(path) for path in roots}
    assert str(install.resolve()) in resolved_roots
    assert str(mods.resolve()) in resolved_roots

    def _manifest(target: Path) -> DeployManifest:
        from services.deploy_rules.manifest import ManifestFileEntry

        return DeployManifest(
            mod_id="",
            internal_id="2077999",
            deploy_time="",
            deploy_type=DEPLOY_TYPE_CYBERPUNK_2077,
            files=[ManifestFileEntry(source="", target=str(target))],
        )

    # Allowed: inside the verified game root.
    validate_manifest_targets(
        _manifest(install / "r6" / "scripts" / "A" / "main.reds"),
        allowed_roots=roots,
    )
    # Refused: outside every allowed root.
    with pytest.raises(ManifestSecurityError):
        validate_manifest_targets(
            _manifest(tmp_path / "outside" / "evil.dll"), allowed_roots=roots
        )
    # Refused: traversal out of the verified game root.
    with pytest.raises(ManifestSecurityError):
        validate_manifest_targets(
            _manifest(install / "r6" / ".." / ".." / "evil.dll"),
            allowed_roots=roots,
        )


# --- Dispatch / purity ---------------------------------------------------


def test_app_id_dispatches_to_cyberpunk_strategy(
    tmp_path: Path, db: DatabaseManager
) -> None:
    assert (
        resolve_deploy_type(CYBERPUNK_2077_APP_ID, "folder_copy")
        == DEPLOY_TYPE_CYBERPUNK_2077
    )
    assert (
        resolve_deploy_type(str(CYBERPUNK_2077_APP_ID), "")
        == DEPLOY_TYPE_CYBERPUNK_2077
    )
    # A deploy call that still carries the stored game deploy_type reaches the
    # Cyberpunk 2077 strategy (same entry the bridge / ModDeployer uses).
    from services.deploy_rules import resolve_strategy

    install, mods = _layout(tmp_path, db)
    cfg = db.get_game_deploy_config(CYBERPUNK_2077_APP_ID)
    assert cfg is not None
    assert cfg.deploy_type == DEPLOY_TYPE_FOLDER_COPY
    assert str(mods) == cfg.mod_path
    assert install.is_dir()
    ctx = DeployContext(
        internal_id="2077998",
        app_id=CYBERPUNK_2077_APP_ID,
        source=tmp_path / "mod" / GAME / "Dispatch",
        deploy_type=DEPLOY_TYPE_FOLDER_COPY,
        config=cfg,
        managed_path=tmp_path / "mod" / GAME / "Dispatch",
    )
    strategy = resolve_strategy(ctx)
    assert strategy is not None
    assert type(strategy).__name__ == "Cyberpunk2077Strategy"
    assert strategy.deploy_type == DEPLOY_TYPE_CYBERPUNK_2077


def test_marker_accepts_backslash_case_and_prefers_longest() -> None:
    assert split_install_marker("Archive\\PC\\Mod\\A.archive") == (
        "mod_dir",
        "A.archive",
    )
    assert split_install_marker("Wrapper/R6/scripts/A/main.reds") == (
        "game",
        "r6/scripts/A/main.reds",
    )
    assert split_install_marker(
        "bin/x64/plugins/cyber_engine_tweaks/mods/MyMod/init.lua"
    ) == ("game", "bin/x64/plugins/cyber_engine_tweaks/mods/MyMod/init.lua")
    assert split_install_marker("Body.archive") is None
    assert split_install_marker("plugin.dll") is None
    # Loader DLL sits directly under red4ext/ (Nexus 2380) — must keep structure.
    assert split_install_marker("red4ext/RED4ext.dll") == (
        "game",
        "red4ext/RED4ext.dll",
    )
    assert split_install_marker("red4ext/plugins/ArchiveXL/ArchiveXL.dll") == (
        "game",
        "red4ext/plugins/ArchiveXL/ArchiveXL.dll",
    )
    # A bare ``mods`` needs an actual Mod folder below it.
    assert split_install_marker("mods/readme.txt") is None
    # Nested unknown child folders under a restricted marker stay rejected.
    assert split_install_marker("r6/unknown/thing.reds") is None


def test_strategy_ignores_source_platform() -> None:
    text = Path("services/deploy_rules/cyberpunk_2077.py").read_text(encoding="utf-8")
    lowered = text.casefold()
    for token in ("nexus", "patreon", "ayaka", "github", "source_url"):
        assert token not in lowered
