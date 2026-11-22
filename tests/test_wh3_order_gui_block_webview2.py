"""Official WPF+WebView2: order-save delay must not freeze the host UI thread."""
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
EVIDENCE = REPO / "_tmp" / "agent_runs" / "wh3_order_gui_block" / "webview2"
HOST_DIR = EVIDENCE / "host"


def _not_verified(reason: str) -> None:
    pytest.fail(f"NOT VERIFIED: WebView2 WH3 GUI-block probe unavailable — {reason}")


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


def test_wh3_order_gui_block_webview2(tmp_path: Path):
    _ensure_host()
    root = tmp_path / "sandbox"
    initialize(root, count=43)
    if EVIDENCE.exists():
        shutil.rmtree(EVIDENCE, ignore_errors=True)
    EVIDENCE.mkdir(parents=True, exist_ok=True)

    prod_wh3 = REPO / "config" / "load_order" / "wh3.json"
    before_mtime = prod_wh3.stat().st_mtime if prod_wh3.is_file() else None

    env = {
        **os.environ,
        "SMM_PYTHON": sys.executable,
        "SMM_WEBVIEW2_HOST_DIR": str(HOST_DIR),
        # Artificial Bridge delay in isolated runtime only (refused when production=True).
        "SMM_PROBE_ORDER_SAVE_DELAY_MS": "2000",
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
            "wh3-order-gui-block",
            "--user-data",
            str(tmp_path / "wv2-gui-block"),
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
        pytest.fail("wh3-order-gui-block probe.json missing:\n" + combined[-4000:])

    probe = json.loads(probe_path.read_text(encoding="utf-8"))
    scenario = probe.get("scenario") or {}
    (EVIDENCE / "scenario.json").write_text(
        json.dumps(scenario, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    assert probe.get("ok") is True, scenario
    assert scenario.get("ok") is True, scenario
    checks = scenario.get("checks") or {}
    for key in (
        "uiResponsive",
        "noEarlySaved",
        "midSaving",
        "midFileUnchanged",
        "fileMatches",
        "secondReorderSaved",
        "versionChanged",
    ):
        assert checks.get(key) is True, {"key": key, "checks": checks, "scenario": scenario}

    timing = scenario.get("timing") or {}
    assert float(timing.get("jsHeartbeatMaxGapMs") or 9999) < 500, timing
    assert float(timing.get("wpfHeartbeatMaxGapMs") or 9999) < 500, timing
    assert float(timing.get("clickToSettleMs") or 0) >= 1800, timing

    if before_mtime is not None and prod_wh3.is_file():
        assert prod_wh3.stat().st_mtime == before_mtime
