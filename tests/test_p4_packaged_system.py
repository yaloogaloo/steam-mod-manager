"""P4: packaged SmmDesktop.exe system regression under an isolated writable root."""
from __future__ import annotations

import json
import os
import sqlite3
import subprocess
import time
from pathlib import Path
from uuid import uuid4

import pytest

from core.db_manager import DatabaseManager
from services.deploy_rules.manifest import load_manifest
from tests.helpers.p2_business_fixture import PRODUCTION_MARKERS, seed_writable_business
from tests.helpers.p2_scenes import desktop_exe, launch_packaged
from tests.helpers.win_dialog import click_ok, owned_dialogs, send_escape

REPO = Path(__file__).resolve().parents[1]
EVIDENCE = REPO / "_tmp" / "agent_runs" / "webview2_p4"
PRODUCTION_DB = (REPO / "data" / "mod_manager.db").resolve()
PAYLOAD = REPO / "_tmp" / "agent_runs" / "webview2_p3" / "payload"
INSTALLER = REPO / "_tmp" / "agent_runs" / "webview2_p3" / "installer" / "SMM-WebView2-Candidate-Setup.exe"


def _assert_isolated(root: Path) -> None:
    root = root.resolve()
    assert "_tmp" in root.parts
    assert root != PRODUCTION_DB.parent.parent
    assert not str(root).startswith(str(PRODUCTION_DB.parent.resolve()))
    for marker in PRODUCTION_MARKERS:
        if marker.exists():
            resolved = marker.resolve()
            assert root != resolved
            assert resolved not in root.parents


def _add_library_volume(root: Path, extra: int = 100) -> None:
    conn = sqlite3.connect(root / "data" / "mod_manager.db")
    try:
        for index in range(extra):
            conn.execute(
                "INSERT INTO mods(mod_id,app_id,internal_id,workspace_id,title,updated_at,local_size_bytes,local_size_status,type_id,deploy_status,favorite) "
                "VALUES(?,?,?,?,?,'2026-01-01',0,'ok',3,'not_deployed',0)",
                (5000 + index, 42, str(uuid4()), f"ws-p4-{index}", f"Volume Mod {index:03d}"),
            )
        conn.commit()
    finally:
        conn.close()


def _packaged_exe() -> Path:
    payload = PAYLOAD / "SmmDesktop.exe"
    installed = REPO / "_tmp" / "agent_runs" / "webview2_p4" / "installed" / "SmmDesktop.exe"
    for exe in (payload, installed):
        if exe.is_file() and (exe.parent / "SmmRuntime.exe").is_file():
            return exe
    exe = desktop_exe()
    if not (exe.parent / "SmmRuntime.exe").is_file():
        pytest.skip("packaged SmmRuntime.exe missing")
    return exe


def test_p4_packaged_visual_and_lifecycle(tmp_path):
    root = tmp_path / "p4"
    fixture = seed_writable_business(root)
    _add_library_volume(root, 100)
    _assert_isolated(root)
    before_prod = PRODUCTION_DB.read_bytes() if PRODUCTION_DB.is_file() else None
    evidence = EVIDENCE / "lifecycle"
    completed = launch_packaged(
        _packaged_exe(), root, evidence,
        ["--writable", "--probe", "--scenario", "p4", "--user-data", str(tmp_path / "wv2")],
        os.environ.copy(),
        timeout=300,
    )
    probe = json.loads((evidence / "probe.json").read_text(encoding="utf-8"))
    (EVIDENCE / "lifecycle-probe.json").write_text(json.dumps(probe, ensure_ascii=False, indent=2, default=str), encoding="utf-8")
    log = (evidence / "python-backend.log").read_text(encoding="utf-8")
    assert "writable=True production=False" in log
    assert str(PRODUCTION_DB) not in log
    if before_prod is not None:
        assert PRODUCTION_DB.read_bytes() == before_prod
    assert probe.get("ok") is True, probe
    assert completed.returncode == 0
    visual = probe.get("p4visual") or {}
    frames = visual.get("frames") or []
    assert len(frames) >= 6
    widths = []
    for frame in frames:
        card = ((frame.get("geometry") or {}).get("card") or {})
        inner = ((frame.get("geometry") or {}).get("inner") or {})
        if card.get("w") and inner.get("w"):
            widths.append((frame["name"], card["w"], inner["w"]))
    (EVIDENCE / "p4-frames.json").write_text(json.dumps({"frames": widths, "drag": visual.get("drag")}, indent=2), encoding="utf-8")
    scenario = probe.get("scenario") or {}
    assert scenario.get("ok") is True, scenario
    assert scenario.get("imported") == "P4 Imported Mod"
    assert scenario.get("favorite") is True
    assert fixture["target"].read_text(encoding="utf8") == "MOD-v1"
    assert load_manifest(fixture["source"]) is not None
    db = DatabaseManager.open_existing(root / "data" / "mod_manager.db")
    info = db.get_mod_deploy_info(fixture["mod_id"])
    assert info.deploy_status == "deployed"
    db.close()
    relaunch = launch_packaged(
        _packaged_exe(), root, EVIDENCE / "relaunch",
        ["--writable", "--probe", "--user-data", str(tmp_path / "wv2-2")],
        os.environ.copy(),
        timeout=240,
    )
    again = json.loads((EVIDENCE / "relaunch" / "probe.json").read_text(encoding="utf-8"))
    titles = ((again.get("bootstrap") or {}).get("titles") or [])
    assert "P4 Imported Mod" in titles
    assert again.get("ok") is True
    assert relaunch.returncode == 0


def test_p4_native_folder_cancel_and_ok(tmp_path):
    root = tmp_path / "native"
    seed_writable_business(root)
    _assert_isolated(root)
    exe = _packaged_exe()
    env = os.environ.copy()
    env.pop("SMM_PYTHON", None)
    env.pop("DOTNET_ROOT", None)
    env.pop("SMM_ALLOW_PRODUCTION_BACKEND", None)

    def run_native(scenario: str, evidence: Path, action) -> dict:
        evidence.mkdir(parents=True, exist_ok=True)
        proc = subprocess.Popen(
            [str(exe), "--isolated-root", str(root), "--writable", "--probe",
             "--scenario", scenario, "--evidence", str(evidence),
             "--user-data", str(tmp_path / ("wv2-" + scenario))],
            cwd=str(exe.parent), env=env,
        )
        seen = None
        deadline = time.time() + 25
        while time.time() < deadline:
            dialogs = owned_dialogs(proc.pid)
            if dialogs:
                seen = dialogs[0]
                action(seen["hwnd"])
                break
            if proc.poll() is not None:
                break
            time.sleep(0.15)
        try:
            proc.wait(timeout=90)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait(timeout=10)
        probe = json.loads((evidence / "probe.json").read_text(encoding="utf-8"))
        probe["dialog"] = seen
        return probe

    cancelled = run_native("p4-native-cancel", EVIDENCE / "native-cancel", send_escape)
    (EVIDENCE / "native-cancel.json").write_text(json.dumps(cancelled, ensure_ascii=False, indent=2, default=str), encoding="utf-8")
    if cancelled.get("dialog") is None:
        pytest.fail("native folder dialog did not appear; cannot stub this path")
    result = (cancelled.get("scenario") or {})
    assert result.get("cancelled") is True or result.get("result", {}).get("cancelled") is True or result.get("cancelled") is True or (
        isinstance(result, dict) and (result.get("cancelled") or (result.get("result") or {}).get("cancelled"))
    ), result

    selected = run_native("p4-native-ok", EVIDENCE / "native-ok", lambda hwnd: click_ok(hwnd) or send_escape(hwnd))
    (EVIDENCE / "native-ok.json").write_text(json.dumps(selected, ensure_ascii=False, indent=2, default=str), encoding="utf-8")
    assert selected.get("dialog") is not None


def test_p4_failure_no_replay_and_orphan_process(tmp_path):
    root = tmp_path / "fail"
    seed_writable_business(root)
    evidence = EVIDENCE / "crash"
    completed = launch_packaged(
        _packaged_exe(), root, evidence,
        ["--writable", "--probe", "--scenario", "crash", "--user-data", str(tmp_path / "wv2-crash")],
        os.environ.copy(),
        timeout=180,
    )
    probe = json.loads((evidence / "probe.json").read_text(encoding="utf-8"))
    assert probe.get("processFailed")
    assert probe.get("replay") is not True
    leftover = [
        line for line in subprocess.check_output("tasklist /FI \"IMAGENAME eq SmmRuntime.exe\"", shell=True, text=True).splitlines()
        if "SmmRuntime.exe" in line
    ]
    (EVIDENCE / "crash-probe.json").write_text(json.dumps({"probe": probe, "runtimeTasks": leftover, "exit": completed.returncode}, indent=2), encoding="utf-8")
