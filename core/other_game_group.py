"""Virtual library group 「其它」 and custom (non-Steam) game identity.

「其它」 is a UI/query aggregation key only — never a Steam AppID and never a
shared deploy/workshop/snapshot identity.

Each niche game inside the group is a real ``games`` row with a **negative**
``app_id``. Negative IDs cannot collide with Steam Store AppIDs. Deploy, order,
snapshots, and Steam sync must use that per-game row (or refuse), never the
virtual group key.

Source platform ``other`` / UI 「其它·本地」 is a different dimension
(``mods.platform``); do not conflate it with this game group.
"""
from __future__ import annotations

from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from core.db_manager import DatabaseManager, GameInfo

OTHER_GROUP_KEY = "__other__"
OTHER_GROUP_NAME = "其它"


def is_other_group_key(key: object) -> bool:
    return str(key or "") == OTHER_GROUP_KEY


def is_custom_app_id(app_id: object) -> bool:
    try:
        return int(app_id) < 0
    except (TypeError, ValueError):
        return False


def normalize_custom_game_name(name: object) -> str:
    """Identity key: trim, collapse whitespace, casefold. Not fuzzy merge."""
    return " ".join(str(name or "").split()).casefold()


def display_custom_game_name(name: object) -> str:
    """Stored display form: trim + collapse whitespace; preserve user casing."""
    return " ".join(str(name or "").split())


def allocate_custom_app_id(db: DatabaseManager) -> int:
    with db._lock:
        row = db._conn.execute(
            "SELECT MIN(app_id) FROM games WHERE app_id < 0"
        ).fetchone()
    lowest = int(row[0]) if row and row[0] is not None else 0
    return (lowest - 1) if lowest < 0 else -1


def find_custom_game_by_name(db: DatabaseManager, name: object) -> GameInfo | None:
    key = normalize_custom_game_name(name)
    if not key:
        return None
    for game in db.list_games():
        if is_custom_app_id(game.app_id) and normalize_custom_game_name(game.name) == key:
            return game
    return None


def list_custom_games(db: DatabaseManager) -> list[GameInfo]:
    return [g for g in db.list_games() if is_custom_app_id(g.app_id)]


def ensure_custom_game(db: DatabaseManager, name: object) -> GameInfo:
    from core.db_manager import GameInfo

    display = display_custom_game_name(name)
    if not display:
        raise ValueError("在「其它」中注册时必须填写所属游戏名称")
    existing = find_custom_game_by_name(db, display)
    if existing is not None:
        return existing
    app_id = allocate_custom_app_id(db)
    db.upsert_game(GameInfo(app_id=app_id, name=display))
    game = db.get_game(app_id)
    if game is None:
        raise RuntimeError("自定义游戏创建失败")
    return game


def other_group_context() -> dict[str, str]:
    return {
        "key": OTHER_GROUP_KEY,
        "name": OTHER_GROUP_NAME,
        "app_id": OTHER_GROUP_KEY,
    }
