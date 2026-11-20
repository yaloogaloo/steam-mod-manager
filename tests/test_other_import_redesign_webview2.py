"""WebView2 acceptance: 「其它」添加 Mod UI matches approved mockup + classic regression."""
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
EVIDENCE = REPO / "_tmp" / "agent_runs" / "other_import_redesign"
HOST_DIR = EVIDENCE / "host"
STARDEW = 413150


def _not_verified(reason: str) -> None:
    pytest.fail(f"NOT VERIFIED: WebView2 other-import gate unavailable — {reason}")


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
    niche = ensure_custom_game(db, "小众游戏 A")
    with identity_create_scope():
        create_mod_identity(
            db,
            platform=PLATFORM_OTHER,
            external_id="local-seed-a1",
            title="画质增强 Mod",
            app_id=niche.app_id,
            game_name=niche.name,
            operation="import",
        )
        # Probe host final ok requires bootstrap assets >= 1 on the default Steam game.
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
    db.close()
    incoming = root / "incoming" / "sample_mod"
    incoming.mkdir(parents=True, exist_ok=True)
    (incoming / "mod.dll").write_bytes(b"MZ-fake-mod")
    (incoming / "config.json").write_text('{"name":"sample"}', encoding="utf-8")
    (root / "mod").mkdir(parents=True, exist_ok=True)


def _run(tmp_path: Path, *, width: int, height: int, label: str) -> dict:
    _ensure_host()
    root = tmp_path / f"sandbox_{label}"
    if root.exists():
        shutil.rmtree(root, ignore_errors=True)
    _seed(root)
    evidence = EVIDENCE / label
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
            "other-import",
            "--user-data",
            str(tmp_path / f"wv2-{label}"),
            "--client-width",
            str(width),
            "--client-height",
            str(height),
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
    (evidence / "acceptance-summary.json").write_text(
        json.dumps(
            {
                "returncode": completed.returncode,
                "stdout_tail": combined[-4000:],
            },
            ensure_ascii=False,
            indent=2,
        ),
        encoding="utf-8",
    )
    if not probe_path.is_file():
        lower = combined.lower()
        if any(t in lower for t in ("dotnet", "webview2", "smmdesktop", "cannot build")):
            _not_verified(combined[-4000:])
        pytest.fail("other-import probe.json missing:\n" + combined[-4000:])
    probe = json.loads(probe_path.read_text(encoding="utf-8"))
    (evidence / "probe-copy.json").write_text(
        json.dumps(probe, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    if completed.returncode != 0:
        lower = combined.lower()
        if any(t in lower for t in ("webview2", "dotnet", "cannot build", "smmdesktop")):
            _not_verified(combined[-4000:])
        pytest.fail(combined[-4000:])
    return probe


@pytest.mark.parametrize(
    "width,height,label",
    [
        (1728, 891, "vp1728"),
        (1280, 720, "vp1280"),
    ],
)
def test_other_import_redesign_webview2(tmp_path: Path, width: int, height: int, label: str):
    probe = _run(tmp_path, width=width, height=height, label=label)
    scenario = probe.get("scenario") or {}
    assert probe.get("ok") is True, scenario
    assert scenario.get("ok") is True, scenario
    layout = scenario.get("layout") or {}
    assert layout.get("mode") == "other", layout
    assert "其它" in str(layout.get("heading") or ""), layout
    assert layout.get("sourceDefault") == "Other", layout
    assert layout.get("classicHidden") is True, layout
    assert layout.get("nextVisible") is True, layout
    assert layout.get("belongingVisible") is True, layout
    assert layout.get("belongingSelect") is True, layout
    classic = scenario.get("classicSteam") or {}
    assert classic.get("otherPanelHidden") is True, classic
    assert classic.get("classicVisible") is True, classic
    for name in (
        "other_import_empty.png",
        "other_import_game_selected.png",
        "steam_import_unchanged.png",
    ):
        assert (EVIDENCE / label / "scenes" / name).is_file(), name


def test_other_import_static_dialog_gate():
    """Dialog display isolation still holds after unified wizard CSS."""
    css = (REPO / "frontend/web/style.css").read_text(encoding="utf-8")
    assert "#registration-dialog:not([open])" in css
    assert "#registration-dialog[open]" in css
    # Ungated display on the dialog element itself (not descendants) is forbidden.
    import re
    bad = []
    for match in re.finditer(r"(#registration-dialog(?:\[[^\]]+\])?(?::[a-zA-Z()-]+)?)\s*\{([^}]*)\}", css):
        sel, body = match.group(1), match.group(2)
        if "display" not in body:
            continue
        if "[open]" in sel or ":not([open])" in sel:
            continue
        # Descendant selectors contain whitespace after the dialog id.
        if re.match(r"^#registration-dialog(?:\[[^\]]+\])?(?::[a-zA-Z()-]+)?$", sel):
            bad.append(f"{sel} {{{body.strip()[:80]}}}")
    assert not bad, bad
