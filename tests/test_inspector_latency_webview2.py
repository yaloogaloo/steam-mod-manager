"""WebView2: Inspector first paint uses local preview; rapid switch stays coherent."""
from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[1]
EVIDENCE = REPO / "_tmp" / "agent_runs" / "inspector_click_latency" / "webview2"
HOST_DIR = EVIDENCE / "host"


def _not_verified(reason: str) -> None:
    pytest.fail(f"NOT VERIFIED: WebView2 inspector latency unavailable — {reason}")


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


def test_inspector_first_paint_and_rapid_switch(tmp_path: Path):
    _ensure_host()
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
            "--read-only",
            "--evidence",
            str(EVIDENCE),
            "--probe",
            "--scenario",
            "inspector-latency",
            "--user-data",
            str(tmp_path / "wv2-insp"),
            "--client-width",
            "1728",
            "--client-height",
            "891",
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
    probe_path = EVIDENCE / "probe.json"
    combined = (completed.stdout or "") + "\n" + (completed.stderr or "")
    (EVIDENCE / "acceptance-summary.json").write_text(
        json.dumps(
            {"returncode": completed.returncode, "tail": combined[-4000:]},
            ensure_ascii=False,
            indent=2,
        ),
        encoding="utf-8",
    )
    if not probe_path.is_file():
        lower = combined.lower()
        if any(t in lower for t in ("dotnet", "webview2", "smmdesktop", "cannot build")):
            _not_verified(combined[-4000:])
        pytest.fail("inspector-latency probe.json missing:\n" + combined[-4000:])
    probe = json.loads(probe_path.read_text(encoding="utf-8"))
    scenario = probe.get("scenario") or {}
    assert probe.get("ok") is True, scenario
    assert scenario.get("ok") is True, scenario
    summary = scenario.get("summary") or {}
    assert summary.get("firstHasDesc") is True, summary
    assert summary.get("rapidOk") is True, summary
    assert summary.get("waitTextFinal") is False, summary
    # First paint should not wait on full verified detail in the common case.
    first = float(summary.get("firstPaintMs") or -1)
    verified = float(summary.get("verifiedMs") or -1)
    assert first >= 0, summary
    if verified >= 0:
        assert first <= verified + 5, summary
    assert (EVIDENCE / "scenes" / "inspector_latency.png").is_file()
