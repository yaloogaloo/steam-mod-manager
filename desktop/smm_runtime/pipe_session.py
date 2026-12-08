"""Named-pipe session. Reader thread posts work onto the Qt GUI thread."""
from __future__ import annotations

import threading
import time
import uuid
from concurrent.futures import Future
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
from services.cloud_backup.import_trace import trace


class PipeSession(QObject):
    incoming = Signal(object)

    def __init__(self, handle, dispatcher: Callable[[dict], None]):
        super().__init__()
        self._handle = handle
        self._lock = threading.Lock()
        self._write_lock = threading.Lock()
        self._host_wait: dict[str, Future] = {}
        self._closed = False
        self.incoming.connect(dispatcher, Qt.QueuedConnection)

    @Slot(str)
    def forward_bridge(self, raw: str) -> None:
        try:
            self.send(event("bridge.response", raw))
        except OSError:
            # The reader/transport has already published disconnect.
            pass

    def start(self) -> None:
        threading.Thread(target=self._read_loop, name="smm-ipc-read", daemon=True).start()

    def send(self, message: dict[str, Any]) -> None:
        payload = encode(message)
        try:
            with self._write_lock:
                with self._lock:
                    if self._closed:
                        raise ConnectionError("Windows 宿主连接已断开")
                self._handle.write(payload)
                self._handle.flush()
        except OSError:
            self._disconnect()
            raise

    def host_call(self, command: str, params: dict[str, Any], timeout: float = 600) -> dict[str, Any]:
        request_id = uuid.uuid4().hex
        waiter = Future()
        oauth = params.get("oauth_trace")
        started = time.monotonic()
        with self._lock:
            if self._closed:
                raise ConnectionError("Windows 宿主连接已断开")
            self._host_wait[request_id] = waiter
        try:
            self.send(host_request(request_id, command, params))
            trace(oauth, "python-host-req", "sent")
            result = waiter.result(timeout)
        except TimeoutError:
            trace(oauth, "python-host-res", "failed", started=started, code="picker_timeout")
            raise TimeoutError("宿主桌面操作超时") from None
        except OSError:
            trace(oauth, "python-host-res", "failed", started=started, code="pipe_disconnected")
            raise
        finally:
            with self._lock:
                self._host_wait.pop(request_id, None)
        if not isinstance(result, dict):
            trace(oauth, "python-host-res", "failed", started=started, code="invalid_host_response")
            raise RuntimeError("Windows 宿主返回了无效结果")
        if result.get("error"):
            trace(oauth, "python-host-res", "failed", started=started, code="native_picker_failed")
            raise RuntimeError(str(result["error"]))
        trace(oauth, "python-host-res", "cancelled" if result.get("cancelled") else "received", started=started)
        return result

    def _mark_closed(self):
        with self._lock:
            if self._closed:
                return False
            self._closed = True
            for waiter in self._host_wait.values():
                waiter.set_exception(ConnectionError("Windows 宿主连接已断开"))
            self._host_wait.clear()
            return True

    def _disconnect(self):
        if self._mark_closed():
            self.incoming.emit({"v": 1, "type": "req", "id": "pipe", "cmd": "disconnect", "params": {}})

    def close(self) -> None:
        self._mark_closed()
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
                    with self._lock:
                        waiter = self._host_wait.pop(request_id, None)
                        if waiter is not None:
                            waiter.set_result(message.get("result"))
                    continue
                self.incoming.emit(message)
        except (OSError, ValueError, TypeError):
            pass
        finally:
            self._disconnect()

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
        return self._single_path(result)

    def pick_oauth_client(self, title: str, name_filter: str, request_id: str) -> str:
        result = self.session.host_call("dialog.file", {
            "title": title, "filter": name_filter, "multiple": False, "oauth_trace": request_id,
        }, timeout=120)
        return self._single_path(result)

    @staticmethod
    def _single_path(result: dict) -> str:
        if result.get("cancelled") is True:
            return ""
        path = result.get("path")
        if not isinstance(path, str) or not path:
            raise RuntimeError("Windows 文件选择器未返回文件路径。")
        return path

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
