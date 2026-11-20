"""P3 packaging contract: candidate artifacts, data roots, no production switch."""
from __future__ import annotations

import json
import os
import sqlite3
import subprocess
import sys
from pathlib import Path

import pytest

from core.db_manager import DatabaseManager
from services.deploy_rules.manifest import load_manifest
from tests.helpers.ipc_backend import IsolatedBackend
from tests.helpers.p2_business_fixture import seed_writable_business

REPO = Path(__file__).resolve().parents[1]
OUT = REPO / "_tmp" / "agent_runs" / "webview2_p3"
PAYLOAD = OUT / "payload"
RUNTIME = PAYLOAD / "SmmRuntime.exe"
HOST = PAYLOAD / "SmmDesktop.exe"
EVIDENCE = OUT / "evidence"
PRODUCTION_DB = (REPO / "data" / "mod_manager.db").resolve()
BC = Path(r"D:\Software\Bandzip\bc.exe")


def test_qt_entry_unchanged():
    main = (REPO / "main.py").read_text(encoding="utf-8")
    assert "QApplication" in main or "web_application" in main or "_run_gui" in main
    iss = (REPO / "desktop" / "packaging" / "SmmDesktop.iss").read_text(encoding="utf-8")
    assert "SMM 候选版" in iss
    assert "8E3C6A11-9C2F-4B7A-A1D4-0F6B2E9C7A31" in iss
    assert "SMM-WebView2-Candidate" in iss
    assert "UninstallDelete" not in iss
    assert "mod_manager.db" not in iss
    host = (REPO / "desktop" / "webview2_host" / "MainWindow.xaml.cs").read_text(encoding="utf-8")
    paths = (REPO / "desktop" / "webview2_host" / "InstallPaths.cs").read_text(encoding="utf-8")
    assert "SmmRuntime.exe" in paths
    assert "IsUnderProgramFiles" in paths
    assert "--allow-production" in host
    assert "--read-only" in host
    assert "Parameters: \"--allow-production\"" not in iss


def test_payload_does_not_embed_production_db():
    if not PAYLOAD.is_dir():
        pytest.skip("P3 payload not built")
    dbs = list(PAYLOAD.rglob("mod_manager.db"))
    assert dbs == []
    assert not (PAYLOAD / "_tmp").exists()
    nested_tmp = [p for p in PAYLOAD.rglob("*") if p.name == "_tmp"]
    assert nested_tmp == []
    assert RUNTIME.is_file()
    assert HOST.is_file()
    assert (PAYLOAD / "frontend" / "web" / "index.html").is_file()
    assert (PAYLOAD / "frontend" / "web" / "app.js").is_file()


def _request(backend, operation, args, timeout=30):
    return backend.call("request", {"operation": operation, "arguments": json.dumps(args)}, timeout=timeout)


def _command(backend, action, args, timeout=90):
    return backend.call("command", {"action": action, "arguments": json.dumps(args)}, timeout=timeout)


def test_packaged_runtime_named_pipe_library_deploy(tmp_path):
    if not RUNTIME.is_file():
        pytest.skip("P3 SmmRuntime.exe not built")
    root = tmp_path / "p3-pipe"
    fixture = seed_writable_business(root)
    assert Path(root).resolve() != PRODUCTION_DB.parent.parent
    backend = IsolatedBackend(root, writable=True, executable=RUNTIME)
    evidence = {"exe": str(RUNTIME), "commands": []}
    try:
        image = Path(backend.process.args[0]).resolve()
        assert image == RUNTIME.resolve()
        assert sys.executable.lower() not in str(image).lower() or image.suffix.lower() == ".exe"
        boot = _request(backend, "bootstrap", {})
        assert boot["result"]["readOnly"] is False
        assert boot["result"]["production"] is False
        lib = _request(backend, "library", {"game": 42})
        asset = next(row for row in lib["result"]["assets"] if row["internal_id"] == fixture["internal_id"])
        fav = _command(backend, "favorite-set", {
            "game": "42", "snapshot": lib["result"]["snapshot"],
            "token": asset["token"], "internal_id": asset["internal_id"], "value": True,
        })
        assert "error" not in fav, fav
        ctx = {
            "game": "42",
            "snapshot": lib["result"]["snapshot"],
            "token": asset["token"],
            "internal_id": asset["internal_id"],
        }
        deployed = _command(backend, "deploy", ctx)
        evidence["commands"].append(deployed)
        assert "error" not in deployed, deployed
        assert fixture["target"].read_text(encoding="utf8") == "MOD-v1"
        db = DatabaseManager.open_existing(root / "data" / "mod_manager.db")
        assert db.get_mod_deploy_info(fixture["mod_id"]).deploy_status == "deployed"
        db.close()
        lib = _request(backend, "library", {"game": 42})
        ctx["snapshot"] = lib["result"]["snapshot"]
        ctx["token"] = next(row["token"] for row in lib["result"]["assets"] if row["internal_id"] == fixture["internal_id"])
        undeploy = _command(backend, "undeploy", ctx)
        assert "error" not in undeploy, undeploy
        assert fixture["target"].read_text(encoding="utf8") == "ORIGINAL"
        assert load_manifest(fixture["source"]) is None
        lib = _request(backend, "library", {"game": 42})
        ctx["snapshot"] = lib["result"]["snapshot"]
        ctx["token"] = next(row["token"] for row in lib["result"]["assets"] if row["internal_id"] == fixture["internal_id"])
        redeploy = _command(backend, "deploy", ctx)
        assert "error" not in redeploy, redeploy
        imported = _command(backend, "import-folder", {
            "game": "42", "snapshot": lib["result"]["snapshot"],
            "source": str(fixture["incoming_single"]),
            "workshop_id": "990701", "title": "Actual imported Mod",
        })
        assert imported.get("result", {}).get("state") == "success", imported
        archive = {"status": "NOT TESTED"}
        if BC.is_file():
            _command(backend, "archive-save", {
                "game": "42",
                "source_dir": str(fixture["archive_source"]),
                "output_dir": str(fixture["archive_out"]),
                "tool_path": str(BC),
                "format": "7z",
                "level": 1,
                "open_output": False,
            })
            started = _command(backend, "archive-start", {
                "game": "42",
                "source_dir": str(fixture["archive_source"]),
                "output_dir": str(fixture["archive_out"]),
                "tool_path": str(BC),
                "format": "7z",
                "level": 1,
                "open_output": False,
            })
            assert started["result"]["started"] is True, started
            deadline = __import__("time").time() + 90
            last = None
            while __import__("time").time() < deadline:
                last = _request(backend, "archive-state", {"game": 42, "page": 0})
                if not last["result"].get("running"):
                    break
                __import__("time").sleep(0.15)
            assert last and not last["result"].get("running"), last
            archive = last["result"]
            assert list(fixture["archive_out"].glob("*.7z"))
        else:
            archive = {"status": "BLOCKED", "reason": "Bandizip bc.exe missing"}
        evidence["archive"] = archive
        log = (root / "ipc-backend.log").read_text(encoding="utf-8")
        assert "writable=True production=False" in log
        assert str(PRODUCTION_DB) not in log
        evidence["sys_executable_not_used"] = str(image)
    finally:
        backend.close()
    EVIDENCE.mkdir(parents=True, exist_ok=True)
    (EVIDENCE / "packaged-pipe.json").write_text(json.dumps(evidence, ensure_ascii=False, indent=2, default=str), encoding="utf-8")


def test_packaged_wpf_probe_library(tmp_path):
    if not HOST.is_file() or not RUNTIME.is_file():
        pytest.skip("P3 payload not built")
    root = tmp_path / "p3-wpf"
    seed_writable_business(root)
    evidence = EVIDENCE / "wpf-packaged"
    evidence.mkdir(parents=True, exist_ok=True)
    env = os.environ.copy()
    env.pop("SMM_PYTHON", None)
    env.pop("SMM_ALLOW_PRODUCTION_BACKEND", None)
    env.pop("DOTNET_ROOT", None)
    completed = subprocess.run(
        [
            str(HOST),
            "--isolated-root", str(root),
            "--writable",
            "--probe",
            "--evidence", str(evidence),
            "--user-data", str(tmp_path / "wv2"),
            "--client-width", "1536",
            "--client-height", "816",
        ],
        cwd=str(PAYLOAD),
        env=env,
        timeout=240,
        capture_output=True,
        text=True,
        check=False,
    )
    probe_path = evidence / "probe.json"
    assert probe_path.is_file(), completed.stderr or completed.stdout
    probe = json.loads(probe_path.read_text(encoding="utf-8"))
    (EVIDENCE / "wpf-packaged-probe.json").write_text(json.dumps(probe, ensure_ascii=False, indent=2), encoding="utf-8")
    assert probe.get("ok") is True, probe
    assert completed.returncode == 0
    log = (evidence / "python-backend.log").read_text(encoding="utf-8")
    assert "writable=True production=False" in log
    assert Path(HOST).resolve().parent == PAYLOAD.resolve()
    assert "python -m desktop.smm_runtime" not in log


def test_installer_silent_install_upgrade_uninstall(tmp_path):
    setup = next(OUT.joinpath("installer").glob("SMM-WebView2-Candidate-Setup*.exe"), None)
    if setup is None or not setup.is_file():
        pytest.skip("P3 installer not built")
    install_dir = tmp_path / "installed"
    user_data = tmp_path / "user-business"
    seed_writable_business(user_data)
    db_before = (user_data / "data" / "mod_manager.db").read_bytes()
    cmd = [str(setup), "/VERYSILENT", "/NORESTART", "/DIR=" + str(install_dir), "/SUPPRESSMSGBOXES"]
    first = subprocess.run(cmd, timeout=300, capture_output=True, text=True, check=False)
    assert first.returncode == 0, first.stdout + first.stderr
    assert (install_dir / "SmmDesktop.exe").is_file()
    assert (install_dir / "SmmRuntime.exe").is_file()
    assert not list(install_dir.rglob("mod_manager.db"))
    second = subprocess.run(cmd, timeout=300, capture_output=True, text=True, check=False)
    assert second.returncode == 0, second.stdout + second.stderr
    env = os.environ.copy()
    env.pop("SMM_PYTHON", None)
    env.pop("DOTNET_ROOT", None)
    installed_host = install_dir / "SmmDesktop.exe"
    evidence_run = EVIDENCE / "installed-launch"
    evidence_run.mkdir(parents=True, exist_ok=True)
    launched = subprocess.run(
        [
            str(installed_host),
            "--isolated-root", str(user_data),
            "--writable",
            "--probe",
            "--evidence", str(evidence_run),
            "--user-data", str(tmp_path / "wv2-installed"),
        ],
        cwd=str(install_dir),
        env=env,
        timeout=240,
        capture_output=True,
        text=True,
        check=False,
    )
    probe = json.loads((evidence_run / "probe.json").read_text(encoding="utf-8"))
    assert probe.get("ok") is True, probe
    assert launched.returncode == 0
    again = subprocess.run(
        [
            str(installed_host),
            "--isolated-root", str(user_data),
            "--writable",
            "--probe",
            "--evidence", str(EVIDENCE / "installed-relaunch"),
            "--user-data", str(tmp_path / "wv2-installed-2"),
        ],
        cwd=str(install_dir),
        env=env,
        timeout=240,
        capture_output=True,
        text=True,
        check=False,
    )
    assert again.returncode == 0
    unins = next(install_dir.glob("unins*.exe"), None)
    assert unins is not None
    removed = subprocess.run([str(unins), "/VERYSILENT", "/NORESTART"], timeout=180, capture_output=True, text=True, check=False)
    assert removed.returncode == 0, removed.stdout + removed.stderr
    assert (user_data / "data" / "mod_manager.db").read_bytes() == db_before
    conn = sqlite3.connect(user_data / "data" / "mod_manager.db")
    assert conn.execute("SELECT count(*) FROM mods").fetchone()[0] >= 1
    conn.close()
    EVIDENCE.mkdir(parents=True, exist_ok=True)
    (EVIDENCE / "installer.json").write_text(json.dumps({
        "setup": str(setup),
        "installDir": str(install_dir),
        "userDataPreserved": True,
        "noDbInInstall": True,
    }, indent=2), encoding="utf-8")


def test_existing_application_root_does_not_invent_install_db(tmp_path):
    from desktop.smm_runtime.production_root import resolve_existing_application_root

    missing = tmp_path / "install"
    missing.mkdir()
    assert resolve_existing_application_root(str(missing)) is None
    assert resolve_existing_application_root("") is None
    root = tmp_path / "legacy"
    (root / "data").mkdir(parents=True)
    (root / "data" / "mod_manager.db").write_bytes(b"x")
    assert resolve_existing_application_root(str(root)) == root.resolve()


def test_writer_lock_blocks_second_packaged_backend(tmp_path):
    if not RUNTIME.is_file():
        pytest.skip("P3 SmmRuntime.exe not built")
    from PySide6.QtCore import QLockFile
    from services.app_instance import LOCK_FILENAME

    root = tmp_path / "lock-root"
    seed_writable_business(root)
    lock = QLockFile(str(root / "data" / LOCK_FILENAME))
    assert lock.tryLock(0)
    try:
        with pytest.raises(TimeoutError):
            IsolatedBackend(root, writable=True, executable=RUNTIME)
        log = (root / "ipc-backend.log").read_text(encoding="utf-8")
        assert "writer lock held" in log
        assert str(PRODUCTION_DB) not in log
    finally:
        lock.unlock()


def test_start_menu_default_readonly_preview_or_clear_refusal(tmp_path):
    if not HOST.is_file():
        pytest.skip("P3 payload not built")
    evidence = EVIDENCE / "start-menu-default"
    evidence.mkdir(parents=True, exist_ok=True)
    before = PRODUCTION_DB.read_bytes() if PRODUCTION_DB.is_file() else None
    payload_db = PAYLOAD / "data" / "mod_manager.db"
    assert not payload_db.exists()
    env = os.environ.copy()
    env.pop("SMM_PYTHON", None)
    env.pop("SMM_ISOLATED_ROOT", None)
    env.pop("SMM_ALLOW_PRODUCTION_BACKEND", None)
    env.pop("DOTNET_ROOT", None)
    completed = subprocess.run(
        [
            str(HOST),
            "--probe",
            "--evidence", str(evidence),
            "--user-data", str(tmp_path / "wv2-default"),
        ],
        cwd=str(PAYLOAD),
        env=env,
        timeout=240,
        capture_output=True,
        text=True,
        check=False,
    )
    assert not payload_db.exists()
    if PRODUCTION_DB.is_file():
        assert PRODUCTION_DB.read_bytes() == before
    probe_path = evidence / "probe.json"
    log = ""
    for name in ("python-backend.log", "python-stderr.log"):
        path = evidence / name
        if path.is_file():
            log += path.read_text(encoding="utf-8", errors="replace")
    report = {
        "returncode": completed.returncode,
        "log": log[-4000:],
        "probe": json.loads(probe_path.read_text(encoding="utf-8")) if probe_path.is_file() else None,
        "createdInstallDb": payload_db.exists(),
        "productionUnchanged": True,
    }
    (EVIDENCE / "start-menu-default.json").write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    if "no existing production database" in log:
        assert report["probe"] is None or report["probe"].get("ok") is not True
        return
    assert probe_path.is_file(), completed.stderr or completed.stdout
    probe = report["probe"]
    assert probe.get("ok") is True, probe
    assert "read_only=True production=True" in log
    assert "writable=True production=True" not in log
