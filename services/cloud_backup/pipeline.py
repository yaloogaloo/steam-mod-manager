"""Game backup execution through the Stage 1 slot and Drive transfer engine."""

from contextlib import closing
import errno
import logging
from pathlib import Path
import shutil
import sqlite3
from tempfile import TemporaryDirectory
from threading import Lock
import time

from services.business_resources import checked_resource_path
from services.mutation_context import assert_mutation_allowed

from .archive_v2 import ArchiveError, build_archive, load_archive, restore_archive, restore_scratch
from .assets import inventory, stable_key
from .batch_store import BLOCK_CODES, TASK_ERROR_CODES, BatchError, task_needs_rearchive
from .cloud_auth import CloudAuthRequired, CloudCancelled, CloudError
from .google_drive import RetryUpload
from .repository_v2 import GameRepository, TransferBlocked, safe_drive_label


log = logging.getLogger(__name__)


def _failure_detail(exc):
    code = str(getattr(exc, "code", "") or "")
    text = " ".join(str(exc).split())
    if not text or text == code:
        return ""
    return text


def _block_code(error):
    code = getattr(error, "code", None)
    if code in BLOCK_CODES:
        return code
    if isinstance(error, CloudAuthRequired):
        return "AUTH_REQUIRED"
    if isinstance(error, RetryUpload):
        return "NETWORK_UNAVAILABLE"
    if isinstance(error, OSError) and error.errno == errno.ENOSPC:
        return "DISK_BUDGET_EXHAUSTED"
    return None


class GameBackupEngine:
    def __init__(self, scheduler, resources, drive_factory, vault, *, shutdown_requested=None):
        self.scheduler = scheduler
        self.store = scheduler.store
        self.resources = resources
        self.library = resources.path("mod")
        self.work = resources.path("_tmp/g23")
        self.drive_factory = drive_factory
        self.vault = vault
        self._shutdown_requested = shutdown_requested if callable(shutdown_requested) else (lambda: False)
        self._drive_lock = Lock()
        self._active_drive = None
        assert_mutation_allowed(self.work, self.library, self.store.path)
        self.work.mkdir(parents=True, exist_ok=True)
        self.store.enable_pipeline()

    def _set_active_drive(self, drive):
        with self._drive_lock:
            self._active_drive = drive

    def _clear_active_drive(self, drive):
        with self._drive_lock:
            if self._active_drive is drive:
                self._active_drive = None

    def abort_active_network(self):
        with self._drive_lock:
            drive = self._active_drive
        if drive is not None:
            abort = getattr(drive, "abort", None)
            if callable(abort):
                abort()
            else:
                try:
                    drive.session.close()
                except Exception:
                    pass

    def run_next(self, account):
        """Execute one queued game batch. Returns None while the slot is busy."""
        if self._shutdown_requested():
            return None
        run = self.scheduler.claim_next(account)
        if run is None:
            return None
        drive = None
        next_check = 0.0
        next_heartbeat = 0.0
        stopping = False

        def cancelled():
            nonlocal next_check, next_heartbeat, stopping
            if self._shutdown_requested():
                stopping = True
                return True
            now = time.monotonic()
            if now >= next_check:
                stopping = bool(run.stop_requested())
                next_check = now + min(.2, run.lease_seconds / 4)
            if now >= next_heartbeat and not stopping:
                run.heartbeat()
                next_heartbeat = now + min(5, run.lease_seconds / 3)
            return stopping

        with run:
            try:
                drive = self.drive_factory(account, cancelled)
                drive.cancelled = cancelled
                self._set_active_drive(drive)
                if self._shutdown_requested():
                    raise CloudCancelled("应用正在关闭，已暂停云端任务。")
                remote = GameRepository(drive, self.vault, account, run.intent, self.work)
                self._execute(run, remote, cancelled)
            except CloudCancelled:
                if run.active:
                    if self._shutdown_requested():
                        self.store.request_stop(
                            run.account, run.batch_id, cancel=False, error_code="APP_SHUTDOWN"
                        )
                        run.checkpoint()
                    elif run.checkpoint():
                        self.store.request_stop(run.account, run.batch_id)
                        run.checkpoint()
            except BatchError as exc:
                if exc.code != "INVALID_STATE" or not run.active or not (run.stop_requested() or self._shutdown_requested()):
                    raise
                if self._shutdown_requested():
                    self.store.request_stop(
                        run.account, run.batch_id, cancel=False, error_code="APP_SHUTDOWN"
                    )
                run.checkpoint()
            except (CloudError, TransferBlocked, ArchiveError, OSError) as exc:
                if run.active:
                    if self._shutdown_requested():
                        self.store.request_stop(
                            run.account, run.batch_id, cancel=False, error_code="APP_SHUTDOWN"
                        )
                        run.checkpoint()
                    else:
                        run.block(_block_code(exc) or "MANIFEST_FAILED", getattr(exc, "retry_after", None))
            finally:
                if drive is not None:
                    self._clear_active_drive(drive)
                    drive.cancelled = lambda: False
                    try:
                        drive.session.close()
                    except (AttributeError, OSError):
                        log.warning("游戏备份会话未正常关闭")
        batch = self.store.batch(run.batch_id)
        if batch["state"] == "CANCELLED":
            self._clean_cancelled(batch)
        return batch

    def _lookup_game_name(self, app_id) -> str:
        try:
            with closing(sqlite3.connect(self.resources.db.db_path.as_uri() + "?mode=ro", uri=True)) as conn:
                row = conn.execute("SELECT name FROM games WHERE app_id = ?", (app_id,)).fetchone()
                return str(row[0] or "") if row else ""
        except sqlite3.Error:
            return ""

    def _lookup_mod_name(self, mod_id) -> str:
        try:
            with closing(sqlite3.connect(self.resources.db.db_path.as_uri() + "?mode=ro", uri=True)) as conn:
                row = conn.execute(
                    "SELECT COALESCE(NULLIF(TRIM(display_name), ''), NULLIF(TRIM(title), ''), '') FROM mods WHERE mod_id = ?",
                    (mod_id,),
                ).fetchone()
                return str(row[0] or "") if row else ""
        except sqlite3.Error:
            return ""

    def _lookup_mod_names_by_uuid(self) -> dict[str, str]:
        result: dict[str, str] = {}
        try:
            with closing(sqlite3.connect(self.resources.db.db_path.as_uri() + "?mode=ro", uri=True)) as conn:
                rows = conn.execute(
                    "SELECT internal_id, COALESCE(NULLIF(TRIM(display_name), ''), NULLIF(TRIM(title), ''), '') FROM mods"
                ).fetchall()
                for uid, name in rows:
                    if uid and name:
                        result[str(uid)] = str(name)
                        result[str(uid).lower()] = str(name)
        except sqlite3.Error:
            pass
        return result

    def _execute(self, run, remote, cancelled):
        batch = self.store.batch(run.batch_id)
        game_name = self._lookup_game_name(batch["local_game_id"])
        while run.active:
            task = run.next_task()
            if task is None:
                break
            try:
                self._backup_mod(run, batch, task, remote, cancelled, game_name=game_name)
            except (CloudError, TransferBlocked, ArchiveError, OSError) as exc:
                if isinstance(exc, CloudCancelled) or _block_code(exc):
                    raise
                code = getattr(exc, "code", "MOD_FAILED")
                if code not in TASK_ERROR_CODES:
                    code = "MOD_FAILED"
                if code == "VERIFY_FAILED":
                    run.archive_record(task["task_id"], None, "INVALID")
                    self._remove_staging(self._local_archive_id(batch, task))
                run.fail_task(task["task_id"], code, _failure_detail(exc))
        if not run.active:
            return
        run.begin_manifest()
        remote.upsert_game_metadata(batch["game_key"], game_name=game_name, app_id=batch["local_game_id"])
        # Remote damage discovered during commit invalidates only that task.
        # Rebuild the next manifest from the durable rows before retrying.
        while True:
            try:
                ref = remote.publish_manifest(batch, self._tasks(run.batch_id), game_name=game_name)
                break
            except CloudError as exc:
                task_id = getattr(exc, "task_id", None)
                if not task_id or _block_code(exc):
                    raise
                code = getattr(exc, "code", "REMOTE_VERIFY_FAILED")
                run.invalidate_version(task_id, code if code in TASK_ERROR_CODES else "REMOTE_VERIFY_FAILED")
        run.finish(ref)

    def _tasks(self, batch_id):
        cursor = 0
        while rows := self.store.tasks(batch_id, after=cursor, limit=200):
            yield from rows
            cursor = rows[-1]["task_id"]

    @staticmethod
    def _local_archive_id(batch, task):
        return stable_key("v2-stage", batch["account_key"], batch["batch_id"], task["task_id"])[:32]

    def _backup_mod(self, run, batch, task, remote, cancelled, *, game_name=""):
        task_id = task["task_id"]
        archive_id = self._local_archive_id(batch, task)
        identity = {"game_key": task["game_key"], "source_revision": task["source_revision"]}
        mod_name = self._lookup_mod_name(task["mod_id"])

        def phase(value):
            if cancelled():
                raise CloudCancelled("游戏备份已暂停或取消。")
            run.phase(task_id, value)

        # Verification is persisted before independently reading any sealed bytes.
        # New archives call on_verify after their .part write.
        sealed_path = checked_resource_path(self.work, self.work / f"{archive_id}.zip")
        sealed = None
        if sealed_path.exists():
            try:
                if sealed_path.stat().st_size <= 0:
                    raise ArchiveError("ARCHIVE_INVALID", "Sealed archive is empty.")
                sealed = load_archive(self.work, archive_id, mod_uuid=task["mod_uuid"],
                                      cancelled=cancelled, **identity)
                if sealed is None:
                    raise ArchiveError("ARCHIVE_INVALID", "The sealed archive has no verified index.")
            except CloudCancelled:
                raise
            except ArchiveError:
                # A zero-byte, corrupt, or ARCHIVE_INVALID cache must not fail
                # the attempt. Drop it and pack again from the Mod directory.
                run.archive_record(task_id, None, "INVALID")
                self._remove_staging(archive_id)
                sealed = None
        if sealed is not None:
            phase("VERIFYING")
        else:
            mods = inventory(self.resources.db, self.library, app_id=batch["local_game_id"],
                             selected=(task["mod_uuid"],), cancelled=cancelled, for_archive=True)
            if len(mods) != 1:
                run.fail_task(task_id, "MISSING_RESOURCE")
                return
            phase("PACKAGING")
            sealed = build_archive(mods[0], self.work, archive_id, cancelled=cancelled,
                                   on_verify=lambda: phase("VERIFYING"), **identity)
        run.archive_record(task_id, sealed)
        phase("UPLOADING")
        from services.cloud_metadata_sync import metadata_yields_to_backup
        last_update = 0.0
        pending = 0

        def progress(value):
            nonlocal last_update, pending
            pending = value
            now = time.monotonic()
            if now - last_update >= 0.4 or value == sealed.archive_bytes:
                run.progress(task_id, value)
                last_update = now

        def remote_verifying():
            run.progress(task_id, pending)
            phase("REMOTE_VERIFYING")

        try:
            with metadata_yields_to_backup():
                committed = remote.publish_mod(
                    task, sealed, on_remote_verify=remote_verifying,
                    on_commit=lambda: phase("COMMITTING"), progress=progress,
                    game_name=game_name, mod_name=mod_name,
                )
        except CloudCancelled:
            if pending > 0:
                try:
                    run.progress(task_id, pending)
                except BatchError:
                    pass
            raise
        remote.upsert_mod_metadata(
            task["game_key"], task["mod_uuid"],
            mod_name=mod_name, game_name=game_name, app_id=batch["local_game_id"],
        )
        if run.complete_transfer(
            task_id, committed["receipt_id"], sealed.archive_sha256,
            archive_drive_id=committed.get("archive_id", ""),
        ) == "COMPLETED":
            try:
                from .freshness import record_backed_up_token
                record_backed_up_token(self.resources, task["mod_id"])
            except Exception:
                log.exception("cloud backup fingerprint was not recorded for mod %s", task["mod_id"])
            if self._remove_staging(archive_id):
                run.archive_record(task_id, None, "RELEASED")

    def retry_failed(self, account, batch_id, *, task_ids=None):
        """Queue failed tasks on the same path as a single-row retry.

        ``ARCHIVE_INVALID``, ``ERROR`` and any other row that cannot reuse a
        sealed archive drop their local cache first, then pack and upload again.
        A batch that is already queued or running keeps that state and gains
        PENDING rows.
        """
        targets = self.store.failed_retry_targets(account, batch_id, task_ids)
        batch = self.store.batch(batch_id)
        for task in targets:
            if (
                task_needs_rearchive(task, archives_enabled=True)
                or task.get("task_state") in ("ERROR", "ARCHIVE_INVALID")
                or task.get("error_code") == "ARCHIVE_INVALID"
            ):
                self._remove_staging(self._local_archive_id(batch, task))
        self.store.resume(account, batch_id, retry_failed=True, task_ids=task_ids)

    def cancel_task(self, account, batch_id, task_id):
        """Cancel a single queued or active task and clean up its local staging."""
        batch = self.store.batch(batch_id)
        task = self.store.cancel_task(account, batch_id, int(task_id))
        if batch and task:
            self._remove_staging(self._local_archive_id(batch, task))
        return task

    def _remove_staging(self, archive_id):
        removed = True
        for suffix in (".zip", ".json", ".part", ".json.part"):
            path = checked_resource_path(self.work, self.work / (archive_id + suffix))
            assert_mutation_allowed(path)
            try:
                path.unlink(missing_ok=True)
            except OSError:
                removed = False
                log.warning("备份暂存件无法释放，保留于隔离工作目录")
        return removed

    def _clean_cancelled(self, batch):
        cancelled_ids = []
        for task in self._tasks(batch["batch_id"]):
            if task["task_state"] == "CANCELLED":
                self._remove_staging(self._local_archive_id(batch, task))
                cancelled_ids.append(task["task_id"])
        if cancelled_ids:
            self.store.mark_archives_invalid(batch["batch_id"], cancelled_ids)

    def _read_remote(self, account):
        if self._shutdown_requested():
            raise CloudCancelled("应用正在关闭，已中止云端读取。")
        drive = self.drive_factory(account, self._shutdown_requested)
        drive.cancelled = self._shutdown_requested
        self._set_active_drive(drive)
        try:
            return drive, GameRepository(drive, self.vault, account, self._read_only_journal, self.work)
        except BaseException:
            self._clear_active_drive(drive)
            drive.session.close()
            raise

    @staticmethod
    def _read_only_journal(key, updates=None):
        if updates is not None:
            raise PermissionError("备份历史查询不允许提交云端对象意图。")
        return {}

    def history(self, account, game_key):
        drive, remote = self._read_remote(account)
        try:
            return [{**row, "recoverability": "UNVERIFIED"} for row in remote.list_manifests(game_key)]
        finally:
            self._clear_active_drive(drive)
            drive.session.close()

    def manifest(self, account, game_key, manifest_id):
        drive, remote = self._read_remote(account)
        try:
            return remote.read_manifest(game_key, manifest_id)
        finally:
            self._clear_active_drive(drive)
            drive.session.close()

    def open_completed_archive(self, account, mod_id, mod_uuid, mod_name):
        """Download the newest sealed backup into a temp tree and yield it.

        The caller deploys from the yielded directory. The tree is removed
        afterwards, and ``.info`` is not written into that tree.
        """
        from contextlib import contextmanager
        from tempfile import mkdtemp

        ref = self.store.latest_completed_receipt(account, mod_uuid)
        if not ref:
            raise CloudError("该 Mod 没有可部署的云端归档。")

        @contextmanager
        def _open():
            workspace = Path(mkdtemp(prefix=f"smm_deploy_{int(mod_id)}_", dir=self.work))
            assert_mutation_allowed(workspace)
            drive, remote = self._read_remote(account)
            try:
                staged = workspace / "archive.zip"
                receipt = remote.download_version(
                    ref["game_key"], mod_uuid, ref["version_ref"], staged,
                )
                archive = receipt["archive"]
                payload = workspace / "payload"
                payload.mkdir(parents=True, exist_ok=True)
                target = payload / str(mod_name or mod_id)
                restore_scratch(
                    staged,
                    archive["manifest"],
                    target,
                    expected_sha256=archive["sha256"],
                    omit_metadata=True,
                )
                yield target
            finally:
                self._clear_active_drive(drive)
                drive.session.close()
                shutil.rmtree(workspace, ignore_errors=True)

        return _open()

    def restore_version(self, account, game_key, mod_uuid, receipt_id, target):
        from .current_index import has_current

        if has_current(self.resources.db, mod_uuid):
            raise CloudError('此 Mod 使用当前正式资产恢复。')
        target = Path(target).absolute()
        assert_mutation_allowed(target)
        if target.resolve().is_relative_to(self.library.resolve()):
            raise PermissionError("恢复目标必须是独立目录。")
        drive, remote = self._read_remote(account)
        try:
            with TemporaryDirectory(prefix="r", dir=self.work) as directory:
                staged = Path(directory) / "archive.zip"
                receipt = remote.download_version(game_key, mod_uuid, receipt_id, staged)
                archive = receipt["archive"]
                return restore_archive(staged, archive["manifest"], target, expected_sha256=archive["sha256"])
        finally:
            self._clear_active_drive(drive)
            drive.session.close()

    def restore_batch(
        self,
        *,
        account: str,
        game_key: str,
        batch_id: str = "",
        manifest_ref: str = "",
        target_dir: Path | str,
        overwrite: bool = False,
    ) -> dict:
        target_root = Path(target_dir).absolute()
        assert_mutation_allowed(target_root)
        if target_root.resolve().is_relative_to(self.library.resolve()):
            raise PermissionError("恢复目标必须是独立目录。")

        entries = []
        resolved_batch_id = str(batch_id or "")
        if resolved_batch_id:
            rows = self.store.batch_detail_tasks(resolved_batch_id)
            entries = [
                {
                    "mod_uuid": r["mod_uuid"],
                    "mod_name": r.get("mod_name") or r["mod_uuid"],
                    "version_ref": r["version_ref"],
                }
                for r in rows
                if r.get("task_state") in ("COMPLETED", "SKIPPED") and r.get("version_ref")
            ]
        if not entries and manifest_ref:
            manifest = self.manifest(account, game_key, manifest_ref)
            resolved_batch_id = resolved_batch_id or str(manifest.get("batch_id") or "")
            mod_names = self._lookup_mod_names_by_uuid()
            for item in manifest.get("tasks") or ():
                if item.get("task_state") in ("COMPLETED", "SKIPPED") and item.get("version_ref"):
                    uid = str(item["mod_uuid"])
                    entries.append({
                        "mod_uuid": uid,
                        "mod_name": mod_names.get(uid) or mod_names.get(uid.lower()) or uid,
                        "version_ref": str(item["version_ref"]),
                    })
        if not resolved_batch_id and not manifest_ref:
            raise ValueError("batch_id or manifest_ref is required")

        from .current_index import statuses

        indexed = statuses(self.resources.db, (item['mod_uuid'] for item in entries))
        if any(item['published'] for item in indexed.values()):
            return {"ok": False, "code": "BATCH_CONTAINS_CURRENT_ASSETS",
                    "batch_id": resolved_batch_id, "target_dir": str(target_root)}

        planned = []
        for entry in entries:
            uid = entry["mod_uuid"]
            mname = entry["mod_name"] or uid
            label = safe_drive_label(mname) or safe_drive_label(uid) or uid[:16]
            dest = target_root / f"{label}--{uid[:8]}"
            planned.append((entry, dest))

        if not overwrite:
            conflicts = []
            for entry, dest in planned:
                if dest.exists() and (not dest.is_dir() or any(dest.iterdir())):
                    conflicts.append({
                        "mod_uuid": entry["mod_uuid"],
                        "mod_name": entry["mod_name"],
                        "target_path": str(dest),
                    })
            if conflicts:
                return {
                    "ok": False,
                    "code": "RESTORE_CONFLICT",
                    "conflicts": conflicts,
                    "batch_id": resolved_batch_id,
                    "target_dir": str(target_root),
                }

        target_root.mkdir(parents=True, exist_ok=True)
        items = []
        restored_count = 0
        failed_count = 0
        for entry, dest in planned:
            try:
                from uuid import uuid4

                with TemporaryDirectory(prefix=".smm-restore-", dir=target_root) as folder:
                    staged = self.restore_version(
                        account, game_key, entry["mod_uuid"], entry["version_ref"], Path(folder) / "payload"
                    )
                    previous = None
                    if dest.exists():
                        assert_mutation_allowed(dest)
                        if not overwrite and (not dest.is_dir() or any(dest.iterdir())):
                            raise CloudError('恢复目标在下载期间发生变化。')
                        previous = dest.with_name('.smm-previous-' + uuid4().hex)
                        dest.rename(previous)
                    try:
                        staged.rename(dest)
                    except OSError:
                        if previous is not None and not dest.exists():
                            previous.rename(dest)
                        raise
                    if previous is not None:
                        if previous.is_dir():
                            shutil.rmtree(previous)
                        else:
                            previous.unlink()
                restored_count += 1
                items.append({
                    "mod_uuid": entry["mod_uuid"],
                    "mod_name": entry["mod_name"],
                    "version_ref": entry["version_ref"],
                    "ok": True,
                    "target_path": str(dest),
                })
            except CloudCancelled:
                raise
            except Exception as exc:
                failed_count += 1
                items.append({
                    "mod_uuid": entry["mod_uuid"],
                    "mod_name": entry["mod_name"],
                    "version_ref": entry["version_ref"],
                    "ok": False,
                    "target_path": str(dest),
                    "error": str(exc),
                })

        return {
            "ok": failed_count == 0,
            "batch_id": resolved_batch_id,
            "restored_count": restored_count,
            "failed_count": failed_count,
            "items": items,
            "target_dir": str(target_root),
        }
