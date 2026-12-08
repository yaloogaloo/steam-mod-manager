"""Game backup execution through the Stage 1 slot and Drive transfer engine."""

import errno
import logging
from pathlib import Path
from tempfile import TemporaryDirectory
import time

from services.business_resources import checked_resource_path
from services.mutation_context import assert_mutation_allowed

from .archive_v2 import ArchiveError, build_archive, load_archive, restore_archive
from .assets import inventory, stable_key
from .batch_store import BLOCK_CODES, TASK_ERROR_CODES, BatchError
from .cloud_auth import CloudAuthRequired, CloudCancelled, CloudError
from .google_drive import RetryUpload
from .repository_v2 import GameRepository, TransferBlocked


log = logging.getLogger(__name__)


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
    def __init__(self, scheduler, resources, drive_factory, vault):
        self.scheduler = scheduler
        self.store = scheduler.store
        self.resources = resources
        self.library = resources.path("mod")
        self.work = resources.path("_tmp/g23")
        self.drive_factory = drive_factory
        self.vault = vault
        if assert_mutation_allowed(self.work, self.library, self.store.path).mode != "test":
            raise PermissionError("游戏级备份仅可在隔离环境运行。")
        self.work.mkdir(parents=True, exist_ok=True)
        self.store.enable_pipeline()

    def run_next(self, account):
        """Execute one queued game batch. Returns None while the slot is busy."""
        run = self.scheduler.claim_next(account)
        if run is None:
            return None
        drive = None
        next_check = 0.0
        next_heartbeat = 0.0
        stopping = False

        def cancelled():
            nonlocal next_check, next_heartbeat, stopping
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
                remote = GameRepository(drive, self.vault, account, run.intent, self.work)
                self._execute(run, remote, cancelled)
            except CloudCancelled:
                if run.active and run.checkpoint():
                    self.store.request_stop(run.account, run.batch_id)
                    run.checkpoint()
            except BatchError as exc:
                if exc.code != "INVALID_STATE" or not run.active or not run.stop_requested():
                    raise
                run.checkpoint()
            except (CloudError, TransferBlocked, ArchiveError, OSError) as exc:
                if run.active:
                    run.block(_block_code(exc) or "MANIFEST_FAILED", getattr(exc, "retry_after", None))
            finally:
                if drive is not None:
                    try:
                        drive.session.close()
                    except (AttributeError, OSError):
                        log.warning("游戏备份会话未正常关闭")
        batch = self.store.batch(run.batch_id)
        if batch["state"] == "CANCELLED":
            self._clean_cancelled(batch)
        return batch

    def _execute(self, run, remote, cancelled):
        batch = self.store.batch(run.batch_id)
        while run.active:
            task = run.next_task()
            if task is None:
                break
            try:
                self._backup_mod(run, batch, task, remote, cancelled)
            except (CloudError, TransferBlocked, ArchiveError, OSError) as exc:
                if isinstance(exc, CloudCancelled) or _block_code(exc):
                    raise
                code = getattr(exc, "code", "MOD_FAILED")
                if code == "VERIFY_FAILED":
                    run.archive_record(task["task_id"], None, "INVALID")
                    self._remove_staging(self._local_archive_id(batch, task))
                run.fail_task(task["task_id"], code if code in TASK_ERROR_CODES else "MOD_FAILED")
        if not run.active:
            return
        run.begin_manifest()
        # Remote damage discovered during commit invalidates only that task.
        # Rebuild the next manifest from the durable rows before retrying.
        while True:
            try:
                ref = remote.publish_manifest(batch, self._tasks(run.batch_id))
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

    def _backup_mod(self, run, batch, task, remote, cancelled):
        task_id = task["task_id"]
        archive_id = self._local_archive_id(batch, task)
        identity = {"game_key": task["game_key"], "source_revision": task["source_revision"]}

        def phase(value):
            if cancelled():
                raise CloudCancelled("游戏备份已暂停或取消。")
            run.phase(task_id, value)

        # Verification is persisted before independently reading any sealed bytes.
        # New archives call on_verify after their .part write.
        sealed_path = checked_resource_path(self.work, self.work / f"{archive_id}.zip")
        if sealed_path.exists():
            phase("VERIFYING")
            try:
                sealed = load_archive(self.work, archive_id, mod_uuid=task["mod_uuid"],
                                      cancelled=cancelled, **identity)
                if sealed is None:
                    raise ArchiveError("VERIFY_FAILED", "The sealed archive has no verified index.")
            except ArchiveError:
                run.archive_record(task_id, None, "INVALID")
                self._remove_staging(archive_id)
                raise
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
        last_update = 0.0
        pending = 0

        def progress(value):
            nonlocal last_update, pending
            pending = value
            now = time.monotonic()
            if now - last_update >= 1 or value == sealed.archive_bytes:
                run.progress(task_id, value)
                last_update = now

        def remote_verifying():
            run.progress(task_id, pending)
            phase("REMOTE_VERIFYING")

        committed = remote.publish_mod(task, sealed, on_remote_verify=remote_verifying,
                                       on_commit=lambda: phase("COMMITTING"), progress=progress)
        if run.complete_transfer(task_id, committed["receipt_id"], sealed.archive_sha256) == "COMPLETED":
            if self._remove_staging(archive_id):
                run.archive_record(task_id, None, "RELEASED")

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
        for task in self._tasks(batch["batch_id"]):
            if task["task_state"] == "CANCELLED":
                self._remove_staging(self._local_archive_id(batch, task))

    def _read_remote(self, account):
        drive = self.drive_factory(account, lambda: False)
        try:
            return drive, GameRepository(drive, self.vault, account, self._read_only_journal, self.work)
        except BaseException:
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
            drive.session.close()

    def manifest(self, account, game_key, manifest_id):
        drive, remote = self._read_remote(account)
        try:
            return remote.read_manifest(game_key, manifest_id)
        finally:
            drive.session.close()

    def restore_version(self, account, game_key, mod_uuid, receipt_id, target):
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
            drive.session.close()
