"""Workshop incremental sync: unchanged items skip from the local .acf manifest."""

from __future__ import annotations

import os
import time
from pathlib import Path
from unittest.mock import MagicMock
from uuid import uuid4

from core.db_manager import get_db
from core.models import ModMetadata
from services.file_ops import INFO_DIR_NAME
from services.sync import ModSyncService, SyncOptions, classify_subscribed_workshop
from services.workshop_acf import (
    load_installed_items,
    parse_installed_items,
    parse_subscription_ids,
)

APP_ID = 3167020
COUNT = 250
STAMP = 1_700_000_000


def _acf(items: list[tuple[str, int]]) -> str:
    blocks = []
    for workshop_id, stamp in items:
        blocks.append(
            f'\t\t"{workshop_id}"\n\t\t{{\n\t\t\t"size"\t\t"128"\n'
            f'\t\t\t"timeupdated"\t\t"{stamp}"\n\t\t}}\n'
        )
    body = "".join(blocks)
    return (
        '"AppWorkshop"\n{\n'
        f'\t"appid"\t\t"{APP_ID}"\n'
        '\t"WorkshopItemsInstalled"\n\t{\n'
        f"{body}\t}}\n}}\n"
    )


def _seed(tmp_path: Path, *, changed: str | None = None) -> tuple[Path, Path, list[tuple[str, int]]]:
    workshop = tmp_path / "steamapps" / "workshop" / "content" / str(APP_ID)
    workshop.mkdir(parents=True)
    library = tmp_path / "library"
    items: list[tuple[str, int]] = []
    db = get_db()
    db._conn.execute(
        "INSERT INTO games(app_id, name, updated_at) VALUES(?, ?, ?)",
        (APP_ID, "Fast Workshop", "2026-12-10"),
    )
    for index in range(COUNT):
        workshop_id = str(8_000_000 + index)
        stamp = STAMP + (50 if workshop_id == changed else 0)
        items.append((workshop_id, stamp))
        source = workshop / workshop_id
        source.mkdir()
        (source / "payload.txt").write_text("steam", encoding="utf-8")
        managed = library / "Game" / f"Mod_{workshop_id}"
        info = managed / INFO_DIR_NAME
        info.mkdir(parents=True)
        (managed / "payload.txt").write_text("archived", encoding="utf-8")
        (info / "metadata.json").write_text(
            (
                "{\n"
                f'  "published_file_id": "{workshop_id}",\n'
                '  "title": "Subscribed Mod",\n'
                f'  "app_id": {APP_ID},\n'
                '  "game_name": "Game",\n'
                f'  "time_updated": {STAMP}\n'
                "}"
            ),
            encoding="utf-8",
        )
        db._conn.execute(
            """
            INSERT INTO mods(
                mod_id, app_id, title, platform, external_id, workspace_id,
                internal_id, updated_at, last_known_path, workshop_time_updated
            ) VALUES(?, ?, ?, 'steam', ?, ?, ?, ?, ?, ?)
            """,
            (
                index + 1,
                APP_ID,
                "Subscribed Mod",
                workshop_id,
                workshop_id,
                str(uuid4()),
                "2026-12-10",
                str(managed),
                STAMP,
            ),
        )
    db._conn.commit()
    acf = workshop.parent.parent / f"appworkshop_{APP_ID}.acf"
    acf.write_text(_acf(items), encoding="utf-8")
    return workshop, library, items


def test_acf_parser_reads_installed_time_and_size() -> None:
    parsed = parse_installed_items(_acf([("42", 99)]))
    assert parsed["42"].time_updated == 99
    assert parsed["42"].size == 128


def test_acf_parser_reads_utf16_manifest(tmp_path: Path) -> None:
    workshop = tmp_path / "workshop" / "content" / str(APP_ID)
    workshop.mkdir(parents=True)
    acf = workshop.parent.parent / f"appworkshop_{APP_ID}.acf"
    acf.write_bytes(_acf([("77", 55)]).encode("utf-16"))
    parsed = load_installed_items(workshop, APP_ID)
    assert parsed is not None
    assert parsed["77"].time_updated == 55


class _CloudClient:
    def __init__(self, times: dict[str, int], app_id: int = APP_ID) -> None:
        self.times = times
        self.app_id = app_id
        self.calls: list[tuple] = []
        self.timeout = 8

    def get_published_file_details_once(self, ids, timeout=8, localize=True):
        self.calls.append((list(ids), timeout, localize))
        return [
            ModMetadata(
                published_file_id=str(item),
                time_updated=self.times.get(str(item), STAMP),
                title="Subscribed Mod",
                app_id=self.app_id,
                game_name="Game",
            )
            for item in ids
        ]

    def refresh_details(self, *args, **kwargs):
        raise AssertionError("the timestamp batch must not use refresh_details")

    def get_details_batch(self, *args, **kwargs):
        raise AssertionError("unchanged or already-fetched mods must not request details again")

    def resolve_game_names(self, *args, **kwargs):
        return None


def _assert_detail_chunks(calls, expected_ids: list[str]) -> None:
    """Every cloud post is at most 100 ids, and together they cover the subscription once."""
    expected = [str(item) for item in expected_ids]
    assert len(calls) == (len(expected) + 99) // 100
    seen: list[str] = []
    for ids, timeout, localize in calls:
        assert 1 <= len(ids) <= 100
        assert timeout == 8 and localize is False
        seen.extend(str(item) for item in ids)
    assert sorted(seen) == sorted(expected)


def test_unchanged_workshop_sync_still_queries_cloud_once(tmp_path: Path) -> None:
    workshop, library, items = _seed(tmp_path)
    client = _CloudClient({workshop_id: stamp for workshop_id, stamp in items})
    options = SyncOptions(
        app_id=APP_ID,
        skip_existing=True,
        download_covers=False,
        recursive_scan=False,
        full_sync=True,
    )
    with ModSyncService(workshop, library, client=client, archiver=MagicMock()) as service:
        result = service.sync(options)
    _assert_detail_chunks(client.calls, [workshop_id for workshop_id, _stamp in items])
    assert len(result.skipped) == COUNT
    assert result.updated == [] and result.success == []
    assert result.failed == []


def test_changed_acf_timestamp_is_still_updated(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setattr(
        "services.metadata_backup_sync.sync_after_metadata_change",
        lambda *args, **kwargs: True,
    )
    changed = str(8_000_000 + 10)
    workshop, library, items = _seed(tmp_path, changed=changed)
    client = _CloudClient({workshop_id: stamp for workshop_id, stamp in items})
    options = SyncOptions(
        app_id=APP_ID,
        skip_existing=True,
        download_covers=False,
        recursive_scan=False,
    )
    with ModSyncService(workshop, library, client=client, archiver=MagicMock()) as service:
        result = service.sync(options)
    assert len(result.updated) == 1
    assert result.updated[0].published_file_id == changed
    assert len(result.skipped) == COUNT - 1
    managed = library / "Game" / f"Mod_{changed}" / "payload.txt"
    assert managed.read_text(encoding="utf-8") == "steam"
    _assert_detail_chunks(client.calls, [workshop_id for workshop_id, _stamp in items])


def test_legacy_rows_with_empty_timestamp_are_not_skipped(tmp_path: Path, monkeypatch) -> None:
    """NULL/0 is not a cloud baseline. The batch still runs and those rows are updates."""
    monkeypatch.setattr(
        "services.metadata_backup_sync.sync_after_metadata_change",
        lambda *args, **kwargs: True,
    )
    count = 225
    workshop = tmp_path / "SteamLibrary" / "steamapps" / "workshop" / "content" / str(APP_ID)
    workshop.mkdir(parents=True)
    library = tmp_path / "library"
    db = get_db()
    db._conn.execute(
        "INSERT INTO games(app_id, name, updated_at) VALUES(?, ?, ?)",
        (APP_ID, "Legacy Workshop", "2026-12-10"),
    )
    items: list[tuple[str, int]] = []
    for index in range(count):
        workshop_id = str(9_100_000 + index)
        items.append((workshop_id, STAMP))
        source = workshop / workshop_id
        source.mkdir()
        managed = library / "Game" / f"Mod_{workshop_id}"
        managed.mkdir(parents=True)
        (managed / "payload.txt").write_text("archived", encoding="utf-8")
        db._conn.execute(
            """
            INSERT INTO mods(
                mod_id, app_id, title, platform, external_id, workspace_id,
                internal_id, updated_at, last_known_path, workshop_time_updated
            ) VALUES(?, ?, ?, 'steam', ?, ?, ?, ?, ?, 0)
            """,
            (
                index + 1,
                APP_ID,
                "Legacy Mod",
                workshop_id,
                workshop_id,
                str(uuid4()),
                "2026-12-10",
                str(managed),
            ),
        )
    db._conn.commit()
    acf = workshop.parent.parent / f"appworkshop_{APP_ID}.acf"
    assert acf.parent.name == "workshop"
    acf.write_text(_acf(items), encoding="utf-8")
    client = _CloudClient({workshop_id: stamp for workshop_id, stamp in items})
    options = SyncOptions(app_id=APP_ID, skip_existing=True, download_covers=False, recursive_scan=False, full_sync=True)
    with ModSyncService(workshop, library, client=client, archiver=MagicMock()) as service:
        result = service.sync(options)
    _assert_detail_chunks(client.calls, [workshop_id for workshop_id, _stamp in items])
    assert result.skipped == []
    assert len(result.updated) + len(result.failed) == count


def test_timestamp_request_uses_one_batch_and_falls_back_to_acf(tmp_path: Path) -> None:
    workshop_id = "880099"
    workshop = tmp_path / "steamapps" / "workshop" / "content" / str(APP_ID)
    source = workshop / workshop_id
    source.mkdir(parents=True)
    (source / "payload.txt").write_text("steam", encoding="utf-8")
    library = tmp_path / "library"
    managed = library / "Game" / f"Mod_{workshop_id}"
    info = managed / INFO_DIR_NAME
    info.mkdir(parents=True)
    (managed / "payload.txt").write_text("archived", encoding="utf-8")
    (info / "metadata.json").write_text(
        (
            "{\n"
            f'  "published_file_id": "{workshop_id}",\n'
            '  "title": "Subscribed Mod",\n'
            f'  "app_id": {APP_ID},\n'
            '  "game_name": "Game",\n'
            f'  "time_updated": {STAMP}\n'
            "}"
        ),
        encoding="utf-8",
    )
    db = get_db()
    db._conn.execute(
        "INSERT INTO games(app_id, name, updated_at) VALUES(?, ?, ?)",
        (APP_ID, "Fallback", "2026-12-10"),
    )
    db._conn.execute(
        """
        INSERT INTO mods(
            mod_id, app_id, title, platform, external_id, workspace_id,
            internal_id, updated_at, last_known_path, workshop_time_updated
        ) VALUES(1, ?, 'Subscribed Mod', 'steam', ?, ?, ?, ?, ?, ?)
        """,
        (APP_ID, workshop_id, workshop_id, str(uuid4()), "2026-12-10", str(managed), STAMP - 10),
    )
    db._conn.commit()
    acf = workshop.parent.parent / f"appworkshop_{APP_ID}.acf"
    acf.write_text(_acf([(workshop_id, STAMP)]), encoding="utf-8")

    class OnceClient:
        def __init__(self) -> None:
            self.calls: list[tuple] = []
            self.timeout = 8

        def get_published_file_details_once(self, ids, timeout=8, localize=True):
            self.calls.append((list(ids), timeout, localize))
            return [ModMetadata(published_file_id=workshop_id, fetch_error="timed out")]

        def refresh_details(self, *args, **kwargs):
            raise AssertionError("timestamp check must not use the retrying refresh")

        def get_details_batch(self, *args, **kwargs):
            raise AssertionError("timed-out timestamp check must not fetch full details")

        def resolve_game_names(self, *args, **kwargs):
            return None

    client = OnceClient()
    with ModSyncService(workshop, library, client=client, archiver=MagicMock()) as service:
        result = service.sync(SyncOptions(app_id=APP_ID, skip_existing=True, download_covers=False, recursive_scan=False))
    assert client.calls == [([workshop_id], 8, False)]
    assert result.skipped == []
    assert result.failed
    assert "timed out" in result.failed[0][1]


def test_missing_timestamp_columns_and_extra_folder_still_skip(tmp_path: Path) -> None:
    """Production libraries opened without the new columns, plus a folder absent from the manifest."""
    workshop = tmp_path / "steamapps" / "workshop" / "content" / str(APP_ID)
    library = tmp_path / "library"
    db = get_db()
    db._conn.execute("ALTER TABLE mods DROP COLUMN workshop_time_updated")
    db._conn.execute("ALTER TABLE mods DROP COLUMN workshop_source_mtime")
    db._conn.execute(
        "INSERT INTO games(app_id, name, updated_at) VALUES(?, ?, ?)",
        (APP_ID, "Legacy Columns", "2026-12-10"),
    )
    listed = [("9200001", STAMP), ("9200002", STAMP)]
    extra = "9200003"
    for workshop_id, _stamp in [*listed, (extra, 0)]:
        source = workshop / workshop_id
        source.mkdir(parents=True)
        managed = library / "Game" / f"Mod_{workshop_id}"
        managed.mkdir(parents=True)
        (managed / "payload.txt").write_text("archived", encoding="utf-8")
        db._conn.execute(
            """
            INSERT INTO mods(
                mod_id, app_id, title, platform, external_id, workspace_id,
                internal_id, updated_at, last_known_path
            ) VALUES(?, ?, 'Legacy Mod', 'steam', ?, ?, ?, ?, ?)
            """,
            (
                int(workshop_id),
                APP_ID,
                workshop_id,
                workshop_id,
                str(uuid4()),
                "2026-12-10",
                str(managed),
            ),
        )
    db._conn.commit()
    acf = workshop.parent.parent / f"appworkshop_{APP_ID}.acf"
    acf.write_text(_acf(listed), encoding="utf-8")
    client = _CloudClient({workshop_id: STAMP for workshop_id, _stamp in [*listed, (extra, 0)]})
    with ModSyncService(workshop, library, client=client, archiver=MagicMock()) as service:
        result = service.sync(SyncOptions(
            app_id=APP_ID, skip_existing=True, download_covers=False,
            recursive_scan=False, full_sync=True,
        ))
    _assert_detail_chunks(client.calls, [workshop_id for workshop_id, _stamp in [*listed, (extra, 0)]])
    assert result.skipped == []


def test_five_hundred_fifty_ids_are_posted_in_chunks_of_100(tmp_path: Path) -> None:
    count = 550
    ids = [str(7_000_000 + index) for index in range(count)]
    client = _CloudClient({workshop_id: STAMP + index for index, workshop_id in enumerate(ids)})
    workshop = tmp_path / "content"
    workshop.mkdir()
    with ModSyncService(workshop, tmp_path / "library", client=client, archiver=MagicMock()) as service:
        merged = service._cloud_time_batch(ids)
    assert len(client.calls) == 6
    posted = {tuple(str(item) for item in batch) for batch, timeout, localize in client.calls}
    assert posted == {tuple(ids[start:start + 100]) for start in range(0, count, 100)}
    for batch, timeout, localize in client.calls:
        assert len(batch) <= 100
        assert timeout == 8 and localize is False
    assert [meta.published_file_id for meta in merged] == ids
    assert [meta.time_updated for meta in merged] == [STAMP + index for index in range(count)]


def test_pack_update_is_detected_when_folder_mtime_is_unchanged(tmp_path: Path, monkeypatch) -> None:
    """Archive pack from 2026-11-11 must be replaced when the Workshop .pack is newer, even if the folder time is not."""
    monkeypatch.setattr(
        "services.metadata_backup_sync.sync_after_metadata_change",
        lambda *args, **kwargs: True,
    )
    count = 567
    updated_id = "3814465106"
    old_stamp = int(time.mktime((2026, 11, 11, 17, 1, 0, 0, 0, -1)))
    new_stamp = int(time.mktime((2026, 12, 9, 3, 29, 0, 0, 0, -1)))
    folder_stamp = new_stamp
    workshop = tmp_path / "steamapps" / "workshop" / "content" / str(APP_ID)
    workshop.mkdir(parents=True)
    library = tmp_path / "library"
    items: list[tuple[str, int]] = []
    db = get_db()
    db._conn.execute(
        "INSERT INTO games(app_id, name, updated_at) VALUES(?, ?, ?)",
        (APP_ID, "Total War", "2026-12-10"),
    )
    for index in range(count):
        workshop_id = updated_id if index == 0 else str(8_100_000 + index)
        items.append((workshop_id, STAMP))
        source = workshop / workshop_id
        managed = library / "Game" / f"Mod_{workshop_id}"
        source.mkdir()
        (managed / INFO_DIR_NAME).mkdir(parents=True)
        changed = workshop_id == updated_id
        source_pack = source / ("druw_adjustable_army_cap.pack" if changed else "mod.pack")
        archive_pack = managed / source_pack.name
        source_pack.write_bytes(b"s" * (489 * 1024 if changed else 128))
        archive_pack.write_bytes(b"a" * (474 * 1024 if changed else 128))
        os.utime(source_pack, (new_stamp if changed else old_stamp, new_stamp if changed else old_stamp))
        os.utime(archive_pack, (old_stamp, old_stamp))
        os.utime(source, (folder_stamp, folder_stamp))
        os.utime(managed, (folder_stamp, folder_stamp))
        (managed / INFO_DIR_NAME / "metadata.json").write_text(
            (
                "{\n"
                f'  "published_file_id": "{workshop_id}",\n'
                '  "title": "Subscribed Mod",\n'
                f'  "app_id": {APP_ID},\n'
                '  "game_name": "Game",\n'
                f'  "time_updated": {STAMP}\n'
                "}"
            ),
            encoding="utf-8",
        )
        db._conn.execute(
            """
            INSERT INTO mods(
                mod_id, app_id, title, platform, external_id, workspace_id,
                internal_id, updated_at, last_known_path, workshop_time_updated
            ) VALUES(?, ?, ?, 'steam', ?, ?, ?, ?, ?, ?)
            """,
            (
                index + 1, APP_ID, "Adjustable Army Size" if changed else "Subscribed Mod",
                workshop_id, workshop_id, str(uuid4()), "2026-12-10", str(managed), STAMP,
            ),
        )
    db._conn.commit()
    (workshop.parent.parent / f"appworkshop_{APP_ID}.acf").write_text(_acf(items), encoding="utf-8")
    client = _CloudClient({workshop_id: STAMP for workshop_id, _stamp in items})
    started = time.perf_counter()
    with ModSyncService(workshop, library, client=client, archiver=MagicMock()) as service:
        result = service.sync(SyncOptions(
            app_id=APP_ID, skip_existing=True, download_covers=False,
            recursive_scan=False, full_sync=True,
        ))
    elapsed = time.perf_counter() - started
    assert elapsed < 2.0
    assert [meta.published_file_id for meta in result.updated] == [updated_id]
    assert result.fast_skip_count == count - 1
    assert len(result.skipped) == count - 1
    replaced = library / "Game" / f"Mod_{updated_id}" / "druw_adjustable_army_cap.pack"
    assert replaced.stat().st_size == 489 * 1024
    assert replaced.read_bytes()[:1] == b"s"
    _assert_detail_chunks(client.calls, [workshop_id for workshop_id, _stamp in items])


def _darkest_acf(installed: list[tuple[str, int]], pending: list[str]) -> str:
    """Installed blocks are flat. Pending subscriptions nest a manifest, which the old item regex cannot see."""
    installed_body = "".join(
        f'\t\t"{workshop_id}"\n\t\t{{\n\t\t\t"size"\t\t"128"\n'
        f'\t\t\t"timeupdated"\t\t"{stamp}"\n\t\t}}\n'
        for workshop_id, stamp in installed
    )
    detail_ids = [workshop_id for workshop_id, _stamp in installed] + list(pending)
    detail_body = "".join(
        f'\t\t"{workshop_id}"\n\t\t{{\n'
        '\t\t\t"manifest"\n\t\t\t{\n\t\t\t\t"gid"\t\t"0"\n\t\t\t}\n'
        '\t\t\t"timeupdated"\t\t"0"\n\t\t\t"timetouched"\t\t"0"\n\t\t}\n'
        for workshop_id in detail_ids
    )
    return (
        '"AppWorkshop"\n{\n'
        '\t"appid"\t\t"262060"\n'
        '\t"WorkshopItemsInstalled"\n\t{\n'
        f"{installed_body}\t}}\n"
        '\t"WorkshopItemDetails"\n\t{\n'
        f"{detail_body}\t}}\n}}\n"
    )


def test_unregistered_darkest_dungeon_subscriptions_are_not_pruned(tmp_path: Path) -> None:
    """Five subscribed ids absent from mods: three on disk register, two wait for Steam.

    The two waiting ids exist only inside nested WorkshopItemDetails. Their
    folders are missing, and the three downloaded folders are older than the
    recorded watermark so a timestamp prune would skip them.
    """
    app_id = 262060
    registered = ["262060001", "262060002"]
    downloaded = ["262060101", "262060102", "262060103"]
    pending = ["262060201", "262060202"]
    old_stamp = 1_600_000_000
    workshop = tmp_path / "steamapps" / "workshop" / "content" / str(app_id)
    workshop.mkdir(parents=True)
    library = tmp_path / "library"
    db = get_db()
    db._conn.execute(
        "INSERT INTO games(app_id, name, updated_at) VALUES(?, ?, ?)",
        (app_id, "Darkest Dungeon", "2026-12-12"),
    )
    installed = [(workshop_id, STAMP) for workshop_id in registered]
    installed.append((downloaded[0], 0))
    installed.extend((workshop_id, STAMP) for workshop_id in downloaded[1:])
    for workshop_id in registered:
        source = workshop / workshop_id
        managed = library / "Darkest" / f"Mod_{workshop_id}"
        source.mkdir()
        (source / "payload.txt").write_text("steam", encoding="utf-8")
        (managed / INFO_DIR_NAME).mkdir(parents=True)
        (managed / "payload.txt").write_text("archived", encoding="utf-8")
        (managed / INFO_DIR_NAME / "metadata.json").write_text(
            (
                "{\n"
                f'  "published_file_id": "{workshop_id}",\n'
                '  "title": "Registered",\n'
                f'  "app_id": {app_id},\n'
                '  "game_name": "Darkest Dungeon",\n'
                f'  "time_updated": {STAMP}\n'
                "}"
            ),
            encoding="utf-8",
        )
        db._conn.execute(
            """
            INSERT INTO mods(
                mod_id, app_id, title, platform, external_id, workspace_id,
                internal_id, updated_at, last_known_path, workshop_time_updated
            ) VALUES(?, ?, 'Registered', 'steam', ?, ?, ?, ?, ?, ?)
            """,
            (
                int(workshop_id), app_id, workshop_id, workshop_id,
                str(uuid4()), "2026-12-12", str(managed), STAMP,
            ),
        )
    for workshop_id in downloaded:
        source = workshop / workshop_id
        source.mkdir()
        (source / "payload.txt").write_text(f"new {workshop_id}", encoding="utf-8")
        os.utime(source, (old_stamp, old_stamp))
        os.utime(source / "payload.txt", (old_stamp, old_stamp))
    db._conn.commit()
    acf_text = _darkest_acf(installed, pending)
    assert set(pending).isdisjoint(parse_installed_items(acf_text))
    assert set(pending).issubset(parse_subscription_ids(acf_text))
    assert downloaded[0] in parse_subscription_ids(acf_text)
    (workshop.parent.parent / f"appworkshop_{app_id}.acf").write_text(acf_text, encoding="utf-8")
    times = {workshop_id: STAMP for workshop_id in [*registered, *downloaded]}
    client = _CloudClient(times, app_id=app_id)
    with ModSyncService(workshop, library, client=client, archiver=MagicMock()) as service:
        result = service.sync(SyncOptions(
            app_id=app_id, skip_existing=True, download_covers=False,
            recursive_scan=False, full_sync=True,
        ))
    added = sorted(meta.published_file_id for meta in result.success)
    assert added == sorted(downloaded)
    assert result.fast_skip_count == len(registered)
    posted = {str(item) for batch, _timeout, _localize in client.calls for item in batch}
    assert set(pending).isdisjoint(posted)
    stored = {
        str(row[0])
        for row in db._conn.execute(
            "SELECT external_id FROM mods WHERE app_id=?",
            (app_id,),
        )
    }
    assert set(downloaded).issubset(stored)
    assert set(pending).isdisjoint(stored)
    checkpoint = db.workshop_sync_checkpoint(app_id)
    assert checkpoint is not None
    changes = checkpoint["changes"]
    added_rows = {str(row.get("workshop_id")) for row in changes if row.get("action_type") == "ADDED"}
    waiting_rows = [row for row in changes if row.get("action_type") == "WAITING"]
    assert added_rows == set(downloaded)
    assert sorted(str(row.get("workshop_id")) for row in waiting_rows) == sorted(pending)
    assert {row.get("message") for row in waiting_rows} == {"等待 Steam 下载完成"}
    assert service.queue_stats["subscribed"] == len(registered) + len(downloaded) + len(pending)


def test_classify_null_and_cloud_rules() -> None:
    assert classify_subscribed_workshop(
        cloud_updated=20, recorded_updated=None, acf_updated=20,
        archive_exists=True, source_changed=False, has_record=True,
    ) == "update"
    assert classify_subscribed_workshop(
        cloud_updated=20, recorded_updated=0, acf_updated=20,
        archive_exists=True, source_changed=False, has_record=True,
    ) == "update"
    assert classify_subscribed_workshop(
        cloud_updated=30, recorded_updated=20, acf_updated=20,
        archive_exists=True, source_changed=False, has_record=True,
    ) == "update"
    assert classify_subscribed_workshop(
        cloud_updated=30, recorded_updated=30, acf_updated=20,
        archive_exists=True, source_changed=False, has_record=True,
    ) == "update"
    assert classify_subscribed_workshop(
        cloud_updated=30, recorded_updated=30, acf_updated=30,
        archive_exists=True, source_changed=True, has_record=True,
    ) == "update"
    assert classify_subscribed_workshop(
        cloud_updated=30, recorded_updated=30, acf_updated=30,
        archive_exists=True, source_changed=False, has_record=True,
    ) == "skip"
    assert classify_subscribed_workshop(
        cloud_updated=None, recorded_updated=30, acf_updated=30,
        archive_exists=True, source_changed=False, has_record=True,
    ) == "unconfirmed"
