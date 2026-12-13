"""Single local execution slot with a process-lifetime OS fence."""

import errno
import math
import os
from threading import RLock

from services.mutation_context import assert_mutation_allowed

from .batch_store import BLOCK_CODES, TASK_ERROR_CODES, BatchError


def _try_fence(path):
    """Keep this handle open until the durable slot is released.

    Windows byte-range locks may extend beyond EOF. The file is never unlinked,
    so independent processes always contend on the same underlying file.
    """
    assert_mutation_allowed(path)
    handle = path.open("a+b")
    try:
        if os.name == "nt":
            import msvcrt

            handle.seek(0)
            msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
        else:
            import fcntl

            fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError as exc:
        handle.close()
        if exc.errno in (errno.EACCES, errno.EAGAIN):
            return None
        raise
    return handle


class Scheduler:
    def __init__(self, store, *, lease_seconds=30.0):
        if not math.isfinite(lease_seconds) or lease_seconds <= 0:
            raise ValueError("lease_seconds must be positive and finite")
        self.store = store
        self.lease_seconds = lease_seconds

    def claim_next(self, account):
        # A hung process may hold the fence after expiry. That is intentional:
        # no other worker may run while the original process can still write.
        fence = _try_fence(self.store.root / "scheduler-v2.lock")
        if fence is None:
            return None
        try:
            claim = self.store._claim(account, self.lease_seconds)
            if claim:
                return Run(self.store, account, *claim, fence, self.lease_seconds)
        except BaseException:
            fence.close()
            raise
        fence.close()
        return None


class Run:
    def __init__(self, store, account, batch_id, epoch, fence, lease_seconds):
        self.store = store
        self.account = account
        self.batch_id = batch_id
        self.epoch = epoch
        self.lease_seconds = lease_seconds
        self._fence = fence
        self._lock = RLock()

    def __enter__(self):
        return self

    def __exit__(self, *_):
        with self._lock:
            if not self._fence.closed:
                try:
                    self.store.request_stop(self.account, self.batch_id)
                    self.checkpoint()
                finally:
                    # A database failure leaves the durable claim for lease
                    # recovery. The worker has exited its work context here.
                    self._fence.close()

    def _invoke(self, method, *args, **kwargs):
        with self._lock:
            if self._fence.closed:
                raise BatchError("STALE_EPOCH")
            return method(self.epoch, *args, **kwargs)

    def heartbeat(self):
        self._invoke(self.store._heartbeat, self.lease_seconds)

    @property
    def active(self):
        return not self._fence.closed

    def stop_requested(self):
        return self._invoke(self.store._control)

    def next_task(self):
        while True:
            with self._lock:
                task, active = self._invoke(self.store._next_task)
                if not active:
                    self._fence.close()
                if task is None or task["task_state"] != "FAILED":
                    return task

    def checkpoint(self, value=""):
        with self._lock:
            active = self._invoke(self.store._checkpoint, value)
            if not active:
                self._fence.close()
            return active

    def block(self, code, retry_after=None):
        if code not in BLOCK_CODES:
            raise BatchError("INVALID_REQUEST")
        if retry_after is not None and (not math.isfinite(retry_after) or retry_after < 0):
            raise BatchError("INVALID_REQUEST")
        with self._lock:
            self._invoke(self.store._checkpoint, block_code=code, retry_after=retry_after)
            self._fence.close()

    def fail_task(self, task_id, code, detail=""):
        if code not in TASK_ERROR_CODES:
            raise BatchError("INVALID_REQUEST")
        return self._invoke(self.store._result, task_id, code, detail=detail)

    def record_verified_task(self, task_id, version_ref, content_sha256):
        """Accept an already verified v2 version from the worker boundary."""
        return self._invoke(self.store._result, task_id, verified_version=version_ref,
                            content_sha256=content_sha256)

    def skip_verified_task(self, task_id, version_ref, content_sha256):
        """Match a still-valid verified v2 receipt to committed history."""
        return self._invoke(self.store._result, task_id, verified_version=version_ref,
                            content_sha256=content_sha256, skip=True)

    def phase(self, task_id, phase):
        self._invoke(self.store._phase, task_id, phase)

    def archive_record(self, task_id, archive, state="SEALED"):
        self._invoke(self.store._archive_record, task_id, archive, state)

    def progress(self, task_id, size):
        self._invoke(self.store._progress, task_id, size)

    def intent(self, key, updates=None):
        return self._invoke(self.store._intent, key, updates)

    def complete_transfer(self, task_id, receipt_id, digest, archive_drive_id=""):
        return self._invoke(self.store._result, task_id, verified_version=receipt_id,
                            content_sha256=digest, archive_drive_id=archive_drive_id, require_commit=True)

    def begin_manifest(self):
        self._invoke(self.store._begin_manifest)

    def invalidate_version(self, task_id, code):
        if code not in TASK_ERROR_CODES:
            raise BatchError("INVALID_REQUEST")
        self._invoke(self.store._invalidate_version, task_id, code)

    def finish(self, manifest_ref=None):
        """Finalize after the worker confirms the game manifest commit."""
        with self._lock:
            result = self._invoke(self.store._finish, manifest_ref)
            self._fence.close()
            return result
