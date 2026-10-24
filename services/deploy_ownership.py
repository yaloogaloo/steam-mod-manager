"""Undeploy ownership when a later deploy overwrote the same target file.

Last successful deploy owns the live file. Removing an older manifest must
not delete that file or restore the older backup over it. The immediate
successor inherits the older backup (or clears it when the file was created
by the mod chain) so a later undeploy does not resurrect the removed mod.
"""

from __future__ import annotations

import logging
from dataclasses import replace
from pathlib import Path

from services.backup_manager import BackupManager
from services.deploy_rules.manifest import (
    DeployManifest,
    ManifestFileEntry,
    load_manifest,
    manifest_path_for,
    save_manifest,
)

logger = logging.getLogger(__name__)


def _stamp(manifest: DeployManifest, folder: Path) -> tuple[str, int, int]:
    text = str(manifest.deploy_time or "")
    try:
        modified = int(manifest_path_for(folder).stat().st_mtime_ns)
    except OSError:
        modified = 0
    try:
        pk = int(str(manifest.mod_id or "0") or 0)
    except (TypeError, ValueError):
        pk = 0
    return text, modified, pk


def _norm(target: str) -> str:
    from services.deploy_op_profile import cached_resolve

    return cached_resolve(target)


def _inherit_backup(
    our_folder: Path,
    our_manifest: DeployManifest,
    our_entry: ManifestFileEntry,
    successor_folder: Path,
    successor_manifest: DeployManifest,
    successor_entry: ManifestFileEntry,
) -> None:
    """Point the successor at the original that existed before *our* deploy."""
    if our_entry.backup is None:
        successor_entry.backup = None
        return
    our_mgr = BackupManager(
        our_folder,
        internal_id=str(our_manifest.internal_id or ""),
        mod_pk=str(our_manifest.mod_id or ""),
    )
    source = our_mgr.resolve_backup_file(our_entry.backup)
    successor_mgr = BackupManager(
        successor_folder,
        internal_id=str(successor_manifest.internal_id or ""),
        mod_pk=str(successor_manifest.mod_id or ""),
    )
    successor_entry.backup = successor_mgr._backup_one(
        source, successor_mgr.backups_root()
    )


def release_superseded_deploy_files(
    *,
    library_root: Path,
    manifest: DeployManifest,
    managed: Path,
) -> DeployManifest:
    """Drop targets a later deployed Mod still claims.

    The returned manifest is what undeploy may delete and restore. The on-disk
    manifest of this Mod is left for the caller to remove after success.
    """
    our_id = str(manifest.mod_id or "").strip()
    our_stamp = _stamp(manifest, managed)
    try:
        our_folder = Path(managed).resolve()
    except OSError:
        our_folder = Path(managed)

    from services.file_ops import ModFileManager

    try:
        folders = ModFileManager(library_root).list_managed_mods()
    except OSError:
        return manifest

    later: dict[str, list[tuple[tuple[str, int, int], Path, DeployManifest, ManifestFileEntry]]] = {}
    for folder in folders:
        try:
            if Path(folder).resolve() == our_folder:
                continue
        except OSError:
            if Path(folder) == our_folder:
                continue
        other = load_manifest(folder)
        if other is None or not other.files:
            continue
        other_id = str(other.mod_id or "").strip()
        if our_id and other_id == our_id:
            continue
        stamp = _stamp(other, folder)
        if stamp <= our_stamp:
            continue
        for entry in other.files:
            if not str(entry.target or "").strip():
                continue
            later.setdefault(_norm(entry.target), []).append(
                (stamp, Path(folder), other, entry)
            )

    if not later:
        return manifest

    yielded: set[str] = set()
    dirty: dict[int, tuple[Path, DeployManifest]] = {}
    for entry in manifest.files:
        if not str(entry.target or "").strip():
            continue
        key = _norm(entry.target)
        owners = later.get(key)
        if not owners:
            continue
        yielded.add(key)
        owners.sort(key=lambda item: item[0])
        _stamp_value, folder, other, successor_entry = owners[0]
        try:
            _inherit_backup(
                our_folder, manifest, entry, folder, other, successor_entry
            )
        except Exception:  # noqa: BLE001
            logger.warning(
                "overwrite successor backup inherit failed target=%s",
                entry.target,
                exc_info=True,
            )
        dirty[id(other)] = (folder, other)

    for folder, other in dirty.values():
        try:
            save_manifest(folder, other)
        except OSError:
            logger.warning(
                "failed to record successor ownership folder=%s",
                folder,
                exc_info=True,
            )

    if not yielded:
        return manifest
    kept = [
        entry
        for entry in manifest.files
        if not str(entry.target or "").strip() or _norm(entry.target) not in yielded
    ]
    return replace(manifest, files=kept)


__all__ = ["release_superseded_deploy_files"]
