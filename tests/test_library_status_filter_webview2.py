"""WebView2: slim library status menu + legacy value reset."""
from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
from pathlib import Path
from uuid import uuid4

import pytest

from core.db_manager import DatabaseManager

REPO = Path(__file__).resolve().parents[1]
EVIDENCE = REPO / "_tmp" / "agent_runs" / "library_status_filter" / "webview2"
HOST_DIR = EVIDENCE / "host"


def _not_verified(reason: str) -> None:
    pytest.fail(f"NOT VERIFIED: WebView2 library status filter unavailable — {reason}")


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
    data = root / "data"
    data.mkdir(parents=True)
    (root / "mod").mkdir(exist_ok=True)
    db = DatabaseManager(data / "mod_manager.db")
    db._conn.execute(
        "INSERT INTO games(app_id,name,updated_at) VALUES(42,'Filter Game','2026-01-01')"
    )
    rows = [
        (17, "deployed", 1, "healthy", "Deployed Mod"),
        (18, "not_deployed", 1, "healthy", "Undeployed Mod"),
        (19, "not_deployed", 1, "content_missing", "Missing Mod"),
        (20, "deployed", 0, "healthy", "Disabled Mod"),
    ]
    for mod_id, deploy, enabled, content, title in rows:
        db._conn.execute(
            "INSERT INTO mods(mod_id,app_id,internal_id,workspace_id,title,updated_at,"
            "local_size_bytes,local_size_status,type_id,deploy_status,enabled,content_status) "
            "VALUES(?,?,?,?,?,'2026-01-01',0,'ok',3,?,?,?)",
            (mod_id, 42, str(uuid4()), f"ws-{mod_id}", title, deploy, enabled, content),
        )
    db._conn.commit()
    db.close()
    (data / "mod_types.json").write_text(
        json.dumps({"games": {"42": {"types": [{"id": 3, "name": "Type"}]}}}),
        encoding="utf-8",
    )


def test_library_status_filter_menu_and_legacy_reset(tmp_path: Path):
    _ensure_host()
    if EVIDENCE.exists():
        shutil.rmtree(EVIDENCE, ignore_errors=True)
    EVIDENCE.mkdir(parents=True, exist_ok=True)
    sandbox = tmp_path / "sandbox"
    _seed(sandbox)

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
            str(sandbox),
            "--writable",
            "--evidence",
            str(EVIDENCE),
            "--probe",
            "--scenario",
            "library-status-filter",
            "--user-data",
            str(tmp_path / "wv2-status"),
            "--client-width",
            "1280",
            "--client-height",
            "720",
        ],
        cwd=str(REPO),
        env=env,
        timeout=300,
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
        pytest.fail("library-status-filter probe.json missing:\n" + combined[-4000:])
    probe = json.loads(probe_path.read_text(encoding="utf-8"))
    scenario = probe.get("scenario") or {}
    assert probe.get("ok") is True, scenario
    assert scenario.get("ok") is True, scenario
    summary = scenario.get("summary") or {}
    assert summary.get("menuOk") is True, summary
    assert summary.get("legacyReset") is True, summary
    counts = summary.get("counts") or {}
    assert int(counts.get("all") or 0) >= 4, counts
    assert int(counts.get("deployed") or 0) >= 1, counts
    assert int(counts.get("undeployed") or 0) >= 1, counts
    assert int(counts.get("content_missing") or 0) >= 1, counts
    assert int(counts.get("disabled") or 0) >= 1, counts
    assert (EVIDENCE / "scenes" / "library_status_filter.png").is_file()
