"""Local index for the published current asset, plus recoverable publication intent."""

import json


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
