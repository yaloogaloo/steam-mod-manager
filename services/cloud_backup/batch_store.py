"""SQLite authority for game-scoped backup intent and execution state."""

from collections import Counter
from contextlib import closing, contextmanager
from hashlib import sha256
import json
from pathlib import Path
import sqlite3
import time
from uuid import uuid4

from core.cloud_game_identity import canonical_uuid
from services.mutation_context import assert_mutation_allowed


BATCH_FINAL = ("COMPLETED", "PARTIAL", "FAILED", "CANCELLED")
TASK_FINAL = ("COMPLETED", "SKIPPED", "FAILED", "CANCELLED")
TASK_PHASES = ("SCANNING", "PACKAGING", "VERIFYING", "UPLOADING", "REMOTE_VERIFYING", "COMMITTING")
PHASE_NEXT = {
    "SCANNING": ("PACKAGING", "VERIFYING"), "PACKAGING": ("VERIFYING",),
    "VERIFYING": ("UPLOADING",), "UPLOADING": ("REMOTE_VERIFYING",),
    "REMOTE_VERIFYING": ("COMMITTING",), "COMMITTING": (),
}
BLOCK_CODES = ("AUTH_REQUIRED", "NETWORK_UNAVAILABLE", "QUOTA_EXHAUSTED", "RATE_LIMITED",
               "DISK_BUDGET_EXHAUSTED", "MANIFEST_FAILED")
TASK_ERROR_CODES = ("MISSING_RESOURCE", "VERIFY_FAILED", "MOD_FAILED", "SOURCE_CHANGED",
                    "ARCHIVE_INVALID", "REMOTE_OBJECT_MISSING", "REMOTE_VERIFY_FAILED", "COMMIT_CONFLICT")
ERROR_REASONS = {
    "INVALID_GAME": "请选择已存在且身份有效的游戏。",
    "EMPTY_GAME": "当前游戏没有可加入批次的 Mod。",
    "INVALID_REQUEST": "备份请求参数无效。",
    "REQUEST_CONFLICT": "请求 ID 已用于不同的备份范围。",
    "MOD_GAME_MISMATCH": "Mod 已移除或不属于本批次的游戏。",
    "MOD_IDENTITY_CONFLICT": "Mod 缺少唯一且有效的内部身份。",
    "SOURCE_CHANGED": "Mod 来源记录已发生变化，请重新创建备份批次。",
    "STALE_EPOCH": "本次运行已经结束，请重新获取任务状态。",
    "INVALID_STATE": "任务当前状态不允许此操作。",
    "ACCOUNT_MISMATCH": "请切回创建此批次的账号。",
    "MANIFEST_REQUIRED": "游戏备份清单尚未确认提交。",
    "VERSION_REQUIRED": "Mod 尚无经过验证的 v2 备份版本。",
    "MISSING_RESOURCE": "Mod 的本地资源缺失。",
    "VERIFY_FAILED": "Mod 备份内容未通过校验。",
    "MOD_FAILED": "Mod 任务执行失败。",
    "MOD_FAILURES": "批次包含失败的 Mod。",
    "AUTH_REQUIRED": "当前账号需要重新授权。",
    "NETWORK_UNAVAILABLE": "云端网络不可用。",
    "QUOTA_EXHAUSTED": "云端容量或配额不足。",
    "WORKER_LOST": "执行进程已退出，请恢复批次。",
    "SCHEMA_UNSUPPORTED": "当前版本无法打开此云端调度数据库。",
    "RATE_LIMITED": "Google Drive 正在限流，稍后可恢复批次。",
    "DISK_BUDGET_EXHAUSTED": "备份暂存磁盘空间不足，释放空间后可恢复。",
    "MANIFEST_FAILED": "游戏备份清单未完成，可恢复提交而无需重传已验证 Mod。",
    "ARCHIVE_INVALID": "Mod 的原始包无效、损坏或类型不受支持。",
    "REMOTE_OBJECT_MISSING": "云端备份对象缺失。",
    "REMOTE_VERIFY_FAILED": "云端对象完整性或身份校验失败。",
    "COMMIT_CONFLICT": "云端备份提交与现有对象冲突。",
    "RETRY_EXHAUSTED": "此任务已达到手动重试次数上限。",
}


class BatchError(RuntimeError):
    def __init__(self, code):
        self.code = code
        super().__init__(ERROR_REASONS[code])


_SCHEMA = """
CREATE TABLE backup_batches (
    queued_seq INTEGER PRIMARY KEY AUTOINCREMENT,
    batch_id TEXT NOT NULL UNIQUE,
    account_key TEXT NOT NULL,
    game_key TEXT NOT NULL,
    local_game_id INTEGER NOT NULL CHECK (local_game_id != 0),
    scope TEXT NOT NULL CHECK (scope IN ('game', 'selected')),
    request_id TEXT NOT NULL,
    request_hash TEXT NOT NULL,
    state TEXT NOT NULL CHECK (state IN (
        'QUEUED','RUNNING','PAUSING','PAUSED','BLOCKED','COMPLETED','PARTIAL','FAILED','CANCELLED'
    )),
    created_at REAL NOT NULL,
    started_at REAL,
    finished_at REAL,
    revision INTEGER NOT NULL DEFAULT 0,
    run_epoch TEXT,
    stop_action TEXT CHECK (stop_action IN ('PAUSE','CANCEL')),
    manifest_ref TEXT,
    error_code TEXT NOT NULL DEFAULT '',
    error_reason TEXT NOT NULL DEFAULT '',
    UNIQUE(account_key, request_id),
    UNIQUE(batch_id, game_key)
);
CREATE INDEX backup_batches_ready ON backup_batches(account_key, state, queued_seq);
CREATE INDEX backup_batches_history ON backup_batches(account_key, game_key, queued_seq DESC);
CREATE TABLE backup_tasks (
    task_id INTEGER PRIMARY KEY,
    batch_id TEXT NOT NULL,
    game_key TEXT NOT NULL,
    mod_id INTEGER NOT NULL,
    mod_uuid TEXT NOT NULL,
    source_revision TEXT NOT NULL,
    task_state TEXT NOT NULL CHECK (task_state IN (
        'PENDING','SCANNING','PACKAGING','VERIFYING','UPLOADING','REMOTE_VERIFYING','COMMITTING',
        'COMPLETED','SKIPPED','FAILED','PAUSED','CANCELLED'
    )),
    current_phase TEXT NOT NULL,
    checkpoint TEXT NOT NULL DEFAULT '',
    version_ref TEXT,
    content_sha256 TEXT,
    error_code TEXT NOT NULL DEFAULT '',
    error_reason TEXT NOT NULL DEFAULT '',
    attempt_count INTEGER NOT NULL DEFAULT 0,
    run_epoch TEXT,
    created_at REAL NOT NULL,
    updated_at REAL NOT NULL,
    UNIQUE(batch_id, mod_id),
    UNIQUE(batch_id, mod_uuid),
    UNIQUE(batch_id, task_id),
    FOREIGN KEY(batch_id, game_key) REFERENCES backup_batches(batch_id, game_key)
);
CREATE INDEX backup_tasks_ready ON backup_tasks(batch_id, task_state, task_id);
CREATE INDEX backup_tasks_versions ON backup_tasks(game_key, mod_uuid, source_revision, content_sha256);
CREATE TABLE backup_execution_slot (
    slot_id INTEGER PRIMARY KEY CHECK (slot_id = 1),
    batch_id TEXT REFERENCES backup_batches(batch_id),
    run_epoch TEXT,
    heartbeat_at REAL,
    lease_until REAL,
    CHECK ((batch_id IS NULL AND run_epoch IS NULL AND heartbeat_at IS NULL AND lease_until IS NULL)
        OR (batch_id IS NOT NULL AND run_epoch IS NOT NULL AND heartbeat_at IS NOT NULL AND lease_until IS NOT NULL))
);
INSERT INTO backup_execution_slot(slot_id) VALUES (1);
CREATE TABLE backup_task_events (
    event_id INTEGER PRIMARY KEY,
    batch_id TEXT NOT NULL REFERENCES backup_batches(batch_id),
    task_id INTEGER,
    run_epoch TEXT,
    old_state TEXT,
    new_state TEXT NOT NULL,
    reason_code TEXT NOT NULL DEFAULT '',
    occurred_at REAL NOT NULL,
    FOREIGN KEY(batch_id, task_id) REFERENCES backup_tasks(batch_id, task_id)
);
CREATE INDEX backup_events_batch ON backup_task_events(batch_id, event_id);
"""

_PIPELINE_SCHEMA = """
ALTER TABLE backup_batches ADD COLUMN manifest_state TEXT NOT NULL DEFAULT 'PENDING';
ALTER TABLE backup_batches ADD COLUMN retry_at REAL;
ALTER TABLE backup_tasks ADD COLUMN confirmed_bytes INTEGER NOT NULL DEFAULT 0;
CREATE TABLE backup_archives (
    task_id INTEGER PRIMARY KEY REFERENCES backup_tasks(task_id),
    archive_id TEXT NOT NULL UNIQUE,
    game_key TEXT NOT NULL,
    mod_uuid TEXT NOT NULL,
    source_revision TEXT NOT NULL,
    source_bytes INTEGER NOT NULL,
    archive_bytes INTEGER NOT NULL,
    member_count INTEGER NOT NULL,
    archive_sha256 TEXT NOT NULL,
    archive_format_version INTEGER NOT NULL,
    archive_path TEXT NOT NULL,
    archive_state TEXT NOT NULL CHECK(archive_state IN ('SEALED','RELEASED','INVALID')),
    verified_at NOT NULL
);
CREATE TABLE backup_drive_intents (
    account_key TEXT NOT NULL,
    intent_key TEXT NOT NULL,
    payload TEXT NOT NULL,
    updated_at REAL NOT NULL,
    PRIMARY KEY(account_key,intent_key)
);
"""


def _digest(parts):
    return sha256(json.dumps(parts, ensure_ascii=False, separators=(",", ":")).encode()).hexdigest()


def _token(value):
    if not isinstance(value, str) or not value.strip() or len(value) > 192 or any(ord(c) < 32 for c in value):
        raise BatchError("INVALID_REQUEST")
    return value


class BatchStore:
    def __init__(self, data_root, library_path):
        self.root = Path(data_root).resolve()
        self.path = self.root / "scheduler-v2.sqlite3"
        self.library = Path(library_path).resolve(strict=True)
        self._check_paths()
        self.root.mkdir(parents=True, exist_ok=True)
        with closing(self._connect(create=True)) as conn:
            conn.execute("PRAGMA journal_mode = WAL")
            conn.execute("BEGIN IMMEDIATE")
            with conn:
                version = conn.execute("PRAGMA user_version").fetchone()[0]
                if version == 0:
                    for statement in _SCHEMA.split(";"):
                        if statement.strip():
                            conn.execute(statement)
                    conn.execute("PRAGMA user_version = 1")
                elif version not in (1, 2):
                    raise BatchError("SCHEMA_UNSUPPORTED")

    def enable_pipeline(self):
        with self.transaction() as conn:
            if conn.execute("PRAGMA user_version").fetchone()[0] == 1:
                for statement in _PIPELINE_SCHEMA.split(";"):
                    if statement.strip():
                        conn.execute(statement)
                conn.execute("PRAGMA user_version = 2")

    def _check_paths(self):
        assert_mutation_allowed(self.root, self.path, self.library)

    def _connect(self, *, create=False):
        mode = "rwc" if create else "rw"
        conn = sqlite3.connect(self.path.as_uri() + "?mode=" + mode, uri=True, timeout=15, isolation_level=None)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA foreign_keys = ON")
        return conn

    @contextmanager
    def transaction(self, *, library=False):
        self._check_paths()
        with closing(self._connect()) as conn:
            if library:
                conn.execute("ATTACH DATABASE ? AS library", (self.library.as_uri() + "?mode=ro",))
            conn.execute("BEGIN IMMEDIATE")
            with conn:
                yield conn

    def batch(self, batch_id):
        with closing(self._connect()) as conn:
            return dict(self._batch(conn, batch_id))

    def tasks(self, batch_id, *, after=0, limit=100):
        with closing(self._connect()) as conn:
            return [dict(row) for row in conn.execute("""
                SELECT * FROM backup_tasks WHERE batch_id = ? AND task_id > ?
                ORDER BY task_id LIMIT ?
            """, (batch_id, after, max(1, min(limit, 1000))))]

    def events(self, batch_id):
        with closing(self._connect()) as conn:
            return [dict(row) for row in conn.execute(
                "SELECT * FROM backup_task_events WHERE batch_id = ? ORDER BY event_id", (batch_id,)
            )]

    def summary(self, batch_id):
        with closing(self._connect()) as conn, conn:
            conn.execute("BEGIN")
            batch = dict(self._batch(conn, batch_id))
            batch["counts"] = dict(conn.execute("""
                SELECT task_state, count(*) FROM backup_tasks WHERE batch_id=? GROUP BY task_state
            """, (batch_id,)))
            return batch

    @staticmethod
    def _batch(conn, batch_id, account=None):
        row = conn.execute("SELECT * FROM backup_batches WHERE batch_id = ?", (batch_id,)).fetchone()
        if row is None:
            raise BatchError("INVALID_REQUEST")
        if account is not None and row["account_key"] != account:
            raise BatchError("ACCOUNT_MISMATCH")
        return row

    @staticmethod
    def _game_key(conn, app_id):
        row = conn.execute(
            "SELECT cloud_game_uuid FROM library.games WHERE app_id = ?", (app_id,)
        ).fetchone()
        if row is None or not app_id:
            raise BatchError("INVALID_GAME")
        if app_id > 0:
            return f"steam:{app_id}"
        key = canonical_uuid(row["cloud_game_uuid"])
        owners = conn.execute("""
            SELECT COUNT(*) FROM library.games WHERE cloud_game_uuid = ? COLLATE NOCASE
        """, (key,)).fetchone()[0]
        if key is None or owners != 1:
            raise BatchError("INVALID_GAME")
        return f"custom:{key}"

    @staticmethod
    def _mod(conn, row, app_id):
        if row is None or row["app_id"] != app_id:
            raise BatchError("MOD_GAME_MISMATCH")
        uid = canonical_uuid(row["internal_id"])
        count = conn.execute(
            "SELECT COUNT(*) FROM library.mods WHERE lower(internal_id) = ?", (uid,)
        ).fetchone()[0]
        if uid is None or count != 1:
            raise BatchError("MOD_IDENTITY_CONFLICT")
        return uid, _digest([row[key] for key in (
            "platform", "source_url", "external_id", "mod_version", "mod_files", "last_known_path"
        )])

    _MOD_COLUMNS = "mod_id, app_id, internal_id, platform, source_url, external_id, mod_version, mod_files, last_known_path"

    def create(self, account, app_id, request_id, mod_ids=None):
        _token(account)
        _token(request_id)
        if type(app_id) is not int or not -2**63 <= app_id < 2**63:
            raise BatchError("INVALID_GAME")
        try:
            selected = None if mod_ids is None else list(mod_ids)
        except TypeError as exc:
            raise BatchError("INVALID_REQUEST") from exc
        if selected is not None:
            if any(type(mid) is not int or not -2**63 <= mid < 2**63 for mid in selected):
                raise BatchError("INVALID_REQUEST")
            selected = sorted(set(selected))
        request_hash = _digest([app_id, selected])
        with self.transaction(library=True) as conn:
            prior = conn.execute("""
                SELECT batch_id, request_hash FROM backup_batches WHERE account_key = ? AND request_id = ?
            """, (account, request_id)).fetchone()
            if prior:
                if prior["request_hash"] != request_hash:
                    raise BatchError("REQUEST_CONFLICT")
                return prior["batch_id"]
            game_key = self._game_key(conn, app_id)
            if selected is None:
                rows = conn.execute(f"""
                    SELECT {self._MOD_COLUMNS} FROM library.mods WHERE app_id = ? ORDER BY mod_id
                """, (app_id,)).fetchall()
            else:
                rows = conn.execute(f"""
                    SELECT {self._MOD_COLUMNS} FROM library.mods
                    WHERE mod_id IN (SELECT value FROM json_each(?)) ORDER BY mod_id
                """, (json.dumps(selected),)).fetchall()
                if len(rows) != len(selected):
                    raise BatchError("MOD_GAME_MISMATCH")
            if not rows:
                raise BatchError("EMPTY_GAME")
            now = time.time()
            batch_id = uuid4().hex
            conn.execute("""
                INSERT INTO backup_batches(batch_id,account_key,game_key,local_game_id,scope,request_id,
                                           request_hash,state,created_at)
                VALUES(?,?,?,?,?,?,?,'QUEUED',?)
            """, (batch_id, account, game_key, app_id, "game" if selected is None else "selected",
                  request_id, request_hash, now))
            tasks = []
            for row in rows:
                uid, revision = self._mod(conn, row, app_id)
                tasks.append((batch_id, game_key, row["mod_id"], uid, revision, now, now))
            conn.executemany("""
                INSERT INTO backup_tasks(batch_id,game_key,mod_id,mod_uuid,source_revision,task_state,
                                         current_phase,created_at,updated_at)
                VALUES(?,?,?,?,?,'PENDING','PENDING',?,?)
            """, tasks)
            self._event(conn, self._batch(conn, batch_id), None, "QUEUED")
            return batch_id

    @staticmethod
    def _event(conn, batch, old, state, *, task_id=None, code=""):
        conn.execute("""
            INSERT INTO backup_task_events(batch_id,task_id,run_epoch,old_state,new_state,reason_code,occurred_at)
            VALUES(?,?,?,?,?,?,?)
        """, (batch["batch_id"], task_id, batch["run_epoch"], old, state, code, time.time()))

    def _set_batch(self, conn, batch, state, code="", *, stop_action=None):
        conn.execute("""
            UPDATE backup_batches
            SET state=?, stop_action=?, revision=revision+1, error_code=?, error_reason=?, finished_at=?
            WHERE batch_id=?
        """, (state, stop_action, code, ERROR_REASONS.get(code, ""),
              time.time() if state in BATCH_FINAL else None, batch["batch_id"]))
        self._event(conn, batch, batch["state"], state, code=code)

    def _set_task(self, conn, batch, task, state, code="", *, version=None, content_sha256=None):
        phase = state if state in TASK_PHASES else task["current_phase"]
        conn.execute("""
            UPDATE backup_tasks SET task_state=?, current_phase=?, run_epoch=?, updated_at=?,
                                    attempt_count=attempt_count+?, error_code=?, error_reason=?,
                                    version_ref=?, content_sha256=?
            WHERE task_id=?
        """, (state, phase, batch["run_epoch"], time.time(), int(state == "SCANNING"),
              code, ERROR_REASONS.get(code, ""), version, content_sha256, task["task_id"]))
        conn.execute("UPDATE backup_batches SET revision=revision+1 WHERE batch_id=?", (batch["batch_id"],))
        self._event(conn, batch, task["task_state"], state, task_id=task["task_id"], code=code)

    def _stop(self, conn, batch, state, code=""):
        if state == "CANCELLED":
            rows = conn.execute("""
                SELECT * FROM backup_tasks WHERE batch_id=?
                AND task_state NOT IN ('COMPLETED','SKIPPED','FAILED','CANCELLED')
            """, (batch["batch_id"],)).fetchall()
            for task in rows:
                self._set_task(conn, batch, task, "CANCELLED")
        else:
            task = self._active_task(conn, batch)
            if task:
                self._set_task(conn, batch, task, "PAUSED", code)
        self._set_batch(conn, batch, state, code)
        conn.execute("""
            UPDATE backup_execution_slot SET batch_id=NULL,run_epoch=NULL,heartbeat_at=NULL,lease_until=NULL
            WHERE slot_id=1 AND batch_id=? AND run_epoch=?
        """, (batch["batch_id"], batch["run_epoch"]))

    def request_stop(self, account, batch_id, *, cancel=False):
        with self.transaction() as conn:
            batch = self._batch(conn, batch_id, _token(account))
            state = batch["state"]
            if state in ("RUNNING", "PAUSING"):
                action = "CANCEL" if cancel or batch["stop_action"] == "CANCEL" else "PAUSE"
                if batch["stop_action"] != action:
                    self._set_batch(conn, batch, "PAUSING", stop_action=action)
            elif state in ("QUEUED", "PAUSED", "BLOCKED"):
                self._stop(conn, batch, "CANCELLED" if cancel else "PAUSED")
            elif state != "CANCELLED" or not cancel:
                raise BatchError("INVALID_STATE")

    def resume(self, account, batch_id, *, retry_failed=False, task_ids=None):
        with self.transaction() as conn:
            batch = self._batch(conn, batch_id, _token(account))
            valid = ("PARTIAL", "FAILED") if retry_failed else ("PAUSED", "BLOCKED")
            if batch["state"] not in valid:
                raise BatchError("INVALID_STATE")
            rows = conn.execute("""
                SELECT * FROM backup_tasks WHERE batch_id=? AND task_state=?
            """, (batch_id, "FAILED" if retry_failed else "PAUSED")).fetchall()
            if task_ids is not None:
                selected = set(task_ids)
                if not retry_failed or not selected or selected - {row["task_id"] for row in rows}:
                    raise BatchError("INVALID_REQUEST")
                rows = [row for row in rows if row["task_id"] in selected]
            if retry_failed:
                rows = [row for row in rows if conn.execute("""
                    SELECT COUNT(*) FROM backup_task_events
                    WHERE batch_id=? AND task_id=? AND old_state='FAILED' AND new_state='PENDING'
                """, (batch_id, row["task_id"])).fetchone()[0] < 2]
                if not rows or (task_ids is not None and len(rows) != len(selected)):
                    raise BatchError("RETRY_EXHAUSTED")
            for task in rows:
                self._set_task(conn, batch, task, "PENDING")
            self._set_batch(conn, batch, "QUEUED")

    @staticmethod
    def _active_task(conn, batch):
        return conn.execute("""
            SELECT * FROM backup_tasks WHERE batch_id=? AND run_epoch=?
                AND task_state IN ('SCANNING','PACKAGING','VERIFYING','UPLOADING','REMOTE_VERIFYING','COMMITTING')
        """, (batch["batch_id"], batch["run_epoch"])).fetchone()

    @staticmethod
    def _owned(conn, epoch):
        row = conn.execute("""
            SELECT b.* FROM backup_execution_slot s JOIN backup_batches b USING(batch_id)
            WHERE s.slot_id=1 AND s.run_epoch=? AND b.run_epoch=s.run_epoch
              AND b.state IN ('RUNNING','PAUSING')
        """, (epoch,)).fetchone()
        if row is None:
            raise BatchError("STALE_EPOCH")
        return row

    def _claim(self, account, lease_seconds):
        with self.transaction() as conn:
            now = time.time()
            slot = conn.execute("SELECT * FROM backup_execution_slot WHERE slot_id=1").fetchone()
            if slot["batch_id"]:
                if slot["lease_until"] > now:
                    return None
                old = self._owned(conn, slot["run_epoch"])
                self._stop(conn, old, "CANCELLED" if old["stop_action"] == "CANCEL" else "PAUSED", "WORKER_LOST")
            version = conn.execute("PRAGMA user_version").fetchone()[0]
            eligible = "AND COALESCE(retry_at, 0) <= ?" if version == 2 else ""
            args = (_token(account), now) if version == 2 else (_token(account),)
            batch = conn.execute(f"""
                SELECT * FROM backup_batches WHERE account_key=? AND state='QUEUED'
                {eligible} ORDER BY queued_seq LIMIT 1
            """, args).fetchone()
            if batch is None:
                return None
            epoch = uuid4().hex
            changed = conn.execute("""
                UPDATE backup_execution_slot SET batch_id=?,run_epoch=?,heartbeat_at=?,lease_until=?
                WHERE slot_id=1 AND batch_id IS NULL
            """, (batch["batch_id"], epoch, now, now + lease_seconds)).rowcount
            if changed != 1:
                raise BatchError("INVALID_STATE")
            conn.execute("""
                UPDATE backup_batches SET run_epoch=?, started_at=COALESCE(started_at,?) WHERE batch_id=?
            """, (epoch, now, batch["batch_id"]))
            self._set_batch(conn, self._batch(conn, batch["batch_id"]), "RUNNING")
            if version == 2:
                conn.execute("UPDATE backup_batches SET retry_at=NULL WHERE batch_id=?", (batch["batch_id"],))
            return batch["batch_id"], epoch

    def _heartbeat(self, epoch, lease_seconds):
        with self.transaction() as conn:
            self._owned(conn, epoch)
            now = time.time()
            conn.execute("""
                UPDATE backup_execution_slot SET heartbeat_at=?,lease_until=? WHERE slot_id=1 AND run_epoch=?
            """, (now, now + lease_seconds, epoch))

    def _verify_membership(self, conn, batch, task):
        if self._game_key(conn, batch["local_game_id"]) != batch["game_key"]:
            raise BatchError("INVALID_GAME")
        mod = conn.execute(f"""
            SELECT {self._MOD_COLUMNS} FROM library.mods WHERE mod_id=?
        """, (task["mod_id"],)).fetchone()
        uid, revision = self._mod(conn, mod, batch["local_game_id"])
        if uid != task["mod_uuid"]:
            raise BatchError("MOD_IDENTITY_CONFLICT")
        if revision != task["source_revision"]:
            raise BatchError("SOURCE_CHANGED")

    def _next_task(self, epoch):
        with self.transaction(library=True) as conn:
            batch = self._owned(conn, epoch)
            if batch["stop_action"]:
                self._stop(conn, batch, "CANCELLED" if batch["stop_action"] == "CANCEL" else "PAUSED")
                return None, False
            if self._active_task(conn, batch):
                raise BatchError("INVALID_STATE")
            # One transaction per candidate. A long sequence of invalid rows must
            # not hold the writer lock or prevent a pending control request.
            task = conn.execute("""
                SELECT * FROM backup_tasks WHERE batch_id=? AND task_state='PENDING' ORDER BY task_id LIMIT 1
            """, (batch["batch_id"],)).fetchone()
            if task is None:
                return None, True
            self._set_task(conn, batch, task, "SCANNING")
            task = conn.execute("SELECT * FROM backup_tasks WHERE task_id=?", (task["task_id"],)).fetchone()
            try:
                self._verify_membership(conn, batch, task)
            except BatchError as exc:
                self._set_task(conn, batch, task, "FAILED", exc.code)
            return dict(conn.execute("SELECT * FROM backup_tasks WHERE task_id=?", (task["task_id"],)).fetchone()), True

    def _checkpoint(self, epoch, checkpoint="", block_code=None, retry_after=None):
        with self.transaction() as conn:
            batch = self._owned(conn, epoch)
            task = self._active_task(conn, batch)
            if task and checkpoint:
                conn.execute("""
                    UPDATE backup_tasks SET checkpoint=?, updated_at=? WHERE task_id=?
                """, (_token(checkpoint), time.time(), task["task_id"]))
                conn.execute("UPDATE backup_batches SET revision=revision+1 WHERE batch_id=?", (batch["batch_id"],))
            if batch["stop_action"]:
                self._stop(conn, batch, "CANCELLED" if batch["stop_action"] == "CANCEL" else "PAUSED")
                return False
            if block_code:
                if retry_after is not None:
                    conn.execute("UPDATE backup_batches SET retry_at=? WHERE batch_id=?",
                                 (time.time() + retry_after, batch["batch_id"]))
                self._stop(conn, batch, "BLOCKED", block_code)
                return False
            return True

    def _result(self, epoch, task_id, code="", *, verified_version=None, content_sha256=None,
                skip=False, require_commit=False):
        with self.transaction(library=True) as conn:
            batch = self._owned(conn, epoch)
            task = self._active_task(conn, batch)
            if task is None or task["task_id"] != task_id or batch["stop_action"]:
                raise BatchError("INVALID_STATE")
            if require_commit and task["task_state"] != "COMMITTING":
                raise BatchError("INVALID_STATE")
            state, version = "FAILED", None
            if not code:
                try:
                    self._verify_membership(conn, batch, task)
                except BatchError as exc:
                    code = exc.code
                else:
                    if (not isinstance(content_sha256, str) or len(content_sha256) != 64
                            or any(c not in "0123456789abcdef" for c in content_sha256)):
                        raise BatchError("VERSION_REQUIRED")
                    if skip:
                        if not verified_version:
                            raise BatchError("VERSION_REQUIRED")
                        prior = conn.execute("""
                            SELECT t.version_ref FROM backup_tasks t JOIN backup_batches b USING(batch_id)
                            WHERE b.account_key=? AND t.game_key=? AND t.mod_uuid=? AND t.source_revision=?
                              AND t.content_sha256=? AND t.version_ref=?
                              AND t.task_state='COMPLETED'
                              AND b.state IN ('COMPLETED','PARTIAL') AND b.manifest_ref IS NOT NULL
                            ORDER BY b.queued_seq DESC LIMIT 1
                        """, (batch["account_key"], task["game_key"], task["mod_uuid"],
                              task["source_revision"], content_sha256, _token(verified_version))).fetchone()
                        if prior is None:
                            raise BatchError("VERSION_REQUIRED")
                        state, version = "SKIPPED", prior["version_ref"]
                    elif verified_version:
                        state, version = "COMPLETED", _token(verified_version)
                    else:
                        raise BatchError("VERSION_REQUIRED")
            self._set_task(conn, batch, task, state, code, version=version,
                           content_sha256=content_sha256 if version else None)
            return state

    def _finish(self, epoch, manifest_ref=None):
        with self.transaction() as conn:
            batch = self._owned(conn, epoch)
            counts = Counter(dict(conn.execute("""
                SELECT task_state, count(*) FROM backup_tasks WHERE batch_id=? GROUP BY task_state
            """, (batch["batch_id"],))))
            if batch["stop_action"] or set(counts) - set(TASK_FINAL):
                raise BatchError("INVALID_STATE")
            successful = counts["COMPLETED"] + counts["SKIPPED"]
            committing = "manifest_state" in batch.keys() and batch["manifest_state"] == "COMMITTING"
            if successful or committing:
                if not manifest_ref:
                    raise BatchError("MANIFEST_REQUIRED")
                conn.execute("UPDATE backup_batches SET manifest_ref=? WHERE batch_id=?",
                             (_token(manifest_ref), batch["batch_id"]))
            if committing:
                conn.execute("UPDATE backup_batches SET manifest_state='VERIFIED' WHERE batch_id=?", (batch["batch_id"],))
            failed = counts["FAILED"] + counts["CANCELLED"]
            state = ("PARTIAL" if successful else "FAILED") if failed else "COMPLETED"
            self._stop(conn, batch, state, "MOD_FAILURES" if failed else "")
            return state

    def _control(self, epoch):
        with closing(self._connect()) as conn:
            return self._owned(conn, epoch)["stop_action"]

    def _phase(self, epoch, task_id, phase):
        with self.transaction() as conn:
            batch = self._owned(conn, epoch)
            task = self._active_task(conn, batch)
            if task is None or task["task_id"] != task_id or batch["stop_action"]:
                raise BatchError("INVALID_STATE")
            state = task["task_state"]
            if phase != state:
                if phase not in PHASE_NEXT[state]:
                    raise BatchError("INVALID_STATE")
                self._set_task(conn, batch, task, phase)

    def _archive_record(self, epoch, task_id, archive, state):
        with self.transaction() as conn:
            batch = self._owned(conn, epoch)
            task = conn.execute("SELECT * FROM backup_tasks WHERE batch_id=? AND task_id=?",
                                (batch["batch_id"], task_id)).fetchone()
            if task is None or task["run_epoch"] != epoch:
                raise BatchError("STALE_EPOCH")
            if state == "SEALED":
                if task["task_state"] != "VERIFYING" or batch["stop_action"]:
                    raise BatchError("INVALID_STATE")
                if (archive.game_key, archive.mod_uuid, archive.source_revision) != (
                        task["game_key"], task["mod_uuid"], task["source_revision"]):
                    raise BatchError("VERIFY_FAILED")
                conn.execute("""
                    INSERT OR REPLACE INTO backup_archives VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)
                """, (task_id, archive.archive_id, archive.game_key, archive.mod_uuid, archive.source_revision,
                      archive.source_bytes, archive.archive_bytes, archive.member_count, archive.archive_sha256,
                      archive.archive_format_version, str(archive.path), state, archive.verified_at))
            else:
                conn.execute("UPDATE backup_archives SET archive_state=? WHERE task_id=?", (state, task_id))

    def _progress(self, epoch, task_id, size):
        with self.transaction() as conn:
            batch = self._owned(conn, epoch)
            task = self._active_task(conn, batch)
            if task is None or task["task_id"] != task_id:
                raise BatchError("INVALID_STATE")
            conn.execute("UPDATE backup_tasks SET confirmed_bytes=?, updated_at=? WHERE task_id=?",
                         (size, time.time(), task_id))

    def _intent(self, epoch, key, updates):
        with self.transaction() as conn:
            batch = self._owned(conn, epoch)
            account, key = batch["account_key"], _token(key)
            row = conn.execute("SELECT payload FROM backup_drive_intents WHERE account_key=? AND intent_key=?",
                               (account, key)).fetchone()
            value = json.loads(row["payload"]) if row else {}
            if updates is not None:
                if any(isinstance(item, str) and "://" in item for item in updates.values()):
                    raise BatchError("INVALID_REQUEST")
                value.update(updates)
                conn.execute("""
                    INSERT INTO backup_drive_intents VALUES(?,?,?,?)
                    ON CONFLICT(account_key,intent_key) DO UPDATE
                    SET payload=excluded.payload, updated_at=excluded.updated_at
                """, (account, key, json.dumps(value, sort_keys=True), time.time()))
            return value

    def _begin_manifest(self, epoch):
        with self.transaction() as conn:
            batch = self._owned(conn, epoch)
            pending = conn.execute("""
                SELECT 1 FROM backup_tasks WHERE batch_id=?
                    AND task_state NOT IN ('COMPLETED','SKIPPED','FAILED','CANCELLED') LIMIT 1
            """, (batch["batch_id"],)).fetchone()
            if pending or batch["stop_action"]:
                raise BatchError("INVALID_STATE")
            conn.execute("UPDATE backup_batches SET manifest_state='COMMITTING', revision=revision+1 WHERE batch_id=?",
                         (batch["batch_id"],))
            self._event(conn, batch, batch["manifest_state"], "MANIFEST_COMMITTING")

    def _invalidate_version(self, epoch, task_id, code):
        with self.transaction() as conn:
            batch = self._owned(conn, epoch)
            row = conn.execute("SELECT * FROM backup_tasks WHERE batch_id=? AND task_id=?",
                               (batch["batch_id"], task_id)).fetchone()
            if row is None or row["task_state"] not in ("COMPLETED", "SKIPPED"):
                raise BatchError("INVALID_STATE")
            self._set_task(conn, batch, row, "FAILED", code)
