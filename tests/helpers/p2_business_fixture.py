"""Minimal writable isolation tree for P2 deploy / import / archive."""
from __future__ import annotations

from pathlib import Path

from services.mutation_context import activate_test_context, reset_mutation_context
from tools.isolated_deploy_validation import initialize

PRODUCTION_MARKERS = (
    Path(r"E:\mod"),
    Path(r"D:\project\steam-mod-manager\data"),
)


def seed_writable_business(root: Path) -> dict:
    root = Path(root)
    token = activate_test_context([root])
    resources = None
    try:
        resources, source, target, identity = initialize(root)
        incoming = resources.path("incoming")
        incoming.mkdir(parents=True, exist_ok=True)
        single = incoming / "Original"
        single.mkdir(parents=True)
        (single / "payload.txt").write_text("REAL IMPORT", encoding="utf8")
        batch = incoming / "BatchRoot"
        (batch / "ChildA").mkdir(parents=True)
        (batch / "ChildB").mkdir(parents=True)
        (batch / "ChildA" / "a.txt").write_text("A", encoding="utf8")
        (batch / "ChildB" / "b.txt").write_text("B", encoding="utf8")
        archive_out = incoming / "archive-out"
        archive_out.mkdir()
        fake_tool = incoming / "not-bandizip.exe"
        fake_tool.write_text("not a compressor", encoding="utf8")
        assert_isolated_tree(root)
        snapshot = {
            "root": root,
            "internal_id": identity.internal_id,
            "mod_id": identity.mod_id,
            "workspace_id": identity.workspace_id,
            "source": source,
            "target": target,
            "incoming_single": single,
            "incoming_batch": batch,
            "archive_out": archive_out,
            "archive_source": source.parent,
            "fake_tool": fake_tool,
        }
        resources.db.close()
        resources = None
        return snapshot
    finally:
        if resources is not None:
            resources.db.close()
        reset_mutation_context(token)


def assert_isolated_tree(root: Path) -> None:
    root = Path(root).resolve()
    expected = [
        root / "data" / "mod_manager.db",
        root / "games" / "TestGame",
        root / "games" / "TestGame" / "mods",
        root / "mod" / "Game" / "RoundTripMod",
        root / "data" / "deploy_backup",
        root / "data" / "mod_backup",
        root / "incoming",
        root / "config" / "game_capabilities.json",
    ]
    missing = [str(path) for path in expected if not path.exists()]
    if missing:
        raise AssertionError("isolation fixture incomplete: " + "; ".join(missing))
    for marker in PRODUCTION_MARKERS:
        if root == marker.resolve() or marker.resolve() in root.parents:
            raise AssertionError(f"isolation root collides with production {marker}")
