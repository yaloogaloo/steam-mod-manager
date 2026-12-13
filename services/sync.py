"""End-to-end sync: scan → metadata → concurrent copy / cover / archive."""

from __future__ import annotations

import logging
import os
import threading
import time
import unicodedata
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass, field
from contextlib import nullcontext
from pathlib import Path

from core.models import ModMetadata
from core.scanner import WorkshopScanner
from core.steam_api import (
    PUBLISHED_DETAILS_CHUNK,
    PUBLISHED_DETAILS_WORKERS,
    SteamWorkshopClient,
)

from . import archive as archive_mod
from .archive import (
    RATE_LIMIT_USER_MESSAGE,
    OfflinePageArchiver,
    SteamArchiveSyncContext,
    _RATE_LIMITED_REASON,
    is_archive_globally_blocked,
    is_stub_offline_page,
    read_archive_status,
)
from .file_ops import COVER_BASENAME, ModFileManager
from .source_timestamp import (
    SourceTimestampDecision,
    compare_source_timestamps,
    normalize_source_timestamp,
)
from .steam_sync_junction import (
    evaluate_steam_sync_update_copy,
    log_steam_sync_junction_decision,
)

logger = logging.getLogger(__name__)


_PRIMARY_SUFFIXES = {
    ".pack", ".pak", ".dll", ".bin", ".bank", ".assets", ".bundle",
    ".ba2", ".bsa", ".esp", ".esm", ".esl",
}


class SyncCancelled(Exception):
    """The user paused out of the run or cancelled before this item was copied."""


def primary_payload_signature(folder: Path | None) -> tuple[int, int]:
    """Max mtime and total size of the first-level payload. No hashing."""
    if folder is None or not os.path.isdir(folder):
        return 0, 0
    best_mtime = 0
    best_size = 0
    other_mtime = 0
    other_size = 0
    matched = False
    try:
        with os.scandir(folder) as entries:
            for entry in entries:
                if not entry.is_file(follow_symlinks=False):
                    continue
                suffix = os.path.splitext(entry.name)[1].lower()
                try:
                    stat = entry.stat(follow_symlinks=False)
                except OSError:
                    continue
                if suffix in _PRIMARY_SUFFIXES:
                    matched = True
                    best_size += int(stat.st_size)
                    best_mtime = max(best_mtime, int(stat.st_mtime))
                elif suffix not in {".json", ".txt", ".url", ".html", ".htm"}:
                    other_size += int(stat.st_size)
                    other_mtime = max(other_mtime, int(stat.st_mtime))
    except OSError:
        return 0, 0
    if matched:
        return best_mtime, best_size
    return other_mtime, other_size


def source_payload_newer(source: Path | None, archive: Path | None) -> bool:
    """True when a first-level payload file is newer or larger than the archive copy.

    The Workshop folder ``st_mtime`` is not an input. Steam can replace a
    ``.pack`` without touching the parent directory time.
    """
    source_mtime, source_size = primary_payload_signature(source)
    archive_mtime, archive_size = primary_payload_signature(archive)
    if source_size <= 0 and source_mtime <= 0:
        return False
    return source_size > archive_size or source_mtime > archive_mtime


def classify_subscribed_workshop(
    *,
    cloud_updated: int | None,
    recorded_updated: int | None,
    acf_updated: int | None,
    archive_exists: bool,
    source_changed: bool,
    has_record: bool,
) -> str:
    """Decide one subscribed Workshop item after the cloud batch.

    Every subscribed id with a database row comes through here. ``skip`` only
    when the cloud time equals a positive recorded ``workshop_time_updated``,
    the archive path exists, and the first-level payload is not newer or
    larger than the archive. NULL and 0 are not baselines. A newer ``.acf``
    ``timeupdated`` is also an update. ``unconfirmed`` means the cloud time
    did not come back.
    """
    if not has_record:
        return "legacy"
    cloud = normalize_source_timestamp(cloud_updated)
    recorded = normalize_source_timestamp(recorded_updated)
    acf = normalize_source_timestamp(acf_updated)
    if cloud is None:
        return "unconfirmed"
    if (
        recorded is None
        or cloud > recorded
        or (acf is not None and cloud > acf)
        or source_changed
    ):
        return "update"
    if archive_exists:
        return "skip"
    return "update"


def classify_local_subscription(
    *,
    cloud_updated: int | None,
    recorded_updated: int | None,
    acf_updated: int | None,
    archive_exists: bool,
    source_changed: bool,
    has_record: bool,
    local_updated: int | None,
) -> str:
    """Classify one local Workshop folder.

    A missing cloud detail (hidden, region-locked, or delisted) is not a drop.
    The folder time and the payload size comparison stay in the same skip /
    update decision as a cloud timestamp.
    """
    verdict = classify_subscribed_workshop(
        cloud_updated=cloud_updated,
        recorded_updated=recorded_updated,
        acf_updated=acf_updated,
        archive_exists=archive_exists,
        source_changed=source_changed,
        has_record=has_record,
    )
    if verdict != "unconfirmed":
        return verdict
    local = normalize_source_timestamp(local_updated)
    if local is not None:
        verdict = classify_subscribed_workshop(
            cloud_updated=local,
            recorded_updated=recorded_updated,
            acf_updated=acf_updated,
            archive_exists=archive_exists,
            source_changed=source_changed,
            has_record=has_record,
        )
        if verdict != "unconfirmed":
            return verdict
    if source_changed or not archive_exists or not has_record:
        return "update" if has_record else "legacy"
    return "skip"


def format_byte_size(size: int) -> str:
    """Bytes as KB, MB, or GB. Values under 1 MB stay in whole KB."""
    value = max(0, int(size or 0))
    kb = value / 1024
    if kb < 1024:
        shown = 0 if value == 0 else max(1, round(kb))
        return f"{shown} KB"
    mb = kb / 1024
    if mb < 1024:
        return f"{mb:.1f} MB"
    return f"{mb / 1024:.2f} GB"


def format_size_kb(kilobytes: int) -> str:
    """``2561520 KB`` is ``2.44 GB``."""
    return format_byte_size(int(kilobytes or 0) * 1024)


def resume_pending_ids(checkpoint: dict | None) -> list[str]:
    """Ids still waiting after an interrupt. Finished ids are not resumed."""
    if not isinstance(checkpoint, dict):
        return []
    if str(checkpoint.get("state") or "") not in {"paused", "interrupted"}:
        return []
    done = {str(item) for item in (checkpoint.get("done") or [])}
    pending: list[str] = []
    for item in checkpoint.get("pending") or []:
        wid = str(item or "").strip()
        if wid and wid not in done and wid not in pending:
            pending.append(wid)
    return pending

# Mod-level offline archive queue (HTML still paced by SteamArchiveLimiter).
OFFLINE_ARCHIVE_MOD_WORKERS = 3

# (phase, current, total, message, **optional kwargs)
# Optional kwargs (backward compatible): current_mod_name, phase_detail,
# in_progress, queued_count, running_count, completed_count
ProgressCallback = Callable[..., None]


@dataclass(frozen=True)
class SyncProgressEvent:
    """Structured sync progress (offline queue may set mod/detail fields)."""

    phase: str
    current: int
    total: int
    message: str
    current_mod_name: str = ""
    phase_detail: str = ""
    in_progress: bool = False
    queued_count: int = 0
    running_count: int = 0
    completed_count: int = 0


def emit_progress(
    on_progress: ProgressCallback | None,
    phase: str,
    current: int,
    total: int,
    message: str,
    *,
    current_mod_name: str = "",
    phase_detail: str = "",
    in_progress: bool = False,
    queued_count: int | None = None,
    running_count: int | None = None,
    completed_count: int | None = None,
) -> None:
    """
    Invoke a progress callback.

    Prefer the extended keyword form; fall back to the legacy 4-arg call so
    older listeners keep working.
    """
    if on_progress is None:
        return
    kwargs: dict[str, object] = {
        "current_mod_name": current_mod_name,
        "phase_detail": phase_detail,
        "in_progress": in_progress,
    }
    if queued_count is not None:
        kwargs["queued_count"] = queued_count
    if running_count is not None:
        kwargs["running_count"] = running_count
    if completed_count is not None:
        kwargs["completed_count"] = completed_count
    try:
        on_progress(phase, current, total, message, **kwargs)
    except TypeError:
        on_progress(phase, current, total, message)


@dataclass
class SyncResult:
    """Outcome of a full or partial library sync."""

    success: list[ModMetadata] = field(default_factory=list)
    updated: list[ModMetadata] = field(default_factory=list)
    skipped: list[ModMetadata] = field(default_factory=list)
    baselined: list[ModMetadata] = field(default_factory=list)
    failed: list[tuple[ModMetadata | None, str]] = field(default_factory=list)
    rate_limited: list[tuple[ModMetadata | None, str]] = field(default_factory=list)
    # Lifecycle counters — sync success requires files AND entities.
    source_count: int = 0
    materialized_count: int = 0
    identity_success_count: int = 0
    entity_created_count: int = 0
    entity_bound_count: int = 0
    library_count: int = 0
    registration_failed: list[tuple[str, str]] = field(default_factory=list)
    # Set when unchanged Workshop items were decided from the local .acf + one SQL read.
    perf_summary: str = ""
    perf_fast: bool = False
    fast_skip_count: int = 0

    @property
    def total_processed(self) -> int:
        return (
            len(self.success)
            + len(self.skipped)
            + len(self.failed)
            + len(self.rate_limited)
        )


@dataclass
class SyncOptions:
    skip_existing: bool = True
    # Full sync never archives by default — offline pages use a dedicated queue.
    archive_pages: bool = False
    download_covers: bool = True
    overwrite_files: bool = False
    recursive_scan: bool = True
    # Concurrency knobs
    io_workers: int | None = None  # default: 2..4 based on CPU
    net_workers: int | None = None  # default: 12
    # Optional HTTP(S)/SOCKS proxy URL. Empty = system auto-detect.
    proxy_url: str = ""
    # Optional Steam browser Cookie string (steamLoginSecure / sessionid / …)
    steam_cookie: str = ""

    # Explicit subset/game admission for the WebEngine isolated workflow.
    full_sync: bool = False
    selected_ids: list[str] | None = None
    app_id: int = 0

    def proxies_dict(self) -> dict[str, str] | None:
        """Convert ``proxy_url`` into a ``requests``-compatible proxies dict."""
        url = (self.proxy_url or "").strip()
        if not url:
            return None
        return {"http": url, "https": url}


def _title_needs_folder_fallback(meta) -> bool:
    from services.workshop_title import is_placeholder_workshop_title

    return is_placeholder_workshop_title(
        getattr(meta, "title", ""),
        str(getattr(meta, "published_file_id", "") or ""),
    )


def _fill_workshop_title(meta, folder) -> None:
    from services.workshop_title import apply_recovered_title

    meta.title = apply_recovered_title(
        getattr(meta, "title", ""),
        str(getattr(meta, "published_file_id", "") or ""),
        folder=folder,
    )


def _visible_text(value) -> str:
    """Drop blank, control, and zero-width characters so a title cannot render empty."""
    text = "".join(
        ch for ch in str(value or "")
        if ch.isprintable() and unicodedata.category(ch) not in {"Cf", "Cc", "Cs"}
    )
    return text.strip()


def _manifest_title(folder: Path) -> str:
    if not folder.is_dir():
        return ""
    import json

    for filename in ("manifest.json", "mod.json", "info.json"):
        path = folder / filename
        if not path.is_file():
            continue
        try:
            data = json.loads(path.read_text(encoding="utf-8")[:65536])
        except (OSError, UnicodeError, ValueError):
            continue
        if not isinstance(data, dict):
            continue
        for key in ("title", "name", "Name", "Title"):
            text = _visible_text(data.get(key))
            if text and not text.isdigit():
                return text
    return ""


class ModSyncService:
    """
    Orchestrate backing up Steam Workshop mods into a managed library.

    Pipeline:
      1. Scan source for numeric ID folders
      2. Early-exit: skip mods already in the library (no network / copy)
      3. Batch-fetch metadata only for mods that still need work
      4. Resolve unique game names (parallel, cache-first)
      5. Concurrent copy (small IO pool) + cover/archive (larger net pool)
      6. Entity registration — every materialized workshop folder must bind
         or create a Steam Mod entity (files alone are not a successful sync)

    ARCHITECTURE RULE
    -----------------
    Sync success means filesystem materialization **and** Mod entity
    registration. Do not rely on later reconcile / UI scans to invent
    missing entities. Do not skip registration for ``skip_existing`` folders.

    FS-first is intentional (not an Import clone):
      * Source of work is already-on-disk Steam Workshop folders.
      * Destination may already exist from a prior incomplete run
        (``skip_existing``); discovery of that folder is required before bind.
      * Do not mint a Library entity until a managed folder is present.
      * Copy / enrich may write Steam platform facts into ``.info``
        (workspace / external / published_file_id). That is not an Internal
        entity. ``internal_id`` is written only after Identity Service bind
        (``ensure_registration_info_proof``).
      * Identity create/bind still goes only through Identity Service.
        Sync never copies Workshop ID or folder names into ``mods.mod_id``.
      * Copy/identity failure does not delete the managed folder. The next
        Sync run re-discovers it and registers (idempotent rematch).
      * Reconcile must not create entities for leftover folders.
      * UI refuses a second Sync while one is running; SQLite uniqueness is
        the last line of defence for two processes.
    """

    def __init__(
        self,
        workshop_dir: str | Path,
        target_dir: str | Path,
        *,
        client: SteamWorkshopClient | None = None,
        file_manager: ModFileManager | None = None,
        archiver: OfflinePageArchiver | None = None,
        resources=None,
    ) -> None:
        self.resources = resources
        self._active_app_id = 0
        self.workshop_dir = Path(workshop_dir)
        self.target_dir = Path(target_dir)
        self._owns_client = client is None
        if resources and client is None:
            with resources.bind():
                client=SteamWorkshopClient(db=resources.db,proxy_url='',enable_scrape_fallback=False)
        self.client = client or SteamWorkshopClient()
        self.files = file_manager or ModFileManager(self.target_dir)
        self._owns_archiver = archiver is None and resources is None
        self.archiver = archiver if resources else archiver or OfflinePageArchiver()
        self._archive_ctx: SteamArchiveSyncContext | None = None
        # Protect destination path allocation across IO workers
        self._alloc_lock = threading.Lock()
        # Mod IDs that need copytree overwrite due to Steam source update detection.
        self._force_overwrite_ids: set[str] = set()
        self._pause = threading.Event()
        self._cancel = threading.Event()
        self._item_paused: set[str] = set()
        self._queue_lock = threading.Lock()
        self.queue_stats = {"subscribed": 0, "skipped": 0, "due": 0, "done": 0, "queue": "空闲"}
        self.queue_items: list[dict] = []
        self.completed_items: list[dict] = []

    def _run_scoped(self,function,*args):
        with self.resources.source_network('sync') if getattr(self.resources,'production',False) else nullcontext():
            with self.resources.bind() if self.resources else nullcontext():
                return function(*args)

    def close(self) -> None:
        self._end_archive_batch()
        if self._owns_archiver and self.archiver is not None:
            self.archiver.close()
        if self._owns_client:
            self.client.close()

    def __enter__(self) -> ModSyncService:
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()

    def _begin_archive_batch(self, opts: SyncOptions) -> None:
        """One shared curl_cffi Session for all archive work in this sync run."""
        if self.resources and not opts.archive_pages:return
        proxies = opts.proxies_dict()
        timeout = self.client.timeout
        cookie = (opts.steam_cookie or "").strip() or None
        if self._owns_archiver:
            self._end_archive_batch()
            self._archive_ctx = SteamArchiveSyncContext(
                proxies=proxies,
                timeout=timeout,
                steam_cookie=cookie,
            )
            self.archiver = self._archive_ctx.archiver
        else:
            self.archiver.configure(
                proxies=proxies,
                timeout=timeout,
                steam_cookie=cookie if cookie is not None else None,
            )

    def _end_archive_batch(self) -> None:
        if self._archive_ctx is not None:
            self._archive_ctx.close()
            self._archive_ctx = None
            if self._owns_archiver:
                # Fresh idle archiver for the next sync(); session closed above.
                self.archiver = OfflinePageArchiver()

    def sync(
        self,
        options: SyncOptions | None = None,
        *,
        on_progress: ProgressCallback | None = None,
    ) -> SyncResult:
        with self.resources.bind() if self.resources else nullcontext():
            if self.resources:
                if self.target_dir != self.resources.path('mod'):
                    raise PermissionError('同步归档根不匹配')
                self.resources.validate(self.workshop_dir)
                if not options or options.app_id <= 0 or (not options.selected_ids and not (getattr(self.resources,'production',False) and options.full_sync)):
                    raise PermissionError('隔离同步必须明确当前游戏及已确认成员')
                if options.archive_pages or options.overwrite_files or (options.download_covers and not getattr(self.resources,'production',False)):
                    raise PermissionError('未准入封面/离线下载或无条件覆盖')
                if self.workshop_dir.name!=str(options.app_id) or self.workshop_dir.parent.name!='content':
                    raise PermissionError('Workshop 目录与当前 AppID 不匹配')
                self._active_app_id = options.app_id
            return self._sync_scoped(options,on_progress=on_progress)

    def _sync_scoped(self,options=None,*,on_progress=None):
        opts = options or SyncOptions()
        self._active_options = opts
        result = SyncResult()
        self.files.ensure_target_root()
        self._begin_archive_batch(opts)

        progress_lock = threading.Lock()

        def progress(phase: str, current: int, total: int, message: str) -> None:
            emit_progress(on_progress, phase, current, total, message)

        try:
            outcome = self._sync_body(opts, result, progress, progress_lock)
            self._persist_workshop_baselines(opts, outcome)
            self._write_checkpoint(opts, "interrupted" if self._cancel.is_set() else "done")
            return outcome
        finally:
            self._end_archive_batch()

    def _sync_body(
        self,
        opts: SyncOptions,
        result: SyncResult,
        progress: ProgressCallback,
        progress_lock: threading.Lock,
    ) -> SyncResult:
        # --- Phase 0: fix legacy numeric Mod folder names ---
        progress("scan", 0, 1, "Migrating numeric mod folders to real titles…")
        try:
            renames = [] if self.resources else self.files.migrate_numeric_mod_folders()
            if renames:
                progress(
                    "scan",
                    0,
                    1,
                    f"Renamed {len(renames)} numeric folder(s) to real titles",
                )
        except Exception as exc:  # noqa: BLE001
            logger.warning("Numeric folder migration failed: %s", exc)

        # --- Phase 1: scan. Local .acf is reference data, never a reason to skip Steam. ---
        started = time.perf_counter()
        self._load_workshop_reference(opts, started)
        progress("scan", 0, 1, "Scanning workshop directory…")
        scanner = WorkshopScanner(self.workshop_dir)
        scanned = scanner.scan(recursive=opts.recursive_scan)
        if opts.selected_ids is not None:
            selected=set(opts.selected_ids)
            scanned=[item for item in scanned if item.published_file_id in selected]
            missing=selected-{item.published_file_id for item in scanned}
            for wid in sorted(missing):
                result.failed.append((ModMetadata(published_file_id=wid),'所选 Workshop 本体目录已缺失'))
        progress("scan", 1, 1, f"Found {len(scanned)} mod folder(s)")

        subscribed_ids = self._subscription_ids(opts, scanned)
        registered_ids = self._registered_workshop_ids()
        waiting_ids: list[str] = []
        if opts.selected_ids is None:
            scanned, waiting_ids = self._admit_unregistered_subscriptions(
                scanned, subscribed_ids, registered_ids,
            )
        self._unregistered_ids = {
            wid for wid in subscribed_ids
            if wid not in registered_ids and (
                opts.selected_ids is None or wid in set(opts.selected_ids)
            )
        }
        self._waiting_download_ids = list(waiting_ids)

        if not scanned and not waiting_ids:
            self.queue_stats = {
                "subscribed": len(subscribed_ids),
                "skipped": 0,
                "due": 0,
                "done": 0,
                "queue": "空闲",
            }
            self.queue_items = []
            self.completed_items = []
            self._stamp_perf(result, started, 0)
            return result
        if not scanned:
            self.completed_items = []
            self.queue_items = [self._waiting_download_card(wid) for wid in waiting_ids]
            self.queue_stats = {
                "subscribed": len(subscribed_ids),
                "skipped": 0,
                "due": 0,
                "done": 0,
                "queue": "同步中",
            }
            self._write_checkpoint(opts, "done")
            self._stamp_perf(result, started, 0)
            return result

        # --- Phase 1b: index library + timestamp-aware delta (minimal network) ---
        progress("scan", 1, 1, "Indexing local library for delta sync…")
        existing_index = self._archive_index()
        self._force_overwrite_ids = set()
        self._timestamp_failures = {}

        to_skip: list[tuple[str, Path]] = []
        classified_skip: set[str] = set()
        to_fetch: list = []
        baselined_ids: set[str] = set()
        source_ts_by_id = self._fetch_source_timestamps_for_candidates(
            [(item, existing_index.get(item.published_file_id)) for item in scanned],
            progress,
        )

        for item in scanned:
            existing = existing_index.get(item.published_file_id)
            pub_id = item.published_file_id
            # An id that is not in mods is new, whatever its folder time is.
            if str(pub_id) in self._unregistered_ids:
                to_fetch.append(item)
                continue
            if opts.overwrite_files:
                to_fetch.append(item)
                continue
            if pub_id in self._timestamp_failures:
                result.failed.append((ModMetadata(published_file_id=pub_id), self._timestamp_failures[pub_id]))
                continue
            baseline = (getattr(self, "_acf_baselines", {}) or {}).get(str(pub_id))
            archive = existing if existing is not None and Path(existing).exists() else None
            if archive is None and baseline:
                recorded_path = str(baseline.get("path") or "")
                if recorded_path and os.path.exists(recorded_path):
                    archive = Path(recorded_path)
            acf_item = (getattr(self, "_acf_by_id", {}) or {}).get(str(pub_id))
            acf_time = int(acf_item.time_updated) if acf_item is not None else None
            source_changed = source_payload_newer(Path(item.path), archive)
            verdict = classify_local_subscription(
                cloud_updated=source_ts_by_id.get(pub_id),
                recorded_updated=None if baseline is None else baseline.get("time_updated"),
                acf_updated=acf_time,
                archive_exists=archive is not None,
                source_changed=source_changed,
                has_record=baseline is not None,
                local_updated=getattr(item, "source_dir_mtime", None),
            )
            if verdict == "skip" and archive is not None:
                agreed = normalize_source_timestamp(source_ts_by_id.get(pub_id))
                if agreed is not None:
                    self._agreed_cloud_time[str(pub_id)] = agreed
                classified_skip.add(str(pub_id))
                to_skip.append((pub_id, archive))
                continue
            if verdict == "update":
                to_fetch.append(item)
                self._force_overwrite_ids.add(pub_id)
                continue
            if not existing or not self._is_fully_synced_mod(existing):
                to_fetch.append(item)
                continue
            local_meta = self.files.load_metadata(existing)
            local_ts = (
                normalize_source_timestamp(local_meta.time_updated)
                if local_meta
                else None
            )
            source_ts = source_ts_by_id.get(pub_id)
            if pub_id not in source_ts_by_id:
                # API returned no row; use scanner stat (one stat/mod at scan time).
                # Never used when API explicitly returned zero/missing time_updated.
                source_ts = normalize_source_timestamp(item.source_dir_mtime)

            decision = compare_source_timestamps(
                source_ts,
                local_ts,
                local_sync_complete=True,
            )
            logger.debug(
                "[SYNC] mod_id=%s source_timestamp=%s local_timestamp=%s decision=%s",
                pub_id,
                source_ts,
                local_ts,
                decision.value,
            )

            if decision == SourceTimestampDecision.UPDATED:
                to_fetch.append(item)
                self._force_overwrite_ids.add(pub_id)
                continue

            if decision == SourceTimestampDecision.BASELINE:
                if source_ts and self._apply_source_timestamp_baseline(
                    existing, pub_id, source_ts
                ):
                    stub = self._stub_metadata_for_skip(pub_id, existing, item, scanned)
                    loaded = self.files.load_metadata(existing)
                    if loaded:
                        stub.title = loaded.title
                        stub.game_name = loaded.game_name
                        stub.app_id = loaded.app_id
                        stub.time_updated = source_ts
                    result.baselined.append(stub)
                    baselined_ids.add(pub_id)
                to_skip.append((pub_id, existing))
                continue

            to_skip.append((pub_id, existing))

        for pub_id, managed in to_skip:
            if pub_id in baselined_ids:
                continue
            item = next(
                (s for s in scanned if s.published_file_id == pub_id),
                None,
            )
            stub = self._stub_metadata_for_skip(
                pub_id,
                managed,
                item,
                scanned,
            )
            recorded = (getattr(self, "_acf_baselines", {}) or {}).get(str(pub_id)) or {}
            if recorded.get("title"):
                stub.title = str(recorded["title"])
            agreed = (getattr(self, "_agreed_cloud_time", {}) or {}).get(str(pub_id))
            stub.time_updated = agreed or normalize_source_timestamp(recorded.get("time_updated")) or 0
            result.skipped.append(stub)

        result.fast_skip_count = len(classified_skip)
        result.perf_fast = True
        self.queue_stats = {
            "subscribed": len(subscribed_ids),
            "skipped": len(classified_skip),
            "due": len(to_fetch),
            "done": 0,
            "queue": "同步中" if to_fetch or waiting_ids else "空闲",
        }
        self.completed_items = []
        self.queue_items = [self._queue_display(item) for item in to_fetch]
        self.queue_items.extend(self._waiting_download_card(wid) for wid in waiting_ids)
        self._write_checkpoint(opts, "running" if to_fetch else "done")

        updated_count = len(self._force_overwrite_ids)
        if to_skip or to_fetch:
            progress(
                "metadata",
                0,
                max(len(to_fetch), 1),
                f"Delta sync: {len(to_skip)} up to date, "
                f"{len(to_fetch)} need work"
                + (f" ({updated_count} Steam-updated)" if updated_count else "")
                + f" ({len(result.baselined)} baseline)",
            )

        if not to_fetch:
            total = len(to_skip)
            progress(
                "sync",
                total,
                max(total, 1),
                "Files up to date — registering Mod entities…",
            )
            self._register_synced_entities(
                scanned,
                existing_index,
                result,
                progress,
                skip_ids=classified_skip,
            )
            progress(
                "done",
                result.library_count,
                max(result.source_count, 1),
                "Sync complete "
                f"(source={result.source_count} "
                f"materialized={result.materialized_count} "
                f"entities={result.library_count})",
            )
            return result

        # --- Phase 2: batch metadata ONLY for mods that need work ---
        ids = [m.published_file_id for m in to_fetch]
        path_map = {m.published_file_id: m.path for m in to_fetch}

        def meta_progress(done: int, total: int) -> None:
            progress("metadata", done, total, f"Batch fetching metadata {done}/{total}")

        cached = getattr(self, "_cloud_details", {}) or {}
        metas = []
        missing = []
        for wid in ids:
            found = cached.get(str(wid))
            if found is not None and not found.fetch_error:
                metas.append(found)
            else:
                missing.append(wid)
        if missing:
            # Only mods already judged new or updated. One short batch, no page scrape.
            try:
                metas.extend(self._fetch_update_metadata(missing, meta_progress))
            except Exception as exc:  # noqa: BLE001
                logger.warning("update metadata supplement failed: %s", exc)
                metas.extend(
                    ModMetadata(published_file_id=wid, fetch_error=str(exc))
                    for wid in missing
                )
        if self.resources:
            accepted=[]
            for meta in metas:
                if meta.fetch_error or int(meta.app_id or 0)!=opts.app_id or meta.published_file_id not in path_map:
                    result.failed.append((meta,meta.fetch_error or 'Steam 来源 AppID / Workshop ID 不匹配'))
                else:accepted.append(meta)
            metas=accepted
        for meta in metas:
            meta.source_path = str(path_map.get(meta.published_file_id, ""))
            self.files.enrich_title_from_db(meta)
            _fill_workshop_title(meta, path_map.get(meta.published_file_id))
            # Guarantee a non-numeric title before path allocation.
            # Use clean ``Mod_<id>`` for folders — never ``Unknown_Mod_*`` on disk.
            if _title_needs_folder_fallback(meta):
                from core.models import library_mod_folder_fallback

                meta.title = library_mod_folder_fallback(meta.published_file_id)
            self._stamp_steam_identity_fields(meta)

        def game_progress(done: int, total: int) -> None:
            progress(
                "metadata",
                done,
                total,
                f"Resolving game names {done}/{total}",
            )

        self.client.resolve_game_names(metas, on_progress=game_progress)

        # --- Phase 3: concurrent per-mod work ---
        total_work = len(metas)
        # Two real milestones per mod: copy done + enrich/archive done.
        total_units = max(total_work * 2, 1)
        units_done = 0
        copies_done = 0
        archives_done = 0

        io_workers = opts.io_workers or max(2, min(4, (os.cpu_count() or 4)))
        net_workers = opts.net_workers or 12

        def report(message: str, *, increment: int = 0) -> None:
            nonlocal units_done
            with progress_lock:
                units_done = min(total_units, units_done + increment)
                current = units_done
            progress("sync", current, total_units, message)

        # Leave the metadata endpoint (25%) immediately — do not wait on archive.
        if opts.archive_pages:
            report("开始同步文件与 Steam 离线网页...", increment=0)
        else:
            report("开始同步 Mod 文件、元数据与封面...", increment=0)
        report("正在复制 Mod 文件...", increment=0)

        # IO pool: copytree; Net pool: cover + offline archive
        with ThreadPoolExecutor(max_workers=io_workers) as io_pool, ThreadPoolExecutor(
            max_workers=net_workers
        ) as net_pool:
            copy_futures = {
                io_pool.submit(self._run_scoped, self._copy_only, meta, opts, existing_index): meta
                for meta in metas
            }

            net_futures = {}
            for fut in as_completed(copy_futures):
                meta = copy_futures[fut]
                label = f"{meta.game_display_name} / {meta.display_name}"
                try:
                    outcome_hint, managed = fut.result()
                except SyncCancelled:
                    with progress_lock:
                        copies_done += 1
                    report("同步已暂停或取消", increment=2)
                    continue
                except Exception as exc:  # noqa: BLE001
                    logger.exception("Copy failed for %s", meta.published_file_id)
                    self._drop_queue_item(str(meta.published_file_id or ""))
                    with progress_lock:
                        result.failed.append((meta, str(exc)))
                        copies_done += 1
                    report(f"复制失败: {meta.display_name}", increment=2)
                    continue

                with progress_lock:
                    copies_done += 1
                    c_done = copies_done
                report(
                    f"正在复制 Mod 文件... ({c_done}/{total_work})",
                    increment=1,
                )

                if outcome_hint == "skipped_complete":
                    with progress_lock:
                        result.skipped.append(meta)
                        archives_done += 1
                    report(f"已跳过: {meta.display_name}", increment=1)
                    continue

                def _make_status_cb(
                    m: ModMetadata = meta,
                ) -> Callable[[str], None]:
                    def _status(kind: str) -> None:
                        nonlocal archives_done
                        name = m.display_name
                        if kind == "start":
                            with progress_lock:
                                a_done = archives_done
                            report(
                                f"正在下载 Steam 离线网页 ({a_done}/{total_work}) — "
                                f"正在下载离线页面: {name}",
                                increment=0,
                            )
                        elif kind == "ok":
                            report(f"离线页面完成: {name}", increment=0)
                        elif kind == "fail":
                            report(f"离线页面失败: {name}", increment=0)
                        elif kind == "skip_page":
                            report(f"离线页面已存在: {name}", increment=0)

                    return _status

                nf = net_pool.submit(
                    self._run_scoped,
                    self._network_enrich_and_save,
                    meta,
                    managed,
                    opts,
                    _make_status_cb(),
                )
                net_futures[nf] = (meta, outcome_hint)

            for nf in as_completed(net_futures):
                meta, outcome_hint = net_futures[nf]
                try:
                    nf.result()
                    with progress_lock:
                        if outcome_hint == "skipped_incomplete":
                            result.skipped.append(meta)
                        elif meta.published_file_id in self._force_overwrite_ids:
                            result.updated.append(meta)
                            self._mark_queue_item(str(meta.published_file_id), "updated", "已用新文件覆盖归档")
                        else:
                            result.success.append(meta)
                            self._mark_queue_item(str(meta.published_file_id), "success", "已新增归档")
                        archives_done += 1
                        a_done = archives_done
                    if opts.archive_pages:
                        report(
                            f"正在下载 Steam 离线网页 ({a_done}/{total_work}) — "
                            f"已处理: {meta.display_name}",
                            increment=1,
                        )
                    else:
                        report(
                            f"正在处理封面/元数据 ({a_done}/{total_work}) — "
                            f"已处理: {meta.display_name}",
                            increment=1,
                        )
                except Exception as exc:  # noqa: BLE001
                    logger.exception(
                        "Network enrich failed for %s", meta.published_file_id
                    )
                    with progress_lock:
                        result.failed.append((meta, str(exc)))
                        archives_done += 1
                    report(f"网络增强失败: {meta.display_name}", increment=1)

        # --- Phase 4: entity registration for mods that were actually copied ---
        self._register_synced_entities(
            scanned,
            existing_index,
            result,
            progress,
            skip_ids=classified_skip,
        )
        grand_total = len(result.success) + len(result.skipped) + len(result.failed)
        progress(
            "done",
            max(grand_total, result.library_count),
            max(result.source_count, grand_total, 1),
            "Sync complete "
            f"(source={result.source_count} "
            f"materialized={result.materialized_count} "
            f"identity_ok={result.identity_success_count} "
            f"created={result.entity_created_count} "
            f"library={result.library_count})",
        )
        return result

    # ------------------------------------------------------------------
    # Early-exit helpers
    # ------------------------------------------------------------------

    def _register_synced_entities(
        self,
        scanned: list,
        existing_index: dict[str, Path],
        result: SyncResult,
        progress: ProgressCallback,
        skip_ids: set[str] | None = None,
    ) -> None:
        """
        Bind/create a Steam Mod entity for every materialized workshop folder.

        ARCHITECTURE RULE: This is part of Sync, not a post-hoc UI/reconcile
        repair. ``skip_existing`` must not leave files without entities.
        """
        from core.db_manager import get_db
        from core.mod_platform import PLATFORM_STEAM, steam_workshop_url
        from services.identity_service import LIFECYCLE_SYNC, lifecycle_scope
        from services.mod_identity import resolve_existing_mod_id

        if self.resources:
            failed={str(meta.published_file_id) for meta,error in result.failed if meta is not None}
            scanned=[item for item in scanned if item.published_file_id not in failed]
        unchanged = {str(item) for item in (skip_ids or set())}
        result.source_count = len(scanned)
        scanned = [item for item in scanned if str(item.published_file_id) not in unchanged]
        if not scanned:
            result.materialized_count = 0
            result.library_count = 0
            return

        # A newly copied folder is not in the SQL path index yet. Unchanged
        # archives already resolved and must not be re-read here.
        if any(str(item.published_file_id) not in existing_index for item in scanned):
            existing_index.update(self._build_existing_index())
        db = get_db()
        total = len(scanned)
        progress(
            "sync",
            0,
            max(total, 1),
            f"Registering Mod entities 0/{total}…",
        )

        with lifecycle_scope(LIFECYCLE_SYNC):
            for index, item in enumerate(scanned, start=1):
                wid = str(item.published_file_id or "").strip()
                managed = existing_index.get(wid)
                if managed is None or not Path(managed).is_dir():
                    logger.error(
                        "[SYNC_LIFECYCLE] count drop: managed folder missing "
                        "workspace_id=%s (cannot register entity)",
                        wid,
                    )
                    result.registration_failed.append(
                        (wid, "managed folder missing after sync")
                    )
                    progress(
                        "sync",
                        index,
                        total,
                        f"Registering Mod entities {index}/{total} (missing folder)",
                    )
                    continue

                result.materialized_count += 1
                try:
                    mid, created = self._ensure_steam_entity_for_folder(
                        db,
                        workshop_id=wid,
                        managed=Path(managed),
                    )
                except Exception as exc:  # noqa: BLE001
                    logger.exception(
                        "[SYNC_LIFECYCLE] identity registration failed "
                        "workspace_id=%s folder=%s",
                        wid,
                        managed,
                    )
                    result.registration_failed.append((wid, str(exc)))
                    stub = ModMetadata(
                        published_file_id=wid, managed_path=str(managed)
                    )
                    result.failed.append((stub, f"entity registration: {exc}"))
                    progress(
                        "sync",
                        index,
                        total,
                        f"Registering Mod entities {index}/{total} (failed)",
                    )
                    continue

                if mid:
                    result.identity_success_count += 1
                    if created:
                        result.entity_created_count += 1
                    else:
                        result.entity_bound_count += 1
                else:
                    logger.error(
                        "[SYNC_LIFECYCLE] count drop: empty Internal ID after "
                        "identity bind workspace_id=%s folder=%s",
                        wid,
                        managed,
                    )
                    result.registration_failed.append(
                        (wid, "identity returned empty Internal ID")
                    )
                progress(
                    "sync",
                    index,
                    total,
                    f"Registering Mod entities {index}/{total}",
                )

        library_ok = 0
        from services.file_ops import read_info_metadata_dict
        from services.mod_identity import extract_workspace_id, read_internal_id

        for item in scanned:
            wid = str(item.published_file_id or "").strip()
            managed = existing_index.get(wid)
            if managed is None or not Path(managed).is_dir():
                continue
            # Visibility = sidecar entity_key that exists in DB as mods.internal_id.
            # resolve_existing_mod_id is internal_id-only; do not pass
            # workspace / folder name as if they were entity keys.
            payload = dict(read_info_metadata_dict(managed) or {})
            iid = read_internal_id(payload)
            visible = bool(iid) and bool(resolve_existing_mod_id(payload, db=db))
            if not visible:
                loaded = self.files.load_metadata(managed)
                app_id = int(getattr(loaded, "app_id", 0) or 0) if loaded else 0
                ws = extract_workspace_id(
                    workspace_id=str(getattr(loaded, "workspace_id", "") or "")
                    if loaded
                    else "",
                    title=str(getattr(loaded, "title", "") or "") if loaded else "",
                    source_url=steam_workshop_url(wid),
                    legacy_token=wid,
                )
                hit = (
                    db.find_mod_for_registration(PLATFORM_STEAM, app_id, ws or wid)
                    if app_id > 0
                    else None
                )
                visible = hit is not None
            if visible:
                library_ok += 1
            else:
                logger.error(
                    "[SYNC_LIFECYCLE] library visibility miss workspace_id=%s folder=%s",
                    wid,
                    managed,
                )
                result.registration_failed.append(
                    (wid, "library visibility miss after identity persist")
                )
        result.library_count = library_ok
        logger.info(
            "[SYNC_LIFECYCLE] source_count=%s materialized_count=%s "
            "identity_success_count=%s entity_created_count=%s "
            "entity_bound_count=%s library_count=%s reg_failed=%s",
            result.source_count,
            result.materialized_count,
            result.identity_success_count,
            result.entity_created_count,
            result.entity_bound_count,
            result.library_count,
            len(result.registration_failed),
        )
        if result.library_count < result.source_count:
            logger.error(
                "[SYNC_LIFECYCLE] COUNT DROP source_count=%s "
                "materialized_count=%s identity_success_count=%s "
                "library_count=%s delta=%s failures=%s",
                result.source_count,
                result.materialized_count,
                result.identity_success_count,
                result.library_count,
                result.source_count - result.library_count,
                result.registration_failed[:20],
            )
        if result.registration_failed:
            logger.warning(
                "[SYNC_LIFECYCLE] registration failures sample=%s",
                result.registration_failed[:12],
            )

    def _ensure_steam_entity_for_folder(
        self,
        db,
        *,
        workshop_id: str,
        managed: Path,
    ) -> tuple[str, bool]:
        """
        Workspace ID → Identity Service → Internal Mod entity.

        *workshop_id* is the Steam Workshop / Workspace ID from the source
        scan (external identity). Internal ID is allocated/bound only via
        Identity Service — never by copying Workspace ID in Sync itself.
        """
        from core.game_info import GameInfo
        from core.mod_platform import PLATFORM_STEAM, steam_workshop_url
        from services.identity_service import (
            LIFECYCLE_SYNC,
            create_mod_identity,
            persist_identity,
        )
        from services.mod_identity import extract_workspace_id, read_internal_id

        # Prefer Workshop ID from Steam content scan — never invent from
        # managed library folder names.
        loaded = self.files.load_metadata(managed)
        meta = loaded or ModMetadata(published_file_id=str(workshop_id or "").strip())
        workspace_id = extract_workspace_id(
            workspace_id=str(getattr(meta, "workspace_id", "") or ""),
            external_id="",
            title=str(meta.title or ""),
            source_url=str(meta.url or ""),
            legacy_token=str(workshop_id or meta.published_file_id or "").strip(),
        )
        if not workspace_id:
            raise ValueError(
                f"cannot resolve Workshop ID for Steam sync folder {managed}"
            )

        meta.published_file_id = workspace_id
        meta.managed_path = str(managed)
        self._stamp_steam_identity_fields(meta)
        _fill_workshop_title(meta, managed)
        if _title_needs_folder_fallback(meta):
            from core.models import library_mod_folder_fallback

            meta.title = library_mod_folder_fallback(workspace_id)
        # Sidecar first without backup DB write — entity may not exist yet.
        self.files.save_metadata(meta, managed, sync_backup=False, sync_reason="sync")
        self._persist_steam_sidecar_identity(managed, meta)

        app_id = int(meta.app_id or 0)
        game_name = str(meta.game_name or managed.parent.name or "").strip()
        if app_id > 0 and game_name and not (self.resources and db.get_game(app_id)):
            try:
                db.upsert_game(
                    GameInfo(app_id=app_id, name=game_name, folder_name=game_name)
                )
            except Exception:  # noqa: BLE001
                logger.debug("sync upsert_game failed app_id=%s", app_id, exc_info=True)

        # Registration rematch only: (platform, app_id, workspace_id).
        # Entity bind (.info) uses internal_id when already present.
        existing = ""
        sidecar_iid = ""
        try:
            from services.file_ops import read_info_metadata_dict

            sidecar_iid = read_internal_id(read_info_metadata_dict(managed) or {})
        except Exception:  # noqa: BLE001
            sidecar_iid = ""
        if sidecar_iid:
            try:
                found = db.find_mod_by_internal_id(sidecar_iid)
                if found is not None:
                    existing = str(found)
            except Exception:  # noqa: BLE001
                existing = ""
        if not existing and app_id > 0:
            hit = db.find_mod_for_registration(PLATFORM_STEAM, app_id, workspace_id)
            if hit is not None:
                existing = str(hit.mod_id)
        created = False
        if existing and str(existing).isdigit():
            mid = str(existing)
        else:
            from core.models import library_mod_folder_fallback

            out = create_mod_identity(
                db,
                platform=PLATFORM_STEAM,
                workshop_id=workspace_id,
                external_id=workspace_id,
                source_url=str(meta.url or steam_workshop_url(workspace_id)),
                title=str(meta.title or library_mod_folder_fallback(workspace_id)),
                app_id=app_id,
                game_name=game_name,
                operation=LIFECYCLE_SYNC,
            )
            mid = str(out.mod_id)
            created = True

        persist_identity(
            db,
            mid,
            source="sync",
            reason="materialize_bind",
            platform=PLATFORM_STEAM,
            external_id=workspace_id,
            workspace_id=workspace_id,
            source_url=str(meta.url or steam_workshop_url(workspace_id)),
            source_type="steam",
            last_known_path=str(managed.resolve()),
            folder_present=True,
            app_id=app_id or None,
            title=str(meta.title or "") or None,
            sticky_source=True,
        )
        from services.workshop_title import is_placeholder_workshop_title, schedule_workshop_title_fill

        if is_placeholder_workshop_title(meta.title, workspace_id):
            schedule_workshop_title_fill(db, mid, workspace_id)
        try:
            from services.content_status_eval import persist_evaluated_content_status

            persist_evaluated_content_status(
                mid,
                managed,
                db=db,
                folder_present=True,
                sync_sticky_marker=True,
            )
        except Exception:  # noqa: BLE001
            logger.debug(
                "sync content status validate failed mid=%s", mid, exc_info=True
            )
        try:
            from services.size_observation import note_mod_size_ready

            note_mod_size_ready(mid, managed)
        except Exception:  # noqa: BLE001
            logger.debug("sync size enqueue failed mid=%s", mid, exc_info=True)
        try:
            from services.metadata_backup_sync import sync_after_metadata_change

            sync_after_metadata_change(mid, managed, "sync")
        except Exception:  # noqa: BLE001
            logger.debug("sync backup after entity register failed", exc_info=True)
        try:
            from services.info_sidecar import ensure_registration_info_proof

            ensure_registration_info_proof(managed, mid, db=db)
        except Exception as exc:  # noqa: BLE001
            logger.error(
                "sync registration .info proof failed mid=%s: %s", mid, exc
            )
            raise
        return mid, created

    def _workshop_app_id(self, opts: SyncOptions) -> int:
        if int(opts.app_id or 0) > 0:
            return int(opts.app_id)
        name = self.workshop_dir.name
        return int(name) if name.isdigit() else 0

    def _sync_baseline_db(self):
        if self.resources is not None:
            return self.resources.db
        from services.business_resources import current_resources

        current = current_resources()
        if current is not None:
            return current.db
        if os.environ.get("SMM_TEST_DB", "").strip():
            from core.db_manager import get_db

            return get_db()
        return None

    def _subscription_ids(self, opts: SyncOptions, scanned: list) -> set[str]:
        """Manifest subscriptions plus every local content directory."""
        from services.workshop_acf import load_subscription_ids

        app_id = self._workshop_app_id(opts)
        found = load_subscription_ids(self.workshop_dir, app_id) if app_id > 0 else set()
        for item in scanned:
            wid = str(getattr(item, "published_file_id", "") or "")
            if wid.isdigit() and int(wid) > 0:
                found.add(wid)
        return found

    def _registered_workshop_ids(self) -> set[str]:
        """Workshop ids already stored on a mods row for this game.

        A digit id with no Internal ID is unfinished registration and stays
        out of this set, so the next sync treats it as new.
        """
        registered: set[str] = set()
        for wid, row in (getattr(self, "_acf_baselines", {}) or {}).items():
            text = str(wid or "").strip()
            if not text.isdigit():
                continue
            if not str((row or {}).get("internal_id") or "").strip():
                continue
            registered.add(text)
        return registered

    def _admit_unregistered_subscriptions(
        self,
        scanned: list,
        subscribed_ids: set[str],
        registered_ids: set[str],
    ) -> tuple[list, list[str]]:
        """Force the set difference into the queue.

        A folder is scanned even when its timestamp would have been pruned.
        An id that is only in the manifest, with no content folder yet, stays
        visible as waiting for Steam instead of being dropped.
        """
        from core.scanner import ScannedMod

        present = {str(item.published_file_id) for item in scanned}
        extra = list(scanned)
        waiting: list[str] = []
        for wid in sorted(subscribed_ids - registered_ids, key=int):
            folder = self.workshop_dir / wid
            if folder.is_dir():
                if wid not in present:
                    mtime = None
                    try:
                        raw = int(folder.stat().st_mtime)
                        mtime = raw if raw > 0 else None
                    except OSError:
                        mtime = None
                    extra.append(ScannedMod(
                        published_file_id=wid,
                        path=folder,
                        source_dir_mtime=mtime,
                    ))
                    present.add(wid)
                continue
            waiting.append(wid)
        return extra, waiting

    def _waiting_download_card(self, workshop_id: str) -> dict:
        wid = str(workshop_id or "").strip()
        title = f"Workshop {wid}" if wid else "Workshop"
        return {
            "id": wid,
            "name": title,
            "title": title,
            "folder_name": "",
            "preview_url": "",
            "cover": "",
            "internal_id": "",
            "state": "waiting",
            "change": "new",
            "message": "等待 Steam 下载完成",
            "bytes": 0,
            "percent": 0,
        }

    def _waiting_records(self) -> list[dict]:
        rows = []
        for row in list(getattr(self, "queue_items", None) or []):
            if str(row.get("state") or "") != "waiting":
                continue
            wid = str(row.get("id") or "")
            title = str(row.get("name") or row.get("title") or (f"Workshop {wid}" if wid else "Workshop"))
            rows.append({
                "workshop_id": wid,
                "id": wid,
                "title": title,
                "name": title,
                "cover_url": "",
                "preview_url": "",
                "cover_path": "",
                "cover": "",
                "action_type": "WAITING",
                "message": str(row.get("message") or "等待 Steam 下载完成"),
                "state": "waiting",
                "change": "new",
                "finished_at": "",
                "size_bytes": 0,
                "bytes": 0,
                "internal_id": "",
            })
        return rows

    def _load_workshop_reference(self, opts, started: float) -> None:
        """Load the local manifest and recorded timestamps. Does not call Steam and does not skip."""
        self._sync_started = started
        self._acf_by_id = {}
        self._acf_baselines = {}
        self._cloud_details = {}
        self._agreed_cloud_time = {}
        app_id = self._workshop_app_id(opts)
        if app_id <= 0 or opts.overwrite_files:
            return
        from services.workshop_acf import load_installed_items

        try:
            installed = load_installed_items(self.workshop_dir, app_id)
        except PermissionError:
            logger.info("Workshop manifest read was not admitted")
            installed = None
        self._acf_by_id = installed or {}
        database = self._sync_baseline_db()
        if database is None:
            return
        if hasattr(database, "ensure_workshop_sync_columns"):
            database.ensure_workshop_sync_columns()
        baselines = database.steam_workshop_sync_baselines(app_id)
        self._acf_baselines = baselines
        if self._acf_by_id:
            self._resolve_missing_archive_paths(baselines, self._acf_by_id)

    def _resolve_missing_archive_paths(self, baselines: dict, installed: dict) -> None:
        """Fill archive paths for registered mods whose SQL path is empty or gone."""
        missing = []
        for workshop_id in installed:
            baseline = baselines.get(workshop_id)
            if not baseline:
                continue
            folder = str(baseline.get("path") or "")
            if folder and os.path.exists(folder):
                continue
            missing.append(workshop_id)
        if not missing:
            return
        index = self._build_existing_index()
        for workshop_id in missing:
            folder = index.get(workshop_id)
            if folder is not None and os.path.exists(folder):
                baselines[workshop_id]["path"] = str(folder)

    def _stamp_perf(self, result: SyncResult, started: float | None, fast_count: int) -> None:
        if result.perf_summary or started is None:
            if result.perf_summary:
                self._round_summary = result.perf_summary
            return
        elapsed = time.perf_counter() - started
        accounted = len(result.success) + len(result.updated)
        written = list(getattr(self, "completed_items", None) or [])
        delta = len(written) if written else accounted
        scanned = fast_count + accounted + len(result.failed) + max(0, len(result.skipped) - fast_count) + len(result.baselined)
        result.fast_skip_count = fast_count
        result.perf_summary = (
            f"共扫描 {scanned} 项 · 快速跳过 {fast_count} 项未变化 · 新增/更新 {delta} 项 · 耗时 {elapsed:.2f}s"
        )
        self._round_summary = result.perf_summary

    def _persist_workshop_baselines(self, opts: SyncOptions, result: SyncResult) -> None:
        started = getattr(self, "_sync_started", None)
        self._stamp_perf(result, started, int(result.fast_skip_count or 0))
        app_id = self._workshop_app_id(opts)
        database = self._sync_baseline_db()
        if app_id <= 0 or database is None:
            return
        rows = []
        # Skip leaves the stored row alone. Finished items already committed one by one.
        for meta in (*result.baselined, *result.updated, *result.success):
            stamp = normalize_source_timestamp(getattr(meta, "time_updated", 0))
            if stamp is None:
                continue
            rows.append((meta.published_file_id, stamp, 0, str(getattr(meta, "managed_path", "") or "")))
        if rows:
            database.remember_workshop_sync_baselines(app_id, rows)

    def _archive_index(self) -> dict[str, Path]:
        """Archive folders already recorded in SQL. Sidecar walk is only the fallback."""
        baselines = getattr(self, "_acf_baselines", {}) or {}
        index: dict[str, Path] = {}
        for workshop_id, row in baselines.items():
            folder = str((row or {}).get("path") or "")
            if folder and os.path.exists(folder):
                index[str(workshop_id)] = Path(folder)
        if index:
            return index
        return self._build_existing_index()

    def _queue_guard(self):
        lock = getattr(self, "_queue_lock", None)
        if lock is None:
            lock = threading.Lock()
            self._queue_lock = lock
        return lock

    def _queue_title(self, item, meta, recorded: dict) -> str:
        """Visible card title. Blank, control, and digit-only values fall through."""
        wid = str(getattr(item, "published_file_id", "") or "")
        candidates = []
        if meta is not None:
            candidates.append(getattr(meta, "title", ""))
            candidates.append(getattr(meta, "name", ""))
        if isinstance(recorded, dict):
            candidates.append(recorded.get("title"))
            candidates.append(recorded.get("name"))
        from services.workshop_title import is_placeholder_workshop_title, recover_local_title

        for raw in candidates:
            text = _visible_text(raw)
            if text and not text.isdigit() and not is_placeholder_workshop_title(text, wid):
                return text
        folder = Path(str(getattr(item, "path", "") or ""))
        recovered = recover_local_title(folder, wid)
        if recovered:
            return recovered
        manifest = _manifest_title(folder)
        if manifest and not is_placeholder_workshop_title(manifest, wid):
            return manifest
        folder_name = _visible_text(folder.name)
        if folder_name and not folder_name.isdigit() and not is_placeholder_workshop_title(folder_name, wid):
            return folder_name
        return f"Workshop {wid}" if wid else "Workshop"

    def _queue_display(self, item) -> dict:
        """Queue card fields: title, then name, manifest, source folder, then Workshop id."""
        wid = str(item.published_file_id)
        recorded = (getattr(self, "_acf_baselines", {}) or {}).get(wid) or {}
        meta = (getattr(self, "_cloud_details", {}) or {}).get(wid)
        preview = ""
        if meta is not None:
            preview = str(getattr(meta, "preview_url", "") or "").strip()
        title = self._queue_title(item, meta, recorded if isinstance(recorded, dict) else {})
        folder_name = _visible_text(Path(str(getattr(item, "path", "") or "")).name)
        return {
            "id": wid,
            "name": title,
            "title": title,
            "folder_name": "" if not folder_name or folder_name.isdigit() else folder_name,
            "preview_url": preview,
            "cover": str(recorded.get("cover") or "") if isinstance(recorded, dict) else "",
            "internal_id": str(recorded.get("internal_id") or "") if isinstance(recorded, dict) else "",
            "state": "queued",
            "change": "update" if wid in getattr(self, "_force_overwrite_ids", set()) else "new",
            "message": "等待队列中",
            "bytes": primary_payload_signature(Path(item.path))[1],
            "percent": 0,
        }

    def _mark_queue_item(self, workshop_id: str, state: str, message: str, *, percent: int | None = None) -> None:
        with self._queue_guard():
            for row in self.queue_items:
                if str(row.get("id")) != str(workshop_id):
                    continue
                size = int(row.get("bytes") or 0)
                if state in {"writing", "running"}:
                    pct = 10 if percent is None else max(10, min(99, int(percent)))
                    message = (
                        f"归档写入中 · {pct}% · {format_byte_size(size)}"
                        if size else f"归档写入中 · {pct}%"
                    )
                    row["state"] = "writing"
                    row["percent"] = pct
                elif state == "queued":
                    row["state"] = "queued"
                    row["percent"] = 0
                    message = "等待队列中"
                elif state == "paused":
                    row["state"] = "paused"
                else:
                    row["state"] = state
                    row["percent"] = 100 if percent is None else int(percent)
                    if state in {"updated", "success"}:
                        row["finished_at"] = time.strftime("%Y-%m-%d %H:%M:%S", time.localtime())
                row["message"] = message
                return

    def _note_write_progress(self, workshop_id: str, copied: int, total: int) -> None:
        """Map bytes already copied onto the 10%–99% writing band."""
        with self._queue_guard():
            for row in self.queue_items:
                if str(row.get("id")) != str(workshop_id):
                    continue
                row["copied"] = int(copied or 0)
                if total:
                    row["bytes"] = int(total)
                break
        ratio = 0.0 if not total else min(1.0, max(0.0, float(copied or 0) / float(total)))
        percent = min(99, 10 + int(ratio * 89))
        self._mark_queue_item(workshop_id, "writing", "归档写入中", percent=percent)

    def _sync_queue_counts_locked(self) -> None:
        stats = getattr(self, "queue_stats", None)
        if not isinstance(stats, dict):
            stats = {}
            self.queue_stats = stats
        active = [
            row for row in self.queue_items
            if str(row.get("state") or "") in {"queued", "writing", "running", "paused"}
        ]
        stats["due"] = len(active)
        stats["done"] = len(getattr(self, "completed_items", []) or [])

    def _complete_queue_item(
        self,
        workshop_id: str,
        action: str,
        *,
        time_updated: int = 0,
        source_mtime: int = 0,
        managed_path: str = "",
    ) -> None:
        """Drop a finished archive write from the active queue into this round's changes."""
        wid = str(workshop_id or "")
        if not wid:
            return
        now = time.strftime("%Y-%m-%d %H:%M:%S", time.localtime())
        with self._queue_guard():
            found = None
            kept = []
            for row in self.queue_items:
                if found is None and str(row.get("id")) == wid:
                    found = row
                else:
                    kept.append(row)
            self.queue_items = kept
            if found is None:
                self._sync_queue_counts_locked()
                return
            kind = "UPDATED" if str(action or "").upper() == "UPDATED" else "ADDED"
            title = str(found.get("name") or found.get("title") or f"Workshop {wid}")
            size = int(found.get("bytes") or found.get("copied") or 0)
            record = {
                "workshop_id": wid,
                "id": wid,
                "title": title,
                "name": title,
                "cover_url": str(found.get("preview_url") or ""),
                "preview_url": str(found.get("preview_url") or ""),
                "cover_path": str(found.get("cover") or ""),
                "cover": str(found.get("cover") or ""),
                "action_type": kind,
                "finished_at": now,
                "size_bytes": size,
                "bytes": size,
                "internal_id": str(found.get("internal_id") or ""),
                "state": "updated" if kind == "UPDATED" else "success",
                "message": "已写入归档",
            }
            completed = getattr(self, "completed_items", None)
            if not isinstance(completed, list):
                completed = []
                self.completed_items = completed
            completed.append(record)
            self._sync_queue_counts_locked()
        try:
            self._commit_finished_item(
                wid,
                int(time_updated or 0),
                int(source_mtime or 0),
                str(managed_path or ""),
            )
        except Exception:
            logger.exception("workshop item commit failed for %s", wid)
            with self._queue_guard():
                if self.completed_items and str(self.completed_items[-1].get("workshop_id")) == wid:
                    self.completed_items.pop()
                if found is not None and all(str(row.get("id")) != wid for row in self.queue_items):
                    self.queue_items.append(found)
                self._sync_queue_counts_locked()
            raise
        if kind == "UPDATED":
            self._mark_cloud_backup_outdated(wid)

    def _mark_cloud_backup_outdated(self, workshop_id: str) -> None:
        """After an archive update, keep the previous cloud fingerprint so backup can see it."""
        resources = getattr(self, "resources", None)
        if resources is None:
            return
        app_id = int(getattr(self, "_active_app_id", 0) or 0)
        if app_id <= 0:
            opts = getattr(self, "_active_options", None)
            if opts is not None:
                app_id = int(self._workshop_app_id(opts) or 0)
        if app_id <= 0:
            return
        try:
            from services.cloud_backup.freshness import note_local_archive_updated

            note_local_archive_updated(resources, app_id, workshop_id)
        except Exception:
            logger.exception("cloud backup freshness was not updated for %s", workshop_id)

    def _commit_finished_item(
        self,
        workshop_id: str,
        time_updated: int,
        source_mtime: int,
        managed_path: str,
    ) -> None:
        """One transaction: this mod's synced status, timestamps, and the resume checkpoint."""
        opts = getattr(self, "_active_options", None)
        app_id = int(getattr(self, "_active_app_id", 0) or 0)
        if app_id <= 0 and opts is not None:
            app_id = self._workshop_app_id(opts)
        if app_id <= 0 or getattr(self, "resources", None) is None:
            return
        database = self._sync_baseline_db()
        if database is None or not hasattr(database, "commit_workshop_sync_item"):
            return
        with self._queue_guard():
            pending = [
                str(row.get("id"))
                for row in self.queue_items
                if row.get("state") in {"queued", "writing", "running", "paused"}
            ]
            done = [
                str(row.get("workshop_id") or row.get("id") or "")
                for row in self.completed_items
            ]
            changes = [dict(row) for row in self.completed_items]
            stats = dict(self.queue_stats)
        cancel = getattr(self, "_cancel", None)
        pause = getattr(self, "_pause", None)
        if cancel is not None and cancel.is_set():
            checkpoint_state = "interrupted"
        elif pause is not None and pause.is_set():
            checkpoint_state = "paused"
        else:
            checkpoint_state = "running"
        database.commit_workshop_sync_item(
            app_id,
            workshop_id,
            time_updated=int(time_updated or 0),
            source_mtime=int(source_mtime or 0),
            managed_path=managed_path,
            pending=pending,
            done=[item for item in done if item],
            changes=changes,
            skipped=int(stats.get("skipped") or 0),
            total=int(stats.get("subscribed") or 0),
            message=str(stats.get("queue") or ""),
            state=checkpoint_state,
        )
        recorded = (getattr(self, "_acf_baselines", {}) or {}).get(str(workshop_id))
        if isinstance(recorded, dict) and int(time_updated or 0) > 0:
            recorded["time_updated"] = int(time_updated)
            if int(source_mtime or 0) > 0:
                recorded["source_mtime"] = int(source_mtime)

    def _drop_queue_item(self, workshop_id: str) -> None:
        wid = str(workshop_id or "")
        if not wid:
            return
        with self._queue_guard():
            self.queue_items = [row for row in self.queue_items if str(row.get("id")) != wid]
            self._sync_queue_counts_locked()

    def export_queue_view(self) -> tuple[dict, list[dict], list[dict]]:
        """Consistent snapshot for the acquisition poll."""
        with self._queue_guard():
            stats = dict(getattr(self, "queue_stats", {}) or {})
            items = [dict(row) for row in (getattr(self, "queue_items", None) or [])]
            done = [dict(row) for row in (getattr(self, "completed_items", None) or [])]
        items.sort(key=lambda row: 0 if str(row.get("state") or "") in {"writing", "running"} else 1)
        return stats, items, done

    def _change_records(self) -> list[dict]:
        """This round's added and updated mods. Skipped rows are not stored."""
        done = list(getattr(self, "completed_items", None) or [])
        if done:
            return [dict(row) for row in done]
        rows = []
        for row in list(getattr(self, "queue_items", None) or []):
            state = str(row.get("state") or "")
            if state not in {"updated", "success"}:
                continue
            rows.append({
                "workshop_id": str(row.get("id") or ""),
                "title": str(row.get("name") or ""),
                "cover_url": str(row.get("preview_url") or ""),
                "cover_path": str(row.get("cover") or ""),
                "action_type": "UPDATED" if state == "updated" else "ADDED",
                "finished_at": str(row.get("finished_at") or ""),
                "size_bytes": int(row.get("bytes") or 0),
                "internal_id": str(row.get("internal_id") or ""),
            })
        return rows

    def _write_checkpoint(self, opts: SyncOptions, state: str) -> None:
        database = self._sync_baseline_db()
        app_id = self._workshop_app_id(opts)
        if database is None or app_id <= 0 or not hasattr(database, "save_workshop_sync_checkpoint"):
            return
        items = list(getattr(self, "queue_items", None) or [])
        completed = list(getattr(self, "completed_items", None) or [])
        pending = [
            str(row.get("id"))
            for row in items
            if row.get("state") in {"queued", "writing", "running", "paused"}
        ]
        done = [str(row.get("workshop_id") or row.get("id") or "") for row in completed]
        done = [item for item in done if item]
        if not done:
            done = [str(row.get("id")) for row in items if row.get("state") in {"updated", "success"}]
        stats = getattr(self, "queue_stats", None) or {}
        message = str(stats.get("queue") or "")
        if state == "running" and not completed:
            changes = []
        else:
            changes = self._change_records()
            if state == "done":
                message = str(getattr(self, "_round_summary", "") or message)
        waiting = self._waiting_records()
        if waiting:
            changes = list(changes or []) + waiting
        try:
            database.save_workshop_sync_checkpoint(
                app_id,
                state=state,
                total=int(stats.get("subscribed") or 0),
                skipped=int(stats.get("skipped") or 0),
                pending=pending,
                done=done,
                message=message,
                changes=changes,
            )
        except Exception:  # noqa: BLE001
            logger.debug("workshop checkpoint write failed", exc_info=True)

    def pause(self) -> None:
        self._pause.set()
        with self._queue_guard():
            self.queue_stats = {**self.queue_stats, "queue": "已暂停"}

    def resume_run(self) -> None:
        self._pause.clear()
        with self._queue_guard():
            self.queue_stats = {**self.queue_stats, "queue": "同步中"}

    def cancel(self) -> None:
        self._cancel.set()
        self._pause.clear()
        with self._queue_guard():
            self.queue_stats = {**self.queue_stats, "queue": "已取消"}

    def pause_item(self, workshop_id: str, paused: bool) -> None:
        wid = str(workshop_id or "").strip()
        if not wid:
            return
        if paused:
            self._item_paused.add(wid)
            self._mark_queue_item(wid, "paused", "已暂停")
        else:
            self._item_paused.discard(wid)
            self._mark_queue_item(wid, "queued", "等待归档")

    def _wait_if_paused(self, workshop_id: str) -> None:
        while self._pause.is_set() or str(workshop_id) in self._item_paused:
            if self._cancel.is_set():
                raise SyncCancelled()
            time.sleep(0.05)
        if self._cancel.is_set():
            raise SyncCancelled()

    def _build_existing_index(self) -> dict[str, Path]:
        """Map Steam Workshop ID → managed folder (sidecar only; never folder name)."""
        from services.mod_identity import extract_workspace_id

        index: dict[str, Path] = {}
        for folder in self.files.list_managed_mods():
            if self.resources:
                from services.file_ops import read_info_metadata_dict
                from core.mod_platform import normalize_platform
                raw=read_info_metadata_dict(folder) or {}
                # Skip unrelated game sidecars before runtime path hydration.
                # Missing legacy AppID still takes the original metadata path.
                raw_app=raw.get('app_id')
                if raw_app and str(raw_app)!=str(self._active_app_id):continue
                if normalize_platform(raw.get('platform') or raw.get('source_type') or 'steam')!='steam':continue
            meta = self.files.load_metadata(folder)
            if meta is None:
                continue
            if self.resources and int(meta.app_id or 0)!=self._active_app_id:
                continue
            pub = str(meta.published_file_id or "").strip()
            if pub.isdigit():
                index[pub] = folder
                continue
            ws = extract_workspace_id(
                workspace_id=str(getattr(meta, "workspace_id", "") or ""),
                title=str(meta.title or ""),
                source_url=str(meta.url or ""),
                legacy_token=pub,
            )
            if ws:
                index[ws] = folder
        return index

    @staticmethod
    def _stub_metadata_for_skip(
        pub_id: str,
        managed: Path,
        item,
        scanned,
    ) -> ModMetadata:
        stub = ModMetadata(
            published_file_id=pub_id,
            managed_path=str(managed),
            source_path=str(
                item.path
                if item is not None
                else next(
                    (s.path for s in scanned if s.published_file_id == pub_id),
                    managed,
                )
            ),
        )
        return stub

    def _fetch_source_timestamps_for_candidates(
        self,
        subscribed: list[tuple],
        progress: ProgressCallback,
    ) -> dict[str, int | None]:
        """Cloud GetPublishedFileDetails for every subscribed id, in posts of at most 100. No page scrape."""
        if not subscribed:
            return {}
        ids = [item.published_file_id for item, _existing in subscribed]
        progress(
            "metadata",
            0,
            max(len(ids), 1),
            f"Checking Steam update timestamps for {len(ids)} mod(s)…",
        )
        refreshed = self._cloud_time_batch(ids)
        self._cloud_details = {str(meta.published_file_id): meta for meta in refreshed}
        out: dict[str, int | None] = {}
        for meta in refreshed:
            if meta.fetch_error:
                self._timestamp_failures[meta.published_file_id] = meta.fetch_error
                continue
            if self.resources and int(meta.app_id or 0) != self._active_app_id:
                self._timestamp_failures[meta.published_file_id] = "Steam 来源 AppID 不匹配"
                continue
            # Explicit API response with missing/zero time_updated stays missing.
            # A local .acf time is not a substitute for the cloud time.
            out[meta.published_file_id] = normalize_source_timestamp(meta.time_updated)
        return out

    def _cloud_time_batch(self, ids: list[str]) -> list[ModMetadata]:
        """Cloud timestamps in posts of at most 100 ids. No page scrape."""
        return self._post_details_chunks(ids, allow_refresh=True)

    def _fetch_update_metadata(self, ids: list[str], on_progress) -> list[ModMetadata]:
        """Metadata for mods already classified as new or updated. No page scrape."""
        found = self._post_details_chunks(ids, allow_refresh=False, on_progress=on_progress)
        if on_progress:
            on_progress(len(ids), max(len(ids), 1))
        return found

    def _post_details_chunks(
        self,
        ids: list[str],
        *,
        allow_refresh: bool,
        on_progress=None,
    ) -> list[ModMetadata]:
        chunks = [
            ids[start:start + PUBLISHED_DETAILS_CHUNK]
            for start in range(0, len(ids), PUBLISHED_DETAILS_CHUNK)
        ]
        if not chunks:
            return []

        def _one(chunk: list[str]) -> list[ModMetadata]:
            fetch_once = getattr(type(self.client), "get_published_file_details_once", None)
            try:
                if callable(fetch_once):
                    try:
                        return list(self.client.get_published_file_details_once(
                            chunk, timeout=8, localize=False
                        ))
                    except TypeError:
                        return list(self.client.get_published_file_details_once(chunk, timeout=8))
                if allow_refresh:
                    return list(self.client.refresh_details(chunk))
                return list(self.client.get_details_batch(chunk, on_progress=on_progress))
            except Exception as exc:  # noqa: BLE001
                logger.warning("Steam details chunk failed: %s", exc)
                return [
                    ModMetadata(published_file_id=str(fid), fetch_error=str(exc))
                    for fid in chunk
                ]

        if len(chunks) == 1:
            return _one(chunks[0])
        parts: list[list[ModMetadata] | None] = [None] * len(chunks)
        workers = min(PUBLISHED_DETAILS_WORKERS, len(chunks))
        with ThreadPoolExecutor(max_workers=workers) as pool:
            futures = {pool.submit(_one, chunk): index for index, chunk in enumerate(chunks)}
            for future in as_completed(futures):
                index = futures[future]
                parts[index] = future.result()
        merged: list[ModMetadata] = []
        for part in parts:
            merged.extend(part or [])
        return merged

    def _apply_source_timestamp_baseline(
        self,
        managed: Path,
        pub_id: str,
        source_ts: int,
    ) -> bool:
        """
        Establish ``time_updated`` baseline without re-copying mod content.

        Contract: local ``time_updated=0`` here means “no sync baseline yet”, not
        “must re-download”. Only metadata is updated; mod files are untouched.

        Returns True when metadata was updated.
        """
        meta = self.files.load_metadata(managed)
        if meta is None:
            meta = ModMetadata(published_file_id=pub_id, managed_path=str(managed))
        old = normalize_source_timestamp(meta.time_updated)
        source = normalize_source_timestamp(source_ts)
        if source is None:
            return False
        if old is not None and source < old:
            logger.warning(
                "[SYNC] mod_id=%s source_timestamp_regression old=%s new=%s",
                pub_id,
                old,
                source,
            )
            return False
        if old == source:
            return False
        meta.time_updated = source
        self.files.save_metadata(meta, managed, sync_reason="source_timestamp_baseline")
        logger.info(
            "[SYNC] mod_id=%s decision=BASELINE timestamp updated old=%s new=%s",
            pub_id,
            old,
            source,
        )
        return True

    def _is_fully_synced_mod(self, managed: Path) -> bool:
        """
        True when the managed folder needs no further *file* sync work:

        - folder name is not a bare numeric ID (Detection A already done)
        - ``mod.json`` exists

        Offline Steam HTML is a separate queue and is not required here.
        """
        if not managed.is_dir():
            return False
        if managed.name.isdigit():
            return False
        return self.files.metadata_path(managed).is_file()

    def _has_valid_offline_page(self, managed: Path) -> bool:
        """
        True when a real (non-stub, non-error) offline page exists.

        Requires ``index.html`` present, non-empty, and a valid Steam Workshop
        mirror (not a failure stub / Steam error / login page).
        """
        from services.archive import is_valid_steam_workshop_page

        candidates = (
            self.files.info_dir_for_write(managed) / "index.html",
            self.files.info_dir(managed) / "index.html",
        )
        seen: set[Path] = set()
        for path in candidates:
            try:
                key = path.resolve()
            except OSError:
                key = path
            if key in seen:
                continue
            seen.add(key)
            try:
                if is_valid_steam_workshop_page(path):
                    return True
            except OSError:
                continue
        return False

    # ------------------------------------------------------------------
    # Worker stages
    # ------------------------------------------------------------------

    def _copy_only(
        self,
        meta: ModMetadata,
        opts: SyncOptions,
        existing_index: dict[str, Path],
    ) -> tuple[str, Path]:
        """
        Returns ``(outcome_hint, managed_path)``.

        Detection A: rename numeric folders to real titles.
        Detection B: skip ``copytree`` when the managed folder already exists
        (unless ``overwrite_files``).
        Network stage later handles Detection C (offline page).

        outcome_hint:
          - skipped_incomplete: reuse folder, still may need net fill
          - success: freshly copied (or overwritten)
        """
        self._wait_if_paused(str(meta.published_file_id or ""))
        wid = str(meta.published_file_id or "")
        if self.resources:
            hit = self.resources.db.find_mod_for_registration('steam', self._active_app_id, meta.published_file_id)
            if hit:
                raw = self.resources.db._conn.execute('SELECT deploy_status FROM mods WHERE mod_id=?', (hit.mod_id,)).fetchone()
                if not raw or raw[0] != 'not_deployed':
                    raise PermissionError('已部署或未知状态的 Mod 禁止同步改写归档')
            destination = existing_index.get(meta.published_file_id)
            if destination:
                destination = self.resources.validate(destination)
                if hit and self.resources.db.get_user_override_fields(hit.mod_id).get('cover'):
                    info=self.resources.db.get_mod_display_info(hit.mod_id)
                    cover=Path(info.cover_path) if info and info.cover_path else None
                    cover=(destination/cover).resolve() if cover is not None else None
                    roots=[destination/'.info',destination/'smm_info']
                    if cover is None or cover.stem.lower() not in ('cover','preview') or not any(cover.is_relative_to(p.resolve()) for p in roots):
                        raise PermissionError('自定义封面路径未满足同步恢复合同，未改写归档；请先用更换封面保存为托管封面')
                for resource in destination.rglob('*'):
                    self.resources.validate(resource)
                    if resource.name == 'deploy_manifest.json':
                        raise PermissionError('已有部署 manifest，拒绝同步归档')
        existing = existing_index.get(meta.published_file_id)
        force_overwrite = (
            opts.overwrite_files
            or meta.published_file_id in self._force_overwrite_ids
        )
        outcome_hint = "success"
        backup_wins = True
        managed: Path

        with self._alloc_lock:
            # Detection A — numeric ID folder → real Mod title
            if existing and existing.exists():
                existing = self._rename_numeric_if_needed(existing, meta)
                existing_index[meta.published_file_id] = existing

            # Force overwrite: re-copy into (possibly renamed) destination
            if existing and force_overwrite:
                # Correct Workshop→SMM Junction: source and dest are the same
                # physical tree. copy_mod would rmtree the only real files.
                junction = evaluate_steam_sync_update_copy(
                    source=Path(str(meta.source_path or "")),
                    destination=existing,
                    workspace_id=str(meta.published_file_id or ""),
                )
                log_steam_sync_junction_decision(
                    junction,
                    workspace_id=str(meta.published_file_id or ""),
                )
                if junction.skip_physical_copy:
                    meta.managed_path = str(existing)
                    existing_index[meta.published_file_id] = existing
                    managed = existing
                    backup_wins = False
                else:
                    from services.sidecar_hydration import (
                        protect_live_sidecar_before_overwrite,
                    )

                    if not protect_live_sidecar_before_overwrite(
                        existing,
                        workspace_id=str(meta.published_file_id or ""),
                        app_id=int(meta.app_id or 0),
                    ):
                        raise RuntimeError(
                            "sidecar backup protect failed; refusing overwrite "
                            f"workspace_id={meta.published_file_id}"
                        )
                    self._mark_queue_item(wid, "writing", "归档写入中", percent=10)
                    managed = self.files.copy_mod(
                        meta,
                        overwrite_existing=True,
                        destination=existing,
                        on_bytes=lambda done, total, item_id=wid: self._note_write_progress(item_id, done, total),
                    )
                    managed = self._rename_numeric_if_needed(Path(managed), meta)
                    existing_index[meta.published_file_id] = managed
                    backup_wins = True
            elif existing and existing.exists() and opts.skip_existing:
                # Detection B — folder exists: skip large copytree
                meta.managed_path = str(existing)
                managed = existing
                outcome_hint = "skipped_incomplete"
                backup_wins = False
            else:
                self._mark_queue_item(wid, "writing", "归档写入中", percent=10)
                managed = self.files.copy_mod(
                    meta,
                    overwrite_existing=False,
                    on_bytes=lambda done, total, item_id=wid: self._note_write_progress(item_id, done, total),
                )
                managed = self._rename_numeric_if_needed(Path(managed), meta)
                existing_index[meta.published_file_id] = managed
                backup_wins = True

        if self.resources:
            # Re-copy may remove the live sidecar. Restore proof only for an already
            # registered Steam entity; never mint identity before new FS materialization.
            hit=self.resources.db.find_mod_for_registration('steam',self._active_app_id,meta.published_file_id)
            if hit is not None:
                from services.info_sidecar import ensure_registration_info_proof
                ensure_registration_info_proof(managed,hit.mod_id,db=self.resources.db)
        self._hydrate_managed_sidecar(meta, managed, backup_wins=backup_wins)
        action = "UPDATED" if meta.published_file_id in self._force_overwrite_ids or wid in self._force_overwrite_ids else "ADDED"
        cloud = (getattr(self, "_cloud_details", {}) or {}).get(wid)
        stamp = normalize_source_timestamp(getattr(cloud, "time_updated", 0) if cloud is not None else 0)
        if stamp is None:
            stamp = normalize_source_timestamp(getattr(meta, "time_updated", 0)) or 0
        source_mtime, _size = primary_payload_signature(Path(str(meta.source_path or "")))
        self._complete_queue_item(
            wid,
            action,
            time_updated=int(stamp or 0),
            source_mtime=int(source_mtime or 0),
            managed_path=str(managed),
        )
        return outcome_hint, managed

    def _hydrate_managed_sidecar(
        self,
        meta: ModMetadata,
        managed: Path,
        *,
        backup_wins: bool,
    ) -> None:
        """Workshop ``.info`` is a candidate only. Backup user assets win."""
        from services.sidecar_hydration import hydrate_managed_sidecar

        result = hydrate_managed_sidecar(
            managed,
            workspace_id=str(meta.published_file_id or ""),
            app_id=int(meta.app_id or 0),
            source="workshop",
            backup_wins=backup_wins,
            commit_backup=True,
        )
        if not result.ok:
            raise RuntimeError(
                "sidecar hydration failed "
                f"workspace_id={meta.published_file_id} path={managed}"
            )

    def _rename_numeric_if_needed(self, folder: Path, meta: ModMetadata) -> Path:
        """If *folder* is named with digits only, rename it to the Mod title."""
        if not folder.name.isdigit():
            return folder
        self.files.enrich_title_from_db(meta)
        if not (meta.title or "").strip() or meta.title.strip().isdigit():
            return folder

        desired = self.files.mod_folder_name(meta)
        if desired == folder.name:
            return folder

        from core.sanitize import unique_destination

        target = unique_destination(
            folder.parent,
            desired,
            published_file_id=meta.published_file_id,
        )
        if target.resolve() == folder.resolve():
            return folder
        try:
            folder.rename(target)
            meta.managed_path = str(target)
            self.files.save_metadata(meta, target)
            logger.info(
                "Renamed mod folder %s -> %s", folder.name, target.name
            )
            return target
        except OSError as exc:
            logger.warning("Rename failed %s -> %s: %s", folder, target, exc)
            return folder

    def _network_enrich_and_save(
        self,
        meta: ModMetadata,
        managed: Path,
        opts: SyncOptions,
        on_status: Callable[[str], None] | None = None,
    ) -> None:
        # time_updated (and other metadata) is committed only after copy + enrich
        # succeed; a failed sync must leave the prior baseline for retry detection.
        self._stamp_steam_identity_fields(meta)
        self._network_enrich(meta, managed, opts, on_status=on_status)
        self.files.save_metadata(meta, managed)

    @staticmethod
    def _stamp_steam_identity_fields(meta: ModMetadata) -> None:
        """Ensure sidecar carries official Steam identity facts for entity bind."""
        from core.mod_platform import PLATFORM_STEAM, steam_workshop_url

        wid = str(meta.published_file_id or "").strip()
        if not wid.isdigit():
            return
        if not str(meta.source_type or "").strip():
            meta.source_type = PLATFORM_STEAM
        if not str(meta.url or "").strip():
            meta.url = steam_workshop_url(wid)

    def _persist_steam_sidecar_identity(self, managed: Path, meta: ModMetadata) -> None:
        """Write Steam external_id / workspace_id into ``.info`` (ModMetadata lacks them)."""
        from core.mod_platform import PLATFORM_STEAM, steam_workshop_url
        from services.file_ops import persist_unified_metadata_dict, read_info_metadata_dict

        wid = str(meta.published_file_id or "").strip()
        if not wid.isdigit():
            return
        data = dict(read_info_metadata_dict(managed) or {})
        data["published_file_id"] = wid
        data["source_type"] = PLATFORM_STEAM
        data["platform"] = PLATFORM_STEAM
        data["external_id"] = wid
        data["workspace_id"] = wid
        data["url"] = str(meta.url or steam_workshop_url(wid))
        if meta.title:
            data["title"] = meta.title
        if meta.app_id:
            data["app_id"] = int(meta.app_id)
        if meta.game_name:
            data["game_name"] = meta.game_name
        persist_unified_metadata_dict(
            managed, data, sync_backup=False, sync_reason="sync"
        )

    def _network_enrich(
        self,
        meta: ModMetadata,
        managed: Path,
        opts: SyncOptions,
        *,
        on_status: Callable[[str], None] | None = None,
    ) -> None:
        """Cover download + offline archive (shared Session for archive batch)."""
        need_cover = opts.download_covers and bool(meta.preview_url)
        need_archive = bool(opts.archive_pages)

        local_cover = self.files.find_local_cover(managed)
        if local_cover:
            meta.cover_path = str(local_cover)
            info = self.files.info_dir(managed)
            try:
                if (
                    local_cover.parent.resolve() == info.resolve()
                    and not opts.overwrite_files
                ):
                    need_cover = False
            except OSError:
                pass

        # Detection C — missing / empty index.html must be (re)fetched
        if not opts.overwrite_files and self._has_valid_offline_page(managed):
            write_index = self.files.info_dir_for_write(managed) / "index.html"
            read_index = self.files.info_dir(managed) / "index.html"
            chosen = read_index
            try:
                if write_index.is_file() and write_index.stat().st_size > 0:
                    chosen = write_index
            except OSError:
                pass
            meta.offline_page_path = str(chosen)
            need_archive = False
            if on_status is not None:
                on_status("skip_page")
        elif opts.overwrite_files:
            need_archive = bool(opts.archive_pages)

        info_dir = self.files.ensure_info_dir(managed)

        # Cover uses Steam Web API client (not Workshop HTML); keep isolated.
        if need_cover and meta.preview_url:
            with SteamWorkshopClient(
                timeout=self.client.timeout,
                enable_scrape_fallback=False,
                request_interval=0.05,
            ) as client:
                saved = client.fetch_and_save_cover(
                    meta,
                    info_dir,
                    filename=COVER_BASENAME,
                )
                if saved:
                    meta.cover_path = str(saved)

        # Archive is opt-in only (dedicated offline queue). Never run via net_workers
        # concurrency when archive_pages is False.
        if need_archive:
            archived = self.archiver.archive(
                meta.published_file_id,
                info_dir,
                overwrite=True,
                metadata=meta,
                on_status=on_status,
            )
            path = (
                archived.path
                if hasattr(archived, "path")
                else Path(archived)
            )
            meta.offline_page_path = str(path)
            if not self._has_valid_offline_page(managed):
                ensured = self.archiver.ensure_offline_page(
                    info_dir,
                    meta.published_file_id,
                    metadata=meta,
                    on_status=None,
                    force_refresh=False,
                )
                path = (
                    ensured.path
                    if hasattr(ensured, "path")
                    else Path(ensured)
                )
                meta.offline_page_path = str(path)
        elif not meta.offline_page_path:
            write_index = self.files.info_dir_for_write(managed) / "index.html"
            read_index = self.files.info_dir(managed) / "index.html"
            if write_index.is_file() or read_index.is_file():
                meta.offline_page_path = str(
                    write_index if write_index.is_file() else read_index
                )

    def sync_offline_pages_only(
        self,
        *,
        mod_ids: list[str] | None = None,
        options: SyncOptions | None = None,
        on_progress: ProgressCallback | None = None,
    ) -> SyncResult:
        """
        Dedicated Archive queue: Steam offline pages for mods already in library.

        Does **not** copy workshop files, fetch Steam API metadata, resolve
        game names, or download covers.

        Scheduling: Mod-level ``ThreadPoolExecutor`` (``OFFLINE_ARCHIVE_MOD_WORKERS``).
        HTML GETs remain paced by ``SteamArchiveLimiter``; all Mods share
        ``GLOBAL_ASSET_WORKERS`` via ``_GLOBAL_ASSET_SEMAPHORE`` (no per-Mod
        asset pool multiplication).
        """
        opts = options or SyncOptions(
            archive_pages=True,
            download_covers=False,
            skip_existing=True,
            overwrite_files=False,
        )
        opts.archive_pages = True
        result = SyncResult()
        self.files.ensure_target_root()
        self._begin_archive_batch(opts)

        progress_lock = threading.Lock()
        result_lock = threading.Lock()
        state = {
            "running": 0,
            "completed": 0,
            "blocked": is_archive_globally_blocked(),
            "running_names": {},  # key -> label
        }

        def _counts(total: int) -> tuple[int, int, int]:
            running = int(state["running"])
            completed = int(state["completed"])
            queued = max(0, total - completed - running)
            return queued, running, completed

        def progress(
            phase: str,
            current: int,
            total: int,
            message: str,
            *,
            current_mod_name: str = "",
            phase_detail: str = "",
            in_progress: bool = False,
        ) -> None:
            queued, running, completed = _counts(total)
            emit_progress(
                on_progress,
                phase,
                current,
                total,
                message,
                current_mod_name=current_mod_name,
                phase_detail=phase_detail,
                in_progress=in_progress,
                queued_count=queued,
                running_count=running,
                completed_count=completed,
            )

        def _mod_label(meta: ModMetadata, folder: Path) -> str:
            game = (meta.game_display_name or "").strip()
            if not game:
                try:
                    parent = folder.parent.name
                    if parent and parent not in {".", ""}:
                        game = parent
                except Exception:  # noqa: BLE001
                    game = ""
            title = meta.display_name
            return f"[{game}] {title}" if game else title

        def _summary() -> str:
            with result_lock:
                return (
                    f"离线网页同步完成：成功 {len(result.success)}，"
                    f"失败 {len(result.failed)}，"
                    f"429 {len(result.rate_limited)}，"
                    f"跳过 {len(result.skipped)}"
                )

        def _emit_queue(
            total: int,
            *,
            phase_detail: str,
            current_mod_name: str = "",
            in_progress: bool = True,
        ) -> None:
            with progress_lock:
                queued, running, completed = _counts(total)
                names = list(state["running_names"].values())
            if not current_mod_name and names:
                current_mod_name = "\n".join(names[:OFFLINE_ARCHIVE_MOD_WORKERS])
            progress(
                "offline",
                completed,
                max(total, 1),
                "Steam 离线网页同步",
                current_mod_name=current_mod_name,
                phase_detail=phase_detail,
                in_progress=in_progress or running > 0,
            )

        # Allow up to N mods inside archive() so asset phases can overlap.
        # HTML remains single-flight via SteamArchiveLimiter (archive.py).
        prev_sem = archive_mod._ARCHIVE_SEMAPHORE
        archive_mod._ARCHIVE_SEMAPHORE = threading.Semaphore(
            OFFLINE_ARCHIVE_MOD_WORKERS
        )

        try:
            id_filter = {str(x) for x in mod_ids} if mod_ids else None
            work: list[tuple[Path, ModMetadata]] = []
            for folder in self.files.list_managed_mods():
                meta = self.files.load_metadata(folder)
                if meta is None:
                    continue
                pub = str(meta.published_file_id or "")
                if id_filter is not None and pub not in id_filter:
                    continue
                if not pub:
                    continue
                work.append((folder, meta))

            total = len(work)
            _emit_queue(
                total,
                phase_detail="正在处理…",
                in_progress=True,
            )
            if not work:
                progress("done", 0, 1, "没有可同步的离线网页")
                return result

            def _process_one(folder: Path, meta: ModMetadata) -> None:
                label = _mod_label(meta, folder)
                key = str(folder)

                with progress_lock:
                    state["running"] += 1
                    state["running_names"][key] = label
                    blocked_now = bool(state["blocked"]) or is_archive_globally_blocked()
                    if blocked_now:
                        state["blocked"] = True
                _emit_queue(
                    total,
                    phase_detail="准备处理…",
                    current_mod_name=label,
                    in_progress=True,
                )

                phase_detail = "准备处理…"
                try:
                    if self._has_valid_offline_page(folder):
                        write_index = (
                            self.files.info_dir_for_write(folder) / "index.html"
                        )
                        read_index = self.files.info_dir(folder) / "index.html"
                        meta.offline_page_path = str(
                            write_index if write_index.is_file() else read_index
                        )
                        with result_lock:
                            result.skipped.append(meta)
                        phase_detail = "跳过（已有离线页）"
                        return

                    with progress_lock:
                        blocked_now = bool(state["blocked"]) or (
                            is_archive_globally_blocked()
                        )
                        if blocked_now:
                            state["blocked"] = True
                    if blocked_now:
                        with result_lock:
                            result.rate_limited.append(
                                (meta, RATE_LIMIT_USER_MESSAGE)
                            )
                        phase_detail = RATE_LIMIT_USER_MESSAGE
                        return

                    info_dir = self.files.ensure_info_dir(folder)

                    def _status(kind: str, _label: str = label) -> None:
                        detail_map = {
                            "start": "正在下载页面资源…",
                            "ok": "离线页面完成",
                            "skipped": "跳过（已有离线页）",
                            "rate_limited": RATE_LIMIT_USER_MESSAGE,
                            "fail": "离线页面失败",
                        }
                        _emit_queue(
                            total,
                            phase_detail=detail_map.get(kind, kind),
                            current_mod_name=_label,
                            in_progress=True,
                        )

                    _emit_queue(
                        total,
                        phase_detail="正在下载页面资源…",
                        current_mod_name=label,
                        in_progress=True,
                    )

                    ensured = self.archiver.ensure_offline_page(
                        info_dir,
                        meta.published_file_id,
                        metadata=meta,
                        on_status=_status,
                        force_refresh=False,
                    )
                    path = (
                        ensured.path
                        if hasattr(ensured, "path")
                        else Path(ensured)
                    )

                    meta.offline_page_path = str(path)
                    try:
                        self.files.save_metadata(meta, folder)
                    except OSError as exc:
                        logger.warning(
                            "save_metadata failed for %s: %s", folder, exc
                        )

                    outcome = getattr(ensured, "outcome", None)
                    status = read_archive_status(info_dir)
                    if outcome == "skipped":
                        with result_lock:
                            result.skipped.append(meta)
                        phase_detail = "跳过（已有离线页）"
                    elif outcome == "rate_limited" or (
                        status
                        and status.get("archive_failed_reason")
                        == _RATE_LIMITED_REASON
                    ):
                        # Only freeze the queue when the global HTML fuse is armed.
                        # A single Mod stub / transient 429 must not mark the rest.
                        if is_archive_globally_blocked():
                            with progress_lock:
                                state["blocked"] = True
                            with result_lock:
                                result.rate_limited.append(
                                    (meta, RATE_LIMIT_USER_MESSAGE)
                                )
                            phase_detail = RATE_LIMIT_USER_MESSAGE
                        else:
                            with result_lock:
                                result.failed.append(
                                    (meta, "HTML 429 after retries (no global block)")
                                )
                            phase_detail = "离线页面失败"
                    elif outcome == "failed":
                        with result_lock:
                            result.failed.append(
                                (
                                    meta,
                                    getattr(ensured, "error", None)
                                    or "archive failed",
                                )
                            )
                        phase_detail = "离线页面失败"
                    elif outcome == "success" or self._has_valid_offline_page(
                        folder
                    ):
                        with result_lock:
                            result.success.append(meta)
                        phase_detail = "离线页面完成"
                    elif is_stub_offline_page(path):
                        with result_lock:
                            result.failed.append(
                                (meta, "archive produced stub / cooldown")
                            )
                        phase_detail = "离线页面失败"
                    else:
                        with result_lock:
                            result.failed.append(
                                (meta, "offline page missing after archive")
                            )
                        phase_detail = "离线页面失败"
                except Exception as exc:  # noqa: BLE001
                    logger.warning(
                        "offline archive worker failed for %s: %s", folder, exc
                    )
                    with result_lock:
                        result.failed.append((meta, str(exc)))
                    phase_detail = "离线页面失败"
                finally:
                    with progress_lock:
                        state["running"] = max(0, int(state["running"]) - 1)
                        state["running_names"].pop(key, None)
                        state["completed"] = int(state["completed"]) + 1
                    _emit_queue(
                        total,
                        phase_detail=phase_detail,
                        current_mod_name=label,
                        in_progress=False,
                    )

            workers = max(1, int(OFFLINE_ARCHIVE_MOD_WORKERS))
            with ThreadPoolExecutor(max_workers=workers) as pool:
                futures = [
                    pool.submit(_process_one, folder, meta)
                    for folder, meta in work
                ]
                for fut in as_completed(futures):
                    # Surface unexpected worker crashes (already logged inside).
                    exc = fut.exception()
                    if exc is not None:
                        logger.warning("offline archive future error: %s", exc)

            progress("done", total, max(total, 1), _summary())
            return result
        finally:
            archive_mod._ARCHIVE_SEMAPHORE = prev_sem
            self._end_archive_batch()
