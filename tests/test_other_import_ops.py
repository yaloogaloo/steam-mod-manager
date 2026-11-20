"""Unit coverage for 「其它」 belonging-game ops and import path admission."""
from __future__ import annotations

from pathlib import Path

import pytest

from core.db_manager import DatabaseManager
from core.other_game_group import ensure_custom_game, list_custom_games
from frontend.acquisition import admit_import_paths
from frontend.other_game_ops import create, rename, serialize_games
from services.business_resources import BusinessResources
from services.mutation_context import activate_test_context


class _Bridge:
    def __init__(self, db: DatabaseManager, resources: BusinessResources):
        self.adapter = type("A", (), {"db": db, "writable": True, "_write": lambda self: None})()
        self.resources = resources
        import threading
        self._lock = threading.RLock()
        self._generation = 1
        self._game = "__other__"
        self._closed = False

    def _command_game(self, args):
        if str(args.get("game")) != self._game:
            raise RuntimeError("game mismatch")


def test_other_game_create_rename_and_serialize(tmp_path: Path):
    activate_test_context([tmp_path])
    (tmp_path / "data").mkdir(parents=True, exist_ok=True)
    db = DatabaseManager(str(tmp_path / "data" / "mod_manager.db"))
    resources = BusinessResources(tmp_path, db)
    bridge = _Bridge(db, resources)
    created = create(bridge, {"game": "__other__", "name": "  独立游戏 A "})
    assert created["game"]["name"] == "独立游戏 A"
    assert created["game"]["app_id"] < 0
    again = create(bridge, {"game": "__other__", "name": "独立游戏 a"})
    assert again["game"]["app_id"] == created["game"]["app_id"]
    renamed = rename(bridge, {
        "game": "__other__",
        "app_id": created["game"]["app_id"],
        "name": "独立游戏 A2",
    })
    assert renamed["game"]["name"] == "独立游戏 A2"
    names = {g["name"] for g in serialize_games(db)}
    assert "独立游戏 A2" in names
    bridge._game = "413150"
    with pytest.raises(PermissionError):
        create(bridge, {"game": "413150", "name": "Nope"})


def test_admit_import_paths_stages_loose_files(tmp_path: Path):
    activate_test_context([tmp_path])
    (tmp_path / "data").mkdir(parents=True, exist_ok=True)
    db = DatabaseManager(str(tmp_path / "data" / "mod_manager.db"))
    resources = BusinessResources(tmp_path, db)
    (tmp_path / "incoming").mkdir(parents=True, exist_ok=True)
    outside = tmp_path / "outside"
    outside.mkdir()
    f1 = outside / "a.dll"
    f2 = outside / "b.json"
    f1.write_bytes(b"dll")
    f2.write_text("{}", encoding="utf-8")
    bridge = _Bridge(db, resources)
    result = admit_import_paths(bridge, {"game": "__other__", "paths": [str(f1), str(f2)]})
    assert len(result["sources"]) == 1
    assert result["kinds"] == ["directory"]
    staged = Path(result["sources"][0])
    assert staged.is_dir()
    assert (staged / "a.dll").is_file()
    assert (staged / "b.json").is_file()
    assert resources.input_allowed(staged)


def test_admit_rejects_mixed_archive_and_folder(tmp_path: Path):
    activate_test_context([tmp_path])
    (tmp_path / "data").mkdir(parents=True, exist_ok=True)
    db = DatabaseManager(str(tmp_path / "data" / "mod_manager.db"))
    resources = BusinessResources(tmp_path, db)
    incoming = tmp_path / "incoming"
    incoming.mkdir(parents=True, exist_ok=True)
    folder = incoming / "mod"
    folder.mkdir()
    (folder / "x.txt").write_text("x", encoding="utf-8")
    z = incoming / "a.zip"
    z.write_bytes(b"PK\x03\x04")
    bridge = _Bridge(db, resources)
    with pytest.raises(ValueError, match="分开"):
        admit_import_paths(bridge, {"game": "__other__", "paths": [str(folder), str(z)]})
