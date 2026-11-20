"""Named-pipe session. Reader thread posts work onto the Qt GUI thread."""
from __future__ import annotations

import threading
import uuid
from typing import Any, Callable

from PySide6.QtCore import QObject, Qt, Signal, Slot

from desktop.smm_runtime.protocol import (
    decode_body,
    decode_header,
    encode,
    event,
    host_request,
    response,
)


class PipeSession(QObject):
    incoming = Signal(object)

    def __init__(self, handle, dispatcher: Callable[[dict], None]):
        super().__init__()
        self._handle = handle
        self._lock = threading.Lock()
        self._host_wait: dict[str, threading.Event] = {}
        self._host_result: dict[str, dict] = {}
        self._closed = False
        self.incoming.connect(dispatcher, Qt.QueuedConnection)

    @Slot(str)
    def forward_bridge(self, raw: str) -> None:
        self.send(event("bridge.response", raw))

    def start(self) -> None:
        threading.Thread(target=self._read_loop, name="smm-ipc-read", daemon=True).start()

    def send(self, message: dict[str, Any]) -> None:
        payload = encode(message)
        with self._lock:
            self._handle.write(payload)
            self._handle.flush()

    def host_call(self, command: str, params: dict[str, Any], timeout: float = 600) -> dict[str, Any]:
        request_id = uuid.uuid4().hex
        waiter = threading.Event()
        self._host_wait[request_id] = waiter
        self.send(host_request(request_id, command, params))
        if not waiter.wait(timeout):
            self._host_wait.pop(request_id, None)
            raise TimeoutError("宿主桌面操作超时")
        result = self._host_result.pop(request_id, {})
        if result.get("cancelled"):
            return result
        if result.get("error"):
            raise RuntimeError(str(result["error"]))
        return result

    def close(self) -> None:
        self._closed = True
        try:
            self._handle.close()
        except OSError:
            pass

    def _read_loop(self) -> None:
        try:
            while not self._closed:
                header = self._read_exact(4)
                if not header:
                    break
                size = decode_header(header)
                body = self._read_exact(size)
                if not body:
                    break
                message = decode_body(body)
                if message.get("type") == "host_res":
                    request_id = str(message.get("id") or "")
                    waiter = self._host_wait.pop(request_id, None)
                    self._host_result[request_id] = message.get("result") or {}
                    if waiter:
                        waiter.set()
                    continue
                self.incoming.emit(message)
        except OSError:
            self.incoming.emit({"v": 1, "type": "req", "id": "pipe", "cmd": "disconnect", "params": {}})

    def _read_exact(self, size: int) -> bytes:
        chunks = []
        remaining = size
        while remaining:
            piece = self._handle.read(remaining)
            if not piece:
                return b""
            chunks.append(piece)
            remaining -= len(piece)
        return b"".join(chunks)


class IpcHostOps:
    def __init__(self, session: PipeSession):
        self.session = session

    def pick_open_file(self, title: str, name_filter: str, start: str = "") -> str:
        result = self.session.host_call("dialog.file", {"title": title, "filter": name_filter, "start": start, "multiple": False})
        return str(result.get("path") or "")

    def pick_open_files(self, title: str, name_filter: str, start: str = "") -> list[str]:
        result = self.session.host_call("dialog.file", {"title": title, "filter": name_filter, "start": start, "multiple": True})
        return [str(path) for path in (result.get("paths") or [])]

    def pick_directory(self, title: str, start: str = "") -> str:
        result = self.session.host_call("dialog.folder", {"title": title, "start": start})
        return str(result.get("path") or "")

    def open_url(self, url: str) -> bool:
        result = self.session.host_call("shell.open_url", {"url": url})
        return bool(result.get("ok"))

    def open_path(self, path) -> bool:
        result = self.session.host_call("shell.open_path", {"path": str(path)})
        return bool(result.get("ok"))
