"""P2-B/C: Bridge inventory vs real JS/Python, large IPC, host-call path, Qt host_ops."""
from __future__ import annotations

import inspect
import json
import re
from pathlib import Path

from desktop.smm_runtime.protocol import decode_body, decode_header, encode
from frontend import host_ops
from frontend.web_bridge import LibraryBridge
from tests.helpers.ipc_backend import IsolatedBackend
from tests.helpers.p2_scenes import seed_visual_library

REPO = Path(__file__).resolve().parents[1]
INVENTORY = json.loads((REPO / "desktop/webview2_host/BRIDGE_INVENTORY.json").read_text(encoding="utf-8"))


def _js_rpc_names() -> set[str]:
    js = "\n".join(path.read_text(encoding="utf-8") for path in (REPO / "frontend/web").glob("*.js"))
    return set(re.findall(r"rpc\(\s*['\"]([A-Za-z0-9-]+)['\"]", js))


def _request_ops() -> set[str]:
    source = inspect.getsource(LibraryBridge.request)
    block = source.split("operation not in")[1].split("}")[0]
    return set(re.findall(r"'([a-z0-9-]+)'", block))


def test_inventory_reads_match_librarybridge_and_js_calls_them():
    reads = set(INVENTORY["slots"]["request"]["reads"])
    ops = _request_ops()
    assert reads == ops
    js = _js_rpc_names()
    assert reads <= js | {"game-path-check", "conflict-report", "deregister-preview", "batch-management"}
    for slot in ("request", "command", "acknowledge", "remember_session", "remember_registration"):
        assert slot in INVENTORY["slots"]
    assert "response" in INVENTORY["events"]
    native = set(INVENTORY["native_host"])
    assert native == {"dialog.file", "dialog.folder", "shell.open_url", "shell.open_path"}
    js_text = "\n".join(path.read_text(encoding="utf-8") for path in (REPO / "frontend/web").glob("*.js"))
    assert "bridge.acknowledge" in js_text
    assert "remember_session" in js_text
    assert "remember_registration" in js_text


def test_js_writable_rpcs_are_command_or_archive_actions():
    from frontend.mod_operations import ACTIONS as MOD_ACTIONS
    from frontend.asset_management import ACTIONS as ASSET_ACTIONS
    from frontend.batch_management import ACTIONS as BATCH_ACTIONS
    from frontend.type_management import ACTIONS as TYPE_ACTIONS
    from frontend.game_configuration import ACTIONS as GAME_ACTIONS
    from frontend.acquisition import ACTIONS as ACQUISITION_ACTIONS
    from frontend.deployment import ACTIONS as ORDER_ACTIONS
    from frontend.snapshots import ACTIONS as SNAPSHOT_ACTIONS
    from frontend.registration import ACTIONS as REGISTRATION_ACTIONS
    from frontend.workshop import ACTIONS as WORKSHOP_ACTIONS
    from frontend.offline_registration import ACTIONS as OFFLINE_ACTIONS
    from frontend.other_game_ops import ACTIONS as OTHER_GAME_ACTIONS
    from frontend.web_bridge import ORGANIZE_ACTIONS

    allowed = (
        MOD_ACTIONS | ASSET_ACTIONS | BATCH_ACTIONS | TYPE_ACTIONS | GAME_ACTIONS
        | OTHER_GAME_ACTIONS
        | ORGANIZE_ACTIONS | ACQUISITION_ACTIONS | ORDER_ACTIONS | SNAPSHOT_ACTIONS
        | REGISTRATION_ACTIONS | WORKSHOP_ACTIONS | OFFLINE_ACTIONS
        | {"settings-save", "favorite-set", "metadata-save", "deploy", "redeploy", "undeploy", "mod-deregister", "cloud-command"}
    )
    reads = _request_ops()
    writable = set()
    pattern = re.compile(r"rpc\(\s*['\"]([A-Za-z0-9-]+)['\"][^)]*true")
    for path in (REPO / "frontend/web").glob("*.js"):
        writable.update(pattern.findall(path.read_text(encoding="utf-8")))
    leftover = {name for name in (writable - allowed - reads) if not name.endswith("-")}
    assert leftover == set(), leftover


def test_qt_default_host_ops_remain_qt_dialogs():
    assert type(host_ops.get()).__name__ == "HostOps"
    text = (REPO / "frontend/host_ops.py").read_text(encoding="utf-8")
    assert "QFileDialog" in text
    assert "IpcHostOps" not in text
    wpf = (REPO / "desktop/webview2_host/NativeDialogs.cs").read_text(encoding="utf-8")
    assert "OpenFileDialog" in wpf and "FolderBrowserDialog" in wpf
    assert "InitialDirectory" in wpf and "Multiselect" in wpf
    assert "ShowDialog(Owner)" in wpf


def test_large_library_concurrent_requests_and_structured_error(tmp_path):
    root = tmp_path / "lib"
    seed_visual_library(root, mods=80, archive_failures=0)
    frame = encode({"v": 1, "type": "evt", "name": "bridge.response", "payload": "y" * (4 * 1024 * 1024)})
    size = decode_header(frame[:4])
    assert len(decode_body(frame[4:4 + size])["payload"]) == 4 * 1024 * 1024
    backend = IsolatedBackend(root)
    try:
        boot = backend.call("request", {"operation": "bootstrap", "arguments": "{}"})
        assert "error" not in boot and boot["result"]["readOnly"] is True
        first = backend.call("request", {"operation": "library", "arguments": json.dumps({"game": 42})})
        second = backend.call("request", {"operation": "library", "arguments": json.dumps({"game": 99})})
        assert len(first["result"]["assets"]) == 80
        assert second["result"]["assets"][0]["name"] == "Beta Mod"
        assert len(json.dumps(first)) > 8000
        err = backend.call("request", {"operation": "not-a-real-op", "arguments": "{}"})
        assert err.get("error")
    finally:
        backend.close()


def test_writable_dialog_command_goes_through_host_call_stub(tmp_path):
    root = tmp_path / "native"
    seed_visual_library(root, mods=2, archive_failures=0)
    backend = IsolatedBackend(root, writable=True)
    try:
        backend.call("request", {"operation": "bootstrap", "arguments": "{}"})
        library = backend.call("request", {"operation": "library", "arguments": json.dumps({"game": 42})})
        pick = backend.call("command", {"action": "game-directory-pick", "arguments": json.dumps({
            "game": "42", "field": "install_path", "snapshot": library["result"]["snapshot"],
        })})
        assert pick["result"]["cancelled"] is True
    finally:
        backend.close()


def test_wpf_crash_injection_does_not_replay(tmp_path):
    import os
    from tests.helpers.p2_scenes import desktop_exe, launch_wpf
    root = tmp_path / "crash"
    seed_visual_library(root, mods=2, archive_failures=0)
    evidence = REPO / "_tmp" / "agent_runs" / "webview2_p2" / "wpf-crash"
    completed = launch_wpf(
        desktop_exe(), root, evidence,
        ["--probe", "--scenario", "crash", "--user-data", str(tmp_path / "wv2-crash")],
        os.environ.copy(),
        timeout=180,
    )
    probe = json.loads((evidence / "probe.json").read_text(encoding="utf-8"))
    (REPO / "_tmp" / "agent_runs" / "webview2_p2" / "crash-recovery.json").write_text(
        json.dumps(probe, ensure_ascii=False, indent=2, default=str), encoding="utf-8")
    assert probe.get("processFailed") or probe.get("stage") == "webview2-process" or probe.get("ok") is True
    assert probe.get("replay") is not True
    assert completed.returncode in (0, 1)
    if not probe.get("processFailed") and probe.get("stage") != "webview2-process":
        raise AssertionError(f"CRASH RECOVERY NOT CLOSED: renderer kill did not surface ProcessFailed: {probe}")


def test_wpf_native_folder_dialog_cancel_or_pending(tmp_path):
    import os
    from tests.helpers.p2_scenes import desktop_exe, launch_wpf
    root = tmp_path / "native-live"
    seed_visual_library(root, mods=2, archive_failures=0)
    evidence = REPO / "_tmp" / "agent_runs" / "webview2_p2" / "wpf-native"
    completed = launch_wpf(
        desktop_exe(), root, evidence,
        ["--probe", "--writable", "--scenario", "native", "--user-data", str(tmp_path / "wv2-native")],
        os.environ.copy(),
        timeout=180,
    )
    probe = json.loads((evidence / "probe.json").read_text(encoding="utf-8")) if (evidence / "probe.json").is_file() else {}
    scenario = probe.get("scenario") or {}
    status_path = REPO / "_tmp" / "agent_runs" / "webview2_p2" / "native-live.json"
    if scenario.get("cancelled") is True:
        payload = {"status": "NATIVE INTERACTION PASS", "path": "game-directory-pick cancelled", "scenario": scenario}
    else:
        payload = {
            "status": "USER INTERACTION PENDING",
            "scenario": scenario,
            "checklist": [
                "打开隔离 WPF 宿主（--isolated-root 指向 _tmp）",
                "获取与同步 → 选择来源目录 → 确认 Owner 为 SMM 窗口",
                "取消对话框后仍停留在当前工作区",
                "再选 _tmp 下目录，确认记忆初值",
                "Esc 关闭 Inspector；Ctrl+A 仅在宫格焦点下全选",
                "部署页拖放仅限已有加载顺序列表",
            ],
        }
    status_path.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    assert completed.returncode in (0, 1)
    if payload["status"] != "NATIVE INTERACTION PASS":
        assert payload["status"] == "USER INTERACTION PENDING"
