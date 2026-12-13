"""Whether a local archive is newer than the copy last stored in the cloud."""

from __future__ import annotations

from .assets import inventory


def content_outdated(cloud_hash, local_token) -> bool:
    """True when both fingerprints exist and the local archive is not the cloud copy."""
    cloud = str(cloud_hash or "").strip()
    local = str(local_token or "").strip()
    return bool(cloud and local and cloud != local)


def content_token(db, library, mod_id) -> str:
    """Stable size/mtime fingerprint of one Mod's current local archive."""
    with db._lock:
        row = db._conn.execute(
            "SELECT internal_id FROM mods WHERE mod_id = ?",
            (int(mod_id),),
        ).fetchone()
    if row is None:
        return ""
    uid = str(row["internal_id"] or "")
    if not uid:
        return ""
    found = inventory(db, library, selected=(uid,))
    return found[0].fingerprint if found else ""


def record_backed_up_token(resources, mod_id) -> str:
    """Store the fingerprint that the completed cloud backup actually captured."""
    token = content_token(resources.db, resources.path("mod"), mod_id)
    if not token:
        return ""
    resources.db.set_cloud_backup_tokens(
        mod_id,
        cloud_backed_up_hash=token,
        local_archive_token=token,
    )
    return token


def mark_local_content_changed(db, library, mod_id) -> str:
    """Record a new local fingerprint and leave the last cloud hash untouched.

    A later 「更新」 sees ``cloud_backed_up_hash != local_archive_token`` and
    repacks the Mod. Mods that were never backed up stay in the unbacked set.
    """
    token = content_token(db, library, mod_id)
    if not token:
        return ""
    db.set_cloud_backup_tokens(int(mod_id), local_archive_token=token)
    return token


def note_local_archive_updated(resources, app_id, workshop_id) -> str:
    """Refresh only the local fingerprint after 「获取与同步」 writes a new archive.

    The cloud fingerprint stays at the last successful backup, so the next
    cloud view can see that this Mod is outdated.
    """
    if resources is None or getattr(resources, "db", None) is None:
        return ""
    hit = resources.db.find_mod_for_registration(
        "steam", int(app_id or 0), str(workshop_id or "")
    )
    if hit is None:
        return ""
    token = content_token(resources.db, resources.path("mod"), hit.mod_id)
    if not token:
        return ""
    resources.db.set_cloud_backup_tokens(hit.mod_id, local_archive_token=token)
    return token
