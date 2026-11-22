"""Cache lifecycle reclaim: content_completion orphans + offline_view LRU gate."""

from __future__ import annotations

import os
import time
from pathlib import Path

import pytest

from services.content_completion import (
    LEASE_FILENAME,
    reclaim_orphaned_workspaces,
    _write_lease,
)
from services.offline_view_cache import (
    DEFAULT_MAX_ENTRIES,
    enforce_offline_view_lru,
    maybe_enforce_offline_view_lru,
)
from services.importers.archive import reclaim_safe_import_cache_leftovers


def test_content_completion_reclaims_aged_orphan_without_lease(tmp_path: Path):
    root = tmp_path / "content_completion"
    orphan = root / ("a" * 32)
    orphan.mkdir(parents=True)
    payload = orphan / "inputs" / "0" / "x.7z"
    payload.parent.mkdir(parents=True)
    payload.write_bytes(b"orphan-archive" * 100)
    # Age the tree past the default gate.
    old = time.time() - (3 * 60 * 60)
    os.utime(orphan, (old, old))

    live = root / ("b" * 32)
    live.mkdir(parents=True)
    (live / "keep.bin").write_bytes(b"active")
    _write_lease(live)

    result = reclaim_orphaned_workspaces(
        root, max_age_seconds=2 * 60 * 60, dead_lease_grace_seconds=0, dry_run=False
    )
    assert result["removed"] == 1
    assert not orphan.exists()
    assert live.exists()
    assert (live / LEASE_FILENAME).is_file()


def test_content_completion_keeps_live_lease_owner(tmp_path: Path):
    root = tmp_path / "content_completion"
    ws = root / ("c" * 32)
    ws.mkdir(parents=True)
    (ws / "big.bin").write_bytes(b"x" * 1000)
    _write_lease(ws)
    old = time.time() - (10 * 60 * 60)
    os.utime(ws, (old, old))

    result = reclaim_orphaned_workspaces(
        root, max_age_seconds=60, dead_lease_grace_seconds=0, dry_run=False
    )
    assert result["removed"] == 0
    assert ws.exists()


def test_content_completion_reclaims_dead_lease_after_grace(tmp_path: Path, monkeypatch):
    root = tmp_path / "content_completion"
    ws = root / ("d" * 32)
    ws.mkdir(parents=True)
    (ws / "stale.bin").write_bytes(b"stale")
    lease = ws / LEASE_FILENAME
    # Non-existent PID.
    lease.write_text("99999999\n0.0\n", encoding="utf-8")
    monkeypatch.setattr(
        "services.content_completion._pid_alive", lambda pid: False
    )

    result = reclaim_orphaned_workspaces(
        root, max_age_seconds=999999, dead_lease_grace_seconds=0, dry_run=False
    )
    assert result["removed"] == 1
    assert not ws.exists()


def test_offline_view_maybe_enforce_prunes_over_entry_cap(tmp_path: Path):
    root = tmp_path / "offline_view"
    root.mkdir()
    for i in range(5):
        d = root / f"live_{i:04d}"
        d.mkdir()
        (d / "index.html").write_text("<html></html>", encoding="utf-8")
        # Stagger mtimes so oldest are predictable.
        os.utime(d, (time.time() - (100 - i), time.time() - (100 - i)))

    skipped = maybe_enforce_offline_view_lru(root=root, max_entries=5, max_bytes=10**12)
    assert skipped.get("skipped") is True

    result = maybe_enforce_offline_view_lru(root=root, max_entries=3, max_bytes=10**12)
    assert result.get("skipped") is False
    assert result["removed"] == 2
    remaining = [p for p in root.iterdir() if p.is_dir()]
    assert len(remaining) == 3


def test_import_cache_reclaim_deletes_duplicate_rar_only(tmp_path: Path, monkeypatch):
    cache = tmp_path / "import_cache"
    cache.mkdir()
    a = cache / "uuid-a"
    b = cache / "uuid-b"
    a.mkdir()
    b.mkdir()
    payload = b"RAR" + b"z" * 200
    (a / "game.rar").write_bytes(payload)
    (b / "game.rar").write_bytes(payload)
    unique = cache / "uuid-unique"
    unique.mkdir()
    # Must exceed tiny_uuid_stub threshold (nbytes <= 16) used by classifier.
    (unique / "only.rar").write_bytes(b"unique-rar-bytes-not-tiny" * 4)
    keep = cache / "_modio_live_verify"
    keep.mkdir()
    (keep / "x.bin").write_bytes(b"keep")

    monkeypatch.setattr(
        "services.importers.archive.import_cache_root", lambda: cache
    )
    dry = reclaim_safe_import_cache_leftovers(dry_run=True)
    assert "uuid-a" in dry["names"] and "uuid-b" in dry["names"]
    assert "uuid-unique" not in dry["names"]

    result = reclaim_safe_import_cache_leftovers(dry_run=False)
    assert result["deleted"] >= 2
    assert not a.exists() and not b.exists()
    assert unique.exists()
    assert keep.exists()


def test_enforce_offline_view_lru_dry_run_does_not_delete(tmp_path: Path):
    root = tmp_path / "offline_view"
    root.mkdir()
    for i in range(4):
        d = root / f"live_{i}"
        d.mkdir()
        (d / "index.html").write_text("x", encoding="utf-8")
    result = enforce_offline_view_lru(
        root=root, max_entries=2, max_bytes=10**12, dry_run=True
    )
    assert result["candidates"] == 2
    assert len([p for p in root.iterdir() if p.is_dir()]) == 4
    assert DEFAULT_MAX_ENTRIES == 100
