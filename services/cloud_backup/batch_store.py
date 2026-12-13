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
    "APP_SHUTDOWN": "应用关闭已自动暂停，可随时继续",
}


class BatchError(RuntimeError):
    def __init__(self, code):
        self.code = code
        super().__init__(ERROR_REASONS[code])


def task_needs_rearchive(task, *, archives_enabled):
    """A failed row must be packed again when its sealed archive cannot be reused.

    ``ARCHIVE_INVALID`` is the explicit failure. Any other failure whose archive
    is missing or already invalid is the same "需重新归档" case shown in the
    failure list. A sealed archive stays reusable.
    """
    if str(task["error_code"] or "") == "ARCHIVE_INVALID":
        return True
    if not archives_enabled:
        return False
    return str(task["archive_state"] or "") != "SEALED"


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
    archive_drive_id TEXT NOT NULL DEFAULT '',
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


def _public_task_detail(text):
    """One-line exception text safe to show in a failure drawer."""
    raw = " ".join(str(text or "").split())
    if not raw:
        return ""
    lowered = raw.casefold()
    if "traceback" in lowered or "sqlite" in lowered or "no such table" in lowered:
        return ""
    if len(raw) > 240:
        return raw[:240].rstrip() + "…"
    return raw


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
                self._ensure_archive_drive_id(conn)

    @staticmethod
    def _ensure_archive_drive_id(conn):
        cols = {row["name"] for row in conn.execute("PRAGMA table_info(backup_tasks)")}
        if "archive_drive_id" not in cols:
            conn.execute("ALTER TABLE backup_tasks ADD COLUMN archive_drive_id TEXT NOT NULL DEFAULT ''")

    def enable_pipeline(self):
        with self.transaction() as conn:
            if conn.execute("PRAGMA user_version").fetchone()[0] == 1:
                for statement in _PIPELINE_SCHEMA.split(";"):
                    if statement.strip():
                        conn.execute(statement)
                conn.execute("PRAGMA user_version = 2")
            self._ensure_archive_drive_id(conn)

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

    @staticmethod
    def _enrich_batch(conn, row, has_archives):
        counts = dict(conn.execute(
            "SELECT task_state, count(*) FROM backup_tasks WHERE batch_id=? GROUP BY task_state",
            (row["batch_id"],),
        ))
        total = sum(counts.values())
        completed = counts.get("COMPLETED", 0) + counts.get("SKIPPED", 0)
        running = sum(counts.get(p, 0) for p in TASK_PHASES)
        waiting = counts.get("PENDING", 0) + counts.get("PAUSED", 0)
        failed = counts.get("FAILED", 0)
        cancelled = counts.get("CANCELLED", 0)
        row["counts"] = counts
        row["total"] = total
        row["completed"] = completed
        row["running"] = running
        row["waiting"] = waiting
        row["failed"] = failed
        row["cancelled"] = cancelled
        if has_archives:
            stats = conn.execute("""
                SELECT
                    SUM(CASE WHEN a.archive_state IN ('SEALED','RELEASED') THEN 1 ELSE 0 END) AS archived_count,
                    SUM(CASE WHEN t.task_state IN ('COMPLETED','SKIPPED')
                             THEN MAX(COALESCE(a.archive_bytes, 0), COALESCE(t.confirmed_bytes, 0))
                             ELSE COALESCE(t.confirmed_bytes, 0) END) AS uploaded_bytes,
                    SUM(COALESCE(a.archive_bytes, 0)) AS total_bytes,
                    SUM(COALESCE(a.source_bytes, 0)) AS source_bytes_total
                FROM backup_tasks t
                LEFT JOIN backup_archives a ON a.task_id = t.task_id
                WHERE t.batch_id = ?
            """, (row["batch_id"],)).fetchone()
            row["archived_count"] = int(stats["archived_count"] or 0)
            row["sealed_count"] = row["archived_count"]
            row["uploaded_bytes"] = int(stats["uploaded_bytes"] or 0)
            row["total_bytes"] = int(stats["total_bytes"] or 0)
            row["source_bytes_total"] = int(stats["source_bytes_total"] or 0)
        else:
            row["archived_count"] = 0
            row["sealed_count"] = 0
            row["uploaded_bytes"] = 0
            row["total_bytes"] = 0
            row["source_bytes_total"] = 0
        started_at = row.get("started_at")
        finished_at = row.get("finished_at")
        if started_at:
            end_ts = finished_at if (finished_at and row["state"] in BATCH_FINAL) else time.time()
            elapsed = max(0.0, float(end_ts) - float(started_at))
        else:
            elapsed = 0.0
        row["elapsed_seconds"] = round(elapsed, 1)
        if row["state"] in ("RUNNING", "PAUSING") and completed > 0 and total > completed and elapsed > 0:
            row["eta_seconds"] = round(elapsed * (total - completed) / completed, 1)
        else:
            row["eta_seconds"] = None
        has_retry = conn.execute(
            "SELECT 1 FROM backup_task_events WHERE batch_id=? AND old_state='FAILED' AND new_state='PENDING' LIMIT 1",
            (row["batch_id"],),
        ).fetchone() is not None
        if has_retry:
            row["batch_type"] = "retry"
        elif row.get("scope") == "selected":
            row["batch_type"] = "selected"
        elif row.get("request_hash") == _digest([row["local_game_id"], "incremental"]):
            row["batch_type"] = "incremental"
        else:
            row["batch_type"] = "full"
        return row

    def batches(self, account=None, *, game_key=None, limit=30):
        with closing(self._connect()) as conn:
            has_archives = conn.execute("PRAGMA user_version").fetchone()[0] >= 2
            clauses = []
            params = []
            if account:
                clauses.append("account_key = ?")
                params.append(account)
            if game_key:
                clauses.append("game_key = ?")
                params.append(game_key)
            where = ("WHERE " + " AND ".join(clauses)) if clauses else ""
            params.append(max(1, min(int(limit), 100)))
            rows = [dict(row) for row in conn.execute(
                f"SELECT * FROM backup_batches {where} ORDER BY queued_seq DESC LIMIT ?", params
            )]
            for row in rows:
                self._enrich_batch(conn, row, has_archives)
            return rows

    def active_batch(self, account=None):
        with closing(self._connect()) as conn:
            has_archives = conn.execute("PRAGMA user_version").fetchone()[0] >= 2
            if account:
                row = conn.execute("""
                    SELECT * FROM backup_batches
                    WHERE account_key = ? AND state IN ('RUNNING','PAUSING','QUEUED')
                    ORDER BY CASE state WHEN 'RUNNING' THEN 0 WHEN 'PAUSING' THEN 1 ELSE 2 END, queued_seq
                    LIMIT 1
                """, (account,)).fetchone()
            else:
                row = conn.execute("""
                    SELECT * FROM backup_batches
                    WHERE state IN ('RUNNING','PAUSING','QUEUED')
                    ORDER BY CASE state WHEN 'RUNNING' THEN 0 WHEN 'PAUSING' THEN 1 ELSE 2 END, queued_seq
                    LIMIT 1
                """).fetchone()
            return self._enrich_batch(conn, dict(row), has_archives) if row else None

    @staticmethod
    def _task_select_sql(has_archives):
        if has_archives:
            return """
                SELECT t.*,
                       COALESCE(a.source_bytes, 0) AS source_bytes,
                       COALESCE(a.member_count, 0) AS member_count,
                       COALESCE(a.archive_bytes, 0) AS archive_bytes,
                       COALESCE(a.archive_sha256, '') AS archive_sha256,
                       COALESCE(a.archive_state, '') AS archive_state
                FROM backup_tasks t
                LEFT JOIN backup_archives a ON a.task_id = t.task_id
            """
        return """
            SELECT t.*,
                   0 AS source_bytes,
                   0 AS member_count,
                   0 AS archive_bytes,
                   '' AS archive_sha256,
                   '' AS archive_state
            FROM backup_tasks t
        """

    @classmethod
    def _batch_tasks_on_conn(cls, conn, batch_id, has_archives, *, state_filter="", offset=0, limit=60):
        clauses = ["t.batch_id = ?"]
        params = [batch_id]
        if state_filter == "failed":
            clauses.append("t.task_state = 'FAILED'")
        elif state_filter == "running":
            clauses.append("t.task_state IN ('SCANNING','PACKAGING','VERIFYING','UPLOADING','REMOTE_VERIFYING','COMMITTING')")
        elif state_filter == "waiting":
            clauses.append("t.task_state IN ('PENDING','PAUSED')")
        elif state_filter == "pending":
            clauses.append("t.task_state IN ('PENDING','SCANNING','PACKAGING','VERIFYING','UPLOADING','REMOTE_VERIFYING','COMMITTING','PAUSED')")
        elif state_filter == "completed":
            clauses.append("t.task_state IN ('COMPLETED','SKIPPED')")
        where = " AND ".join(clauses)
        total = conn.execute(f"SELECT count(*) FROM backup_tasks t WHERE {where}", params).fetchone()[0]
        sql = f"{cls._task_select_sql(has_archives)} WHERE {where} ORDER BY t.task_id LIMIT ? OFFSET ?"
        rows = [dict(row) for row in conn.execute(sql, (*params, max(1, min(int(limit), 200)), max(0, int(offset))))]
        return rows, int(total)

    def batch_tasks(self, batch_id, *, state_filter="", offset=0, limit=60):
        with closing(self._connect()) as conn:
            has_archives = conn.execute("PRAGMA user_version").fetchone()[0] >= 2
            return self._batch_tasks_on_conn(
                conn, batch_id, has_archives, state_filter=state_filter, offset=offset, limit=limit
            )

    @classmethod
    def _current_task_on_conn(cls, conn, batch_id, batch_state, has_archives):
        if not batch_id:
            return None
        state = batch_state
        if state is None:
            b_row = conn.execute(
                "SELECT state FROM backup_batches WHERE batch_id = ?", (batch_id,)
            ).fetchone()
            if b_row is None:
                return None
            state = b_row["state"]
        if state in ("COMPLETED", "PARTIAL", "PARTIAL_FAILED", "FAILED", "CANCELLED"):
            return None
        select_sql = cls._task_select_sql(has_archives)
        # Priority 1: task currently in an active execution phase
        row = conn.execute(
            f"{select_sql} WHERE t.batch_id = ? "
            "AND t.task_state IN ('SCANNING','PACKAGING','VERIFYING','UPLOADING','REMOTE_VERIFYING','COMMITTING') "
            "ORDER BY t.task_id ASC LIMIT 1",
            (batch_id,),
        ).fetchone()
        if row is not None:
            return dict(row)
        # Priority 2: paused / pausing / blocked batch -> PAUSED task first, else first PENDING
        if state in ("PAUSED", "PAUSING", "BLOCKED"):
            row = conn.execute(
                f"{select_sql} WHERE t.batch_id = ? AND t.task_state = 'PAUSED' "
                "ORDER BY t.task_id ASC LIMIT 1",
                (batch_id,),
            ).fetchone()
            if row is not None:
                return dict(row)
            row = conn.execute(
                f"{select_sql} WHERE t.batch_id = ? AND t.task_state = 'PENDING' "
                "ORDER BY t.task_id ASC LIMIT 1",
                (batch_id,),
            ).fetchone()
            return dict(row) if row is not None else None
        # Priority 3: queued batch -> first PENDING task
        if state == "QUEUED":
            row = conn.execute(
                f"{select_sql} WHERE t.batch_id = ? AND t.task_state = 'PENDING' "
                "ORDER BY t.task_id ASC LIMIT 1",
                (batch_id,),
            ).fetchone()
            return dict(row) if row is not None else None
        return None

    def current_task_for_batch(self, batch_id, batch_state=None):
        """Return the authoritative current task strictly from batch_id according to batch_state."""
        if not batch_id:
            return None
        with closing(self._connect()) as conn:
            has_archives = conn.execute("PRAGMA user_version").fetchone()[0] >= 2
            return self._current_task_on_conn(conn, batch_id, batch_state, has_archives)

    def game_batch_snapshot(
        self,
        account,
        game_key,
        selected_batch_id=None,
        *,
        state_filter="",
        offset=0,
        limit=60,
        batch_limit=50,
    ):
        """Read all game batches, active/history split, active tasks, and current_task atomically in ONE connection."""
        with closing(self._connect()) as conn:
            conn.execute("BEGIN")
            has_archives = conn.execute("PRAGMA user_version").fetchone()[0] >= 2
            clauses = []
            params = []
            if account:
                clauses.append("account_key = ?")
                params.append(account)
            if game_key:
                clauses.append("game_key = ?")
                params.append(game_key)
            where = ("WHERE " + " AND ".join(clauses)) if clauses else ""
            params.append(max(1, min(int(batch_limit), 200)))
            all_batches = [
                self._enrich_batch(conn, dict(row), has_archives)
                for row in conn.execute(
                    f"SELECT * FROM backup_batches {where} ORDER BY queued_seq DESC LIMIT ?",
                    params,
                )
            ]
            active_batches = [b for b in all_batches if b["state"] not in BATCH_FINAL]
            history_batches = [b for b in all_batches if b["state"] in BATCH_FINAL]

            sel_id = str(selected_batch_id or "")
            active_batch = next((b for b in active_batches if b["batch_id"] == sel_id), None)
            if active_batch is None and active_batches:
                active_batch = active_batches[0]
            selected_batch = active_batch
            resolved_selected_id = active_batch["batch_id"] if active_batch is not None else ""

            if active_batch is not None:
                tasks, task_total = self._batch_tasks_on_conn(
                    conn,
                    active_batch["batch_id"],
                    has_archives,
                    state_filter=state_filter,
                    offset=offset,
                    limit=limit,
                )
                current_task = self._current_task_on_conn(
                    conn, active_batch["batch_id"], active_batch["state"], has_archives
                )
            else:
                tasks, task_total = ([], 0)
                current_task = None

            return {
                "all_batches": all_batches,
                "active_batches": active_batches,
                "history_batches": history_batches,
                "active_batch": active_batch,
                "selected_batch": selected_batch,
                "selected_batch_id": resolved_selected_id,
                "tasks": tasks,
                "task_total": task_total,
                "current_task": current_task,
            }

    def mark_archives_invalid(self, batch_id, task_ids=None):
        """Mark backup_archives rows as INVALID so cancelled local archives do not inflate sealed_count."""
        with self.transaction() as conn:
            if conn.execute("PRAGMA user_version").fetchone()[0] < 2:
                return 0
            if task_ids is not None:
                ids = [int(tid) for tid in task_ids]
                if not ids:
                    return 0
                cur = conn.execute(
                    "UPDATE backup_archives SET archive_state='INVALID' "
                    "WHERE task_id IN (SELECT value FROM json_each(?)) "
                    "AND task_id IN (SELECT task_id FROM backup_tasks WHERE batch_id=?) "
                    "AND archive_state != 'INVALID'",
                    (json.dumps(ids), batch_id),
                )
                return int(cur.rowcount or 0)
            cur = conn.execute(
                "UPDATE backup_archives SET archive_state='INVALID' "
                "WHERE task_id IN (SELECT task_id FROM backup_tasks WHERE batch_id=? AND task_state='CANCELLED') "
                "AND archive_state != 'INVALID'",
                (batch_id,),
            )
            return int(cur.rowcount or 0)

    def batch_detail_tasks(self, batch_id: str, limit: int = 500) -> list[dict]:
        cap = max(1, min(int(limit), 2000))
        with closing(self._connect()) as conn:
            conn.execute("ATTACH DATABASE ? AS library", (self.library.as_uri() + "?mode=ro",))
            has_archives = conn.execute("PRAGMA user_version").fetchone()[0] >= 2
            if has_archives:
                sql = """
                    SELECT t.task_id,
                           t.batch_id,
                           t.mod_uuid,
                           COALESCE(NULLIF(TRIM(m.display_name), ''), NULLIF(TRIM(m.title), ''), t.mod_uuid) AS mod_name,
                           t.task_state,
                           t.current_phase AS stage,
                           t.source_revision,
                           COALESCE(t.version_ref, '') AS version_ref,
                           COALESCE(t.archive_drive_id, '') AS archive_drive_id,
                           COALESCE(a.archive_bytes, 0) AS archive_bytes,
                           COALESCE(a.source_bytes, 0) AS source_bytes,
                           COALESCE(t.content_sha256, '') AS content_sha256,
                           COALESCE(a.member_count, 0) AS member_count,
                           COALESCE(t.error_code, '') AS error_code,
                           COALESCE(t.error_reason, '') AS error_message,
                           t.updated_at
                    FROM backup_tasks t
                    LEFT JOIN library.mods m ON m.mod_id = t.mod_id
                    LEFT JOIN backup_archives a ON a.task_id = t.task_id
                    WHERE t.batch_id = ?
                    ORDER BY t.task_id
                    LIMIT ?
                """
            else:
                sql = """
                    SELECT t.task_id,
                           t.batch_id,
                           t.mod_uuid,
                           COALESCE(NULLIF(TRIM(m.display_name), ''), NULLIF(TRIM(m.title), ''), t.mod_uuid) AS mod_name,
                           t.task_state,
                           t.current_phase AS stage,
                           t.source_revision,
                           COALESCE(t.version_ref, '') AS version_ref,
                           COALESCE(t.archive_drive_id, '') AS archive_drive_id,
                           0 AS archive_bytes,
                           0 AS source_bytes,
                           COALESCE(t.content_sha256, '') AS content_sha256,
                           0 AS member_count,
                           COALESCE(t.error_code, '') AS error_code,
                           COALESCE(t.error_reason, '') AS error_message,
                           t.updated_at
                    FROM backup_tasks t
                    LEFT JOIN library.mods m ON m.mod_id = t.mod_id
                    WHERE t.batch_id = ?
                    ORDER BY t.task_id
                    LIMIT ?
                """
            return [dict(row) for row in conn.execute(sql, (batch_id, cap))]

    def latest_mod_states(self, account=None, game_key=None):
        """Return latest non-cancelled task state and latest completed backup info per mod_uuid."""
        clauses = ["t.task_state != 'CANCELLED'"]
        params = []
        if account:
            clauses.append("b.account_key = ?")
            params.append(account)
        if game_key:
            clauses.append("t.game_key = ?")
            params.append(game_key)
        where = " AND ".join(clauses)
        with closing(self._connect()) as conn:
            has_archives = conn.execute("PRAGMA user_version").fetchone()[0] >= 2
            if has_archives:
                arch_cols = (
                    "COALESCE(a.source_bytes, 0) AS source_bytes, "
                    "COALESCE(a.member_count, 0) AS member_count, "
                    "COALESCE(a.archive_bytes, 0) AS archive_bytes, "
                    "COALESCE(a.archive_sha256, '') AS archive_sha256, "
                    "COALESCE(a.archive_state, '') AS archive_state"
                )
                arch_join = "LEFT JOIN backup_archives a ON a.task_id = t.task_id"
            else:
                arch_cols = (
                    "0 AS source_bytes, 0 AS member_count, 0 AS archive_bytes, "
                    "'' AS archive_sha256, '' AS archive_state"
                )
                arch_join = ""
            latest_sql = f"""
                WITH ranked AS (
                    SELECT t.*, b.state AS batch_state, b.queued_seq,
                           {arch_cols},
                           ROW_NUMBER() OVER (PARTITION BY t.mod_uuid ORDER BY b.queued_seq DESC, t.task_id DESC) AS rn
                    FROM backup_tasks t
                    JOIN backup_batches b ON b.batch_id = t.batch_id
                    {arch_join}
                    WHERE {where}
                )
                SELECT * FROM ranked WHERE rn = 1
            """
            result = {}
            for row in conn.execute(latest_sql, params):
                item = dict(row)
                item.pop("rn", None)
                item["last_backup_at"] = item["updated_at"] if item["task_state"] in ("COMPLETED", "SKIPPED") else None
                item["last_version_ref"] = item.get("version_ref") if item["task_state"] in ("COMPLETED", "SKIPPED") else ""
                item["last_archive_bytes"] = int(item.get("archive_bytes") or 0) if item["task_state"] in ("COMPLETED", "SKIPPED") else 0
                item["last_archive_sha256"] = item.get("archive_sha256") or "" if item["task_state"] in ("COMPLETED", "SKIPPED") else ""
                item["last_source_bytes"] = int(item.get("source_bytes") or 0)
                item["last_member_count"] = int(item.get("member_count") or 0)
                result[item["mod_uuid"]] = item

            comp_clauses = ["t.task_state IN ('COMPLETED', 'SKIPPED')"]
            comp_params = []
            if account:
                comp_clauses.append("b.account_key = ?")
                comp_params.append(account)
            if game_key:
                comp_clauses.append("t.game_key = ?")
                comp_params.append(game_key)
            comp_where = " AND ".join(comp_clauses)
            comp_sql = f"""
                WITH ranked AS (
                    SELECT t.mod_uuid, t.version_ref, t.source_revision, t.updated_at,
                           {arch_cols},
                           ROW_NUMBER() OVER (PARTITION BY t.mod_uuid ORDER BY b.queued_seq DESC, t.task_id DESC) AS rn
                    FROM backup_tasks t
                    JOIN backup_batches b ON b.batch_id = t.batch_id
                    {arch_join}
                    WHERE {comp_where}
                )
                SELECT * FROM ranked WHERE rn = 1
            """
            for row in conn.execute(comp_sql, comp_params):
                uid = row["mod_uuid"]
                entry = result.get(uid)
                if entry is not None and entry["last_backup_at"] is None:
                    entry["last_backup_at"] = row["updated_at"]
                    entry["last_version_ref"] = row["version_ref"] or ""
                    entry["last_archive_bytes"] = int(row["archive_bytes"] or 0)
                    entry["last_archive_sha256"] = row["archive_sha256"] or ""
                    if not entry["last_source_bytes"]:
                        entry["last_source_bytes"] = int(row["source_bytes"] or 0)
                    if not entry["last_member_count"]:
                        entry["last_member_count"] = int(row["member_count"] or 0)
            return result

    def failed_tasks_for_game(self, account, game_key, *, limit=100):
        """Return currently failed tasks (latest non-cancelled state is FAILED) for a game."""
        if not game_key:
            return []
        clauses = ["t.task_state != 'CANCELLED'", "t.game_key = ?"]
        params = [game_key]
        if account:
            clauses.append("b.account_key = ?")
            params.append(account)
        where = " AND ".join(clauses)
        with closing(self._connect()) as conn:
            has_archives = conn.execute("PRAGMA user_version").fetchone()[0] >= 2
            if has_archives:
                arch_cols = (
                    "COALESCE(a.source_bytes, 0) AS source_bytes, "
                    "COALESCE(a.member_count, 0) AS member_count, "
                    "COALESCE(a.archive_bytes, 0) AS archive_bytes, "
                    "COALESCE(a.archive_sha256, '') AS archive_sha256, "
                    "COALESCE(a.archive_state, '') AS archive_state"
                )
                arch_join = "LEFT JOIN backup_archives a ON a.task_id = t.task_id"
            else:
                arch_cols = (
                    "0 AS source_bytes, 0 AS member_count, 0 AS archive_bytes, "
                    "'' AS archive_sha256, '' AS archive_state"
                )
                arch_join = ""
            sql = f"""
                WITH ranked AS (
                    SELECT t.*,
                           {arch_cols},
                           ROW_NUMBER() OVER (PARTITION BY t.mod_uuid ORDER BY b.queued_seq DESC, t.task_id DESC) AS rn
                    FROM backup_tasks t
                    JOIN backup_batches b ON b.batch_id = t.batch_id
                    {arch_join}
                    WHERE {where}
                )
                SELECT * FROM ranked
                WHERE rn = 1 AND task_state = 'FAILED'
                ORDER BY updated_at DESC, task_id DESC
                LIMIT ?
            """
            rows = []
            for row in conn.execute(sql, (*params, max(1, min(int(limit), 500)))):
                item = dict(row)
                item.pop("rn", None)
                rows.append(item)
            return rows

    def storage_summary(self, account=None, game_key=None, batch_id=None):
        """Return separated cloud storage metrics: smm_total_bytes, game_cloud_bytes, active_batch_added_bytes."""
        with closing(self._connect()) as conn:
            has_archives = conn.execute("PRAGMA user_version").fetchone()[0] >= 2
            if not has_archives:
                return {"smm_total_bytes": 0, "game_cloud_bytes": 0, "active_batch_added_bytes": 0}
            acct_clause = "AND b.account_key = ?" if account else ""
            acct_params = [account] if account else []
            smm_row = conn.execute(f"""
                WITH latest_comp AS (
                    SELECT t.game_key, t.mod_uuid, COALESCE(a.archive_bytes, 0) AS archive_bytes,
                           ROW_NUMBER() OVER (PARTITION BY t.game_key, t.mod_uuid ORDER BY b.queued_seq DESC, t.task_id DESC) AS rn
                    FROM backup_tasks t
                    JOIN backup_batches b ON b.batch_id = t.batch_id
                    LEFT JOIN backup_archives a ON a.task_id = t.task_id
                    WHERE t.task_state IN ('COMPLETED', 'SKIPPED') {acct_clause}
                )
                SELECT
                    COALESCE(SUM(archive_bytes), 0) AS smm_total_bytes,
                    COALESCE(SUM(CASE WHEN game_key = ? THEN archive_bytes ELSE 0 END), 0) AS game_cloud_bytes
                FROM latest_comp
                WHERE rn = 1
            """, (*acct_params, game_key or "")).fetchone()
            if batch_id == "":
                added_bytes = 0
            elif batch_id is not None:
                active_row = conn.execute(f"""
                    SELECT COALESCE(SUM(
                        CASE WHEN t.task_state IN ('COMPLETED','SKIPPED')
                             THEN MAX(COALESCE(a.archive_bytes, 0), COALESCE(t.confirmed_bytes, 0))
                             ELSE 0 END
                    ), 0) AS added_bytes
                    FROM backup_tasks t
                    JOIN backup_batches b ON b.batch_id = t.batch_id
                    LEFT JOIN backup_archives a ON a.task_id = t.task_id
                    WHERE b.batch_id = ? {acct_clause}
                """, (batch_id, *acct_params)).fetchone()
                added_bytes = int(active_row["added_bytes"] or 0)
            else:
                game_clause = "AND b.game_key = ?" if game_key else ""
                game_params = [game_key] if game_key else []
                active_row = conn.execute(f"""
                    SELECT COALESCE(SUM(
                        CASE WHEN t.task_state IN ('COMPLETED','SKIPPED')
                             THEN MAX(COALESCE(a.archive_bytes, 0), COALESCE(t.confirmed_bytes, 0))
                             ELSE 0 END
                    ), 0) AS added_bytes
                    FROM backup_tasks t
                    JOIN backup_batches b ON b.batch_id = t.batch_id
                    LEFT JOIN backup_archives a ON a.task_id = t.task_id
                    WHERE b.state IN ('RUNNING', 'PAUSING', 'QUEUED', 'PAUSED', 'BLOCKED')
                      {game_clause} {acct_clause}
                """, (*game_params, *acct_params)).fetchone()
                added_bytes = int(active_row["added_bytes"] or 0)
            return {
                "smm_total_bytes": int(smm_row["smm_total_bytes"] or 0),
                "game_cloud_bytes": int(smm_row["game_cloud_bytes"] or 0),
                "active_batch_added_bytes": added_bytes,
            }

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

    _MOD_COLUMNS = (
        "mod_id, app_id, internal_id, platform, source_url, external_id, "
        "mod_version, mod_files, last_known_path, cloud_backed_up_hash, local_archive_token"
    )

    def create(self, account, app_id, request_id, mod_ids=None, *, mode=None):
        _token(account)
        _token(request_id)
        if type(app_id) is not int or not -2**63 <= app_id < 2**63:
            raise BatchError("INVALID_GAME")
        if mode is None:
            mode = "selected" if mod_ids is not None else "full"
        if mode not in ("full", "incremental", "selected", "update", "upload"):
            raise BatchError("INVALID_REQUEST")
        if mode == "selected" and mod_ids is None:
            raise BatchError("INVALID_REQUEST")
        if mode in ("full", "incremental", "update", "upload") and mod_ids is not None:
            raise BatchError("INVALID_REQUEST")
        try:
            selected = None if mod_ids is None else list(mod_ids)
        except TypeError as exc:
            raise BatchError("INVALID_REQUEST") from exc
        if selected is not None:
            if any(type(mid) is not int or not -2**63 <= mid < 2**63 for mid in selected):
                raise BatchError("INVALID_REQUEST")
            selected = sorted(set(selected))
        request_hash = (
            _digest([app_id, mode]) if mode in ("incremental", "update", "upload")
            else _digest([app_id, selected])
        )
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
            resolved_mods = []
            for row in rows:
                uid, revision = self._mod(conn, row, app_id)
                resolved_mods.append((row["mod_id"], uid, revision))
            # 「上传」 and 「更新」 only pack Mods whose local source directory
            # still exists. Selected and full keep their existing membership.
            if mode in ("update", "upload"):
                local_ids = set()
                for row in rows:
                    path = str(row["last_known_path"] or "")
                    try:
                        exists = bool(path) and Path(path).is_dir()
                    except OSError:
                        exists = False
                    if exists:
                        local_ids.add(int(row["mod_id"]))
                resolved_mods = [
                    item for item in resolved_mods if int(item[0]) in local_ids
                ]
                if not resolved_mods:
                    raise BatchError("EMPTY_GAME")
            # Selected mode is an explicit upload of every checked Mod.
            # Do not drop backed_up, outdated, or unbacked rows.
            # 「更新」 uses the same rule as incremental: unbacked, failed, and
            # content that no longer matches the last cloud fingerprint.
            if mode in ("incremental", "update"):
                from .freshness import content_outdated

                latest_rows = conn.execute("""
                    WITH ranked AS (
                        SELECT t.mod_uuid, t.task_state, t.source_revision,
                               ROW_NUMBER() OVER (PARTITION BY t.mod_uuid ORDER BY b.queued_seq DESC, t.task_id DESC) AS rn
                        FROM backup_tasks t
                        JOIN backup_batches b ON b.batch_id = t.batch_id
                        WHERE b.account_key = ? AND t.game_key = ? AND t.task_state != 'CANCELLED'
                    )
                    SELECT mod_uuid, task_state, source_revision FROM ranked WHERE rn = 1
                """, (account, game_key)).fetchall()
                up_to_date = {
                    r["mod_uuid"]: r["source_revision"]
                    for r in latest_rows
                    if r["task_state"] in ("COMPLETED", "SKIPPED")
                }
                tokens = {
                    int(row["mod_id"]): (
                        row["cloud_backed_up_hash"],
                        row["local_archive_token"],
                    )
                    for row in rows
                }
                resolved_mods = [
                    (mid, uid, rev)
                    for mid, uid, rev in resolved_mods
                    if up_to_date.get(uid) != rev or content_outdated(*tokens.get(int(mid), ("", "")))
                ]
                if not resolved_mods:
                    raise BatchError("EMPTY_GAME")
            now = time.time()
            batch_id = uuid4().hex
            conn.execute("""
                INSERT INTO backup_batches(batch_id,account_key,game_key,local_game_id,scope,request_id,
                                           request_hash,state,created_at)
                VALUES(?,?,?,?,?,?,?,'QUEUED',?)
            """, (batch_id, account, game_key, app_id, "game" if selected is None else "selected",
                  request_id, request_hash, now))
            tasks = [
                (batch_id, game_key, mid, uid, rev, now, now)
                for mid, uid, rev in resolved_mods
            ]
            conn.executemany("""
                INSERT INTO backup_tasks(batch_id,game_key,mod_id,mod_uuid,source_revision,task_state,
                                         current_phase,created_at,updated_at)
                VALUES(?,?,?,?,?,'PENDING','PENDING',?,?)
            """, tasks)
            self._event(conn, self._batch(conn, batch_id), None, "QUEUED")
            return batch_id

    def latest_completed_receipt(self, account, mod_uuid):
        """Newest sealed upload for one Mod: receipt id, Drive file, and hash."""
        with closing(self._connect()) as conn:
            row = conn.execute("""
                SELECT t.version_ref, t.archive_drive_id, t.content_sha256, t.game_key, t.mod_uuid
                FROM backup_tasks t
                JOIN backup_batches b ON b.batch_id = t.batch_id
                WHERE b.account_key = ? AND t.mod_uuid = ? AND t.task_state = 'COMPLETED'
                  AND COALESCE(t.version_ref, '') <> ''
                  AND COALESCE(t.archive_drive_id, '') <> ''
                  AND COALESCE(t.content_sha256, '') <> ''
                ORDER BY b.queued_seq DESC, t.task_id DESC
                LIMIT 1
            """, (account, mod_uuid)).fetchone()
        if row is None:
            return None
        return {key: row[key] for key in row.keys()}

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

    def _set_task(self, conn, batch, task, state, code="", *, version=None, content_sha256=None,
                  archive_drive_id=None, detail=""):
        if state in TASK_PHASES:
            phase = state
        elif state in ("COMPLETED", "SKIPPED"):
            phase = "COMPLETED"
        elif state == "PENDING":
            phase = "PENDING"
        else:
            phase = task["current_phase"]
        reason = _public_task_detail(detail) or ERROR_REASONS.get(code, "")
        conn.execute("""
            UPDATE backup_tasks SET task_state=?, current_phase=?, run_epoch=?, updated_at=?,
                                    attempt_count=attempt_count+?, error_code=?, error_reason=?,
                                    version_ref=?, content_sha256=?, archive_drive_id=?
            WHERE task_id=?
        """, (state, phase, batch["run_epoch"], time.time(), int(state == "SCANNING"),
              code, reason, version, content_sha256, archive_drive_id or "", task["task_id"]))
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
            if conn.execute("PRAGMA user_version").fetchone()[0] >= 2:
                conn.execute(
                    "UPDATE backup_archives SET archive_state='INVALID' "
                    "WHERE task_id IN (SELECT task_id FROM backup_tasks WHERE batch_id=? AND task_state='CANCELLED') "
                    "AND archive_state != 'INVALID'",
                    (batch["batch_id"],),
                )
        else:
            task = self._active_task(conn, batch)
            if task:
                self._set_task(conn, batch, task, "PAUSED", code)
                if code == "APP_SHUTDOWN":
                    confirmed_bytes = (
                        int(task["confirmed_bytes"])
                        if "confirmed_bytes" in task.keys() and task["confirmed_bytes"] is not None
                        else 0
                    )
                    payload = json.dumps(
                        {
                            "reason": "APP_SHUTDOWN",
                            "phase": task["current_phase"],
                            "confirmed_bytes": confirmed_bytes,
                            "paused_at": time.time(),
                        },
                        ensure_ascii=False,
                        separators=(",", ":"),
                    )
                    conn.execute(
                        "UPDATE backup_tasks SET checkpoint=?, updated_at=? WHERE task_id=?",
                        (payload, time.time(), task["task_id"]),
                    )
        self._set_batch(conn, batch, state, code)
        conn.execute("""
            UPDATE backup_execution_slot SET batch_id=NULL,run_epoch=NULL,heartbeat_at=NULL,lease_until=NULL
            WHERE slot_id=1 AND batch_id=? AND run_epoch=?
        """, (batch["batch_id"], batch["run_epoch"]))

    def request_stop(self, account, batch_id, *, cancel=False, error_code=""):
        with self.transaction() as conn:
            batch = self._batch(conn, batch_id, _token(account))
            state = batch["state"]
            code = str(error_code or "")
            if state in ("RUNNING", "PAUSING"):
                if code == "APP_SHUTDOWN" and not cancel:
                    action = "PAUSE"
                    if batch["stop_action"] != action or batch["error_code"] != code:
                        self._set_batch(conn, batch, "PAUSING", code=code, stop_action=action)
                else:
                    action = "CANCEL" if cancel or batch["stop_action"] == "CANCEL" else "PAUSE"
                    next_code = code or batch["error_code"]
                    if batch["stop_action"] != action or (code and batch["error_code"] != code):
                        self._set_batch(conn, batch, "PAUSING", code=next_code, stop_action=action)
            elif state in ("QUEUED", "PAUSED", "BLOCKED"):
                target_state = "CANCELLED" if cancel else "PAUSED"
                self._stop(conn, batch, target_state, "" if cancel else code)
            elif state != "CANCELLED" or not cancel:
                raise BatchError("INVALID_STATE")

    def reconcile_startup_batches(self):
        """Idempotently recover orphaned RUNNING/PAUSING batches and clear stale execution slot."""
        recovered = []
        with self.transaction() as conn:
            rows = conn.execute("""
                SELECT * FROM backup_batches WHERE state IN ('RUNNING', 'PAUSING')
                ORDER BY queued_seq
            """).fetchall()
            for batch in rows:
                if batch["stop_action"] == "CANCEL":
                    self._stop(conn, batch, "CANCELLED")
                else:
                    code = "APP_SHUTDOWN" if batch["error_code"] == "APP_SHUTDOWN" else "WORKER_LOST"
                    # Pause any in-flight TASK_PHASES tasks for this batch (even if run_epoch drifted).
                    in_flight = conn.execute("""
                        SELECT * FROM backup_tasks WHERE batch_id=?
                        AND task_state IN ('SCANNING','PACKAGING','VERIFYING','UPLOADING','REMOTE_VERIFYING','COMMITTING')
                    """, (batch["batch_id"],)).fetchall()
                    active = self._active_task(conn, batch)
                    active_id = active["task_id"] if active else None
                    for task in in_flight:
                        if task["task_id"] != active_id:
                            self._set_task(conn, batch, task, "PAUSED", code)
                    self._stop(conn, batch, "PAUSED", code)
                recovered.append(batch["batch_id"])
            conn.execute("""
                UPDATE backup_execution_slot
                SET batch_id=NULL, run_epoch=NULL, heartbeat_at=NULL, lease_until=NULL
                WHERE slot_id=1 AND batch_id IS NOT NULL
            """)
        return recovered

    def _reset_failed_task_for_retry(self, conn, batch, task, *, archives_enabled):
        """Unified failed-task reset used by both single-item retry and batch retry."""
        needs_rearchive = (
            task_needs_rearchive(task, archives_enabled=archives_enabled)
            or task["task_state"] in ("ERROR", "ARCHIVE_INVALID")
            or task["error_code"] == "ARCHIVE_INVALID"
        )
        if needs_rearchive:
            conn.execute(
                "UPDATE backup_tasks SET checkpoint='' WHERE task_id=?",
                (task["task_id"],),
            )
            if archives_enabled:
                conn.execute(
                    "UPDATE backup_tasks SET confirmed_bytes=0 WHERE task_id=?",
                    (task["task_id"],),
                )
                conn.execute(
                    "UPDATE backup_archives SET archive_state='INVALID' "
                    "WHERE task_id=? AND archive_state != 'INVALID'",
                    (task["task_id"],),
                )
        self._set_task(conn, batch, task, "PENDING")

    def failed_retry_targets(self, account, batch_id, task_ids=None):
        """Failed rows a batch or single-row retry would accept, including ARCHIVE_INVALID/ERROR."""
        with self.transaction() as conn:
            batch = self._batch(conn, batch_id, _token(account))
            rows, _version = self._load_failed_retry(conn, batch, task_ids)
            return [dict(row) for row in rows]

    def _load_failed_retry(self, conn, batch, task_ids):
        # QUEUED / RUNNING / PAUSING already have a worker or a queue slot.
        # PARTIAL / FAILED / PAUSED / BLOCKED / CANCELLED may still carry failed rows
        # surfaced in Failed Management; retrying re-queues them through the same path.
        if batch["state"] not in (
            "PARTIAL", "FAILED", "QUEUED", "RUNNING", "PAUSING",
            "PAUSED", "BLOCKED", "CANCELLED",
        ):
            raise BatchError("INVALID_STATE")
        version = conn.execute("PRAGMA user_version").fetchone()[0]
        where_clause = (
            "WHERE t.batch_id=? AND t.task_state NOT IN ('COMPLETED', 'SKIPPED') "
            "AND (t.task_state IN ('FAILED', 'ERROR', 'ARCHIVE_INVALID') "
            "OR t.error_code = 'ARCHIVE_INVALID')"
        )
        if version >= 2:
            sql = f"""
                SELECT t.*, COALESCE(a.archive_state, '') AS archive_state
                FROM backup_tasks t
                LEFT JOIN backup_archives a ON a.task_id = t.task_id
                {where_clause}
            """
        else:
            sql = f"""
                SELECT t.*, '' AS archive_state
                FROM backup_tasks t
                {where_clause}
            """
        rows = list(conn.execute(sql, (batch["batch_id"],)).fetchall())
        if task_ids is not None:
            selected = {int(task_id) for task_id in task_ids}
            if not selected or selected - {row["task_id"] for row in rows}:
                raise BatchError("INVALID_REQUEST")
            rows = [row for row in rows if row["task_id"] in selected]
        if not rows:
            raise BatchError("INVALID_REQUEST")
        return rows, version

    def resume(self, account, batch_id, *, retry_failed=False, task_ids=None):
        with self.transaction() as conn:
            batch = self._batch(conn, batch_id, _token(account))
            if retry_failed:
                rows, version = self._load_failed_retry(conn, batch, task_ids)
            else:
                if batch["state"] not in ("PAUSED", "BLOCKED"):
                    raise BatchError("INVALID_STATE")
                rows = conn.execute("""
                    SELECT * FROM backup_tasks WHERE batch_id=? AND task_state='PAUSED'
                """, (batch_id,)).fetchall()
                if task_ids is not None:
                    raise BatchError("INVALID_REQUEST")
                version = 0
            for task in rows:
                if retry_failed:
                    self._reset_failed_task_for_retry(
                        conn, batch, task, archives_enabled=version >= 2
                    )
                else:
                    self._set_task(conn, batch, task, "PENDING")
            # A running worker is the owner of this batch. Flipping it back to
            # QUEUED would drop its epoch and surface as "任务当前状态不允许此操作".
            if not retry_failed or batch["state"] in (
                "PARTIAL", "FAILED", "PAUSED", "BLOCKED", "CANCELLED"
            ):
                self._set_batch(conn, batch, "QUEUED")

    def cancel_task(self, account, batch_id, task_id):
        """Cancel a single queued or in-progress task without cancelling the whole batch."""
        with self.transaction() as conn:
            batch = self._batch(conn, batch_id, _token(account))
            task = conn.execute(
                "SELECT * FROM backup_tasks WHERE batch_id=? AND task_id=?",
                (batch["batch_id"], int(task_id)),
            ).fetchone()
            if not task:
                raise BatchError("INVALID_REQUEST")
            state = task["task_state"]
            if state == "CANCELLED":
                return dict(task)
            if state in ("COMPLETED", "SKIPPED", "FAILED"):
                raise BatchError("INVALID_STATE")
            self._set_task(conn, batch, task, "CANCELLED")
            if conn.execute("PRAGMA user_version").fetchone()[0] >= 2:
                conn.execute(
                    "UPDATE backup_archives SET archive_state='INVALID' "
                    "WHERE task_id=? AND archive_state != 'INVALID'",
                    (task["task_id"],),
                )
            remaining = conn.execute("""
                SELECT COUNT(*) FROM backup_tasks WHERE batch_id=?
                AND task_state NOT IN ('COMPLETED', 'SKIPPED', 'FAILED', 'CANCELLED')
            """, (batch["batch_id"],)).fetchone()[0]
            if remaining == 0 and batch["state"] not in BATCH_FINAL:
                counts = {
                    row["task_state"]: row["c"]
                    for row in conn.execute(
                        "SELECT task_state, COUNT(*) AS c FROM backup_tasks "
                        "WHERE batch_id=? GROUP BY task_state",
                        (batch["batch_id"],),
                    ).fetchall()
                }
                done_n = counts.get("COMPLETED", 0) + counts.get("SKIPPED", 0)
                failed_n = counts.get("FAILED", 0)
                if done_n > 0 and (failed_n > 0 or counts.get("CANCELLED", 0) > 0):
                    final_state = "PARTIAL"
                elif failed_n > 0:
                    final_state = "FAILED"
                elif done_n > 0:
                    final_state = "COMPLETED"
                else:
                    final_state = "CANCELLED"
                self._set_batch(conn, batch, final_state)
                conn.execute("""
                    UPDATE backup_execution_slot SET batch_id=NULL,run_epoch=NULL,heartbeat_at=NULL,lease_until=NULL
                    WHERE slot_id=1 AND batch_id=? AND run_epoch=?
                """, (batch["batch_id"], batch["run_epoch"]))
            return dict(task)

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
                is_cancel = batch["stop_action"] == "CANCEL"
                self._stop(conn, batch, "CANCELLED" if is_cancel else "PAUSED", "" if is_cancel else batch["error_code"])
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
                is_cancel = batch["stop_action"] == "CANCEL"
                self._stop(conn, batch, "CANCELLED" if is_cancel else "PAUSED", "" if is_cancel else batch["error_code"])
                return False
            if block_code:
                if retry_after is not None:
                    conn.execute("UPDATE backup_batches SET retry_at=? WHERE batch_id=?",
                                 (time.time() + retry_after, batch["batch_id"]))
                self._stop(conn, batch, "BLOCKED", block_code)
                return False
            return True

    def _result(self, epoch, task_id, code="", *, verified_version=None, content_sha256=None,
                archive_drive_id="", skip=False, require_commit=False, detail=""):
        with self.transaction(library=True) as conn:
            batch = self._owned(conn, epoch)
            task = self._active_task(conn, batch)
            if task is None or task["task_id"] != task_id or batch["stop_action"]:
                raise BatchError("INVALID_STATE")
            if require_commit and task["task_state"] != "COMMITTING":
                raise BatchError("INVALID_STATE")
            state, version = "FAILED", None
            resolved_archive_id = str(archive_drive_id or "")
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
                            SELECT t.version_ref, t.archive_drive_id FROM backup_tasks t JOIN backup_batches b USING(batch_id)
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
                        if not resolved_archive_id:
                            resolved_archive_id = prior["archive_drive_id"] or ""
                    elif verified_version:
                        state, version = "COMPLETED", _token(verified_version)
                    else:
                        raise BatchError("VERSION_REQUIRED")
            self._set_task(conn, batch, task, state, code, version=version,
                           content_sha256=content_sha256 if version else None,
                           archive_drive_id=resolved_archive_id if version else "",
                           detail=detail if state == "FAILED" else "")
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
