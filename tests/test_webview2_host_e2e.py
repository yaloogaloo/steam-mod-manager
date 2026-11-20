"""Launch the real WPF + WebView2 host against an isolated SQLite library."""
from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

from tests.helpers.isolated_library_sandbox import seed_isolated_library

REPO = Path(__file__).resolve().parents[1]
EXE = REPO / "_tmp" / "agent_runs" / "webview2_p15" / "build" / "SmmDesktop.exe"
EVIDENCE = REPO / "_tmp" / "agent_runs" / "webview2_p15" / "evidence"


def test_wpf_host_bootstraps_isolated_library(tmp_path):
    assert EXE.is_file(), f"missing {EXE}"
    sandbox = tmp_path / "sandbox"
    seed_isolated_library(sandbox)
    evidence = EVIDENCE
    evidence.mkdir(parents=True, exist_ok=True)
    user_data = tmp_path / "webview2_profile"
    env = os.environ.copy()
    env["SMM_PYTHON"] = sys.executable
    env.pop("SMM_ALLOW_PRODUCTION_BACKEND", None)
    dotnet = str(REPO / "_tmp" / "tools" / "dotnet10")
    env["DOTNET_ROOT"] = dotnet
    env["DOTNET_MULTILEVEL_LOOKUP"] = "0"
    env["PATH"] = dotnet + os.pathsep + env.get("PATH", "")
    completed = subprocess.run(
        [
            str(EXE),
            "--isolated-root",
            str(sandbox),
            "--probe",
            "--evidence",
            str(evidence),
            "--user-data",
            str(user_data),
            "--python",
            sys.executable,
            "--repo",
            str(REPO),
        ],
        cwd=str(REPO),
        env=env,
        timeout=120,
        check=False,
        capture_output=True,
        text=True,
    )
    probe_path = evidence / "probe.json"
    assert probe_path.is_file(), completed.stdout + completed.stderr
    probe = json.loads(probe_path.read_text(encoding="utf-8"))
    assert probe.get("ok") is True, probe
    bootstrap = probe["bootstrap"]
    assert bootstrap["href"].startswith("https://smm.local/")
    assert bootstrap["games"] == 2
    assert bootstrap["assets"] >= 1
    assert "Alpha Mod" in bootstrap["titles"] or "Beta Mod" in bootstrap["titles"]
    assert probe["afterGameSwitch"]["assets"] >= 1
    assert probe["inspector"]["hidden"] is False
    assert probe["pages"]["custom"]["space"] == "custom"
    assert probe["pages"]["library"]["space"] == "library"
    assert probe["ipc"]["orderOk"] is True
    assert probe["ipc"]["events"] >= 20
    assert probe["source"] == "https://smm.local/index.html"
    hosts = set(probe["hosts"])
    remote = [host for host in hosts if host.startswith("http://") or (host.startswith("https://") and host != "https://smm.local")]
    assert not remote, hosts
    assert (evidence / "library.png").is_file()
    log = (evidence / "python-backend.log").read_text(encoding="utf-8")
    assert "read_only=True production=False" in log
    production = str(REPO / "data" / "mod_manager.db")
    assert production not in log
    assert completed.returncode == 0


def test_wpf_host_refuses_missing_isolated_database(tmp_path):
    assert EXE.is_file()
    sandbox = tmp_path / "empty"
    (sandbox / "data").mkdir(parents=True)
    evidence = tmp_path / "evidence-fail"
    env = os.environ.copy()
    env["SMM_PYTHON"] = sys.executable
    env.pop("SMM_ALLOW_PRODUCTION_BACKEND", None)
    dotnet = str(REPO / "_tmp" / "tools" / "dotnet10")
    env["DOTNET_ROOT"] = dotnet
    env["DOTNET_MULTILEVEL_LOOKUP"] = "0"
    env["PATH"] = dotnet + os.pathsep + env.get("PATH", "")
    completed = subprocess.run(
        [
            str(EXE),
            "--isolated-root",
            str(sandbox),
            "--probe",
            "--evidence",
            str(evidence),
            "--user-data",
            str(tmp_path / "wv2"),
            "--python",
            sys.executable,
            "--repo",
            str(REPO),
        ],
        cwd=str(REPO),
        env=env,
        timeout=60,
        check=False,
        capture_output=True,
        text=True,
    )
    probe = json.loads((evidence / "probe.json").read_text(encoding="utf-8"))
    assert probe.get("ok") is not True
    assert completed.returncode in (0, 1)
