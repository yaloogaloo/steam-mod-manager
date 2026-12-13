"""Copy Mod folders, persist metadata, and locate cover images."""

from __future__ import annotations

import json
import logging
import os
import shutil
import stat
import sys
import zipfile
from pathlib import Path
from typing import Any, Callable, Mapping

from core.models import ModMetadata
from core.sanitize import sanitize_folder_name, unique_destination

logger = logging.getLogger(__name__)


class ArchiveTreeLocked(OSError):
    """A tree delete still failed after the read-only bit was cleared."""

    def __init__(self, path: Path | str, cause: BaseException | None = None) -> None:
        super().__init__("本地文件正被其他程序占用，暂时无法删除。可以改为「仅注销，保留本地文件」。")
        self.filename = str(path)
        self.cause_error = cause

    def __str__(self) -> str:
        return self.args[0]


def _access_denied(error: BaseException) -> bool:
    if isinstance(error, PermissionError):
        return True
    if getattr(error, "winerror", None) in (5, 32):
        return True
    if getattr(error, "errno", None) in (1, 13):
        return True
    text = str(error).lower()
    return "access is denied" in text or "winerror 5" in text or "拒绝访问" in text


def remove_directory_tree(path: Path | str) -> None:
    """Delete a directory, clearing Windows read-only (WinError 5) before retry.

    A file that is still locked by another process raises ``ArchiveTreeLocked``
    with a player-facing message and no traceback.
    """
    target = Path(path)

    def _retry(func, failed, error: BaseException) -> None:
        if isinstance(error, ArchiveTreeLocked) or not _access_denied(error):
            raise error
        try:
            os.chmod(failed, stat.S_IWRITE)
            func(failed)
        except OSError as retry:
            logger.warning("directory delete still blocked at %s: %s", failed, retry)
            raise ArchiveTreeLocked(failed, retry) from retry

    def _onerror(func, failed, exc_info) -> None:
        _retry(func, failed, exc_info[1])

    def _onexc(func, failed, error: BaseException) -> None:
        _retry(func, failed, error)

    try:
        if sys.version_info >= (3, 12):
            shutil.rmtree(target, onexc=_onexc)
        else:
            shutil.rmtree(target, onerror=_onerror)
    except ArchiveTreeLocked:
        raise
    except PermissionError as exc:
        raise ArchiveTreeLocked(target, exc) from exc


def _resolve_mod_pk_for_metadata(metadata: ModMetadata | None) -> str:
    """Frozen UUID or stored PK → SQLite ``mods.mod_id``. Never folder names."""
    from services.mod_library_cache import dal_mod_pk

    if metadata is None:
        return ""
    stored = str(metadata.mod_pk or "").strip()
    pk = dal_mod_pk(stored) if stored else ""
    if pk:
        return pk
    frozen = str(metadata.entity_internal_id() or "").strip()
    return dal_mod_pk(frozen) if frozen else ""

INFO_DIR_NAME = ".info"
LEGACY_INFO_DIR_NAME = "info"
METADATA_FILENAME = "metadata.json"
LEGACY_METADATA_FILENAME = "mod.json"
COVER_BASENAME = "cover"
LEGACY_COVER_BASENAME = "preview"

_IGNORE_CONTENT_DIRS = frozenset({INFO_DIR_NAME, LEGACY_INFO_DIR_NAME, "历史版本"})
_ARCHIVE_SUFFIXES = frozenset({".zip", ".7z", ".rar"})
MISSING_CONTENT_METADATA_KEY = "is_missing_content"


def _zip_has_payload(archive_path: Path) -> bool:
    try:
        with zipfile.ZipFile(archive_path, "r") as zf:
            return any(
                bool(name) and not str(name).endswith("/") for name in zf.namelist()
            )
    except (OSError, zipfile.BadZipFile):
        # Unreadable zip → do not mark missing (avoid false positives).
        return True


def is_missing_mod_content(
    managed_path: str | Path,
    *,
    mod_id: int | str | None = None,
    db: Any = None,
) -> bool:
    """
    True when the managed folder has no local Mod payload outside ``.info`` / ``info``.

    Uses :func:`services.local_file_index.has_local_mod_payload` (presence only).
    Deployment legality is enforced separately at deploy time.
    """
    from services.local_file_index import has_local_mod_payload

    root = Path(managed_path)
    mid = str(mod_id or "").strip() or None
    if mid is None and root.is_dir():
        data = read_info_metadata_dict(root) or {}
        mid = str(data.get("published_file_id") or "").strip() or None
    return not has_local_mod_payload(root, mod_id=mid, db=db)


def set_is_missing_content(managed_path: str | Path, missing: bool) -> None:
    """Persist ``is_missing_content`` into ``.info/metadata.json``."""
    root = Path(managed_path)
    if not root.is_dir():
        return
    data = read_info_metadata_dict(root) or {}
    data[MISSING_CONTENT_METADATA_KEY] = bool(missing)
    persist_unified_metadata_dict(root, data)


def apply_missing_content_marker(
    managed_path: str | Path,
    *,
    sync_backup: bool = True,
) -> bool:
    """Detect empty payload, write ``is_missing_content``, return the flag.

    ARCHITECTURE RULE
    -----------------
    This updates the sticky ``.info`` marker only. It must **not** be used by
    Import / Deploy / Archive / Reconcile as a shortcut to set
    ``mods.content_status=content_missing``. Persist missing via
    ``services.content_status_eval`` (Refresh) instead.
    """
    missing = is_missing_mod_content(managed_path)
    root = Path(managed_path)
    if not root.is_dir():
        return missing
    data = read_info_metadata_dict(root) or {}
    data[MISSING_CONTENT_METADATA_KEY] = bool(missing)
    persist_unified_metadata_dict(root, data, sync_backup=sync_backup)
    return missing


def clear_missing_content_if_present(managed_path: str | Path) -> bool:
    """
    If the managed folder now has payload files, persist ``is_missing_content=False``.

    Returns True when the flag was cleared. Does not mark empty folders as missing.
    """
    if is_missing_mod_content(managed_path):
        return False
    set_is_missing_content(managed_path, False)
    return True


def read_is_missing_content(managed_path: str | Path) -> bool:
    """
    True when the managed folder has no deployable payload.

    Live filesystem content is authoritative. A stale sticky
    ``is_missing_content=true`` flag (e.g. left over from an empty import
    before an archive arrived) must not override a real payload — that
    caused Deploy to falsely report “内容缺失” for Mods that already had
    files on disk.
    """
    if not is_missing_mod_content(managed_path):
        data = read_info_metadata_dict(managed_path) or {}
        if data.get(MISSING_CONTENT_METADATA_KEY) is True:
            try:
                set_is_missing_content(managed_path, False)
            except OSError:
                logger.debug(
                    "heal stale is_missing_content failed for %s",
                    managed_path,
                    exc_info=True,
                )
        return False
    return True


class ModFileManager:
    """
    Filesystem helpers for the managed library::

        <target_root>/
            <Game English Name>/
                <Mod Title>/
                    .info/metadata.json
                    .info/index.html
                    …
    """

    def __init__(self, target_root: str | Path) -> None:
        self.target_root = Path(target_root).expanduser().resolve()
        self._pub_index: dict[str, Path] | None = None

    def ensure_target_root(self) -> Path:
        self.target_root.mkdir(parents=True, exist_ok=True)
        return self.target_root

    def info_dir(self, managed_path: Path) -> Path:
        """
        Resolve the metadata directory for reading.

        Prefers ``.info``; falls back to legacy ``info`` when present so old
        libraries keep working.
        """
        managed = Path(managed_path)
        modern = managed / INFO_DIR_NAME
        if modern.is_dir():
            return modern
        legacy = managed / LEGACY_INFO_DIR_NAME
        if legacy.is_dir():
            return legacy
        return modern

    def info_dir_for_write(self, managed_path: Path) -> Path:
        """Always use ``.info`` for new writes."""
        return Path(managed_path) / INFO_DIR_NAME

    def metadata_path(self, managed_path: Path) -> Path:
        """Canonical write path: ``.info/metadata.json``."""
        return self.info_dir_for_write(managed_path) / METADATA_FILENAME

    @staticmethod
    def _metadata_read_candidates(info_dir: Path) -> list[Path]:
        """Prefer ``metadata.json``; fall back to legacy ``mod.json``."""
        return [
            info_dir / METADATA_FILENAME,
            info_dir / LEGACY_METADATA_FILENAME,
        ]

    def game_folder_name(self, metadata: ModMetadata) -> str:
        """Sanitized English game folder under the library root."""
        raw = metadata.game_name or metadata.game_display_name
        fallback = f"App_{metadata.app_id}" if metadata.app_id else "Unknown Game"
        name = sanitize_folder_name(raw, fallback=fallback)
        # Never keep a bare numeric game folder if we can help it
        if name.isdigit():
            name = sanitize_folder_name(
                f"App_{metadata.app_id or name}",
                fallback=f"App_{metadata.app_id or name}",
            )
        return name

    def mod_folder_name(self, metadata: ModMetadata) -> str:
        """
        Sanitized Mod folder name from a real title when available.

        Never persists ``Unknown Mod …`` / ``Unknown_Mod_*`` as a library
        folder name. Missing titles use ``Mod_<id>``.
        """
        from core.models import (
            is_placeholder_library_folder_name,
            is_unknown_mod_title,
            library_mod_folder_fallback,
        )

        mid = str(
            metadata.entity_internal_id() or metadata.published_file_id or ""
        ).strip()
        clean_fallback = library_mod_folder_fallback(mid)

        raw = ""
        title = (metadata.title or "").strip()
        if title and not title.isdigit() and not is_unknown_mod_title(
            title, published_file_id=mid
        ):
            raw = title
        else:
            custom = (metadata.json_display_name or "").strip()
            if custom and not is_unknown_mod_title(custom, published_file_id=mid):
                raw = custom

        if not raw:
            return clean_fallback

        name = sanitize_folder_name(raw, fallback=clean_fallback)
        if (
            not name
            or name.isdigit()
            or (mid and name == mid)
            or is_placeholder_library_folder_name(name, published_file_id=mid)
            or is_unknown_mod_title(name, published_file_id=mid)
        ):
            return clean_fallback
        return name

    def allocate_destination(self, metadata: ModMetadata) -> Path:
        """
        Choose ``<target>/<Game>/<ModTitle>/`` (unique). Does not create it yet.
        """
        self.ensure_target_root()
        game_dir = self.target_root / self.game_folder_name(metadata)
        game_dir.mkdir(parents=True, exist_ok=True)

        safe_mod = self.mod_folder_name(metadata)
        reused = self._registered_folder(game_dir, safe_mod, metadata)
        if reused is not None:
            return reused
        return unique_destination(
            game_dir,
            safe_mod,
            published_file_id=metadata.published_file_id,
        )

    @staticmethod
    def _registered_folder(game_dir: Path, folder_name: str, metadata: ModMetadata) -> Path | None:
        """Reuse the folder that already belongs to this Mod.

        ``unique_destination`` otherwise creates ``Title_<workshop id>`` beside
        an existing ``Title`` folder for the same workshop item.
        """
        workshop = str(metadata.published_file_id or "").strip()
        internal = str(metadata.entity_internal_id() or "").strip()
        if not workshop and not internal:
            return None
        names = [folder_name]
        if workshop:
            names.append(f"{folder_name}_{workshop}")
        for name in names:
            folder = game_dir / name
            if folder.is_dir() and ModFileManager._folder_is_same_mod(folder, workshop, internal):
                return folder
        return None

    @staticmethod
    def _folder_is_same_mod(folder: Path, workshop: str, internal: str) -> bool:
        raw = read_info_metadata_dict(folder) or {}
        found_workshop = str(raw.get("published_file_id") or raw.get("workspace_id") or "").strip()
        found_internal = str(raw.get("internal_id") or "").strip()
        if workshop and found_workshop == workshop:
            return True
        return bool(internal and found_internal == internal)

    def migrate_numeric_mod_folders(self) -> list[tuple[Path, Path]]:
        """
        Rename legacy ``…/<Game>/<digits>/`` folders to real Mod titles.

        Uses ``.info/metadata.json`` title first, then SQLite snapshot. Returns
        list of ``(old_path, new_path)`` renames performed.
        """
        from core.db_manager import get_db

        renames: list[tuple[Path, Path]] = []
        db = get_db()

        for folder in list(self.list_managed_mods()):
            if not folder.name.isdigit():
                continue

            meta = self.load_metadata(folder)
            if meta is None:
                logger.info(
                    "Skip numeric folder rename (no .info identity): %s", folder
                )
                continue
            pk = _resolve_mod_pk_for_metadata(meta)
            if not pk:
                logger.info(
                    "Skip numeric folder rename (unresolved identity): %s", folder
                )
                continue

            title = (meta.title or "").strip()
            if not title or title.isdigit():
                try:
                    db_meta = db.get_mod(pk)
                except Exception as exc:  # noqa: BLE001
                    logger.warning(
                        "Numeric folder migration get_mod failed pk=%s folder=%s: %s",
                        pk,
                        folder,
                        exc,
                    )
                    continue
                if db_meta and db_meta.title.strip() and not db_meta.title.strip().isdigit():
                    title = db_meta.title.strip()
                    meta.title = title
                    if db_meta.app_id and not meta.app_id:
                        meta.app_id = db_meta.app_id

            if not title.strip() or title.strip().isdigit():
                logger.info(
                    "Skip numeric folder rename (no title): %s", folder
                )
                continue

            meta.title = title

            # Keep game folder; only rename the Mod leaf
            desired_name = self.mod_folder_name(meta)
            if desired_name == folder.name:
                continue

            target = unique_destination(
                folder.parent,
                desired_name,
                published_file_id=str(meta.published_file_id or ""),
            )
            # unique_destination skips existing paths — if it picked the
            # current numeric folder somehow, bail
            if target.resolve() == folder.resolve():
                continue

            try:
                folder.rename(target)
            except OSError as exc:
                logger.warning("Failed to rename %s -> %s: %s", folder, target, exc)
                continue

            meta.managed_path = str(target)
            try:
                self.save_metadata(meta, target)
            except OSError as exc:
                logger.warning("Renamed but failed to update metadata.json: %s", exc)

            logger.info("Renamed numeric mod folder: %s -> %s", folder.name, target.name)
            renames.append((folder, target))

        return renames

    def enrich_title_from_db(self, metadata: ModMetadata) -> ModMetadata:
        """Fill empty / numeric titles from the SQLite snapshot when possible."""
        title = (metadata.title or "").strip()
        if title and not title.isdigit():
            return metadata
        try:
            from core.db_manager import get_db

            pk = _resolve_mod_pk_for_metadata(metadata)
            if not pk:
                return metadata
            cached = get_db().get_mod(pk)
        except Exception:  # noqa: BLE001
            return metadata
        if cached and cached.title.strip() and not cached.title.strip().isdigit():
            metadata.title = cached.title.strip()
            if cached.description and not metadata.description:
                metadata.description = cached.description
            if cached.preview_url and not metadata.preview_url:
                metadata.preview_url = cached.preview_url
            if cached.app_id and not metadata.app_id:
                metadata.app_id = cached.app_id
        return metadata

    def copy_mod(
        self,
        metadata: ModMetadata,
        *,
        overwrite_existing: bool = False,
        destination: Path | None = None,
        ignore_files: list[Path] | tuple[Path, ...] | None = None,
        on_bytes: Callable[[int, int], None] | None = None,
    ) -> Path:
        """
        Copy the source Mod folder into the target library.

        *ignore_files* are excluded from the copy (e.g. cover images / ``.mhtml``
        that belong in ``.info`` only). Returns the managed destination path.
        Updates ``metadata.managed_path``.
        """
        if not metadata.source_path:
            raise ValueError(
                f"Mod {metadata.entity_internal_id() or metadata.published_file_id} has no source_path"
            )

        source = Path(metadata.source_path)
        if not source.is_dir():
            raise FileNotFoundError(f"Source Mod folder not found: {source}")

        dest = Path(destination) if destination else self.allocate_destination(metadata)

        if dest.exists():
            if not overwrite_existing:
                metadata.managed_path = str(dest)
                logger.info("Destination already exists, reusing: %s", dest)
                return dest
            remove_directory_tree(dest)

        dest.parent.mkdir(parents=True, exist_ok=True)
        ignore_resolved: set[Path] = set()
        for raw in ignore_files or ():
            try:
                ignore_resolved.add(Path(raw).resolve())
            except OSError:
                ignore_resolved.add(Path(raw))

        def _ignore(directory: str, names: list[str]) -> set[str]:
            if not ignore_resolved:
                return set()
            base = Path(directory)
            skipped: set[str] = set()
            for name in names:
                candidate = base / name
                try:
                    resolved = candidate.resolve()
                except OSError:
                    resolved = candidate
                if resolved in ignore_resolved:
                    skipped.add(name)
            return skipped

        ignore = _ignore if ignore_resolved else None
        if on_bytes is None:
            shutil.copytree(source, dest, ignore=ignore)
        else:
            total = 0
            for dirpath, _dirnames, filenames in os.walk(source):
                for filename in filenames:
                    try:
                        total += os.path.getsize(Path(dirpath) / filename)
                    except OSError:
                        continue
            copied = 0

            def _copy(src: str, dst: str, *, follow_symlinks: bool = True) -> str:
                nonlocal copied
                shutil.copy2(src, dst, follow_symlinks=follow_symlinks)
                try:
                    size = os.path.getsize(src)
                except OSError:
                    size = 0
                copied += int(size or 0)
                try:
                    on_bytes(copied, total)
                except Exception:
                    logger.debug("copy progress callback failed", exc_info=True)
                return dst

            shutil.copytree(source, dest, ignore=ignore, copy_function=_copy)
        metadata.managed_path = str(dest)
        logger.info(
            "Copied mod %s -> %s",
            metadata.published_file_id,
            dest,
        )
        return dest

    def ensure_info_dir(self, managed_path: Path) -> Path:
        info = self.info_dir_for_write(managed_path)
        info.mkdir(parents=True, exist_ok=True)
        return info

    def save_metadata(
        self,
        metadata: ModMetadata,
        managed_path: Path | None = None,
        *,
        sync_backup: bool = True,
        sync_reason: str = "edit",
    ) -> Path:
        """Write unified ``.info/metadata.json`` and optionally sync backup."""
        path = Path(managed_path or metadata.managed_path or "")
        if not path:
            raise ValueError("managed_path is required to save metadata")
        from services.mutation_context import assert_mutation_allowed

        assert_mutation_allowed(path)

        existing = read_info_metadata_dict(path) or {}
        info = self.ensure_info_dir(path)
        payload = _build_unified_payload(metadata)
        merged = dict(existing)
        for key, value in payload.items():
            if key == "file_roles":
                if value:
                    merged["file_roles"] = value
                continue
            if value in (None, "", {}, []):
                continue
            merged[key] = value
        written, wrote = _commit_unified_metadata(info, merged)
        if sync_backup and wrote:
            try:
                from services.metadata_backup import prove_backup_storage_key
                from services.metadata_backup_sync import sync_after_metadata_change
                from services.backup_identity import is_frozen_backup_uuid

                mid = prove_backup_storage_key(
                    metadata.entity_internal_id(),
                    managed_path=path,
                )
                if not is_frozen_backup_uuid(mid):
                    logger.warning(
                        "save_metadata backup skipped: entity unresolved path=%s",
                        path,
                    )
                else:
                    sync_after_metadata_change(mid, path, sync_reason)
            except Exception:  # noqa: BLE001
                pass
        return written

    def load_metadata(self, managed_path: Path) -> ModMetadata | None:
        data = read_info_metadata_dict(managed_path)
        if not data:
            return None
        meta = _metadata_from_dict(data, managed_path)
        _backfill_mod_runtime_paths(meta, managed_path)
        return meta

    def find_local_cover(self, managed_path: Path) -> Path | None:
        """
        Resolve an installed cover under ``.info/`` only.

        Does **not** scan Mod package images (icon / screenshot / texture).
        Looks for ``cover.*`` then legacy ``preview.*``.
        """
        root = Path(managed_path)
        info = self.info_dir(root)

        for basename in (COVER_BASENAME, LEGACY_COVER_BASENAME):
            for ext in (".jpg", ".jpeg", ".jfif", ".png", ".webp", ".gif"):
                candidate = info / f"{basename}{ext}"
                if candidate.is_file():
                    return candidate
        return None

    def list_games(self) -> list[str]:
        """Sorted game folder names under the library root (excludes legacy flat mods)."""
        if not self.target_root.is_dir():
            return []
        from services.importers.importer_base import is_invalid_game_name

        names: list[str] = []
        for p in self.target_root.iterdir():
            if not p.is_dir():
                continue
            if self._is_legacy_flat_mod(p):
                continue
            if is_invalid_game_name(p.name):
                continue
            names.append(p.name)
        return sorted(names, key=str.lower)

    def list_managed_mods(self, game_name: str | None = None) -> list[Path]:
        """
        List Mod folders using the two-level layout.

        If *game_name* is set, only that game's mods are returned.
        Also tolerates a legacy flat layout (mod folders directly under root).
        """
        if not self.target_root.is_dir():
            return []

        if game_name:
            game_dir = self.target_root / game_name
            if not game_dir.is_dir():
                return []
            return self._list_mod_dirs(game_dir)

        mods: list[Path] = []
        for entry in sorted(self.target_root.iterdir(), key=lambda p: p.name.lower()):
            if not entry.is_dir():
                continue
            if self._is_legacy_flat_mod(entry):
                mods.append(entry)
                continue
            mods.extend(self._list_mod_dirs(entry))
        return mods

    def index_by_internal_id(self) -> dict[str, Path]:
        """Build ``internal_id → managed folder`` from ``.info`` only (no DB bind).

        Does **not** call ``ensure_mod_identity`` — indexing is a resource map,
        not entity creation. Prefer :meth:`find_by_internal_id` / path cache for
        hot lookups.
        """
        if self._pub_index is not None:
            return self._pub_index
        from services.mod_identity import read_internal_id

        mapping: dict[str, Path] = {}
        for folder in self.list_managed_mods():
            raw = dict(read_info_metadata_dict(folder) or {})
            iid = read_internal_id(raw)
            if not iid:
                continue
            mapping[iid] = folder
        self._pub_index = mapping
        return mapping

    def clear_internal_id_index(self) -> None:
        """Drop cached folder index (call after Reconcile / bulk moves)."""
        self._pub_index = None

    def index_by_published_id(self) -> dict[str, Path]:
        """Deprecated alias of :meth:`index_by_internal_id`.

        Despite the name, this indexes by Frozen Entity ``internal_id`` via
        ``.info/internal_id`` — never by Steam ``published_file_id``. Prefer
        :meth:`index_by_internal_id`.
        """
        return self.index_by_internal_id()

    def find_by_internal_id(self, mod_id: str) -> Path | None:
        """Locate managed folder by ``.info/internal_id`` (same Entity.internal_id)."""
        needle = str(mod_id or "").strip()
        if not needle:
            return None
        try:
            from services.path_lifecycle import resolve_managed_folder

            resolved = resolve_managed_folder(
                needle,
                library_root=self.target_root,
                db=None,
            )
            if resolved.path is not None and resolved.path.is_dir():
                return resolved.path
        except Exception:  # noqa: BLE001
            pass
        return self.index_by_internal_id().get(needle)

    def find_by_published_id(self, published_file_id: str) -> Path | None:
        """Deprecated name — Internal ID lookup only (ignores Workshop axis).

        Parameter is ``mods.mod_id``, not Steam ``published_file_id``. Prefer
        :meth:`find_by_internal_id`.
        """
        return self.find_by_internal_id(str(published_file_id or "").strip())

    def game_name_for_path(self, managed_path: Path) -> str:
        """Infer game folder name from ``…/<game>/<mod>`` layout."""
        managed_path = Path(managed_path)
        try:
            relative = managed_path.resolve().relative_to(self.target_root)
        except ValueError:
            return managed_path.parent.name
        parts = relative.parts
        if len(parts) >= 2:
            return parts[0]
        meta = self.load_metadata(managed_path)
        if meta and meta.game_name:
            return meta.game_name
        return "Unknown Game"

    def _list_mod_dirs(self, game_dir: Path) -> list[Path]:
        import time

        from services.deploy_op_profile import record_op

        t0 = time.perf_counter()
        try:
            try:
                return sorted(
                    (p for p in game_dir.iterdir() if p.is_dir()),
                    key=lambda p: p.name.lower(),
                )
            except PermissionError:
                return []
        finally:
            record_op(
                "iterdir",
                (time.perf_counter() - t0) * 1000.0,
                path=str(game_dir),
            )

    @staticmethod
    def _is_legacy_flat_mod(path: Path) -> bool:
        """True when a library-root child is itself a mod (old flat layout)."""
        for info_name in (INFO_DIR_NAME, LEGACY_INFO_DIR_NAME):
            info = path / info_name
            if (info / METADATA_FILENAME).is_file():
                return True
            if (info / LEGACY_METADATA_FILENAME).is_file():
                return True
        return False


def read_info_metadata_dict(managed_path: str | Path) -> dict[str, Any] | None:
    """
    Read ``.info/metadata.json``; fall back to legacy ``mod.json``.

    Returns the parsed dict or ``None``. Uses the process-wide mtime cache.
    """
    from services.metadata_cache import load_metadata

    return load_metadata(managed_path)


def _remove_legacy_mod_json(info_dir: Path) -> None:
    legacy = info_dir / LEGACY_METADATA_FILENAME
    if legacy.is_file():
        try:
            os.remove(legacy)
        except OSError as exc:
            logger.warning("Failed to remove legacy mod.json %s: %s", legacy, exc)


_UNREADABLE_METADATA = object()


def _canonical_metadata_json(payload: Mapping[str, Any]) -> str:
    """Stable JSON for semantic equality (not the on-disk indent-2 serializer)."""
    return json.dumps(
        payload, ensure_ascii=False, sort_keys=True, separators=(",", ":")
    )


def _read_existing_metadata_object(meta_file: Path) -> Any:
    """Parsed metadata dict, ``None`` if missing, or unreadable sentinel."""
    if not meta_file.is_file():
        return None
    try:
        parsed = json.loads(meta_file.read_text(encoding="utf-8"))
    except (OSError, UnicodeError, json.JSONDecodeError, ValueError):
        return _UNREADABLE_METADATA
    if not isinstance(parsed, dict):
        return _UNREADABLE_METADATA
    return parsed


def _commit_unified_metadata(
    info_dir: Path, payload: Mapping[str, Any]
) -> tuple[Path, bool]:
    """Write ``metadata.json`` only when semantic content would change.

    Returns ``(path, wrote)``. Missing or unreadable files always write
    (create / recover). Identical normalized JSON does not touch mtime.
    """
    info_dir.mkdir(parents=True, exist_ok=True)
    meta_file = info_dir / METADATA_FILENAME
    # Canonical filesystem Entity proof: ``.info/internal_id`` == Entity.internal_id.
    # Temporary legacy ``entity_key`` is migrated in and stripped — never written.
    from services.mod_identity import normalize_info_identity_payload

    normalized, _changed = normalize_info_identity_payload(dict(payload))
    existing = _read_existing_metadata_object(meta_file)
    if existing is not None and existing is not _UNREADABLE_METADATA:
        existing_norm, existing_changed = normalize_info_identity_payload(existing)
        if (
            not existing_changed
            and _canonical_metadata_json(existing_norm)
            == _canonical_metadata_json(normalized)
        ):
            _remove_legacy_mod_json(info_dir)
            return meta_file, False

    meta_file.write_text(
        json.dumps(normalized, ensure_ascii=False, indent=2),
        encoding="utf-8",
    )
    _remove_legacy_mod_json(info_dir)
    try:
        from services.metadata_cache import invalidate_metadata

        invalidate_metadata(info_dir.parent)
    except Exception:  # noqa: BLE001
        pass
    return meta_file, True


def _write_unified_metadata(info_dir: Path, payload: Mapping[str, Any]) -> Path:
    path, _wrote = _commit_unified_metadata(info_dir, payload)
    return path


def _backfill_mod_runtime_paths(metadata: ModMetadata, managed_path: Path) -> None:
    """Restore filesystem paths that are never authoritative in ``metadata.json``."""
    path_str = str(Path(managed_path).expanduser().resolve())
    metadata.managed_path = path_str
    metadata.local_path = path_str


def _read_metadata_url(data: Mapping[str, Any]) -> str:
    return str(
        data.get("url")
        or data.get("source_url")
        or data.get("website")
        or ""
    ).strip()


def _read_metadata_offline_page(data: Mapping[str, Any]) -> str:
    return str(
        data.get("offline_page_path")
        or data.get("offline_page")
        or ""
    ).strip()


def _build_unified_payload(metadata: ModMetadata) -> dict[str, Any]:
    """Merge ModMetadata with optional DB snapshot fields for portable sidecar."""
    payload: dict[str, Any] = dict(metadata.to_dict())
    url = str(getattr(metadata, "url", "") or "").strip()
    offline = _read_metadata_offline_page(payload) or str(
        metadata.offline_page_path or ""
    ).strip()
    if url:
        payload["url"] = url
    if offline:
        payload["offline_page_path"] = offline
        payload["offline_page"] = offline
    mid = _resolve_mod_pk_for_metadata(metadata)
    if mid:
        try:
            from core.db_manager import get_db
            from services.info_sidecar import build_sidecar_from_db

            sidecar = build_sidecar_from_db(
                mid,
                metadata.managed_path,
                db=get_db(),
            )
            extra = sidecar.to_dict()
            for key, value in extra.items():
                if key == "file_roles":
                    if value:
                        payload["file_roles"] = value
                    continue
                if key in ("url", "offline_page_path", "offline_page"):
                    continue
                # Never clobber an in-memory cover_path with a stale DB/sidecar
                # fallback. apply_cover_to_mod saves metadata BEFORE the DB row
                # is updated; the sidecar snapshot still holds the previous
                # (often absolute, other-tree) cover_path.
                if key == "cover_path":
                    if str(payload.get("cover_path") or "").strip():
                        continue
                    from services.metadata_ownership import cover_reference_is_foreign

                    if cover_reference_is_foreign(
                        metadata.managed_path, str(value or "")
                    ):
                        continue
                if value not in (None, "", {}, []):
                    payload[key] = value
            if sidecar.url and not url:
                payload["url"] = sidecar.url
            sidecar_offline = str(sidecar.offline_page_path or "").strip()
            if sidecar_offline and not offline:
                payload["offline_page_path"] = sidecar_offline
                payload["offline_page"] = sidecar_offline
            if sidecar.display_name and not str(payload.get("title") or "").strip():
                payload["title"] = sidecar.display_name
            if sidecar.description and not str(payload.get("description") or "").strip():
                payload["description"] = sidecar.description
        except Exception:  # noqa: BLE001
            pass
    return payload


def persist_unified_metadata_dict(
    managed_path: str | Path,
    payload: Mapping[str, Any],
    *,
    sync_backup: bool = True,
    sync_reason: str = "edit",
) -> Path:
    """Write ``metadata.json`` at *managed_path* and optionally sync backup."""
    root = Path(managed_path)
    info = root / INFO_DIR_NAME
    written, wrote = _commit_unified_metadata(info, payload)
    if sync_backup and wrote:
        try:
            from services.metadata_backup import prove_backup_storage_key
            from services.metadata_backup_sync import sync_after_metadata_change
            from services.metadata_owner_guard import resolve_owner_mod_id_from_info
            from services.backup_identity import is_frozen_backup_uuid

            mid = prove_backup_storage_key(
                resolve_owner_mod_id_from_info(dict(payload)),
                managed_path=root,
                info=dict(payload),
            )
            if not is_frozen_backup_uuid(mid):
                logger.warning(
                    "persist_unified_metadata_dict backup skipped: "
                    "entity unresolved path=%s",
                    root,
                )
            else:
                sync_after_metadata_change(mid, root, sync_reason)
        except Exception:  # noqa: BLE001
            pass
    return written


def _metadata_from_dict(data: dict, managed_path: Path) -> ModMetadata:
    from core.mod_platform import parse_metadata_platform
    from services.mod_identity import read_internal_id

    path_str = str(Path(managed_path).expanduser().resolve())
    title = str(data.get("title") or "")
    display_name = str(data.get("display_name") or "").strip()
    if not title.strip():
        title = display_name
    description = str(
        data.get("description") or data.get("custom_description") or ""
    )
    offline = _read_metadata_offline_page(data)
    meta = ModMetadata(
        published_file_id=str(data.get("published_file_id", "")),
        title=title,
        description=description,
        preview_url=str(data.get("preview_url") or ""),
        file_size=int(data.get("file_size") or 0),
        time_created=int(data.get("time_created") or 0),
        time_updated=int(data.get("time_updated") or 0),
        creator_steam_id=str(data.get("creator_steam_id") or ""),
        app_id=int(data.get("app_id") or 0),
        game_name=str(data.get("game_name") or ""),
        tags=list(data.get("tags") or []),
        source_path=data.get("source_path"),
        managed_path=path_str,
        local_path=path_str,
        url=_read_metadata_url(data),
        cover_path=data.get("cover_path"),
        offline_page_path=offline or None,
        fetch_error=data.get("fetch_error"),
        custom_notes=str(data.get("custom_notes") or ""),
        author=str(data.get("author") or "").strip(),
        source_type=parse_metadata_platform(data),
        json_display_name=display_name,
        # Disk proof: ``.info/internal_id`` == Entity.internal_id (not a third Mod ID).
        internal_id=read_internal_id(data),
    )
    return meta
