"""Locate the existing production data root without creating a new one."""
from __future__ import annotations

import sys
from pathlib import Path

from core.paths import DATABASE_FILENAME, DATA_DIR_NAME


def configured_application_dir() -> str:
    from PySide6.QtCore import QSettings

    return str(QSettings("SteamModManager", "WorkshopLibrary").value("paths/application_dir", "", str) or "")


def resolve_existing_application_root(configured: str) -> Path | None:
    if not configured:
        return None
    root = Path(configured)
    if root.is_absolute() and (root / DATA_DIR_NAME / DATABASE_FILENAME).is_file():
        return root.resolve()
    return None


def existing_production_root() -> Path | None:
    return resolve_existing_application_root(configured_application_dir())


def existing_production_database() -> Path | None:
    root = existing_production_root()
    if root is None:
        return None
    return root / DATA_DIR_NAME / DATABASE_FILENAME


def is_install_tree(root: Path) -> bool:
    if not getattr(sys, "frozen", False):
        return False
    install = Path(sys.executable).resolve().parent
    resolved = root.resolve()
    try:
        resolved.relative_to(install)
        return True
    except ValueError:
        return False
