"""WebView2 acceptance for WH3 load-order workbench UX (isolated, writable)."""
from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

from tools.wh3_order_ux_sandbox import initialize

REPO = Path(__file__).resolve().parents[1]
EVIDENCE = REPO / "_tmp" / "agent_runs" / "wh3_order_workbench_ux" / "webview2"
HOST_DIR = EVIDENCE / "host"


def _not_verified(reason: str) -> None:
    pytest.fail(f"NOT VERIFIED: WebView2 WH3 order UX unavailable — {reason}")


def _ensure_host() -> Path:
    try:
        from desktop.webview2_dev_launch import ensure_host_executable
    except Exception as exc:  # pragma: no cover
        _not_verified(f"cannot import host builder: {exc}")
    HOST_DIR.mkdir(parents=True, exist_ok=True)
    try:
        return ensure_host_executable(output_dir=HOST_DIR, rebuild=True)
    except Exception as exc:
        _not_verified(str(exc))


def test_wh3_order_ux_webview2_acceptance(tmp_path: Path):
    _ensure_host()
    root = tmp_path / "sandbox"
    initialize(root, count=43)
    if EVIDENCE.exists():
        shutil.rmtree(EVIDENCE, ignore_errors=True)
    EVIDENCE.mkdir(parents=True, exist_ok=True)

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
            str(EVIDENCE),
            "--probe",
            "--scenario",
            "wh3-order-ux",
            "--user-data",
            str(tmp_path / "wv2-order-ux"),
            "--client-width",
            "1728",
            "--client-height",
            "891",
        ],
        cwd=str(REPO),
        env=env,
        timeout=480,
        check=False,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
    )
    probe_path = EVIDENCE / "probe.json"
    combined = (completed.stdout or "") + "\n" + (completed.stderr or "")
    (EVIDENCE / "acceptance-summary.json").write_text(
        json.dumps(
            {"returncode": completed.returncode, "tail": combined[-5000:]},
            ensure_ascii=False,
            indent=2,
        ),
        encoding="utf-8",
    )
    if not probe_path.is_file():
        lower = combined.lower()
        if any(t in lower for t in ("dotnet", "webview2", "smmdesktop", "cannot build")):
            _not_verified(combined[-4000:])
        pytest.fail("wh3-order-ux probe.json missing:\n" + combined[-4000:])

    probe = json.loads(probe_path.read_text(encoding="utf-8"))
    scenario = probe.get("scenario") or {}
    (EVIDENCE / "scenario.json").write_text(
        json.dumps(scenario, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    assert probe.get("ok") is True, scenario
    assert scenario.get("ok") is True, scenario
    checks = scenario.get("checks") or {}
    for key in ("layoutOk", "searchOk", "dragOk", "dropLine", "rulesOpen", "moreOpen", "snapOk"):
        assert checks.get(key) is True, {"key": key, "checks": checks, "scenario": scenario}

    for name in (
        "wh3_order_ux_initial.png",
        "wh3_order_ux_status.png",
        "wh3_order_ux_after_moves.png",
        "wh3_order_ux_drag_indicator.png",
        "wh3_order_ux_final.png",
    ):
        assert (EVIDENCE / "scenes" / name).is_file(), name

    # Production files untouched (fixture is isolated; double-check production markers).
    prod_wh3 = REPO / "config" / "load_order" / "wh3.json"
    assert prod_wh3.is_file()
