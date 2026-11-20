"""IPC framing, isolated Python backend, and WebView2 page assembly."""
from __future__ import annotations

import json
import subprocess
import sys
import threading
import time
from pathlib import Path
from uuid import uuid4

from desktop.smm_runtime.protocol import PROTOCOL_VERSION, decode_body, decode_header, encode, request
from desktop.smm_runtime.winpipe import connect_client, create_server
from frontend.web_bundle import assemble_page, bundle_manifest
from tests.helpers.isolated_library_sandbox import seed_isolated_library


def test_bundle_matches_qt_and_webview2_pages():
    manifest = bundle_manifest()
    assert "app.js" in manifest["js"] and "custom_features.js" in manifest["js"]
    qt = assemble_page(channel="qt")
    webview = assemble_page(channel="webview2")
    assert "QWebChannel" in qt
    assert "qrc:///qtwebchannel/qwebchannel.js" in qt
    assert "qrc:///qtwebchannel/qwebchannel.js" not in webview
    assert "chrome.webview" in webview
    assert "function rpc(" in qt and "function rpc(" in webview


def test_length_prefixed_frames_roundtrip():
    frame = encode(request("1", "request", {"request_id": "1", "operation": "bootstrap", "arguments": "{}"}))
    size = decode_header(frame[:4])
    body = decode_body(frame[4:4 + size])
    assert body["v"] == PROTOCOL_VERSION
    assert body["cmd"] == "request"
    assert len(frame) == 4 + size


def test_named_pipe_current_user_loopback():
    name = "smm-test-loopback"
    received: list[dict] = []

    def server():
        handle = create_server(name)
        try:
            header = handle.read(4)
            size = decode_header(header)
            received.append(decode_body(handle.read(size)))
            handle.write(encode({"v": PROTOCOL_VERSION, "type": "hello", "ok": True}))
            handle.flush()
        finally:
            handle.close()

    thread = threading.Thread(target=server, daemon=True)
    thread.start()
    client = None
    for _ in range(50):
        try:
            client = connect_client(name)
            break
        except OSError:
            threading.Event().wait(0.05)
    assert client is not None
    try:
        client.write(encode(request("x", "acknowledge", {"request_id": "x"})))
        client.flush()
        header = client.read(4)
        size = decode_header(header)
        hello = decode_body(client.read(size))
        assert hello["ok"] is True
    finally:
        client.close()
    thread.join(5)
    assert received[0]["cmd"] == "acknowledge"


def test_inventory_lists_required_bridge_surface():
    text = Path("desktop/webview2_host/BRIDGE_INVENTORY.json").read_text(encoding="utf-8")
    for needle in ("request", "command", "acknowledge", "response", "deploy", "archive-start"):
        assert needle in text


def test_large_json_frame_is_not_truncated():
    payload = {"v": 1, "type": "evt", "name": "bridge.response", "payload": "x" * (512 * 1024)}
    frame = encode(payload)
    size = decode_header(frame[:4])
    body = decode_body(frame[4:4 + size])
    assert len(body["payload"]) == 512 * 1024


def test_backend_refuses_production_without_isolated_root():
    completed = subprocess.run(
        [sys.executable, "-m", "desktop.smm_runtime", "--pipe", "smm-refused"],
        cwd=Path(__file__).resolve().parents[1],
        capture_output=True,
        text=True,
        timeout=20,
        check=False,
    )
    assert completed.returncode == 2
    assert "isolated-root required" in (completed.stderr or "")


def test_smm_runtime_does_not_import_webengine():
    root = Path("desktop/smm_runtime")
    text = "\n".join(path.read_text(encoding="utf-8") for path in root.glob("*.py"))
    assert "from frontend.web_window" not in text
    assert "import web_window" not in text
    assert "from PySide6.QtWebEngineWidgets" not in text
    assert "from PySide6.QtWebEngineCore" not in text


def test_qt_default_host_ops_are_not_ipc():
    from frontend import host_ops
    assert type(host_ops.get()).__name__ == "HostOps"


def test_isolated_backend_bootstrap_and_concurrent_library(tmp_path):
    root = tmp_path / "sandbox"
    seed_isolated_library(root)
    name = "smm-pytest-" + uuid4().hex[:12]
    events: list[dict] = []
    errors: list[BaseException] = []

    def read_message(handle):
        header = handle.read(4)
        if not header:
            return None
        size = decode_header(header)
        return decode_body(handle.read(size))

    def server():
        handle = create_server(name)
        try:
            hello = read_message(handle)
            events.append(hello)
            handle.write(encode(request("1", "request", {"request_id": "1", "operation": "bootstrap", "arguments": "{}"})))
            handle.flush()
            handle.write(encode(request("2", "request", {"request_id": "2", "operation": "library", "arguments": json.dumps({"game": 42})})))
            handle.flush()
            handle.write(encode(request("3", "request", {"request_id": "3", "operation": "library", "arguments": json.dumps({"game": 99})})))
            handle.flush()
            deadline = time.time() + 30
            while time.time() < deadline:
                message = read_message(handle)
                if message is None:
                    break
                events.append(message)
                responses = [item for item in events if item.get("name") == "bridge.response"]
                if len(responses) >= 3:
                    break
            handle.write(encode({"v": 1, "type": "req", "id": "shutdown", "cmd": "shutdown", "params": {}}))
            handle.flush()
            time.sleep(0.4)
        except BaseException as exc:  # noqa: BLE001
            errors.append(exc)
        finally:
            handle.close()

    thread = threading.Thread(target=server, daemon=True)
    thread.start()
    process = subprocess.Popen(
        [sys.executable, "-u", "-m", "desktop.smm_runtime", "--pipe", name, "--isolated-root", str(root)],
        cwd=Path(__file__).resolve().parents[1],
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
    )
    try:
        thread.join(40)
        try:
            output, _ = process.communicate(timeout=15)
        except subprocess.TimeoutExpired:
            process.kill()
            output, _ = process.communicate()
        assert not errors, errors
        assert process.returncode == 0, output
        responses = [json.loads(item["payload"]) for item in events if item and item.get("name") == "bridge.response"]
        by_id = {row["request"]: row for row in responses}
        assert events[0]["type"] == "hello"
        assert {row["name"] for row in by_id["1"]["result"]["games"]} == {"Alpha Game", "Beta Game"}
        assert by_id["2"]["result"]["assets"][0]["name"] == "Alpha Mod"
        assert by_id["3"]["result"]["assets"][0]["name"] == "Beta Mod"
        assert "error" not in by_id["1"]
        production = str((Path(__file__).resolve().parents[1] / "data" / "mod_manager.db").resolve())
        assert production not in (output or "")
    finally:
        if process.poll() is None:
            process.kill()
