"""Independent SQLite records for Mod archive compression.

The file lives beside the main database, under ``custom_features/``. It is not
the SMM business database and must not be used for registration or deployment.
"""
from __future__ import annotations

import sqlite3
import threading
import uuid
from pathlib import Path

# Initial form suggestions for this machine. Saved settings replace them per game.
SUGGESTED_SETTINGS = {
    "source_dir": r"E:\mod\赛博朋克2077",
    "output_dir": r"F:\temp\bandzip",
    "tool_path": r"D:\Software\Bandzip\bc.exe",
    "format": "7z",
    "level": 9,
    "open_output": False,
}

PAGE_SIZE = 20


def records_path_for(main_db: Path) -> Path:
    return Path(main_db).resolve().parent / "custom_features" / "mod_archive_records.db"


class ArchiveStore:
    def __init__(self, path: Path):
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
        self._conn = sqlite3.connect(str(self.path), check_same_thread=False, timeout=30)
        self._conn.row_factory = sqlite3.Row
        self._conn.execute("PRAGMA journal_mode = WAL")
        self._conn.execute("PRAGMA busy_timeout = 5000")
        self._conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS settings (
                game_id TEXT PRIMARY KEY,
                source_dir TEXT NOT NULL,
                output_dir TEXT NOT NULL,
                tool_path TEXT NOT NULL,
                format TEXT NOT NULL,
                level INTEGER NOT NULL,
                open_output INTEGER NOT NULL,
                updated_at TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS file_cache (
                internal_id TEXT NOT NULL,
                source_identity TEXT NOT NULL,
                rel_path TEXT NOT NULL,
                size INTEGER NOT NULL,
                mtime_ns INTEGER NOT NULL,
                sha256 TEXT NOT NULL,
                PRIMARY KEY (internal_id, source_identity, rel_path)
            );
            CREATE TABLE IF NOT EXISTS success_snapshots (
                game_id TEXT NOT NULL,
                internal_id TEXT NOT NULL,
                mod_pk INTEGER NOT NULL,
                output_identity TEXT NOT NULL,
                config_fingerprint TEXT NOT NULL,
                source_identity TEXT NOT NULL,
                source_folder TEXT NOT NULL,
                archive_path TEXT NOT NULL,
                content_fingerprint TEXT NOT NULL,
                archive_size INTEGER NOT NULL,
                archive_mtime_ns INTEGER NOT NULL,
                succeeded_at TEXT NOT NULL,
                PRIMARY KEY (game_id, internal_id, output_identity, config_fingerprint)
            );
            CREATE TABLE IF NOT EXISTS archive_claims (
                output_identity TEXT NOT NULL,
                archive_key TEXT NOT NULL,
                game_id TEXT NOT NULL,
                internal_id TEXT NOT NULL,
                PRIMARY KEY (output_identity, archive_key)
            );
            CREATE TABLE IF NOT EXISTS runs (
                run_id TEXT PRIMARY KEY,
                game_id TEXT NOT NULL,
                source_dir TEXT NOT NULL,
                output_dir TEXT NOT NULL,
                started_at TEXT NOT NULL,
                finished_at TEXT,
                state TEXT NOT NULL,
                summary TEXT NOT NULL DEFAULT ''
            );
            CREATE TABLE IF NOT EXISTS run_items (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                run_id TEXT NOT NULL,
                game_id TEXT NOT NULL,
                internal_id TEXT NOT NULL,
                mod_name TEXT NOT NULL,
                kind TEXT NOT NULL,
                status TEXT NOT NULL,
                archive_path TEXT NOT NULL DEFAULT '',
                archive_size INTEGER,
                message TEXT NOT NULL DEFAULT '',
                created_at TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS run_logs (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                run_id TEXT NOT NULL,
                at TEXT NOT NULL,
                level TEXT NOT NULL,
                message TEXT NOT NULL
            );
            CREATE INDEX IF NOT EXISTS idx_run_items_run ON run_items(run_id, id);
            CREATE INDEX IF NOT EXISTS idx_run_logs_run ON run_logs(run_id, id);
            CREATE INDEX IF NOT EXISTS idx_runs_game ON runs(game_id, started_at);
            """
        )
        self._conn.commit()

    def close(self) -> None:
        with self._lock:
            self._conn.close()

    def settings_for(self, game_id: str) -> dict:
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM settings WHERE game_id=?", (str(game_id),)
            ).fetchone()
        if row is None:
            return {"game_id": str(game_id), "saved": False, **SUGGESTED_SETTINGS}
        return {
            "game_id": str(game_id),
            "saved": True,
            "source_dir": row["source_dir"],
            "output_dir": row["output_dir"],
            "tool_path": row["tool_path"],
            "format": row["format"],
            "level": int(row["level"]),
            "open_output": bool(row["open_output"]),
        }

    def save_settings(self, game_id: str, values: dict, updated_at: str) -> dict:
        with self._lock:
            self._conn.execute(
                """
                INSERT INTO settings(game_id, source_dir, output_dir, tool_path, format, level, open_output, updated_at)
                VALUES(?,?,?,?,?,?,?,?)
                ON CONFLICT(game_id) DO UPDATE SET
                    source_dir=excluded.source_dir,
                    output_dir=excluded.output_dir,
                    tool_path=excluded.tool_path,
                    format=excluded.format,
                    level=excluded.level,
                    open_output=excluded.open_output,
                    updated_at=excluded.updated_at
                """,
                (
                    str(game_id),
                    values["source_dir"],
                    values["output_dir"],
                    values["tool_path"],
                    values["format"],
                    int(values["level"]),
                    1 if values["open_output"] else 0,
                    updated_at,
                ),
            )
            self._conn.commit()
        return self.settings_for(game_id)

    def file_map(self, internal_id: str, source_identity: str) -> dict[str, tuple[int, int, str]]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT rel_path, size, mtime_ns, sha256 FROM file_cache WHERE internal_id=? AND source_identity=?",
                (internal_id, source_identity),
            ).fetchall()
        return {row["rel_path"]: (int(row["size"]), int(row["mtime_ns"]), row["sha256"]) for row in rows}

    def replace_file_cache(self, internal_id: str, source_identity: str, rows: list[tuple[str, int, int, str]]) -> None:
        with self._lock:
            self._conn.execute(
                "DELETE FROM file_cache WHERE internal_id=? AND source_identity=?",
                (internal_id, source_identity),
            )
            self._conn.executemany(
                "INSERT INTO file_cache(internal_id, source_identity, rel_path, size, mtime_ns, sha256) VALUES(?,?,?,?,?,?)",
                [(internal_id, source_identity, rel, size, mtime_ns, digest) for rel, size, mtime_ns, digest in rows],
            )
            self._conn.commit()

    def snapshot(self, game_id: str, internal_id: str, output_identity: str, config_fingerprint: str):
        with self._lock:
            return self._conn.execute(
                """
                SELECT * FROM success_snapshots
                WHERE game_id=? AND internal_id=? AND output_identity=? AND config_fingerprint=?
                """,
                (game_id, internal_id, output_identity, config_fingerprint),
            ).fetchone()

    def has_success(self, game_id: str, internal_id: str, output_identity: str) -> bool:
        with self._lock:
            row = self._conn.execute(
                """
                SELECT 1 FROM success_snapshots
                WHERE game_id=? AND internal_id=? AND output_identity=? LIMIT 1
                """,
                (game_id, internal_id, output_identity),
            ).fetchone()
        return row is not None

    def write_success(self, row: dict) -> None:
        with self._lock:
            self._conn.execute(
                """
                INSERT INTO success_snapshots(
                    game_id, internal_id, mod_pk, output_identity, config_fingerprint,
                    source_identity, source_folder, archive_path, content_fingerprint,
                    archive_size, archive_mtime_ns, succeeded_at
                ) VALUES(?,?,?,?,?,?,?,?,?,?,?,?)
                ON CONFLICT(game_id, internal_id, output_identity, config_fingerprint) DO UPDATE SET
                    mod_pk=excluded.mod_pk,
                    source_identity=excluded.source_identity,
                    source_folder=excluded.source_folder,
                    archive_path=excluded.archive_path,
                    content_fingerprint=excluded.content_fingerprint,
                    archive_size=excluded.archive_size,
                    archive_mtime_ns=excluded.archive_mtime_ns,
                    succeeded_at=excluded.succeeded_at
                """,
                (
                    row["game_id"], row["internal_id"], int(row["mod_pk"]), row["output_identity"],
                    row["config_fingerprint"], row["source_identity"], row["source_folder"],
                    row["archive_path"], row["content_fingerprint"], int(row["archive_size"]),
                    int(row["archive_mtime_ns"]), row["succeeded_at"],
                ),
            )
            self._conn.commit()

    def touch_archive_stat(self, game_id: str, internal_id: str, output_identity: str, config_fingerprint: str, size: int, mtime_ns: int) -> None:
        with self._lock:
            self._conn.execute(
                """
                UPDATE success_snapshots SET archive_size=?, archive_mtime_ns=?
                WHERE game_id=? AND internal_id=? AND output_identity=? AND config_fingerprint=?
                """,
                (int(size), int(mtime_ns), game_id, internal_id, output_identity, config_fingerprint),
            )
            self._conn.commit()

    def take_claim(self, output_identity: str, archive_key: str, game_id: str, internal_id: str, archive_exists: bool) -> str | None:
        """Reserve an archive name. None means this mod may write it."""
        with self._lock:
            row = self._conn.execute(
                "SELECT game_id, internal_id FROM archive_claims WHERE output_identity=? AND archive_key=?",
                (output_identity, archive_key),
            ).fetchone()
            if row is not None and (row["game_id"] != game_id or row["internal_id"] != internal_id):
                return "目标名称已被其他 Mod 的归档占用"
            if row is None and archive_exists:
                return "目标位置已有不属于本功能的同名归档"
            if row is None:
                self._conn.execute(
                    "INSERT INTO archive_claims(output_identity, archive_key, game_id, internal_id) VALUES(?,?,?,?)",
                    (output_identity, archive_key, game_id, internal_id),
                )
                self._conn.commit()
        return None

    def ensure_own_claim(self, output_identity: str, archive_key: str, game_id: str, internal_id: str) -> str | None:
        with self._lock:
            row = self._conn.execute(
                "SELECT game_id, internal_id FROM archive_claims WHERE output_identity=? AND archive_key=?",
                (output_identity, archive_key),
            ).fetchone()
            if row is not None and (row["game_id"] != game_id or row["internal_id"] != internal_id):
                return "目标名称已被其他 Mod 的归档占用"
            if row is None:
                self._conn.execute(
                    "INSERT INTO archive_claims(output_identity, archive_key, game_id, internal_id) VALUES(?,?,?,?)",
                    (output_identity, archive_key, game_id, internal_id),
                )
                self._conn.commit()
        return None

    def begin_run(self, game_id: str, source_dir: str, output_dir: str, started_at: str) -> str:
        run_id = uuid.uuid4().hex
        with self._lock:
            self._conn.execute(
                "INSERT INTO runs(run_id, game_id, source_dir, output_dir, started_at, state, summary) VALUES(?,?,?,?,?,'running','')",
                (run_id, game_id, source_dir, output_dir, started_at),
            )
            self._conn.commit()
        return run_id

    def finish_run(self, run_id: str, state: str, summary: str, finished_at: str) -> None:
        with self._lock:
            self._conn.execute(
                "UPDATE runs SET state=?, summary=?, finished_at=? WHERE run_id=?",
                (state, summary, finished_at, run_id),
            )
            self._conn.commit()

    def add_item(self, row: dict) -> None:
        with self._lock:
            self._conn.execute(
                """
                INSERT INTO run_items(
                    run_id, game_id, internal_id, mod_name, kind, status,
                    archive_path, archive_size, message, created_at
                ) VALUES(?,?,?,?,?,?,?,?,?,?)
                """,
                (
                    row["run_id"], row["game_id"], row["internal_id"], row["mod_name"],
                    row["kind"], row["status"], row.get("archive_path") or "",
                    row.get("archive_size"), row.get("message") or "", row["created_at"],
                ),
            )
            self._conn.commit()

    def add_log(self, run_id: str, at: str, level: str, message: str) -> None:
        with self._lock:
            self._conn.execute(
                "INSERT INTO run_logs(run_id, at, level, message) VALUES(?,?,?,?)",
                (run_id, at, level, message[:500]),
            )
            self._conn.commit()

    def latest_run(self, game_id: str):
        with self._lock:
            return self._conn.execute(
                "SELECT * FROM runs WHERE game_id=? ORDER BY started_at DESC, rowid DESC LIMIT 1",
                (str(game_id),),
            ).fetchone()

    def run_by_id(self, run_id: str):
        with self._lock:
            return self._conn.execute("SELECT * FROM runs WHERE run_id=?", (run_id,)).fetchone()

    def items_page(self, run_id: str, page: int, page_size: int = PAGE_SIZE) -> dict:
        page = max(0, int(page))
        with self._lock:
            total = self._conn.execute(
                "SELECT COUNT(*) AS n FROM run_items WHERE run_id=?", (run_id,)
            ).fetchone()["n"]
            rows = self._conn.execute(
                """
                SELECT * FROM run_items WHERE run_id=?
                ORDER BY CASE status WHEN 'failed' THEN 0 ELSE 1 END, id
                LIMIT ? OFFSET ?
                """,
                (run_id, int(page_size), page * int(page_size)),
            ).fetchall()
            counts = self._conn.execute(
                "SELECT status, COUNT(*) AS n FROM run_items WHERE run_id=? GROUP BY status",
                (run_id,),
            ).fetchall()
        by_status = {row["status"]: int(row["n"]) for row in counts}
        return {
            "total": int(total),
            "page": page,
            "pages": max(1, (int(total) + page_size - 1) // page_size) if total else 1,
            "compressed": by_status.get("success", 0),
            "skipped": by_status.get("skipped", 0),
            "failed": by_status.get("failed", 0),
            "items": [dict(row) for row in rows],
        }

    def logs_for(self, run_id: str, limit: int = 2000) -> list[dict]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT id, at, level, message FROM run_logs WHERE run_id=? ORDER BY id DESC LIMIT ?",
                (run_id, int(limit)),
            ).fetchall()
        return [dict(row) for row in reversed(rows)]
