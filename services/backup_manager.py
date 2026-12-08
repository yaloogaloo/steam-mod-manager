"""Deploy overwrite backups — original *game* files restored on undeploy.

This is not :mod:`services.metadata_backup` (metadata / cover / offline under
``data/mod_backup/``). Overwrite copies live under
``data/deploy_backup/<internal_id>/`` and must never be Mod payload inside
the Library folder or ``.info``.

Ownership:
- Missing target → no backup (first deploy write).
- Target claimed by this Mod's last successful deploy manifest → no backup
  (our previous payload, not an external original).
- Other existing target → copy as external/original for rollback/undeploy.

Security:
- New backup files must resolve under ``data/deploy_backup/<internal_id>/``.
- Legacy ``.info/backups/`` paths remain readable for old manifests.
- ``backup.hash`` is verified after create and before restore.
- Partial restore failures are never silent (transaction left as ``failed``).
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import shutil
import time
import uuid
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterable, Mapping

from services.deploy_rules.manifest import (
    DeployManifest,
    ManifestBackupInfo,
    load_manifest,
)
from services.deployment_lifecycle import (
    DeploymentLifecycleState,
    PHASE_BACKUP_DONE,
    PHASE_BEGIN,
    PHASE_COMMITTED,
    PHASE_ROLLBACK,
    TXN_BACKUP_DONE,
    TXN_DEPLOYED,
    TXN_FAILED,
    TXN_PREPARED,
    TXN_RECOVERY_REQUIRED,
    persist_lifecycle_transaction,
    resolve_from_transaction,
)
from services.file_ops import INFO_DIR_NAME, LEGACY_INFO_DIR_NAME
from services.backup_identity import (
    DEPLOY_BACKUP_DIR_NAME,
    INVALID_FROZEN_INTERNAL_ID,
    BackupIdentityError,
)

logger = logging.getLogger(__name__)

BACKUPS_DIRNAME = "backups"
TRANSACTION_FILENAME = "deploy_transaction.json"


def _destination_tree_absent(root: Path | None) -> bool:
    """True when the common destination folder is missing or empty.

    First deploy into a new wrapper must not ``is_file()`` thousands of
    planned targets (or parse a prior 2k-file manifest) just to back up
    zero originals.
    """
    from services.deploy_op_profile import record_op

    if root is None:
        return False
    t0 = time.perf_counter()
    try:
        try:
            if not root.exists():
                return True
            if root.is_file():
                return False
            with os.scandir(root) as it:
                for _entry in it:
                    return False
            return True
        except OSError:
            return False
    finally:
        record_op(
            "exists",
            (time.perf_counter() - t0) * 1000.0,
            path=str(root),
        )


def _data_dir() -> Path:
    from core.paths import data_dir

    return data_dir()


class BackupIntegrityError(Exception):
    """Backup file missing, path escape, or hash mismatch."""


class BackupRestoreError(Exception):
    """One or more restores failed; see ``.failures``."""

    def __init__(self, message: str, *, failures: list[str] | None = None) -> None:
        super().__init__(message)
        self.failures = list(failures or [])


def _utc_now() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat()


def _file_sha256(path: Path, *, chunk: int = 1024 * 1024) -> str:
    from services.deploy_op_profile import record_op

    t0 = time.perf_counter()
    digest = hashlib.sha256()
    nbytes = 0
    with path.open("rb") as fh:
        while True:
            block = fh.read(chunk)
            if not block:
                break
            nbytes += len(block)
            digest.update(block)
    record_op(
        "hash",
        (time.perf_counter() - t0) * 1000.0,
        bytes_count=nbytes,
        path=str(path),
    )
    return digest.hexdigest()


def _infer_internal_id(managed: Path) -> str:
    """Return Frozen UUID from ``.info`` (never a digit PK / workspace_id)."""
    try:
        from services.file_ops import read_info_metadata_dict
        from services.mod_identity import read_internal_id
        from services.backup_identity import is_frozen_backup_uuid

        proof = str(read_internal_id(read_info_metadata_dict(managed) or {}) or "").strip()
        if is_frozen_backup_uuid(proof):
            return proof
        return ""
    except Exception:  # noqa: BLE001
        return ""


def _orphan_storage_key(managed: Path) -> str:
    try:
        raw = str(Path(managed).resolve())
    except OSError:
        raw = str(managed)
    digest = hashlib.sha256(raw.encode("utf-8", "replace")).hexdigest()[:16]
    return f"_orphan_{digest}"


def transaction_path_for(managed: Path) -> Path:
    root = Path(managed)
    modern = root / INFO_DIR_NAME / TRANSACTION_FILENAME
    if modern.is_file() or (root / INFO_DIR_NAME).is_dir():
        return modern
    legacy = root / LEGACY_INFO_DIR_NAME / TRANSACTION_FILENAME
    if legacy.is_file():
        return legacy
    return modern


def _is_partial_or_matching_source(target: Path, source: Path) -> bool:
    """Return True if *target* is an empty/truncated prefix or exact match of *source*."""
    try:
        if not target.is_file() or not source.is_file():
            return False
        t_size = target.stat().st_size
        s_size = source.stat().st_size
        if t_size > s_size:
            return False
        if t_size == 0:
            return True
        with target.open("rb") as tf, source.open("rb") as sf:
            while True:
                t_chunk = tf.read(1024 * 1024)
                if not t_chunk:
                    return True
                s_chunk = sf.read(len(t_chunk))
                if t_chunk != s_chunk:
                    return False
    except OSError:
        return False


@dataclass
class FileChangeRecord:
    """Per-target filesystem mutation record for exact rollback and Stage-2/3."""

    target: str
    op: str = "copy"
    existed_before: bool = False
    pre_hash: str = ""
    rollback_backup_path: str = ""
    rollback_backup_hash: str = ""
    written: bool = False
    post_hash: str = ""
    rolled_back: bool = False

    def to_dict(self) -> dict[str, Any]:
        return {
            "target": self.target,
            "op": self.op,
            "existed_before": bool(self.existed_before),
            "pre_hash": self.pre_hash,
            "rollback_backup_path": self.rollback_backup_path,
            "rollback_backup_hash": self.rollback_backup_hash,
            "written": bool(self.written),
            "post_hash": self.post_hash,
            "rolled_back": bool(self.rolled_back),
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> "FileChangeRecord":
        return cls(
            target=str(data.get("target") or ""),
            op=str(data.get("op") or "copy"),
            existed_before=bool(data.get("existed_before", False)),
            pre_hash=str(data.get("pre_hash") or ""),
            rollback_backup_path=str(data.get("rollback_backup_path") or ""),
            rollback_backup_hash=str(data.get("rollback_backup_hash") or ""),
            written=bool(data.get("written", False)),
            post_hash=str(data.get("post_hash") or ""),
            rolled_back=bool(data.get("rolled_back", False)),
        )


@dataclass
class FileChangeJournal:
    """Audit trail of one deploy transaction's filesystem mutations."""

    txn_id: str = field(default_factory=lambda: uuid.uuid4().hex)
    is_redeploy: bool = False
    prior_deploy_status: str = ""
    prior_deploy_path: str = ""
    prior_deploy_time: str = ""
    created_dirs: list[str] = field(default_factory=list)
    records: dict[str, FileChangeRecord] = field(default_factory=dict)
    rollback_conflicts: list[str] = field(default_factory=list)
    planned_sources: dict[str, str] = field(default_factory=dict)
    prior_manifest_backup: str = ""
    ownership_snapshots: dict[str, Any] = field(default_factory=dict)

    def ensure_record(
        self,
        target: str | Path,
        *,
        op: str = "copy",
        existed_before: bool | None = None,
        pre_hash: str = "",
        rollback_backup_path: str = "",
        rollback_backup_hash: str = "",
    ) -> FileChangeRecord:
        key = _norm_target(target)
        rec = self.records.get(key)
        if rec is None:
            rec = FileChangeRecord(
                target=key,
                op=op,
                existed_before=bool(existed_before) if existed_before is not None else False,
                pre_hash=pre_hash,
                rollback_backup_path=rollback_backup_path,
                rollback_backup_hash=rollback_backup_hash,
            )
            self.records[key] = rec
            return rec
        if op:
            rec.op = op
        if existed_before is not None and not rec.written:
            rec.existed_before = bool(existed_before)
        if pre_hash:
            rec.pre_hash = pre_hash
        if rollback_backup_path:
            rec.rollback_backup_path = rollback_backup_path
        if rollback_backup_hash:
            rec.rollback_backup_hash = rollback_backup_hash
        return rec

    def record_created_dir(self, directory: str | Path) -> None:
        norm = _norm_target(directory)
        if norm and norm not in self.created_dirs:
            self.created_dirs.append(norm)

    def mark_written(
        self,
        target: str | Path,
        *,
        post_hash: str = "",
        op: str = "",
    ) -> FileChangeRecord:
        rec = self.ensure_record(target, op=op or "copy")
        rec.written = True
        if post_hash:
            rec.post_hash = post_hash
        return rec

    def to_dict(self) -> dict[str, Any]:
        return {
            "txn_id": self.txn_id,
            "is_redeploy": bool(self.is_redeploy),
            "prior_deploy_status": self.prior_deploy_status,
            "prior_deploy_path": self.prior_deploy_path,
            "prior_deploy_time": self.prior_deploy_time,
            "created_dirs": list(self.created_dirs),
            "records": {k: v.to_dict() for k, v in self.records.items()},
            "rollback_conflicts": list(self.rollback_conflicts),
            "planned_sources": dict(self.planned_sources),
            "prior_manifest_backup": self.prior_manifest_backup,
            "ownership_snapshots": dict(self.ownership_snapshots),
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any] | None) -> "FileChangeJournal | None":
        if not isinstance(data, Mapping):
            return None
        raw_records = data.get("records")
        records: dict[str, FileChangeRecord] = {}
        if isinstance(raw_records, Mapping):
            for k, v in raw_records.items():
                if isinstance(v, Mapping):
                    rec = FileChangeRecord.from_dict(v)
                    records[str(k or rec.target)] = rec
        raw_planned = data.get("planned_sources")
        planned_sources: dict[str, str] = {}
        if isinstance(raw_planned, Mapping):
            for k, v in raw_planned.items():
                if str(k).strip() and str(v).strip():
                    planned_sources[str(k)] = str(v)
        return cls(
            txn_id=str(data.get("txn_id") or uuid.uuid4().hex),
            is_redeploy=bool(data.get("is_redeploy", False)),
            prior_deploy_status=str(data.get("prior_deploy_status") or ""),
            prior_deploy_path=str(data.get("prior_deploy_path") or ""),
            prior_deploy_time=str(data.get("prior_deploy_time") or ""),
            created_dirs=[str(d) for d in (data.get("created_dirs") or []) if str(d).strip()],
            records=records,
            rollback_conflicts=[
                str(c) for c in (data.get("rollback_conflicts") or []) if str(c).strip()
            ],
            planned_sources=planned_sources,
            prior_manifest_backup=str(data.get("prior_manifest_backup") or ""),
            ownership_snapshots=(
                dict(data.get("ownership_snapshots"))
                if isinstance(data.get("ownership_snapshots"), Mapping)
                else {}
            ),
        )


@dataclass
class OverwritePrep:
    """Result of :meth:`BackupManager.prepare_overwrite`."""

    managed: Path
    # Resolved absolute target path → backup metadata (None = target did not exist)
    by_target: dict[str, ManifestBackupInfo | None] = field(default_factory=dict)
    journal: FileChangeJournal | None = None

    def backup_for(self, target: str | Path) -> ManifestBackupInfo | None:
        key = _norm_target(target)
        if key in self.by_target:
            return self.by_target[key]
        want = Path(target)
        for stored, info in self.by_target.items():
            try:
                if Path(stored).resolve() == want.resolve():
                    return info
            except OSError:
                if Path(stored) == want:
                    return info
        return None


def _norm_target(target: str | Path) -> str:
    from services.deploy_op_profile import cached_resolve

    return cached_resolve(target)


class BackupManager:
    """Prepare / restore / clean overwrite backups for one managed Mod folder."""

    def __init__(
        self,
        managed: Path,
        *,
        internal_id: str = "",
        mod_pk: str | int | None = None,
    ) -> None:
        from services.backup_identity import (
            frozen_uuid_for_mod_pk,
            is_frozen_backup_uuid,
            resolve_backup_mod_pk,
        )

        self.managed = Path(managed)
        raw = str(internal_id or "").strip()
        pk_arg = str(mod_pk or "").strip()
        if pk_arg.isdigit():
            self.mod_pk = pk_arg
        elif raw.isdigit():
            self.mod_pk = raw
        else:
            self.mod_pk = ""

        if is_frozen_backup_uuid(raw):
            frozen = raw
        else:
            frozen = _infer_internal_id(self.managed)
            if not is_frozen_backup_uuid(frozen) and self.mod_pk:
                frozen = frozen_uuid_for_mod_pk(self.mod_pk)
        self.internal_id = frozen if is_frozen_backup_uuid(frozen) else ""
        if not self.mod_pk and self.internal_id:
            mapped = resolve_backup_mod_pk(internal_id=self.internal_id)
            if mapped.isdigit():
                self.mod_pk = mapped

    def storage_key(self) -> str:
        """Frozen UUID only. Digit ``mod_pk`` is never a storage key."""
        from services.backup_identity import resolve_backup_storage_key

        if self.internal_id:
            key = resolve_backup_storage_key(
                internal_id=self.internal_id, mod_pk=self.mod_pk or None
            )
        else:
            inferred = _infer_internal_id(self.managed)
            key = resolve_backup_storage_key(
                internal_id=inferred, mod_pk=self.mod_pk or None
            )
        if key.isdigit():
            raise BackupIdentityError(INVALID_FROZEN_INTERNAL_ID)
        return key

    # ------------------------------------------------------------------
    # Path safety
    # ------------------------------------------------------------------

    def backups_root(self) -> Path:
        """New writes: ``data/deploy_backup/<UUID>/``."""
        from services.backup_identity import deploy_backup_write_root

        return deploy_backup_write_root(
            self.internal_id or self.storage_key(),
            mod_pk=self.mod_pk or None,
        )

    def txn_backups_root(self, txn_id: str) -> Path:
        """Per-transaction rollback backups: ``data/deploy_backup/<UUID>/.txn/<txn_id>/``."""
        safe_id = "".join(ch for ch in str(txn_id or "") if ch.isalnum() or ch in ("-", "_"))
        if not safe_id:
            safe_id = uuid.uuid4().hex
        return self.backups_root() / ".txn" / safe_id

    def cleanup_txn_backups(self, txn_id: str = "") -> None:
        """Remove transient per-transaction rollback backups without touching original backups."""
        try:
            txn_base = self.backups_root() / ".txn"
        except BackupIdentityError:
            return
        target = txn_base / txn_id if txn_id else txn_base
        if target.exists():
            try:
                shutil.rmtree(target)
            except OSError as exc:
                logger.warning("Failed to remove txn backups %s: %s", target, exc)
        if txn_id and txn_base.is_dir():
            try:
                if not any(txn_base.iterdir()):
                    txn_base.rmdir()
            except OSError:
                pass

    def _allowed_backup_roots(self) -> list[Path]:
        from services.backup_identity import deploy_backup_read_root

        roots: list[Path] = []
        try:
            roots.append(self.backups_root())
        except BackupIdentityError:
            pass
        read = deploy_backup_read_root(
            self.internal_id or None,
            mod_pk=self.mod_pk or None,
        )
        if read is not None:
            roots.append(read)
        pk = str(self.mod_pk or "").strip()
        if pk.isdigit():
            roots.append(_data_dir() / DEPLOY_BACKUP_DIR_NAME / pk)
        roots.append(self.managed / INFO_DIR_NAME / BACKUPS_DIRNAME)
        roots.append(self.managed / LEGACY_INFO_DIR_NAME / BACKUPS_DIRNAME)
        out: list[Path] = []
        for root in roots:
            try:
                out.append(root.resolve())
            except OSError:
                out.append(root)
        return out

    def resolve_backup_file(self, backup: ManifestBackupInfo) -> Path:
        """
        Resolve ``backup.path`` to an absolute overwrite-backup file.

        New writes: ``data/deploy_backup/<internal_id>/...``.
        Legacy manifests: ``.info/backups/...`` under the managed folder.
        """
        raw = str(backup.path or "").strip()
        if not raw:
            raise BackupIntegrityError("backup path is empty")

        posix = raw.replace("\\", "/")
        if ".." in Path(posix).parts or posix.startswith("../") or "/../" in posix:
            raise BackupIntegrityError(f"backup path traversal rejected: {raw}")

        candidate = Path(raw)
        if candidate.is_absolute():
            candidate = candidate.resolve()
        elif posix.startswith(DEPLOY_BACKUP_DIR_NAME + "/"):
            candidate = self._resolve_deploy_backup_posix(posix)
        elif posix.startswith(f"{INFO_DIR_NAME}/{BACKUPS_DIRNAME}/") or posix.startswith(
            f"{LEGACY_INFO_DIR_NAME}/{BACKUPS_DIRNAME}/"
        ):
            candidate = (self.managed / posix).resolve()
        else:
            candidate = (self.backups_root() / Path(posix).name).resolve()

        for root in self._allowed_backup_roots():
            try:
                candidate.relative_to(root)
                return candidate
            except ValueError:
                continue
        raise BackupIntegrityError(f"backup path escapes deploy backup store: {raw}")

    def _resolve_deploy_backup_posix(self, posix: str) -> Path:
        """UUID tree first, then legacy ``deploy_backup/<mod_pk>/``."""
        from services.backup_identity import is_frozen_backup_uuid

        prefix = DEPLOY_BACKUP_DIR_NAME + "/"
        rest = posix[len(prefix) :] if posix.startswith(prefix) else posix
        key, _sep, tail = rest.partition("/")
        names: list[str] = []
        frozen = str(self.internal_id or "").strip()
        pk = str(self.mod_pk or "").strip()
        if is_frozen_backup_uuid(frozen):
            names.append(frozen)
        if key and key not in names:
            names.append(key)
        if pk.isdigit() and pk not in names:
            names.append(pk)
        chosen: Path | None = None
        first: Path | None = None
        for name in names:
            rel = f"{DEPLOY_BACKUP_DIR_NAME}/{name}" + (f"/{tail}" if tail else "")
            path = (_data_dir() / rel).resolve()
            if first is None:
                first = path
            if path.is_file() or path.exists():
                chosen = path
                break
        return chosen if chosen is not None else (first or (_data_dir() / posix).resolve())

    def relative_backup_path(self, absolute: Path) -> str:
        """Store backup path relative to ``data/`` when possible (posix)."""
        abs_path = Path(absolute).resolve()
        try:
            rel = abs_path.relative_to(_data_dir().resolve()).as_posix()
            if rel.startswith(DEPLOY_BACKUP_DIR_NAME + "/"):
                return rel
        except ValueError:
            pass
        try:
            return abs_path.relative_to(self.managed.resolve()).as_posix()
        except ValueError as exc:
            raise BackupIntegrityError(
                f"backup is outside deploy backup store: {absolute}"
            ) from exc

    def verify_backup_hash(self, backup: ManifestBackupInfo) -> Path:
        """Ensure backup file exists under backups dir and matches stored hash."""
        src = self.resolve_backup_file(backup)
        if not src.is_file():
            raise BackupIntegrityError(f"backup missing: {src}")
        expected = str(backup.hash or "").strip()
        if not expected:
            # Legacy / incomplete metadata — refuse silent restore
            raise BackupIntegrityError(f"backup hash missing for {src}")
        actual = _file_sha256(src)
        if actual != expected:
            raise BackupIntegrityError(
                f"backup hash mismatch for {src}: expected={expected} actual={actual}"
            )
        return src

    # ------------------------------------------------------------------
    # Prepare (pre-deploy)
    # ------------------------------------------------------------------

    def prepare_overwrite(
        self,
        targets: Iterable[str | Path],
        *,
        mod_id: str = "",
        dest_root: Path | str | None = None,
        is_redeploy: bool = False,
        prior_deploy_status: str = "",
        prior_deploy_path: str = "",
        prior_deploy_time: str = "",
    ) -> OverwritePrep:
        """
        Snapshot *external* game files that a deploy is about to overwrite.

        Missing targets are not backed up (first write). Targets claimed by
        this Mod's last successful deploy manifest are not backed up into
        ``by_target`` (to preserve the original game backup), **but** receive
        a per-transaction rollback snapshot under ``.txn/<txn_id>/`` inside
        the :class:`FileChangeJournal` so failed re-deploys can cleanly restore
        the prior deployed payload.
        """
        from services.deploy_txn import (
            log_txn_phase,
            register_active_deploy_transaction,
            unregister_active_deploy_transaction,
        )

        journal = FileChangeJournal(
            is_redeploy=bool(is_redeploy),
            prior_deploy_status=str(prior_deploy_status or ""),
            prior_deploy_path=str(prior_deploy_path or ""),
            prior_deploy_time=str(prior_deploy_time or ""),
        )
        prep = OverwritePrep(managed=self.managed, journal=journal)
        unique_targets: list[Path] = []
        seen: set[str] = set()
        for raw in targets:
            key = _norm_target(raw)
            if not key or key in seen:
                continue
            seen.add(key)
            unique_targets.append(Path(raw))

        target_keys = [_norm_target(t) for t in unique_targets]
        recorded: list[dict[str, Any]] = []
        mid = str(mod_id or "").strip()
        frozen = str(self.internal_id or "").strip() or mid
        lifecycle: DeploymentLifecycleState | None = None
        exists_checks = 0
        skipped_missing_tree = False

        dest_tree: Path | None = None
        if dest_root is not None and str(dest_root).strip():
            dest_tree = Path(dest_root)
        elif unique_targets:
            try:
                dest_tree = Path(
                    os.path.commonpath([str(t) for t in unique_targets])
                )
            except ValueError:
                dest_tree = None
        dest_missing = bool(dest_tree is not None and _destination_tree_absent(dest_tree))

        try:
            register_active_deploy_transaction(self.managed, internal_id=frozen)
            if dest_missing:
                skipped_missing_tree = True
                for target in unique_targets:
                    key = _norm_target(target)
                    prep.by_target[key] = None
                    journal.ensure_record(target, existed_before=False)
                lifecycle = persist_lifecycle_transaction(
                    self,
                    DeploymentLifecycleState.PREPARED,
                    current=lifecycle,
                    targets=target_keys,
                    backups=[],
                    mod_id=mid,
                    journal=journal.to_dict(),
                )
                log_txn_phase(PHASE_BEGIN, internal_id=frozen, managed=self.managed)
                lifecycle = persist_lifecycle_transaction(
                    self,
                    DeploymentLifecycleState.BACKUP_DONE,
                    current=lifecycle,
                    targets=target_keys,
                    backups=[],
                    mod_id=mid,
                    journal=journal.to_dict(),
                )
                log_txn_phase(PHASE_BACKUP_DONE, internal_id=frozen, managed=self.managed)
                try:
                    from services.deploy_stage_log import current_deploy_timing

                    sess = current_deploy_timing()
                    if sess is not None:
                        sess.diagnostics["backup_exists_checks"] = 0
                        sess.diagnostics["backup_skipped_missing_tree"] = True
                        sess.diagnostics["backup_target_count"] = len(unique_targets)
                        sess.diagnostics["backup_prior_manifest_loaded"] = False
                except Exception:  # noqa: BLE001
                    pass
                return prep
            if not unique_targets:
                skipped_missing_tree = True
                lifecycle = persist_lifecycle_transaction(
                    self,
                    DeploymentLifecycleState.PREPARED,
                    current=lifecycle,
                    targets=[],
                    backups=[],
                    mod_id=mid,
                    journal=journal.to_dict(),
                )
                log_txn_phase(PHASE_BEGIN, internal_id=frozen, managed=self.managed)
                lifecycle = persist_lifecycle_transaction(
                    self,
                    DeploymentLifecycleState.BACKUP_DONE,
                    current=lifecycle,
                    targets=[],
                    backups=[],
                    mod_id=mid,
                    journal=journal.to_dict(),
                )
                log_txn_phase(PHASE_BACKUP_DONE, internal_id=frozen, managed=self.managed)
                try:
                    from services.deploy_stage_log import current_deploy_timing

                    sess = current_deploy_timing()
                    if sess is not None:
                        sess.diagnostics["backup_exists_checks"] = 0
                        sess.diagnostics["backup_skipped_missing_tree"] = True
                        sess.diagnostics["backup_target_count"] = len(unique_targets)
                        sess.diagnostics["backup_prior_manifest_loaded"] = False
                except Exception:  # noqa: BLE001
                    pass
                return prep

            lifecycle = persist_lifecycle_transaction(
                self,
                DeploymentLifecycleState.PREPARED,
                current=lifecycle,
                targets=target_keys,
                backups=[],
                mod_id=mid,
                journal=journal.to_dict(),
            )
            log_txn_phase(PHASE_BEGIN, internal_id=frozen, managed=self.managed)

            from services.deploy_op_profile import timed_op

            with timed_op("backup_enumeration"):
                prior_by_target = self._prior_valid_backups()
                owned_targets = self._owned_targets_from_last_success()
            backup_root = self.backups_root()
            txn_root = self.txn_backups_root(journal.txn_id)

            for target in unique_targets:
                key = _norm_target(target)
                reused = prior_by_target.get(key)
                if reused is not None:
                    prep.by_target[key] = reused
                    recorded.append(
                        {
                            "target": key,
                            "path": reused.path,
                            "hash": reused.hash,
                            "created_at": reused.created_at,
                            "reused": True,
                        }
                    )
                    if target.is_file():
                        txn_bak_path, txn_bak_hash = self._backup_txn_one(target, txn_root)
                        journal.ensure_record(
                            target,
                            existed_before=True,
                            pre_hash=txn_bak_hash,
                            rollback_backup_path=str(txn_bak_path),
                            rollback_backup_hash=txn_bak_hash,
                        )
                    else:
                        journal.ensure_record(target, existed_before=False)
                    continue

                if key in owned_targets:
                    # Last successful deploy already claimed this path. Keep
                    # original backup None, but snapshot current payload into
                    # per-txn rollback store so failed re-deploy can restore it.
                    prep.by_target[key] = None
                    if target.is_file():
                        txn_bak_path, txn_bak_hash = self._backup_txn_one(target, txn_root)
                        journal.ensure_record(
                            target,
                            existed_before=True,
                            pre_hash=txn_bak_hash,
                            rollback_backup_path=str(txn_bak_path),
                            rollback_backup_hash=txn_bak_hash,
                        )
                    else:
                        journal.ensure_record(target, existed_before=False)
                    continue

                if dest_missing:
                    prep.by_target[key] = None
                    skipped_missing_tree = True
                    journal.ensure_record(target, existed_before=False)
                    continue

                try:
                    t_ex = time.perf_counter()
                    exists = target.is_file()
                    exists_checks += 1
                    from services.deploy_op_profile import record_op

                    record_op(
                        "is_file",
                        (time.perf_counter() - t_ex) * 1000.0,
                        path=str(target),
                    )
                except OSError:
                    exists = False
                    exists_checks += 1
                if not exists:
                    # Missing destination is a valid deploy state (first deploy /
                    # partial game tree). Skip backup — do not fail the stage.
                    prep.by_target[key] = None
                    journal.ensure_record(target, existed_before=False)
                    continue

                try:
                    info = self._backup_one(target, backup_root)
                except FileNotFoundError:
                    # TOCTOU / vanished target between exists check and open —
                    # treat as missing original, not a deploy failure.
                    logger.info(
                        "backup skipped; destination missing target=%s", key
                    )
                    prep.by_target[key] = None
                    journal.ensure_record(target, existed_before=False)
                    continue
                prep.by_target[key] = info
                abs_bak = self.resolve_backup_file(info)
                journal.ensure_record(
                    target,
                    existed_before=True,
                    pre_hash=info.hash,
                    rollback_backup_path=str(abs_bak),
                    rollback_backup_hash=info.hash,
                )
                recorded.append(
                    {
                        "target": key,
                        "path": info.path,
                        "hash": info.hash,
                        "created_at": info.created_at,
                    }
                )

            lifecycle = persist_lifecycle_transaction(
                self,
                DeploymentLifecycleState.BACKUP_DONE,
                current=lifecycle,
                targets=list(prep.by_target.keys()),
                backups=recorded,
                mod_id=mid,
                journal=journal.to_dict(),
            )
            log_txn_phase(PHASE_BACKUP_DONE, internal_id=frozen, managed=self.managed)
            try:
                from services.deploy_stage_log import current_deploy_timing

                sess = current_deploy_timing()
                if sess is not None:
                    sess.diagnostics["backup_exists_checks"] = exists_checks
                    sess.diagnostics["backup_skipped_missing_tree"] = skipped_missing_tree
                    sess.diagnostics["backup_target_count"] = len(unique_targets)
            except Exception:  # noqa: BLE001
                pass
            return prep
        except (OSError, BackupIntegrityError, BackupRestoreError, BackupIdentityError):
            try:
                persist_lifecycle_transaction(
                    self,
                    DeploymentLifecycleState.FAILED,
                    current=lifecycle,
                    targets=target_keys or list(prep.by_target.keys()),
                    backups=recorded,
                    mod_id=mid,
                )
            except Exception:  # noqa: BLE001
                logger.exception(
                    "Failed to mark deploy transaction failed after prepare_overwrite error"
                )
                try:
                    self.clear_transaction()
                except Exception:  # noqa: BLE001
                    logger.exception(
                        "Failed to clear deploy transaction after prepare_overwrite error"
                    )
            unregister_active_deploy_transaction(self.managed)
            # Apply never ran — drop transaction-only copies, keep still-referenced
            # backups from a prior successful deploy.
            try:
                self.prune_unreferenced_backups(set())
            except Exception:  # noqa: BLE001
                logger.exception(
                    "Failed to prune unreferenced backups after prepare_overwrite error"
                )
            raise

    def _prior_valid_backups(self) -> dict[str, ManifestBackupInfo]:
        """Map resolved target → reusable backup from the current manifest."""
        out: dict[str, ManifestBackupInfo] = {}
        existing = load_manifest(self.managed)
        if existing is None:
            return out
        for entry in existing.files:
            if entry.backup is None:
                continue
            key = _norm_target(entry.target)
            try:
                self.verify_backup_hash(entry.backup)
            except BackupIntegrityError:
                continue
            out[key] = ManifestBackupInfo(
                path=entry.backup.path,
                hash=entry.backup.hash,
                created_at=entry.backup.created_at,
            )
        return out

    def _owned_targets_from_last_success(self) -> set[str]:
        """Targets written by this Mod's last successful deploy manifest."""
        existing = load_manifest(self.managed)
        if existing is None:
            return set()
        owned: set[str] = set()
        for entry in existing.files:
            key = _norm_target(entry.target)
            if key:
                owned.add(key)
        return owned

    def _backup_one(self, target: Path, backup_root: Path) -> ManifestBackupInfo:
        from services.deploy_op_profile import record_op, timed_op

        with timed_op("mkdir", path=str(backup_root)):
            backup_root.mkdir(parents=True, exist_ok=True)
        content_hash = _file_sha256(target)
        short = content_hash[:16]
        stamp = datetime.now(timezone.utc).strftime("%Y%m%d%H%M%S")
        token = uuid.uuid4().hex[:8]
        backup_name = f"{short}.{stamp}.{token}.original"
        dest = backup_root / backup_name
        # Never overwrite an existing backup file
        while dest.exists():
            token = uuid.uuid4().hex[:8]
            backup_name = f"{short}.{stamp}.{token}.original"
            dest = backup_root / backup_name
        t_copy = time.perf_counter()
        shutil.copy2(target, dest)
        record_op("copy2", (time.perf_counter() - t_copy) * 1000.0, path=str(target))

        # Integrity: hash the written backup (not only the source)
        written_hash = _file_sha256(dest)
        if written_hash != content_hash:
            try:
                dest.unlink()
            except OSError:
                pass
            raise BackupIntegrityError(
                f"backup write hash mismatch for {target}: "
                f"source={content_hash} backup={written_hash}"
            )

        rel = self.relative_backup_path(dest)
        return ManifestBackupInfo(
            path=rel,
            hash=written_hash,
            created_at=_utc_now(),
        )

    def _backup_txn_one(self, target: Path, txn_root: Path) -> tuple[Path, str]:
        """Snapshot *target* into transient ``.txn/<txn_id>/`` for re-deploy rollback."""
        txn_root.mkdir(parents=True, exist_ok=True)
        content_hash = _file_sha256(target)
        key_hash = hashlib.sha256(_norm_target(target).encode("utf-8")).hexdigest()[:12]
        dest = txn_root / f"{key_hash}.{content_hash[:12]}.txn"
        if not dest.is_file():
            shutil.copy2(target, dest)
            written_hash = _file_sha256(dest)
            if written_hash != content_hash:
                try:
                    dest.unlink()
                except OSError:
                    pass
                raise BackupIntegrityError(
                    f"txn backup write hash mismatch for {target}: "
                    f"source={content_hash} backup={written_hash}"
                )
        return dest, content_hash

    def store_fixed_backup(
        self,
        source: Path,
        *,
        expected_hash: str = "",
        tag: str = "original",
    ) -> ManifestBackupInfo:
        """Store *source* under ``backups_root()`` using a fixed-length content key."""
        backup_root = self.backups_root()
        backup_root.mkdir(parents=True, exist_ok=True)
        src = Path(source)
        if not src.is_file():
            raise BackupIntegrityError(f"backup source missing: {src}")
        content_hash = _file_sha256(src)
        if expected_hash and content_hash != expected_hash:
            raise BackupIntegrityError(
                f"backup source hash mismatch for {src}: expected={expected_hash} actual={content_hash}"
            )
        safe_tag = "".join(ch for ch in str(tag or "original") if ch.isalnum()) or "original"
        dest = backup_root / f"{content_hash[:24]}.{safe_tag}"
        if dest.is_file():
            try:
                if _file_sha256(dest) == content_hash:
                    return ManifestBackupInfo(
                        path=self.relative_backup_path(dest),
                        hash=content_hash,
                        created_at=_utc_now(),
                    )
            except OSError:
                pass
        shutil.copy2(src, dest)
        written_hash = _file_sha256(dest)
        if written_hash != content_hash:
            try:
                dest.unlink()
            except OSError:
                pass
            raise BackupIntegrityError(
                f"fixed backup hash mismatch for {src}: source={content_hash} backup={written_hash}"
            )
        return ManifestBackupInfo(
            path=self.relative_backup_path(dest),
            hash=written_hash,
            created_at=_utc_now(),
        )

    # ------------------------------------------------------------------
    # Manifest merge
    # ------------------------------------------------------------------

    def apply_to_manifest(
        self,
        manifest: DeployManifest,
        prep: OverwritePrep,
    ) -> DeployManifest:
        """Attach ``backup`` metadata onto matching ``manifest.files`` entries."""
        for entry in manifest.files:
            entry.backup = prep.backup_for(entry.target)
        return manifest

    # ------------------------------------------------------------------
    # Rollback / restore
    # ------------------------------------------------------------------

    def rollback(self, prep: OverwritePrep) -> None:
        """
        After a failed deploy: precisely undo only changes recorded for this
        transaction. Never deletes unknown/external files or whole directories.

        Idempotent: already-rolled-back journal records are skipped safely.
        """
        failures: list[str] = []
        journal = getattr(prep, "journal", None)

        if journal is not None:
            for target_key, rec in journal.records.items():
                if rec.rolled_back:
                    continue
                target = Path(rec.target or target_key)
                if rec.existed_before:
                    bak_raw = str(rec.rollback_backup_path or "").strip()
                    bak_hash = str(rec.rollback_backup_hash or rec.pre_hash or "").strip()
                    if not bak_raw:
                        # Fallback to prep.by_target if available
                        binfo = prep.by_target.get(target_key)
                        if binfo is not None:
                            try:
                                bak_raw = str(self.resolve_backup_file(binfo))
                                bak_hash = binfo.hash
                            except BackupIntegrityError as exc:
                                failures.append(f"{target}: {exc}")
                                continue
                    if not bak_raw:
                        continue
                    # External modification guard: if live file was modified by an
                    # external process (differs from both post_hash and pre_hash),
                    # preserve it conservatively instead of overwriting.
                    if rec.written and rec.post_hash and target.is_file():
                        try:
                            cur_hash = _file_sha256(target)
                            if cur_hash != rec.post_hash and cur_hash != rec.pre_hash:
                                msg = f"external_modification_preserved:{target}"
                                if msg not in journal.rollback_conflicts:
                                    journal.rollback_conflicts.append(msg)
                                logger.warning(
                                    "rollback skipped externally modified target=%s", target
                                )
                                continue
                        except OSError:
                            pass
                    try:
                        binfo = prep.by_target.get(target_key)
                        if binfo is not None and not Path(bak_raw).parent.name.startswith(".") and ".txn" not in Path(bak_raw).parts:
                            restore_info = binfo
                        else:
                            bak_p = Path(bak_raw)
                            rel_bak = (
                                self.relative_backup_path(bak_p)
                                if bak_p.is_absolute()
                                else bak_raw
                            )
                            restore_info = ManifestBackupInfo(
                                path=rel_bak,
                                hash=bak_hash,
                                created_at="",
                            )
                        self.restore_one(restore_info, target)
                        rec.rolled_back = True
                    except (OSError, BackupIntegrityError) as exc:
                        failures.append(f"{target}: {exc}")
                        logger.warning("rollback restore failed target=%s: %s", target, exc)
                else:
                    # Target did not exist before this txn: only remove if THIS
                    # transaction actually wrote it (or left a partial mid-crash
                    # prefix of its planned source).
                    should_unlink = bool(rec.written)
                    if not should_unlink and target.is_file():
                        src_raw = journal.planned_sources.get(_norm_target(target), "")
                        if src_raw and _is_partial_or_matching_source(target, Path(src_raw)):
                            should_unlink = True
                        else:
                            msg = f"external_file_preserved:{target}"
                            if msg not in journal.rollback_conflicts:
                                journal.rollback_conflicts.append(msg)
                            logger.warning(
                                "rollback skipped unexpected non-written target=%s",
                                target,
                            )
                    if not should_unlink:
                        if not target.exists():
                            rec.rolled_back = True
                        continue
                    if target.is_file():
                        if rec.post_hash:
                            try:
                                cur_hash = _file_sha256(target)
                                if cur_hash != rec.post_hash:
                                    msg = f"external_modification_preserved:{target}"
                                    if msg not in journal.rollback_conflicts:
                                        journal.rollback_conflicts.append(msg)
                                    logger.warning(
                                        "rollback unlink skipped externally modified target=%s",
                                        target,
                                    )
                                    continue
                            except OSError:
                                pass
                        try:
                            target.unlink()
                            rec.rolled_back = True
                        except OSError as exc:
                            failures.append(f"{target} unlink: {exc}")
                            logger.warning("rollback unlink failed target=%s: %s", target, exc)
                    else:
                        rec.rolled_back = True

            # Only remove directories created by this txn and currently empty.
            for dir_raw in reversed(journal.created_dirs):
                d = Path(dir_raw)
                try:
                    if d.is_dir() and not any(d.iterdir()):
                        d.rmdir()
                except OSError:
                    pass
        else:
            # Legacy fallback (no journal attached): still never rmtree any dir.
            for target_key, backup in prep.by_target.items():
                target = Path(target_key)
                if backup is not None:
                    try:
                        self.restore_one(backup, target)
                    except (OSError, BackupIntegrityError) as exc:
                        failures.append(f"{target}: {exc}")
                        logger.warning(
                            "rollback restore failed target=%s: %s", target, exc
                        )
                else:
                    try:
                        if target.is_file():
                            target.unlink()
                    except OSError as exc:
                        failures.append(f"{target} unlink: {exc}")
                        logger.warning(
                            "rollback unlink failed target=%s: %s", target, exc
                        )

        cur = resolve_from_transaction(self.load_transaction())
        persist_lifecycle_transaction(
            self,
            DeploymentLifecycleState.FAILED,
            current=None if cur is DeploymentLifecycleState.CREATED else cur,
            targets=list(prep.by_target.keys()),
            backups=[
                {
                    "target": t,
                    "path": b.path,
                    "hash": b.hash,
                    "created_at": b.created_at,
                }
                for t, b in prep.by_target.items()
                if b is not None
            ],
            journal=journal.to_dict() if journal is not None else None,
        )
        if failures:
            # Keep backups + failed txn for diagnosis
            raise BackupRestoreError(
                "deploy rollback incomplete: " + "; ".join(failures),
                failures=failures,
            )
        if journal is not None:
            if getattr(journal, "ownership_snapshots", None):
                try:
                    from services.deploy_ownership import restore_ownership_snapshots

                    restore_ownership_snapshots(journal.ownership_snapshots)
                except Exception as exc:  # noqa: BLE001
                    failures.append(f"ownership_rollback: {exc}")
                    logger.warning("rollback ownership restore failed: %s", exc)
            self.cleanup_txn_backups(journal.txn_id)
        # Preserve prior manifest's original backups on failed re-deploy.
        if journal is not None and journal.is_redeploy and self.referenced_backup_paths():
            self.prune_unreferenced_backups(set())
        else:
            self.cleanup_backups()

    def restore_one(self, backup: ManifestBackupInfo, target: Path) -> None:
        """
        Restore *backup* onto *target*.

        Works even when *target* is missing (recreates parents + file).
        Verifies hash before copy; refuses path escape.
        """
        src = self.verify_backup_hash(backup)
        target = Path(target)
        target.parent.mkdir(parents=True, exist_ok=True)
        if target.is_file() or (target.exists() and not target.is_dir()):
            target.unlink()
        shutil.copy2(src, target)
        # Post-condition: restored content matches backup hash
        restored_hash = _file_sha256(target)
        expected = str(backup.hash or "").strip()
        if restored_hash != expected:
            raise BackupIntegrityError(
                f"restored file hash mismatch for {target}: "
                f"expected={expected} actual={restored_hash}"
            )

    def restore_from_manifest(self, manifest: DeployManifest) -> int:
        """
        Restore every entry that carries backup metadata.

        Attempts all entries. On any failure: write ``failed`` transaction,
        keep backups, raise :class:`BackupRestoreError` (never silent).
        """
        restored = 0
        failures: list[str] = []
        for entry in manifest.files:
            if entry.backup is None:
                continue
            path = str(entry.backup.path or "").strip()
            if not path:
                failures.append(f"{entry.target}: empty backup path")
                continue
            try:
                self.restore_one(entry.backup, Path(entry.target))
                restored += 1
            except (OSError, BackupIntegrityError) as exc:
                failures.append(f"{entry.target}: {exc}")
                logger.warning(
                    "undeploy restore failed target=%s: %s", entry.target, exc
                )

        if failures:
            cur = resolve_from_transaction(self.load_transaction())
            persist_lifecycle_transaction(
                self,
                DeploymentLifecycleState.FAILED,
                current=None if cur is DeploymentLifecycleState.CREATED else cur,
                targets=[e.target for e in manifest.files],
                backups=[
                    {
                        "target": e.target,
                        "path": e.backup.path,
                        "hash": e.backup.hash,
                        "created_at": e.backup.created_at,
                    }
                    for e in manifest.files
                    if e.backup is not None
                ],
                mod_id=str(manifest.mod_id or ""),
            )
            raise BackupRestoreError(
                "partial backup restore failed: " + "; ".join(failures),
                failures=failures,
            )
        return restored

    def listed_backup_files(self) -> list[Path]:
        """Overwrite-backup files for this Mod (new store + leftover ``.info``)."""
        out: list[Path] = []
        seen: set[str] = set()
        for root in self._scan_backup_roots():
            if not root.is_dir():
                continue
            for p in sorted(root.iterdir()):
                if not p.is_file():
                    continue
                try:
                    key = str(p.resolve())
                except OSError:
                    key = str(p)
                if key not in seen:
                    seen.add(key)
                    out.append(p)
        return out

    def _scan_backup_roots(self) -> list[Path]:
        return self._allowed_backup_roots()

    def _drop_empty_backup_roots(self) -> None:
        for root in self._scan_backup_roots():
            if not root.is_dir():
                continue
            try:
                next(root.iterdir())
            except StopIteration:
                try:
                    root.rmdir()
                except OSError as exc:
                    logger.warning("Failed to remove empty backups dir %s: %s", root, exc)
            except OSError:
                continue

    def cleanup_backups(self) -> None:
        """Remove overwrite-backup trees and clear deploy transaction."""
        for root in self._scan_backup_roots():
            if not root.exists():
                continue
            try:
                shutil.rmtree(root)
            except OSError as exc:
                logger.warning("Failed to remove backups dir %s: %s", root, exc)
        self.clear_transaction()

    # ------------------------------------------------------------------
    # Transaction file
    # ------------------------------------------------------------------

    def write_transaction(
        self,
        *,
        status: str,
        targets: list[str],
        backups: list[Mapping[str, Any]],
        mod_id: str = "",
        phase: str = "",
        journal: Mapping[str, Any] | None = None,
    ) -> Path:
        """Low-level wire sink. Prefer :func:`persist_lifecycle_transaction`."""
        from services.deploy_op_profile import timed_op

        path = transaction_path_for(self.managed)
        with timed_op("mkdir", path=str(path.parent)):
            path.parent.mkdir(parents=True, exist_ok=True)
        payload: dict[str, Any] = {
            "mod_id": str(mod_id or ""),
            "status": str(status or ""),
            "updated_at": _utc_now(),
            "targets": list(targets),
            "backups": [dict(item) for item in backups],
        }
        phase_s = str(phase or "").strip()
        if phase_s:
            payload["phase"] = phase_s
        if journal is not None:
            payload["journal"] = dict(journal)
        with timed_op("manifest_write", path=str(path), count=1):
            text = json.dumps(payload, ensure_ascii=False, indent=2)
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

    def snapshot_prior_manifest(self) -> str:
        """Backup existing ``deploy_manifest.json`` before re-deploy overwrites it."""
        from services.deploy_rules.manifest import manifest_path_for

        live = manifest_path_for(self.managed)
        if not live.is_file():
            return ""
        bak = live.with_name(".deploy_manifest.prev.json")
        shutil.copy2(live, bak)
        return str(bak)

    def restore_prior_manifest(self, backup_raw: str = "") -> bool:
        """Restore previous ``deploy_manifest.json`` if backed up during re-deploy."""
        from services.deploy_rules.manifest import manifest_path_for

        live = manifest_path_for(self.managed)
        bak = Path(backup_raw) if str(backup_raw or "").strip() else live.with_name(".deploy_manifest.prev.json")
        if not bak.is_file():
            return False
        os.replace(bak, live)
        return True

    def discard_prior_manifest(self, backup_raw: str = "") -> None:
        from services.deploy_rules.manifest import manifest_path_for

        live = manifest_path_for(self.managed)
        bak = Path(backup_raw) if str(backup_raw or "").strip() else live.with_name(".deploy_manifest.prev.json")
        try:
            if bak.is_file():
                bak.unlink()
        except OSError:
            pass

    def verify_manifest_matches_disk(
        self,
        manifest: DeployManifest | None,
        journal: FileChangeJournal | None = None,
    ) -> bool:
        """Return True iff every file in *manifest* exists on disk and matches stored hash."""
        if manifest is None or not manifest.files:
            return False
        for entry in manifest.files:
            raw_target = str(entry.target or "").strip()
            if not raw_target:
                return False
            tpath = Path(raw_target)
            if not tpath.is_file():
                return False
            expected = str(getattr(entry, "source_hash", "") or getattr(entry, "hash", "") or "").strip()
            if not expected and journal is not None:
                rec = journal.records.get(_norm_target(tpath))
                if rec is not None:
                    expected = str(rec.post_hash or "").strip()
            if expected:
                try:
                    if _file_sha256(tpath) != expected:
                        return False
                except OSError:
                    return False
        return True

    def clear_transaction(self) -> None:
        for info_name in (INFO_DIR_NAME, LEGACY_INFO_DIR_NAME):
            path = self.managed / info_name / TRANSACTION_FILENAME
            try:
                if path.is_file():
                    path.unlink()
            except OSError as exc:
                logger.warning("Failed to remove transaction %s: %s", path, exc)

    def load_transaction(self) -> dict[str, Any] | None:
        path = transaction_path_for(self.managed)
        if not path.is_file():
            return None
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            return None
        return data if isinstance(data, dict) else None

    def mark_deployed(self, prep: OverwritePrep, *, mod_id: str = "") -> None:
        """Commit transaction: mark deployed then clear txn file (success gate)."""
        from services.deploy_txn import log_txn_phase

        keep_paths = {
            str(b.path).replace("\\", "/")
            for b in prep.by_target.values()
            if b is not None and str(b.path or "").strip()
        }
        cur = resolve_from_transaction(self.load_transaction())
        persist_lifecycle_transaction(
            self,
            DeploymentLifecycleState.COMPLETED,
            current=None if cur is DeploymentLifecycleState.CREATED else cur,
            targets=list(prep.by_target.keys()),
            backups=[
                {
                    "target": t,
                    "path": b.path,
                    "hash": b.hash,
                    "created_at": b.created_at,
                }
                for t, b in prep.by_target.items()
                if b is not None
            ],
            mod_id=mod_id,
        )
        log_txn_phase(
            PHASE_COMMITTED,
            internal_id=str(self.internal_id or mod_id or ""),
            managed=self.managed,
        )
        # Successful deploy keeps referenced backups for undeploy; drop txn + orphans.
        journal = getattr(prep, "journal", None)
        if journal is not None:
            self.cleanup_txn_backups(journal.txn_id)
            self.discard_prior_manifest(getattr(journal, "prior_manifest_backup", ""))
        else:
            self.discard_prior_manifest()
        self.clear_transaction()
        self.prune_unreferenced_backups(keep_paths)

    def referenced_backup_paths(self) -> set[str]:
        """Relative backup paths still claimed by this Mod's deploy manifest."""
        keep: set[str] = set()
        man = load_manifest(self.managed)
        if man is None:
            return keep
        for entry in man.files:
            if entry.backup is None:
                continue
            raw = str(entry.backup.path or "").strip().replace("\\", "/")
            if raw:
                keep.add(raw)
        return keep

    def prune_unreferenced_backups(self, keep_relative: set[str]) -> None:
        """
        Delete overwrite-backup files not listed in *keep_relative*.

        Always unions paths still referenced by the active deploy manifest so a
        shared/stale keep set cannot drop a still-needed backup.
        """
        keep = {str(p).replace("\\", "/") for p in keep_relative}
        keep |= self.referenced_backup_paths()
        keep_resolved: set[str] = set()
        for raw in keep:
            try:
                resolved = self.resolve_backup_file(
                    ManifestBackupInfo(path=raw, hash="0")
                ).resolve()
            except (BackupIntegrityError, OSError):
                continue
            keep_resolved.add(str(resolved))
        for root in self._scan_backup_roots():
            if not root.is_dir():
                continue
            for path in root.iterdir():
                if not path.is_file():
                    continue
                try:
                    rel = self.relative_backup_path(path)
                except BackupIntegrityError:
                    rel = ""
                try:
                    resolved = str(path.resolve())
                except OSError:
                    resolved = str(path)
                if (rel and rel in keep) or resolved in keep_resolved:
                    continue
                try:
                    path.unlink()
                except OSError as exc:
                    logger.warning(
                        "Failed to prune orphan backup %s: %s", path, exc
                    )
        self._drop_empty_backup_roots()

    def validate_manifest_backups(self, manifest: DeployManifest) -> None:
        """Ensure every backup path belongs to this Mod's overwrite-backup store."""
        for entry in manifest.files:
            if entry.backup is None:
                continue
            self.resolve_backup_file(entry.backup)

    def _recover_interrupted_undeploy(
        self,
        txn: dict[str, Any],
        journal_raw: Mapping[str, Any],
    ) -> dict[str, Any]:
        """Recover an interrupted undeploy transaction deterministically."""
        from services.deploy_rules.manifest import delete_manifest
        from services.deployment_lifecycle import (
            TXN_APPLYING,
            TXN_DB_COMMITTED,
            TXN_MANIFEST_WRITTEN,
            TXN_PREPARED,
            TXN_RECOVERY_REQUIRED,
        )

        status = str(txn.get("status") or "").strip().lower()
        mod_id = str(txn.get("mod_id") or "")
        internal_id = str(journal_raw.get("internal_id") or "")
        targets = [str(t) for t in (txn.get("targets") or [])]
        restore_predecessors = [
            (str(item[0]), str(item[1]), str(item[2] or ""))
            for item in (journal_raw.get("restore_predecessors") or [])
            if isinstance(item, (list, tuple)) and len(item) >= 3
        ]
        restore_originals = [
            (str(item[0]), str(item[1]), str(item[2] or ""))
            for item in (journal_raw.get("restore_originals") or [])
            if isinstance(item, (list, tuple)) and len(item) >= 3
        ]
        unlink_targets = [str(t) for t in (journal_raw.get("unlink_targets") or [])]
        next_ledger_data = journal_raw.get("next_ledger_data")
        expected_b_hashes = dict(journal_raw.get("expected_b_hashes") or {})

        def _escalate(reason: str) -> dict[str, Any]:
            persist_lifecycle_transaction(
                self,
                DeploymentLifecycleState.RECOVERY_REQUIRED,
                targets=targets,
                backups=[],
                mod_id=mod_id,
                journal=journal_raw,
            )
            return {
                "action": "recovery_required",
                "status": TXN_RECOVERY_REQUIRED,
                "message": reason,
                "mod_id": mod_id,
                "internal_id": internal_id,
                "transaction": self.load_transaction(),
            }

        if status == TXN_RECOVERY_REQUIRED:
            return {
                "action": "recovery_required",
                "status": TXN_RECOVERY_REQUIRED,
                "message": "undeploy transaction requires manual recovery",
                "mod_id": mod_id,
                "internal_id": internal_id,
                "transaction": txn,
            }

        if status == TXN_PREPARED:
            for dst_str, exp_hash in expected_b_hashes.items():
                dst = Path(dst_str)
                if exp_hash:
                    if not dst.is_file() or _file_sha256(dst) != exp_hash:
                        return _escalate(f"pre-undeploy target mismatch: {dst_str}")
            self.clear_transaction()
            return {
                "action": "undeploy_rolled_back",
                "status": status,
                "mod_id": mod_id,
                "internal_id": internal_id,
            }

        if status == TXN_APPLYING:
            for src_str, _dst_str, exp_hash in restore_originals + restore_predecessors:
                src = Path(src_str)
                if not src.is_file() or (exp_hash and _file_sha256(src) != exp_hash):
                    return _escalate(f"undeploy recovery backup missing or corrupted: {src_str}")

            for dst_str in unlink_targets:
                dst = Path(dst_str)
                try:
                    if dst.is_file() or (dst.exists() and not dst.is_dir()):
                        dst.unlink()
                except OSError as exc:
                    return _escalate(f"undeploy unlink failed during recovery: {dst_str}: {exc}")

            for src_str, dst_str, exp_hash in restore_originals + restore_predecessors:
                dst = Path(dst_str)
                try:
                    dst.parent.mkdir(parents=True, exist_ok=True)
                    if dst.is_file() or (dst.exists() and not dst.is_dir()):
                        dst.unlink()
                    shutil.copy2(src_str, dst)
                    if exp_hash and _file_sha256(dst) != exp_hash:
                        return _escalate(f"undeploy restored hash mismatch: {dst_str}")
                except OSError as exc:
                    return _escalate(f"undeploy restore failed during recovery: {dst_str}: {exc}")

            if isinstance(next_ledger_data, dict):
                from services.deploy_ownership import restore_ledger_snapshot

                restore_ledger_snapshot(next_ledger_data)

            persist_lifecycle_transaction(
                self,
                DeploymentLifecycleState.MANIFEST_WRITTEN,
                current=DeploymentLifecycleState.APPLYING,
                targets=targets,
                backups=[],
                mod_id=mod_id,
                journal=journal_raw,
            )
            delete_manifest(self.managed)
            return {
                "action": "undeploy_forward_reconcile_required",
                "status": TXN_MANIFEST_WRITTEN,
                "mod_id": mod_id,
                "internal_id": internal_id,
            }

        if status == TXN_MANIFEST_WRITTEN:
            for dst_str in unlink_targets:
                dst = Path(dst_str)
                if dst.exists() and not dst.is_dir():
                    return _escalate(f"undeployed target still present on disk: {dst_str}")
            for _src_str, dst_str, exp_hash in restore_originals + restore_predecessors:
                dst = Path(dst_str)
                if not dst.is_file() or (exp_hash and _file_sha256(dst) != exp_hash):
                    return _escalate(f"restored target missing or hash mismatch: {dst_str}")
            if isinstance(next_ledger_data, dict):
                from services.deploy_ownership import restore_ledger_snapshot

                restore_ledger_snapshot(next_ledger_data)
            delete_manifest(self.managed)
            return {
                "action": "undeploy_forward_reconcile_required",
                "status": status,
                "mod_id": mod_id,
                "internal_id": internal_id,
            }

        if status == TXN_DB_COMMITTED:
            self.cleanup_backups()
            self.clear_transaction()
            return {
                "action": "undeploy_finalized_committed",
                "status": status,
                "ensure_db_not_deployed": True,
                "mod_id": mod_id,
                "internal_id": internal_id,
            }

        return _escalate(f"unrecognized undeploy transaction status: {status!r}")

    def recover_interrupted_transaction(
        self,
        *,
        auto_rollback: bool = True,
    ) -> dict[str, Any]:
        """
        Handle leftover ``deploy_transaction.json`` after a crash.

        - ``prepared`` / ``backup_done``: restore from txn backups (if
          *auto_rollback*) or mark ``failed`` for user attention.
        - ``failed``: leave in place; report ``needs_attention``.
        - ``deployed``: stale marker only → clear.
        - missing: ``none``.
        """
        txn = self.load_transaction()
        if not txn:
            return {"action": "none"}

        journal_raw = txn.get("journal")
        if isinstance(journal_raw, Mapping) and journal_raw.get("op") == "undeploy":
            return self._recover_interrupted_undeploy(txn, journal_raw)

        status = str(txn.get("status") or "").strip()
        try:
            state = resolve_from_transaction(txn, active_transaction=False)
        except Exception:  # noqa: BLE001 — keep compat for corrupt wire values
            return {
                "action": "needs_attention",
                "status": status or "unknown",
                "message": f"unrecognized transaction status: {status!r}",
                "transaction": txn,
            }

        if state is DeploymentLifecycleState.COMPLETED:
            journal = FileChangeJournal.from_dict(txn.get("journal"))
            if journal is not None:
                self.cleanup_txn_backups(journal.txn_id)
                self.discard_prior_manifest(journal.prior_manifest_backup)
            else:
                self.discard_prior_manifest()
            self.clear_transaction()
            return {
                "action": "cleared_stale_deployed_marker",
                "status": status,
                "ensure_db_deployed": True,
                "mod_id": str(txn.get("mod_id") or ""),
            }

        if state is DeploymentLifecycleState.DB_COMMITTED:
            journal = FileChangeJournal.from_dict(txn.get("journal"))
            if journal is not None:
                self.cleanup_txn_backups(journal.txn_id)
                self.discard_prior_manifest(journal.prior_manifest_backup)
            else:
                self.discard_prior_manifest()
            self.clear_transaction()
            return {
                "action": "finalized_committed",
                "status": status,
                "ensure_db_deployed": True,
                "mod_id": str(txn.get("mod_id") or ""),
            }

        if state is DeploymentLifecycleState.MANIFEST_WRITTEN:
            journal = FileChangeJournal.from_dict(txn.get("journal"))
            man = load_manifest(self.managed)
            if self.verify_manifest_matches_disk(man, journal=journal):
                return {
                    "action": "forward_reconcile_required",
                    "status": status,
                    "mod_id": str(txn.get("mod_id") or ""),
                    "deploy_path": str(getattr(man, "target", "") or ""),
                    "deploy_time": str(getattr(man, "deploy_time", "") or ""),
                }
            # Manifest and disk disagree: do not destroy either; escalate to RECOVERY_REQUIRED.
            persist_lifecycle_transaction(
                self,
                DeploymentLifecycleState.RECOVERY_REQUIRED,
                current=state,
                targets=[str(t) for t in (txn.get("targets") or [])],
                backups=list(txn.get("backups") or []),
                mod_id=str(txn.get("mod_id") or ""),
                journal=txn.get("journal") if isinstance(txn.get("journal"), Mapping) else None,
            )
            return {
                "action": "recovery_required",
                "status": TXN_RECOVERY_REQUIRED,
                "message": "manifest and disk files disagree — awaiting user recovery",
                "transaction": self.load_transaction(),
            }

        if state is DeploymentLifecycleState.RECOVERY_REQUIRED:
            return {
                "action": "recovery_required",
                "status": status,
                "message": "deploy_transaction.json marked recovery_required — awaiting user",
                "transaction": txn,
            }

        if state is DeploymentLifecycleState.FAILED:
            return {
                "action": "needs_attention",
                "status": status,
                "message": "deploy_transaction.json marked failed — awaiting user",
                "transaction": txn,
            }

        if state is not DeploymentLifecycleState.ROLLBACK_REQUIRED:
            return {
                "action": "needs_attention",
                "status": status or "unknown",
                "message": f"unrecognized transaction status: {status!r}",
                "transaction": txn,
            }

        if not auto_rollback:
            persist_lifecycle_transaction(
                self,
                DeploymentLifecycleState.FAILED,
                current=state,
                targets=[str(t) for t in (txn.get("targets") or [])],
                backups=list(txn.get("backups") or []),
                mod_id=str(txn.get("mod_id") or ""),
            )
            return {
                "action": "marked_failed",
                "status": TXN_FAILED,
                "message": "interrupted deploy marked failed (auto_rollback=False)",
            }

        # Rebuild prep from transaction and roll back
        prep = OverwritePrep(
            managed=self.managed,
            journal=FileChangeJournal.from_dict(txn.get("journal")),
        )
        for target_key in txn.get("targets") or []:
            prep.by_target[str(target_key)] = None
        for item in txn.get("backups") or []:
            if not isinstance(item, Mapping):
                continue
            target_key = str(item.get("target") or "").strip()
            path = str(item.get("path") or "").strip()
            if not target_key or not path:
                continue
            prep.by_target[target_key] = ManifestBackupInfo(
                path=path,
                hash=str(item.get("hash") or ""),
                created_at=str(item.get("created_at") or ""),
            )
        try:
            self.rollback(prep)
            from services.deploy_txn import (
                compose_recover_deploy_error,
                log_txn_phase,
                unregister_active_deploy_transaction,
            )

            log_txn_phase(
                PHASE_ROLLBACK,
                internal_id=str(self.internal_id or txn.get("mod_id") or ""),
                managed=self.managed,
                extra=f"from_status={status} lifecycle={state.value}",
            )
            unregister_active_deploy_transaction(self.managed)
            journal = prep.journal
            if journal is not None and journal.rollback_conflicts:
                persist_lifecycle_transaction(
                    self,
                    DeploymentLifecycleState.RECOVERY_REQUIRED,
                    current=DeploymentLifecycleState.FAILED,
                    targets=list(prep.by_target.keys()),
                    backups=list(txn.get("backups") or []),
                    mod_id=str(txn.get("mod_id") or ""),
                    journal=journal.to_dict(),
                )
                return {
                    "action": "recovery_required",
                    "status": TXN_RECOVERY_REQUIRED,
                    "message": "rollback encountered externally modified files — awaiting user",
                    "conflicts": list(journal.rollback_conflicts),
                    "transaction": self.load_transaction(),
                }
            redeploy_restored = False
            if journal is not None and journal.is_redeploy and journal.prior_deploy_status == "deployed":
                self.restore_prior_manifest(journal.prior_manifest_backup)
                if load_manifest(self.managed) is not None:
                    redeploy_restored = True
                    self.clear_transaction()
            return {
                "action": "rolled_back",
                "status": status,
                "lifecycle": DeploymentLifecycleState.ROLLED_BACK.value,
                "message": compose_recover_deploy_error(""),
                "redeploy_restored": redeploy_restored,
                "prior_deploy_status": journal.prior_deploy_status if journal is not None else "",
                "prior_deploy_path": journal.prior_deploy_path if journal is not None else "",
                "prior_deploy_time": journal.prior_deploy_time if journal is not None else "",
            }
        except BackupRestoreError as exc:
            return {
                "action": "needs_attention",
                "status": TXN_FAILED,
                "message": str(exc),
                "failures": list(exc.failures),
                "transaction": self.load_transaction(),
            }


__all__ = (
    "BACKUPS_DIRNAME",
    "DEPLOY_BACKUP_DIR_NAME",
    "TRANSACTION_FILENAME",
    "TXN_BACKUP_DONE",
    "TXN_DEPLOYED",
    "TXN_FAILED",
    "TXN_PREPARED",
    "BackupIntegrityError",
    "BackupManager",
    "BackupRestoreError",
    "OverwritePrep",
    "transaction_path_for",
)
