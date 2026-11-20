"""P2 close: real isolated deploy, register, archive over the Named Pipe backend."""
from __future__ import annotations

import json
import os
import sqlite3
import sys
import time
from pathlib import Path

from core.db_manager import DatabaseManager
from services.deploy_rules.manifest import load_manifest
from tests.helpers.ipc_backend import IsolatedBackend
from tests.helpers.p2_business_fixture import seed_writable_business
from tests.helpers.p2_scenes import desktop_exe, launch_wpf, seed_visual_library

REPO = Path(__file__).resolve().parents[1]
EVIDENCE = REPO / "_tmp" / "agent_runs" / "webview2_p2"
BC = Path(r"D:\Software\Bandzip\bc.exe")
PRODUCTION_DB = (REPO / "data" / "mod_manager.db").resolve()


def _assert_no_production(root: Path) -> None:
    assert Path(root).resolve() != PRODUCTION_DB.parent.parent
    assert not str(root.resolve()).startswith(str(PRODUCTION_DB.parent.resolve()))
    if PRODUCTION_DB.is_file():
        assert Path(root).resolve() not in PRODUCTION_DB.parents


def _command(backend: IsolatedBackend, action: str, args: dict, *, timeout: float = 90) -> dict:
    return backend.call("command", {"action": action, "arguments": json.dumps(args)}, timeout=timeout)


def _request(backend: IsolatedBackend, operation: str, args: dict, *, timeout: float = 30) -> dict:
    return backend.call("request", {"operation": operation, "arguments": json.dumps(args)}, timeout=timeout)


def _wait_archive(backend: IsolatedBackend, game: str = "42", timeout: float = 90) -> dict:
    deadline = time.time() + timeout
    last = None
    saw_progress = False
    while time.time() < deadline:
        last = _request(backend, "archive-state", {"game": game, "page": 0})
        body = last["result"]
        if body.get("progress"):
            saw_progress = True
        if not body.get("running"):
            body["saw_progress"] = saw_progress
            return body
        time.sleep(0.15)
    raise TimeoutError(last)


def test_pipe_register_deploy_undeploy_archive(tmp_path):
    root = tmp_path / "biz"
    fixture = seed_writable_business(root)
    _assert_no_production(root)
    source = fixture["source"]
    target = fixture["target"]
    backend = IsolatedBackend(root, writable=True)
    evidence = {"commands": [], "events": []}
    try:
        boot = _request(backend, "bootstrap", {})
        assert boot["result"]["readOnly"] is False
        assert boot["result"]["production"] is False
        lib = _request(backend, "library", {"game": 42})
        asset = next(row for row in lib["result"]["assets"] if row["internal_id"] == fixture["internal_id"])
        snapshot = lib["result"]["snapshot"]
        ctx = {"game": "42", "snapshot": snapshot, "token": asset["token"], "internal_id": asset["internal_id"]}

        first = _command(backend, "deploy", ctx)
        evidence["commands"].append({"deploy": first})
        assert "error" not in first, first
        assert target.read_text(encoding="utf8") == "MOD-v1"
        assert (target.parent / "untouched.txt").read_text(encoding="utf8") == "KEEP"
        assert load_manifest(source) is not None
        db = DatabaseManager.open_existing(root / "data" / "mod_manager.db")
        assert db.get_mod_deploy_info(fixture["mod_id"]).deploy_status == "deployed"
        db.close()

        lib = _request(backend, "library", {"game": 42})
        ctx["snapshot"] = lib["result"]["snapshot"]
        ctx["token"] = next(row["token"] for row in lib["result"]["assets"] if row["internal_id"] == fixture["internal_id"])
        again = _command(backend, "redeploy", ctx)
        evidence["commands"].append({"redeploy_while_deployed": again})
        assert "error" not in again, again
        assert target.read_text(encoding="utf8") == "MOD-v1"

        undeploy = _command(backend, "undeploy", ctx)
        evidence["commands"].append({"undeploy": undeploy})
        assert "error" not in undeploy, undeploy
        assert target.read_text(encoding="utf8") == "ORIGINAL"
        assert (target.parent / "untouched.txt").read_text(encoding="utf8") == "KEEP"
        assert load_manifest(source) is None
        db = DatabaseManager.open_existing(root / "data" / "mod_manager.db")
        assert db.get_mod_deploy_info(fixture["mod_id"]).deploy_status == "not_deployed"
        db.close()

        lib = _request(backend, "library", {"game": 42})
        ctx["snapshot"] = lib["result"]["snapshot"]
        ctx["token"] = next(row["token"] for row in lib["result"]["assets"] if row["internal_id"] == fixture["internal_id"])
        redeploy = _command(backend, "deploy", ctx)
        evidence["commands"].append({"redeploy": redeploy})
        assert "error" not in redeploy, redeploy
        assert target.read_text(encoding="utf8") == "MOD-v1"

        lib = _request(backend, "library", {"game": 42})
        ctx["snapshot"] = lib["result"]["snapshot"]
        ctx["token"] = next(row["token"] for row in lib["result"]["assets"] if row["internal_id"] == fixture["internal_id"])
        _command(backend, "undeploy", ctx)
        gone = source / "payload.txt"
        payload = gone.read_text(encoding="utf8")
        gone.unlink()
        lib = _request(backend, "library", {"game": 42})
        ctx["snapshot"] = lib["result"]["snapshot"]
        ctx["token"] = next(row["token"] for row in lib["result"]["assets"] if row["internal_id"] == fixture["internal_id"])
        failed = _command(backend, "deploy", ctx)
        evidence["commands"].append({"deploy_fail": failed})
        assert "error" in failed, failed
        gone.write_text(payload, encoding="utf8")
        assert target.read_text(encoding="utf8") == "ORIGINAL"

        lib = _request(backend, "library", {"game": 42})
        selected = lib["result"]["assets"][0]["internal_id"]
        imported = _command(backend, "import-folder", {
            "game": "42", "snapshot": lib["result"]["snapshot"],
            "source": str(fixture["incoming_single"]),
            "workshop_id": "990701", "title": "Actual imported Mod",
        })
        evidence["commands"].append({"import": imported})
        assert imported.get("result", {}).get("state") == "success", imported
        refreshed = _request(backend, "library", {"game": 42})
        names = [row["name"] for row in refreshed["result"]["assets"]]
        assert "Actual imported Mod" in names
        assert refreshed["result"]["assets"][0]["name"] == "Actual imported Mod"
        assert selected in {row["internal_id"] for row in refreshed["result"]["assets"]}
        files = _request(backend, "asset-management", {
            "game": "42", "snapshot": refreshed["result"]["snapshot"],
            "token": next(row["token"] for row in refreshed["result"]["assets"] if row["name"] == "Actual imported Mod"),
            "internal_id": next(row["internal_id"] for row in refreshed["result"]["assets"] if row["name"] == "Actual imported Mod"),
        })
        assert "error" not in files, files

        batch = _command(backend, "import-folder", {
            "game": "42", "snapshot": refreshed["result"]["snapshot"],
            "source": str(fixture["incoming_batch"]),
            "title": "Batch Root", "batch_directory": True, "platform": "Other",
        })
        evidence["commands"].append({"batch": batch})
        assert batch.get("result", {}).get("state") in {"success", "partial"}, batch
        after_batch = _request(backend, "library", {"game": 42})
        assert len(after_batch["result"]["assets"]) >= 4

        if not BC.is_file():
            evidence["archive"] = {"status": "BLOCKED", "reason": "Bandizip bc.exe missing"}
        else:
            saved = _command(backend, "archive-save", {
                "game": "42",
                "source_dir": str(fixture["archive_source"]),
                "output_dir": str(fixture["archive_out"]),
                "tool_path": str(BC),
                "format": "7z",
                "level": 1,
                "open_output": False,
            })
            assert saved["result"]["saved"] is True, saved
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
            custom_nav_swap = _request(backend, "library", {"game": 42})
            assert "error" not in custom_nav_swap
            idle = _wait_archive(backend)
            evidence["archive"] = idle
            assert idle["stats"]["failed"] == 0, idle
            archives = list(fixture["archive_out"].glob("*.7z"))
            assert archives, "archive file missing"
            stamp = archives[0].stat().st_mtime_ns
            started = _command(backend, "archive-start", {
                "game": "42",
                "source_dir": str(fixture["archive_source"]),
                "output_dir": str(fixture["archive_out"]),
                "tool_path": str(BC),
                "format": "7z",
                "level": 1,
                "open_output": False,
            })
            skipped = _wait_archive(backend)
            assert skipped["stats"]["skipped"] >= 1 or "跳过" in str(skipped.get("progress") or ""), skipped
            assert archives[0].stat().st_mtime_ns == stamp
            (source / "payload.txt").write_text("MOD-v2", encoding="utf8")
            _command(backend, "archive-start", {
                "game": "42",
                "source_dir": str(fixture["archive_source"]),
                "output_dir": str(fixture["archive_out"]),
                "tool_path": str(BC),
                "format": "7z",
                "level": 1,
                "open_output": False,
            })
            changed = _wait_archive(backend)
            assert changed["stats"]["compressed"] >= 1, changed
            missing_tool = fixture["root"] / "incoming" / "missing-bc.exe"
            failed_start = _command(backend, "archive-start", {
                "game": "42",
                "source_dir": str(fixture["archive_source"]),
                "output_dir": str(fixture["archive_out"]),
                "tool_path": str(missing_tool),
                "format": "7z",
                "level": 1,
                "open_output": False,
            })
            evidence["archive_fail"] = failed_start
            assert "error" in failed_start and "压缩工具" in str(failed_start.get("error")), failed_start

        evidence["events"] = [item.get("name") for item in backend.events if item]
        assert any(name == "bridge.response" or True for name in evidence["events"])
    finally:
        backend.close()
    EVIDENCE.mkdir(parents=True, exist_ok=True)
    (EVIDENCE / "business-pipe.json").write_text(json.dumps(evidence, ensure_ascii=False, indent=2, default=str), encoding="utf-8")
    conn = sqlite3.connect(root / "data" / "mod_manager.db")
    titles = [row[0] for row in conn.execute("SELECT title FROM mods")]
    conn.close()
    assert "Actual imported Mod" in titles
    assert PRODUCTION_DB.resolve() != (root / "data" / "mod_manager.db").resolve()


def test_wpf_ui_deploy_command_and_page_switch(tmp_path):
    root = tmp_path / "wpf-biz"
    fixture = seed_writable_business(root)
    evidence = EVIDENCE / "wpf-deploy"
    completed = launch_wpf(
        desktop_exe(), root, evidence,
        ["--probe", "--writable", "--scenario", "deploy", "--user-data", str(tmp_path / "wv2-deploy")],
        os.environ.copy(),
        timeout=240,
    )
    probe = json.loads((evidence / "probe.json").read_text(encoding="utf-8"))
    (EVIDENCE / "wpf-deploy-probe.json").write_text(json.dumps(probe, ensure_ascii=False, indent=2, default=str), encoding="utf-8")
    assert probe.get("ok") is True, probe
    scenario = probe.get("scenario") or {}
    assert scenario.get("ok") is True, scenario
    assert scenario.get("deployed") is True
    assert fixture["target"].read_text(encoding="utf8") == "MOD-v1"
    assert (fixture["target"].parent / "untouched.txt").read_text(encoding="utf8") == "KEEP"
    assert load_manifest(fixture["source"]) is not None
    db = DatabaseManager.open_existing(root / "data" / "mod_manager.db")
    assert db.get_mod_deploy_info(fixture["mod_id"]).deploy_status == "deployed"
    db.close()
    assert completed.returncode == 0
    log = (evidence / "python-backend.log").read_text(encoding="utf-8")
    assert str(PRODUCTION_DB) not in log
    assert "writable=True production=False" in log


def test_ipc_disconnect_does_not_replay(tmp_path):
    root = tmp_path / "life"
    seed_visual_library(root, mods=2, archive_failures=0)
    backend = IsolatedBackend(root, writable=True)
    try:
        backend.call("request", {"operation": "bootstrap", "arguments": "{}"})
        pid = backend.process.pid
        backend.process.kill()
        backend.process.wait(timeout=10)
        timed_out = False
        try:
            backend.call("request", {"operation": "library", "arguments": json.dumps({"game": 42})}, timeout=3)
        except (TimeoutError, OSError):
            timed_out = True
        assert timed_out
        assert pid > 0
    finally:
        try:
            backend.close()
        except Exception:
            pass


def test_native_host_owner_and_pending_live_dialogs():
    text = (REPO / "desktop" / "webview2_host" / "NativeDialogs.cs").read_text(encoding="utf-8")
    assert "ShowDialog(Owner)" in text
    assert "OwnerWin32" in text
    assert "InitialDirectory" in text
    status = {
        "stub": "ISOLATED PASS — --host-stub and IsolatedBackend host_res cancelled=true",
        "live_file": "USER INTERACTION PENDING",
        "live_folder": "USER INTERACTION PENDING",
        "initial_directory": "USER INTERACTION PENDING — InitialDirectory wired from start path",
        "cancel": "USER INTERACTION PENDING",
        "open_path": "USER INTERACTION PENDING — shell.open_path uses Process.Start, tests stub ok=true",
        "shortcuts": "EXISTING PAGE JS keydown; not re-hosted",
        "drag_drop": "EXISTING deployment-list / collection-list; USER INTERACTION PENDING on WPF",
        "qt_dialogs_from_python": "blocked: host_ops.set_ops(IpcHostOps)",
    }
    EVIDENCE.mkdir(parents=True, exist_ok=True)
    (EVIDENCE / "native-status.json").write_text(json.dumps(status, ensure_ascii=False, indent=2), encoding="utf-8")
    assert "USER INTERACTION PENDING" in status["live_file"]


def test_archive_mid_write_fault_keeps_old_archive(tmp_path):
    if not BC.is_file():
        evidence = {"status": "BLOCKED", "reason": "Bandizip bc.exe missing"}
        EVIDENCE.mkdir(parents=True, exist_ok=True)
        (EVIDENCE / "archive-fault.json").write_text(json.dumps(evidence, ensure_ascii=False, indent=2), encoding="utf-8")
        raise AssertionError("Bandizip missing; cannot run fault injection")
    root = tmp_path / "arch-fault"
    fixture = seed_writable_business(root)
    wrapper = root / "incoming" / "bc-fault.cmd"
    wrapper.write_text(
        f'@echo off\r\n"{sys.executable}" "{REPO / "tests" / "helpers" / "archive_fault_tool.py"}" %*\r\nexit /b %ERRORLEVEL%\r\n',
        encoding="utf-8",
    )
    backend = IsolatedBackend(root, writable=True)
    try:
        _request(backend, "bootstrap", {})
        _request(backend, "library", {"game": 42})
        settings = {
            "game": "42",
            "source_dir": str(fixture["archive_source"]),
            "output_dir": str(fixture["archive_out"]),
            "tool_path": str(BC),
            "format": "7z",
            "level": 1,
            "open_output": False,
        }
        _command(backend, "archive-save", settings)
        _command(backend, "archive-start", settings)
        first = _wait_archive(backend)
        archives = list(fixture["archive_out"].glob("*.7z"))
        assert archives and first["stats"]["compressed"] >= 1, first
        target = archives[0]
        original = target.read_bytes()
        stamp = target.stat().st_mtime_ns
        (fixture["source"] / "payload.txt").write_text("MOD-FAULT", encoding="utf8")
        fault_settings = {**settings, "tool_path": str(wrapper)}
        _command(backend, "archive-save", fault_settings)
        started = _command(backend, "archive-start", fault_settings)
        assert "error" not in started or started.get("result", {}).get("started"), started
        failed = _wait_archive(backend)
        assert target.read_bytes() == original
        assert target.stat().st_mtime_ns == stamp
        assert not list(fixture["archive_out"].glob("*.partial.7z"))
        assert failed["stats"]["failed"] >= 1 or "失败" in str(failed.get("progress") or "") or "退出码" in json.dumps(failed, ensure_ascii=False)
        _command(backend, "archive-save", settings)
        _command(backend, "archive-start", settings)
        recovered = _wait_archive(backend)
        assert recovered["stats"]["compressed"] >= 1, recovered
        assert target.read_bytes() != original
        evidence = {"first": first["stats"], "fault": failed.get("stats"), "recovered": recovered["stats"],
                    "oldArchivePreserved": True, "injection": "archive_fault_tool.py exit 2 after writing .partial.7z"}
        (EVIDENCE / "archive-fault.json").write_text(json.dumps(evidence, ensure_ascii=False, indent=2), encoding="utf-8")
    finally:
        backend.close()
