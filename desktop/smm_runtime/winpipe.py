"""Byte-mode local named pipes with overlapped duplex I/O."""
from __future__ import annotations

import ctypes
import threading
from ctypes import wintypes

kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)

GENERIC_READ = 0x80000000
GENERIC_WRITE = 0x40000000
PIPE_CLIENT_ACCESS = 0x00100003  # SYNCHRONIZE | FILE_READ_DATA | FILE_WRITE_DATA
OPEN_EXISTING = 3
PIPE_ACCESS_DUPLEX = 0x00000003
PIPE_TYPE_BYTE = 0x00000000
PIPE_WAIT = 0x00000000
FILE_FLAG_OVERLAPPED = 0x40000000
INVALID_HANDLE_VALUE = ctypes.c_void_p(-1).value
ERROR_IO_PENDING = 997
ERROR_PIPE_CONNECTED = 535
ERROR_BROKEN_PIPE = 109
ERROR_NO_DATA = 232
ERROR_ACCESS_DENIED = 5


class OVERLAPPED(ctypes.Structure):
    _fields_ = [
        ("Internal", ctypes.c_ulonglong),
        ("InternalHigh", ctypes.c_ulonglong),
        ("Offset", wintypes.DWORD),
        ("OffsetHigh", wintypes.DWORD),
        ("hEvent", wintypes.HANDLE),
    ]


kernel32.CreateNamedPipeW.argtypes = [
    wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD, wintypes.DWORD,
    wintypes.DWORD, wintypes.DWORD, wintypes.DWORD, wintypes.LPVOID,
]
kernel32.CreateNamedPipeW.restype = wintypes.HANDLE
kernel32.ConnectNamedPipe.argtypes = [wintypes.HANDLE, ctypes.c_void_p]
kernel32.ConnectNamedPipe.restype = wintypes.BOOL
kernel32.CreateFileW.argtypes = [
    wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD, wintypes.LPVOID,
    wintypes.DWORD, wintypes.DWORD, wintypes.HANDLE,
]
kernel32.CreateFileW.restype = wintypes.HANDLE
kernel32.WaitNamedPipeW.argtypes = [wintypes.LPCWSTR, wintypes.DWORD]
kernel32.WaitNamedPipeW.restype = wintypes.BOOL
kernel32.ReadFile.argtypes = [wintypes.HANDLE, wintypes.LPVOID, wintypes.DWORD, ctypes.POINTER(wintypes.DWORD), ctypes.POINTER(OVERLAPPED)]
kernel32.ReadFile.restype = wintypes.BOOL
kernel32.WriteFile.argtypes = [wintypes.HANDLE, wintypes.LPCVOID, wintypes.DWORD, ctypes.POINTER(wintypes.DWORD), ctypes.POINTER(OVERLAPPED)]
kernel32.WriteFile.restype = wintypes.BOOL
kernel32.GetOverlappedResult.argtypes = [wintypes.HANDLE, ctypes.POINTER(OVERLAPPED), ctypes.POINTER(wintypes.DWORD), wintypes.BOOL]
kernel32.GetOverlappedResult.restype = wintypes.BOOL
kernel32.CreateEventW.argtypes = [wintypes.LPVOID, wintypes.BOOL, wintypes.BOOL, wintypes.LPCWSTR]
kernel32.CreateEventW.restype = wintypes.HANDLE
kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
kernel32.CloseHandle.restype = wintypes.BOOL


def full_name(name: str) -> str:
    if name.startswith("\\\\"):
        return name
    return "\\\\.\\pipe\\" + name


class PipeIO:
    def __init__(self, handle: int):
        if handle in (0, INVALID_HANDLE_VALUE, None):
            raise OSError(ctypes.get_last_error() or 1, "named pipe handle invalid")
        self._handle = int(handle)
        self._write_lock = threading.Lock()
        self._closed = False

    def read(self, size: int) -> bytes:
        if size <= 0 or self._closed:
            return b""
        buffer = ctypes.create_string_buffer(size)
        overlapped = OVERLAPPED()
        overlapped.hEvent = kernel32.CreateEventW(None, True, False, None)
        try:
            transferred = wintypes.DWORD(0)
            ok = kernel32.ReadFile(self._handle, buffer, size, ctypes.byref(transferred), ctypes.byref(overlapped))
            if not ok:
                err = ctypes.get_last_error()
                if err in (ERROR_BROKEN_PIPE, ERROR_NO_DATA):
                    return b""
                if err != ERROR_IO_PENDING:
                    raise OSError(err, "ReadFile failed")
                if not kernel32.GetOverlappedResult(self._handle, ctypes.byref(overlapped), ctypes.byref(transferred), True):
                    err = ctypes.get_last_error()
                    if err in (ERROR_BROKEN_PIPE, ERROR_NO_DATA):
                        return b""
                    raise OSError(err, "GetOverlappedResult(read) failed")
            return buffer.raw[: transferred.value]
        finally:
            kernel32.CloseHandle(overlapped.hEvent)

    def write(self, data: bytes) -> int:
        payload = bytes(data)
        if not payload:
            return 0
        with self._write_lock:
            offset = 0
            while offset < len(payload):
                overlapped = OVERLAPPED()
                overlapped.hEvent = kernel32.CreateEventW(None, True, False, None)
                try:
                    transferred = wintypes.DWORD(0)
                    chunk = payload[offset:]
                    buf = ctypes.create_string_buffer(chunk, len(chunk))
                    ok = kernel32.WriteFile(self._handle, buf, len(chunk), ctypes.byref(transferred), ctypes.byref(overlapped))
                    if not ok:
                        err = ctypes.get_last_error()
                        if err != ERROR_IO_PENDING:
                            raise OSError(err, "WriteFile failed")
                        if not kernel32.GetOverlappedResult(self._handle, ctypes.byref(overlapped), ctypes.byref(transferred), True):
                            raise OSError(ctypes.get_last_error(), "GetOverlappedResult(write) failed")
                    offset += transferred.value
                finally:
                    kernel32.CloseHandle(overlapped.hEvent)
            return len(payload)

    def flush(self) -> None:
        return None

    def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        kernel32.CloseHandle(self._handle)


def create_server(name: str):
    handle = kernel32.CreateNamedPipeW(
        full_name(name), PIPE_ACCESS_DUPLEX | FILE_FLAG_OVERLAPPED, PIPE_TYPE_BYTE | PIPE_WAIT,
        1, 65536, 65536, 0, None,
    )
    if handle in (0, INVALID_HANDLE_VALUE):
        raise OSError(ctypes.get_last_error(), "CreateNamedPipe failed")
    overlapped = OVERLAPPED()
    overlapped.hEvent = kernel32.CreateEventW(None, True, False, None)
    try:
        ok = kernel32.ConnectNamedPipe(handle, ctypes.byref(overlapped))
        if not ok:
            err = ctypes.get_last_error()
            if err == ERROR_PIPE_CONNECTED:
                return PipeIO(handle)
            if err != ERROR_IO_PENDING:
                kernel32.CloseHandle(handle)
                raise OSError(err, "ConnectNamedPipe failed")
            transferred = wintypes.DWORD(0)
            if not kernel32.GetOverlappedResult(handle, ctypes.byref(overlapped), ctypes.byref(transferred), True):
                err = ctypes.get_last_error()
                kernel32.CloseHandle(handle)
                raise OSError(err, "ConnectNamedPipe wait failed")
        return PipeIO(handle)
    finally:
        kernel32.CloseHandle(overlapped.hEvent)


def connect_client(name: str, retries: int = 80):
    path = full_name(name)
    last = 0
    for _ in range(max(1, retries)):
        handle = kernel32.CreateFileW(
            path, PIPE_CLIENT_ACCESS, 0, None, OPEN_EXISTING, FILE_FLAG_OVERLAPPED, None,
        )
        if handle not in (0, INVALID_HANDLE_VALUE, None):
            return PipeIO(handle)
        last = ctypes.get_last_error()
        if last == ERROR_ACCESS_DENIED:
            break
        kernel32.WaitNamedPipeW(path, 250)
    raise OSError(last or 2, "CreateFile named pipe failed")
