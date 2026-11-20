"""Length-prefixed JSON frames for the WPF ↔ Python pipe."""
from __future__ import annotations

import json
import struct
from typing import Any

PROTOCOL_VERSION = 1
MAX_FRAME = 8 * 1024 * 1024
HEADER = struct.Struct("<I")


def encode(message: dict[str, Any]) -> bytes:
    payload = json.dumps(message, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    if len(payload) > MAX_FRAME:
        raise ValueError("IPC frame too large")
    return HEADER.pack(len(payload)) + payload


def decode_header(header: bytes) -> int:
    if len(header) != HEADER.size:
        raise ValueError("truncated IPC header")
    size = HEADER.unpack(header)[0]
    if size <= 0 or size > MAX_FRAME:
        raise ValueError("invalid IPC frame size")
    return size


def decode_body(body: bytes) -> dict[str, Any]:
    message = json.loads(body.decode("utf-8"))
    if not isinstance(message, dict) or int(message.get("v") or 0) != PROTOCOL_VERSION:
        raise ValueError("unsupported IPC protocol")
    return message


def request(request_id: str, command: str, params: Any = None) -> dict[str, Any]:
    return {"v": PROTOCOL_VERSION, "type": "req", "id": request_id, "cmd": command, "params": params or {}}


def response(request_id: str, *, ok: bool, result: Any = None, error: str = "") -> dict[str, Any]:
    out: dict[str, Any] = {"v": PROTOCOL_VERSION, "type": "res", "id": request_id, "ok": ok}
    if ok:
        out["result"] = result
    else:
        out["error"] = {"message": error, "code": "bridge_error"}
    return out


def event(name: str, payload: Any) -> dict[str, Any]:
    return {"v": PROTOCOL_VERSION, "type": "evt", "name": name, "payload": payload}


def host_request(request_id: str, command: str, params: Any = None) -> dict[str, Any]:
    return {"v": PROTOCOL_VERSION, "type": "host", "id": request_id, "cmd": command, "params": params or {}}
