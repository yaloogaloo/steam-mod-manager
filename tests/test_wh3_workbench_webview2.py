"""WebView2 read-only WH3 workbench: no false Junction auth warnings."""
from __future__ import annotations

import hashlib
import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[1]
EVIDENCE = REPO / "_tmp" / "agent_runs" / "wh3_junction_probe_fix" / "webview2"
HOST_DIR = EVIDENCE / "host"
WH3_JSON = REPO / "config" / "load_order" / "wh3.json"
DB = REPO / "data" / "mod_manager.db"


def _sha(path: Path) -> str | None:
    if not path.is_file():
        return None
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _not_verified(reason: str) -> None:
    pytest.fail(f"NOT VERIFIED: WebView2 WH3 workbench unavailable — {reason}")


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


def test_wh3_workbench_no_junction_false_warnings(tmp_path: Path):
    _ensure_host()
    before = {
        "wh3_json": _sha(WH3_JSON),
        "db": _sha(DB),
    }
    # used_mods path from DB
    import sqlite3

    uri = DB.resolve().as_uri() + "?mode=ro"
    conn = sqlite3.connect(uri, uri=True)
    install = conn.execute(
        "SELECT install_path FROM games WHERE app_id=1142710"
    ).fetchone()[0]
    conn.close()
    used = Path(install) / "used_mods.txt"
    before["used_mods"] = _sha(used)

    if EVIDENCE.exists():
        shutil.rmtree(EVIDENCE, ignore_errors=True)
    EVIDENCE.mkdir(parents=True, exist_ok=True)

    env = {**os.environ, "SMM_PYTHON": sys.executable, "SMM_WEBVIEW2_HOST_DIR": str(HOST_DIR)}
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
            "wh3-workbench",
            "--user-data",
            str(tmp_path / "wv2-wh3"),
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
        json.dumps({"returncode": completed.returncode, "tail": combined[-4000:]}, ensure_ascii=False, indent=2),
        encoding="utf-8",
    )
    if not probe_path.is_file():
        lower = combined.lower()
        if any(t in lower for t in ("dotnet", "webview2", "smmdesktop", "cannot build")):
            _not_verified(combined[-4000:])
        pytest.fail("wh3-workbench probe.json missing:\n" + combined[-4000:])
    probe = json.loads(probe_path.read_text(encoding="utf-8"))
    scenario = probe.get("scenario") or {}
    assert probe.get("ok") is True, scenario
    assert scenario.get("ok") is True, scenario
    summary = scenario.get("summary") or {}
    assert int(summary.get("rowCount") or 0) >= 40, summary
    assert int(summary.get("authWarnCount") or 0) == 0, summary
    assert int(summary.get("domWarn") or 0) == 0, summary
    assert (EVIDENCE / "scenes" / "wh3_workbench_order.png").is_file()

    after = {
        "wh3_json": _sha(WH3_JSON),
        "db": _sha(DB),
        "used_mods": _sha(used),
    }
    assert before == after, {"before": before, "after": after}
