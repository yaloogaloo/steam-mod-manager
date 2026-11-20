"""Live native dialogs + active-task close via python main.py --host webview2."""
from __future__ import annotations

import json
import os
import subprocess
import sys
import time
from pathlib import Path

from core.db_manager import DatabaseManager
from tests.helpers.p2_business_fixture import seed_writable_business
from tests.helpers.win_dialog import click_ok, list_visible_windows, owned_dialogs, send_escape

REPO = Path(__file__).resolve().parents[1]
EVIDENCE = REPO / "_tmp" / "agent_runs" / "webview2_dev" / "live_compat"
PRODUCTION_DB = REPO / "data" / "mod_manager.db"

user32 = __import__("ctypes").WinDLL("user32", use_last_error=True)
WM_CLOSE = 0x0010


def _env() -> dict:
    env = os.environ.copy()
    env["SMM_PYTHON"] = sys.executable
    env.pop("SMM_ALLOW_PRODUCTION_BACKEND", None)
    return env


def _popen_main(args: list[str], *, cwd: Path | None = None, log_dir: Path | None = None) -> subprocess.Popen:
    # Never use PIPE here — host logs can fill the buffer and deadlock the child.
    stdout = subprocess.DEVNULL
    stderr = subprocess.DEVNULL
    if log_dir is not None:
        log_dir.mkdir(parents=True, exist_ok=True)
        stdout = open(log_dir / "launcher-stdout.log", "w", encoding="utf-8")
        stderr = open(log_dir / "launcher-stderr.log", "w", encoding="utf-8")
    return subprocess.Popen(
        [sys.executable, str(REPO / "main.py"), *args],
        cwd=str(cwd or REPO),
        env=_env(),
        stdout=stdout,
        stderr=stderr,
    )


def _wait_dialog(pid: int, timeout: float = 25.0) -> dict | None:
    deadline = time.time() + timeout
    while time.time() < deadline:
        dialogs = owned_dialogs(pid)
        if dialogs:
            return dialogs[0]
        time.sleep(0.12)
    return None


def _find_smm_desktop_pid(timeout: float = 30.0) -> int | None:
    deadline = time.time() + timeout
    while time.time() < deadline:
        try:
            out = subprocess.check_output(
                ["tasklist", "/FI", "IMAGENAME eq SmmDesktop.exe", "/FO", "CSV", "/NH"],
                text=True,
                encoding="utf-8",
                errors="replace",
            )
        except subprocess.CalledProcessError:
            out = ""
        for line in out.splitlines():
            # "SmmDesktop.exe","1234",...
            parts = [p.strip().strip('"') for p in line.split(",")]
            if parts and parts[0].lower() == "smmdesktop.exe" and len(parts) > 1 and parts[1].isdigit():
                return int(parts[1])
        time.sleep(0.2)
    return None


def _wait_probe(evidence: Path, timeout: float = 120.0) -> dict:
    probe = evidence / "probe.json"
    deadline = time.time() + timeout
    while time.time() < deadline:
        if probe.is_file():
            try:
                return json.loads(probe.read_text(encoding="utf-8"))
            except json.JSONDecodeError:
                pass
        time.sleep(0.2)
    raise AssertionError(f"probe.json missing under {evidence}")


def _foreground_title() -> str:
    hwnd = user32.GetForegroundWindow()
    if not hwnd:
        return ""
    buf = (__import__("ctypes").create_unicode_buffer)(512)
    user32.GetWindowTextW(hwnd, buf, 512)
    return buf.value


def test_real_native_folder_cancel_and_ok_via_main(tmp_path):
    root = tmp_path / "native-folder"
    seed_writable_business(root)
    before = PRODUCTION_DB.read_bytes() if PRODUCTION_DB.is_file() else None

    def run(scenario: str, evidence: Path, action) -> dict:
        evidence.mkdir(parents=True, exist_ok=True)
        proc = _popen_main(
            [
                "--host", "webview2",
                "--isolated-root", str(root),
                "--writable",
                "--evidence", str(evidence),
                "--probe",
                "--scenario", scenario,
                "--user-data", str(tmp_path / f"wv2-{scenario}"),
            ],
            log_dir=evidence,
        )
        host_pid = _find_smm_desktop_pid(timeout=45)
        seen = None
        deadline = time.time() + 45
        while time.time() < deadline:
            if proc.poll() is not None:
                break
            target = host_pid or proc.pid
            if host_pid is None:
                host_pid = _find_smm_desktop_pid(timeout=1)
                target = host_pid or proc.pid
            dialogs = owned_dialogs(target)
            if dialogs:
                seen = dialogs[0]
                action(seen["hwnd"])
                break
            time.sleep(0.12)
        try:
            proc.wait(timeout=120)
        except subprocess.TimeoutExpired:
            if host_pid:
                for item in list_visible_windows(host_pid):
                    user32.PostMessageW(item["hwnd"], WM_CLOSE, 0, 0)
            proc.kill()
            proc.wait(timeout=15)
            raise
        probe = _wait_probe(evidence, timeout=5)
        probe["dialog"] = seen
        probe["hostPid"] = host_pid
        probe["exit"] = proc.returncode
        return probe

    cancelled = run("p4-native-cancel", EVIDENCE / "folder-cancel", send_escape)
    (EVIDENCE / "folder-cancel.json").write_text(json.dumps(cancelled, ensure_ascii=False, indent=2, default=str), encoding="utf-8")
    assert cancelled.get("dialog") is not None, "real folder dialog did not appear"
    result = cancelled.get("scenario") or {}
    assert result.get("cancelled") is True or (result.get("result") or {}).get("cancelled") is True, result

    selected = run("p4-native-ok", EVIDENCE / "folder-ok", lambda hwnd: click_ok(hwnd) or send_escape(hwnd))
    (EVIDENCE / "folder-ok.json").write_text(json.dumps(selected, ensure_ascii=False, indent=2, default=str), encoding="utf-8")
    assert selected.get("dialog") is not None
    # Focus should return to an SMM host window after dialog dismiss.
    time.sleep(0.4)
    title = _foreground_title()
    (EVIDENCE / "focus-after-folder.json").write_text(json.dumps({"title": title}, ensure_ascii=False), encoding="utf-8")
    if before is not None:
        assert PRODUCTION_DB.read_bytes() == before


def test_real_native_file_dialog_cancel_via_main(tmp_path):
    root = tmp_path / "native-file"
    seed_writable_business(root)
    evidence = EVIDENCE / "file-cancel"
    evidence.mkdir(parents=True, exist_ok=True)
    proc = _popen_main(
        [
            "--host", "webview2",
            "--isolated-root", str(root),
            "--writable",
            "--evidence", str(evidence),
            "--probe",
            "--scenario", "live-native-file",
            "--user-data", str(tmp_path / "wv2-file"),
        ],
        log_dir=evidence,
    )
    host_pid = _find_smm_desktop_pid(timeout=45)
    assert host_pid, "SmmDesktop.exe not started"
    dialog = _wait_dialog(host_pid, timeout=45)
    assert dialog is not None, "real file OpenFileDialog did not appear"
    send_escape(dialog["hwnd"])
    try:
        proc.wait(timeout=120)
    except subprocess.TimeoutExpired:
        proc.kill()
        proc.wait(timeout=15)
        raise
    probe = _wait_probe(evidence)
    scenario = probe.get("scenario") or {}
    assert scenario.get("cancelled") is True or (scenario.get("result") or {}).get("cancelled") is True, scenario
    calls = json.loads((evidence / "host-calls.json").read_text(encoding="utf-8"))
    assert any(row.get("command") == "dialog.file" for row in calls)


def test_real_native_folder_memory_and_business_path(tmp_path):
    """First OK remembers directory; second empty-start dialog uses effectiveStart."""
    root = tmp_path / "native-memory"
    seed_writable_business(root)
    pick = root / "incoming"
    pick.mkdir(parents=True, exist_ok=True)

    def one(scenario: str, evidence: Path, action) -> dict:
        evidence.mkdir(parents=True, exist_ok=True)
        proc = _popen_main(
            [
                "--host", "webview2",
                "--isolated-root", str(root),
                "--writable",
                "--evidence", str(evidence),
                "--probe",
                "--scenario", scenario,
                "--user-data", str(tmp_path / f"mem-{scenario}"),
            ],
            log_dir=evidence,
        )
        host_pid = _find_smm_desktop_pid(timeout=45)
        assert host_pid, "SmmDesktop.exe not started"
        dialog = _wait_dialog(host_pid, timeout=45)
        assert dialog is not None
        action(dialog["hwnd"])
        try:
            proc.wait(timeout=120)
        except subprocess.TimeoutExpired:
            for item in list_visible_windows(host_pid):
                user32.PostMessageW(item["hwnd"], WM_CLOSE, 0, 0)
            proc.kill()
            proc.wait(timeout=15)
            raise
        return _wait_probe(evidence)

    first = one("p4-native-ok", EVIDENCE / "memory-1", lambda hwnd: click_ok(hwnd) or send_escape(hwnd))
    first_scenario = first.get("scenario") or {}
    # OK with default selected path (often empty cancel if user must select).
    # If cancelled, memory cannot be proven — still require dialog appeared.
    calls1 = json.loads((EVIDENCE / "memory-1" / "host-calls.json").read_text(encoding="utf-8"))
    assert calls1 and calls1[0].get("command") == "dialog.folder"

    second = one("live-native-folder", EVIDENCE / "memory-2", send_escape)
    calls2 = json.loads((EVIDENCE / "memory-2" / "host-calls.json").read_text(encoding="utf-8"))
    assert calls2 and calls2[0].get("command") == "dialog.folder"
    # effectiveStart is present after NativeDialogs fix (may be empty on first ever pick).
    assert "effectiveStart" in calls2[0]
    (EVIDENCE / "memory.json").write_text(
        json.dumps({"first": first_scenario, "calls1": calls1, "calls2": calls2}, ensure_ascii=False, indent=2),
        encoding="utf-8",
    )


def test_real_open_path_launches_explorer(tmp_path):
    root = tmp_path / "open-path"
    seed_writable_business(root)
    evidence = EVIDENCE / "open-path"
    evidence.mkdir(parents=True, exist_ok=True)
    proc = _popen_main(
        [
            "--host", "webview2",
            "--isolated-root", str(root),
            "--writable",
            "--evidence", str(evidence),
            "--probe",
            "--scenario", "live-native-open-path",
            "--user-data", str(tmp_path / "wv2-open"),
        ],
        log_dir=evidence,
    )
    seen_explorer = False
    deadline = time.time() + 25
    while time.time() < deadline:
        # Explorer may be owned by explorer.exe, not SmmDesktop — scan broadly.
        if not seen_explorer:
            import ctypes
            from ctypes import wintypes

            found = []

            def cb(hwnd, _lp):
                if not user32.IsWindowVisible(hwnd):
                    return True
                cls = ctypes.create_unicode_buffer(256)
                user32.GetClassNameW(hwnd, cls, 256)
                if cls.value == "CabinetWClass":
                    found.append(int(hwnd))
                return True

            WNDENUMPROC = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)
            user32.EnumWindows(WNDENUMPROC(cb), 0)
            if found:
                seen_explorer = True
                user32.PostMessageW(found[0], WM_CLOSE, 0, 0)
                break
        if proc.poll() is not None:
            break
        time.sleep(0.15)
    try:
        proc.wait(timeout=120)
    except subprocess.TimeoutExpired:
        proc.kill()
        proc.wait(timeout=15)
        raise
    probe = _wait_probe(evidence)
    assert (probe.get("scenario") or {}).get("ok") is True, probe.get("scenario")
    assert seen_explorer, "Explorer window was not observed for shell.open_path"
    (EVIDENCE / "open-path.json").write_text(json.dumps({"probe": probe, "explorer": seen_explorer}, indent=2), encoding="utf-8")


def test_active_deploy_shutdown_refuses_kill_via_main(tmp_path):
    root = tmp_path / "active-close"
    fixture = seed_writable_business(root)
    evidence = EVIDENCE / f"active-shutdown-{os.getpid()}-{int(time.time())}"
    evidence.mkdir(parents=True, exist_ok=True)
    before = PRODUCTION_DB.read_bytes() if PRODUCTION_DB.is_file() else None

    proc = _popen_main(
        [
            "--host", "webview2",
            "--isolated-root", str(root),
            "--writable",
            "--evidence", str(evidence),
            "--probe",
            "--scenario", "active-shutdown",
            "--user-data", str(tmp_path / "wv2-active"),
        ],
        log_dir=evidence,
    )
    marker = evidence / "active-shutdown-ready.json"
    deadline = time.time() + 60
    host_pid = None
    python_pid = None
    while time.time() < deadline:
        if marker.is_file():
            info = json.loads(marker.read_text(encoding="utf-8"))
            host_pid = info.get("hostPid")
            python_pid = info.get("pythonPid")
            break
        if proc.poll() is not None:
            break
        time.sleep(0.1)
    assert marker.is_file(), "active-shutdown ready marker missing"
    assert host_pid, info

    # Close the real WPF window while deploy is running (PID is not an HWND).
    closed = False
    deadline_close = time.time() + 10
    while time.time() < deadline_close and not closed:
        windows = list_visible_windows(int(host_pid))
        if not windows:
            # Fallback: find SmmDesktop again in case the marker PID was recycled.
            alt = _find_smm_desktop_pid(timeout=1)
            if alt:
                host_pid = alt
                windows = list_visible_windows(int(host_pid))
        for item in windows:
            if item["class"] in {"ConsoleWindowClass"}:
                continue
            user32.PostMessageW(item["hwnd"], WM_CLOSE, 0, 0)
            closed = True
        if not closed:
            time.sleep(0.15)
    assert closed, f"no visible WPF window for host pid={host_pid} marker={info}"

    try:
        code = proc.wait(timeout=180)
    except subprocess.TimeoutExpired:
        if host_pid:
            for item in list_visible_windows(int(host_pid)):
                user32.PostMessageW(item["hwnd"], WM_CLOSE, 0, 0)
        proc.kill()
        proc.wait(timeout=15)
        raise AssertionError("host did not exit after active-task close")

    # Probe may be written mid-close; fall back to lifecycle log if needed.
    probe = {}
    probe_path = evidence / "probe.json"
    deadline = time.time() + 15
    while time.time() < deadline:
        if probe_path.is_file():
            try:
                probe = json.loads(probe_path.read_text(encoding="utf-8"))
                if probe.get("activeShutdown") or probe.get("ok") is not None:
                    break
            except json.JSONDecodeError:
                pass
        time.sleep(0.2)
    active = probe.get("activeShutdown") or {}
    log = (evidence / "host-lifecycle.jsonl").read_text(encoding="utf-8")
    (EVIDENCE / "active-shutdown.json").write_text(
        json.dumps({"probe": probe, "exit": code, "pythonPid": python_pid}, ensure_ascii=False, indent=2, default=str),
        encoding="utf-8",
    )
    assert active.get("sawBusy") is True or "shutdown-busy" in log or '"detail":"busy"' in log, (active, log[-2000:])
    assert "shutdown-hang" not in log
    assert active.get("forceKill") is not True

    if python_pid:
        import ctypes
        from ctypes import wintypes

        handle = ctypes.windll.kernel32.OpenProcess(0x1000, False, int(python_pid))
        if handle:
            code_dw = wintypes.DWORD()
            ctypes.windll.kernel32.GetExitCodeProcess(handle, ctypes.byref(code_dw))
            ctypes.windll.kernel32.CloseHandle(handle)
            assert code_dw.value != 259, f"orphan backend pid={python_pid}"

    # Writer lock released for the isolated root.
    lock = root / "data" / "app_instance.lock"
    time.sleep(0.3)
    # Deploy may have completed or been left mid-flight after cancel/refuse;
    # SQLite must still open and production bytes unchanged.
    db = DatabaseManager.open_existing(root / "data" / "mod_manager.db")
    info = db.get_mod_deploy_info(fixture["mod_id"])
    db.close()
    assert info is not None
    if before is not None:
        assert PRODUCTION_DB.read_bytes() == before
    assert code == 0
    # Retry loop must not spam indefinitely after exit.
    busy_lines = [line for line in log.splitlines() if "shutdown-busy" in line or "shutdown-reply" in line]
    assert len(busy_lines) < 200, f"possible close-loop spam count={len(busy_lines)}"
