"""Acquisition state stays on the selected AppID, including header cache."""
import time
from pathlib import Path

from core.models import ModMetadata
from frontend.web_bridge import scope_acquisition_state, workshop_surface
from services.game_header import _default_fetch, download_header, ensure_header_async
from services.sync import (
    ModSyncService,
    SyncOptions,
    classify_local_subscription,
    classify_subscribed_workshop,
    format_size_kb,
    resume_pending_ids,
)


def test_other_game_sync_does_not_enter_the_current_panel():
    jobs = [
        {"id": "ck3", "game": "1158310", "state": "running", "action": "workshop-sync"},
        {"id": "slay-done", "game": "646570", "state": "success", "action": "workshop-sync"},
    ]
    services = {
        "1158310": {
            "stats": {"subscribed": 287, "due": 242, "skipped": 0, "queue": "同步中"},
            "items": [{"id": "1", "name": "CK3 mod"}],
            "game_name": "十字军之王Ⅲ",
            "paused": False,
        }
    }
    stardew = scope_acquisition_state("413150", jobs, services)
    assert stardew["tasks"] == []
    assert stardew["live"] is None
    assert stardew["background"] == [{
        "game": "1158310",
        "game_name": "十字军之王Ⅲ",
        "done": 45,
        "total": 287,
        "paused": False,
    }]
    ck3 = scope_acquisition_state("1158310", jobs, services)
    assert [job["id"] for job in ck3["tasks"]] == ["ck3"]
    assert ck3["live"]["items"][0]["name"] == "CK3 mod"
    assert ck3["background"] == []


def test_game_without_workshop_switches_the_primary_action():
    idle = workshop_surface("")
    assert idle["workshop_enabled"] is False
    assert idle["primary_action"] == "local-add"
    assert "未启用 Steam 创意工坊" in idle["notice"]
    assert "Nexus" in idle["notice"]
    ready = workshop_surface(r"D:\Steam\steamapps\workshop\content\1158310")
    assert ready["workshop_enabled"] is True
    assert ready["primary_action"] == "sync"
    assert ready["notice"] == ""
    page = Path("frontend/web/index.html").read_text(encoding="utf-8")
    script = Path("frontend/web/acquisition.js").read_text(encoding="utf-8")
    assert 'id="acq-local-primary"' in page
    assert 'id="acq-local-batch"' in page
    assert 'id="acq-local-link"' in page
    assert 'id="acq-workshop-note"' in page
    assert "dataset.workshop" in script
    assert "currentAcquisition" in script


def test_header_falls_through_to_the_second_cdn_then_hits_cache(tmp_path, monkeypatch):
    monkeypatch.setattr("core.paths.headers_cache_dir", lambda: tmp_path)
    jpeg = b"\xff\xd8" + b"\x00" * 40
    calls = []

    def fetch(url):
        calls.append(url)
        if "akamai" in url:
            raise OSError("cdn down")
        return jpeg

    saved = download_header(413150, fetch)
    assert saved == tmp_path / "413150.jpg"
    assert saved.read_bytes() == jpeg
    assert calls[0] == (
        "https://shared.akamai.steamstatic.com/store_item_assets/steam/apps/413150/header.jpg"
    )
    assert calls[1] == "https://cdn.cloudflare.steamstatic.com/steam/apps/413150/header.jpg"
    calls.clear()
    assert download_header(413150, fetch) == saved
    assert calls == []


def test_hashed_store_header_is_saved_when_legacy_paths_miss(tmp_path, monkeypatch):
    monkeypatch.setattr("core.paths.headers_cache_dir", lambda: tmp_path)
    jpeg = b"\xff\xd8" + b"\x11" * 48
    hashed = "https://shared.akamai.steamstatic.com/store_item_assets/steam/apps/4348910/hash/header.jpg"

    def fetch(url):
        if "appdetails" in url:
            return (
                b'{"4348910":{"success":true,"data":{"header_image":"'
                + hashed.encode()
                + b'?t=1"}}}'
            )
        if url == hashed:
            return jpeg
        return b"not-an-image"

    saved = download_header(4348910, fetch)
    assert saved == tmp_path / "4348910.jpg"
    assert saved.read_bytes() == jpeg


def test_round_changes_record_added_and_updated_only(tmp_path):
    service = ModSyncService.__new__(ModSyncService)
    service.queue_items = [
        {"id": "11", "name": "新模组", "state": "success", "preview_url": "https://cdn.example/a.jpg",
         "cover": "", "bytes": 2048, "finished_at": "2026-12-11 13:40:00", "internal_id": "ent-11"},
        {"id": "22", "name": "旧模组", "state": "updated", "preview_url": "",
         "cover": ".info/cover.jpg", "bytes": 4096, "finished_at": "2026-12-11 13:41:00", "internal_id": ""},
        {"id": "33", "name": "未变化", "state": "queued", "bytes": 10},
    ]
    rows = service._change_records()
    assert [row["action_type"] for row in rows] == ["ADDED", "UPDATED"]
    assert rows[0]["workshop_id"] == "11"
    assert rows[0]["title"] == "新模组"
    assert rows[0]["cover_url"] == "https://cdn.example/a.jpg"
    assert rows[0]["size_bytes"] == 2048
    assert rows[1]["cover_path"] == ".info/cover.jpg"
    assert "未变化" not in {row["title"] for row in rows}

    from core.db_manager import DatabaseManager
    database = DatabaseManager(tmp_path / "sync.db")
    try:
        database.save_workshop_sync_checkpoint(
            413150, state="done", total=3, skipped=1, pending=[], done=["11", "22"],
            message="共扫描 3 项 · 快速跳过 1 项未变化 · 新增/更新 2 项 · 耗时 1.20s",
            changes=rows,
        )
        stored = database.workshop_sync_checkpoint(413150)
        assert stored["changes"][0]["action_type"] == "ADDED"
        assert stored["changes"][1]["action_type"] == "UPDATED"
        database.save_workshop_sync_checkpoint(
            413150, state="interrupted", total=3, skipped=1, pending=["22"], done=["11"],
            message="已暂停",
        )
        kept = database.workshop_sync_checkpoint(413150)
        assert len(kept["changes"]) == 2
    finally:
        database._conn.close()

    page = Path("frontend/web/index.html").read_text(encoding="utf-8")
    script = Path("frontend/web/acquisition.js").read_text(encoding="utf-8")
    css = Path("frontend/web/style.css").read_text(encoding="utf-8")
    assert 'data-acq-filter="changes"' in page
    assert "本轮变更明细" in script
    assert "全量已是最新，本轮快速跳过" in script
    assert ".smm-tab:focus" in css
    assert 'data-focus-source="pointer"' in css


def test_header_request_sends_a_browser_user_agent(monkeypatch):
    seen = {}

    class _Body:
        def read(self, _limit):
            return b"\xff\xd8" + b"\x00" * 64

        def __enter__(self):
            return self

        def __exit__(self, *_args):
            return False

    def urlopen(request, timeout=0):
        seen["ua"] = request.get_header("User-agent")
        seen["timeout"] = timeout
        return _Body()

    monkeypatch.setattr("urllib.request.urlopen", urlopen)
    payload = _default_fetch("https://cdn.cloudflare.steamstatic.com/steam/apps/4348910/header.jpg")
    assert payload.startswith(b"\xff\xd8")
    assert "Mozilla/5.0" in seen["ua"]
    assert seen["timeout"] == 8


def test_saved_header_notifies_the_page_immediately(tmp_path, monkeypatch):
    monkeypatch.setattr("core.paths.headers_cache_dir", lambda: tmp_path)
    jpeg = b"\xff\xd8" + b"\x00" * 40
    noticed = []
    ensure_header_async(
        4348910,
        fetch=lambda _url: jpeg,
        on_ready=lambda app_id, path: noticed.append((app_id, Path(path).name)),
    )
    deadline = time.time() + 2
    while time.time() < deadline and not noticed:
        time.sleep(0.02)
    assert noticed == [(4348910, "4348910.jpg")]


def test_queue_card_uses_cloud_title_preview_and_phase_percent(tmp_path):
    service = ModSyncService.__new__(ModSyncService)
    service._acf_baselines = {"9": {"title": "旧标题", "cover": ".info/cover.jpg"}}
    service._cloud_details = {
        "9": ModMetadata(
            published_file_id="9",
            title="真实名称",
            preview_url="https://example.test/preview.jpg",
        )
    }

    class Item:
        published_file_id = "9"
        path = str(tmp_path / "missing")

    row = service._queue_display(Item())
    assert row["name"] == "真实名称"
    assert row["preview_url"] == "https://example.test/preview.jpg"
    assert row["cover"] == ".info/cover.jpg"
    assert row["state"] == "queued"
    assert row["percent"] == 0
    assert row["message"] == "等待队列中"
    service.queue_items = [row]
    service._mark_queue_item("9", "running", "归档写入中")
    assert service.queue_items[0]["state"] == "writing"
    assert 10 <= service.queue_items[0]["percent"] <= 99
    assert "归档写入中" in service.queue_items[0]["message"]


def test_only_the_active_copy_is_writing_and_blank_titles_fall_back(tmp_path):
    """Three queued rows: the one being copied is writing; a finished row leaves the queue."""
    from services.file_ops import ModFileManager

    service = ModSyncService.__new__(ModSyncService)
    service._acf_baselines = {}
    service._cloud_details = {}
    service._force_overwrite_ids = {"1"}
    service.queue_stats = {"subscribed": 3, "skipped": 0, "due": 3, "done": 0, "queue": "同步中"}
    service.completed_items = []

    named = tmp_path / "DangpuPlus"
    named.mkdir()
    (named / "mod.json").write_text('{"name":"Manifest Name"}', encoding="utf-8")

    class Blank:
        published_file_id = "55"
        path = str(named)

    service._cloud_details = {"55": ModMetadata(published_file_id="55", title="\u200b")}
    from_manifest = service._queue_display(Blank())
    assert from_manifest["name"] == "Manifest Name"
    (named / "mod.json").unlink()
    from_folder = service._queue_display(Blank())
    assert from_folder["name"] == "DangpuPlus"
    numeric = tmp_path / "55"
    numeric.mkdir()

    class Numeric:
        published_file_id = "55"
        path = str(numeric)

    assert service._queue_display(Numeric())["name"] == "Workshop 55"

    service.queue_items = [
        {"id": "1", "name": "甲", "title": "甲", "state": "queued", "message": "等待队列中", "bytes": 1000, "percent": 0, "preview_url": "", "cover": "", "internal_id": "ent-1"},
        from_folder,
        {"id": "3", "name": "丙", "title": "丙", "state": "queued", "message": "等待队列中", "bytes": 10, "percent": 0, "preview_url": "", "cover": "", "internal_id": ""},
    ]
    assert service.queue_items[1]["name"] == "DangpuPlus"
    service._note_write_progress("1", 680, 1000)
    writing, waiting_a, waiting_b = service.queue_items
    assert writing["id"] == "1" and writing["state"] == "writing"
    assert 10 <= writing["percent"] <= 99
    assert "归档写入中" in writing["message"] and "%" in writing["message"]
    assert waiting_a["state"] == "queued" and waiting_a["percent"] == 0
    assert waiting_a["message"] == "等待队列中"
    assert waiting_b["state"] == "queued" and waiting_b["percent"] == 0

    service._complete_queue_item("1", "UPDATED")
    assert [row["id"] for row in service.queue_items] == ["55", "3"]
    assert all(row["state"] == "queued" for row in service.queue_items)
    done = service.completed_items[0]
    assert done["workshop_id"] == "1"
    assert done["action_type"] == "UPDATED"
    assert done["title"] == "甲"
    assert done["finished_at"]
    assert done["size_bytes"] == 1000
    assert service.queue_stats["due"] == 2
    assert service.queue_stats["done"] == 1

    view = scope_acquisition_state("4348910", [], {
        "4348910": {
            "stats": service.queue_stats,
            "items": service.queue_items,
            "completed_items": service.completed_items,
            "paused": False,
        },
    })
    assert [row["id"] for row in view["live"]["items"]] == ["55", "3"]
    assert view["live"]["completed_items"][0]["action_type"] == "UPDATED"

    source = tmp_path / "payload"
    source.mkdir()
    (source / "a.bin").write_bytes(b"x" * 2048)
    (source / "b.bin").write_bytes(b"y" * 2048)
    seen = []
    ModFileManager(tmp_path / "lib").copy_mod(
        ModMetadata(published_file_id="1", title="甲", source_path=str(source)),
        on_bytes=lambda copied, total: seen.append((copied, total)),
    )
    assert len(seen) >= 2
    assert seen[0][0] < seen[-1][0]
    assert seen[-1] == (4096, 4096)

    script = Path("frontend/web/acquisition.js").read_text(encoding="utf-8")
    assert "},400);" in script
    assert "最近完成:" not in script
    assert "库内已注册" in script
    assert "从本地 Workshop 同步内容" in script
    assert "function queueTitle" in script


def test_finished_mod_commits_before_interrupt_and_resume_skips_it(tmp_path):
    """The first finished mod is durable before the round is paused. The other two stay unfinished."""
    from uuid import uuid4

    from core.db_manager import DatabaseManager

    app_id = 4348910
    database = DatabaseManager(tmp_path / "atomic.db")
    database._conn.execute(
        "INSERT INTO games(app_id, name, updated_at) VALUES(?, ?, ?)",
        (app_id, "深空当铺", "2026-12-11"),
    )
    ids = ["101", "102", "103"]
    for index, wid in enumerate(ids, start=1):
        database._conn.execute(
            """
            INSERT INTO mods(
                mod_id, app_id, title, platform, external_id, workspace_id,
                internal_id, updated_at, last_known_path, deploy_status,
                workshop_time_updated, workshop_source_mtime, sync_status
            ) VALUES(?, ?, ?, 'steam', ?, ?, ?, ?, ?, 'deployed', ?, ?, '')
            """,
            (
                index, app_id, f"Mod {wid}", wid, wid, str(uuid4()), "2026-12-11",
                str(tmp_path / wid), 100, 10,
            ),
        )
    database._conn.commit()

    service = ModSyncService.__new__(ModSyncService)
    service.resources = type("Resources", (), {"db": database})()
    service._active_app_id = app_id
    service._active_options = SyncOptions(app_id=app_id)
    service.queue_stats = {"subscribed": 3, "skipped": 0, "due": 3, "done": 0, "queue": "同步中"}
    service.completed_items = []
    service.queue_items = [
        {
            "id": wid, "name": f"Mod {wid}", "title": f"Mod {wid}", "state": "queued",
            "message": "等待队列中", "bytes": 100, "percent": 0, "preview_url": "",
            "cover": "", "internal_id": "",
        }
        for wid in ids
    ]
    service._write_checkpoint(service._active_options, "running")
    before = {
        row["external_id"]: (row["sync_status"], int(row["workshop_time_updated"]), row["deploy_status"])
        for row in database._conn.execute(
            "SELECT external_id, sync_status, workshop_time_updated, deploy_status FROM mods"
        )
    }
    assert before == {wid: ("", 100, "deployed") for wid in ids}

    service._complete_queue_item(
        "101", "UPDATED", time_updated=200, source_mtime=80, managed_path=str(tmp_path / "101"),
    )
    service._write_checkpoint(service._active_options, "interrupted")

    rows = {
        row["external_id"]: row
        for row in database._conn.execute(
            """
            SELECT external_id, sync_status, workshop_time_updated,
                   workshop_source_mtime, deploy_status
            FROM mods
            """
        )
    }
    assert rows["101"]["sync_status"] == "synced"
    assert int(rows["101"]["workshop_time_updated"]) == 200
    assert int(rows["101"]["workshop_source_mtime"]) == 80
    assert rows["101"]["deploy_status"] == "deployed"
    for wid in ("102", "103"):
        assert rows[wid]["sync_status"] == ""
        assert int(rows[wid]["workshop_time_updated"]) == 100
        assert int(rows[wid]["workshop_source_mtime"]) == 10
        assert rows[wid]["deploy_status"] == "deployed"

    checkpoint = database.workshop_sync_checkpoint(app_id)
    assert checkpoint["state"] == "interrupted"
    assert "101" in checkpoint["done"]
    assert resume_pending_ids(checkpoint) == ["102", "103"]
    assert classify_subscribed_workshop(
        cloud_updated=200, recorded_updated=200, acf_updated=200,
        archive_exists=True, source_changed=False, has_record=True,
    ) == "skip"
    assert classify_subscribed_workshop(
        cloud_updated=200, recorded_updated=100, acf_updated=100,
        archive_exists=True, source_changed=False, has_record=True,
    ) == "update"
    listed = {
        row["external_id"]: row["sync_status"]
        for row in database.list_mod_list_items(game_id=app_id)
    }
    assert listed == {"101": "synced", "102": "", "103": ""}
    page = Path("frontend/web/app.js").read_text(encoding="utf-8")
    assert "a.sync_status==='pending'" in page


def test_size_units_roll_kilobytes_into_gigabytes():
    assert format_size_kb(2561520) == "2.44 GB"
    assert format_size_kb(455) == "455 KB"
    assert format_size_kb(1536) == "1.5 MB"


def test_synced_library_card_does_not_show_pending(tmp_path):
    import subprocess

    script = r"""
const fs = require('fs');
const src = fs.readFileSync('frontend/web/app.js', 'utf8');
const start = src.indexOf('function libraryPendingBadge');
const end = src.indexOf('function cardMeta');
const escape = value => String(value);
eval(src.slice(start, end));
const synced = libraryPendingBadge({sync_status:'synced', cloud_status:'METADATA_PENDING'});
const pending = libraryPendingBadge({sync_status:'pending', cloud_status:''});
const metadata = libraryPendingBadge({sync_status:'', cloud_status:'METADATA_PENDING'});
if (synced !== '') throw new Error('synced badge ' + synced);
if (!pending.includes('待同步')) throw new Error('pending missing');
if (metadata !== '') throw new Error('metadata badge ' + metadata);
"""
    subprocess.check_call(["node", "-e", script], cwd=Path(__file__).resolve().parents[1])


def test_hidden_cloud_mod_stays_inside_the_local_subscription(tmp_path):
    """A local folder with no Steam detail is compared locally and is not dropped."""
    from uuid import uuid4

    from core.db_manager import DatabaseManager
    from services.file_ops import INFO_DIR_NAME

    app_id = 4348910
    count = 118
    hidden = "9000118"
    stamp = 1_700_000_000
    database = DatabaseManager(tmp_path / "hidden.db")
    database._conn.execute(
        "INSERT INTO games(app_id, name, updated_at) VALUES(?, ?, ?)",
        (app_id, "深空当铺", "2026-12-11"),
    )
    workshop = tmp_path / "workshop"
    library = tmp_path / "library"
    workshop.mkdir()
    ids = []
    for index in range(count):
        wid = hidden if index == 0 else str(8_200_000 + index)
        ids.append(wid)
        source = workshop / wid
        managed = library / "Game" / f"Mod_{wid}"
        source.mkdir()
        (source / "payload.txt").write_text("steam", encoding="utf-8")
        (managed / INFO_DIR_NAME).mkdir(parents=True)
        (managed / "payload.txt").write_text("archived", encoding="utf-8")
        os_utime = stamp
        import os
        os.utime(source, (os_utime, os_utime))
        os.utime(managed, (os_utime, os_utime))
        database._conn.execute(
            """
            INSERT INTO mods(
                mod_id, app_id, title, platform, external_id, workspace_id,
                internal_id, updated_at, last_known_path, workshop_time_updated
            ) VALUES(?, ?, ?, 'steam', ?, ?, ?, ?, ?, ?)
            """,
            (
                index + 1, app_id, f"Mod {wid}", wid, wid, str(uuid4()),
                "2026-12-11", str(managed), stamp,
            ),
        )
    database._conn.commit()

    class Client:
        timeout = 8

        def get_published_file_details_once(self, requested, timeout=8, localize=True):
            return [
                ModMetadata(
                    published_file_id=str(item), time_updated=stamp, title="Mod",
                    app_id=app_id, game_name="深空当铺",
                )
                for item in requested if str(item) != hidden
            ]

        def refresh_details(self, *args, **kwargs):
            raise AssertionError("hidden folders must not force a second details fetch")

        def get_details_batch(self, *args, **kwargs):
            raise AssertionError("a locally unchanged hidden folder is not fetched again")

        def resolve_game_names(self, *args, **kwargs):
            return None

    from unittest.mock import MagicMock

    with ModSyncService(workshop, library, client=Client(), archiver=MagicMock()) as service:
        service._sync_baseline_db = lambda: database
        result = service.sync(SyncOptions(
            app_id=app_id, skip_existing=True, download_covers=False,
            recursive_scan=False, full_sync=True,
        ))
    handled = {meta.published_file_id for meta in result.skipped}
    assert hidden in handled
    assert result.failed == []
    assert result.fast_skip_count == count
    assert len(result.skipped) == count
    assert service.queue_stats["subscribed"] == count
    assert service.queue_stats["skipped"] + service.queue_stats["due"] + service.queue_stats["done"] == count
    assert classify_local_subscription(
        cloud_updated=None, recorded_updated=stamp, acf_updated=stamp,
        archive_exists=True, source_changed=False, has_record=True, local_updated=stamp,
    ) == "skip"
