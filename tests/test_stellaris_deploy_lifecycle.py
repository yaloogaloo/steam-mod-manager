"""Stellaris membership lifecycle through ModDeployer and the web bridge."""

from __future__ import annotations

import json

import pytest
import sqlite3
import time
from pathlib import Path

from PySide6.QtWidgets import QApplication

from core.db_manager import DEPLOY_STATUS_DEPLOYED, DEPLOY_STATUS_NOT_DEPLOYED, DatabaseManager
from core.mod_platform import PLATFORM_OTHER
from services.deploy import ModDeployer
from services.identity_service import create_mod_identity, identity_create_scope
from services.paradox_activation import workshop_launcher_id
from tests.helpers.identity import write_info_sidecar
from tests.test_stellaris_activation import (
    STELLARIS,
    _bridge_action,
    _configure_stellaris,
    _deploy_status_of,
    _playset_enabled,
    _seed_active_gap,
    _seed_stellaris_mod,
    _tok,
    _write_ugc_descriptor,
)
from tests.test_web_paradox_projection import TemporaryProductionPaths


@pytest.fixture()
def db(tmp_path: Path):
    DatabaseManager.reset_instance()
    manager = DatabaseManager.instance(tmp_path / "stellaris_lifecycle.db")
    yield manager
    manager.close()
    DatabaseManager.reset_instance()


def test_business_modules_import_the_live_launcher_mapper() -> None:
    import services.deploy as deploy
    import services.paradox_activation as paradox
    import services.stellaris_activation as stellaris

    assert callable(paradox.launcher_id_for_installed_mod)
    assert callable(paradox.map_to_launcher_id)
    assert callable(stellaris.execute_stellaris_membership)
    source = Path(deploy.__file__).read_text(encoding="utf-8")
    assert "launcher_id_for_installed_mod" not in source
    from services.paradox_activation import launcher_id_for_installed_mod
    from services.stellaris_activation import execute_stellaris_membership

    assert launcher_id_for_installed_mod.__module__ == "services.paradox_activation"
    assert execute_stellaris_membership.__module__ == "services.stellaris_activation"


def _member_count(user_dir: Path, playset_id: str, workshop_id: str) -> int:
    con = sqlite3.connect(user_dir / "launcher-v2.sqlite")
    try:
        row = con.execute(
            """
            SELECT COUNT(*) FROM playsets_mods pm
            JOIN mods m ON m.id = pm.modId
            WHERE pm.playsetId=? AND m.gameRegistryId=?
            """,
            (playset_id, workshop_launcher_id(workshop_id)),
        ).fetchone()
    finally:
        con.close()
    return int(row[0])


def test_deploy_inserts_missing_active_member_and_repeat_does_not_duplicate(tmp_path, db):
    user_dir, library, seeded = _seed_active_gap(db, tmp_path, count=1, missing={0})
    pk, workshop_id = seeded[0]
    db.update_mod_deploy_status(
        pk, deploy_status=DEPLOY_STATUS_NOT_DEPLOYED, deploy_path="", app_id=STELLARIS,
    )
    inactive = _playset_enabled(user_dir, "playset-initial")
    folder = library / "Stellaris" / "Gap00"
    deployer = ModDeployer(library_root=library, db=db)
    first = _bridge_action(deployer, library, _tok(db, pk), "deploy")
    assert first["success"] is True, first
    assert _deploy_status_of(db, pk) == DEPLOY_STATUS_DEPLOYED
    assert _member_count(user_dir, "playset-active", workshop_id) == 1
    assert _playset_enabled(user_dir, "playset-active")[workshop_launcher_id(workshop_id)] == 1
    enabled = json.loads((user_dir / "dlc_load.json").read_text(encoding="utf-8"))["enabled_mods"]
    assert workshop_launcher_id(workshop_id) in enabled
    assert folder.is_dir() and (user_dir / "mod" / f"ugc_{workshop_id}.mod").is_file()
    second = _bridge_action(deployer, library, _tok(db, pk), "deploy")
    assert second["success"] is True, second
    assert _member_count(user_dir, "playset-active", workshop_id) == 1
    assert _playset_enabled(user_dir, "playset-initial") == inactive


def test_redeploy_succeeds_when_another_member_was_already_missing(tmp_path, db):
    user_dir, library, seeded = _seed_active_gap(db, tmp_path, count=2, missing={1})
    target_pk, target_id = seeded[0]
    other_pk, other_id = seeded[1]
    inactive = _playset_enabled(user_dir, "playset-initial")
    result = _bridge_action(
        ModDeployer(library_root=library, db=db), library, _tok(db, target_pk), "redeploy",
    )
    assert result["success"] is True, result
    warning = " ".join(result.get("warnings") or [])
    assert workshop_launcher_id(other_id) in warning
    assert _deploy_status_of(db, target_pk) == DEPLOY_STATUS_DEPLOYED
    assert _deploy_status_of(db, other_pk) == DEPLOY_STATUS_DEPLOYED
    active = _playset_enabled(user_dir, "playset-active")
    assert active[workshop_launcher_id(target_id)] == 1
    assert workshop_launcher_id(other_id) not in active
    assert _member_count(user_dir, "playset-active", other_id) == 0
    assert _playset_enabled(user_dir, "playset-initial") == inactive


def test_deploy_with_two_historical_gaps_warns_and_preserves_others(tmp_path, db):
    user_dir, library, seeded = _seed_active_gap(db, tmp_path, count=20, missing={18, 19})
    kept = [workshop_launcher_id(workshop_id) for _pk, workshop_id in seeded[:18]]
    missing = [workshop_launcher_id(workshop_id) for _pk, workshop_id in seeded[18:]]
    payload = json.loads((user_dir / "dlc_load.json").read_text(encoding="utf-8"))
    payload["enabled_mods"] = [*kept, "dlc/unrelated_story"]
    (user_dir / "dlc_load.json").write_text(json.dumps(payload), encoding="utf-8")
    new_id = "760099"
    new_pk = _seed_stellaris_mod(library, db, folder="NewMod", workshop_id=new_id, deployed=False)
    _write_ugc_descriptor(user_dir, new_id, name="NewMod")
    inactive = _playset_enabled(user_dir, "playset-initial")
    result = _bridge_action(
        ModDeployer(library_root=library, db=db), library, _tok(db, new_pk), "deploy",
    )
    assert result["success"] is True, result
    warning = " ".join(result.get("warnings") or [])
    assert all(item in warning for item in missing)
    assert _deploy_status_of(db, new_pk) == DEPLOY_STATUS_DEPLOYED
    for pk, workshop_id in seeded[18:]:
        assert _deploy_status_of(db, pk) == DEPLOY_STATUS_DEPLOYED
        assert _member_count(user_dir, "playset-active", workshop_id) == 0
    active = _playset_enabled(user_dir, "playset-active")
    assert active[workshop_launcher_id(new_id)] == 1
    assert all(active[item] == 1 for item in kept)
    enabled = json.loads((user_dir / "dlc_load.json").read_text(encoding="utf-8"))["enabled_mods"]
    assert "dlc/unrelated_story" in enabled
    assert all(item in enabled for item in kept)
    assert workshop_launcher_id(new_id) in enabled
    assert _playset_enabled(user_dir, "playset-initial") == inactive


def test_target_that_cannot_join_playset_does_not_commit(tmp_path, db, monkeypatch):
    _user_dir, library, seeded = _seed_active_gap(db, tmp_path, count=1, missing=set())
    pk, _workshop_id = seeded[0]
    db.update_mod_deploy_status(
        pk, deploy_status=DEPLOY_STATUS_NOT_DEPLOYED, deploy_path="", app_id=STELLARIS,
    )

    def _refuse(*_args, **_kwargs):
        raise RuntimeError("目标 Mod 无法加入当前 Playset")

    monkeypatch.setattr("services.paradox_activation.enable_active_member_only", _refuse)
    result = _bridge_action(
        ModDeployer(library_root=library, db=db), library, _tok(db, pk), "deploy",
    )
    assert result["success"] is False, result
    assert "无法加入当前 Playset" in result["error"]
    assert _deploy_status_of(db, pk) == DEPLOY_STATUS_NOT_DEPLOYED


def test_new_gap_during_deploy_rolls_back(tmp_path, db, monkeypatch):
    user_dir, library, seeded = _seed_active_gap(db, tmp_path, count=2, missing=set())
    target_pk, _target_id = seeded[0]
    other_id = seeded[1][1]
    original = __import__(
        "services.paradox_activation", fromlist=["enable_active_member_only"]
    ).enable_active_member_only

    def _damage(path, *, playset_id, launcher_id):
        original(path, playset_id=playset_id, launcher_id=launcher_id)
        con = sqlite3.connect(path)
        try:
            con.execute(
                "UPDATE playsets_mods SET enabled=0 WHERE playsetId=? AND modId=?",
                (playset_id, f"mod-{other_id}"),
            )
            con.commit()
        finally:
            con.close()

    monkeypatch.setattr("services.paradox_activation.enable_active_member_only", _damage)
    result = _bridge_action(
        ModDeployer(library_root=library, db=db), library, _tok(db, target_pk), "redeploy",
    )
    assert result["success"] is False, result
    assert workshop_launcher_id(other_id) in result["error"]
    assert "新的 Playset 缺失" in result["error"]
    assert _deploy_status_of(db, target_pk) == DEPLOY_STATUS_DEPLOYED
    assert _playset_enabled(user_dir, "playset-active")[workshop_launcher_id(other_id)] == 1


def test_repeat_undeploy_keeps_files_and_inactive_playset(tmp_path, db):
    user_dir, library, seeded = _seed_active_gap(db, tmp_path, count=1, missing=set())
    pk, workshop_id = seeded[0]
    folder = library / "Stellaris" / "Gap00"
    descriptor = user_dir / "mod" / f"ugc_{workshop_id}.mod"
    payload = user_dir / "workshop-payload" / workshop_id
    deployer = ModDeployer(library_root=library, db=db)
    first = _bridge_action(deployer, library, _tok(db, pk), "undeploy")
    second = _bridge_action(deployer, library, _tok(db, pk), "undeploy")
    assert first["success"] and second["success"], (first, second)
    assert _deploy_status_of(db, pk) == DEPLOY_STATUS_NOT_DEPLOYED
    assert _playset_enabled(user_dir, "playset-active")[workshop_launcher_id(workshop_id)] == 0
    assert _playset_enabled(user_dir, "playset-initial")[workshop_launcher_id(workshop_id)] == 1
    assert folder.is_dir() and descriptor.is_file() and payload.is_dir()
    enabled = json.loads((user_dir / "dlc_load.json").read_text(encoding="utf-8"))["enabled_mods"]
    assert workshop_launcher_id(workshop_id) not in enabled


def test_sqlite_lock_and_dlc_failure_do_not_commit_status(tmp_path, db, monkeypatch):
    user_dir, library, seeded = _seed_active_gap(db, tmp_path, count=1, missing=set())
    pk, workshop_id = seeded[0]
    deployer = ModDeployer(library_root=library, db=db)

    def _locked(*_args, **_kwargs):
        raise sqlite3.OperationalError("database is locked")

    monkeypatch.setattr("services.paradox_activation.disable_active_member_only", _locked)
    locked = _bridge_action(deployer, library, _tok(db, pk), "undeploy")
    assert locked["success"] is False
    assert "database is locked" in locked["error"]
    assert _deploy_status_of(db, pk) == DEPLOY_STATUS_DEPLOYED
    assert _playset_enabled(user_dir, "playset-active")[workshop_launcher_id(workshop_id)] == 1
    monkeypatch.undo()

    def _dlc_fail(*_args, **_kwargs):
        raise OSError("controlled dlc failure")

    monkeypatch.setattr("services.paradox_activation._write_json_object", _dlc_fail)
    failed = _bridge_action(deployer, library, _tok(db, pk), "undeploy")
    assert failed["success"] is False
    assert "dlc_load.json" in failed["error"]
    assert failed["partial_state_saved"] is False
    assert _deploy_status_of(db, pk) == DEPLOY_STATUS_DEPLOYED
    payload = json.loads((user_dir / "dlc_load.json").read_text(encoding="utf-8"))
    assert payload["disabled_dlcs"] == ["fake_dlc"]


def test_playset_switch_blocks_before_status_commit(tmp_path, db, monkeypatch):
    user_dir, library, seeded = _seed_active_gap(db, tmp_path, count=1, missing=set())
    pk, _workshop_id = seeded[0]
    original = __import__("services.paradox_activation", fromlist=["sync_paradox_launcher"]).sync_paradox_launcher

    def _switch(*args, **kwargs):
        con = sqlite3.connect(user_dir / "launcher-v2.sqlite")
        try:
            con.execute("UPDATE playsets SET isActive=0 WHERE id='playset-active'")
            con.execute("UPDATE playsets SET isActive=1 WHERE id='playset-initial'")
            con.commit()
        finally:
            con.close()
        return original(*args, **kwargs)

    monkeypatch.setattr("services.paradox_activation.sync_paradox_launcher", _switch)
    result = _bridge_action(
        ModDeployer(library_root=library, db=db), library, _tok(db, pk), "undeploy",
    )
    assert result["success"] is False, result
    assert "当前激活 Playset 在操作期间发生变化" in result["error"]
    assert _deploy_status_of(db, pk) == DEPLOY_STATUS_DEPLOYED


def test_status_save_failure_rolls_back_launcher(tmp_path, db, monkeypatch):
    user_dir, library, seeded = _seed_active_gap(db, tmp_path, count=1, missing={0})
    pk, workshop_id = seeded[0]
    db.update_mod_deploy_status(
        pk, deploy_status=DEPLOY_STATUS_NOT_DEPLOYED, deploy_path="", app_id=STELLARIS,
    )

    def _refuse(*_args, **_kwargs):
        raise sqlite3.OperationalError("controlled status failure")

    monkeypatch.setattr(DatabaseManager, "update_mod_deploy_status", _refuse)
    result = _bridge_action(
        ModDeployer(library_root=library, db=db), library, _tok(db, pk), "deploy",
    )
    assert result["success"] is False, result
    assert "部署成员状态保存失败" in result["error"]
    assert result["partial_state_saved"] is False
    assert _member_count(user_dir, "playset-active", workshop_id) == 0
    enabled = json.loads((user_dir / "dlc_load.json").read_text(encoding="utf-8"))["enabled_mods"]
    assert workshop_launcher_id(workshop_id) not in enabled


def test_rollback_failure_reports_partial_commit(tmp_path, db, monkeypatch):
    _user_dir, library, seeded = _seed_active_gap(db, tmp_path, count=2, missing=set())
    pk, _workshop_id = seeded[0]

    def _no_restore(*_args, **_kwargs):
        raise OSError("controlled rollback failure")

    monkeypatch.setattr("services.paradox_activation.restore_launcher_checkpoint", _no_restore)
    monkeypatch.setattr(
        "services.paradox_activation._write_json_object",
        lambda *_args, **_kwargs: (_ for _ in ()).throw(OSError("controlled dlc failure")),
    )
    result = _bridge_action(
        ModDeployer(library_root=library, db=db), library, _tok(db, pk), "undeploy",
    )
    assert result["success"] is False
    assert result["error_code"] == "partial_commit"
    assert result["partial_state_saved"] is True
    assert "回滚失败" in result["error"]
    assert _deploy_status_of(db, pk) == DEPLOY_STATUS_DEPLOYED
    assert _deploy_status_of(db, seeded[1][0]) == DEPLOY_STATUS_DEPLOYED


def test_retry_after_status_failure_converges_without_duplicate_rows(tmp_path, db, monkeypatch):
    user_dir, library, seeded = _seed_active_gap(db, tmp_path, count=1, missing={0})
    pk, workshop_id = seeded[0]
    db.update_mod_deploy_status(
        pk, deploy_status=DEPLOY_STATUS_NOT_DEPLOYED, deploy_path="", app_id=STELLARIS,
    )
    calls = {"n": 0}
    original = DatabaseManager.update_mod_deploy_status

    def _once(self, *args, **kwargs):
        calls["n"] += 1
        if calls["n"] == 1:
            raise sqlite3.OperationalError("controlled status failure")
        return original(self, *args, **kwargs)

    monkeypatch.setattr(DatabaseManager, "update_mod_deploy_status", _once)
    deployer = ModDeployer(library_root=library, db=db)
    first = _bridge_action(deployer, library, _tok(db, pk), "deploy")
    assert first["success"] is False
    second = _bridge_action(deployer, library, _tok(db, pk), "deploy")
    assert second["success"] is True, second
    assert _member_count(user_dir, "playset-active", workshop_id) == 1
    assert _deploy_status_of(db, pk) == DEPLOY_STATUS_DEPLOYED


def test_other_platform_numeric_workspace_is_not_treated_as_local_descriptor(tmp_path, db):
    """Current identity mints a numeric workspace, so the mapper requires ugc_*.mod."""
    user_dir, _workshop = _configure_stellaris(db, tmp_path)
    library = tmp_path / "mod" / "Stellaris" / "LocalPack"
    library.mkdir(parents=True)
    (library / "readme.txt").write_text("local", encoding="utf-8")
    with identity_create_scope():
        created = create_mod_identity(
            db, platform=PLATFORM_OTHER, title="LocalPack", external_id="local-pack",
            app_id=STELLARIS, game_name="Stellaris", operation="import",
        )
    write_info_sidecar(
        library, internal_id=str(created.internal_id), title="LocalPack",
        external_id="local-pack", workspace_id=str(created.workspace_id or ""),
        app_id=STELLARIS, game_name="Stellaris",
    )
    db.update_mod_identity_fields(
        str(created.mod_id), last_known_path=str(library), folder_present=True,
    )
    assert str(created.workspace_id or "").isdigit()
    result = _bridge_action(
        ModDeployer(library_root=tmp_path / "mod", db=db),
        tmp_path / "mod", str(created.internal_id), "deploy",
    )
    assert result["success"] is False, result
    assert result["error_code"] == "identity_unresolved"
    assert _deploy_status_of(db, str(created.mod_id)) == DEPLOY_STATUS_NOT_DEPLOYED
    assert not (user_dir / "mod").exists() or "ugc_" not in "".join(
        path.name for path in (user_dir / "mod").glob("*.mod")
    )


def test_bridge_command_deploy_and_undeploy(tmp_path):
    from frontend.library_adapter import LibraryAdapter
    from frontend.web_bridge import LibraryBridge

    app = QApplication.instance() or QApplication([])
    root = tmp_path / "application"
    (root / "data").mkdir(parents=True)
    isolated = DatabaseManager(root / "data" / "mod_manager.db")
    library = tmp_path / "library"
    library.mkdir()
    docs, workshop = _configure_stellaris(isolated, tmp_path)
    pk = _seed_stellaris_mod(library, isolated, folder="BridgeMod", workshop_id="770010", deployed=False)
    _write_ugc_descriptor(docs, "770010")
    (workshop / "770010").mkdir()
    resources = TemporaryProductionPaths(root, isolated, library)
    bridge = LibraryBridge(LibraryAdapter(isolated, writable=True), resources=resources)
    box: list[str] = []
    bridge.response.connect(box.append)
    try:
        page = bridge.execute("library", {"game": STELLARIS})
        asset = next(item for item in page["assets"] if item["internal_id"] == _tok(isolated, pk))
        args = {
            "game": str(STELLARIS), "snapshot": page["snapshot"],
            "token": asset["token"], "internal_id": asset["internal_id"],
        }

        def _run(action: str) -> dict:
            box.clear()
            bridge.command(f"req-{action}", action, json.dumps(args))
            deadline = time.time() + 20
            while time.time() < deadline and not box:
                app.processEvents()
                time.sleep(0.02)
            assert box, action
            return json.loads(box[-1])

            deployed = _run("deploy")
            assert deployed.get("result", {}).get("success") is True, deployed
            assert isolated.get_mod_deploy_info(pk).deploy_status == "deployed"
            page = bridge.execute("library", {"game": STELLARIS})
            asset = next(item for item in page["assets"] if item["internal_id"] == _tok(isolated, pk))
            args["snapshot"] = page["snapshot"]
            args["token"] = asset["token"]
            redeployed = _run("redeploy")
            assert redeployed.get("result", {}).get("success") is True, redeployed
            withdrawn = _run("undeploy")
            assert withdrawn.get("result", {}).get("success") is True, withdrawn
            assert isolated.get_mod_deploy_info(pk).deploy_status == "not_deployed"
            assert "mod/ugc_770010.mod" not in json.loads(
                (docs / "dlc_load.json").read_text(encoding="utf-8")
            )["enabled_mods"]
    finally:
        bridge.shutdown()
        isolated.close()
