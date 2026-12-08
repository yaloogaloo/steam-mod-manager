"""Canonical, portable identity for custom games in the local library."""

from uuid import UUID


def canonical_uuid(value):
    try:
        parsed = UUID(value)
    except (TypeError, ValueError, AttributeError):
        return None
    return str(parsed) if parsed.int and str(parsed) == value.lower() else None


_NEW_UUID = """
    lower(hex(randomblob(4)) || '-' || hex(randomblob(2)) || '-4' ||
    substr(hex(randomblob(2)), 2) || '-' ||
    substr('89ab', (random() & 3) + 1, 1) || substr(hex(randomblob(2)), 2) ||
    '-' || hex(randomblob(6)))
"""
_INVALID = """
    NEW.app_id >= 0 OR length(NEW.cloud_game_uuid) != 36
    OR NEW.cloud_game_uuid != lower(NEW.cloud_game_uuid)
    OR substr(NEW.cloud_game_uuid, 9, 1) != '-'
    OR substr(NEW.cloud_game_uuid, 14, 1) != '-'
    OR substr(NEW.cloud_game_uuid, 19, 1) != '-'
    OR substr(NEW.cloud_game_uuid, 24, 1) != '-'
    OR length(replace(NEW.cloud_game_uuid, '-', '')) != 32
    OR replace(NEW.cloud_game_uuid, '-', '') GLOB '*[^0-9a-f]*'
    OR replace(NEW.cloud_game_uuid, '-', '') = '00000000000000000000000000000000'
"""


def migrate_cloud_game_identity(conn):
    """The caller owns the transaction. Existing identities are never regenerated."""
    columns = {row[1] for row in conn.execute("PRAGMA table_info(games)")}
    if "cloud_game_uuid" not in columns:
        conn.execute("ALTER TABLE games ADD COLUMN cloud_game_uuid TEXT")
    conn.execute("""
        CREATE UNIQUE INDEX IF NOT EXISTS idx_games_cloud_uuid
        ON games(cloud_game_uuid COLLATE NOCASE) WHERE cloud_game_uuid IS NOT NULL
    """)
    conn.execute(f"""
        UPDATE games SET cloud_game_uuid = {_NEW_UUID}
        WHERE app_id < 0 AND cloud_game_uuid IS NULL
    """)
    conn.execute(f"""
        CREATE TRIGGER IF NOT EXISTS games_cloud_uuid_validate_insert
        BEFORE INSERT ON games
        WHEN NEW.cloud_game_uuid IS NOT NULL AND ({_INVALID})
        BEGIN SELECT RAISE(ABORT, 'invalid custom game UUID'); END
    """)
    conn.execute(f"""
        CREATE TRIGGER IF NOT EXISTS games_cloud_uuid_assign
        AFTER INSERT ON games WHEN NEW.app_id < 0 AND NEW.cloud_game_uuid IS NULL
        BEGIN
            UPDATE games SET cloud_game_uuid = {_NEW_UUID} WHERE app_id = NEW.app_id;
        END
    """)
    conn.execute(f"""
        CREATE TRIGGER IF NOT EXISTS games_cloud_uuid_validate_update
        BEFORE UPDATE OF app_id, cloud_game_uuid ON games
        WHEN (OLD.cloud_game_uuid IS NOT NULL AND (
            NEW.cloud_game_uuid IS NOT OLD.cloud_game_uuid OR NEW.app_id != OLD.app_id
        )) OR (NEW.cloud_game_uuid IS NOT NULL AND ({_INVALID}))
        OR (NEW.app_id < 0 AND NEW.cloud_game_uuid IS NULL)
        BEGIN SELECT RAISE(ABORT, 'invalid or immutable custom game UUID'); END
    """)
