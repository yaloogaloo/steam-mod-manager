"""WH3 deploy admits verified Workshop→library Junctions; write safety unchanged.

Evidence lives under pytest basetemp / `_tmp` only — never production Workshop.
"""
from __future__ import annotations

import json
import os
import subprocess
from pathlib import Path

import pytest

from services.business_resources import checked_resource_path
from services.deploy import ModDeployer
from services.production_resources import ProductionResources
from services.steam_sync_junction import is_junction
from services.wh3_workshop_probe import admit_wh3_workshop_source, probe_wh3_workshop_member
from tools.wh3_deploy_validation import APP_ID, initialize, verify_state


def _junction(link: Path, target: Path) -> None:
    if os.name != "nt":
        link.symlink_to(target, target_is_directory=True)
        return
    link.parent.mkdir(parents=True, exist_ok=True)
    if link.exists() or is_junction(link):
        try:
            link.rmdir()
        except OSError:
            pass
    result = subprocess.run(
        ["cmd", "/d", "/c", "mklink", "/J", str(link), str(target)],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        check=False,
    )
    if result.returncode != 0:
        pytest.skip("junction creation unavailable: " + (result.stderr or result.stdout or ""))


def _replace_workshop_with_junction(resources, source: Path, target: Path, identity) -> Path:
    """Move pack bytes into managed library; Workshop member becomes Junction."""
    workshop_member = target.parent
    pack_name = target.name
    pack_bytes = target.read_bytes()
    # Remove ordinary workshop folder (files first).
    target.unlink()
    for child in list(workshop_member.iterdir()):
        if child.is_file():
            child.unlink()
        elif child.is_dir():
            for nested in child.rglob("*"):
                if nested.is_file():
                    nested.unlink()
            child.rmdir()
    workshop_member.rmdir()
    managed_pack = source / pack_name
    managed_pack.write_bytes(pack_bytes)
    _junction(workshop_member, source)
    assert is_junction(workshop_member)
    assert (workshop_member / pack_name).is_file()
    return workshop_member / pack_name


@pytest.fixture
def wh3(tmp_path):
    resources, source, target, identity = initialize(tmp_path / "wh3-junc")
    yield resources, source, target, identity
    resources.db.close()


def test_ordinary_workshop_dir_still_deploys(wh3):
    resources, source, target, identity = wh3
    deployer = ModDeployer(library_root=resources.path("mod"), db=resources.db, resources=resources)
    assert deployer.deploy_mod(identity.internal_id)["success"]
    verify_state(*wh3, True)
    assert deployer.undeploy_mod(identity.internal_id)["success"]
    verify_state(*wh3, False)


def test_legitimate_junction_validate_deploy_and_roundtrip(wh3):
    resources, source, target, identity = wh3
    link_pack = _replace_workshop_with_junction(resources, source, target, identity)
    link = link_pack.parent
    managed_pack = source / target.name
    before = managed_pack.read_bytes()
    # Write-oriented check must stay RED on the Junction leaf
    # (escape and/or reparse — both refuse the leaf as a write root).
    with pytest.raises(PermissionError):
        checked_resource_path(link.parent, link)
    probe = probe_wh3_workshop_member(
        workshop_path=str(resources.db.get_game_deploy_config(APP_ID).workshop_path),
        workspace_id=str(identity.workspace_id),
        managed_path=str(source),
        library_root=resources.path("mod"),
    )
    assert probe.ok and probe.via_junction
    with resources.bind():
        resources.validate_deploy(identity.internal_id, scan=False)
        resources.validate_deploy(identity.internal_id, scan=True)
    deployer = ModDeployer(library_root=resources.path("mod"), db=resources.db, resources=resources)
    result = deployer.deploy_mod(identity.internal_id)
    assert result["success"], result
    # verify_state expects target path under workshop; junction pack path still readable.
    verify_state(resources, source, link_pack, identity, True)
    assert managed_pack.read_bytes() == before
    assert is_junction(link)
    # Redeploy
    assert deployer.redeploy_mod(identity.internal_id)["success"]
    verify_state(resources, source, link_pack, identity, True)
    assert managed_pack.read_bytes() == before
    # Undeploy must not delete junction target / library packs
    assert deployer.undeploy_mod(identity.internal_id)["success"]
    verify_state(resources, source, link_pack, identity, False)
    assert managed_pack.read_bytes() == before
    assert is_junction(link)
    assert link_pack.is_file()


def test_broken_junction_rejected(wh3):
    resources, source, target, identity = wh3
    member = target.parent
    target.unlink()
    for child in list(member.iterdir()):
        if child.is_file():
            child.unlink()
    member.rmdir()
    missing = resources.root / "gone" / "missing-target"
    missing.parent.mkdir(parents=True, exist_ok=True)
    _junction(member, missing)
    if missing.exists():
        missing.rmdir()
    with resources.bind():
        with pytest.raises(PermissionError, match="链接失效|目标不存在|越出|不一致"):
            resources.validate_deploy(identity.internal_id, scan=False)


def test_unauthorized_junction_rejected(wh3):
    resources, source, target, identity = wh3
    member = target.parent
    target.unlink()
    for child in list(member.iterdir()):
        if child.is_file():
            child.unlink()
    member.rmdir()
    outside = resources.root / "outside" / "foreign"
    outside.mkdir(parents=True)
    (outside / "x.pack").write_bytes(b"X")
    _junction(member, outside)
    with resources.bind():
        with pytest.raises(PermissionError, match="越出已授权资源库"):
            resources.validate_deploy(identity.internal_id, scan=False)


def test_junction_missing_pack_rejected(wh3):
    resources, source, target, identity = wh3
    member = target.parent
    target.unlink()
    for child in list(member.iterdir()):
        if child.is_file():
            child.unlink()
    member.rmdir()
    # Junction to managed library folder that has no .pack
    for pack in source.glob("*.pack"):
        pack.unlink()
    _junction(member, source)
    with resources.bind():
        with pytest.raises(PermissionError, match=r"\.pack"):
            resources.validate_deploy(identity.internal_id, scan=False)


def test_production_validate_deploy_admits_junction_without_write(tmp_path):
    """Production gate uses the same probe; write to Workshop stays refused."""
    from core.db_manager import DatabaseManager
    from services.identity_service import create_mod_identity, identity_create_scope

    root = tmp_path / "prod"
    (root / "data").mkdir(parents=True)
    library = tmp_path / "library"
    managed = library / "Immortal Empires Expanded"
    managed.mkdir(parents=True)
    pack = managed / "expanded.pack"
    pack.write_bytes(b"PACK-BYTES")
    game = tmp_path / "game"
    (game / "data").mkdir(parents=True)
    (game / "used_mods.txt").write_text("", encoding="utf8")
    workshop = tmp_path / "steamapps" / "workshop" / "content" / str(APP_ID)
    workshop.mkdir(parents=True)
    wid = "3007996493"
    link = workshop / wid
    _junction(link, managed)

    db = DatabaseManager(root / "data" / "mod_manager.db")
    try:
        db.update_game_deploy_config(
            APP_ID,
            name="Total War: WARHAMMER III",
            install_path=str(game),
            mod_path=str(game / "data"),
            workshop_path=str(workshop),
            deploy_type="warhammer3_pack",
        )
        with identity_create_scope():
            identity = create_mod_identity(
                db,
                platform="Steam",
                external_id=wid,
                workshop_id=wid,
                title="超凡帝国扩展",
                app_id=APP_ID,
                game_name="Warhammer3",
                operation="import",
            )
        db.update_mod_identity_fields(
            identity.mod_id,
            last_known_path=str(managed),
            folder_present=True,
            title="超凡帝国扩展",
            game_name="Warhammer3",
        )
        resources = ProductionResources(root, db, library)
        resources.validate_deploy(identity.internal_id, scan=False, require_payload=False)
        resources.validate_deploy(identity.internal_id, scan=False, require_payload=True)
        with pytest.raises(PermissionError):
            resources.validate_write(link / "expanded.pack")
        resources.validate_write(pack)
    finally:
        db.close()


def test_bridge_deploy_button_enabled_for_junction(wh3):
    """UI policy and backend validate_deploy must agree for Junction sources."""
    from frontend.library_adapter import LibraryAdapter
    from frontend.web_bridge import LibraryBridge
    from PySide6.QtWidgets import QApplication

    resources, source, target, identity = wh3
    link_pack = _replace_workshop_with_junction(resources, source, target, identity)
    app = QApplication.instance() or QApplication([])
    bridge = LibraryBridge(LibraryAdapter(resources.db, writable=True), resources=resources)
    library_payload = bridge.execute("library", {"game": APP_ID})
    asset = next(a for a in library_payload["assets"] if a["internal_id"] == identity.internal_id)
    detail = bridge.execute(
        "detail",
        dict(asset, game=str(APP_ID), snapshot=library_payload["snapshot"]),
    )
    primary = detail["actions"]["primary"]
    assert primary["id"] == "deploy", primary
    assert primary["enabled"] is True, primary
    assert not primary.get("reason"), primary
    deployer = ModDeployer(library_root=resources.path("mod"), db=resources.db, resources=resources)
    assert deployer.deploy_mod(identity.internal_id)["success"]
    verify_state(resources, source, link_pack, identity, True)
    assert bridge.shutdown()


def test_production_rejects_warhammer3_pack_on_non_wh3_app(tmp_path):
    """Misconfigured warhammer3_pack on another AppID must not enter Junction admit."""
    from core.db_manager import DatabaseManager
    from services.identity_service import create_mod_identity, identity_create_scope

    root = tmp_path / "prod-other"
    (root / "data").mkdir(parents=True)
    library = tmp_path / "library-other"
    managed = library / "OtherMod"
    managed.mkdir(parents=True)
    (managed / "x.pack").write_bytes(b"X")
    game = tmp_path / "game-other"
    (game / "data").mkdir(parents=True)
    (game / "used_mods.txt").write_text("", encoding="utf8")
    workshop = tmp_path / "steamapps" / "workshop" / "content" / "999"
    workshop.mkdir(parents=True)
    link = workshop / "1"
    _junction(link, managed)
    db = DatabaseManager(root / "data" / "mod_manager.db")
    try:
        other_app = 42
        db.update_game_deploy_config(
            other_app,
            name="Not WH3",
            install_path=str(game),
            mod_path=str(game / "data"),
            workshop_path=str(workshop),
            deploy_type="warhammer3_pack",
        )
        with identity_create_scope():
            identity = create_mod_identity(
                db,
                platform="Steam",
                external_id="1",
                workshop_id="1",
                title="Other",
                app_id=other_app,
                game_name="NotWH3",
                operation="import",
            )
        db.update_mod_identity_fields(
            identity.mod_id,
            last_known_path=str(managed),
            folder_present=True,
            title="Other",
            game_name="NotWH3",
        )
        resources = ProductionResources(root, db, library)
        with pytest.raises(PermissionError, match="游戏身份"):
            resources.validate_deploy(identity.internal_id, scan=False)
    finally:
        db.close()


def test_admit_helper_keeps_checked_resource_path_strict(tmp_path):
    library = tmp_path / "mod"
    managed = library / "A"
    managed.mkdir(parents=True)
    (managed / "a.pack").write_bytes(b"A")
    workshop = tmp_path / "steamapps" / "workshop" / "content" / str(APP_ID)
    workshop.mkdir(parents=True)
    link = workshop / "111"
    _junction(link, managed)
    with pytest.raises(PermissionError):
        checked_resource_path(workshop, link)
    ok = admit_wh3_workshop_source(
        workshop_path=str(workshop),
        workspace_id="111",
        managed_path=str(managed),
        library_root=library,
        require_payload=True,
    )
    assert ok.ok and ok.via_junction
