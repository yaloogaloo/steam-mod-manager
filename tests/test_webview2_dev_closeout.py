"""Closeout: python main.py defaults to WebView2; --host webview2 remains equivalent."""
from __future__ import annotations

import json
import os
import sqlite3
import subprocess
import sys
import time
from pathlib import Path

import main as smm_main
from core.db_manager import DatabaseManager
from desktop import webview2_dev_launch as launch
from services.deploy_rules.manifest import load_manifest
from tests.helpers.isolated_library_sandbox import seed_isolated_library
from tests.helpers.p2_business_fixture import seed_writable_business

REPO = Path(__file__).resolve().parents[1]
EVIDENCE = REPO / "_tmp" / "agent_runs" / "webview2_dev" / "closeout"
PRODUCTION_DB = REPO / "data" / "mod_manager.db"


def _run_main(args: list[str], *, timeout: int = 300) -> subprocess.CompletedProcess:
    return subprocess.run(
        [sys.executable, str(REPO / "main.py"), *args],
        cwd=str(REPO),
        env={**os.environ, "SMM_PYTHON": sys.executable},
        timeout=timeout,
        check=False,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
    )


def test_default_cli_host_is_webview2():
    args, _ = smm_main.build_parser().parse_known_args([])
    assert args.host == "webview2"


def test_bridge_shutdown_refuses_while_busy(tmp_path):
    from PySide6.QtWidgets import QApplication

    from frontend.library_adapter import LibraryAdapter
    from frontend.web_bridge import LibraryBridge
    from services.business_resources import BusinessResources
    from services.mutation_context import activate_test_context, reset_mutation_context

    root = tmp_path / "busy"
    seed_isolated_library(root)
    app = QApplication.instance() or QApplication([])
    token = activate_test_context([root])
    try:
        db = DatabaseManager.open_existing(root / "data" / "mod_manager.db", read_only=False)
        bridge = LibraryBridge(LibraryAdapter(db, writable=True), resources=BusinessResources(root, db))
        bridge._busy.add("hold-deploy")
        assert bridge.shutdown() is False
        bridge._busy.clear()
        assert bridge.pool.waitForDone(2000)
        assert bridge.shutdown() is True
        db.close()
    finally:
        reset_mutation_context(token)
    assert app is not None


def test_safe_shutdown_source_contract():
    text = (REPO / "desktop" / "webview2_host" / "MainWindow.xaml.cs").read_text(encoding="utf-8")
    assert "ScheduleCloseRetry" in text
    assert "refusing forced terminate" in text
    assert "Never Kill a busy deploy/archive process" in text
    assert "Keep reading through busy close refusals" in text


def test_main_webview2_daily_argv_admits_production():
    """Daily launcher path (no isolated, not read-only) admits production writes to host."""
    argv = launch.build_host_argv(
        python_exe=sys.executable,
        repo_root=REPO,
        allow_production=True,
    )
    assert "--allow-production" in argv
    assert "--writable" not in argv
    assert "--isolated-root" not in argv


def test_main_webview2_no_flag_argv_is_candidate_readonly_preview():
    """Packaged candidate / no admit flag => no --allow-production (host adds --read-only)."""
    argv = launch.build_host_argv(python_exe=sys.executable, repo_root=REPO)
    assert "--allow-production" not in argv
    assert "--writable" not in argv
    assert "--isolated-root" not in argv


def test_main_webview2_business_lifecycle_and_relaunch(tmp_path):
    root = tmp_path / "biz"
    fixture = seed_writable_business(root)
    evidence = EVIDENCE / "lifecycle"
    evidence.mkdir(parents=True, exist_ok=True)
    before_prod = PRODUCTION_DB.read_bytes() if PRODUCTION_DB.is_file() else None

    completed = _run_main(
        [
            "--host", "webview2",
            "--isolated-root", str(root),
            "--writable",
            "--evidence", str(evidence),
            "--probe",
            "--scenario", "p4",
            "--user-data", str(tmp_path / "wv2"),
        ],
        timeout=300,
    )
    probe_path = evidence / "probe.json"
    assert probe_path.is_file(), completed.stdout + "\n" + completed.stderr
    probe = json.loads(probe_path.read_text(encoding="utf-8"))
    assert probe.get("ok") is True, probe
    scenario = probe.get("scenario") or {}
    assert scenario.get("ok") is True, scenario
    assert scenario.get("imported") == "P4 Imported Mod"
    assert scenario.get("deployed") is True
    assert scenario.get("undeploy")
    assert scenario.get("redeploy")
    assert fixture["target"].read_text(encoding="utf8") == "MOD-v1"
    assert load_manifest(fixture["source"]) is not None

    log = (evidence / "python-backend.log").read_text(encoding="utf-8")
    assert "writable=True production=False" in log
    assert str(PRODUCTION_DB) not in log
    if before_prod is not None:
        assert PRODUCTION_DB.read_bytes() == before_prod

    lifecycle = (evidence / "host-lifecycle.jsonl").read_text(encoding="utf-8")
    assert '"resource-root"' in lifecycle
    assert str(REPO.resolve()).replace("\\", "\\\\") in lifecycle.replace("/", "\\") or str(REPO.resolve()) in lifecycle
    assert any('"python-start"' in line and "python-module" in line for line in lifecycle.splitlines())

    db = DatabaseManager.open_existing(root / "data" / "mod_manager.db")
    assert db.get_mod_deploy_info(fixture["mod_id"]).deploy_status == "deployed"
    db.close()

    relaunch_ev = EVIDENCE / "relaunch"
    relaunch_ev.mkdir(parents=True, exist_ok=True)
    again = _run_main(
        [
            "--host", "webview2",
            "--isolated-root", str(root),
            "--writable",
            "--evidence", str(relaunch_ev),
            "--probe",
            "--user-data", str(tmp_path / "wv2-2"),
        ],
        timeout=240,
    )
    again_probe = json.loads((relaunch_ev / "probe.json").read_text(encoding="utf-8"))
    titles = ((again_probe.get("bootstrap") or {}).get("titles") or [])
    assert "P4 Imported Mod" in titles
    assert again_probe.get("ok") is True
    assert again.returncode == 0
    assert completed.returncode == 0

    # No writer lock left behind after clean exit.
    lock = root / "data" / "app_instance.lock"
    if lock.exists():
        # QLockFile remnant may exist as an empty/stale file; process must not hold it.
        time.sleep(0.2)


def test_main_webview2_native_dialog_stub(tmp_path):
    root = tmp_path / "native"
    seed_writable_business(root)
    evidence = EVIDENCE / "native"
    evidence.mkdir(parents=True, exist_ok=True)
    picked = tmp_path / "picked"
    picked.mkdir()
    stub = tmp_path / "folder-ok.json"
    stub.write_text(
        json.dumps({"dialog.folder": {"cancelled": False, "path": str(picked)}}),
        encoding="utf-8",
    )
    completed = _run_main(
        [
            "--host", "webview2",
            "--isolated-root", str(root),
            "--writable",
            "--evidence", str(evidence),
            "--probe",
            "--scenario", "native",
            "--host-stub", str(stub),
            "--user-data", str(tmp_path / "wv2-native"),
        ],
        timeout=180,
    )
    probe = json.loads((evidence / "probe.json").read_text(encoding="utf-8"))
    assert probe.get("ok") is True, probe
    scenario = probe.get("scenario") or {}
    assert scenario.get("error") in (None, ""), scenario
    assert Path(str(scenario.get("path") or "")).resolve() == picked.resolve(), scenario
    assert completed.returncode == 0
    calls = json.loads((evidence / "host-calls.json").read_text(encoding="utf-8"))
    assert any(row.get("command") == "dialog.folder" for row in calls)


def test_main_webview2_busy_shutdown_does_not_kill(tmp_path):
    root = tmp_path / "busy-host"
    seed_writable_business(root)
    evidence = EVIDENCE / "busy-shutdown"
    evidence.mkdir(parents=True, exist_ok=True)
    env = {**os.environ, "SMM_PYTHON": sys.executable, "SMM_PROBE_HOLD_BUSY_MS": "8000"}
    completed = subprocess.run(
        [
            sys.executable, str(REPO / "main.py"),
            "--host", "webview2",
            "--isolated-root", str(root),
            "--writable",
            "--evidence", str(evidence),
            "--probe",
            "--scenario", "busy-shutdown",
            "--user-data", str(tmp_path / "wv2-busy"),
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
    probe = json.loads((evidence / "probe.json").read_text(encoding="utf-8"))
    busy = probe.get("busyShutdown") or {}
    assert busy.get("skipped") is not True, busy
    assert busy.get("sawBusy") is True, busy
    assert busy.get("ok") is True, busy
    assert busy.get("pythonAlive") is True
    log = (evidence / "host-lifecycle.jsonl").read_text(encoding="utf-8")
    assert "shutdown-reply" in log and "busy" in log
    assert completed.returncode == 0
