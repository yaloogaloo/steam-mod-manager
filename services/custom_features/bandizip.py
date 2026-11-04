"""Bandizip console commands. Arguments are a list and shell is never used."""
from __future__ import annotations

import os
import subprocess
import threading
from pathlib import Path

from services.custom_features.mod_archive import ArchiveCancelled, ArchiveToolError, assert_7z_file


def compress_args(exe: Path, archive: Path, folder: Path, level: int) -> list[str]:
    return [
        str(exe), "c", "-fmt:7z", f"-l:{int(level)}", "-r", "-storeroot:yes", "-y",
        str(archive), str(folder),
    ]


def test_args(exe: Path, archive: Path) -> list[str]:
    return [str(exe), "t", "-y", str(archive)]


class BandizipTool:
    def __init__(self) -> None:
        self._guard = threading.Lock()
        self._proc: subprocess.Popen | None = None

    def cancel_active(self) -> None:
        with self._guard:
            proc = self._proc
        if proc is not None and proc.poll() is None:
            _kill(proc)

    def compress(self, exe: Path, archive: Path, folder: Path, level: int, cancel: threading.Event) -> None:
        self._run(compress_args(exe, archive, folder, level), cancel)
        assert_7z_file(archive)

    def test(self, exe: Path, archive: Path, cancel: threading.Event) -> None:
        self._run(test_args(exe, archive), cancel)
        assert_7z_file(archive)

    def _run(self, args: list[str], cancel: threading.Event) -> None:
        if cancel.is_set():
            raise ArchiveCancelled()
        flags = {}
        if os.name == "nt":
            flags["creationflags"] = subprocess.CREATE_NO_WINDOW
        proc = subprocess.Popen(
            args,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            shell=False,
            **flags,
        )
        with self._guard:
            self._proc = proc
        try:
            while proc.poll() is None:
                if cancel.is_set():
                    _kill(proc)
                    raise ArchiveCancelled()
                try:
                    proc.wait(timeout=0.2)
                except subprocess.TimeoutExpired:
                    continue
            if cancel.is_set():
                raise ArchiveCancelled()
            if proc.returncode != 0:
                raise ArchiveToolError(f"压缩工具退出码 {proc.returncode}")
        finally:
            with self._guard:
                if self._proc is proc:
                    self._proc = None


def _kill(proc: subprocess.Popen) -> None:
    if proc.poll() is not None:
        return
    proc.terminate()
    try:
        proc.wait(timeout=2)
        return
    except subprocess.TimeoutExpired:
        proc.kill()
    try:
        proc.wait(timeout=2)
    except subprocess.TimeoutExpired:
        if os.name == "nt":
            subprocess.run(
                ["taskkill", "/PID", str(proc.pid), "/T", "/F"],
                capture_output=True,
                shell=False,
                check=False,
            )
