"""「其它」virtual game group: identity, library aggregation, deploy isolation."""
from __future__ import annotations

from pathlib import Path

import pytest

from core.db_manager import DatabaseManager, GameInfo
from core.mod_platform import PLATFORM_OTHER
from core.other_game_group import (
    OTHER_GROUP_KEY,
    OTHER_GROUP_NAME,
    ensure_custom_game,
    is_custom_app_id,
    is_other_group_key,
    normalize_custom_game_name,
)
from frontend.library_adapter import LibraryAdapter
from frontend.registration import resolve_target_game
from services.identity_service import create_mod_identity, identity_create_scope
from services.mutation_context import activate_test_context


@pytest.fixture
def db(tmp_path: Path):
    root = tmp_path / "lib"
    root.mkdir()
    activate_test_context([root])
    path = root / "data" / "mod_manager.db"
    path.parent.mkdir(parents=True, exist_ok=True)
    manager = DatabaseManager(str(path))
    manager.upsert_game(GameInfo(app_id=413150, name="Stardew Valley"))
    return manager


def _mod(db: DatabaseManager, *, app_id: int, title: str, platform: str = PLATFORM_OTHER):
    with identity_create_scope():
        return create_mod_identity(
            db,
            platform=platform,
            external_id=f"local-{title}",
            source_url="",
            title=title,
            app_id=app_id,
            game_name="",
            operation="import",
        )


def test_normalize_and_ensure_custom_game_identity(db: DatabaseManager):
    a = ensure_custom_game(db, "  小众游戏 A  ")
    b = ensure_custom_game(db, "小众游戏 a")
    c = ensure_custom_game(db, "独立游戏 B")
    assert is_custom_app_id(a.app_id)
    assert a.app_id == b.app_id
    assert a.name == "小众游戏 A"
    assert c.app_id != a.app_id
    assert normalize_custom_game_name("  Foo  Bar ") == "foo bar"
    assert normalize_custom_game_name("Foo") != normalize_custom_game_name("Foo2")


def test_picker_lists_other_group_at_end_without_custom_rows(db: DatabaseManager):
    niche = ensure_custom_game(db, "Niche A")
    games = LibraryAdapter(db).games()
    assert games[-1].key == OTHER_GROUP_KEY
    assert games[-1].name == OTHER_GROUP_NAME
    assert games[-1].kind == "other_group"
    assert all(g.key != str(niche.app_id) for g in games)
    assert any(g.key == "413150" for g in games)


def test_other_group_assets_and_source_other_not_confused(db: DatabaseManager):
    niche = ensure_custom_game(db, "Niche A")
    _mod(db, app_id=413150, title="Steam Other Source", platform=PLATFORM_OTHER)
    _mod(db, app_id=niche.app_id, title="Niche Mod", platform=PLATFORM_OTHER)
    adapter = LibraryAdapter(db)
    other_assets = adapter.assets_other_group()
    assert {a.name for a in other_assets} == {"Niche Mod"}
    steam_assets = adapter.assets(413150)
    assert {a.name for a in steam_assets} == {"Steam Other Source"}
    assert all(is_custom_app_id(a.app_id) for a in other_assets)


def test_resolve_target_game_requires_belonging_name(db: DatabaseManager):
    class Bridge:
        adapter = LibraryAdapter(db)

    with pytest.raises(ValueError, match="所属游戏"):
        resolve_target_game(Bridge(), {"game": OTHER_GROUP_KEY, "belonging_game": "  "})
    app_id, game = resolve_target_game(
        Bridge(), {"game": OTHER_GROUP_KEY, "belonging_game": "独立游戏 B"}
    )
    assert is_custom_app_id(app_id)
    assert game.name == "独立游戏 B"
    assert is_other_group_key(OTHER_GROUP_KEY)


def test_list_mod_list_items_other_group_sql(db: DatabaseManager):
    a = ensure_custom_game(db, "A")
    b = ensure_custom_game(db, "B")
    _mod(db, app_id=a.app_id, title="m1")
    _mod(db, app_id=b.app_id, title="m2", platform="github")
    _mod(db, app_id=413150, title="m3")
    rows = db.list_mod_list_items(other_group=True)
    assert {r["name"] for r in rows} == {"m1", "m2"}
    assert all(int(r["game_id"]) < 0 for r in rows)
    assert {r["game_name"] for r in rows} == {"A", "B"}


def test_deploy_and_snapshot_refuse_virtual_group_key(db: DatabaseManager):
    from frontend import deployment, snapshots

    class Bridge:
        def __init__(self):
            self.adapter = LibraryAdapter(db, writable=True)
            self.resources = object()
            self._game = OTHER_GROUP_KEY
            self._generation = 1
            self._assets = {}
            self._snapshots = {}
            self._order_errors = {}

        def _command_game(self, args):
            assert str(args["game"]) == OTHER_GROUP_KEY

    bridge = Bridge()
    order = deployment.state(bridge, {"game": OTHER_GROUP_KEY, "snapshot": 1})
    assert order["enabled"] is False
    assert "聚合" in order["reason"]
    snap = snapshots.state(bridge, {"game": OTHER_GROUP_KEY, "snapshot": 1})
    assert snap["enabled"] is False
    with pytest.raises(PermissionError):
        snapshots.execute(bridge, "snapshot-save", {"game": OTHER_GROUP_KEY, "name": "x", "version": ""})
