"""Switching the global game picker reloads every workspace for the new AppID."""
from __future__ import annotations

import json
import time
from datetime import datetime, timezone
from pathlib import Path
from uuid import uuid4

import pytest
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication

from core.db_manager import DatabaseManager
from frontend.library_adapter import LibraryAdapter
from frontend.web_window import WebLibraryWindow
from services.business_resources import BusinessResources
from services.mod_type_catalog import ModTypeCatalog
from tests.test_batch_registration_pin_order import _release_library_window

ROOT = Path(__file__).resolve().parents[1]
APP = (ROOT / "frontend" / "web" / "app.js").read_text(encoding="utf-8")
STORE = (ROOT / "frontend" / "web" / "store.js").read_text(encoding="utf-8")
ACQUIRE = (ROOT / "frontend" / "web" / "acquisition.js").read_text(encoding="utf-8")
CLOUD = (ROOT / "frontend" / "web" / "cloud_backup.js").read_text(encoding="utf-8")
INDEX = (ROOT / "frontend" / "web" / "index.html").read_text(encoding="utf-8")
BRIDGE = (ROOT / "frontend" / "web_bridge.py").read_text(encoding="utf-8")

RE4 = "2050650"
PALWORLD = "1623730"
RE4_MOD = "生化专属"
PAL_MOD = "帕鲁专属"
MISSING_WORKSHOP = "未配置创意工坊目录（可使用手动注册或配置来源目录）"


def test_game_switch_is_a_direct_store_write():
    menu = APP.split("function openGameMenu()", 1)[1].split("menu.showPopover()", 1)[0]
    assert "commitGameSelection(option.dataset.game)" in menu
    assert "dispatchEvent" not in menu
    assert "setCurrentAppId(appId)" in STORE
    assert "localStorage.setItem('smm.currentAppId'" in STORE
    assert "function commitGameSelection" in APP
    assert "paintGameCaption" in APP
    assert "S.libraryGame" in APP
    assert "rpc('acquisition',{game:appId})" in ACQUIRE
    assert MISSING_WORKSHOP in ACQUIRE
    assert MISSING_WORKSHOP in BRIDGE
    assert "正在读取 Workshop" not in ACQUIRE
    assert "正在读取 Workshop" not in INDEX
    assert 'id="workspace-refresh"' not in INDEX
    assert 'id="refresh"' in INDEX
    assert "迁移当前游戏资产" not in CLOUD
    assert "强制全量重传" not in CLOUD
    assert "迁移当前游戏资产" not in INDEX
    assert "强制全量重传" not in INDEX
    assert 'id="v2-btn-incremental-label">更新' in INDEX
    assert 'id="v2-btn-full-label">上传' in INDEX
    assert "startV2Backup('update')" in CLOUD
    assert "startV2Backup('upload')" in CLOUD
    assert "增量变更、尚未备份与失败重传" in CLOUD
    assert "全量覆盖上传" in CLOUD


def _js(window, code):
    result = []
    window.page.runJavaScript(code, result.append)
    for _ in range(400):
        if result:
            return result[0]
        QTest.qWait(10)
        time.sleep(0.002)
    raise AssertionError("JavaScript callback timed out")


def _wait(window, code, rounds=800):
    for _ in range(rounds):
        if _js(window, "Boolean(" + code + ")"):
            return
        QTest.qWait(10)
        time.sleep(0.002)
    raise AssertionError(code + " :: " + str(_js(window, "JSON.stringify(" + _SURFACE + ")")))


_SURFACE = """({
  store: AppStore.currentAppId,
  libraryGame: S.libraryGame,
  caption: $('game-caption') && $('game-caption').textContent,
  picker: $('game-picker-label') && $('game-picker-label').textContent,
  names: (S.assets || []).map(asset => asset.name),
  grid: $('grid') && $('grid').textContent,
  select: $('game') && $('game').value,
  stored: (function(){ try { return localStorage.getItem('smm.currentAppId'); } catch (error) { return 'denied'; } })(),
  deployment: typeof deploymentData !== 'undefined' && deploymentData && deploymentData.game,
  deploymentText: $('deployment-list') && $('deployment-list').textContent,
  acquireTitle: $('acq-game-title') && $('acq-game-title').textContent,
  acquireApp: $('acq-app-id') && $('acq-app-id').textContent,
  workshop: $('workshop-source') && $('workshop-source').textContent,
  cloudApp: typeof cloudView !== 'undefined' && cloudView.appId,
  cloudTitle: $('v2-game-title') && $('v2-game-title').textContent,
  cloudPill: $('v2-game-appid') && $('v2-game-appid').textContent,
  cloudMods: $('v2-mods-body') && $('v2-mods-body').textContent,
  space: S.space,
  boot: S.bootstrapping
})"""


def _seed(path: Path) -> DatabaseManager:
    db = DatabaseManager(path)
    now = datetime(2024, 6, 1, tzinfo=timezone.utc).isoformat()
    db._conn.execute(
        "INSERT INTO games(app_id,name,updated_at) VALUES(?,?,?)",
        (int(RE4), "生化危机4", now),
    )
    db._conn.execute(
        "INSERT INTO games(app_id,name,updated_at) VALUES(?,?,?)",
        (int(PALWORLD), "Palworld", now),
    )
    for index, (app_id, title) in enumerate(((int(RE4), RE4_MOD), (int(PALWORLD), PAL_MOD))):
        db._conn.execute(
            """INSERT INTO mods(mod_id,app_id,internal_id,workspace_id,title,updated_at,platform,deploy_status,local_size_bytes,local_size_status)
               VALUES(?,?,?,?,?,?,?,'not_deployed',0,'ok')""",
            (2000 + index, app_id, str(uuid4()), f"switch-{index}", title, now, "local"),
        )
    db._conn.commit()
    ModTypeCatalog(path.parent / "mod_types.json").reload()
    return db


def _choose(window, app_id: str) -> None:
    clicked = _js(
        window,
        """
        (() => {
          try {
            openGameMenu();
            const option = document.querySelector('#game-options [data-game="%s"]');
            if (!option) return 'missing-option';
            option.click();
            return 'clicked';
          } catch (error) {
            return String(error && error.message || error);
          }
        })()
        """
        % app_id,
    )
    assert clicked == "clicked", clicked


def _settled(app_id: str, mod_name: str) -> str:
    other = RE4_MOD if mod_name == PAL_MOD else PAL_MOD
    return (
        "!S.bootstrapping && S.libraryGame==='%s' && AppStore.currentAppId==='%s' "
        "&& $('game').value==='%s' && $('game-caption').textContent.includes('AppID %s') "
        "&& (function(){ try { return localStorage.getItem('smm.currentAppId')==='%s'; } catch (error) { return true; } })() "
        "&& (S.assets||[]).some(asset => asset.name==='%s') "
        "&& !(S.assets||[]).some(asset => asset.name==='%s') "
        "&& !(($('grid')&&$('grid').textContent)||'').includes('%s')"
    ) % (app_id, app_id, app_id, app_id, app_id, mod_name, other, other)


@pytest.mark.timeout(180)
def test_switching_from_re4_to_palworld_reloads_every_workspace(tmp_path):
    app = QApplication.instance() or QApplication([])
    root = tmp_path / "game-switch"
    (root / "data").mkdir(parents=True)
    (root / "mod").mkdir()
    db = _seed(root / "data" / "library.db")
    resources = BusinessResources(root, db)
    window = WebLibraryWindow(LibraryAdapter(db, writable=True), resources=resources)
    window.resize(1280, 800)
    window.show()
    try:
        _wait(window, "!S.bootstrapping && S.snapshot && AppStore.currentAppId")
        _choose(window, RE4)
        _wait(window, _settled(RE4, RE4_MOD))
        assert str(window.bridge._game) == RE4

        _choose(window, PALWORLD)
        _wait(window, _settled(PALWORLD, PAL_MOD))
        surface = json.loads(_js(window, "JSON.stringify(" + _SURFACE + ")"))
        assert surface["store"] == PALWORLD
        assert surface["libraryGame"] == PALWORLD
        assert surface["select"] == PALWORLD
        assert surface["stored"] in {PALWORLD, "denied"}
        assert "Palworld" in surface["caption"]
        assert PALWORLD in surface["caption"]
        assert RE4 not in surface["caption"]
        assert surface["names"] == [PAL_MOD]
        assert RE4_MOD not in (surface["grid"] or "")
        assert str(window.bridge._game) == PALWORLD

        _js(window, "$('deployment-nav').click()")
        _wait(
            window,
            "S.space==='deployment' && deploymentData && String(deploymentData.game)==='%s' "
            "&& !(($('deployment-list')&&$('deployment-list').textContent)||'').includes('%s')"
            % (PALWORLD, RE4_MOD),
        )

        _js(window, "$('acquisition-nav').click()")
        _wait(
            window,
            "S.space==='acquire' && $('acq-game-title').textContent==='Palworld' "
            "&& $('acq-app-id').textContent.includes('%s') "
            "&& $('workshop-source').textContent==='%s' "
            "&& !$('workshop-source').textContent.includes('正在读取')"
            % (PALWORLD, MISSING_WORKSHOP),
        )

        _js(window, "$('cloud-nav').click()")
        _wait(
            window,
            "S.space==='cloud' && cloudView.appId==='%s' "
            "&& ($('v2-game-appid').textContent.includes('%s') || $('v2-game-title').textContent.includes('Palworld')) "
            "&& !(($('v2-mods-body')&&$('v2-mods-body').textContent)||'').includes('%s') "
            "&& !(($('v2-game-appid')&&$('v2-game-appid').textContent)||'').includes('%s')"
            % (PALWORLD, PALWORLD, RE4_MOD, RE4),
        )
        final = json.loads(_js(window, "JSON.stringify(" + _SURFACE + ")"))
        assert final["store"] == PALWORLD
        assert final["stored"] in {PALWORLD, "denied"}
        assert RE4 not in final["caption"]
        assert final["acquireApp"].endswith(PALWORLD) or PALWORLD in final["acquireApp"]
        assert final["workshop"] == MISSING_WORKSHOP
        assert final["cloudApp"] == PALWORLD
        assert RE4 not in (final["cloudPill"] or "")
        assert RE4_MOD not in (final["cloudMods"] or "")
        assert str(window.bridge._game) == PALWORLD
    finally:
        _release_library_window(window, db, app)
