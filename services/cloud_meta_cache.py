"""Wipeable copies of the Drive catalog and the remote blob-name index.

Deleting ``cache/cloud_meta`` only forces the next sync to download the
catalog and list blob folders again. Covers and snapshots stay in ``data/``
and in ``SMM_Metadata_Vault``.
"""

from __future__ import annotations

import json
import threading
import time
from pathlib import Path

BLOB_KINDS = ("covers", "snapshots", "game_covers")
BLOB_INDEX_TTL_SECONDS = 6 * 60 * 60
_FINGERPRINT = "catalog_fingerprint.json"
_CATALOG = "catalog_manifest.json.zst"
_INDEX = "remote_blob_index.json"
_LOCK = threading.Lock()


class CloudMetaCache:
    def __init__(self, root: Path) -> None:
        self.root = Path(root)

    def read_catalog(self, fingerprint: dict) -> bytes | None:
        if not _fingerprint_usable(fingerprint):
            return None
        with _LOCK:
            stored = _read_json(self.root / _FINGERPRINT)
            blob = self.root / _CATALOG
            if not stored or not blob.is_file() or blob.stat().st_size <= 0:
                return None
            if not _same_fingerprint(stored, fingerprint):
                return None
            try:
                return blob.read_bytes()
            except OSError:
                return None

    def write_catalog(self, fingerprint: dict, payload: bytes) -> None:
        if not _fingerprint_usable(fingerprint) or not payload:
            return
        with _LOCK:
            self.root.mkdir(parents=True, exist_ok=True)
            _replace_bytes(self.root / _CATALOG, payload)
            _replace_json(self.root / _FINGERPRINT, {
                "file_id": str(fingerprint.get("file_id") or ""),
                "md5Checksum": str(fingerprint.get("md5Checksum") or "").lower(),
                "modifiedTime": str(fingerprint.get("modifiedTime") or ""),
            })

    def read_blob_index(self, *, now: float | None = None) -> dict[str, dict[str, str]] | None:
        with _LOCK:
            stored = _read_json(self.root / _INDEX)
        if not isinstance(stored, dict):
            return None
        fetched = float(stored.get("fetched_at") or 0)
        ttl = float(stored.get("ttl_seconds") or BLOB_INDEX_TTL_SECONDS)
        clock = time.time() if now is None else float(now)
        if fetched <= 0 or clock - fetched > ttl:
            return None
        return _kind_maps(stored)

    def write_blob_index(self, kinds: dict[str, dict[str, str]], *, now: float | None = None) -> None:
        body = {
            "fetched_at": time.time() if now is None else float(now),
            "ttl_seconds": BLOB_INDEX_TTL_SECONDS,
        }
        body.update(_kind_maps(kinds))
        with _LOCK:
            self.root.mkdir(parents=True, exist_ok=True)
            _replace_json(self.root / _INDEX, body)

    def append_blob(self, kind: str, digest: str, file_id: str) -> None:
        """Add one hash without resetting the index TTL or listing Drive."""
        token = str(digest or "").strip().lower()
        folder = str(kind or "").strip()
        if folder not in BLOB_KINDS or not token:
            return
        with _LOCK:
            stored = _read_json(self.root / _INDEX)
            if not isinstance(stored, dict) or not stored.get("fetched_at"):
                return
            maps = _kind_maps(stored)
            maps[folder][token] = str(file_id or token)
            stored.update(maps)
            self.root.mkdir(parents=True, exist_ok=True)
            _replace_json(self.root / _INDEX, stored)


def catalog_fingerprint(row: dict | None) -> dict:
    source = row or {}
    return {
        "file_id": str(source.get("id") or source.get("file_id") or ""),
        "md5Checksum": str(source.get("md5Checksum") or "").lower(),
        "modifiedTime": str(source.get("modifiedTime") or ""),
    }


def _fingerprint_usable(fingerprint: dict) -> bool:
    return bool(fingerprint.get("file_id") and (fingerprint.get("md5Checksum") or fingerprint.get("modifiedTime")))


def _same_fingerprint(stored: dict, remote: dict) -> bool:
    return all(
        str(stored.get(key) or "") == str(remote.get(key) or "")
        for key in ("file_id", "md5Checksum", "modifiedTime")
    )


def _kind_maps(source: dict) -> dict[str, dict[str, str]]:
    found: dict[str, dict[str, str]] = {}
    for kind in BLOB_KINDS:
        raw = source.get(kind) if isinstance(source, dict) else None
        mapping: dict[str, str] = {}
        if isinstance(raw, dict):
            for digest, file_id in raw.items():
                token = str(digest or "").strip().lower()
                if token:
                    mapping[token] = str(file_id or token)
        found[kind] = mapping
    return found


def _read_json(path: Path) -> dict | None:
    try:
        if not path.is_file():
            return None
        loaded = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return loaded if isinstance(loaded, dict) else None


def _replace_json(path: Path, payload: dict) -> None:
    _replace_bytes(path, json.dumps(payload, ensure_ascii=False, sort_keys=True).encode("utf-8"))


def _replace_bytes(path: Path, payload: bytes) -> None:
    temporary = path.with_suffix(path.suffix + ".part")
    temporary.write_bytes(payload)
    temporary.replace(path)
