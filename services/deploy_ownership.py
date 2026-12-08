"""Unified cross-Mod target file ownership ledger and undeploy resolution.

Maintains an ordered ownership stack per normalized target path:
    original (absent or fixed-length backup) -> layer_0 -> ... -> layer_top

- Last successful deploy owns the live file (``layers[-1]``).
- Removing an intermediate/lower layer never deletes or overwrites the active
  top layer, and safely transfers any ``original`` backup using fixed-length
  content-addressed filenames (never growing filenames across layers).
- Removing the top layer restores the immediate predecessor's validated
  payload (if still deployed) or the ``original`` game file (if stack empties).
- External modifications to the active file are detected via SHA-256 and
  refused rather than silently overwritten or deleted.
- Legacy deployments without ledger entries are handled safely without forcing
  users to undeploy/redeploy existing production mods.
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import shutil
import threading
import time
import uuid
from contextlib import contextmanager
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any, Iterable, Iterator, Mapping

if os.name == "nt":
    import msvcrt
else:  # pragma: no cover
    import fcntl

from core.paths import data_dir
from services.backup_manager import BackupIntegrityError, BackupManager, BackupRestoreError
from services.deploy_rules.manifest import (
    DeployManifest,
    ManifestBackupInfo,
    ManifestFileEntry,
    load_manifest,
    manifest_path_for,
    save_manifest,
)

logger = logging.getLogger(__name__)

LEDGER_FILENAME = "deploy_ownership_ledger.json"
LEDGER_LOCK_FILENAME = ".deploy_ownership_ledger.lock"
_LEDGER_LOCK = threading.RLock()
_ACTIVE_TARGETS_GUARD = threading.Lock()
_ACTIVE_TARGET_KEYS: set[str] = set()


class OwnershipConflictError(RuntimeError):
    """Raised when external modification or ambiguous ownership prevents safe mutation."""


def _lock_file_blocking(fh: Any) -> None:
    if os.name == "nt":
        fh.seek(0)
        if fh.tell() == 0:
            fh.write(b"\x00")
            fh.flush()
        fh.seek(0)
        deadline = time.monotonic() + 15.0
        while True:
            try:
                msvcrt.locking(fh.fileno(), msvcrt.LK_NBLCK, 1)
                return
            except OSError:
                if time.monotonic() >= deadline:
                    raise TimeoutError("获取所有权账本跨进程锁超时")
                time.sleep(0.01)
    else:  # pragma: no cover
        fcntl.flock(fh.fileno(), fcntl.LOCK_EX)


def _unlock_file(fh: Any) -> None:
    if os.name == "nt":
        try:
            fh.seek(0)
            msvcrt.locking(fh.fileno(), msvcrt.LK_UNLCK, 1)
        except OSError:
            pass
    else:  # pragma: no cover
        try:
            fcntl.flock(fh.fileno(), fcntl.LOCK_UN)
        except OSError:
            pass


@contextmanager
def _ledger_exclusive_lock() -> Iterator[None]:
    """Thread + cross-process exclusive lock for ledger read-modify-write."""
    with _LEDGER_LOCK:
        lock_path = data_dir() / LEDGER_LOCK_FILENAME
        lock_path.parent.mkdir(parents=True, exist_ok=True)
        with lock_path.open("a+b") as fh:
            _lock_file_blocking(fh)
            try:
                yield
            finally:
                _unlock_file(fh)


@contextmanager
def acquire_target_paths_lock(targets: Iterable[str | Path]) -> Iterator[None]:
    """Reject concurrent in-process or cross-process deploy/undeploy on overlapping targets."""
    keys = sorted({_norm(t) for t in targets if str(t).strip()})
    if not keys:
        yield
        return
    with _ACTIVE_TARGETS_GUARD:
        overlap = [k for k in keys if k in _ACTIVE_TARGET_KEYS]
        if overlap:
            raise RuntimeError(
                f"目标文件正在被其他部署/撤出任务修改，请等待完成后再试：{overlap[0]}"
            )
        _ACTIVE_TARGET_KEYS.update(keys)

    lock_dir = data_dir() / ".target_locks"
    lock_dir.mkdir(parents=True, exist_ok=True)
    handles: list[Any] = []
    try:
        for key in keys:
            digest = hashlib.sha256(key.encode("utf-8")).hexdigest()[:24]
            lpath = lock_dir / f"{digest}.lock"
            fh = lpath.open("a+b")
            try:
                if os.name == "nt":
                    fh.seek(0)
                    fh.write(b"\x00")
                    fh.flush()
                    fh.seek(0)
                    msvcrt.locking(fh.fileno(), msvcrt.LK_NBLCK, 1)
                else:  # pragma: no cover
                    fcntl.flock(fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            except OSError as exc:
                fh.close()
                raise RuntimeError(
                    f"目标文件正在被另一进程修改，请等待完成后再试：{key}"
                ) from exc
            handles.append(fh)
        yield
    finally:
        for fh in reversed(handles):
            _unlock_file(fh)
            try:
                fh.close()
            except OSError:
                pass
        with _ACTIVE_TARGETS_GUARD:
            for key in keys:
                _ACTIVE_TARGET_KEYS.discard(key)


def _norm(target: str | Path) -> str:
    from services.deploy_op_profile import cached_resolve

    resolved = cached_resolve(target)
    if os.name == "nt":
        return os.path.normcase(resolved)
    return resolved


def _file_sha256(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fh:
        while True:
            chunk = fh.read(1024 * 1024)
            if not chunk:
                break
            h.update(chunk)
    return h.hexdigest()


def ledger_path() -> Path:
    return data_dir() / LEDGER_FILENAME


def _load_ledger_unlocked() -> dict[str, Any]:
    path = ledger_path()
    if not path.is_file():
        return {"version": 1, "targets": {}}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise BackupIntegrityError(f"ownership ledger corrupted: {path}: {exc}") from exc
    if not isinstance(data, dict) or not isinstance(data.get("targets"), dict):
        raise BackupIntegrityError(f"ownership ledger malformed: {path}")
    return data


def _save_ledger_unlocked(data: Mapping[str, Any]) -> Path:
    path = ledger_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    text = json.dumps(dict(data), ensure_ascii=False, indent=2)
    tmp_path = path.with_name(f".{path.name}.{os.getpid()}.{uuid.uuid4().hex[:8]}.tmp")
    try:
        with tmp_path.open("w", encoding="utf-8") as fh:
            fh.write(text)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp_path, path)
    except Exception:
        try:
            if tmp_path.exists():
                tmp_path.unlink()
        except OSError:
            pass
        raise
    return path


def load_ledger() -> dict[str, Any]:
    with _ledger_exclusive_lock():
        return _load_ledger_unlocked()


def capture_ownership_snapshots(targets: Iterable[str | Path]) -> dict[str, Any]:
    """Snapshot current ledger entries for *targets* before a deploy transaction."""
    with _ledger_exclusive_lock():
        data = _load_ledger_unlocked()
        table = data.get("targets") or {}
        snaps: dict[str, Any] = {}
        for raw in targets:
            key = _norm(raw)
            if not key or key in snaps:
                continue
            existing = table.get(key)
            snaps[key] = json.loads(json.dumps(existing)) if existing is not None else None
        return snaps


def restore_ownership_snapshots(snapshots: Mapping[str, Any]) -> None:
    """Restore ledger entries back to *snapshots* during deploy rollback."""
    if not snapshots:
        return
    with _ledger_exclusive_lock():
        data = _load_ledger_unlocked()
        table = data.setdefault("targets", {})
        for key, prev in snapshots.items():
            if prev is None:
                table.pop(key, None)
            else:
                table[key] = json.loads(json.dumps(prev))
        _save_ledger_unlocked(data)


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


def _discover_legacy_owners(
    *,
    library_root: Path,
    exclude_internal_id: str,
    target_keys: set[str],
) -> dict[str, list[tuple[tuple[str, int, int], Path, DeployManifest, ManifestFileEntry]]]:
    from services.file_ops import ModFileManager

    found: dict[str, list[tuple[tuple[str, int, int], Path, DeployManifest, ManifestFileEntry]]] = {}
    if not target_keys or not Path(library_root).is_dir():
        return found
    try:
        folders = ModFileManager(library_root).list_managed_mods()
    except OSError:
        return found
    for folder in folders:
        man = load_manifest(folder)
        if man is None or not man.files:
            continue
        iid = str(man.internal_id or "").strip()
        if exclude_internal_id and iid == exclude_internal_id:
            continue
        stamp = _stamp(man, folder)
        for entry in man.files:
            if not str(entry.target or "").strip():
                continue
            key = _norm(entry.target)
            if key in target_keys:
                found.setdefault(key, []).append((stamp, Path(folder), man, entry))
    for owners in found.values():
        owners.sort(key=lambda item: item[0])
    return found


def prepare_deploy_ownership(
    *,
    library_root: Path,
    internal_id: str,
    mod_pk: str,
    managed: Path,
    app_id: int,
    targets: Iterable[str | Path],
    prep: Any,
) -> dict[str, Any]:
    """Prepare ownership snapshots and preserve predecessor payloads before overwrite.

    Returns a dict of ``predecessor_backups`` keyed by normalized target path so
    ``commit_deploy_ownership`` can record them cleanly.
    """
    target_list = [Path(t) for t in targets if str(t).strip()]
    target_keys = {_norm(t) for t in target_list}
    snapshots = capture_ownership_snapshots(target_list)
    if getattr(prep, "journal", None) is not None:
        prep.journal.ownership_snapshots = snapshots

    predecessor_meta: dict[str, dict[str, Any]] = {}
    with _ledger_exclusive_lock():
        data = _load_ledger_unlocked()
        table = data.setdefault("targets", {})
        missing_from_ledger = {k for k in target_keys if k not in table}
        legacy_by_target = (
            _discover_legacy_owners(
                library_root=library_root,
                exclude_internal_id=internal_id,
                target_keys=missing_from_ledger,
            )
            if missing_from_ledger
            else {}
        )

        for target in target_list:
            key = _norm(target)
            rec = table.get(key)
            # Progressive adoption of legacy deployed mods into the ledger
            if rec is None and key in legacy_by_target and target.is_file():
                owners = legacy_by_target[key]
                if len(owners) >= 2:
                    # Refuse to guess if two legacy deployments share identical deploy_time & mtime_ns
                    stamps = [(st[0][0], st[0][1]) for st in owners]
                    if len(set(stamps)) < len(stamps):
                        raise OwnershipConflictError(
                            f"目标文件 {target} 存在多个历史部署且无法确定覆盖顺序，需要人工处理"
                        )
                layers: list[dict[str, Any]] = []
                original_info: dict[str, Any] = {"exists": False}
                first_stamp, first_folder, first_man, first_entry = owners[0]
                if first_entry.backup is not None:
                    first_mgr = BackupManager(
                        first_folder,
                        internal_id=str(first_man.internal_id or ""),
                        mod_pk=str(first_man.mod_id or ""),
                    )
                    orig_src = first_mgr.verify_backup_hash(first_entry.backup)
                    orig_fixed = first_mgr.store_fixed_backup(
                        orig_src, expected_hash=first_entry.backup.hash, tag="original"
                    )
                    original_info = {
                        "exists": True,
                        "hash": orig_fixed.hash,
                        "backup_owner_id": str(first_man.internal_id or ""),
                        "backup_owner_pk": str(first_man.mod_id or ""),
                        "backup_owner_managed": str(first_folder),
                        "backup_rel_path": orig_fixed.path,
                    }
                for idx, (_st, l_folder, l_man, l_entry) in enumerate(owners):
                    l_iid = str(l_man.internal_id or "").strip()
                    l_pk = str(l_man.mod_id or "").strip()
                    l_hash = str(getattr(l_entry, "source_hash", "") or "").strip()
                    l_bak_path = ""
                    if idx == len(owners) - 1 and target.is_file():
                        # Top legacy owner's current live file becomes its layer backup
                        l_mgr = BackupManager(l_folder, internal_id=l_iid, mod_pk=l_pk)
                        cur_hash = _file_sha256(target)
                        if l_hash and cur_hash != l_hash:
                            raise OwnershipConflictError(
                                f"目标文件 {target} 已被外部修改，拒绝被新 Mod 静默覆盖"
                            )
                        l_hash = cur_hash
                        saved = l_mgr.store_fixed_backup(target, expected_hash=cur_hash, tag="layer")
                        l_bak_path = saved.path
                    elif l_entry.source and Path(l_entry.source).is_file():
                        l_mgr = BackupManager(l_folder, internal_id=l_iid, mod_pk=l_pk)
                        saved = l_mgr.store_fixed_backup(Path(l_entry.source), tag="layer")
                        l_hash = saved.hash
                        l_bak_path = saved.path
                    layers.append(
                        {
                            "internal_id": l_iid,
                            "mod_pk": l_pk,
                            "managed_path": str(l_folder),
                            "content_hash": l_hash,
                            "payload_backup_path": l_bak_path,
                            "deploy_time": str(l_man.deploy_time or ""),
                        }
                    )
                rec = {"app_id": int(app_id), "original": original_info, "layers": layers}
                table[key] = rec
                _save_ledger_unlocked(data)
                if getattr(prep, "journal", None) is not None:
                    # Update snapshot only if it didn't exist before? No: keep None in
                    # snapshot so rollback removes the adopted record if deploy fails.
                    pass

            if rec is not None and rec.get("layers"):
                layers = rec["layers"]
                top = layers[-1]
                top_iid = str(top.get("internal_id") or "")
                if top_iid and top_iid != internal_id and target.is_file():
                    # Top belongs to another deployed Mod (predecessor).
                    # Never treat predecessor's payload as ORIGINAL game backup!
                    prep.by_target[key] = None
                    p_mgr = BackupManager(
                        Path(top.get("managed_path") or managed),
                        internal_id=top_iid,
                        mod_pk=str(top.get("mod_pk") or ""),
                    )
                    cur_hash = _file_sha256(target)
                    expected_top_hash = str(top.get("content_hash") or "").strip()
                    if expected_top_hash and cur_hash != expected_top_hash:
                        raise OwnershipConflictError(
                            f"目标文件 {target} 已被外部修改（与当前部署 Mod 内容不符），拒绝覆盖"
                        )
                    saved_layer = p_mgr.store_fixed_backup(
                        target, expected_hash=cur_hash, tag="layer"
                    )
                    predecessor_meta[key] = {
                        "internal_id": top_iid,
                        "content_hash": saved_layer.hash,
                        "payload_backup_path": saved_layer.path,
                    }
                    # Also ensure transaction journal rolls back to predecessor's payload
                    if getattr(prep, "journal", None) is not None:
                        abs_bak = p_mgr.resolve_backup_file(saved_layer)
                        prep.journal.ensure_record(
                            target,
                            existed_before=True,
                            pre_hash=saved_layer.hash,
                            rollback_backup_path=str(abs_bak),
                            rollback_backup_hash=saved_layer.hash,
                        )
                elif top_iid == internal_id:
                    # Redeploy of current top owner: original belongs to ledger, not by_target overwrite
                    orig = rec.get("original") or {}
                    if orig.get("exists") and orig.get("backup_rel_path"):
                        prep.by_target[key] = ManifestBackupInfo(
                            path=str(orig["backup_rel_path"]),
                            hash=str(orig.get("hash") or ""),
                            created_at="",
                        )
                    else:
                        prep.by_target[key] = None

    return predecessor_meta


def commit_deploy_ownership(
    *,
    internal_id: str,
    mod_pk: str,
    managed: Path,
    app_id: int,
    manifest: DeployManifest,
    prep: Any,
    predecessor_meta: Mapping[str, Mapping[str, Any]] | None = None,
) -> None:
    """Atomically commit this Mod as the top owner of every target in *manifest*."""
    pred_map = predecessor_meta or {}
    with _ledger_exclusive_lock():
        data = _load_ledger_unlocked()
        table = data.setdefault("targets", {})
        for entry in manifest.files:
            raw_target = str(entry.target or "").strip()
            if not raw_target:
                continue
            key = _norm(raw_target)
            tpath = Path(raw_target)
            content_hash = str(getattr(entry, "source_hash", "") or "").strip()
            if not content_hash and tpath.is_file():
                content_hash = _file_sha256(tpath)

            rec = table.get(key)
            if rec is None:
                original_info: dict[str, Any] = {"exists": False}
                if entry.backup is not None:
                    original_info = {
                        "exists": True,
                        "hash": str(entry.backup.hash or ""),
                        "backup_owner_id": internal_id,
                        "backup_owner_pk": str(mod_pk),
                        "backup_owner_managed": str(managed),
                        "backup_rel_path": str(entry.backup.path or ""),
                    }
                rec = {"app_id": int(app_id), "original": original_info, "layers": []}
                table[key] = rec

            layers: list[dict[str, Any]] = list(rec.get("layers") or [])
            # Apply any predecessor payload backup captured during prepare
            if key in pred_map and layers:
                pm = pred_map[key]
                for layer in reversed(layers):
                    if str(layer.get("internal_id") or "") == str(pm.get("internal_id") or ""):
                        layer["content_hash"] = str(pm.get("content_hash") or layer.get("content_hash") or "")
                        layer["payload_backup_path"] = str(pm.get("payload_backup_path") or "")
                        break

            # Remove prior entry for self (redeploy moves/updates self to top)
            layers = [l for l in layers if str(l.get("internal_id") or "") != internal_id]
            layers.append(
                {
                    "internal_id": internal_id,
                    "mod_pk": str(mod_pk),
                    "managed_path": str(managed),
                    "content_hash": content_hash,
                    "payload_backup_path": "",
                    "deploy_time": str(manifest.deploy_time or ""),
                }
            )
            rec["layers"] = layers
            rec["app_id"] = int(app_id)
        _save_ledger_unlocked(data)


def _transfer_original_backup(
    *,
    original: dict[str, Any],
    next_layer: Mapping[str, Any],
) -> None:
    """Copy original backup into *next_layer*'s store using fixed-length naming."""
    if not original.get("exists"):
        return
    old_owner_id = str(original.get("backup_owner_id") or "")
    old_owner_pk = str(original.get("backup_owner_pk") or "")
    old_managed = Path(str(original.get("backup_owner_managed") or "."))
    rel_path = str(original.get("backup_rel_path") or "").strip()
    expected_hash = str(original.get("hash") or "").strip()
    if not rel_path:
        raise BackupIntegrityError("original backup path missing during ownership transfer")

    old_mgr = BackupManager(old_managed, internal_id=old_owner_id, mod_pk=old_owner_pk)
    src = old_mgr.verify_backup_hash(
        ManifestBackupInfo(path=rel_path, hash=expected_hash, created_at="")
    )
    new_id = str(next_layer.get("internal_id") or "")
    new_pk = str(next_layer.get("mod_pk") or "")
    new_managed = Path(str(next_layer.get("managed_path") or "."))
    new_mgr = BackupManager(new_managed, internal_id=new_id, mod_pk=new_pk)
    transferred = new_mgr.store_fixed_backup(src, expected_hash=expected_hash, tag="original")
    original["backup_owner_id"] = new_id
    original["backup_owner_pk"] = new_pk
    original["backup_owner_managed"] = str(new_managed)
    original["backup_rel_path"] = transferred.path


@dataclass
class UndeployOwnershipPlan:
    manifest_for_fs: DeployManifest
    next_ledger_data: dict[str, Any]
    restore_predecessors: list[tuple[Path, Path, str]]
    prior_ledger_snapshot: dict[str, Any]


def _assert_no_ambiguous_missing_ledger_owners(
    *,
    library_root: Path,
    manifest: DeployManifest,
    managed: Path,
    legacy_entries: list[ManifestFileEntry],
) -> None:
    """Fail closed when ledger entry is absent and another earlier/equal manifest claims the target."""
    from services.file_ops import ModFileManager

    wanted = {
        _norm(str(entry.target or "")): str(entry.target or "")
        for entry in legacy_entries
        if str(entry.target or "").strip()
    }
    if not wanted:
        return
    our_iid = str(manifest.internal_id or "").strip()
    our_pk = str(manifest.mod_id or "").strip()
    our_stamp = _stamp(manifest, managed)
    try:
        our_folder = Path(managed).resolve()
    except OSError:
        our_folder = Path(managed)

    for folder in ModFileManager(library_root).list_managed_mods():
        try:
            if Path(folder).resolve() == our_folder:
                continue
        except OSError:
            if Path(folder) == our_folder:
                continue
        other = load_manifest(folder)
        if other is None or not other.files:
            continue
        other_iid = str(other.internal_id or "").strip()
        other_pk = str(other.mod_id or "").strip()
        if (our_iid and other_iid == our_iid) or (our_pk and other_pk == our_pk):
            continue
        other_stamp = _stamp(other, folder)
        if other_stamp > our_stamp:
            continue
        for other_entry in other.files:
            key = _norm(str(other_entry.target or ""))
            if key in wanted:
                raise BackupIntegrityError(
                    f"取消部署中止：目标文件 {wanted[key]} 缺少所有权账本记录且存在其他已部署 Mod ({other_iid or other_pk}) 声明同一路径，拒绝猜测恢复顺序"
                )


def plan_undeploy_ownership(
    *,
    library_root: Path,
    manifest: DeployManifest,
    managed: Path,
) -> UndeployOwnershipPlan:
    """Validate external edits & recovery sources without mutating disk or ledger yet."""
    our_iid = str(manifest.internal_id or "").strip()
    our_pk = str(manifest.mod_id or "").strip()

    with _ledger_exclusive_lock():
        data = _load_ledger_unlocked()
        table = data.setdefault("targets", {})
        ledger_snapshot = json.loads(json.dumps(data))

        kept_entries: list[ManifestFileEntry] = []
        restore_predecessors: list[tuple[Path, Path, str]] = []
        legacy_entries: list[ManifestFileEntry] = []

        for entry in manifest.files:
            raw_target = str(entry.target or "").strip()
            if not raw_target:
                kept_entries.append(entry)
                continue
            key = _norm(raw_target)
            tpath = Path(raw_target)
            rec = table.get(key)

            if rec is None:
                legacy_entries.append(entry)
                continue

            layers: list[dict[str, Any]] = list(rec.get("layers") or [])
            our_idx = next(
                (i for i, l in enumerate(layers) if str(l.get("internal_id") or "") == our_iid),
                -1,
            )
            if our_idx == -1:
                continue

            is_top = our_idx == len(layers) - 1
            our_layer = layers[our_idx]

            if is_top and tpath.is_file():
                expected_live = str(
                    our_layer.get("content_hash") or getattr(entry, "source_hash", "") or ""
                ).strip()
                if expected_live:
                    actual_live = _file_sha256(tpath)
                    if actual_live != expected_live:
                        raise OwnershipConflictError(
                            f"取消部署中止：目标文件 {tpath} 已被外部修改（内容校验不匹配），拒绝覆盖或删除"
                        )

            remaining = [l for i, l in enumerate(layers) if i != our_idx]
            original = rec.get("original") or {"exists": False}

            if not is_top:
                if original.get("exists") and str(original.get("backup_owner_id") or "") == our_iid and remaining:
                    _transfer_original_backup(original=original, next_layer=remaining[0])
                rec["layers"] = remaining
                continue

            if remaining:
                prev = remaining[-1]
                prev_iid = str(prev.get("internal_id") or "")
                prev_pk = str(prev.get("mod_pk") or "")
                prev_managed = Path(str(prev.get("managed_path") or "."))
                prev_hash = str(prev.get("content_hash") or "").strip()
                prev_bak_rel = str(prev.get("payload_backup_path") or "").strip()
                if not prev_bak_rel:
                    raise BackupIntegrityError(
                        f"取消部署中止：前任 Mod ({prev_iid}) 缺少可验证的恢复备份 ({tpath})"
                    )
                prev_mgr = BackupManager(prev_managed, internal_id=prev_iid, mod_pk=prev_pk)
                prev_src = prev_mgr.verify_backup_hash(
                    ManifestBackupInfo(path=prev_bak_rel, hash=prev_hash, created_at="")
                )
                if original.get("exists") and str(original.get("backup_owner_id") or "") == our_iid:
                    _transfer_original_backup(original=original, next_layer=remaining[0])
                rec["layers"] = remaining
                restore_predecessors.append((prev_src, tpath, prev_hash))
                continue

            if original.get("exists"):
                orig_hash = str(original.get("hash") or "").strip()
                orig_rel = str(original.get("backup_rel_path") or "").strip()
                orig_owner_id = str(original.get("backup_owner_id") or "")
                if orig_owner_id != our_iid and orig_rel:
                    _transfer_original_backup(
                        original=original,
                        next_layer={
                            "internal_id": our_iid,
                            "mod_pk": our_pk,
                            "managed_path": str(managed),
                        },
                    )
                    orig_rel = str(original.get("backup_rel_path") or "")
                orig_info = ManifestBackupInfo(path=orig_rel, hash=orig_hash, created_at="")
                our_mgr = BackupManager(managed, internal_id=our_iid, mod_pk=our_pk)
                our_mgr.verify_backup_hash(orig_info)
                kept_entries.append(replace(entry, backup=orig_info))
            else:
                kept_entries.append(replace(entry, backup=None))
            table.pop(key, None)

        if legacy_entries:
            _assert_no_ambiguous_missing_ledger_owners(
                library_root=library_root,
                manifest=manifest,
                managed=managed,
                legacy_entries=legacy_entries,
            )
            legacy_manifest = replace(manifest, files=legacy_entries)
            filtered_legacy = release_superseded_deploy_files(
                library_root=library_root,
                manifest=legacy_manifest,
                managed=managed,
                strict=True,
            )
            kept_entries.extend(filtered_legacy.files)

        return UndeployOwnershipPlan(
            manifest_for_fs=replace(manifest, files=kept_entries),
            next_ledger_data=data,
            restore_predecessors=restore_predecessors,
            prior_ledger_snapshot=ledger_snapshot,
        )


def apply_undeploy_ownership(plan: UndeployOwnershipPlan) -> None:
    """Restore predecessor payloads and persist the updated ownership ledger."""
    with _ledger_exclusive_lock():
        for src, dst, expected_hash in plan.restore_predecessors:
            dst.parent.mkdir(parents=True, exist_ok=True)
            if dst.is_file() or (dst.exists() and not dst.is_dir()):
                dst.unlink()
            shutil.copy2(src, dst)
            if expected_hash and _file_sha256(dst) != expected_hash:
                raise BackupIntegrityError(f"恢复前任 Mod 文件校验失败：{dst}")
        _save_ledger_unlocked(plan.next_ledger_data)


def resolve_undeploy_ownership(
    *,
    library_root: Path,
    manifest: DeployManifest,
    managed: Path,
) -> tuple[DeployManifest, dict[str, Any] | None]:
    """Compatibility wrapper: plan and immediately apply undeploy ownership."""
    plan = plan_undeploy_ownership(
        library_root=library_root,
        manifest=manifest,
        managed=managed,
    )
    apply_undeploy_ownership(plan)
    return plan.manifest_for_fs, plan.prior_ledger_snapshot


def restore_ledger_snapshot(snapshot: dict[str, Any] | None) -> None:
    if snapshot is None:
        return
    with _ledger_exclusive_lock():
        _save_ledger_unlocked(snapshot)


def _inherit_backup(
    our_folder: Path,
    our_manifest: DeployManifest,
    our_entry: ManifestFileEntry,
    successor_folder: Path,
    successor_manifest: DeployManifest,
    successor_entry: ManifestFileEntry,
) -> None:
    """Point the successor at the original using fixed-length backup naming."""
    if our_entry.backup is None:
        successor_entry.backup = None
        return
    our_mgr = BackupManager(
        our_folder,
        internal_id=str(our_manifest.internal_id or ""),
        mod_pk=str(our_manifest.mod_id or ""),
    )
    source = our_mgr.verify_backup_hash(our_entry.backup)
    successor_mgr = BackupManager(
        successor_folder,
        internal_id=str(successor_manifest.internal_id or ""),
        mod_pk=str(successor_manifest.mod_id or ""),
    )
    successor_entry.backup = successor_mgr.store_fixed_backup(
        source, expected_hash=our_entry.backup.hash, tag="original"
    )


def release_superseded_deploy_files(
    *,
    library_root: Path,
    manifest: DeployManifest,
    managed: Path,
    strict: bool = False,
) -> DeployManifest:
    """Legacy fallback for manifests created before the ownership ledger existed."""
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
        if strict:
            raise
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
            if strict:
                raise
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
            if strict:
                raise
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


__all__ = [
    "LEDGER_FILENAME",
    "OwnershipConflictError",
    "UndeployOwnershipPlan",
    "acquire_target_paths_lock",
    "apply_undeploy_ownership",
    "capture_ownership_snapshots",
    "commit_deploy_ownership",
    "ledger_path",
    "load_ledger",
    "plan_undeploy_ownership",
    "prepare_deploy_ownership",
    "release_superseded_deploy_files",
    "resolve_undeploy_ownership",
    "restore_ledger_snapshot",
    "restore_ownership_snapshots",
]
