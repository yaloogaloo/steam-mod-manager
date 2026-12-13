"""Editor saves stay local while metadata sync is busy, and Workshop titles replace Mod_<id>."""
import sqlite3
import threading
import time
from types import SimpleNamespace
from uuid import uuid4

from core.db_manager import DatabaseManager
from services.cloud_metadata_sync import _project_card, bind_engine, current_engine
from services.workshop_title import apply_recovered_title, title_from_workshop_html


HTML = """
<html><head><title>忽略 :: Steam Workshop</title></head>
<body>
<div class="workshopItemTitle">三国真实标题</div>
<div class="workshopItemDescription">这里是已经抓到的正文。</div>
</body></html>
"""


def test_workshop_item_title_replaces_mod_placeholder(tmp_path):
    assert title_from_workshop_html(HTML) == "三国真实标题"
    assert apply_recovered_title("Mod_3824875707", "3824875707", html=HTML) == "三国真实标题"
    folder = tmp_path / "Mod_3837132319"
    page = folder / ".info" / "index.html"
    page.parent.mkdir(parents=True)
    page.write_text(HTML, encoding="utf-8")
    assert apply_recovered_title("Mod_3837132319", "3837132319", folder=folder) == "三国真实标题"
    assert apply_recovered_title("玩家改过的名字", "3837132319", html=HTML) == "玩家改过的名字"
    acf = '"3824875707"\n{\n"title" "工坊清单标题"\n"timeupdated" "1"\n}\n'
    assert apply_recovered_title("Mod_3824875707", "3824875707", acf_text=acf) == "工坊清单标题"


def test_library_list_backfills_placeholder_from_saved_workshop_page(tmp_path):
    database = DatabaseManager(tmp_path / "library.db")
    folder = tmp_path / "mod"
    (folder / ".info").mkdir(parents=True)
    (folder / ".info" / "index.html").write_text(HTML, encoding="utf-8")
    entity = str(uuid4())
    try:
        database._conn.execute(
            "INSERT INTO games(app_id, name, updated_at) VALUES(?, ?, ?)",
            (779340, "全面战争：三国", "2026-12-13T00:00:00Z"),
        )
        database._conn.execute(
            """
            INSERT INTO mods(
                mod_id, app_id, title, platform, external_id, workspace_id,
                internal_id, last_known_path, description, updated_at
            ) VALUES (?, ?, ?, 'steam', ?, ?, ?, ?, ?, ?)
            """,
            (
                7, 779340, "Mod_3824875707", "3824875707", "3824875707",
                entity, str(folder), "这里是已经抓到的正文。", "2026-12-13T00:00:00Z",
            ),
        )
        database._conn.commit()
        rows = {row["mod_pk"]: row for row in database.list_mod_list_items(game_id=779340)}
        assert rows[7]["name"] == "三国真实标题"
        stored = database._conn.execute("SELECT title FROM mods WHERE mod_id = 7").fetchone()
        assert stored["title"] == "三国真实标题"
    finally:
        database.close()


def test_metadata_saves_stay_under_200ms_while_sync_holds_its_queue(tmp_path):
    database = DatabaseManager(tmp_path / "library.db")
    previous = current_engine()
    gate = threading.Lock()
    queue_db = tmp_path / "metadata_sync.db"
    started = threading.Event()

    class BusySync:
        def __init__(self):
            self._lock = gate

        def enqueue_product(self, db, mod_pk):
            with self._lock:
                time.sleep(0.05)

    def hammer():
        started.set()
        with sqlite3.connect(queue_db) as conn:
            conn.execute("PRAGMA journal_mode = WAL")
            conn.execute("PRAGMA busy_timeout = 5000")
            conn.execute("CREATE TABLE IF NOT EXISTS local_sync_outbox(id INTEGER PRIMARY KEY, sent INTEGER)")
            deadline = time.perf_counter() + 0.4
            while time.perf_counter() < deadline:
                conn.execute("INSERT INTO local_sync_outbox(sent) VALUES(0)")
                conn.commit()
                conn.execute("SELECT COUNT(*) FROM local_sync_outbox").fetchone()

    def slow_cover(_entity):
        time.sleep(0.45)
        return b"cover"

    try:
        database._conn.execute(
            "INSERT INTO games(app_id, name, updated_at) VALUES(?, ?, ?)",
            (779340, "全面战争：三国", "2026-12-13T00:00:00Z"),
        )
        for mod_id in range(1, 11):
            database._conn.execute(
                """
                INSERT INTO mods(
                    mod_id, app_id, title, platform, external_id, workspace_id,
                    internal_id, updated_at
                ) VALUES (?, ?, ?, 'steam', ?, ?, ?, ?)
                """,
                (
                    mod_id, 779340, f"Mod_{mod_id}", str(mod_id), str(mod_id),
                    str(uuid4()), "2026-12-13T00:00:00Z",
                ),
            )
        database._conn.commit()
        bind_engine(BusySync())
        worker = threading.Thread(target=hammer)
        worker.start()
        assert started.wait(1)
        with gate:
            projector = threading.Thread(
                target=_project_card,
                args=(
                    database,
                    {
                        "canonical_id": "steam:779340:slow",
                        "app_id": 779340,
                        "title": "Slow card",
                        "cover_sha256": "abc",
                        "platform": "steam",
                        "workshop_id": "slow",
                        "entity_uuid": str(uuid4()),
                    },
                    SimpleNamespace(cache=tmp_path / "cache", serve_cover=slow_cover, serve_snapshot=lambda _entity: ""),
                ),
            )
            projector.start()
            time.sleep(0.05)
            elapsed = []
            errors = []

            def save(mod_id):
                try:
                    started_at = time.perf_counter()
                    database.update_mod_user_metadata(mod_id, {
                        "display_name": f"已保存 {mod_id}",
                        "custom_description": "本地描述",
                        "user_notes": "备注",
                    })
                    elapsed.append(time.perf_counter() - started_at)
                except Exception as exc:  # noqa: BLE001
                    errors.append(exc)

            threads = [threading.Thread(target=save, args=(mod_id,)) for mod_id in range(1, 11)]
            for thread in threads:
                thread.start()
            for thread in threads:
                thread.join(2)
            projector.join(2)
        worker.join(2)
        assert not errors
        assert len(elapsed) == 10
        assert max(elapsed) < 0.2
        for mod_id in range(1, 11):
            info = database.get_mod_display_info(mod_id)
            assert info.user_display_name == f"已保存 {mod_id}"
    finally:
        bind_engine(previous)
        database.close()
