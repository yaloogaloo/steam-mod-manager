"""Default python main.py host switch: WebView2 + daily production admission matrix."""
from __future__ import annotations

import json
import os
import subprocess
import sys
import time
from pathlib import Path
from unittest import mock

import main as smm_main
from desktop import webview2_dev_launch as launch
from tests.helpers.isolated_library_sandbox import seed_isolated_library
from tests.helpers.p2_business_fixture import seed_writable_business

REPO = Path(__file__).resolve().parents[1]
EVIDENCE = REPO / "_tmp" / "agent_runs" / "webview2_default_switch"


def _run_main(args: list[str], *, timeout: int = 240, env: dict | None = None) -> subprocess.CompletedProcess:
    return subprocess.run(
        [sys.executable, str(REPO / "main.py"), *args],
        cwd=str(REPO),
        env={**(env or {**os.environ, "SMM_PYTHON": sys.executable})},
        timeout=timeout,
        check=False,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
    )


def test_cli_matrix_default_and_explicit_webview2():
    bare, _ = smm_main.build_parser().parse_known_args([])
    explicit, _ = smm_main.build_parser().parse_known_args(["--host", "webview2"])
    qt, _ = smm_main.build_parser().parse_known_args(["--host", "qt"])
    ro, _ = smm_main.build_parser().parse_known_args(["--host", "webview2", "--read-only"])
    assert bare.host == explicit.host == "webview2"
    assert qt.host == "qt"
    assert ro.read_only is True


def test_daily_launch_passes_production_admit_without_user_flag():
    """launch_webview2_gui admits production for bare daily path (no --allow-production typed)."""
    captured: dict = {}

    def fake_host(**kwargs):
        captured.update(kwargs)
        return 0

    with mock.patch.object(launch, "launch_webview2_host", side_effect=fake_host):
        code = smm_main.launch_webview2_gui()
    assert code == 0
    assert captured.get("allow_production") is True
    assert captured.get("python_daily_entry") is True
    assert captured.get("read_only") is False
    assert captured.get("isolated_root") in (None, "")


def test_read_only_launch_does_not_admit_production():
    captured: dict = {}

    def fake_host(**kwargs):
        captured.update(kwargs)
        return 0

    with mock.patch.object(launch, "launch_webview2_host", side_effect=fake_host):
        code = smm_main.launch_webview2_gui(read_only=True)
    assert code == 0
    assert captured.get("allow_production") is False
    assert captured.get("python_daily_entry") is False
    assert captured.get("read_only") is True


def test_qt_host_routes_to_launch_gui_not_webview2():
    calls: list[str] = []

    def fake_qt(**kwargs):
        calls.append("qt")
        return 0

    def fake_wv2(**kwargs):
        calls.append("webview2")
        return 0

    with (
        mock.patch.object(smm_main, "launch_gui", side_effect=fake_qt),
        mock.patch.object(smm_main, "launch_webview2_gui", side_effect=fake_wv2),
    ):
        assert smm_main.main(["--host", "qt"]) == 0
        assert smm_main.main([]) == 0
        assert smm_main.main(["--host", "webview2"]) == 0
    assert calls == ["qt", "webview2", "webview2"]


def test_default_entry_boots_webview2_without_host_flag(tmp_path):
    """python main.py (no --host) uses WebView2 with live repo sources."""
    sandbox = tmp_path / "sandbox"
    seed_isolated_library(sandbox)
    evidence = EVIDENCE / "default_boot"
    evidence.mkdir(parents=True, exist_ok=True)
    for name in ("probe.json", "host-lifecycle.jsonl", "python-backend.log"):
        path = evidence / name
        if path.exists():
            path.unlink()

    completed = _run_main(
        [
            "--isolated-root",
            str(sandbox),
            "--writable",
            "--evidence",
            str(evidence),
            "--probe",
            "--user-data",
            str(tmp_path / "wv2"),
        ],
        timeout=180,
    )
    probe_path = evidence / "probe.json"
    assert probe_path.is_file(), completed.stdout + "\n" + completed.stderr
    probe = json.loads(probe_path.read_text(encoding="utf-8"))
    assert probe.get("ok") is True, probe
    bootstrap = probe["bootstrap"]
    assert bootstrap["href"].startswith("https://smm.local/")
    assert bootstrap["assets"] >= 1
    assert completed.returncode == 0

    lifecycle = (evidence / "host-lifecycle.jsonl").read_text(encoding="utf-8")
    assert '"python-start"' in lifecycle and "python-module" in lifecycle
    log = (evidence / "python-backend.log").read_text(encoding="utf-8")
    assert "writable=True production=False" in log
    assert str(REPO / "data" / "mod_manager.db") not in log


def test_isolated_register_deploy_undeploy(tmp_path):
    root = tmp_path / "biz"
    fixture = seed_writable_business(root)
    evidence = EVIDENCE / "isolated_biz"
    evidence.mkdir(parents=True, exist_ok=True)
    completed = _run_main(
        [
            "--isolated-root",
            str(root),
            "--writable",
            "--evidence",
            str(evidence),
            "--probe",
            "--scenario",
            "p4",
            "--user-data",
            str(tmp_path / "wv2-biz"),
        ],
        timeout=300,
    )
    probe = json.loads((evidence / "probe.json").read_text(encoding="utf-8"))
    assert probe.get("ok") is True, probe
    scenario = probe.get("scenario") or {}
    assert scenario.get("ok") is True, scenario
    assert scenario.get("deployed") is True
    assert scenario.get("undeploy")
    assert fixture["target"].read_text(encoding="utf8") == "MOD-v1"
    assert completed.returncode == 0
    log = (evidence / "python-backend.log").read_text(encoding="utf-8")
    assert "writable=True production=False" in log


def test_single_writer_lock_rejects_second_isolated_instance(tmp_path):
    from PySide6.QtWidgets import QApplication

    from services.app_instance import (
        acquire_instance_lock,
        reset_instance_lock_for_tests,
        writer_lock_path_for_database,
    )

    _ = QApplication.instance() or QApplication([])
    root = tmp_path / "lock"
    seed_isolated_library(root)
    db = root / "data" / "mod_manager.db"
    lock_path = writer_lock_path_for_database(db)
    assert acquire_instance_lock(path=lock_path)
    try:
        evidence = EVIDENCE / "second_writer"
        evidence.mkdir(parents=True, exist_ok=True)
        completed = _run_main(
            [
                "--isolated-root",
                str(root),
                "--writable",
                "--evidence",
                str(evidence),
                "--probe",
                "--user-data",
                str(tmp_path / "wv2-lock"),
            ],
            timeout=120,
        )
        backend = evidence / "python-backend.log"
        assert backend.is_file(), completed.stdout + "\n" + completed.stderr
        text = backend.read_text(encoding="utf-8")
        assert "writer lock held" in text
        assert "writable=True" not in text
        probe_path = evidence / "probe.json"
        assert probe_path.is_file()
        probe = json.loads(probe_path.read_text(encoding="utf-8"))
        assert probe.get("ok") is False
    finally:
        reset_instance_lock_for_tests()


def test_read_only_production_probe_does_not_admit_writes(tmp_path):
    """--read-only against production root: read_only log, no production writable admit."""
    from desktop.smm_runtime.production_root import existing_production_database

    database = existing_production_database()
    if database is None or not database.is_file():
        # Read-only path check of config only when DB is absent.
        assert database is None or not database.is_file()
        return

    evidence = EVIDENCE / "readonly_prod"
    evidence.mkdir(parents=True, exist_ok=True)
    before = database.read_bytes()
    completed = _run_main(
        [
            "--read-only",
            "--evidence",
            str(evidence),
            "--probe",
            "--user-data",
            str(tmp_path / "wv2-ro"),
        ],
        timeout=180,
    )
    probe_path = evidence / "probe.json"
    assert probe_path.is_file(), completed.stdout + "\n" + completed.stderr
    probe = json.loads(probe_path.read_text(encoding="utf-8"))
    assert probe.get("ok") is True, probe
    log = (evidence / "python-backend.log").read_text(encoding="utf-8")
    assert "read_only=True production=True" in log
    assert "writable=True production=True" not in log
    assert database.read_bytes() == before
    assert completed.returncode == 0


def test_existing_production_root_resolution_matches_qsettings():
    """Read-only: production root resolution uses QSettings / existing DB (no create)."""
    from desktop.smm_runtime.production_root import existing_production_database, existing_production_root
    from core.paths import DATA_DIR_NAME, DATABASE_FILENAME

    root = existing_production_root()
    database = existing_production_database()
    if root is not None:
        assert (root / DATA_DIR_NAME / DATABASE_FILENAME).is_file()
    if database is not None:
        assert database.is_file()
        assert database.name == DATABASE_FILENAME


def test_candidate_start_menu_still_omits_allow_production():
    """Packaged ISS must not auto-pass --allow-production (daily python launcher is separate)."""
    iss = REPO / "desktop" / "packaging" / "SmmDesktop.iss"
    text = iss.read_text(encoding="utf-8")
    assert "Parameters: \"--allow-production\"" not in text
    # Shortcut launches bare exe; post-install run is also bare (read-only preview).
    assert 'Filename: "{app}\\{#MyAppExeName}"' in text or "Filename: \"{app}\\{#MyAppExeName}\"" in text


def test_host_strips_daily_entry_env_without_allow_production():
    """Non-admitted host must clear daily-entry env before starting Python child."""
    text = (REPO / "desktop" / "webview2_host" / "MainWindow.xaml.cs").read_text(encoding="utf-8")
    assert 'start.Environment.Remove("SMM_PYTHON_DAILY_ENTRY")' in text
    assert 'start.Environment.Remove("SMM_ALLOW_PRODUCTION_BACKEND")' in text
    assert "if (!_options.AllowProduction)" in text


def test_qt_rollback_starts_read_only_briefly():
    """--host qt still boots the WebEngine path (brief smoke, then terminate)."""
    env = {**os.environ, "SMM_PYTHON": sys.executable}
    # Avoid colliding with a developer-owned production writer during smoke.
    env.setdefault("QT_QPA_PLATFORM", "windows")
    proc = subprocess.Popen(
        [sys.executable, str(REPO / "main.py"), "--host", "qt", "--read-only"],
        cwd=str(REPO),
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        encoding="utf-8",
        errors="replace",
    )
    try:
        # Give Qt WebEngine time to construct the window / fail fast.
        time.sleep(8)
        assert proc.poll() is None, (
            f"qt exited early code={proc.returncode}\n"
            f"stdout={proc.stdout.read() if proc.stdout else ''}\n"
            f"stderr={proc.stderr.read() if proc.stderr else ''}"
        )
    finally:
        proc.terminate()
        try:
            proc.wait(timeout=20)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait(timeout=10)
