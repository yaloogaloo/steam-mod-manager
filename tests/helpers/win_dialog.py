"""Find and dismiss a dialog owned by a specific process. No production paths."""
from __future__ import annotations

import ctypes
from ctypes import wintypes

user32 = ctypes.WinDLL("user32", use_last_error=True)
WM_CLOSE = 0x0010
WM_KEYDOWN = 0x0100
VK_ESCAPE = 0x1B

WNDENUMPROC = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)
user32.EnumWindows.argtypes = [WNDENUMPROC, wintypes.LPARAM]
user32.GetWindowThreadProcessId.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.DWORD)]
user32.IsWindowVisible.argtypes = [wintypes.HWND]
user32.GetClassNameW.argtypes = [wintypes.HWND, wintypes.LPWSTR, ctypes.c_int]
user32.GetWindowTextW.argtypes = [wintypes.HWND, wintypes.LPWSTR, ctypes.c_int]
user32.PostMessageW.argtypes = [wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM]


def _text(hwnd, fn, size=512) -> str:
    buf = ctypes.create_unicode_buffer(size)
    fn(hwnd, buf, size)
    return buf.value


def list_visible_windows(pid: int) -> list[dict]:
    found: list[dict] = []

    def callback(hwnd, _lparam):
        proc = wintypes.DWORD()
        user32.GetWindowThreadProcessId(hwnd, ctypes.byref(proc))
        if proc.value != pid or not user32.IsWindowVisible(hwnd):
            return True
        found.append({
            "hwnd": int(hwnd),
            "class": _text(hwnd, user32.GetClassNameW, 256),
            "title": _text(hwnd, user32.GetWindowTextW),
        })
        return True

    user32.EnumWindows(WNDENUMPROC(callback), 0)
    return found


def dismiss_owned_dialog(pid: int) -> dict | None:
    for item in list_visible_windows(pid):
        cls = item["class"]
        if cls in {"#32770", "CabinetWClass"} or "Dialog" in cls:
            user32.PostMessageW(item["hwnd"], WM_CLOSE, 0, 0)
            return item
    return None


IDOK = 1
BM_CLICK = 0x00F5
user32.GetDlgItem.argtypes = [wintypes.HWND, ctypes.c_int]
user32.GetDlgItem.restype = wintypes.HWND
user32.SetForegroundWindow.argtypes = [wintypes.HWND]


def owned_dialogs(pid: int) -> list[dict]:
    return [
        item for item in list_visible_windows(pid)
        if item["class"] in {"#32770", "CabinetWClass"} or "Dialog" in item["class"]
    ]


def send_escape(hwnd: int) -> None:
    user32.SetForegroundWindow(hwnd)
    user32.PostMessageW(hwnd, WM_KEYDOWN, VK_ESCAPE, 0)


def click_ok(hwnd: int) -> bool:
    button = user32.GetDlgItem(hwnd, IDOK)
    if not button:
        return False
    user32.SetForegroundWindow(hwnd)
    user32.PostMessageW(button, BM_CLICK, 0, 0)
    return True
