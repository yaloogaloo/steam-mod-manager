"""Deployment record UI boundary. No deployment, ordering or resource projection."""
from dataclasses import asdict
from uuid import UUID

from services import deployment_record as records

ACTIONS = {"snapshot-save", "snapshot-rename", "snapshot-delete", "snapshot-update"}

STATUS_NORMAL = "normal"
STATUS_MISSING = "missing"
STATUS_EXTRA = "extra"


def _member_row(pk, asset, status):
    if asset:
        try:
            UUID(asset.internal_id)
        except ValueError:
            asset = None
    return {
        "mod_pk": pk,
        "internal_id": asset.internal_id if asset else None,
        "name": asset.name if asset else f"无法解析的历史成员 · PK {pk}",
        "platform": asset.platform if asset else "成员已删除、移出当前游戏或身份无法解析",
        "status": status,
        "missing": asset is None,
    }


def _unified_members(saved, current, assets):
    """S ∪ D with deterministic order: snapshot members first, then extras."""
    rows = []
    for pk in sorted(saved, key=lambda value: int(value)):
        status = STATUS_NORMAL if pk in current else STATUS_MISSING
        rows.append(_member_row(pk, assets.get(pk), status))
    for pk in sorted(current - saved, key=lambda value: int(value)):
        rows.append(_member_row(pk, assets.get(pk), STATUS_EXTRA))
    counts = {
        "normal": sum(1 for row in rows if row["status"] == STATUS_NORMAL),
        "missing": sum(1 for row in rows if row["status"] == STATUS_MISSING),
        "extra": sum(1 for row in rows if row["status"] == STATUS_EXTRA),
        "total": len(rows),
    }
    return rows, counts


def state(bridge, args):
    bridge._command_game(args)
    from core.other_game_group import is_other_group_key
    if is_other_group_key(args["game"]):
        return {
            "game": str(args["game"]),
            "records": [],
            "version": "",
            "comparison": None,
            "current_count": 0,
            "enabled": False,
            "reason": "「其它」聚合视图不能创建或覆盖跨游戏部署快照；请切换到所属真实游戏",
        }
    db = bridge.adapter.db
    game = int(args["game"])
    assets = {str(a.mod_pk): a for a in bridge.adapter.assets(game)}
    current = {pk for pk, asset in assets.items() if asset.deployed}
    listed = []
    memberships = {}
    for record in records.list_records(game, db=db):
        members = records.get_record_mod_ids(record.id, db=db)
        memberships[record.id] = members
        listed.append({**asdict(record), "count": len(members)})
    version = bridge._version([listed, {str(k): sorted(v) for k, v in memberships.items()}, sorted(current)])
    selected = args.get("record_id")
    comparison = None
    if selected is not None:
        if type(selected) is not int or selected not in memberships:
            raise ValueError("快照不存在或不属于当前游戏")
        saved = memberships[selected]
        members, counts = _unified_members(saved, current, assets)
        comparison = {
            "members": members,
            "counts": counts,
            # Legacy keys retained empty for any stale client; UI no longer groups.
            "common": [],
            "snapshot_only": [],
            "current_only": [],
        }
    return {
        "game": str(game),
        "records": listed,
        "version": version,
        "comparison": comparison,
        "current_count": len(current),
        "enabled": bool(bridge.adapter.writable and bridge.resources),
        "reason": "" if bridge.adapter.writable and bridge.resources else "只读模式：不能修改部署快照",
    }


def execute(bridge, action, args):
    from core.other_game_group import is_other_group_key
    if is_other_group_key(args["game"]):
        raise PermissionError("「其它」聚合视图不能写入跨游戏部署快照")
    bridge.adapter._write()
    if bridge.resources is None:
        raise PermissionError("缺少明确的隔离资源上下文")
    db = bridge.adapter.db
    with bridge._lock, db._lock, bridge.resources.bind():
        if db._conn.in_transaction:
            raise RuntimeError("数据库存在未完成事务，拒绝快照写入")
        record_id = args.get("record_id")
        name = args.get("name")
        try:
            # Serialize capture/version validation with external SQLite writers too.
            db._conn.execute("BEGIN IMMEDIATE")
            current = state(bridge, args)
            if args.get("version") != current["version"]:
                raise RuntimeError("快照或已部署成员已变化，请刷新后重试")
            if action != "snapshot-save" and not any(r["id"] == record_id for r in current["records"]):
                raise ValueError("快照不存在或不属于当前游戏")
            if action in {"snapshot-save", "snapshot-rename"} and (
                not isinstance(name, str) or not name.strip() or len(name) > 120
            ):
                raise ValueError("快照名称需要 1–120 个字符")
            members = [a.mod_pk for a in bridge.adapter.assets(int(args["game"])) if a.deployed]
            if action == "snapshot-save":
                # Create only — same name never overwrites. Update is a separate action.
                existing = records.find_record_by_name(args["game"], name, db=db)
                if existing is not None:
                    raise ValueError("同名快照已存在，请更换名称，或对该快照使用「更新」")
                record_id = records.create_or_update_record(
                    args["game"], name, mod_ids=members, db=db
                ).id
                message = "快照已新建"
            elif action == "snapshot-update":
                if args.get("confirm") is not True:
                    raise ValueError("请确认使用当前部署集合更新该快照")
                record = next(r for r in current["records"] if r["id"] == record_id)
                records.replace_record_members(record_id, members, db=db)
                message = f"已用当前部署集合更新「{record['name']}」· {len(members)} 个成员"
            elif action == "snapshot-rename":
                records.rename_record(record_id, name, db=db)
                message = "快照已重命名"
            elif action == "snapshot-delete":
                if not records.delete_record(record_id, db=db):
                    raise RuntimeError("快照删除失败")
                message = "快照已删除"
            else:
                raise PermissionError("Unsupported snapshot command")
        except Exception:
            db._conn.rollback()
            raise
        return {
            "success": True,
            "game": str(args["game"]),
            "record_id": record_id,
            "message": message,
        }
