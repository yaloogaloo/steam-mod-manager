"""Drive the isolated Python backend over a named pipe without WPF."""
from __future__ import annotations

import json
import subprocess
import sys
import threading
import time
from pathlib import Path
from uuid import uuid4

from desktop.smm_runtime.protocol import decode_body, decode_header, encode, request
from desktop.smm_runtime.winpipe import create_server


class IsolatedBackend:
    def __init__(self, root: Path, *, writable: bool = False, host_result: dict | None = None, executable: Path | None = None):
        self.root = Path(root)
        self.host_result = host_result or {"cancelled": True, "path": "", "paths": [], "ok": True, "stub": True}
        self.name = "smm-p2-" + uuid4().hex[:12]
        self.events: list[dict] = []
        self._errors: list[BaseException] = []
        self._ready = threading.Event()
        self._handle = None
        self._serial = 0
        self._thread = threading.Thread(target=self._server, daemon=True)
        self._thread.start()
        repo = Path(__file__).resolve().parents[2]
        packed = Path(executable) if executable else None
        if packed is not None:
            args = [str(packed), "--pipe", self.name, "--isolated-root", str(self.root)]
            cwd = str(packed.parent)
            hello_timeout = 90
        else:
            args = [sys.executable, "-u", "-m", "desktop.smm_runtime", "--pipe", self.name, "--isolated-root", str(self.root)]
            cwd = str(repo)
            hello_timeout = 20
        if writable:
            args.append("--writable")
        log_path = self.root / "ipc-backend.log"
        self.process = subprocess.Popen(
            args + ["--log-file", str(log_path)],
            cwd=cwd,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
        )
        self._drain = threading.Thread(target=self._drain_stdout, daemon=True)
        self._drain.start()
        deadline = time.time() + hello_timeout
        while time.time() < deadline:
            if self._ready.wait(0.4):
                break
            if self.process.poll() is not None:
                break
        if not self._ready.is_set() or self._errors or not self.events or self.events[0].get("type") != "hello":
            try:
                self.close()
            except Exception:
                pass
            raise TimeoutError("backend did not complete hello")

    def _drain_stdout(self):
        stream = self.process.stdout
        if stream is None:
            return
        try:
            sink = self.root / "ipc-backend-stdout.log"
            with sink.open("w", encoding="utf-8") as handle:
                for line in stream:
                    handle.write(line)
                    handle.flush()
        except OSError:
            pass

    def _read(self):
        header = self._handle.read(4)
        if not header:
            return None
        size = decode_header(header)
        return decode_body(self._handle.read(size))

    def _server(self):
        try:
            self._handle = create_server(self.name)
            hello = self._read()
            if hello is None or hello.get("type") != "hello":
                self._errors.append(RuntimeError(f"backend hello failed: {hello}"))
                self._ready.set()
                return
            self.events.append(hello)
            self._ready.set()
            while True:
                message = self._read()
                if message is None:
                    break
                if message.get("type") == "host":
                    self._handle.write(encode({
                        "v": 1, "type": "host_res", "id": message.get("id"),
                        "result": dict(self.host_result),
                    }))
                    self._handle.flush()
                    continue
                self.events.append(message)
        except BaseException as exc:  # noqa: BLE001
            self._errors.append(exc)
            self._ready.set()

    def call(self, cmd: str, params: dict, *, timeout: float = 20, request_id: str | None = None) -> dict:
        self._serial += 1
        request_id = request_id or str(self._serial)
        payload = dict(params)
        if cmd == "request":
            payload.setdefault("request_id", request_id)
        elif cmd == "command":
            payload.setdefault("request_id", request_id)
        self._handle.write(encode(request(request_id, cmd, payload)))
        self._handle.flush()
        deadline = time.time() + timeout
        while time.time() < deadline:
            for item in list(self.events):
                if item and item.get("name") == "bridge.response":
                    body = json.loads(item["payload"])
                    if str(body.get("request")) == request_id and ("result" in body or "error" in body):
                        self.events.remove(item)
                        return body
            time.sleep(0.02)
        names = [item.get("name") or item.get("type") for item in self.events[-12:]]
        raise TimeoutError(f"no response for {cmd} {params} recent={names}")

    def close(self):
        try:
            if self._handle:
                self._handle.write(encode({"v": 1, "type": "req", "id": "shutdown", "cmd": "shutdown", "params": {}}))
                self._handle.flush()
        except OSError:
            pass
        try:
            self.process.communicate(timeout=8)
        except subprocess.TimeoutExpired:
            self.process.kill()
            self.process.communicate()
        if self._handle:
            try:
                self._handle.close()
            except OSError:
                pass
        if self._errors:
            raise self._errors[0]
