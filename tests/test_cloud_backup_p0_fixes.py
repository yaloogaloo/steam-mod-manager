"""Unit tests for Wave 1 P0 fixes: BoundedRequest timeout, game-scoped v2 errors, and session persistence."""
from __future__ import annotations

import logging
import re
from types import SimpleNamespace

import pytest
from PySide6.QtCore import QSettings

from core.db_manager import DatabaseManager
from core.game_info import GameInfo
from core.other_game_group import OTHER_GROUP_KEY, OTHER_GROUP_NAME
from frontend.library_adapter import LibraryAdapter
from frontend.web_bridge import LibraryBridge
from services.cloud_backup.controller import Controller
from services.cloud_backup.session import _build_bounded_request, _cap_timeout
from services.mutation_context import activate_test_context, reset_mutation_context


# ---------------------------------------------------------------------------
# P0-01a: BoundedRequest timeout handling
# ---------------------------------------------------------------------------

@pytest.mark.parametrize(
    "raw_timeout,expected",
    [
        ((5, 18), (5.0, 12.0)),
        ((20, 30), (12.0, 12.0)),
        (None, 12.0),
        (5, 5.0),
        (25, 12.0),
        ((None, 18), (12.0, 12.0)),
        ((5, None), (5.0, 12.0)),
        ([5, 18], (5.0, 12.0)),
    ],
)
def test_bounded_request_timeout_variants_no_typeerror(raw_timeout, expected):
    captured = {}

    class FakeBaseRequest:
        def __call__(self, url, method="GET", body=None, headers=None, timeout=12, **kwargs):
            captured["timeout"] = timeout
            return {"url": url, "method": method, "timeout": timeout}

    BoundedRequest = _build_bounded_request(FakeBaseRequest, limit=12.0)
    req = BoundedRequest()
    res = req("https://oauth2.googleapis.com/token", method="POST", timeout=raw_timeout)
    assert captured["timeout"] == expected
    assert res["timeout"] == expected
    assert _cap_timeout(raw_timeout, 12.0) == expected


# ---------------------------------------------------------------------------
# P0-01b: Game-scoped _v2_error isolation & traceback logging
# ---------------------------------------------------------------------------

class _IsolatedResources:
    def __init__(self, root, db, *, production=False):
        self.root = root
        self.db = db
        self.production = production
        self.steam_api_url = ""
        self.steam_public = False

    def path(self, rel):
        return self.root / rel


def _make_three_game_db(tmp_path):
    db_path = tmp_path / "data" / "mod_manager.db"
    db_path.parent.mkdir(parents=True, exist_ok=True)
    db = DatabaseManager(db_path)
    for aid, name in [
        (4348910, "Game Alpha"),
        (916440, "Game Beta"),
        (1142710, "Total War: WARHAMMER III"),
    ]:
        db.upsert_game(GameInfo(app_id=aid, name=name))
    return db


def test_v2_error_isolated_across_games_and_clears_on_retry_or_refresh(tmp_path, caplog):
    token = activate_test_context([tmp_path])
    try:
        db = _make_three_game_db(tmp_path)
        res = _IsolatedResources(tmp_path, db)
        ctrl = Controller(res, v2_enabled=True, v2_drive_factory=lambda: None)
        ctrl.account = "acct-test"

        # Inject a failure into v2-history for 4348910 and run one worker iteration
        engine = ctrl._v2_engine()

        def boom_history(account, game_key):
            if game_key == "steam:4348910":
                raise RuntimeError("Drive API timeout for Alpha")
            return []

        engine.history = boom_history
        with caplog.at_level(logging.ERROR, logger="services.cloud_backup.controller"):
            ctrl._v2_ops.append(("v2-history", {"account": "acct-test", "game_key": "steam:4348910"}))
            ctrl.closing.clear()

            # Execute single iteration of _v2_loop by stopping after wake
            orig_wait = ctrl._v2_wake.wait

            def stop_after_one(_timeout=None):
                ctrl.closing.set()
                return True

            ctrl._v2_wake.wait = stop_after_one
            ctrl._v2_loop()
            ctrl._v2_wake.wait = orig_wait
            ctrl.closing.clear()

        # Verify full traceback was logged
        assert any(
            rec.exc_info is not None and "Drive API timeout for Alpha" in rec.getMessage()
            for rec in caplog.records
        )

        # Error shows for 4348910 ONLY; never leaks to 916440 or 1142710
        st_a = ctrl.state({"app_id": 4348910})["v2"]
        st_b = ctrl.state({"app_id": 916440})["v2"]
        st_c = ctrl.state({"app_id": 1142710})["v2"]
        assert st_a["error"] == "Drive API timeout for Alpha"
        assert st_b["error"] == ""
        assert st_c["error"] == ""
        assert st_a["game"]["game_key"] == "steam:4348910"
        assert st_b["game"]["game_key"] == "steam:916440"
        assert st_c["game"]["game_key"] == "steam:1142710"

        # Successful v2-history refresh for 4348910 clears its error
        engine.history = lambda account, game_key: [{"batch_id": "b1", "game_key": game_key}]
        ctrl._v2_ops.append(("v2-history", {"account": "acct-test", "game_key": "steam:4348910"}))
        ctrl._v2_wake.wait = stop_after_one
        ctrl._v2_loop()
        ctrl._v2_wake.wait = orig_wait
        ctrl.closing.clear()
        assert ctrl.state({"app_id": 4348910})["v2"]["error"] == ""

        # Explicit command for 4348910 clears its error without disturbing 916440
        ctrl._set_v2_error("Err Alpha", "steam:4348910")
        ctrl._set_v2_error("Err Beta", "steam:916440")
        ctrl._v2_command("v2-history", {"game_key": "steam:4348910"})
        ctrl.closing.set()
        if ctrl._v2_worker and ctrl._v2_worker.is_alive():
            ctrl._v2_worker.join(timeout=2)
        assert ctrl.state({"app_id": 4348910})["v2"]["error"] == ""
        assert ctrl.state({"app_id": 916440})["v2"]["error"] == "Err Beta"
        db.close()
    finally:
        reset_mutation_context(token)


# ---------------------------------------------------------------------------
# P0-02: Session persistence (remember_session + bootstrap)
# ---------------------------------------------------------------------------

def _make_isolated_bridge(tmp_path, monkeypatch, *, include_unassigned=True):
    db = _make_three_game_db(tmp_path)
    if include_unassigned:
        with db._conn:
            db._conn.execute(
                "INSERT INTO mods (internal_id, app_id, platform, title, deploy_status, updated_at) "
                "VALUES ('11111111-1111-4111-8111-111111111111', 0, 'local', 'Orphan Mod', 'not_deployed', "
                "'2026-01-01T00:00:00Z')"
            )
    ini_path = str(tmp_path / "isolated_settings.ini")
    sync_calls = []

    def _isolated_settings():
        s = QSettings(ini_path, QSettings.Format.IniFormat)
        orig_sync = s.sync

        def _tracked_sync():
            sync_calls.append(True)
            return orig_sync()

        s.sync = _tracked_sync
        return s

    monkeypatch.setattr(LibraryBridge, "_session_settings", staticmethod(_isolated_settings))
    res = _IsolatedResources(tmp_path, db, production=True)
    adapter = LibraryAdapter(db, writable=True)
    bridge = LibraryBridge(adapter, resources=res)
    return bridge, db, ini_path, sync_calls


@pytest.mark.parametrize(
    "space,expected_page",
    [
        ("acquire", 0),
        ("library", 1),
        ("deployment", 2),
        ("cloud", 2),   # cloud must NOT clobber existing page_index
        ("custom", 2),  # custom must NOT clobber existing page_index
    ],
)
@pytest.mark.parametrize(
    "game_key,expected_name",
    [
        ("4348910", "Game Alpha"),
        ("916440", "Game Beta"),
        ("1142710", "Total War: WARHAMMER III"),
        (OTHER_GROUP_KEY, OTHER_GROUP_NAME),
        ("0", "未归属资产"),
    ],
)
def test_remember_session_and_bootstrap_roundtrip(tmp_path, monkeypatch, space, expected_page, game_key, expected_name):
    token = activate_test_context([tmp_path])
    try:
        bridge, db, _ini_path, sync_calls = _make_isolated_bridge(tmp_path, monkeypatch)
        # Seed page_index=2 ('deployment') first so cloud/custom preservation is verified
        bridge.remember_session("4348910", "deployment")
        sync_calls.clear()

        # Intentionally leave bridge._game stale (different from game_key) to prove decoupling
        bridge._game = "1142710" if game_key != "1142710" else "4348910"
        bridge.remember_session(game_key, space)

        assert len(sync_calls) >= 1
        boot = bridge.execute("bootstrap", {})
        session = boot["session"]
        assert session["game_key"] == game_key
        assert session["game_uuid"] == ""
        assert session["game_name"] == expected_name
        assert session["page"] == expected_page
        bridge.shutdown()
        db.close()
    finally:
        reset_mutation_context(token)


def test_bootstrap_fallback_when_saved_game_deleted(tmp_path, monkeypatch):
    token = activate_test_context([tmp_path])
    try:
        bridge, db, _ini_path, _sync = _make_isolated_bridge(tmp_path, monkeypatch)
        # Persist 4348910 while in Cloud Backup
        bridge.remember_session("4348910", "cloud")
        # Delete 4348910 from DB to simulate removed game
        with db._conn:
            db._conn.execute("DELETE FROM games WHERE app_id = 4348910")
        boot = bridge.execute("bootstrap", {})
        games = boot["games"]
        session = boot["session"]
        assert session["game_key"] == "4348910"
        assert all(g["key"] != "4348910" for g in games)

        # Mirror app.js resolveInitialGame fallback order: key -> uuid -> name -> first non-'0' -> games[0]
        def resolve_initial_game(game_list, sess):
            sk = str(sess.get("game_key") or "")
            su = str(sess.get("game_uuid") or "")
            sn = str(sess.get("game_name") or "")
            return (
                next((g for g in game_list if sk and str(g["key"]) == sk), None)
                or next((g for g in game_list if su and g.get("cloud_game_uuid") == su), None)
                or next((g for g in game_list if sn and g["name"] == sn), None)
                or next((g for g in game_list if g["key"] != "0"), None)
                or game_list[0]
            )

        chosen = resolve_initial_game(games, session)
        assert chosen["key"] in {"916440", "1142710"}
        bridge.shutdown()
        db.close()
    finally:
        reset_mutation_context(token)
