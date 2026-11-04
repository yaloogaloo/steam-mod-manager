"""Stellaris (AppID 281990) — compatibility aliases for Paradox Launcher activation.

Generic runtime: ``services.paradox_activation``. This module keeps Stellaris
callers (UI, existing tests) on the previous function names and signatures.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

from core.mod_platform import STELLARIS_APP_IDS
from services.paradox_activation import (
    DLC_LOAD_FILENAME,
    LAUNCHER_DB_FILENAME,
    LAUNCHER_ID_PREFIX,
    STELLARIS_APP_ID,
    STELLARIS_ORDER_FILENAME,
    WORKSHOP_LAUNCHER_PREFIX,
    WORKSHOP_LAUNCHER_SUFFIX,
    ParadoxMapping,
    ParadoxModRef,
    ParadoxSyncReport,
    ParadoxWorkshopHit,
    default_stellaris_user_dir,
    is_smm_managed_launcher_entry,
    is_stellaris_activation_app,
    map_to_launcher_id,
    merge_enabled_mods,
    merge_paradox_enabled_mods,
    merge_stellaris_enabled_mods,
    non_smm_enabled_entries,
    normalize_launcher_id,
    parse_mod_descriptor,
    set_paradox_enabled,
    set_stellaris_enabled,
    workshop_launcher_id,
)
from services.paradox_activation import (
    apply_card_drop as _apply_card_drop,
    apply_order_move as _apply_order_move,
    deployed_load_order_tokens as _deployed_load_order_tokens,
    discover_workshop_mods as _discover_workshop_mods,
    enabled_load_order_tokens as _enabled_load_order_tokens,
    list_installed_paradox_mods,
    load_saved_order as _load_saved_order,
    persist_load_order as _persist_load_order,
    resolve_paradox_user_dir,
    resolved_load_order as _resolved_load_order,
    save_saved_order as _save_saved_order,
    sync_paradox_launcher,
    workshop_content_root as _workshop_content_root,
)
from services.wh3_activation import canon_internal_id, display_numbers

USER_DIR_REL = Path("Documents") / "Paradox Interactive" / "Stellaris"

StellarisWorkshopHit = ParadoxWorkshopHit
StellarisModRef = ParadoxModRef
StellarisMapping = ParadoxMapping
StellarisSyncReport = ParadoxSyncReport


def workshop_content_root(workshop_path: str | Path | None) -> Path | None:
    """Stellaris Workshop content root: ``.../workshop/content/281990``."""
    return _workshop_content_root(workshop_path, app_id=STELLARIS_APP_ID)


def discover_workshop_mods(workshop_path: str | Path | None) -> list[ParadoxWorkshopHit]:
    return _discover_workshop_mods(workshop_path, app_id=STELLARIS_APP_ID)


def list_installed_stellaris_mods(db: Any | None = None) -> list[ParadoxModRef]:
    return list_installed_paradox_mods(db, app_id=STELLARIS_APP_ID)


def load_saved_order() -> list[str]:
    return _load_saved_order(app_id=STELLARIS_APP_ID)


def save_saved_order(tokens: list[str]) -> None:
    _save_saved_order(tokens, app_id=STELLARIS_APP_ID)


def resolved_load_order(db: Any | None = None) -> list[str]:
    return _resolved_load_order(db, app_id=STELLARIS_APP_ID)


def persist_load_order(tokens: list[str], db: Any | None = None) -> list[str]:
    return _persist_load_order(tokens, db, app_id=STELLARIS_APP_ID)


def apply_card_drop(
    source_id: str,
    target_id: str,
    db: Any | None = None,
) -> list[str]:
    return _apply_card_drop(source_id, target_id, db, app_id=STELLARIS_APP_ID)


def apply_order_move(token: str, action: str, db: Any | None = None) -> list[str]:
    return _apply_order_move(token, action, db, app_id=STELLARIS_APP_ID)


def deployed_load_order_tokens(db: Any | None = None) -> list[str]:
    return _deployed_load_order_tokens(db, app_id=STELLARIS_APP_ID)


def enabled_load_order_tokens(
    db: Any | None = None,
    *,
    user_dir: str | Path | None = None,
) -> list[str]:
    return _enabled_load_order_tokens(
        db, app_id=STELLARIS_APP_ID, user_dir=user_dir
    )


def resolve_stellaris_user_dir(
    db: Any | None = None,
    *,
    user_dir: str | Path | None = None,
) -> Path:
    return resolve_paradox_user_dir(db, app_id=STELLARIS_APP_ID, user_dir=user_dir)


def sync_stellaris_launcher(
    db: Any | None = None,
    *,
    user_dir: str | Path | None = None,
) -> ParadoxSyncReport:
    return sync_paradox_launcher(db, app_id=STELLARIS_APP_ID, user_dir=user_dir)


__all__ = [
    "DLC_LOAD_FILENAME",
    "LAUNCHER_DB_FILENAME",
    "LAUNCHER_ID_PREFIX",
    "STELLARIS_APP_ID",
    "STELLARIS_APP_IDS",
    "STELLARIS_ORDER_FILENAME",
    "USER_DIR_REL",
    "WORKSHOP_LAUNCHER_PREFIX",
    "WORKSHOP_LAUNCHER_SUFFIX",
    "ParadoxMapping",
    "ParadoxModRef",
    "ParadoxSyncReport",
    "ParadoxWorkshopHit",
    "StellarisMapping",
    "StellarisModRef",
    "StellarisSyncReport",
    "StellarisWorkshopHit",
    "apply_card_drop",
    "apply_order_move",
    "canon_internal_id",
    "default_stellaris_user_dir",
    "deployed_load_order_tokens",
    "display_numbers",
    "discover_workshop_mods",
    "enabled_load_order_tokens",
    "is_smm_managed_launcher_entry",
    "is_stellaris_activation_app",
    "list_installed_stellaris_mods",
    "load_saved_order",
    "map_to_launcher_id",
    "merge_enabled_mods",
    "merge_paradox_enabled_mods",
    "merge_stellaris_enabled_mods",
    "non_smm_enabled_entries",
    "normalize_launcher_id",
    "parse_mod_descriptor",
    "persist_load_order",
    "resolve_stellaris_user_dir",
    "resolved_load_order",
    "save_saved_order",
    "set_paradox_enabled",
    "set_stellaris_enabled",
    "sync_stellaris_launcher",
    "workshop_content_root",
    "workshop_launcher_id",
]


def execute_stellaris_membership(
    db: Any,
    *,
    action: str,
    internal_id: str,
    mod_pk: str,
    library_folder: str | Path,
) -> dict[str, Any]:
    """Single Stellaris success decision: preflight, project, verify, then commit.

    Other Paradox games do not call this. SMM deploy status changes only after
    the active playset and ``dlc_load.json`` match this operation.
    """
    from datetime import datetime, timezone

    from core.db_manager import DEPLOY_STATUS_DEPLOYED, DEPLOY_STATUS_NOT_DEPLOYED
    from services import paradox_activation as paradox

    frozen = str(internal_id or "").strip()
    kind = "deploy" if action != "undeploy" else "undeploy"
    installed = paradox.list_installed_paradox_mods(db, app_id=STELLARIS_APP_ID)
    target = next((ref for ref in installed if ref.internal_id == frozen), None)
    if target is None:
        return _stellaris_result(
            success=False, internal_id=frozen, error_code="identity_unresolved",
            error="目标 Mod 不在《群星》已安装列表中，未修改部署状态",
        )
    docs = paradox.resolve_paradox_user_dir(db, app_id=STELLARIS_APP_ID)
    prior = paradox.read_paradox_projection_snapshot(db, app_id=STELLARIS_APP_ID, user_dir=docs)
    if prior.read_error:
        return _stellaris_result(
            success=False, internal_id=frozen, error_code="preflight_blocked",
            error="操作前无法读取当前 Playset：" + prior.read_error,
            playset_id=prior.active_playset_id or "",
        )
    if not prior.active_playset_id:
        return _stellaris_result(
            success=False, internal_id=frozen, error_code="preflight_blocked",
            error="当前没有激活的 Playset，未修改部署状态",
        )
    sqlite_path = docs / paradox.LAUNCHER_DB_FILENAME
    if not sqlite_path.is_file():
        return _stellaris_result(
            success=False, internal_id=frozen, error_code="preflight_blocked",
            error="Launcher 数据库不存在，未修改部署状态",
            playset_id=prior.active_playset_id,
        )
    mapping = paradox.map_to_launcher_id(target, user_dir=docs)
    stable_id = paradox.normalize_launcher_id(
        paradox._launcher_id_for_ref(target, user_dir=docs)
    )
    if kind == "deploy":
        if not mapping.available:
            return _stellaris_result(
                success=False, internal_id=frozen, error_code="identity_unresolved",
                error=f"目标 Mod 无法映射到 Launcher（{mapping.reason}），未修改部署状态",
                playset_id=prior.active_playset_id,
            )
        stable_id = mapping.launcher_id
        present = paradox.playset_registry_ids(sqlite_path, prior.active_playset_id)
        historical_missing = sorted(
            item for item in prior.intended_ids
            if item != stable_id and item not in present
        )
        historical_unresolved = [item for item in prior.unresolved if item != frozen]
        planned = {ref.internal_id for ref in installed if ref.deployed}
        planned.add(frozen)
    else:
        if not stable_id:
            return _stellaris_result(
                success=False, internal_id=frozen, error_code="identity_unresolved",
                error="目标 Mod 无法映射到 Launcher，未修改部署状态",
                playset_id=prior.active_playset_id,
            )
        planned = {ref.internal_id for ref in installed if ref.deployed and ref.internal_id != frozen}
    missing_before = prior.missing_ids()
    checkpoint = paradox.capture_launcher_checkpoint(docs, prior.active_playset_id)
    inserted_mods: list[str] = []
    inserted_members: list[str] = []
    try:
        if kind == "deploy" and stable_id not in set(prior.effective_ids):
            _mod_id, inserted_mod, inserted_member = paradox.ensure_active_playset_member(
                sqlite_path,
                playset_id=prior.active_playset_id,
                launcher_id=stable_id,
                steam_id=paradox._steam_workspace_id(target),
                display_name=str(getattr(target, "title", "") or ""),
            )
            if inserted_mod:
                inserted_mods.append(_mod_id)
            if inserted_member:
                inserted_members.append(_mod_id)
        if kind == "deploy":
            paradox.enable_active_member_only(
                sqlite_path, playset_id=prior.active_playset_id, launcher_id=stable_id,
            )
        else:
            paradox.disable_active_member_only(
                sqlite_path, playset_id=prior.active_playset_id, launcher_id=stable_id,
            )
        report = paradox.sync_paradox_launcher(
            db,
            app_id=STELLARIS_APP_ID,
            user_dir=docs,
            deployed_internal_ids=planned,
            required_playset_id=prior.active_playset_id,
            update_playset=False,
        )
    except Exception as exc:  # noqa: BLE001
        return _rollback_stellaris(
            checkpoint, sqlite_path, inserted_mods, inserted_members, frozen,
            prior.active_playset_id, f"游戏投影未完成：{exc}",
        )
    problems = _stellaris_verify(
        docs, prior, report, stable_id, missing_before, kind,
    )
    if problems or list(getattr(report, "errors", []) or []):
        reason = "；".join([*list(getattr(report, "errors", []) or []), *problems]) or "游戏投影未完成"
        return _rollback_stellaris(
            checkpoint, sqlite_path, inserted_mods, inserted_members, frozen,
            prior.active_playset_id, reason,
        )
    when = datetime.now(timezone.utc).replace(microsecond=0).isoformat()
    try:
        if kind == "deploy":
            db.update_mod_deploy_status(
                mod_pk, deploy_status=DEPLOY_STATUS_DEPLOYED, deploy_path=str(library_folder),
                deploy_time=when, deploy_error="", app_id=STELLARIS_APP_ID,
            )
            try:
                db.enable_mod(mod_pk)
            except Exception:  # noqa: BLE001
                pass
        else:
            db.update_mod_deploy_status(
                mod_pk, deploy_status=DEPLOY_STATUS_NOT_DEPLOYED, deploy_path="",
                deploy_time="", deploy_error="", app_id=STELLARIS_APP_ID,
            )
    except Exception as exc:  # noqa: BLE001
        return _rollback_stellaris(
            checkpoint, sqlite_path, inserted_mods, inserted_members, frozen,
            prior.active_playset_id, f"Launcher 投影已验证，但部署成员状态保存失败：{exc}",
        )
    order_warning = ""
    try:
        paradox.persist_load_order(
            paradox.load_saved_order(app_id=STELLARIS_APP_ID),
            db=db, app_id=STELLARIS_APP_ID,
        )
    except Exception as exc:  # noqa: BLE001
        order_warning = f"WARNING 加载顺序文件保存失败：{exc}"
    try:
        from services.mod_projection_events import notify_mod_changed
        notify_mod_changed(frozen)
    except Exception:  # noqa: BLE001
        pass
    warnings: list[str] = []
    if order_warning:
        warnings.append(order_warning)
    if kind == "undeploy":
        kept = sorted(item for item in missing_before if item != stable_id)
        if kept:
            warnings.append("WARNING 当前 Playset 仍缺少撤出前已经缺失的 Mod：" + ", ".join(kept))
        kept_unresolved = sorted(prior.unresolved)
        if kept_unresolved:
            warnings.append("WARNING 撤出前已有无法投影的 Mod：" + ", ".join(kept_unresolved))
    else:
        if historical_missing:
            warnings.append(
                "WARNING 当前 Playset 在操作前已缺少这些已部署 Mod：" + ", ".join(historical_missing)
            )
        if historical_unresolved:
            warnings.append(
                "WARNING 操作前已有无法投影的 Mod：" + ", ".join(historical_unresolved)
            )
    return _stellaris_result(
        success=True, internal_id=frozen, warnings=warnings,
        playset_id=prior.active_playset_id,
        status="deployed" if kind == "deploy" else "not_deployed",
        source=str(library_folder), target=str(library_folder),
    )


def _stellaris_verify(docs, prior, report, stable_id: str, missing_before: set[str], kind: str) -> list[str]:
    from services.paradox_activation import (
        DLC_LOAD_FILENAME,
        normalize_launcher_id,
        projection_missing_ids,
    )

    problems: list[str] = []
    after_id = str(getattr(report, "active_playset_id", None) or "")
    if after_id != str(prior.active_playset_id or ""):
        problems.append("当前激活 Playset 在操作期间发生变化")
    if not getattr(report, "direct_dlc_load_written", False):
        problems.append("直接启动加载列表未写入")
    intended_after = list(getattr(report, "enabled_launcher_ids", []) or [])
    effective_after = list(getattr(report, "effective_launcher_ids", []) or [])
    missing_after = projection_missing_ids(
        intended_after, effective_after, active_playset_id=after_id or None,
    )
    new_missing = sorted(missing_after - missing_before)
    if new_missing:
        problems.append("本次操作造成新的 Playset 缺失：" + ", ".join(new_missing))
    effective = set(effective_after)
    try:
        import json
        payload = json.loads((Path(docs) / DLC_LOAD_FILENAME).read_text(encoding="utf-8"))
        raw = payload.get("enabled_mods") if isinstance(payload, dict) else []
        dlc_ids = {normalize_launcher_id(item) for item in (raw if isinstance(raw, list) else [])}
        dlc_ids.discard("")
    except (OSError, json.JSONDecodeError, TypeError):
        dlc_ids = set()
        problems.append("无法读取直接启动列表")
    if kind == "deploy":
        if after_id and stable_id not in effective:
            problems.append("目标 Mod 未能在当前 Playset 中启用：" + stable_id)
        if stable_id not in dlc_ids:
            problems.append("目标 Mod 未写入直接启动列表：" + stable_id)
    else:
        if after_id and stable_id in effective:
            problems.append("目标 Mod 仍在当前 Playset 中启用")
        if stable_id in dlc_ids:
            problems.append("目标 Mod 仍在直接启动列表中")
    return problems


def _rollback_stellaris(
    checkpoint, sqlite_path, inserted_mods, inserted_members, internal_id, playset_id, reason, *,
    commit_failed: bool = False,
) -> dict[str, Any]:
    from services.paradox_activation import restore_launcher_checkpoint

    try:
        restore_launcher_checkpoint(
            checkpoint, sqlite_path=sqlite_path,
            inserted_mod_ids=inserted_mods, inserted_member_ids=inserted_members,
        )
    except Exception as exc:  # noqa: BLE001
        return _stellaris_result(
            success=False, internal_id=internal_id, error_code="partial_commit",
            partial=True, playset_id=playset_id,
            error=f"{reason}；回滚失败：{exc}。Launcher 投影可能仍是部分写入，SMM 部署状态未改为成功",
        )
    code = "partial_commit" if commit_failed else "projection_failed"
    suffix = "。Launcher 投影已恢复，部署状态未提交" if not commit_failed else "。Launcher 投影已恢复"
    return _stellaris_result(
        success=False, internal_id=internal_id, error_code=code,
        partial=False, playset_id=playset_id, error=reason + suffix,
    )


def _stellaris_result(
    *,
    success: bool,
    internal_id: str,
    error: str = "",
    error_code: str = "",
    warnings: list[str] | None = None,
    partial: bool = False,
    status: str = "",
    playset_id: str = "",
    source: str = "",
    target: str = "",
) -> dict[str, Any]:
    out: dict[str, Any] = {
        "success": success,
        "mod_id": internal_id,
        "internal_id": internal_id,
        "copied_files": 0,
        "removed_files": 0,
        "partial_state_saved": partial,
        "game_load_verified": False,
        "active_playset_id": playset_id,
        "warnings": list(warnings or []),
        "deploy_type": "paradox_launcher",
    }
    if error:
        out["error"] = error
    if error_code:
        out["error_code"] = error_code
    if status:
        out["deployment_status"] = status
    if source:
        out["source"] = source
        out["target"] = target or source
        out["managed_path"] = source
    return out
