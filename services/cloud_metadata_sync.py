"""Metadata-only cloud sync.

The running app stores this catalog in the Google Drive account SMM is
already connected to, under ``SMM/SMM_Metadata_Vault/``. Covers and offline
pages are content-addressed files in that vault. A SQLite cloud stand-in
remains available for tests that pass an explicit backend.

Local paths are never part of a cloud document. A full calibration writes
``catalog_manifest.json.zst`` once, then uploads missing covers and offline
pages concurrently. Pull merges human edits and collected fields by their
own timestamps. A library with no local mod files is still readable; those
cards are marked ``missing_local``.
"""
from __future__ import annotations

import json
import logging
import os
import sqlite3
import threading
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any
from uuid import uuid4

from core.cas_blob_store import (
    compress_snapshot,
    cover_object_key,
    decompress_snapshot,
    game_cover_object_key,
    sha256_hex,
    snapshot_object_key,
)
from services.cloud_meta_cache import CloudMetaCache, catalog_fingerprint

logger = logging.getLogger(__name__)

# Structured catalog is uploaded once per full push. Blob transfers run in
# batches of this size; the catalog file is not rewritten after each batch.
BLOB_BATCH = 100
OUTBOX_FOLD_THRESHOLD = 100
BLOB_WORKERS = 4
YIELD_WORKERS = 2
BLOB_BATCH_PAUSE = 0.2
RATE_LIMIT_BACKOFF = (3.0, 6.0, 15.0)
BULK_BATCH = BLOB_BATCH
YIELD_BATCH = BLOB_BATCH
YIELD_BACKOFF_SECONDS = 0.0
_backup_uploads = 0
_backup_upload_lock = threading.Lock()


class MetadataRateLimit(OSError):
    """Drive answered 429, or 403 with a rate-limit reason."""

    def __init__(self, message: str, status: int = 429) -> None:
        super().__init__(message)
        self.status_code = int(status)


@contextmanager
def metadata_yields_to_backup():
    """Mark a heavy cloud-backup upload so metadata blob workers drop to 2."""
    global _backup_uploads
    with _backup_upload_lock:
        _backup_uploads += 1
    try:
        yield
    finally:
        with _backup_upload_lock:
            _backup_uploads = max(0, _backup_uploads - 1)


def backup_upload_active() -> bool:
    with _backup_upload_lock:
        return _backup_uploads > 0


def _is_rate_limit(exc: BaseException) -> bool:
    """True only for HTTP 429 and for 403 responses that are rate limits."""
    if isinstance(exc, MetadataRateLimit):
        return True
    status = getattr(exc, "status_code", None)
    if status == 429:
        return True
    if str(getattr(exc, "code", "") or "") == "RATE_LIMITED":
        return True
    text = " ".join(str(exc).split()).lower()
    compact = text.replace(" ", "")
    if "429" in text or "rate limit" in text or "ratelimit" in compact or "ratelimited" in compact:
        return True
    if status == 403 and "rate" in text and "storage" not in text:
        return True
    return False


def _failure_summary(exc: BaseException) -> str:
    text = " ".join(str(exc).split())
    kind = type(exc).__name__
    if not text:
        text = kind
    elif kind not in text:
        text = f"{kind}: {text}"
    return text[:180]


def _event_label(event: dict) -> str:
    document = event.get("document") if isinstance(event.get("document"), dict) else {}
    name = str(document.get("title") or document.get("name") or document.get("display_name") or "").strip()
    entity = str(event.get("canonical_id") or document.get("canonical_id") or "").strip()
    if name and entity and name != entity:
        return f"{name} ({entity})"
    return entity or name or "未知对象"


def _cycle_failure_message(exc: BaseException) -> str:
    """Log line for a crashed sync loop. Always includes the exception type."""
    return "同步循环失败 (" + _failure_summary(exc) + ")"


def _verify_summary(result: dict) -> str:
    """Wording for the settings verify line.

    Pending counts every unsent outbox row, whether it came from a full catalog
    pack or an ordinary edit. Zero missing documents and zero missing blobs are
    never described as a failed check.
    """
    pending = int(result.get("pending_unsent") or 0)
    missing_docs = int(result.get("missing_count") or 0)
    missing_blobs = int(result.get("hash_missing_count") or 0)
    if missing_docs == 0 and missing_blobs == 0:
        if pending <= 0:
            blobs = int(result.get("blob_count") or 0)
            return f"核对通过：全库结构化元数据与 {blobs} 个 Blob 完整无缺失"
        return f"已上云数据完整（零缺失）· 另有 {pending} 项校准任务正在同步中"
    loss = f"核对未通过：已上云项缺失 {missing_docs}，Blob 缺失 {missing_blobs}"
    if pending:
        return loss + f" · 另有 {pending} 项待发送（未计入缺失）"
    return loss

LOCAL_ONLY_FIELDS = frozenset({
    "source_path",
    "archive_path",
    "last_known_path",
    "deploy_path",
    "custom_deploy_path",
    "cover_path",
    "offline_path",
})
HUMAN_FIELDS = (
    "title", "display_name", "user_notes", "favorite", "tags", "collections",
    "collection_order", "category", "type_id", "type_name",
    "enabled", "deploy_status", "load_position",
    "name", "note", "created_at", "members",
)
COLLECTED_FIELDS = ("description", "cover_sha256", "snapshot_sha256")

_ENGINE = None


_STAMP = 0
_STAMP_LOCK = threading.Lock()


def utc_now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def next_human_stamp() -> str:
    """Later enqueues sort after earlier ones, including inside the same second."""
    global _STAMP
    with _STAMP_LOCK:
        _STAMP += 1
        seq = _STAMP
    second = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S")
    return f"{second}.{seq:06d}Z"


def stamp_rank(value: str) -> tuple[str, int]:
    text = str(value or "")
    if text.endswith("Z") and "." in text:
        head, frac = text[:-1].split(".", 1)
        try:
            return head, int(frac)
        except ValueError:
            return text, 0
    return (text[:-1] if text.endswith("Z") else text), 0


def _coerce_app_id(value) -> int:
    text = str(value or "").strip()
    if not text:
        return 0
    try:
        return int(float(text)) if "." in text else int(text)
    except (TypeError, ValueError):
        return 0


def _identity_keys(card: dict) -> tuple[int, str, str]:
    """Normalize app id, workshop id, and entity uuid before a product lookup.

    Cloud documents may say ``Steam``, ``4348910.0``, or carry the workshop id
    only inside ``canonical_id``. Those spellings are the same Mod.
    """
    canonical = str(card.get("canonical_id") or "").strip()
    platform = str(card.get("platform") or "").strip().lower()
    workshop = str(card.get("workshop_id") or card.get("external_id") or "").strip()
    entity = str(card.get("entity_uuid") or card.get("internal_id") or "").strip()
    app_id = _coerce_app_id(card.get("app_id"))
    parts = canonical.split(":")
    if len(parts) >= 3 and parts[0].lower() in {"steam", "workshop"}:
        platform = "steam"
        parsed = _coerce_app_id(parts[1])
        if parsed:
            app_id = parsed
        workshop = workshop or parts[2].strip()
    elif len(parts) >= 3 and parts[0].lower() == "custom" and not entity:
        entity = parts[2].strip()
    if platform == "steam" and not workshop and len(parts) >= 3:
        workshop = parts[2].strip()
    return app_id, workshop, entity


def _find_existing_mod(db, card: dict):
    """Return the local row for this cloud identity, across source labels.

    Same ``app_id`` + workshop id is one Mod even when one side says steam and
    the other says local/custom. A matching internal id wins first.
    """
    app_id, workshop, entity = _identity_keys(card)
    if entity:
        row = db._conn.execute(
            "SELECT mod_id FROM mods WHERE internal_id = ?",
            (entity,),
        ).fetchone()
        if row is not None:
            return row
    if app_id > 0 and workshop:
        return db._conn.execute(
            """
            SELECT mod_id FROM mods
            WHERE app_id = ? AND (external_id = ? OR workspace_id = ?)
            ORDER BY mod_id
            LIMIT 1
            """,
            (app_id, workshop, workshop),
        ).fetchone()
    return None


def canonical_id(*, platform: str, app_id: int, workshop_id: str = "", entity_uuid: str = "") -> str:
    """Cloud identity. This is not internal_id, mod_id, or workspace_id."""
    app = int(app_id)
    if str(platform or "").lower() == "steam" and str(workshop_id or "").strip():
        return f"steam:{app}:{str(workshop_id).strip()}"
    token = str(entity_uuid or "").strip() or str(uuid4())
    return f"custom:{app}:{token}"


def cloud_document(payload: dict) -> dict:
    """Drop every local path before a row is allowed to leave the machine."""
    return {key: value for key, value in payload.items() if key not in LOCAL_ONLY_FIELDS}


def merge_cloud_documents(current: dict, incoming: dict) -> dict:
    """Keep the newer human edit and the newer collected snapshot, including delete tombstones."""
    merged = cloud_document(current)
    if stamp_rank(str(incoming.get("human_updated_at") or "")) >= stamp_rank(str(current.get("human_updated_at") or "")):
        for field in HUMAN_FIELDS:
            if field in incoming:
                merged[field] = incoming[field]
        merged["is_deleted"] = int(incoming.get("is_deleted") or 0)
        merged["human_updated_at"] = incoming.get("human_updated_at") or ""
    if str(incoming.get("collected_updated_at") or "") >= str(current.get("collected_updated_at") or ""):
        for field in COLLECTED_FIELDS:
            if field in incoming:
                merged[field] = incoming[field]
        merged["collected_updated_at"] = incoming.get("collected_updated_at") or ""
        if incoming.get("description"):
            merged["description"] = incoming.get("description")
    for field in (
        "canonical_id", "kind", "platform", "app_id", "game_name", "workshop_id",
        "workspace_id", "entity_uuid", "game_version", "game_cover_sha256",
    ):
        if incoming.get(field) not in (None, ""):
            merged[field] = incoming[field]
    return cloud_document(merged)


def load_settings(config_path: Path | None = None) -> dict[str, str]:
    """Environment variables override ``config.json`` → ``cloud_metadata``."""
    data: dict[str, str] = {}
    if config_path is not None and Path(config_path).is_file():
        raw = json.loads(Path(config_path).read_text(encoding="utf-8"))
        block = raw.get("cloud_metadata") if isinstance(raw, dict) else None
        if isinstance(block, dict):
            data = {str(key): str(value) for key, value in block.items()}
    env_map = {
        "postgres_dsn": "SMM_METADATA_POSTGRES_DSN",
        "s3_endpoint": "SMM_METADATA_S3_ENDPOINT",
        "s3_bucket": "SMM_METADATA_S3_BUCKET",
        "s3_access_key": "SMM_METADATA_S3_ACCESS_KEY",
        "s3_secret_key": "SMM_METADATA_S3_SECRET_KEY",
        "s3_region": "SMM_METADATA_S3_REGION",
    }
    for key, env_name in env_map.items():
        value = os.environ.get(env_name, "").strip()
        if value:
            data[key] = value
    enabled = os.environ.get("SMM_METADATA_ENABLED", "").strip()
    if enabled:
        data["enabled"] = enabled
    return data


def bind_engine(engine) -> None:
    global _ENGINE
    _ENGINE = engine


def current_engine():
    return _ENGINE


def observe_cover(entity: str, data: bytes) -> str:
    """Hash a new cover and queue it. No engine bound means no upload."""
    if _ENGINE is None or not data:
        return ""
    return _ENGINE.attach_cover(entity, data)


def observe_snapshot(entity: str, html: bytes) -> str:
    if _ENGINE is None or not html:
        return ""
    return _ENGINE.attach_snapshot(entity, html)


class SqliteCloudBackend:
    """SQLite stand-in for the PostgreSQL metadata tier. Same documents, no network."""

    def __init__(self, path: Path | str) -> None:
        self.conn = sqlite3.connect(str(path), check_same_thread=False)
        self.conn.row_factory = sqlite3.Row
        self.conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS cloud_counter (id INTEGER PRIMARY KEY CHECK (id = 1), value INTEGER NOT NULL);
            INSERT OR IGNORE INTO cloud_counter(id, value) VALUES (1, 0);
            CREATE TABLE IF NOT EXISTS cloud_objects (
                canonical_id TEXT PRIMARY KEY,
                kind TEXT NOT NULL,
                revision INTEGER NOT NULL,
                document TEXT NOT NULL
            );
            """
        )

    def commit_document(self, kind: str, canonical: str, document: dict) -> int:
        clean = cloud_document(document)
        self.conn.execute("UPDATE cloud_counter SET value = value + 1 WHERE id = 1")
        revision = int(self.conn.execute("SELECT value FROM cloud_counter WHERE id = 1").fetchone()["value"])
        self.conn.execute(
            """
            INSERT INTO cloud_objects(canonical_id, kind, revision, document)
            VALUES (?, ?, ?, ?)
            ON CONFLICT(canonical_id) DO UPDATE SET
                kind = excluded.kind,
                revision = excluded.revision,
                document = excluded.document
            """,
            (canonical, kind, revision, json.dumps(clean, ensure_ascii=False, sort_keys=True)),
        )
        self.conn.commit()
        return revision

    def changes_since(self, revision: int) -> list[dict]:
        rows = self.conn.execute(
            "SELECT canonical_id, kind, revision, document FROM cloud_objects WHERE revision > ? ORDER BY revision",
            (int(revision),),
        ).fetchall()
        found = []
        for row in rows:
            document = json.loads(row["document"])
            document["revision"] = int(row["revision"])
            document["kind"] = row["kind"]
            found.append(document)
        return found

    def get(self, canonical: str) -> dict | None:
        row = self.conn.execute(
            "SELECT document, revision, kind FROM cloud_objects WHERE canonical_id = ?",
            (canonical,),
        ).fetchone()
        if row is None:
            return None
        document = json.loads(row["document"])
        document["revision"] = int(row["revision"])
        document["kind"] = row["kind"]
        return document


class PostgresMetadataBackend:
    """PostgreSQL / Supabase adapter. Tests use SqliteCloudBackend instead."""

    SCHEMA = """
    CREATE TABLE IF NOT EXISTS cloud_counter (id INTEGER PRIMARY KEY CHECK (id = 1), value BIGINT NOT NULL);
    CREATE TABLE IF NOT EXISTS cloud_objects (
        canonical_id TEXT PRIMARY KEY,
        kind TEXT NOT NULL,
        revision BIGINT NOT NULL,
        document JSONB NOT NULL
    );
    """

    def __init__(self, dsn: str) -> None:
        self.dsn = str(dsn or "").strip()
        if not self.dsn:
            raise ValueError("postgres dsn is empty")

    def connect(self):
        import psycopg
        return psycopg.connect(self.dsn)

    def ensure(self) -> None:
        with self.connect() as conn:
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS cloud_counter (
                    id INTEGER PRIMARY KEY CHECK (id = 1),
                    value BIGINT NOT NULL
                )
                """
            )
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS cloud_objects (
                    canonical_id TEXT PRIMARY KEY,
                    kind TEXT NOT NULL,
                    revision BIGINT NOT NULL,
                    document JSONB NOT NULL
                )
                """
            )
            conn.execute(
                "INSERT INTO cloud_counter(id, value) VALUES (1, 0) ON CONFLICT (id) DO NOTHING"
            )
            conn.commit()

    def commit_document(self, kind: str, canonical: str, document: dict) -> int:
        self.ensure()
        payload = json.dumps(cloud_document(document), ensure_ascii=False, sort_keys=True)
        with self.connect() as conn:
            conn.execute("UPDATE cloud_counter SET value = value + 1 WHERE id = 1")
            revision = int(conn.execute("SELECT value FROM cloud_counter WHERE id = 1").fetchone()[0])
            conn.execute(
                """
                INSERT INTO cloud_objects(canonical_id, kind, revision, document)
                VALUES (%s, %s, %s, %s::jsonb)
                ON CONFLICT (canonical_id) DO UPDATE SET
                    kind = EXCLUDED.kind,
                    revision = EXCLUDED.revision,
                    document = EXCLUDED.document
                """,
                (canonical, kind, revision, payload),
            )
            conn.commit()
        return revision

    def changes_since(self, revision: int) -> list[dict]:
        self.ensure()
        with self.connect() as conn:
            rows = conn.execute(
                """
                SELECT canonical_id, kind, revision, document
                FROM cloud_objects WHERE revision > %s ORDER BY revision
                """,
                (int(revision),),
            ).fetchall()
        found = []
        for row in rows:
            raw = row[3]
            document = raw if isinstance(raw, dict) else json.loads(raw)
            document["revision"] = int(row[2])
            document["kind"] = row[1]
            document["canonical_id"] = row[0]
            found.append(document)
        return found

    def get(self, canonical: str) -> dict | None:
        self.ensure()
        with self.connect() as conn:
            row = conn.execute(
                "SELECT document, revision, kind FROM cloud_objects WHERE canonical_id = %s",
                (canonical,),
            ).fetchone()
        if row is None:
            return None
        raw = row[0]
        document = raw if isinstance(raw, dict) else json.loads(raw)
        document["revision"] = int(row[1])
        document["kind"] = row[2]
        return document


@dataclass
class PushResult:
    committed: int
    stalled: int | None


class LocalMetadataStore:
    def __init__(self, path: Path | str) -> None:
        self.conn = sqlite3.connect(str(path), check_same_thread=False, timeout=5)
        self.conn.row_factory = sqlite3.Row
        self.conn.execute("PRAGMA journal_mode = WAL")
        self.conn.execute("PRAGMA busy_timeout = 5000")
        self.conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS local_sync_state (key TEXT PRIMARY KEY, value TEXT NOT NULL);
            CREATE TABLE IF NOT EXISTS local_sync_outbox (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                canonical_id TEXT NOT NULL,
                kind TEXT NOT NULL,
                document TEXT NOT NULL,
                cover_sha256 TEXT NOT NULL DEFAULT '',
                snapshot_sha256 TEXT NOT NULL DEFAULT '',
                sent INTEGER NOT NULL DEFAULT 0,
                priority INTEGER NOT NULL DEFAULT 0
            );
            CREATE TABLE IF NOT EXISTS synced_mods (
                canonical_id TEXT PRIMARY KEY,
                document TEXT NOT NULL,
                source_path TEXT NOT NULL DEFAULT '',
                availability TEXT NOT NULL DEFAULT 'missing_local',
                human_updated_at TEXT NOT NULL DEFAULT '',
                collected_updated_at TEXT NOT NULL DEFAULT '',
                is_deleted INTEGER NOT NULL DEFAULT 0
            );
            """
        )
        columns = {row[1] for row in self.conn.execute("PRAGMA table_info(local_sync_outbox)")}
        if "priority" not in columns:
            self.conn.execute(
                "ALTER TABLE local_sync_outbox ADD COLUMN priority INTEGER NOT NULL DEFAULT 0"
            )
            self.conn.commit()

    def read_state(self, key: str, default: str = "") -> str:
        row = self.conn.execute("SELECT value FROM local_sync_state WHERE key = ?", (key,)).fetchone()
        return default if row is None else str(row["value"])

    def write_state(self, key: str, value: str) -> None:
        self.conn.execute(
            "INSERT INTO local_sync_state(key, value) VALUES (?, ?) ON CONFLICT(key) DO UPDATE SET value = excluded.value",
            (key, value),
        )
        self.conn.commit()

    def upsert_mod(self, document: dict, *, source_path: str = "") -> None:
        clean = cloud_document(document)
        availability = "ready" if source_path and Path(source_path).exists() else "missing_local"
        self.conn.execute(
            """
            INSERT INTO synced_mods(
                canonical_id, document, source_path, availability,
                human_updated_at, collected_updated_at, is_deleted
            ) VALUES (?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(canonical_id) DO UPDATE SET
                document = excluded.document,
                source_path = CASE WHEN excluded.source_path != '' THEN excluded.source_path ELSE synced_mods.source_path END,
                availability = excluded.availability,
                human_updated_at = excluded.human_updated_at,
                collected_updated_at = excluded.collected_updated_at,
                is_deleted = excluded.is_deleted
            """,
            (
                clean["canonical_id"],
                json.dumps(clean, ensure_ascii=False, sort_keys=True),
                source_path,
                availability,
                str(clean.get("human_updated_at") or ""),
                str(clean.get("collected_updated_at") or ""),
                int(clean.get("is_deleted") or 0),
            ),
        )
        self.conn.commit()

    def get_mod(self, canonical: str) -> dict | None:
        row = self.conn.execute("SELECT * FROM synced_mods WHERE canonical_id = ?", (canonical,)).fetchone()
        if row is None:
            return None
        document = json.loads(row["document"])
        document["source_path"] = row["source_path"]
        document["availability"] = row["availability"]
        return document

    def library(self) -> list[dict]:
        rows = self.conn.execute(
            "SELECT document, availability, source_path FROM synced_mods WHERE is_deleted = 0 ORDER BY canonical_id"
        ).fetchall()
        cards = []
        for row in rows:
            document = json.loads(row["document"])
            document["availability"] = row["availability"]
            document["source_path"] = row["source_path"]
            cards.append(document)
        return cards

    def enqueue(self, kind: str, document: dict, *, priority: int = 0) -> int:
        clean = cloud_document(document)
        cursor = self.conn.execute(
            """
            INSERT INTO local_sync_outbox(
                canonical_id, kind, document, cover_sha256, snapshot_sha256, priority
            ) VALUES (?, ?, ?, ?, ?, ?)
            """,
            (
                clean["canonical_id"],
                kind,
                json.dumps(clean, ensure_ascii=False, sort_keys=True),
                str(clean.get("game_cover_sha256") or clean.get("cover_sha256") or "") if kind == "game" else str(clean.get("cover_sha256") or ""),
                str(clean.get("snapshot_sha256") or ""),
                int(priority),
            ),
        )
        self.conn.commit()
        return int(cursor.lastrowid)

    def pending(
        self,
        *,
        limit: int | None = None,
        max_priority: int | None = None,
        min_priority: int | None = None,
    ) -> list[dict]:
        sql = "SELECT * FROM local_sync_outbox WHERE sent = 0"
        params: list[Any] = []
        if max_priority is not None:
            sql += " AND priority <= ?"
            params.append(int(max_priority))
        if min_priority is not None:
            sql += " AND priority >= ?"
            params.append(int(min_priority))
        sql += " ORDER BY priority ASC, id ASC"
        if limit is not None:
            sql += " LIMIT ?"
            params.append(int(limit))
        rows = self.conn.execute(sql, params).fetchall()
        events = []
        for row in rows:
            events.append({
                "id": int(row["id"]),
                "canonical_id": row["canonical_id"],
                "kind": row["kind"],
                "document": json.loads(row["document"]),
                "cover_sha256": row["cover_sha256"],
                "snapshot_sha256": row["snapshot_sha256"],
                "priority": int(row["priority"] or 0),
            })
        return events

    def mark_sent(self, event_id: int) -> None:
        self.mark_sent_many([int(event_id)])

    def mark_sent_many(self, event_ids: list[int]) -> None:
        if not event_ids:
            return
        self.conn.execute("BEGIN IMMEDIATE")
        self.conn.executemany(
            "UPDATE local_sync_outbox SET sent = 1 WHERE id = ?",
            [(int(event_id),) for event_id in event_ids],
        )
        self.conn.commit()

    def archive_unsent(self) -> int:
        """Mark every unsent outbox row sent. A successful full catalog supersedes them."""
        cursor = self.conn.execute("UPDATE local_sync_outbox SET sent = 1 WHERE sent = 0")
        self.conn.commit()
        return int(cursor.rowcount or 0)

    def refresh_availability(self) -> None:
        rows = self.conn.execute("SELECT canonical_id, source_path FROM synced_mods").fetchall()
        for row in rows:
            path = str(row["source_path"] or "")
            availability = "ready" if path and Path(path).exists() else "missing_local"
            self.conn.execute(
                "UPDATE synced_mods SET availability = ? WHERE canonical_id = ?",
                (availability, row["canonical_id"]),
            )
        self.conn.commit()


class MetadataSyncEngine:
    def __init__(self, local: LocalMetadataStore, cloud: SqliteCloudBackend, blobs, cache: Path) -> None:
        self.local = local
        self.cloud = cloud
        self.blobs = blobs
        self.cache = Path(cache)
        self.cache.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
        self._wake = threading.Event()
        self.product_db = None
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self._had_local = False
        self._verify_requested = False
        self._pull_requested = False
        self._sync_requested = False
        self._paused = False
        self._pause_loaded = False
        self._next_wait_extra = 0.0
        self._active_workers = BLOB_WORKERS

    def register(
        self,
        *,
        platform: str,
        app_id: int,
        game_name: str,
        title: str,
        workshop_id: str = "",
        entity_uuid: str = "",
        description: str = "",
        user_notes: str = "",
        favorite: int = 0,
        tags: list[str] | None = None,
        collections: list[str] | None = None,
        cover: bytes = b"",
        snapshot_html: bytes = b"",
        source_path: str = "",
    ) -> str:
        entity = canonical_id(
            platform=platform,
            app_id=app_id,
            workshop_id=workshop_id,
            entity_uuid=entity_uuid,
        )
        now = utc_now()
        document: dict[str, Any] = {
            "canonical_id": entity,
            "platform": str(platform or "").lower(),
            "app_id": int(app_id),
            "game_name": game_name,
            "workshop_id": str(workshop_id or ""),
            "entity_uuid": entity.split(":", 2)[-1] if entity.startswith("custom:") else str(entity_uuid or ""),
            "title": title,
            "description": description,
            "user_notes": user_notes,
            "favorite": int(favorite),
            "tags": list(tags or []),
            "collections": list(collections or []),
            "cover_sha256": "",
            "snapshot_sha256": "",
            "is_deleted": 0,
            "human_updated_at": now,
            "collected_updated_at": now,
        }
        if cover:
            document["cover_sha256"] = self._stage_cover(cover)
        if snapshot_html:
            document["snapshot_sha256"] = self._stage_snapshot(snapshot_html)
        self.local.upsert_mod(document, source_path=source_path)
        self.local.enqueue("mod", document)
        return entity

    def edit(self, entity: str, **human) -> None:
        current = self.local.get_mod(entity)
        if current is None:
            raise KeyError(entity)
        document = cloud_document(current)
        for field in HUMAN_FIELDS:
            if field in human:
                document[field] = human[field]
        document["human_updated_at"] = utc_now()
        document["is_deleted"] = int(document.get("is_deleted") or 0)
        self.local.upsert_mod(document, source_path=str(current.get("source_path") or ""))
        self.local.enqueue("mod", document)

    def soft_delete(self, entity: str) -> None:
        current = self.local.get_mod(entity)
        if current is None:
            raise KeyError(entity)
        document = cloud_document(current)
        document["is_deleted"] = 1
        document["human_updated_at"] = utc_now()
        self.local.upsert_mod(document, source_path=str(current.get("source_path") or ""))
        self.local.enqueue("mod", document)

    def attach_cover(self, entity: str, data: bytes) -> str:
        digest = self._stage_cover(data)
        current = self.local.get_mod(entity)
        if current is None:
            return digest
        document = cloud_document(current)
        document["cover_sha256"] = digest
        document["collected_updated_at"] = utc_now()
        self.local.upsert_mod(document, source_path=str(current.get("source_path") or ""))
        self.local.enqueue("mod", document)
        return digest

    def attach_snapshot(self, entity: str, html: bytes) -> str:
        digest = self._stage_snapshot(html)
        current = self.local.get_mod(entity)
        if current is None:
            return digest
        document = cloud_document(current)
        document["snapshot_sha256"] = digest
        document["collected_updated_at"] = utc_now()
        self.local.upsert_mod(document, source_path=str(current.get("source_path") or ""))
        self.local.enqueue("mod", document)
        return digest

    def push(self) -> PushResult:
        committed = 0
        limit = 1_000_000 if self._supports_bulk_catalog() else BLOB_BATCH
        self._prepare_remote_index()
        while True:
            result = self._push_batch(limit=limit)
            committed += result.committed
            if result.stalled is not None or result.committed == 0:
                return PushResult(committed=committed, stalled=result.stalled)

    def pull(self) -> int:
        return self._pull_unlocked()

    def push_outbox(self) -> PushResult:
        return self.push()

    def pull_incremental(self) -> int:
        applied = self.pull()
        self.apply_to_product()
        return applied

    def _supports_bulk_catalog(self) -> bool:
        return callable(getattr(self.cloud, "commit_documents", None))

    def _prepare_remote_index(self) -> None:
        prepare = getattr(self.cloud, "ensure_remote_blob_index", None)
        if not callable(prepare):
            return
        try:
            prepare()
        except Exception:
            logger.debug("remote blob index skipped", exc_info=True)

    def _call_with_backoff(self, action) -> None:
        """Retry one item. Only 429 / 403 rate limits use the 3s → 6s → 15s ladder."""
        rate_attempt = 0
        retried_blip = False
        while True:
            try:
                action()
                return
            except (KeyboardInterrupt, SystemExit):
                raise
            except Exception as exc:
                if _is_rate_limit(exc) and rate_attempt < len(RATE_LIMIT_BACKOFF):
                    time.sleep(RATE_LIMIT_BACKOFF[rate_attempt])
                    rate_attempt += 1
                    continue
                if not retried_blip and not _is_rate_limit(exc):
                    retried_blip = True
                    continue
                raise

    def _push_batch(
        self,
        limit: int = BLOB_BATCH,
        *,
        max_priority: int | None = None,
        min_priority: int | None = None,
    ) -> PushResult:
        """Upload without holding the database lock, then mark the successes sent.

        One item's network failure is recorded against its canonical id and does
        not drop the rest of the batch. Drive catalogs of more than one document
        are written once, then blobs go out in concurrent batches.
        """
        with self._lock:
            events = self.local.pending(
                limit=limit, max_priority=max_priority, min_priority=min_priority,
            )
        if not events:
            return PushResult(committed=0, stalled=None)
        if self._supports_bulk_catalog() and len(events) > 1:
            return self._push_bulk(events)
        sent: list[int] = []
        failures: list[tuple[int, str, str]] = []
        for event in events:
            try:
                self._call_with_backoff(lambda event=event: self._deliver_event(event))
            except Exception as exc:
                if isinstance(exc, (KeyboardInterrupt, SystemExit)):
                    raise
                failures.append((int(event["id"]), _event_label(event), _failure_summary(exc)))
                continue
            sent.append(int(event["id"]))
        return self._finish_push(sent, failures)

    def _deliver_event(self, event: dict) -> None:
        self._upload_referenced_blobs(event)
        self.cloud.commit_document(
            event["kind"], event["canonical_id"], cloud_document(event["document"]),
        )

    def _push_bulk(self, events: list[dict]) -> PushResult:
        """One catalog write for the structured rows, then blob batches of 100."""
        self._active_workers = YIELD_WORKERS if backup_upload_active() else BLOB_WORKERS
        self._prepare_remote_index()
        rows = [
            (event["kind"], event["canonical_id"], cloud_document(event["document"]))
            for event in events
        ]
        failures: list[tuple[int, str, str]] = []
        catalog_error: BaseException | None = None
        try:
            self._call_with_backoff(lambda: self.cloud.commit_documents(rows))
            if len(events) > OUTBOX_FOLD_THRESHOLD:
                self._log(f"{CATALOG_NAME} 已打包 {len(events)} 个对象")
        except Exception as exc:
            if isinstance(exc, (KeyboardInterrupt, SystemExit)):
                raise
            catalog_error = exc
            failures.append((int(events[0]["id"]), CATALOG_NAME, _failure_summary(exc)))
        failures.extend(self._upload_blobs_parallel(events))
        failed_ids = {item[0] for item in failures}
        if catalog_error is not None:
            sent: list[int] = []
        else:
            sent = [int(event["id"]) for event in events if int(event["id"]) not in failed_ids]
        return self._finish_push(sent, failures)

    def _upload_blobs_parallel(self, events: list[dict]) -> list[tuple[int, str, str]]:
        groups: dict[str, list[tuple[int, str]]] = {}
        order: list[str] = []
        for event in events:
            event_id = int(event["id"])
            label = _event_label(event)
            for digest, maker in _iter_event_blobs(event):
                if not digest:
                    continue
                key = maker(digest)
                if key not in groups:
                    groups[key] = []
                    order.append(key)
                groups[key].append((event_id, label))
        if not order:
            return []
        workers = YIELD_WORKERS if backup_upload_active() else BLOB_WORKERS
        self._active_workers = workers
        failures: list[tuple[int, str, str]] = []
        for start in range(0, len(order), BLOB_BATCH):
            if start and not self._stop.is_set():
                time.sleep(BLOB_BATCH_PAUSE)
            if self._stop.is_set():
                break
            chunk = order[start:start + BLOB_BATCH]
            with ThreadPoolExecutor(max_workers=workers) as pool:
                futures = {pool.submit(self._put_cached_blob, key): key for key in chunk}
                for future in as_completed(futures):
                    key = futures[future]
                    try:
                        future.result()
                    except Exception as exc:
                        if isinstance(exc, (KeyboardInterrupt, SystemExit)):
                            raise
                        reason = _failure_summary(exc)
                        for event_id, canonical in groups[key]:
                            failures.append((event_id, canonical, reason))
            if len(order) > OUTBOX_FOLD_THRESHOLD:
                done = min(start + BLOB_BATCH, len(order))
                self._log(f"Blob 已处理 {done}/{len(order)}")
        return failures

    def _put_cached_blob(self, key: str) -> None:
        def once() -> None:
            if not self.blobs.exists(key):
                self.blobs.put(key, self._read_cache(key))

        self._call_with_backoff(once)

    def _finish_push(self, sent: list[int], failures: list[tuple[int, str, str]]) -> PushResult:
        self._mark_sent(sent)
        if not failures:
            if sent:
                self._note_sync(len(sent), "")
            return PushResult(committed=len(sent), stalled=None)
        seen: set[int] = set()
        parts: list[str] = []
        first_id: int | None = None
        for event_id, canonical, reason in failures:
            if event_id in seen:
                continue
            seen.add(event_id)
            if first_id is None:
                first_id = event_id
            parts.append(f"{canonical}：{reason}")
        self._note_sync(len(sent), "；".join(parts[:6]))
        return PushResult(committed=len(sent), stalled=first_id)

    def _mark_sent(self, event_ids: list[int]) -> None:
        with self._lock:
            self.local.mark_sent_many(event_ids)

    def _pull_unlocked(self) -> int:
        with self._lock:
            cursor = int(self.local.read_state("last_pulled_revision", "0") or 0)
        remotes = list(self.cloud.changes_since(cursor))
        applied = 0
        newest = cursor
        with self._lock:
            for remote in remotes:
                self._merge_remote(remote)
                newest = max(newest, int(remote.get("revision") or 0))
                applied += 1
            self.local.write_state("last_pulled_revision", str(newest))
            self.local.refresh_availability()
        return applied

    def serve_cover(self, entity: str) -> bytes:
        row = self.local.get_mod(entity)
        if row is None:
            raise KeyError(entity)
        digest = str(row.get("cover_sha256") or "")
        if not digest:
            return b""
        return self._materialize(cover_object_key(digest))

    def serve_snapshot(self, entity: str) -> str:
        row = self.local.get_mod(entity)
        if row is None:
            raise KeyError(entity)
        digest = str(row.get("snapshot_sha256") or "")
        if not digest:
            return ""
        blob = self._materialize(snapshot_object_key(digest))
        return decompress_snapshot(blob).decode("utf-8")

    def library(self) -> list[dict]:
        self.local.refresh_availability()
        return self.local.library()

    def _merge_remote(self, remote: dict) -> None:
        entity = str(remote["canonical_id"])
        local = self.local.get_mod(entity)
        if local is None:
            document = cloud_document(remote)
            self.local.upsert_mod(document, source_path="")
            return
        merged = cloud_document(local)
        if stamp_rank(str(remote.get("human_updated_at") or "")) >= stamp_rank(str(local.get("human_updated_at") or "")):
            for field in HUMAN_FIELDS:
                if field in remote:
                    merged[field] = remote[field]
            merged["is_deleted"] = int(remote.get("is_deleted") or 0)
            merged["human_updated_at"] = remote.get("human_updated_at") or ""
        if str(remote.get("collected_updated_at") or "") >= str(local.get("collected_updated_at") or ""):
            for field in COLLECTED_FIELDS:
                if field in remote:
                    merged[field] = remote[field]
            merged["collected_updated_at"] = remote.get("collected_updated_at") or ""
            merged["description"] = remote.get("description") or merged.get("description") or ""
        merged["game_name"] = remote.get("game_name") or merged.get("game_name") or ""
        cover_hash = str(remote.get("game_cover_sha256") or merged.get("game_cover_sha256") or "")
        if cover_hash:
            merged["game_cover_sha256"] = cover_hash
        merged["platform"] = remote.get("platform") or merged.get("platform") or ""
        merged["app_id"] = remote.get("app_id") or merged.get("app_id")
        merged["workshop_id"] = remote.get("workshop_id") or merged.get("workshop_id") or ""
        self.local.upsert_mod(merged, source_path=str(local.get("source_path") or ""))

    def _upload_referenced_blobs(self, event: dict) -> None:
        for digest, maker in _iter_event_blobs(event):
            key = maker(digest)
            if not self.blobs.exists(key):
                self.blobs.put(key, self._read_cache(key))

    def _game_card(self, app_id: int, game_name: str) -> dict:
        digest = ""
        if int(app_id) > 0:
            try:
                from services.game_cover import GameCoverService
                service = GameCoverService()
                if os.environ.get("PYTEST_CURRENT_TEST"):
                    path = service.cached(int(app_id))
                else:
                    path = service.ensure(int(app_id), network=False)
                if path is not None:
                    payload = path.read_bytes()
                    digest = sha256_hex(payload)
                    self._write_cache(game_cover_object_key(digest), payload)
            except Exception:
                logger.debug("game cover staging skipped", exc_info=True)
                digest = ""
        return _game_document(app_id, game_name, digest)

    def _restore_game_cover(self, card: dict) -> None:
        digest = str(card.get("game_cover_sha256") or "").strip().lower()
        app_id = int(card.get("app_id") or 0)
        if not digest or app_id <= 0:
            return
        try:
            payload = self._materialize(game_cover_object_key(digest))
        except Exception:
            logger.debug("game cover restore skipped", exc_info=True)
            return
        try:
            from services.game_cover import GameCoverService
            GameCoverService().restore(app_id, payload)
        except Exception:
            logger.debug("game cover restore skipped", exc_info=True)

    def _stage_cover(self, data: bytes) -> str:
        digest = sha256_hex(data)
        self._write_cache(cover_object_key(digest), data)
        return digest

    def _stage_snapshot(self, html: bytes) -> str:
        digest = sha256_hex(html)
        self._write_cache(snapshot_object_key(digest), compress_snapshot(html))
        return digest

    def _write_cache(self, key: str, data: bytes) -> None:
        path = self.cache / key
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data)

    def _read_cache(self, key: str) -> bytes:
        path = self.cache / key
        if not path.is_file():
            raise OSError(f"local blob cache miss: {key}")
        return path.read_bytes()

    def _materialize(self, key: str) -> bytes:
        path = self.cache / key
        if path.is_file() and path.stat().st_size > 0:
            return path.read_bytes()
        data = self.blobs.get(key)
        self._write_cache(key, data)
        return data

    def enqueue_product(self, db, mod_pk: int, *, priority: int = 0) -> str:
        if not self._policy_on("policy_metadata"):
            return ""
        document, source = self._read_product(db, int(mod_pk))
        if document is None:
            return ""
        if self._policy_on("policy_blobs"):
            self._stage_product_blobs(document, source)
        else:
            document.pop("cover_path", None)
            previous = self.local.get_mod(str(document["canonical_id"]))
            if previous:
                document["cover_sha256"] = previous.get("cover_sha256") or ""
                document["snapshot_sha256"] = previous.get("snapshot_sha256") or ""
                if previous.get("collected_updated_at"):
                    document["collected_updated_at"] = previous.get("collected_updated_at")
        cover = str(document.get("cover_sha256") or "")
        snapshot = str(document.get("snapshot_sha256") or "")
        collected = str(document.get("collected_updated_at") or "")
        # Re-read under the product lock and insert the outbox before releasing
        # it, so a stale snapshot cannot be queued after a newer edit.
        product_lock = getattr(db, "_lock", None)
        if product_lock is not None:
            product_lock.acquire()
        try:
            fresh, fresh_source = _product_document(db, int(mod_pk))
            if fresh is None:
                return ""
            if cover:
                fresh["cover_sha256"] = cover
            if snapshot:
                fresh["snapshot_sha256"] = snapshot
            if collected and not self._policy_on("policy_blobs"):
                fresh["collected_updated_at"] = collected
            source = fresh_source or source
            fresh["human_updated_at"] = next_human_stamp()
            with self._lock:
                self.local.upsert_mod(fresh, source_path=source)
                self.local.enqueue("mod", fresh, priority=priority)
            queued = str(fresh["canonical_id"])
        finally:
            if product_lock is not None:
                product_lock.release()
        self._wake.set()
        return queued

    def enqueue_product_delete(self, snapshot: dict) -> str:
        if not self._policy_on("policy_tombstone"):
            return ""
        document = cloud_document(snapshot)
        document["is_deleted"] = 1
        document["human_updated_at"] = next_human_stamp()
        with self._lock:
            self.local.upsert_mod(document, source_path="")
            self.local.enqueue("mod", document, priority=0)
        self._wake.set()
        return str(document["canonical_id"])

    def enqueue_profile(self, db, record_id: int) -> str:
        if not self._policy_on("policy_metadata"):
            return ""
        product_lock = getattr(db, "_lock", None)
        if product_lock is not None:
            product_lock.acquire()
        try:
            document = _profile_document(db, int(record_id))
            if document is None:
                return ""
            game = _game_document(int(document["app_id"]), str(document.get("game_name") or ""))
            document["human_updated_at"] = next_human_stamp()
            with self._lock:
                self.local.upsert_mod(game, source_path="")
                self.local.enqueue("game", game, priority=0)
                self.local.upsert_mod(document, source_path="")
                self.local.enqueue("deployment_profile", document, priority=0)
            queued = str(document["canonical_id"])
        finally:
            if product_lock is not None:
                product_lock.release()
        self._wake.set()
        return queued

    def enqueue_profile_delete(self, app_id: int, name: str) -> str:
        if not self._policy_on("policy_tombstone"):
            return ""
        label = str(name or "").strip()
        if int(app_id) <= 0 or not label:
            return ""
        document = {
            "canonical_id": f"profile:{int(app_id)}:{label}",
            "kind": "deployment_profile",
            "app_id": int(app_id),
            "name": label,
            "note": "",
            "members": [],
            "is_deleted": 1,
            "human_updated_at": next_human_stamp(),
        }
        with self._lock:
            self.local.upsert_mod(document, source_path="")
            self.local.enqueue("deployment_profile", document, priority=0)
        self._wake.set()
        return str(document["canonical_id"])

    def enqueue_load_order(self, db, app_id: int, internal_ids: list[str]) -> str:
        """Queue the user-facing load order. Members are canonical ids, never paths."""
        if not self._policy_on("policy_metadata"):
            return ""
        product_lock = getattr(db, "_lock", None)
        if product_lock is not None:
            product_lock.acquire()
        try:
            document = _explicit_order_document(db, int(app_id), list(internal_ids or []))
            if document is None:
                return ""
            self._enqueue_order(document)
            queued = str(document["canonical_id"])
        finally:
            if product_lock is not None:
                product_lock.release()
        return queued

    def enqueue_order_touch(self, db, app_id: int) -> str:
        """Refresh deployment membership without replacing a saved relative order."""
        if not self._policy_on("policy_metadata") or int(app_id) <= 0:
            return ""
        previous: list[str] = []
        with self._lock:
            current = self.local.get_mod(f"order:{int(app_id)}")
        if current:
            previous = [str(item) for item in (current.get("members") or [])]
        product_lock = getattr(db, "_lock", None)
        if product_lock is not None:
            product_lock.acquire()
        try:
            document = _touched_order_document(db, int(app_id), previous)
            if document is None:
                return ""
            self._enqueue_order(document)
            queued = str(document["canonical_id"])
        finally:
            if product_lock is not None:
                product_lock.release()
        return queued

    def _enqueue_order(self, document: dict) -> None:
        document["human_updated_at"] = next_human_stamp()
        game = _game_document(int(document["app_id"]), str(document.get("game_name") or ""))
        with self._lock:
            self.local.upsert_mod(game, source_path="")
            self.local.enqueue("game", game, priority=0)
            self.local.upsert_mod(document, source_path="")
            self.local.enqueue("deployment_order", document, priority=0)
        self._wake.set()

    def _policy_on(self, key: str) -> bool:
        try:
            return self.local.read_state(key, "1") != "0"
        except Exception:
            return True

    def bootstrap_product(self, db, *, batch_size: int = BULK_BATCH) -> int:
        if db is None:
            return 0
        with self._lock:
            if self.local.read_state("bootstrapped") == "1":
                return 0
            if not self._had_local:
                self.local.write_state("bootstrapped", "1")
                return 0
            offset = int(self.local.read_state("bootstrap_offset", "0") or 0)
        size = max(1, int(batch_size))
        product_lock = getattr(db, "_lock", None)
        if product_lock is None:
            ids = _product_mod_ids(db)
        else:
            with product_lock:
                ids = _product_mod_ids(db)
        batch = ids[offset:offset + size]
        queued = 0
        for mod_pk in batch:
            if self.enqueue_product(db, mod_pk, priority=10):
                queued += 1
        with self._lock:
            if offset + size >= len(ids):
                self.local.write_state("bootstrapped", "1")
            else:
                self.local.write_state("bootstrap_offset", str(offset + size))
        return queued

    def _fold_backlog(self) -> bool:
        """Collapse a large leftover outbox into one catalog payload.

        Startup and 「立即全量校准/同步」 both reach this. More than 100 unsent
        rows are the old per-item queue: keep the newest row of each object,
        delete sent receipts and older duplicates, then the caller uploads one
        catalog. A short queue is left untouched.
        """
        with self._lock:
            pending = int(self.local.conn.execute(
                "SELECT COUNT(*) FROM local_sync_outbox WHERE sent = 0"
            ).fetchone()[0])
            if pending <= OUTBOX_FOLD_THRESHOLD:
                return False
            removed_sent = int(self.local.conn.execute(
                "DELETE FROM local_sync_outbox WHERE sent = 1"
            ).rowcount)
            removed_dupes = int(self.local.conn.execute(
                """
                DELETE FROM local_sync_outbox
                WHERE id NOT IN (
                    SELECT id FROM (
                        SELECT MAX(id) AS id FROM local_sync_outbox GROUP BY canonical_id
                    )
                )
                """
            ).rowcount)
            self.local.conn.commit()
            kept = int(self.local.conn.execute(
                "SELECT COUNT(*) FROM local_sync_outbox WHERE sent = 0"
            ).fetchone()[0])
            self.local.write_state("last_error", "")
            self.local.write_state("sync_failures", "0")
            self._append_log_locked(
                f"已折叠 {removed_sent + removed_dupes} 条存量碎片，保留 {kept} 个对象，开始全量打包"
            )
            return True

    def _bootstrap_open(self) -> bool:
        try:
            return self.local.read_state("bootstrapped") != "1"
        except Exception:
            return False

    def _drain_bootstrap(self, db) -> None:
        """Queue every remaining product mod before the single catalog upload."""
        for _ in range(100000):
            if not self._bootstrap_open():
                return
            with self._lock:
                before = self.local.read_state("bootstrap_offset", "0")
            self.bootstrap_product(db, batch_size=BLOB_BATCH)
            if not self._bootstrap_open():
                return
            with self._lock:
                after = self.local.read_state("bootstrap_offset", "0")
            if after == before:
                return

    def _enqueue_library_structure(self, db) -> None:
        """Queue games, deployment records, and deploy order for one catalog write."""
        if db is None:
            return
        product_lock = getattr(db, "_lock", None)
        if product_lock is not None:
            product_lock.acquire()
        documents: list[tuple[str, dict]] = []
        pending_games: list[tuple[int, str]] = []
        try:
            try:
                game_rows = db._conn.execute("SELECT app_id, name FROM games").fetchall()
            except Exception:
                game_rows = []
            try:
                profile_ids = [
                    int(row[0]) for row in db._conn.execute("SELECT id FROM deployment_records").fetchall()
                ]
            except Exception:
                profile_ids = []
            try:
                app_ids = [
                    int(row[0] or 0) for row in db._conn.execute("SELECT DISTINCT app_id FROM mods").fetchall()
                ]
            except Exception:
                app_ids = []
            seen_apps: set[int] = set()
            for row in game_rows:
                app_id = int(row["app_id"] or 0)
                if app_id <= 0 or app_id in seen_apps:
                    continue
                seen_apps.add(app_id)
                pending_games.append((app_id, str(row["name"] or "")))
            for app_id in app_ids:
                if app_id <= 0 or app_id in seen_apps:
                    continue
                seen_apps.add(app_id)
                pending_games.append((app_id, ""))
            for record_id in profile_ids:
                try:
                    profile = _profile_document(db, record_id)
                except Exception:
                    profile = None
                if profile:
                    documents.append(("deployment_profile", profile))
            for app_id in seen_apps:
                try:
                    with self._lock:
                        current = self.local.get_mod(f"order:{app_id}")
                    previous = [str(item) for item in ((current or {}).get("members") or [])]
                    order = _touched_order_document(db, app_id, previous)
                except Exception:
                    order = None
                if order and order.get("members"):
                    documents.append(("deployment_order", order))
        finally:
            if product_lock is not None:
                product_lock.release()
        documents[0:0] = [("game", self._game_card(app_id, name)) for app_id, name in pending_games]
        for kind, document in documents:
            with self._lock:
                self.local.upsert_mod(document, source_path="")
                self.local.enqueue(kind, document, priority=10)

    def apply_to_product(self) -> int:
        db = self.product_db
        if db is None:
            return 0
        try:
            db._conn.execute("SELECT 1")
        except sqlite3.ProgrammingError:
            logger.debug("metadata apply skipped because the library database is closed")
            return 0
        try:
            return self._apply_to_product(db)
        except sqlite3.ProgrammingError:
            logger.debug("metadata apply skipped because the library database is closed", exc_info=True)
            return 0

    def _apply_to_product(self, db) -> int:
        with self._lock:
            cards = list(self.local.library())
            hidden = [
                json.loads(row["document"])
                for row in self.local.conn.execute(
                    "SELECT document FROM synced_mods WHERE is_deleted = 1"
                ).fetchall()
            ]
        mods, profiles, orders, games = [], [], [], []
        for card in cards:
            kind = _catalog_kind(card)
            if kind == "deployment_profile":
                profiles.append(card)
            elif kind == "deployment_order":
                orders.append(card)
            elif kind == "game":
                games.append(card)
            else:
                mods.append(card)
        for card in mods:
            self._prefetch_card(card)
        applied = 0
        product_lock = getattr(db, "_lock", None)

        def run(fn, *args):
            if product_lock is None:
                return fn(*args)
            with product_lock:
                return fn(*args)

        for card in games:
            run(_project_game, db, card)
            self._restore_game_cover(card)
        for card in mods:
            # Blob download stays outside the product lock. _project_card
            # takes that lock only for the SQLite write.
            applied += int(_project_card(db, card, self) or 0)
        for card in profiles:
            applied += int(run(_project_profile, db, card) or 0)
        for card in orders:
            applied += int(run(_project_order, db, card, self.cache) or 0)
        for document in hidden:
            kind = _catalog_kind(document)
            if kind == "deployment_profile":
                run(_project_profile, db, document)
            elif kind == "mod":
                run(_hide_product_card, db, document)
        return applied

    def _load_pause(self) -> None:
        if self._pause_loaded:
            return
        self._pause_loaded = True
        try:
            self._paused = self.local.read_state("sync_paused", "0") == "1"
        except Exception:
            self._paused = False

    def cycle(self) -> None:
        self._load_pause()
        if self._verify_requested:
            self._verify_requested = False
            try:
                result = self.verify_against_cloud()
                self._log(_verify_summary(result))
            except Exception as exc:
                self._note_sync(0, "完整性核对失败：" + _failure_summary(exc))
                logger.debug("metadata verify failed", exc_info=True)
        if self._pull_requested:
            self._pull_requested = False
            try:
                applied = self.pull()
                self.apply_to_product()
                self._log(f"已从云端拉取 {applied} 项")
            except Exception as exc:
                self._note_sync(0, "从云端拉取失败：" + _failure_summary(exc))
                logger.debug("metadata pull failed", exc_info=True)
        forced = self._sync_requested
        self._sync_requested = False
        if self._paused and not forced:
            self._next_wait_extra = 0.0
            return
        # A heavy backup lowers blob concurrency. It does not freeze the queue.
        self._next_wait_extra = 0.0
        self._active_workers = YIELD_WORKERS if backup_upload_active() else BLOB_WORKERS
        if self._fold_backlog():
            if self.product_db is not None:
                self._enqueue_library_structure(self.product_db)
            with self._lock:
                self.local.write_state("bootstrapped", "1")
                self.local.write_state("bootstrap_offset", "0")
            self._prepare_remote_index()
            self._push_batch(limit=1_000_000)
            try:
                self.pull()
                self.apply_to_product()
            except sqlite3.ProgrammingError:
                logger.debug("metadata apply skipped because the library database is closed", exc_info=True)
            self._settle_calibration()
            return
        self._prepare_remote_index()
        user_limit = 1_000_000 if self._supports_bulk_catalog() else BLOB_BATCH
        self._push_batch(limit=user_limit, max_priority=0)
        with self._lock:
            user_waiting = bool(self.local.pending(limit=1, max_priority=0))
        if self.product_db is not None and not user_waiting:
            if forced:
                self._had_local = True
            if forced or self._bootstrap_open():
                self._drain_bootstrap(self.product_db)
                self._enqueue_library_structure(self.product_db)
            else:
                self.bootstrap_product(self.product_db, batch_size=BLOB_BATCH)
        bulk_limit = 1_000_000 if self._supports_bulk_catalog() else BLOB_BATCH
        self._push_batch(limit=bulk_limit, min_priority=1)
        self.pull()
        self.apply_to_product()
        if forced:
            self._settle_calibration()

    def _settle_calibration(self) -> None:
        """After a full pack, drop stale outbox failures once the cloud has no gaps."""
        try:
            result = self.verify_against_cloud()
        except Exception:
            logger.debug("calibration verify skipped", exc_info=True)
            return
        if int(result.get("missing_count") or 0) or int(result.get("hash_missing_count") or 0):
            self._log(_verify_summary(result))
            return
        with self._lock:
            self.local.archive_unsent()
            self.local.write_state("sync_failures", "0")
            self.local.write_state("last_error", "")
        result = dict(result)
        result["pending_unsent"] = 0
        with self._lock:
            self.local.write_state("last_verify", json.dumps(result, ensure_ascii=False))
        self._log(_verify_summary(result))

    def _read_product(self, db, mod_pk: int):
        product_lock = getattr(db, "_lock", None)
        if product_lock is None:
            return _product_document(db, mod_pk)
        with product_lock:
            return _product_document(db, mod_pk)

    def verify_against_cloud(self) -> dict:
        """Compare the local catalog with the cloud manifest and blob hashes.

        Drive I/O stays off the caller that only queues this check. The button
        wakes the background thread; tests may call this directly on a mock.
        """
        remotes = list(self.cloud.changes_since(0))
        with self._lock:
            local_rows = [
                json.loads(row["document"])
                for row in self.local.conn.execute(
                    "SELECT document FROM synced_mods WHERE is_deleted = 0"
                ).fetchall()
            ]
        local_ids = {str(row.get("canonical_id") or "") for row in local_rows if row.get("canonical_id")}
        with self._lock:
            pending_rows = self.local.conn.execute(
                "SELECT canonical_id FROM local_sync_outbox WHERE sent = 0"
            ).fetchall()
        pending_ids = {str(row["canonical_id"] or "") for row in pending_rows if row["canonical_id"]}
        pending_unsent = len(pending_rows)
        checked_ids = local_ids - pending_ids
        remote_ids = set()
        hash_missing: list[str] = []
        present_blobs: set[str] = set()
        leaks: list[str] = []

        def collect_blobs(document: dict, *, record_missing: bool) -> None:
            for field, blob_type in (
                ("cover_sha256", "covers"),
                ("snapshot_sha256", "snapshots"),
                ("game_cover_sha256", "game_covers"),
            ):
                digest = str(document.get(field) or "").strip().lower()
                if not digest:
                    continue
                if blob_type == "covers":
                    key = cover_object_key(digest)
                elif blob_type == "snapshots":
                    key = snapshot_object_key(digest)
                else:
                    key = game_cover_object_key(digest)
                try:
                    present = bool(self.blobs.exists(key))
                except Exception:
                    present = False
                if present:
                    present_blobs.add(digest)
                elif record_missing:
                    hash_missing.append(digest)

        for row in local_rows:
            if int(row.get("is_deleted") or 0):
                continue
            entity = str(row.get("canonical_id") or "")
            if entity and entity in pending_ids:
                continue
            collect_blobs(row, record_missing=False)
        for remote in remotes:
            if int(remote.get("is_deleted") or 0):
                continue
            entity = str(remote.get("canonical_id") or "")
            if entity:
                remote_ids.add(entity)
            collect_blobs(remote, record_missing=True)
            if _contains_local_path(remote):
                leaks.append(entity or "document")
        present_blobs.update(self._remote_blob_index())
        missing = sorted(checked_ids - remote_ids)
        result = {
            "ok": not missing and not hash_missing and not leaks,
            "local": len(local_ids),
            "remote": len(remote_ids),
            "checked": len(checked_ids),
            "pending_unsent": pending_unsent,
            "missing_count": len(missing),
            "missing": missing[:8],
            "hash_missing_count": len(hash_missing),
            "hash_missing": hash_missing[:8],
            "blob_count": len(present_blobs),
            "path_leaks": leaks[:8],
            "finished_at": utc_now(),
        }
        with self._lock:
            self.local.write_state("last_verify", json.dumps(result, ensure_ascii=False))
        return result

    def _remote_blob_index(self) -> set[str]:
        """SHA-256 names already listed in the cloud blob folders."""
        backend = self.cloud
        ensure = getattr(backend, "ensure_remote_blob_index", None)
        if callable(ensure):
            try:
                ensure()
            except Exception:
                logger.debug("remote blob index skipped during verify", exc_info=True)
        known = getattr(backend, "known_remote_blobs", None)
        if not isinstance(known, (set, frozenset, list, tuple)):
            return set()
        try:
            items = list(known)
        except RuntimeError:
            return set()
        return {str(item).strip().lower() for item in items if str(item).strip()}

    def _note_sync(self, committed: int, error: str = "") -> None:
        with self._lock:
            if error:
                self.local.write_state("last_error", error)
                current = int(self.local.read_state("sync_failures", "0") or 0)
                self.local.write_state("sync_failures", str(min(current + 1, 999)))
                self._append_log_locked("同步失败：" + error)
            elif committed:
                self.local.write_state("last_error", "")
                self.local.write_state("sync_failures", "0")
                self.local.write_state("last_sync_at", utc_now())
                self._append_log_locked(f"已同步 {committed} 项")

    def _log(self, message: str) -> None:
        with self._lock:
            self._append_log_locked(message)

    def _append_log_locked(self, message: str) -> None:
        raw = self.local.read_state("sync_log", "[]")
        try:
            rows = json.loads(raw)
        except json.JSONDecodeError:
            rows = []
        if not isinstance(rows, list):
            rows = []
        rows.append(utc_now() + "  " + message)
        self.local.write_state("sync_log", json.dumps(rows[-12:], ensure_ascii=False))

    def status(self) -> dict:
        self._load_pause()
        with self._lock:
            pending = int(self.local.conn.execute(
                "SELECT COUNT(*) FROM local_sync_outbox WHERE sent = 0"
            ).fetchone()[0])
            sent = int(self.local.conn.execute(
                "SELECT COUNT(*) FROM local_sync_outbox WHERE sent = 1"
            ).fetchone()[0])
            rows = [
                json.loads(row["document"])
                for row in self.local.conn.execute(
                    "SELECT document FROM synced_mods WHERE is_deleted = 0"
                ).fetchall()
            ]
            last_error = self.local.read_state("last_error", "")
            failures = int(self.local.read_state("sync_failures", "0") or 0)
            last_sync = self.local.read_state("last_sync_at", "")
            try:
                verify = json.loads(self.local.read_state("last_verify", "") or "null")
            except json.JSONDecodeError:
                verify = None
            if isinstance(verify, dict):
                verify = dict(verify)
                verify["pending_unsent"] = pending
            try:
                log_rows = json.loads(self.local.read_state("sync_log", "[]") or "[]")
            except json.JSONDecodeError:
                log_rows = []
            flags = {
                "metadata": self.local.read_state("policy_metadata", "1") != "0",
                "blobs": self.local.read_state("policy_blobs", "1") != "0",
                "tombstone": self.local.read_state("policy_tombstone", "1") != "0",
            }
        games, mods, profiles, blobs = set(), 0, 0, set()
        for row in rows:
            kind = _catalog_kind(row)
            if kind == "deployment_profile":
                profiles += 1
            elif kind == "mod":
                mods += 1
                if row.get("app_id"):
                    games.add(int(row["app_id"]))
            elif kind == "game" and row.get("app_id"):
                games.add(int(row["app_id"]))
            for field, prefix in (("cover_sha256", "c"), ("snapshot_sha256", "s"), ("game_cover_sha256", "g")):
                digest = str(row.get(field) or "")
                if digest:
                    blobs.add(prefix + digest)
        total = pending + sent
        if last_error:
            state = "error"
        elif self._paused:
            state = "paused"
        elif pending:
            state = "syncing"
        else:
            state = "idle"
        return {
            "connected": True,
            "account": "Google Drive",
            "vault": VAULT_NAME,
            "pending": pending,
            "failed": failures,
            "games": len(games),
            "mods": mods,
            "profiles": profiles,
            "blobs": len(blobs),
            "last_sync": last_sync,
            "state": state,
            "message": last_error,
            "progress_done": sent,
            "progress_total": total,
            "flags": flags,
            "log": log_rows if isinstance(log_rows, list) else [],
            "verify": verify if isinstance(verify, dict) else None,
            "paused": bool(self._paused),
        }

    def _prefetch_card(self, card: dict) -> None:
        if card.get("cover_sha256"):
            try:
                self._materialize(cover_object_key(str(card["cover_sha256"])))
            except (OSError, FileNotFoundError, KeyError):
                pass
        if card.get("snapshot_sha256"):
            try:
                self._materialize(snapshot_object_key(str(card["snapshot_sha256"])))
            except (OSError, FileNotFoundError, KeyError, ValueError):
                pass

    def serve_product_cover(self, db, asset) -> Path | None:
        entity = _canonical_for_asset(db, asset)
        if not entity:
            return None
        try:
            data = self.serve_cover(entity)
        except (KeyError, OSError, FileNotFoundError):
            return None
        if not data:
            return None
        folder = _metadata_folder(self.cache, entity)
        path = folder / ".info" / "cover.jpg"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data)
        _heal_managed_cover(db, asset, data)
        return path

    def serve_product_snapshot(self, db, asset) -> Path | None:
        entity = _canonical_for_asset(db, asset)
        if not entity:
            return None
        try:
            html = self.serve_snapshot(entity)
        except (KeyError, OSError, FileNotFoundError, ValueError):
            return None
        if not html:
            return None
        folder = _metadata_folder(self.cache, entity)
        path = folder / ".info" / "index.html"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(html, encoding="utf-8")
        return path

    def _stage_product_blobs(self, document: dict, source: str) -> None:
        cover = _read_cover_bytes(source, str(document.get("cover_path") or ""))
        if cover:
            document["cover_sha256"] = self._stage_cover(cover)
        html = _read_snapshot_bytes(source)
        if html:
            document["snapshot_sha256"] = self._stage_snapshot(html)
        document.pop("cover_path", None)


VAULT_NAME = "SMM_Metadata_Vault"
CATALOG_NAME = "catalog_manifest.json.zst"
_BLOB_TYPES = frozenset({"covers", "snapshots", "game_covers"})


def _blob_identity(key: str) -> tuple[str, str]:
    parts = str(key).replace("\\", "/").split("/")
    if len(parts) < 4 or parts[0] != "blobs" or parts[1] not in _BLOB_TYPES:
        raise ValueError(f"refusing blob key: {key}")
    name = parts[-1]
    if name.endswith(".zst"):
        name = name[:-4]
    if not name or any(char not in "0123456789abcdef" for char in name):
        raise ValueError(f"refusing blob key: {key}")
    return parts[1], name


class _DriveBlobView:
    """Blob-store surface used by the sync engine. Keys stay the CAS object names."""

    def __init__(self, backend: "GoogleDriveMetadataBackend") -> None:
        self._backend = backend

    def put(self, key: str, data: bytes) -> None:
        kind, digest = _blob_identity(key)
        self._backend.put_blob(digest, kind, data)

    def get(self, key: str) -> bytes:
        kind, digest = _blob_identity(key)
        return self._backend.get_blob(digest, kind)

    def exists(self, key: str) -> bool:
        kind, digest = _blob_identity(key)
        return self._backend.blob_exists(digest, kind)


class DriveVaultClient:
    """Byte operations on the Drive client SMM already uses for backup."""

    def __init__(self, drive) -> None:
        self.drive = drive
        if hasattr(drive, "timeout"):
            drive.timeout = (10, 30)

    def smm_root(self) -> str:
        return self.drive.root()

    def ensure_folder(self, parent: str, name: str) -> str:
        return self.drive.folder(parent, "metadata-vault:" + name, name)

    def find_child(self, parent: str, name: str) -> dict | None:
        from services.cloud_backup.google_drive import FOLDER, _literal

        rows = [
            row for row in self.drive.list_files(
                f"{_literal(parent)} in parents and name = {_literal(name)} and mimeType != {_literal(FOLDER)}"
            )
            if row.get("mimeType") != FOLDER
        ]
        return rows[0] if rows else None

    def upload_new(self, parent: str, name: str, data: bytes) -> str:
        from uuid import uuid4

        from services.cloud_backup.google_drive import UPLOAD

        boundary = "smm-" + uuid4().hex
        meta = json.dumps({
            "name": name,
            "parents": [parent],
            "appProperties": {"smmMetadata": "blob", "sha256": name},
        }, ensure_ascii=False).encode("utf-8")
        body = _multipart(boundary, meta, data)
        response = self.drive.request(
            "POST", UPLOAD + "/files",
            params={"uploadType": "multipart", "fields": "id,name"},
            headers={"Content-Type": "multipart/related; boundary=" + boundary},
            data=body, retry=False,
        )
        try:
            return str(self.drive.body(response)["id"])
        finally:
            response.close()

    def update_file(self, file_id: str, data: bytes) -> None:
        from urllib.parse import quote
        from uuid import uuid4

        from services.cloud_backup.google_drive import UPLOAD

        boundary = "smm-" + uuid4().hex
        meta = json.dumps({"name": CATALOG_NAME}, ensure_ascii=False).encode("utf-8")
        body = _multipart(boundary, meta, data)
        response = self.drive.request(
            "PATCH", UPLOAD + "/files/" + quote(file_id, safe=""),
            params={"uploadType": "multipart", "fields": "id,name"},
            headers={"Content-Type": "multipart/related; boundary=" + boundary},
            data=body, retry=False,
        )
        response.close()

    def list_child_names(self, parent: str) -> list[tuple[str, str]]:
        """Every file name under ``parent``. ``list_files`` already walks every page."""
        from services.cloud_backup.google_drive import FOLDER, _literal

        names: list[tuple[str, str]] = []
        for row in self.drive.list_files(
            f"{_literal(parent)} in parents and mimeType != {_literal(FOLDER)}"
        ):
            if row.get("mimeType") == FOLDER:
                continue
            name = str(row.get("name") or "")
            if name:
                names.append((name, str(row.get("id") or "")))
        return names

    def download(self, file_id: str) -> bytes:
        from urllib.parse import quote

        from services.cloud_backup.google_drive import API

        with self.drive.request(
            "GET", API + "/files/" + quote(file_id, safe=""),
            params={"alt": "media"},
        ) as response:
            return bytes(response.content)

    def close(self) -> None:
        abort = getattr(self.drive, "abort", None)
        if abort is not None:
            abort()


def _multipart(boundary: str, metadata: bytes, payload: bytes) -> bytes:
    marker = ("--" + boundary + "\r\n").encode("ascii")
    return (
        marker
        + b"Content-Type: application/json; charset=UTF-8\r\n\r\n"
        + metadata + b"\r\n"
        + marker
        + b"Content-Type: application/octet-stream\r\n\r\n"
        + payload + b"\r\n--"
        + boundary.encode("ascii") + b"--\r\n"
    )


def _list_remote_children(client, parent: str) -> list[tuple[str, str]]:
    """One paginated listing of a blob folder. Names are the SHA-256 file names."""
    lister = getattr(client, "list_child_names", None)
    if callable(lister):
        return [(str(name), str(file_id)) for name, file_id in lister(parent)]
    list_files = getattr(client, "list_files", None)
    if callable(list_files):
        from services.cloud_backup.google_drive import FOLDER, _literal

        found: list[tuple[str, str]] = []
        query = f"{_literal(parent)} in parents and mimeType != {_literal(FOLDER)}"
        for row in list_files(query):
            if row.get("mimeType") == FOLDER:
                continue
            name = str(row.get("name") or "")
            if name:
                found.append((name, str(row.get("id") or "")))
        return found
    nodes = getattr(client, "nodes", None)
    if isinstance(nodes, dict):
        return [
            (str(node.get("name") or ""), str(node.get("id") or ""))
            for node in nodes.values()
            if node.get("parent") == parent and not node.get("folder") and node.get("name")
        ]
    return []


def _cloud_meta_cache(cache_dir: Path | None) -> CloudMetaCache:
    if cache_dir is not None:
        return CloudMetaCache(cache_dir)
    if os.environ.get("PYTEST_CURRENT_TEST"):
        import tempfile

        return CloudMetaCache(Path(tempfile.mkdtemp(prefix="smm-cloud-meta-")))
    from core.paths import cloud_meta_cache_dir

    return CloudMetaCache(cloud_meta_cache_dir())


class GoogleDriveMetadataBackend:
    """Catalog and CAS blobs in the connected Google Drive SMM folder.

    ``put_blob`` / ``get_blob`` store ``<sha256>`` in ``blobs/covers`` or
    ``blobs/snapshots`` and skip an upload when that hash is already there.
    The catalog is one compressed file, replaced through its existing Drive
    file id.
    """

    def __init__(self, drive, *, cache_dir: Path | None = None) -> None:
        self._drive = drive
        self._client = None
        self._layout: dict[str, str] | None = None
        self._lock = threading.RLock()
        self._index_lock = threading.Lock()
        self.known_remote_blobs: set[str] = set()
        self._blob_ids: dict[str, str] = {}
        self._blob_index_ready = False
        self._catalog_file_id: str | None = None
        self._catalog_row: dict | None = None
        self.catalog_writes = 0
        self.blobs = _DriveBlobView(self)
        self._meta_cache = _cloud_meta_cache(cache_dir)

    def client(self):
        if self._client is None:
            self._client = self._drive() if callable(self._drive) else self._drive
        return self._client

    def layout(self) -> dict[str, str]:
        if self._layout is None:
            client = self.client()
            vault = client.ensure_folder(client.smm_root(), VAULT_NAME)
            blobs = client.ensure_folder(vault, "blobs")
            self._layout = {
                "vault": vault,
                "covers": client.ensure_folder(blobs, "covers"),
                "snapshots": client.ensure_folder(blobs, "snapshots"),
                "game_covers": client.ensure_folder(blobs, "game_covers"),
            }
        return self._layout

    def ensure_remote_blob_index(self) -> None:
        """Remember blob hashes. A fresh ``cache/cloud_meta`` index skips Drive listing."""
        if self._blob_index_ready:
            return
        with self._index_lock:
            if self._blob_index_ready:
                return
            cached = self._meta_cache.read_blob_index()
            if cached is not None:
                with self._lock:
                    for mapping in cached.values():
                        self.known_remote_blobs.update(mapping)
                        self._blob_ids.update(mapping)
                    self._blob_index_ready = True
                return
            with self._lock:
                layout = dict(self.layout())
                client = self.client()
            grouped: dict[str, dict[str, str]] = {kind: {} for kind in ("covers", "snapshots", "game_covers")}
            for kind in grouped:
                parent = layout.get(kind)
                if not parent:
                    continue
                for name, file_id in _list_remote_children(client, parent):
                    digest = name[:-4] if name.endswith(".zst") else name
                    digest = digest.strip().lower()
                    if digest:
                        grouped[kind][digest] = file_id or digest
            with self._lock:
                for mapping in grouped.values():
                    self.known_remote_blobs.update(mapping)
                    self._blob_ids.update(mapping)
                self._blob_index_ready = True
            try:
                self._meta_cache.write_blob_index(grouped)
            except OSError:
                logger.debug("remote blob index cache skipped", exc_info=True)

    def put_blob(self, sha256: str, blob_type: str, data: bytes) -> str:
        digest = str(sha256 or "").strip().lower()
        kind = str(blob_type or "").strip()
        if kind not in _BLOB_TYPES or not digest or not data:
            raise OSError("metadata blob is empty or has an unknown type")
        try:
            self.ensure_remote_blob_index()
        except Exception:
            logger.debug("remote blob index skipped", exc_info=True)
        with self._lock:
            if digest in self.known_remote_blobs:
                return self._blob_ids.get(digest, digest)
            parent = self.layout()[kind]
            client = self.client()
            indexed = self._blob_index_ready
        if not indexed:
            found = client.find_child(parent, digest)
            if found is not None:
                file_id = str(found["id"])
                self._remember_remote_blob(kind, digest, file_id)
                return file_id
        try:
            file_id = str(client.upload_new(parent, digest, bytes(data)))
        except Exception as exc:
            if isinstance(exc, MetadataRateLimit) or _is_rate_limit(exc):
                if isinstance(exc, MetadataRateLimit):
                    raise
                status = int(getattr(exc, "status_code", 429) or 429)
                raise MetadataRateLimit(str(exc), status) from exc
            if isinstance(exc, OSError):
                raise
            raise OSError(f"metadata blob upload failed: {digest}") from exc
        self._remember_remote_blob(kind, digest, file_id)
        return file_id

    def _remember_remote_blob(self, kind: str, digest: str, file_id: str) -> None:
        with self._lock:
            self.known_remote_blobs.add(digest)
            self._blob_ids[digest] = file_id
        try:
            self._meta_cache.append_blob(kind, digest, file_id)
        except OSError:
            logger.debug("remote blob index append skipped", exc_info=True)

    def get_blob(self, sha256: str, blob_type: str) -> bytes:
        digest = str(sha256 or "").strip().lower()
        kind = str(blob_type or "").strip()
        try:
            self.ensure_remote_blob_index()
        except Exception:
            logger.debug("remote blob index skipped", exc_info=True)
        with self._lock:
            file_id = self._blob_ids.get(digest, "")
            client = self.client()
            parent = self.layout()[kind]
        if not file_id:
            found = client.find_child(parent, digest)
            if found is None:
                raise FileNotFoundError(digest)
            file_id = str(found["id"])
            self._remember_remote_blob(kind, digest, file_id)
        return bytes(client.download(file_id))

    def blob_exists(self, sha256: str, blob_type: str) -> bool:
        digest = str(sha256 or "").strip().lower()
        kind = str(blob_type or "").strip()
        if kind not in _BLOB_TYPES or not digest:
            return False
        try:
            self.ensure_remote_blob_index()
        except Exception:
            logger.debug("remote blob index skipped", exc_info=True)
            with self._lock:
                return self.client().find_child(self.layout()[kind], digest) is not None
        with self._lock:
            return digest in self.known_remote_blobs

    def commit_document(self, kind: str, canonical: str, document: dict) -> int:
        return self.commit_documents([(kind, canonical, document)])

    def commit_documents(self, rows: list[tuple[str, str, dict]]) -> int:
        """Merge every document, then replace the catalog file once."""
        if not rows:
            with self._lock:
                catalog = self._load_catalog()
            return int(catalog.get("revision") or 0)
        with self._lock:
            catalog = self._load_catalog()
            revision = int(catalog.get("revision") or 0)
            objects = dict(catalog.get("objects") or {})
            for kind, canonical, document in rows:
                clean = cloud_document(document)
                current = ((objects.get(canonical) or {}).get("document") or {})
                merged = merge_cloud_documents(current, clean) if current else clean
                revision += 1
                objects[canonical] = {"kind": kind, "revision": revision, "document": merged}
            self._save_catalog({"revision": revision, "objects": objects})
            return revision

    def changes_since(self, revision: int) -> list[dict]:
        with self._lock:
            catalog = self._load_catalog()
        found = []
        for canonical, row in (catalog.get("objects") or {}).items():
            if int(row.get("revision") or 0) <= int(revision):
                continue
            document = cloud_document(row.get("document") or {})
            document["canonical_id"] = canonical
            document["revision"] = int(row.get("revision") or 0)
            document["kind"] = row.get("kind") or "mod"
            found.append(document)
        found.sort(key=lambda item: int(item["revision"]))
        return found

    def get(self, canonical: str) -> dict | None:
        with self._lock:
            catalog = self._load_catalog()
        row = (catalog.get("objects") or {}).get(canonical)
        if not row:
            return None
        document = cloud_document(row.get("document") or {})
        document["canonical_id"] = canonical
        document["revision"] = int(row.get("revision") or 0)
        document["kind"] = row.get("kind") or "mod"
        return document

    def close(self) -> None:
        client = self._client
        closer = getattr(client, "close", None)
        if closer is not None:
            closer()

    def _load_catalog(self) -> dict:
        client = self.client()
        found = client.find_child(self.layout()["vault"], CATALOG_NAME)
        if found is None:
            return {"revision": 0, "objects": {}}
        self._catalog_file_id = str(found["id"])
        self._catalog_row = found
        fingerprint = catalog_fingerprint(found)
        cached = self._meta_cache.read_catalog(fingerprint)
        if cached is None:
            cached = bytes(client.download(self._catalog_file_id))
            try:
                self._meta_cache.write_catalog(fingerprint, cached)
            except OSError:
                logger.debug("catalog fingerprint cache skipped", exc_info=True)
        payload = json.loads(decompress_snapshot(cached).decode("utf-8"))
        if not isinstance(payload, dict):
            return {"revision": 0, "objects": {}}
        payload.setdefault("objects", {})
        return payload

    def _save_catalog(self, catalog: dict) -> None:
        client = self.client()
        vault = self.layout()["vault"]
        blob = compress_snapshot(json.dumps(catalog, ensure_ascii=False, sort_keys=True).encode("utf-8"))
        if self._catalog_file_id:
            client.update_file(self._catalog_file_id, blob)
        else:
            self._catalog_file_id = str(client.upload_new(vault, CATALOG_NAME, blob))
        self.catalog_writes += 1
        found = client.find_child(vault, CATALOG_NAME) or {}
        if not found.get("id"):
            found = {"id": self._catalog_file_id}
        self._catalog_row = found
        try:
            self._meta_cache.write_catalog(catalog_fingerprint(found), blob)
        except OSError:
            logger.debug("catalog fingerprint cache skipped", exc_info=True)


def google_drive_metadata_backend(vault=None, opener=None):
    """Bind the Drive vault when this Windows user already authorized SMM. Otherwise stay local."""
    try:
        from services.cloud_backup.cloud_auth import CloudError, CredentialVault
        from core.paths import data_dir

        store = vault if vault is not None else CredentialVault(data_dir() / "cloud-backup")
        try:
            authorized = bool(store.load().get("authorization"))
        except CloudError:
            logger.info("cloud metadata sync skipped: Google Drive credentials are unreadable")
            return None
        if not authorized:
            return None

        def _open():
            if opener is not None:
                return opener()
            from services.cloud_backup.session import open_drive
            return DriveVaultClient(open_drive(store))

        return GoogleDriveMetadataBackend(_open)
    except Exception:
        logger.info("cloud metadata sync skipped: Google Drive is not connected", exc_info=True)
        return None


def _enabled(settings: dict) -> bool:
    return str(settings.get("enabled") or "").strip().lower() in {"1", "true", "yes", "on"}


def _configured(settings: dict) -> bool:
    dsn = str(settings.get("postgres_dsn") or "").strip()
    endpoint = str(settings.get("s3_endpoint") or "").strip()
    bucket = str(settings.get("s3_bucket") or "").strip()
    if dsn.startswith("sqlite:") and endpoint.startswith("mock:"):
        return True
    return bool(dsn and endpoint and bucket and settings.get("s3_access_key") and settings.get("s3_secret_key"))


def open_backends(settings: dict):
    from core.cas_blob_store import DirectoryBlobStore, S3BlobStore

    dsn = str(settings.get("postgres_dsn") or "").strip()
    endpoint = str(settings.get("s3_endpoint") or "").strip()
    if dsn.startswith("sqlite:"):
        cloud = SqliteCloudBackend(dsn.split("sqlite:", 1)[1])
    else:
        cloud = PostgresMetadataBackend(dsn)
        cloud.ensure()
    if endpoint.startswith("mock:"):
        blobs = DirectoryBlobStore(Path(endpoint.split("mock:", 1)[1]))
    else:
        blobs = S3BlobStore(
            endpoint=endpoint,
            bucket=str(settings.get("s3_bucket") or ""),
            access_key=str(settings.get("s3_access_key") or ""),
            secret_key=str(settings.get("s3_secret_key") or ""),
            region=str(settings.get("s3_region") or "auto"),
        )
    return cloud, blobs


def start_metadata_runtime(db, *, settings: dict | None = None, cloud=None, blobs=None, drive=None, interval: float = 30, cache: Path | None = None):
    """Bind metadata sync when Google Drive is connected. A missing account stays local."""
    try:
        if drive is not None:
            backend = GoogleDriveMetadataBackend(drive)
            cloud, blobs = backend, backend.blobs
        elif cloud is None or blobs is None:
            if settings is not None:
                chosen = dict(settings)
                if not _enabled(chosen):
                    return None
                if not _configured(chosen):
                    logger.info("cloud metadata sync is enabled but incomplete; staying local")
                    return None
                cloud, blobs = open_backends(chosen)
            else:
                backend = google_drive_metadata_backend()
                if backend is None:
                    logger.info("cloud metadata sync staying local; Google Drive is not connected")
                    return None
                cloud, blobs = backend, backend.blobs
        root = Path(getattr(db, "db_path", "") or ".").parent
        local_path = root / "metadata_sync.db"
        cache_dir = Path(cache) if cache is not None else root / "metadata-cache"
        engine = MetadataSyncEngine(LocalMetadataStore(local_path), cloud, blobs, cache_dir)
        engine.product_db = db
        engine._had_local = bool(_product_mod_ids(db))
        previous = current_engine()
        if previous is not None and previous is not engine:
            previous._stop.set()
            previous._wake.set()
        bind_engine(engine)

        def _loop() -> None:
            engine._prepare_remote_index()
            while not engine._stop.is_set():
                try:
                    engine.cycle()
                except Exception as exc:
                    logger.exception("cloud metadata sync cycle failed")
                    try:
                        engine._note_sync(0, _cycle_failure_message(exc))
                    except Exception:
                        pass
                if engine._stop.is_set():
                    return
                if engine._wake.is_set():
                    engine._wake.clear()
                    continue
                wait = interval + float(getattr(engine, "_next_wait_extra", 0) or 0)
                engine._wake.wait(wait)
                engine._wake.clear()

        engine._thread = threading.Thread(target=_loop, name="smm-metadata-sync", daemon=True)
        engine._thread.start()
        return engine
    except Exception:
        logger.exception("cloud metadata sync did not start")
        bind_engine(None)
        return None


def stop_metadata_runtime() -> None:
    engine = current_engine()
    if engine is None:
        return
    engine._stop.set()
    wake = getattr(engine, "_wake", None)
    if wake is not None:
        wake.set()
    thread = getattr(engine, "_thread", None)
    if thread is not None and thread.is_alive() and thread is not threading.current_thread():
        thread.join(timeout=2)
    if current_engine() is engine:
        bind_engine(None)
    closer = getattr(getattr(engine, "cloud", None), "close", None)
    if closer is not None:
        try:
            closer()
        except Exception:
            logger.debug("metadata drive close skipped", exc_info=True)


def failed_metadata_canonical_ids() -> set[str]:
    """Canonical ids still waiting after a recorded metadata sync failure.

    A healthy queue (failure count at zero) is not a per-Mod failure.
    """
    engine = current_engine()
    if engine is None:
        return set()
    try:
        with engine._lock:
            if int(engine.local.read_state("sync_failures", "0") or 0) <= 0:
                return set()
            rows = engine.local.conn.execute(
                "SELECT DISTINCT canonical_id FROM local_sync_outbox WHERE sent = 0"
            ).fetchall()
    except Exception:
        logger.debug("metadata failure identities skipped", exc_info=True)
        return set()
    return {str(row["canonical_id"]) for row in rows if row["canonical_id"]}


def metadata_status() -> dict:
    """Local outbox and last result. This read never calls Google Drive."""
    engine = current_engine()
    if engine is None:
        return {
            "connected": False,
            "account": "",
            "vault": VAULT_NAME,
            "pending": 0,
            "failed": 0,
            "games": 0,
            "mods": 0,
            "profiles": 0,
            "blobs": 0,
            "last_sync": "",
            "state": "local",
            "message": "未连接 Google Drive",
            "progress_done": 0,
            "progress_total": 0,
            "flags": {"metadata": True, "blobs": True, "tombstone": True},
            "log": [],
            "verify": None,
            "paused": False,
        }
    try:
        return engine.status()
    except Exception:
        logger.debug("metadata status skipped", exc_info=True)
        return {
            "connected": True,
            "account": "Google Drive",
            "vault": VAULT_NAME,
            "pending": 0,
            "failed": 0,
            "games": 0,
            "mods": 0,
            "profiles": 0,
            "blobs": 0,
            "last_sync": "",
            "state": "error",
            "message": "同步状态暂时不可用",
            "progress_done": 0,
            "progress_total": 0,
            "flags": {"metadata": True, "blobs": True, "tombstone": True},
            "log": [],
            "verify": None,
            "paused": False,
        }


def metadata_command(op: str, flags: dict | None = None) -> dict:
    """Queue a sync action and return the last local status. No Drive I/O here."""
    engine = current_engine()
    status = metadata_status()
    if engine is None:
        return {"success": False, **status, "message": "云端同步未连接"}
    action = str(op or "").strip()
    if action == "flags" and isinstance(flags, dict):
        mapping = {
            "metadata": "policy_metadata",
            "blobs": "policy_blobs",
            "tombstone": "policy_tombstone",
        }
        with engine._lock:
            for key, state_key in mapping.items():
                if key in flags:
                    engine.local.write_state(state_key, "0" if flags[key] in (False, 0, "0") else "1")
        return {"success": True, **engine.status(), "message": "同步策略已保存"}
    if action == "pause":
        with engine._lock:
            engine._paused = True
            engine._pause_loaded = True
            engine.local.write_state("sync_paused", "1")
            engine._append_log_locked("已暂停后台同步")
        return {"success": True, **engine.status(), "message": "已暂停后台同步"}
    if action == "resume":
        with engine._lock:
            engine._paused = False
            engine._pause_loaded = True
            engine.local.write_state("sync_paused", "0")
            engine._append_log_locked("已继续后台同步")
        engine._wake.set()
        return {"success": True, **engine.status(), "message": "已继续后台同步"}
    if action == "pull":
        engine._pull_requested = True
        with engine._lock:
            engine._append_log_locked("已排队从云端拉取")
        engine._wake.set()
        return {"success": True, **engine.status(), "message": "已开始从云端拉取"}
    if action == "sync":
        with engine._lock:
            engine.local.write_state("bootstrapped", "0")
            engine.local.write_state("bootstrap_offset", "0")
            engine._sync_requested = True
            engine._append_log_locked("已排队全量校准")
        engine._wake.set()
        return {"success": True, **engine.status(), "message": "已开始全量校准"}
    if action == "verify":
        engine._verify_requested = True
        engine._wake.set()
        return {"success": True, **engine.status(), "message": "已开始核对云端目录"}
    if action == "log":
        return {"success": True, **engine.status(), "message": ""}
    return {"success": False, **status, "message": "未知同步操作"}


def notify_product_upsert(db, mod_pk: int) -> None:
    engine = current_engine()
    if engine is None:
        return
    _schedule_metadata_enqueue(lambda: engine.enqueue_product(db, int(mod_pk)))


def notify_product_delete(snapshot: dict | None) -> None:
    engine = current_engine()
    if engine is None or not snapshot:
        return
    try:
        engine.enqueue_product_delete(snapshot)
    except Exception:
        logger.debug("metadata delete enqueue skipped", exc_info=True)


def notify_deployment_profile(db, record_id: int) -> None:
    engine = current_engine()
    if engine is None:
        return
    try:
        engine.enqueue_profile(db, int(record_id))
    except Exception:
        logger.debug("metadata profile enqueue skipped", exc_info=True)


def notify_deployment_profile_delete(app_id: int, name: str) -> None:
    engine = current_engine()
    if engine is None:
        return
    try:
        engine.enqueue_profile_delete(int(app_id), str(name or ""))
    except Exception:
        logger.debug("metadata profile delete skipped", exc_info=True)


def notify_deployment_order(db, app_id: int) -> None:
    engine = current_engine()
    if engine is None:
        return
    try:
        engine.enqueue_order_touch(db, int(app_id))
    except Exception:
        logger.debug("metadata order enqueue skipped", exc_info=True)


def remember_load_order(db, app_id: int, internal_ids: list[str]) -> str:
    """Called after a load-order save has released the product lock."""
    engine = current_engine()
    if engine is None:
        return ""
    try:
        return engine.enqueue_load_order(db, int(app_id), list(internal_ids or []))
    except Exception:
        logger.debug("metadata load order enqueue skipped", exc_info=True)
        return ""


def capture_product_document(db, mod_pk: int) -> dict | None:
    document, _source = _product_document(db, int(mod_pk))
    return document


def materialize_product_cover(db, asset):
    engine = current_engine()
    if engine is None:
        return None
    try:
        return engine.serve_product_cover(db, asset)
    except Exception:
        logger.debug("cover restore skipped", exc_info=True)
        return None


def materialize_product_snapshot(db, asset):
    engine = current_engine()
    if engine is None:
        return None
    try:
        return engine.serve_product_snapshot(db, asset)
    except Exception:
        logger.debug("snapshot restore skipped", exc_info=True)
        return None


def restore_snapshot_for_folder(folder: Path) -> Path | None:
    engine = current_engine()
    if engine is None or engine.product_db is None:
        return None
    root = Path(folder)
    try:
        rows = engine.product_db._conn.execute(
            "SELECT mod_id, last_known_path FROM mods"
        ).fetchall()
    except Exception:
        return None
    mod_pk = 0
    for row in rows:
        stored = Path(str(row["last_known_path"] or ""))
        if not str(stored):
            continue
        try:
            same = stored.resolve() == root.resolve()
        except OSError:
            same = stored == root
        if same:
            mod_pk = int(row["mod_id"])
            break
    if not mod_pk:
        return None

    class _Asset:
        pass

    asset = _Asset()
    asset.mod_pk = mod_pk
    restored = engine.serve_product_snapshot(engine.product_db, asset)
    if restored is None or not restored.is_file():
        return None
    if restored.resolve().is_relative_to(root.resolve()):
        return restored
    dest = root / ".info" / "index.html"
    dest.parent.mkdir(parents=True, exist_ok=True)
    dest.write_bytes(restored.read_bytes())
    return dest


def _catalog_kind(card: dict) -> str:
    kind = str(card.get("kind") or "")
    if kind:
        return kind
    entity = str(card.get("canonical_id") or "")
    if entity.startswith("profile:"):
        return "deployment_profile"
    if entity.startswith("order:"):
        return "deployment_order"
    if entity.startswith("game:"):
        return "game"
    return "mod"


def _contains_local_path(value) -> bool:
    if isinstance(value, str):
        if "\\" in value:
            return True
        return len(value) > 2 and value[1] == ":" and value[2] in "\\/"
    if isinstance(value, dict):
        return any(_contains_local_path(item) for item in value.values())
    if isinstance(value, list):
        return any(_contains_local_path(item) for item in value)
    return False


def _clean_member(value: str) -> str:
    text = str(value or "").strip()
    if not text or _contains_local_path(text):
        return ""
    return text


def _canonical_from_mod_row(row) -> str:
    platform = str(row["platform"] or "steam").lower()
    workshop_id = str(row["external_id"] or "")
    if platform == "steam" and not workshop_id:
        workshop_id = str(row["workspace_id"] or "")
    return canonical_id(
        platform=platform,
        app_id=int(row["app_id"] or 0),
        workshop_id=workshop_id if platform == "steam" else "",
        entity_uuid=str(row["internal_id"] or ""),
    )


def _iter_event_blobs(event: dict):
    """Blob hashes referenced by one outbox row, with the key function for each."""
    document = event.get("document") if isinstance(event.get("document"), dict) else {}
    kind = str(event.get("kind") or document.get("kind") or "")
    if kind == "game":
        digest = str(document.get("game_cover_sha256") or event.get("cover_sha256") or "").strip().lower()
        if digest:
            yield digest, game_cover_object_key
        return
    for digest, maker in (
        (str(event.get("cover_sha256") or document.get("cover_sha256") or ""), cover_object_key),
        (str(event.get("snapshot_sha256") or document.get("snapshot_sha256") or ""), snapshot_object_key),
    ):
        token = str(digest or "").strip().lower()
        if token:
            yield token, maker


def _game_document(app_id: int, game_name: str, cover_sha256: str = "") -> dict:
    name = str(game_name or "")
    document = {
        "canonical_id": f"game:{int(app_id)}",
        "kind": "game",
        "app_id": int(app_id),
        "game_name": name,
        "name": name,
        "human_updated_at": utc_now(),
        "is_deleted": 0,
    }
    digest = str(cover_sha256 or "").strip().lower()
    if digest:
        document["game_cover_sha256"] = digest
    return document


def _type_name(app_id: int, type_id) -> str:
    if not type_id:
        return ""
    try:
        from services.mod_type_catalog import ModTypeCatalog
        catalog = ModTypeCatalog()
        if not catalog.path.is_file():
            return ""
        catalog.reload(read_only=True)
        return str(catalog.resolve_name(app_id, type_id) or "")
    except Exception:
        return ""


def _restore_type_name(app_id: int, type_id, type_name: str):
    label = str(type_name or "").strip()
    tid = int(type_id) if str(type_id or "").strip().isdigit() else None
    if tid is not None and tid <= 0:
        tid = None
    if tid is None and not label:
        return None
    try:
        from services.mod_type_catalog import ModTypeCatalog
        catalog = ModTypeCatalog()
        if catalog.path.is_file():
            catalog.reload(read_only=True)
        else:
            catalog._games = {}
            catalog._order = {}
            catalog._valid = True
        names = catalog._games.setdefault(int(app_id), {})
        if label:
            for existing_id, existing_name in names.items():
                if existing_name == label:
                    return int(existing_id)
        if tid and label and names.get(tid) != label and tid not in names:
            names[tid] = label
            order = catalog._order.setdefault(int(app_id), [])
            if tid not in order:
                order.append(tid)
            catalog._valid = True
            catalog._save()
        return tid
    except Exception:
        logger.debug("type name restore skipped", exc_info=True)
        return tid


def _profile_document(db, record_id: int) -> dict | None:
    row = db._conn.execute(
        "SELECT * FROM deployment_records WHERE id = ?",
        (int(record_id),),
    ).fetchone()
    if row is None:
        return None
    keys = set(row.keys())
    app_id = int(row["app_id"] or 0)
    items = db._conn.execute(
        """
        SELECT m.app_id, m.platform, m.external_id, m.workspace_id, m.internal_id
        FROM deployment_record_items i
        JOIN mods m ON m.mod_id = i.mod_id
        WHERE i.record_id = ?
        ORDER BY i.id
        """,
        (int(record_id),),
    ).fetchall()
    game = db._conn.execute("SELECT name FROM games WHERE app_id = ?", (app_id,)).fetchone()
    name = str(row["name"] or "")
    members = [item for item in (_canonical_from_mod_row(item) for item in items) if _clean_member(item)]
    return {
        "canonical_id": f"profile:{app_id}:{name}",
        "kind": "deployment_profile",
        "app_id": app_id,
        "game_name": str(game["name"] or "") if game is not None else "",
        "name": name,
        "note": str(row["note"] or "") if "note" in keys else "",
        "created_at": str(row["created_at"] or ""),
        "members": members,
        "human_updated_at": str(row["updated_at"] or utc_now()),
        "is_deleted": 0,
    }


def _explicit_order_document(db, app_id: int, internal_ids: list[str]) -> dict | None:
    if int(app_id) <= 0:
        return None
    game = db._conn.execute("SELECT name FROM games WHERE app_id = ?", (int(app_id),)).fetchone()
    members = []
    for token in internal_ids:
        row = db._conn.execute(
            """
            SELECT app_id, platform, external_id, workspace_id, internal_id
            FROM mods WHERE internal_id = ?
            """,
            (str(token),),
        ).fetchone()
        if row is None:
            continue
        member = _clean_member(_canonical_from_mod_row(row))
        if member and member not in members:
            members.append(member)
    return _order_document(app_id, str(game["name"] or "") if game is not None else "", members)


def _touched_order_document(db, app_id: int, previous: list[str]) -> dict | None:
    game = db._conn.execute("SELECT name FROM games WHERE app_id = ?", (int(app_id),)).fetchone()
    rows = db._conn.execute(
        """
        SELECT app_id, platform, external_id, workspace_id, internal_id
        FROM mods
        WHERE app_id = ? AND deploy_status = 'deployed'
        ORDER BY COALESCE(deploy_time, ''), mod_id
        """,
        (int(app_id),),
    ).fetchall()
    deployed = []
    for row in rows:
        member = _clean_member(_canonical_from_mod_row(row))
        if member and member not in deployed:
            deployed.append(member)
    deployed_set = set(deployed)
    if previous:
        members = [item for item in previous if item in deployed_set]
        for item in deployed:
            if item not in members:
                members.append(item)
    else:
        members = deployed
    return _order_document(app_id, str(game["name"] or "") if game is not None else "", members)


def _order_document(app_id: int, game_name: str, members: list[str]) -> dict:
    return {
        "canonical_id": f"order:{int(app_id)}",
        "kind": "deployment_order",
        "app_id": int(app_id),
        "game_name": game_name,
        "name": game_name,
        "members": list(members),
        "note": "",
        "human_updated_at": utc_now(),
        "is_deleted": 0,
    }


def _project_game(db, card: dict) -> bool:
    app_id = int(card.get("app_id") or 0)
    if app_id <= 0:
        return False
    db._conn.execute(
        "INSERT OR IGNORE INTO games(app_id, name, updated_at) VALUES (?, ?, ?)",
        (app_id, str(card.get("game_name") or card.get("name") or app_id), utc_now()),
    )
    db._conn.commit()
    return True


def _mod_pk_for_canonical(db, canonical: str) -> int | None:
    row = _find_existing_mod(db, {"canonical_id": canonical})
    return int(row["mod_id"]) if row is not None else None


def _project_profile(db, card: dict) -> bool:
    app_id = int(card.get("app_id") or 0)
    name = str(card.get("name") or "").strip()
    if app_id <= 0 or not name:
        return False
    _project_game(db, card)
    if int(card.get("is_deleted") or 0):
        db._conn.execute(
            """
            DELETE FROM deployment_record_items
            WHERE record_id IN (
                SELECT id FROM deployment_records
                WHERE app_id = ? AND name = ? COLLATE NOCASE
            )
            """,
            (app_id, name),
        )
        db._conn.execute(
            "DELETE FROM deployment_records WHERE app_id = ? AND name = ? COLLATE NOCASE",
            (app_id, name),
        )
        db._conn.commit()
        return True
    columns = {str(row[1]) for row in db._conn.execute("PRAGMA table_info(deployment_records)")}
    note = str(card.get("note") or "")
    existing = db._conn.execute(
        "SELECT id FROM deployment_records WHERE app_id = ? AND name = ? COLLATE NOCASE",
        (app_id, name),
    ).fetchone()
    now = utc_now()
    created = str(card.get("created_at") or now)
    if existing is None:
        if "note" in columns:
            cursor = db._conn.execute(
                """
                INSERT INTO deployment_records(app_id, name, created_at, updated_at, note)
                VALUES (?, ?, ?, ?, ?)
                """,
                (app_id, name, created, now, note),
            )
        else:
            cursor = db._conn.execute(
                """
                INSERT INTO deployment_records(app_id, name, created_at, updated_at)
                VALUES (?, ?, ?, ?)
                """,
                (app_id, name, created, now),
            )
        record_id = int(cursor.lastrowid)
    else:
        record_id = int(existing["id"])
        if "note" in columns:
            db._conn.execute(
                "UPDATE deployment_records SET updated_at = ?, note = ? WHERE id = ?",
                (now, note, record_id),
            )
        else:
            db._conn.execute(
                "UPDATE deployment_records SET updated_at = ? WHERE id = ?",
                (now, record_id),
            )
    db._conn.execute("DELETE FROM deployment_record_items WHERE record_id = ?", (record_id,))
    for canonical in card.get("members") or []:
        member = _clean_member(str(canonical))
        mod_pk = _mod_pk_for_canonical(db, member) if member else None
        if not mod_pk:
            continue
        db._conn.execute(
            "INSERT OR IGNORE INTO deployment_record_items(record_id, mod_id) VALUES (?, ?)",
            (record_id, mod_pk),
        )
    db._conn.commit()
    return True


def _project_order(db, card: dict, cache: Path) -> bool:
    members = [_clean_member(str(item)) for item in (card.get("members") or [])]
    members = [item for item in members if item]
    if not members:
        return False
    try:
        cache_root = Path(cache).resolve()
    except OSError:
        cache_root = Path(cache)
    base = datetime(2000, 1, 1, tzinfo=timezone.utc)
    changed = False
    for index, canonical in enumerate(members):
        mod_pk = _mod_pk_for_canonical(db, canonical)
        if not mod_pk:
            continue
        row = db._conn.execute(
            "SELECT last_known_path, deploy_time FROM mods WHERE mod_id = ?",
            (mod_pk,),
        ).fetchone()
        path = Path(str(row["last_known_path"] or "")) if row is not None else Path()
        try:
            in_cache = bool(str(path)) and path.resolve().is_relative_to(cache_root)
        except (OSError, ValueError):
            in_cache = False
        stamp = (base + timedelta(seconds=index)).strftime("%Y-%m-%dT%H:%M:%SZ")
        if row is not None and (in_cache or not str(row["deploy_time"] or "")):
            db._conn.execute(
                "UPDATE mods SET deploy_status = ?, deploy_time = ? WHERE mod_id = ?",
                ("deployed", stamp, mod_pk),
            )
        else:
            db._conn.execute(
                "UPDATE mods SET deploy_status = ? WHERE mod_id = ?",
                ("deployed", mod_pk),
            )
        changed = True
    if changed:
        db._conn.commit()
    return changed


def _product_mod_ids(db) -> list[int]:
    try:
        rows = db._conn.execute("SELECT mod_id FROM mods").fetchall()
    except Exception:
        return []
    return [int(row[0]) for row in rows]


def _product_document(db, mod_pk: int) -> tuple[dict | None, str]:
    row = db._conn.execute("SELECT * FROM mods WHERE mod_id = ?", (int(mod_pk),)).fetchone()
    if row is None:
        return None, ""
    keys = set(row.keys())
    app_id = int(row["app_id"] or 0)
    platform = str(row["platform"] or "steam").lower()
    workshop_id = str(row["external_id"] or "")
    if platform == "steam" and not workshop_id:
        workshop_id = str(row["workspace_id"] or "")
    entity_uuid = str(row["internal_id"] or "")
    names = db._conn.execute(
        """
        SELECT c.name, c.sort_order FROM collections c
        JOIN collection_mods m ON m.collection_id = c.collection_id
        WHERE m.mod_id = ?
        ORDER BY c.sort_order ASC, c.name ASC
        """,
        (int(mod_pk),),
    ).fetchall()
    tags = db._conn.execute(
        """
        SELECT tag_value FROM mod_tags
        WHERE mod_id = ? AND tag_type = 'category' AND TRIM(tag_value) != ''
        ORDER BY tag_value
        """,
        (int(mod_pk),),
    ).fetchall()
    game = db._conn.execute("SELECT name FROM games WHERE app_id = ?", (app_id,)).fetchone()
    display_name = str(row["display_name"] or "") if "display_name" in keys else ""
    type_id = int(row["type_id"]) if "type_id" in keys and row["type_id"] else None
    deploy_status = str(row["deploy_status"] or "") if "deploy_status" in keys else ""
    load_position = None
    if deploy_status == "deployed":
        ordered = db._conn.execute(
            """
            SELECT mod_id FROM mods
            WHERE app_id = ? AND deploy_status = 'deployed'
            ORDER BY COALESCE(deploy_time, ''), mod_id
            """,
            (app_id,),
        ).fetchall()
        ordered_ids = [int(item["mod_id"]) for item in ordered]
        if int(mod_pk) in ordered_ids:
            load_position = ordered_ids.index(int(mod_pk))
    collection_order = [
        {"name": str(item["name"]), "sort_order": int(item["sort_order"] or 0)}
        for item in names
    ]
    document = {
        "canonical_id": canonical_id(
            platform=platform,
            app_id=app_id,
            workshop_id=workshop_id if platform == "steam" else "",
            entity_uuid=entity_uuid,
        ),
        "platform": platform,
        "app_id": app_id,
        "game_name": str(game["name"] or "") if game is not None else "",
        "workshop_id": workshop_id if platform == "steam" else "",
        "workspace_id": str(row["workspace_id"] or ""),
        "entity_uuid": entity_uuid,
        "title": display_name.strip() or str(row["title"] or ""),
        "display_name": display_name,
        "description": str(row["description"] or ""),
        "user_notes": str(row["user_notes"] or ""),
        "favorite": int(row["favorite"] or 0),
        "tags": [str(item["tag_value"]) for item in tags],
        "collections": [item["name"] for item in collection_order],
        "collection_order": collection_order,
        "category": str(row["category"] or "") if "category" in keys else "",
        "type_id": type_id,
        "type_name": _type_name(app_id, type_id),
        "enabled": int(row["enabled"] or 0) if "enabled" in keys else 1,
        "deploy_status": deploy_status,
        "load_position": load_position,
        "kind": "mod",
        "cover_sha256": "",
        "snapshot_sha256": "",
        "cover_path": str(row["cover_path"] or "") if "cover_path" in keys else "",
        "is_deleted": 0,
        "human_updated_at": str(row["updated_at"] or utc_now()),
        "collected_updated_at": str(row["updated_at"] or utc_now()),
    }
    if app_id == 292030 and "game_version" in keys and row["game_version"]:
        document["game_version"] = str(row["game_version"])
    source = str(row["last_known_path"] or "") if "last_known_path" in keys else ""
    return document, source


def _heal_managed_cover(db, asset, data: bytes) -> None:
    """Write a vault cover back into the Mod folder when the local file is gone."""
    if not data:
        return
    try:
        _document, source = _product_document(db, int(getattr(asset, "mod_pk", 0) or 0))
    except Exception:
        return
    root = Path(source) if source else None
    if root is None or not root.is_dir():
        return
    info = root / ".info"
    try:
        if any(info.glob("cover.*")) or any(info.glob("preview.*")):
            return
        from services.mutation_context import assert_mutation_allowed

        dest = info / "cover.jpg"
        assert_mutation_allowed(dest)
        info.mkdir(parents=True, exist_ok=True)
        dest.write_bytes(data)
    except (OSError, RuntimeError):
        logger.debug("managed cover heal skipped", exc_info=True)


def _canonical_for_asset(db, asset) -> str:
    pk = int(getattr(asset, "mod_pk", 0) or 0)
    document, _source = _product_document(db, pk)
    if document is None:
        return ""
    return str(document["canonical_id"])


def _read_cover_bytes(source: str, cover_path: str) -> bytes:
    candidates = []
    if cover_path:
        path = Path(cover_path)
        if not path.is_absolute() and source:
            path = Path(source) / path
        candidates.append(path)
    if source:
        info = Path(source) / ".info"
        if info.is_dir():
            candidates.extend(sorted(info.glob("cover.*")))
            candidates.extend(sorted(info.glob("preview.*")))
    for path in candidates:
        if path.is_file() and path.stat().st_size:
            return path.read_bytes()
    return b""


def _read_snapshot_bytes(source: str) -> bytes:
    if not source:
        return b""
    root = Path(source)
    for relative in (".info/offline/index.html", ".info/index.html"):
        path = root / relative
        if path.is_file() and path.stat().st_size:
            return path.read_bytes()
    return b""


def _metadata_folder(cache: Path, entity: str) -> Path:
    safe = entity.replace(":", "_")
    return Path(cache) / "library" / safe


def _schedule_metadata_enqueue(work) -> None:
    """Queue a cloud enqueue off the user-save thread.

    The save request only commits SQLite. Blob staging and the sync lock run
    on this daemon, so a Drive cycle cannot keep the editor on 「正在保存」.
    """
    import threading

    def run() -> None:
        try:
            work()
        except Exception:
            logger.debug("metadata enqueue skipped", exc_info=True)

    threading.Thread(target=run, name="metadata-enqueue", daemon=True).start()


def _project_card(db, card: dict, engine: MetadataSyncEngine) -> bool:
    entity = str(card.get("canonical_id") or "")
    if not entity:
        return False
    folder = _metadata_folder(engine.cache, entity)
    info = folder / ".info"
    info.mkdir(parents=True, exist_ok=True)
    cover_bytes = b""
    if card.get("cover_sha256"):
        try:
            cover_bytes = engine.serve_cover(entity)
            (info / "cover.jpg").write_bytes(cover_bytes)
        except (OSError, FileNotFoundError, KeyError):
            cover_bytes = b""
    if card.get("snapshot_sha256"):
        try:
            (info / "index.html").write_text(engine.serve_snapshot(entity), encoding="utf-8")
        except (OSError, FileNotFoundError, KeyError, ValueError):
            pass
    app_id = _coerce_app_id(card.get("app_id"))
    product_lock = getattr(db, "_lock", None)
    if product_lock is not None:
        product_lock.acquire()
    try:
        return _project_card_locked(db, card, folder, info, app_id, cover_bytes, entity)
    finally:
        if product_lock is not None:
            product_lock.release()


def _project_card_locked(db, card: dict, folder: Path, info: Path, app_id: int, cover_bytes: bytes, entity: str) -> bool:
    db._conn.execute(
        "INSERT OR IGNORE INTO games(app_id, name, updated_at) VALUES (?, ?, ?)",
        (app_id, str(card.get("game_name") or app_id), utc_now()),
    )
    _app, workshop_id, entity_uuid = _identity_keys(card)
    if _app:
        app_id = _app
    platform = str(card.get("platform") or "steam")
    if not entity_uuid:
        entity_uuid = str(uuid4())
    workspace_id = str(card.get("workspace_id") or "") or workshop_id
    existing = _find_existing_mod(db, {
        "canonical_id": entity,
        "app_id": app_id,
        "platform": platform,
        "workshop_id": workshop_id,
        "entity_uuid": entity_uuid,
    })
    cover_rel = ".info/cover.jpg" if (info / "cover.jpg").is_file() else ""
    type_id = card.get("type_id")
    if "type_id" in card or card.get("type_name"):
        restored = _restore_type_name(app_id, type_id, str(card.get("type_name") or ""))
        if restored:
            type_id = restored
    category = str(card.get("category") or "") if "category" in card else None
    enabled = int(card.get("enabled") or 0) if "enabled" in card else None
    deploy_status = str(card.get("deploy_status") or "") if "deploy_status" in card else ""
    if existing is None:
        db._conn.execute(
            """
            INSERT INTO mods(
                app_id, title, display_name, description, user_notes, favorite, platform,
                external_id, workspace_id, internal_id, updated_at, last_known_path, cover_path,
                category, type_id, enabled, deploy_status
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                app_id, str(card.get("title") or ""), str(card.get("display_name") or ""),
                str(card.get("description") or ""),
                str(card.get("user_notes") or ""), int(card.get("favorite") or 0), platform,
                workshop_id, workspace_id, entity_uuid, utc_now(), str(folder), cover_rel,
                category or "", type_id, 1 if enabled is None else enabled,
                deploy_status or "not_deployed",
            ),
        )
    else:
        current = db._conn.execute(
            "SELECT last_known_path, updated_at FROM mods WHERE mod_id = ?",
            (int(existing["mod_id"]),),
        ).fetchone()
        current_path = str(current["last_known_path"] or "") if current is not None else ""
        local_stamp = str(current["updated_at"] or "") if current is not None else ""
        # A card read before a local deploy write must not push that write back to not_deployed.
        deploy_is_newer = stamp_rank(str(card.get("human_updated_at") or "")) > stamp_rank(local_stamp)
        if current_path and Path(current_path).is_dir():
            kept = current_path
            managed_info = Path(current_path) / ".info"
            if cover_bytes and not any(managed_info.glob("cover.*")):
                managed_info.mkdir(parents=True, exist_ok=True)
                try:
                    (managed_info / "cover.jpg").write_bytes(cover_bytes)
                except OSError:
                    pass
        else:
            kept = str(folder)
        # A newer local edit wins. The card was read before that save.
        card_stamp = str(card.get("human_updated_at") or "")
        keep_local_text = bool(card_stamp) and stamp_rank(local_stamp) >= stamp_rank(card_stamp)
        text_flag = 0 if keep_local_text else 1
        db._conn.execute(
            """
            UPDATE mods SET title = CASE WHEN ? = 1 THEN ? ELSE title END,
                display_name = CASE WHEN ? = 1 THEN ? ELSE display_name END,
                description = CASE WHEN ? = 1 THEN ? ELSE description END,
                user_notes = CASE WHEN ? = 1 THEN ? ELSE user_notes END,
                favorite = CASE WHEN ? = 1 THEN ? ELSE favorite END,
                last_known_path = ?, cover_path = CASE WHEN ? != '' THEN ? ELSE cover_path END,
                category = CASE WHEN ? = 1 THEN ? ELSE category END,
                type_id = CASE WHEN ? = 1 THEN ? ELSE type_id END,
                enabled = CASE WHEN ? = 1 THEN ? ELSE enabled END,
                deploy_status = CASE WHEN ? = 1 THEN ? ELSE deploy_status END,
                updated_at = CASE WHEN ? = 1 THEN ? ELSE updated_at END
            WHERE mod_id = ?
            """,
            (
                text_flag, str(card.get("title") or ""),
                text_flag, str(card.get("display_name") or ""),
                text_flag, str(card.get("description") or ""),
                text_flag, str(card.get("user_notes") or ""),
                text_flag, int(card.get("favorite") or 0),
                kept, cover_rel, cover_rel,
                1 if "category" in card else 0, category or "",
                1 if "type_id" in card else 0, type_id,
                1 if "enabled" in card else 0, 0 if enabled is None else enabled,
                1 if "deploy_status" in card and deploy_is_newer else 0, deploy_status,
                text_flag, utc_now(), int(existing["mod_id"]),
            ),
        )
    db._conn.commit()
    _ensure_collections(
        db, app_id, entity_uuid, workshop_id, platform,
        list(card.get("collection_order") or card.get("collections") or []),
    )
    _ensure_tags(db, app_id, entity_uuid, workshop_id, platform, list(card.get("tags") or []))
    return True


def _ensure_collections(db, app_id: int, entity_uuid: str, workshop_id: str, platform: str, names: list[str]) -> None:
    if platform == "steam" and workshop_id:
        row = db._conn.execute(
            """
            SELECT mod_id FROM mods
            WHERE app_id = ? AND (external_id = ? OR workspace_id = ?)
            """,
            (app_id, workshop_id, workshop_id),
        ).fetchone()
    else:
        row = db._conn.execute("SELECT mod_id FROM mods WHERE internal_id = ?", (entity_uuid,)).fetchone()
    if row is None:
        return
    mod_pk = int(row["mod_id"])
    for item in names:
        if isinstance(item, dict):
            name = str(item.get("name") or "")
            sort_order = int(item.get("sort_order") or 0)
        else:
            name = str(item or "")
            sort_order = 0
        if not name:
            continue
        db._conn.execute(
            """
            INSERT OR IGNORE INTO collections(app_id, name, created_at, updated_at)
            VALUES (?, ?, ?, ?)
            """,
            (app_id, name, utc_now(), utc_now()),
        )
        found = db._conn.execute(
            "SELECT collection_id FROM collections WHERE app_id = ? AND name = ?",
            (app_id, name),
        ).fetchone()
        if found is None:
            continue
        db._conn.execute(
            """
            INSERT OR IGNORE INTO collection_mods(collection_id, mod_id, created_at)
            VALUES (?, ?, ?)
            """,
            (int(found["collection_id"]), mod_pk, utc_now()),
        )
        db._conn.execute(
            "UPDATE collections SET sort_order = ? WHERE collection_id = ?",
            (sort_order, int(found["collection_id"])),
        )
    db._conn.commit()


def _ensure_tags(db, app_id: int, entity_uuid: str, workshop_id: str, platform: str, tags: list[str]) -> None:
    if platform == "steam" and workshop_id:
        row = db._conn.execute(
            "SELECT mod_id FROM mods WHERE app_id = ? AND (external_id = ? OR workspace_id = ?)",
            (app_id, workshop_id, workshop_id),
        ).fetchone()
    else:
        row = db._conn.execute("SELECT mod_id FROM mods WHERE internal_id = ?", (entity_uuid,)).fetchone()
    if row is None:
        return
    mod_pk = int(row["mod_id"])
    now = utc_now()
    for tag in tags:
        label = str(tag or "").strip()
        if not label:
            continue
        found = db._conn.execute(
            """
            SELECT 1 FROM mod_tags
            WHERE mod_id = ? AND tag_type = 'category' AND tag_value = ?
            """,
            (mod_pk, label),
        ).fetchone()
        if found is None:
            db._conn.execute(
                """
                INSERT INTO mod_tags(mod_id, tag_type, tag_value, created_at, updated_at)
                VALUES (?, 'category', ?, ?, ?)
                """,
                (mod_pk, label, now, now),
            )
    db._conn.commit()


def _hide_product_card(db, document: dict) -> None:
    entity_uuid = str(document.get("entity_uuid") or "")
    workshop_id = str(document.get("workshop_id") or "")
    app_id = int(document.get("app_id") or 0)
    if workshop_id:
        db._conn.execute(
            """
            UPDATE mods SET is_invalid = 1, invalid_reason = 'cloud_deleted'
            WHERE app_id = ? AND (external_id = ? OR workspace_id = ?)
            """,
            (app_id, workshop_id, workshop_id),
        )
    elif entity_uuid:
        db._conn.execute(
            "UPDATE mods SET is_invalid = 1, invalid_reason = 'cloud_deleted' WHERE internal_id = ?",
            (entity_uuid,),
        )
    db._conn.commit()
