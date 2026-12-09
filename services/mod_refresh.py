"""Mod Detail refresh — local reconcile first, optional one-shot official sync."""

from __future__ import annotations

import logging
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from core.mod_platform import (
    PLATFORM_MODIO,
    PLATFORM_STEAM,
    normalize_platform,
    silent_correct_nexus_workspace_id,
)
from services.library_reconcile import _folder_has_metadata
from services.library_status import CONTENT_CONTENT_MISSING
from services.metadata_ownership import (
    FIELD_COVER,
    FIELD_DESCRIPTION,
    FIELD_DISPLAY_NAME,
    should_apply_official_field,
)
from services.crash_trace import log_exception, traced
from services.metadata_refresh import MetadataRefreshResult

logger = logging.getLogger(__name__)

__all__ = [
    "LocalReconcileResult",
    "ModRefreshResult",
    "reconcile_local_state",
    "refresh_mod",
]


@dataclass
class LocalReconcileResult:
    mod_id: str
    folder_present: bool
    content_status: str = "healthy"
    missing_content: bool = False
    notes: list[str] = field(default_factory=list)


@dataclass
class ModRefreshResult:
    mod_id: str
    success: bool
    local: LocalReconcileResult | None = None
    official_attempted: bool = False
    official_success: bool = False
    official_synced: bool = False
    provider: MetadataRefreshResult | None = None
    managed_path: Path | None = None
    message: str = ""
    error: str = ""

    def to_metadata_refresh_result(self) -> MetadataRefreshResult:
        """Compat shim for existing Detail panel worker handlers."""
        prov = self.provider
        path = (
            (prov.managed_path if prov and prov.managed_path else None)
            or self.managed_path
        )
        # Official sync attempted but failed must surface as UI failure.
        # Previously success=True (local reconcile ok) hid provider errors and
        # made「刷新信息」look like a no-op when metadata was never written.
        if self.official_attempted and not self.official_success:
            return MetadataRefreshResult(
                mod_id=self.mod_id,
                success=False,
                skipped=False,
                renamed=bool(prov and prov.renamed),
                managed_path=path,
                old_path=(prov.old_path if prov and prov.old_path else None) or path,
                title=prov.title if prov else "",
                error=self.error or self.message or "官方信息同步失败",
                cover_path=prov.cover_path if prov else "",
                message=self.message,
            )
        return MetadataRefreshResult(
            mod_id=self.mod_id,
            success=self.success,
            skipped=not self.official_attempted and self.success,
            renamed=bool(prov and prov.renamed),
            managed_path=path,
            old_path=(prov.old_path if prov and prov.old_path else None) or path,
            title=prov.title if prov else "",
            error=self.error,
            cover_path=prov.cover_path if prov else "",
            message=self.message,
        )


def reconcile_local_state(
    mod_id: int | str,
    managed_path: str | Path | None,
    *,
    library_root: str | Path | None = None,
    db=None,
) -> LocalReconcileResult:
    """
    Recompute folder/content/backup-related state from disk — no network I/O.

    ARCHITECTURE RULE: Content Missing is persisted only via
    ``services.content_status_eval.persist_evaluated_content_status``.
    Do not reintroduce direct ``content_status=content_missing`` writes here
    outside that evaluator.
    """
    from core.db_manager import get_db
    from services.content_status_eval import persist_evaluated_content_status
    from services.metadata_backup import mark_missing

    database = db if db is not None else get_db()
    mid = str(mod_id or "").strip()
    notes: list[str] = []

    from services.path_lifecycle import resolve_managed_folder

    resolved = resolve_managed_folder(mid, hint_path=managed_path, db=database)
    folder = resolved.path
    if folder is None or not folder.is_dir():
        healed = resolve_managed_folder(mid, db=database)
        if healed.path is not None and healed.path.is_dir():
            folder = healed.path
            notes.append(f"path_healed_from={healed.resolved_from}")
    elif resolved.stale_hint and resolved.resolved_from != "hint":
        notes.append(f"path_healed_from={resolved.resolved_from}")

    logger.info("[refresh] mod_id=%s local reconcile started", mid)

    if folder is None or not folder.is_dir():
        mark_missing(mid)
        row = database.get_mod_backup_row(mid) or {}
        bstatus = str(row.get("backup_status") or "").strip()
        cs = persist_evaluated_content_status(
            mid,
            None,
            db=database,
            folder_present=False,
            backup_status=bstatus,
            sync_sticky_marker=False,
        )
        try:
            from services.mod_fs_observer import touch_observation_stamp

            touch_observation_stamp(mid, db=database, managed_path=None)
        except Exception:  # noqa: BLE001
            logger.debug("fs observation stamp after missing failed for %s", mid)
        logger.info(
            "[refresh] mod_id=%s folder missing content_status=%s",
            mid,
            cs,
        )
        return LocalReconcileResult(
            mod_id=mid,
            folder_present=False,
            content_status=cs,
            missing_content=False,
            notes=["folder_missing"],
        )

    meta_missing = not _folder_has_metadata(folder)
    row = database.get_mod_backup_row(mid) or {}
    backup_status = str(row.get("backup_status") or "").strip()

    # ARCHITECTURE RULE: local reconcile is path/content fact evaluation.
    # It must not unconditionally mark_backup_dirty — only real metadata
    # writes (provider refresh / user edit / import) may dirty backup.

    # Local archive / sidecar rescan (no remote providers)
    try:
        from services.info_sidecar import rescan_mod_folder

        plat = normalize_platform(str(row.get("platform") or ""))
        if plat == "nexus":
            silent_correct_nexus_workspace_id(mid)
        rescan_mod_folder(folder, mod_id=mid, db=database)
        if plat == "nexus":
            silent_correct_nexus_workspace_id(mid)
        notes.append("local_rescan")
    except Exception as exc:  # noqa: BLE001
        logger.debug("local rescan failed for %s: %s", mid, exc)

    try:
        # Align managed content-unit index with disk before path/hash reconcile.
        # Same helper as content-rescan / Inspector detail — not a second Other path.
        from services.importers.source_files import persist_reconciled_managed_files

        row_plat = normalize_platform(str(row.get("platform") or ""))
        if persist_reconciled_managed_files(
            database, mid, folder, platform=row_plat, sync_sidecar=True
        ):
            notes.append("managed_file_list_reconciled")
    except Exception as exc:  # noqa: BLE001
        logger.debug("managed file list reconcile failed for %s: %s", mid, exc)
        notes.append("managed_file_list_reconcile_failed")

    try:
        from services.local_file_index import reconcile_local_files

        recon = reconcile_local_files(mid, managed_path=folder, db=database)
        if recon.updated:
            notes.append("archive_source_reconciled")
            try:
                from services.mod_fs_observer import note_mod_files_projection_touch

                note_mod_files_projection_touch(mid)
            except Exception:  # noqa: BLE001
                pass
        if recon.replacement_candidates:
            notes.append(
                f"archive_replacement_candidates={len(recon.replacement_candidates)}"
            )
    except Exception as exc:  # noqa: BLE001 — local file errors must not block refresh
        logger.debug("local file reconcile failed for %s: %s", mid, exc)
        notes.append("local_file_reconcile_failed")

    # Sole legal writer of content_missing / healthy for present folders.
    cs = persist_evaluated_content_status(
        mid,
        folder,
        db=database,
        folder_present=True,
        backup_status=backup_status,
        metadata_missing=meta_missing,
        sync_sticky_marker=True,
    )
    missing = cs == CONTENT_CONTENT_MISSING

    try:
        from services.mod_fs_observer import touch_observation_stamp

        touch_observation_stamp(mid, db=database, managed_path=folder)
    except Exception:  # noqa: BLE001
        logger.debug("fs observation stamp after reconcile failed for %s", mid)

    logger.info(
        "[refresh] mod_id=%s local reconcile done content_status=%s folder_present=1",
        mid,
        cs,
    )
    return LocalReconcileResult(
        mod_id=mid,
        folder_present=True,
        content_status=cs,
        missing_content=missing,
        notes=notes,
    )


def _should_attempt_official_sync(db, mod_id: str) -> bool:
    return not db.is_official_metadata_synced(mod_id)


def _resolve_refresh_folder(
    mid: str,
    managed_path: str | Path,
    *,
    db=None,
) -> Path:
    """Resolve live managed folder; heal stale UI hints via DB last_known_path."""
    from services.path_lifecycle import resolve_refresh_folder

    return resolve_refresh_folder(mid, managed_path, db=db)


@traced("refresh_mod")
def refresh_mod(
    mod_id: int | str,
    managed_path: str | Path,
    *,
    platform: str = "",
    library_root: str | Path | None = None,
    source_url: str = "",
    db=None,
    steam_client=None,
    download_cover=True,
) -> ModRefreshResult:
    """
    Detail refresh entry: local reconcile always; official provider at most once
    per mod lifetime (until first successful sync).
    """
    from core.db_manager import get_db
    from services.identity_service import lifecycle_scope
    from services.path_lifecycle import resolve_managed_folder

    database = db if db is not None else get_db()
    from services.cloud_backup.metadata_projection import projection_for
    mid = str(mod_id or "").strip()
    plat = normalize_platform(platform)

    with lifecycle_scope("refresh"):
        folder = _resolve_refresh_folder(mid, managed_path, db=database)

        projected = projection_for(database, mid) is not None
        local = (LocalReconcileResult(mid, folder_present=False) if projected else
                 reconcile_local_state(mid, folder, library_root=library_root, db=database))

        if not _should_attempt_official_sync(database, mid):
            logger.info(
                "[refresh] mod_id=%s official metadata already synced; network refresh skipped",
                mid,
            )
            msg = "已刷新本地状态"
            if not local.folder_present and not projected:
                msg = "已刷新本地状态（Mod 目录缺失）"
            return ModRefreshResult(
                mod_id=mid,
                success=True,
                local=local,
                official_attempted=False,
                official_synced=True,
                managed_path=folder,
                message=msg,
            )

        logger.info(
            "[refresh] mod_id=%s official metadata not synced; attempting initial provider sync",
            mid,
        )

        provider_result: MetadataRefreshResult | None = None
        try:
            if plat == PLATFORM_STEAM:
                from services.metadata_refresh import refresh_steam_mod_metadata

                provider_result = refresh_steam_mod_metadata(
                    mid,
                    folder,
                    library_root=library_root,
                    client=steam_client,
                    download_cover=download_cover,
                    force=True,
                    allow_official_sync=True,
                    db=database,
                )
            elif plat == PLATFORM_MODIO:
                from services.modio_metadata_refresh import refresh_modio_mod_metadata

                provider_result = refresh_modio_mod_metadata(
                    mid,
                    folder,
                    library_root=library_root,
                    source_url=source_url,
                    allow_official_sync=True,
                    db=database,
                )
            else:
                # Nexus / GitHub / other — local only; mark synced if folder exists
                if local.folder_present or projected:
                    database.set_official_metadata_synced(mid, True)
                return ModRefreshResult(
                    mod_id=mid,
                    success=True,
                    local=local,
                    official_attempted=False,
                    official_synced=database.is_official_metadata_synced(mid),
                    managed_path=folder,
                    message="已刷新本地状态",
                )
        except Exception as exc:  # noqa: BLE001
            log_exception(
                "refresh_mod.provider_sync_callback",
                mod_id=mid,
                platform=plat,
            )
            logger.exception(
                "[refresh] mod_id=%s official metadata sync failed; remains unsynced",
                mid,
            )
            database.set_official_metadata_synced(mid, False)
            return ModRefreshResult(
                mod_id=mid,
                success=True,
                local=local,
                official_attempted=True,
                official_success=False,
                official_synced=False,
                managed_path=folder,
                error=str(exc),
                message="本地状态已刷新，官方信息同步失败",
            )

        assert provider_result is not None
        if provider_result.success and not provider_result.skipped:
            database.set_official_metadata_synced(mid, True)
            logger.info(
                "[refresh] mod_id=%s official metadata sync succeeded; marked synced",
                mid,
            )
            # Reconcile again after official writes (.info / rename / cover)
            final_path = provider_result.managed_path or folder
            if not projected:
                local = reconcile_local_state(mid, final_path, library_root=library_root, db=database)
            return ModRefreshResult(
                mod_id=mid,
                success=True,
                local=local,
                official_attempted=True,
                official_success=True,
                official_synced=True,
                provider=provider_result,
                managed_path=final_path,
                message="已刷新本地状态，并同步官方信息",
            )

        database.set_official_metadata_synced(mid, False)
        logger.error(
            "[MOD_REFRESH_FAILED] mod_id=%s workspace_id=— app_id=0 title=— "
            "stage=official_sync reason=%s exception=—",
            mid,
            provider_result.error or "official metadata sync failed",
        )
        logger.warning(
            "[refresh] mod_id=%s official metadata sync failed; remains unsynced error=%s",
            mid,
            provider_result.error,
        )
        fail_path = (
            provider_result.managed_path
            or resolve_managed_folder(mid, db=database).path
            or folder
        )
        return ModRefreshResult(
            mod_id=mid,
            success=True,
            local=local,
            official_attempted=True,
            official_success=False,
            official_synced=False,
            provider=provider_result,
            managed_path=fail_path,
            error=provider_result.error,
            message="本地状态已刷新，官方信息同步失败",
        )
