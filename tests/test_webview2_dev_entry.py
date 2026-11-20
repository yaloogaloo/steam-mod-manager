"""Development entry: python main.py (default WebView2) uses live repo + venv Python."""
from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

import main as smm_main
from desktop import webview2_dev_launch as launch
from tests.helpers.isolated_library_sandbox import seed_isolated_library

REPO = Path(__file__).resolve().parents[1]
EVIDENCE = REPO / "_tmp" / "agent_runs" / "webview2_dev" / "evidence"


def test_default_host_is_webview2():
    args, unknown = smm_main.build_parser().parse_known_args([])
    assert args.host == "webview2"
    assert unknown == []


def test_explicit_webview2_host_matches_default():
    default_args, _ = smm_main.build_parser().parse_known_args([])
    explicit_args, _ = smm_main.build_parser().parse_known_args(["--host", "webview2"])
    assert default_args.host == explicit_args.host == "webview2"


def test_build_host_argv_prefers_repo_and_venv_python(tmp_path):
    python = Path(sys.executable).resolve()
    argv = launch.build_host_argv(
        python_exe=python,
        repo_root=REPO,
        isolated_root=tmp_path,
        writable=True,
        evidence=tmp_path / "ev",
    )
    assert "--repo" in argv and str(REPO.resolve()) in argv
    assert "--python" in argv and str(python) in argv
    assert "--isolated-root" in argv
    assert "--writable" in argv
    assert "--allow-production" not in argv


def test_build_host_argv_daily_production_admits_writes():
    """Bare python main.py daily path admits production via --allow-production to host."""
    argv = launch.build_host_argv(
        python_exe=sys.executable,
        repo_root=REPO,
        allow_production=True,
    )
    assert "--allow-production" in argv
    assert "--isolated-root" not in argv
    assert "--writable" not in argv


def test_build_host_argv_read_only_preview_omits_production_admit():
    argv = launch.build_host_argv(
        python_exe=sys.executable,
        repo_root=REPO,
        allow_production=False,
        read_only=True,
    )
    assert "--allow-production" not in argv
    assert "--isolated-root" not in argv


def test_install_paths_prefers_explicit_repo():
    text = (REPO / "desktop" / "webview2_host" / "InstallPaths.cs").read_text(encoding="utf-8")
    prefer = text.index("Explicit --repo always wins")
    bundled = text.index("AppContext.BaseDirectory", prefer)
    assert prefer < bundled


def test_main_webview2_entry_boots_live_repo_sources(tmp_path):
    sandbox = tmp_path / "sandbox"
    seed_isolated_library(sandbox)
    evidence = EVIDENCE
    evidence.mkdir(parents=True, exist_ok=True)
    for name in ("probe.json", "host-lifecycle.jsonl", "python-backend.log", "library.png"):
        path = evidence / name
        if path.exists():
            path.unlink()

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
            str(evidence),
            "--probe",
        ],
        cwd=str(REPO),
        env={**os.environ, "SMM_PYTHON": sys.executable},
        timeout=180,
        check=False,
        capture_output=True,
        text=True,
    )

    probe_path = evidence / "probe.json"
    assert probe_path.is_file(), completed.stdout + "\n" + completed.stderr
    probe = json.loads(probe_path.read_text(encoding="utf-8"))
    assert probe.get("ok") is True, probe
    bootstrap = probe["bootstrap"]
    assert bootstrap["href"].startswith("https://smm.local/")
    assert bootstrap["assets"] >= 1
    assert completed.returncode == 0

    python_pid = probe.get("pythonPid")
    if python_pid:
        import ctypes
        from ctypes import wintypes

        handle = ctypes.windll.kernel32.OpenProcess(0x1000, False, int(python_pid))
        if handle:
            code = wintypes.DWORD()
            ctypes.windll.kernel32.GetExitCodeProcess(handle, ctypes.byref(code))
            ctypes.windll.kernel32.CloseHandle(handle)
            # 259 = STILL_ACTIVE
            assert code.value != 259, f"orphan backend still running pid={python_pid}"

    lifecycle = (evidence / "host-lifecycle.jsonl").read_text(encoding="utf-8")
    root_rows = [json.loads(line) for line in lifecycle.splitlines() if '"resource-root"' in line]
    assert root_rows, lifecycle[-2000:]
    detail = str(root_rows[-1].get("detail") or "")
    assert Path(detail).resolve() == REPO.resolve(), root_rows[-1]
    backend = Path(str(root_rows[-1].get("backend") or root_rows[-1].get("python") or "")).resolve()
    assert backend == Path(sys.executable).resolve(), root_rows[-1]

    start_rows = [json.loads(line) for line in lifecycle.splitlines() if '"python-start"' in line]
    assert start_rows and start_rows[-1].get("detail") == "python-module", start_rows

    assembled = evidence / "webview2_profile" / "assembled" / "index.html"
    assert assembled.is_file(), assembled
    html = assembled.read_text(encoding="utf-8")
    # Assembled from repository frontend/web, not a stale install snapshot.
    assert "chrome.webview" in html
    assert "qrc:///qtwebchannel/qwebchannel.js" not in html
    app_js = (REPO / "frontend" / "web" / "app.js").read_text(encoding="utf-8")
    needle = "function rpc("
    assert needle in app_js
    assert needle in html

    backend_log = (evidence / "python-backend.log").read_text(encoding="utf-8")
    assert "writable=True production=False" in backend_log
    assert str(REPO / "data" / "mod_manager.db") not in backend_log
