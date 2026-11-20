"""WebView2 acceptance: 「其它」 picker, belonging labels, Steam isolation."""
from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

from core.db_manager import DatabaseManager, GameInfo
from core.mod_platform import PLATFORM_OTHER, PLATFORM_STEAM
from core.other_game_group import ensure_custom_game
from services.identity_service import create_mod_identity, identity_create_scope
from services.mutation_context import activate_test_context

REPO = Path(__file__).resolve().parents[1]
EVIDENCE = REPO / "_tmp" / "agent_runs" / "other_game_group"
HOST_DIR = EVIDENCE / "host"
STARDEW = 413150


def _not_verified(reason: str) -> None:
    pytest.fail(f"NOT VERIFIED: WebView2 other-game-group gate unavailable — {reason}")


def _ensure_host() -> Path:
    try:
        from desktop.webview2_dev_launch import ensure_host_executable
    except Exception as exc:  # pragma: no cover
        _not_verified(f"cannot import host builder: {exc}")
    HOST_DIR.mkdir(parents=True, exist_ok=True)
    try:
        return ensure_host_executable(output_dir=HOST_DIR)
    except Exception as exc:
        _not_verified(str(exc))


def _seed(root: Path) -> None:
    activate_test_context([root])
    data = root / "data"
    data.mkdir(parents=True, exist_ok=True)
    db = DatabaseManager(str(data / "mod_manager.db"))
    db.upsert_game(GameInfo(app_id=STARDEW, name="Stardew Valley"))
    a = ensure_custom_game(db, "小众游戏 A")
    b = ensure_custom_game(db, "独立游戏 B")
    with identity_create_scope():
        create_mod_identity(
            db,
            platform=PLATFORM_OTHER,
            external_id="local-a1",
            title="画质增强 Mod",
            app_id=a.app_id,
            game_name=a.name,
            operation="import",
        )
        create_mod_identity(
            db,
            platform=PLATFORM_OTHER,
            external_id="local-a2",
            title="角色外观 Mod",
            app_id=a.app_id,
            game_name=a.name,
            operation="import",
        )
        create_mod_identity(
            db,
            platform=PLATFORM_OTHER,
            external_id="local-b1",
            title="中文汉化补丁",
            app_id=b.app_id,
            game_name=b.name,
            operation="import",
        )
        create_mod_identity(
            db,
            platform=PLATFORM_STEAM,
            external_id="999001",
            workshop_id="999001",
            title="Stardew Steam Mod",
            app_id=STARDEW,
            game_name="Stardew Valley",
            operation="import",
        )
        # Source platform Other on a real Steam game — must stay outside 「其它」.
        create_mod_identity(
            db,
            platform=PLATFORM_OTHER,
            external_id="local-stardew-other",
            title="Stardew Local Other Source",
            app_id=STARDEW,
            game_name="Stardew Valley",
            operation="import",
        )
    db.close()


def test_other_game_group_webview2(tmp_path: Path):
    _ensure_host()
    root = tmp_path / "sandbox"
    _seed(root)
    evidence = EVIDENCE / "webview2"
    if evidence.exists():
        shutil.rmtree(evidence, ignore_errors=True)
    evidence.mkdir(parents=True, exist_ok=True)

    env = {
        **os.environ,
        "SMM_PYTHON": sys.executable,
        "SMM_WEBVIEW2_HOST_DIR": str(HOST_DIR),
    }
    env.pop("PYTEST_CURRENT_TEST", None)

    completed = subprocess.run(
        [
            sys.executable,
            str(REPO / "main.py"),
            "--host",
            "webview2",
            "--isolated-root",
            str(root),
            "--writable",
            "--evidence",
            str(evidence),
            "--probe",
            "--scenario",
            "other-game-group",
            "--user-data",
            str(tmp_path / "wv2-other"),
            "--client-width",
            "1280",
            "--client-height",
            "720",
        ],
        cwd=str(REPO),
        env=env,
        timeout=420,
        check=False,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
    )
    probe_path = evidence / "probe.json"
    combined = (completed.stdout or "") + "\n" + (completed.stderr or "")
    if not probe_path.is_file():
        lower = combined.lower()
        if any(t in lower for t in ("dotnet", "webview2", "smmdesktop", "cannot build")):
            _not_verified(combined[-4000:])
        pytest.fail("other-game-group probe.json missing:\n" + combined[-4000:])
    probe = json.loads(probe_path.read_text(encoding="utf-8"))
    (evidence / "acceptance-summary.json").write_text(
        json.dumps({"returncode": completed.returncode, "probe": probe}, ensure_ascii=False, indent=2),
        encoding="utf-8",
    )
    if completed.returncode != 0:
        lower = combined.lower()
        if any(t in lower for t in ("webview2", "dotnet", "cannot build", "smmdesktop")):
            _not_verified(combined[-4000:])
        pytest.fail(combined[-4000:])
    scenario = probe.get("scenario") or {}
    assert probe.get("ok") is True, scenario
    assert scenario.get("ok") is True, scenario
    picker = scenario.get("picker") or {}
    assert picker.get("hasOther") is True, picker
    other = scenario.get("otherLibrary") or {}
    assert int(other.get("count") or 0) >= 3, other
    assert other.get("metaKind") == "game", other
    assert set(other.get("gameNames") or []) >= {"小众游戏 A", "独立游戏 B"}, other
    assert "Other" not in set(other.get("platforms") or []), other
    steam = scenario.get("stardewLibrary") or {}
    assert steam.get("hasGameMeta") is False, steam
    for name in (
        "other_group_library.png",
        "other_group_inspector.png",
        "stardew_library_unchanged.png",
    ):
        assert (evidence / "scenes" / name).is_file(), name
