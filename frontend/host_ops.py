"""Native desktop operations owned by the visible window host.

Qt WebEngine uses these Qt widgets. The WebView2 host replaces the
implementation so a hidden Python process never shows ownerless dialogs.
"""
from __future__ import annotations

from pathlib import Path


class HostOps:
    def pick_open_file(self, title: str, name_filter: str, start: str = "") -> str:
        from PySide6.QtWidgets import QApplication, QFileDialog

        selected, _ = QFileDialog.getOpenFileName(
            QApplication.activeWindow(), title, start or "", name_filter
        )
        return str(selected or "")

    def pick_open_files(self, title: str, name_filter: str, start: str = "") -> list[str]:
        from PySide6.QtWidgets import QApplication, QFileDialog

        selected, _ = QFileDialog.getOpenFileNames(
            QApplication.activeWindow(), title, start or "", name_filter
        )
        return [str(path) for path in selected or []]

    def pick_directory(self, title: str, start: str = "") -> str:
        from PySide6.QtWidgets import QApplication, QFileDialog

        selected = QFileDialog.getExistingDirectory(
            QApplication.activeWindow(), title, start or ""
        )
        return str(selected or "")

    def open_url(self, url: str) -> bool:
        from PySide6.QtCore import QUrl
        from PySide6.QtGui import QDesktopServices

        return bool(QDesktopServices.openUrl(QUrl(url)))

    def open_path(self, path: str | Path) -> bool:
        from PySide6.QtCore import QUrl
        from PySide6.QtGui import QDesktopServices

        folder = Path(path)
        if not folder.exists():
            return False
        return bool(QDesktopServices.openUrl(QUrl.fromLocalFile(str(folder))))


_ops = HostOps()


def get() -> HostOps:
    return _ops


def set_ops(ops: HostOps) -> None:
    global _ops
    _ops = ops
