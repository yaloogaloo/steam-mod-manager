"""Local index for the published current asset, plus recoverable publication intent."""

import json
import logging
import sqlite3

log = logging.getLogger(__name__)

_REQUIRED_COLUMNS = frozenset({
    'metadata_revision', 'workshop_json', 'release_pending', 'pending_json', 'cleanup_json',
})


def _schema_ready(conn):
    if conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='cloud_current_assets'"
    ).fetchone() is None:
        return False
    columns = {row[1] for row in conn.execute('PRAGMA table_info(cloud_current_assets)')}
    if not _REQUIRED_COLUMNS <= columns:
        return False
    return conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type='trigger' AND name='cloud_current_metadata_observed'"
    ).fetchone() is not None


def ensure(db):
    """Create the current-asset index on a writable library connection.

    ``DatabaseManager.open_existing`` does not run schema initialization.
    Cloud backup must still be able to read and write this index.
    """
    if db is None or not hasattr(db, '_conn'):
        return False
    with db._lock:
        if _schema_ready(db._conn):
            return True
        if getattr(db, '_read_only', False):
            return False
    from services.mutation_context import assert_mutation_allowed
    assert_mutation_allowed(db.db_path)
    with db._lock, db._conn:
        db._conn.execute('BEGIN IMMEDIATE')
        migrate(db._conn)
    return True


def migrate(conn):
    conn.execute("""
        CREATE TABLE IF NOT EXISTS cloud_current_transfer (
            key TEXT PRIMARY KEY,
            payload TEXT NOT NULL
        )
    """)
    conn.execute("""
        CREATE TABLE IF NOT EXISTS cloud_current_assets (
            internal_id TEXT PRIMARY KEY,
            mod_id INTEGER NOT NULL UNIQUE REFERENCES mods(mod_id) ON DELETE CASCADE,
            current_json TEXT,
            pending_json TEXT,
            cleanup_json TEXT,
            synced_at TEXT,
            metadata_pending INTEGER NOT NULL DEFAULT 0,
            metadata_revision INTEGER NOT NULL DEFAULT 0,
            workshop_json TEXT,
            release_pending INTEGER NOT NULL DEFAULT 0,
            status TEXT NOT NULL DEFAULT '',
            error TEXT NOT NULL DEFAULT ''
        )
    """)
    columns = {row[1] for row in conn.execute('PRAGMA table_info(cloud_current_assets)')}
    if 'metadata_revision' not in columns:
        conn.execute('ALTER TABLE cloud_current_assets ADD COLUMN metadata_revision INTEGER NOT NULL DEFAULT 0')
    if 'workshop_json' not in columns:
        conn.execute('ALTER TABLE cloud_current_assets ADD COLUMN workshop_json TEXT')
    if 'release_pending' not in columns:
        conn.execute('ALTER TABLE cloud_current_assets ADD COLUMN release_pending INTEGER NOT NULL DEFAULT 0')
    try:
        conn.execute("""
        CREATE TRIGGER IF NOT EXISTS cloud_current_metadata_observed
        AFTER UPDATE OF title, display_name, cover_path, description,
            custom_description, user_notes, source_url, platform, type_id,
            category, mod_version, game_version, mod_files ON mods
        WHEN OLD.title IS NOT NEW.title OR OLD.display_name IS NOT NEW.display_name
            OR OLD.cover_path IS NOT NEW.cover_path OR OLD.description IS NOT NEW.description
            OR OLD.custom_description IS NOT NEW.custom_description OR OLD.user_notes IS NOT NEW.user_notes
            OR OLD.source_url IS NOT NEW.source_url OR OLD.platform IS NOT NEW.platform
            OR OLD.type_id IS NOT NEW.type_id OR OLD.category IS NOT NEW.category
            OR OLD.mod_version IS NOT NEW.mod_version OR OLD.game_version IS NOT NEW.game_version
            OR OLD.mod_files IS NOT NEW.mod_files
        BEGIN
            UPDATE cloud_current_assets SET metadata_pending=1, metadata_revision=metadata_revision+1
                WHERE mod_id=NEW.mod_id;
        END
    """)
    except sqlite3.OperationalError:
        log.warning('cloud current-asset metadata trigger was not installed', exc_info=True)


def entry(db, identity, *, by_pk=False):
    if db is None or not hasattr(db, '_conn'):
        return None
    with db._lock:
        if not db._conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='cloud_current_assets'"
        ).fetchone():
            return None
        column = 'mod_id' if by_pk else 'internal_id'
        found = db._conn.execute(
            f'SELECT * FROM cloud_current_assets WHERE {column} = ?', (identity,)
        ).fetchone()
    if found is None:
        return None
    result = dict(found)
    for key in ('current_json', 'pending_json', 'cleanup_json'):
        result[key] = json.loads(result[key]) if result[key] else None
    return result


def archive_file_id(db, identity, *, by_pk=False):
    """Google Drive file id of the published archive, or '' when there is none."""
    found = entry(db, identity, by_pk=by_pk)
    if not found or not found.get("current_json"):
        return ""
    asset = (found["current_json"].get("manifest") or {}).get("asset") or {}
    return str(asset.get("id") or "").strip()


def has_valid_cloud_backup(db, mod_pk, internal_id="") -> bool:
    """True when a published current asset or a completed game backup exists."""
    if archive_file_id(db, mod_pk, by_pk=True):
        return True
    if internal_id and archive_file_id(db, internal_id):
        return True
    try:
        mid = int(mod_pk)
    except (TypeError, ValueError):
        return False
    with db._lock:
        row = db._conn.execute(
            "SELECT COALESCE(cloud_backed_up_hash, '') FROM mods WHERE mod_id = ?",
            (mid,),
        ).fetchone()
    return bool(row and str(row[0] or "").strip())


def library_cloud_flags(
    db,
    mod_pk,
    internal_id,
    last_known_path,
    *,
    cloud_hash=None,
    published=None,
) -> dict:
    """Library and detail share one answer for a missing local folder."""
    from pathlib import Path

    path = str(last_known_path or "").strip()
    try:
        local_dir = bool(path) and Path(path).is_dir()
    except OSError:
        local_dir = False
    if cloud_hash is None and published is None:
        valid = has_valid_cloud_backup(db, mod_pk, internal_id)
    else:
        valid = bool(published) or bool(str(cloud_hash or "").strip())
    return {
        "local_dir_exists": local_dir,
        "has_valid_cloud_backup": valid,
        "is_cloud_backed": bool(valid and not local_dir),
        "can_deploy": bool(local_dir or valid),
    }


def has_current(db, identity, *, by_pk=False):
    if db is None or not hasattr(db, '_conn'):
        return False
    column = 'mod_id' if by_pk else 'internal_id'
    with db._lock:
        if not db._conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='cloud_current_assets'"
        ).fetchone():
            return False
        return db._conn.execute(
            f'SELECT 1 FROM cloud_current_assets WHERE {column}=? AND current_json IS NOT NULL',
            (identity,),
        ).fetchone() is not None


def statuses(db, identities):
    with db._lock:
        if not db._conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='cloud_current_assets'"
        ).fetchone():
            return {}
        rows = db._conn.execute("""
            SELECT internal_id, current_json IS NOT NULL AS published, status, metadata_pending, synced_at,
                json_extract(current_json, '$.manifest.asset.sha256') AS sha256,
                json_extract(current_json, '$.manifest.asset.size') AS bytes
            FROM cloud_current_assets WHERE internal_id IN (SELECT value FROM json_each(?))
        """, (json.dumps(list(identities)),)).fetchall()
    return {row['internal_id']: dict(row) for row in rows}
