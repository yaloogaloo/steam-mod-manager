"""Formal WebEngine pass for the custom archive workspace."""
from __future__ import annotations

import json
import sqlite3
import time
from pathlib import Path

from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication

from core.db_manager import DatabaseManager
from core.game_info import GameInfo
from core.mod_platform import PLATFORM_OTHER
from frontend.library_adapter import LibraryAdapter
from frontend.web_window import WebLibraryWindow
from services.custom_features.archive_records import records_path_for
from services.custom_features.bandizip import BandizipTool
from services.custom_features.mod_archive import ArchiveToolError
from tests.helpers.identity import create_test_mod_identity, prove_managed_folder

APP = 880101
BC = Path(r"D:\Software\Bandzip\bc.exe")


def _evaluate(window, code: str):
    box: list = []
    window.page.runJavaScript(code, box.append)
    for _ in range(400):
        if box:
            return box[0]
        QTest.qWait(10)
        time.sleep(0.002)
    raise AssertionError(code)


def _wait(window, code: str, rounds: int = 800) -> None:
    for _ in range(rounds):
        if _evaluate(window, f"Boolean({code})"):
            return
        QTest.qWait(10)
        time.sleep(0.002)
    raise AssertionError(code)


def test_custom_archive_page_runs_and_second_pass_does_not_rewrite(tmp_path: Path):
    assert BC.is_file()
    db = DatabaseManager.instance()
    db.upsert_game(GameInfo(app_id=APP, name="UI Archive", folder_name="UIArchive"))
    source = tmp_path / "source"
    output = tmp_path / "out"
    statuses = {}
    for name, external in (("Mod-A", "ui-a"), ("目录 中文名很长的已注册Mod", "ui-b")):
        folder = source / name
        folder.mkdir(parents=True)
        (folder / "note.txt").write_text(name, encoding="utf-8")
        created = create_test_mod_identity(
            db, platform=PLATFORM_OTHER, title=name, external_id=external,
            app_id=APP, game_name="UI Archive",
        )
        prove_managed_folder(
            db, folder, handle=created.mod_id, title=name, app_id=APP,
            game_name="UI Archive", platform=PLATFORM_OTHER,
        )
        statuses[name] = db._conn.execute(
            "SELECT deploy_status FROM mods WHERE mod_id=?", (int(created.mod_id),)
        ).fetchone()[0]
    app = QApplication.instance() or QApplication([])
    window = WebLibraryWindow(LibraryAdapter(db, writable=True))
    window.resize(1680, 980)
    window.show()
    try:
        _wait(window, "typeof S!=='undefined' && S.assets.length===2 && !!document.getElementById('custom-nav')")
        assert _evaluate(window, "!document.querySelector('.rail').innerText.includes('健康检查')")
        assert _evaluate(window, "document.getElementById('acquisition-nav').nextElementSibling.id==='custom-nav'")
        _evaluate(window, "document.getElementById('custom-nav').click()")
        _wait(window, "document.querySelector('h1').textContent==='自定义功能' && $('archive-source').value.length>0")
        assert "提供一些特殊的功能和指令" in _evaluate(window, "$('summary').textContent")
        _evaluate(window, f"""
          $('archive-source').value = {json.dumps(str(source))};
          $('archive-output').value = {json.dumps(str(output))};
          $('archive-tool').value = {json.dumps(str(BC))};
          $('archive-open').checked = false;
        """)
        QTest.qWait(900)
        _evaluate(window, f"""
          $('archive-source').value = {json.dumps(str(source))};
          $('archive-output').value = {json.dumps(str(output))};
          $('archive-tool').value = {json.dumps(str(BC))};
          $('archive-open').checked = false;
        """)
        current = _evaluate(window, "$('archive-source').value")
        assert Path(current).resolve() == source.resolve()
        assert Path(_evaluate(window, "$('archive-output').value")).resolve() == output.resolve()
        _evaluate(window, "document.getElementById('archive-start').click()")
        _wait(window, "$('archive-rows').innerText.includes('新增') && $('archive-progress').textContent.includes('完成')", 1500)
        assert (output / "Mod-A.7z").is_file()
        assert (output / "目录 中文名很长的已注册Mod.7z").is_file()
        assert "目录 中文名很长的已注册Mod" in _evaluate(window, "$('archive-rows').innerText")
        stamp = (output / "Mod-A.7z").stat().st_mtime_ns
        _evaluate(window, "document.getElementById('library-nav').click()")
        _wait(window, "document.querySelector('h1').textContent==='资产库'")
        _evaluate(window, "document.getElementById('deployment-nav').click()")
        _wait(window, "document.querySelector('h1').textContent==='部署工作台'")
        _evaluate(window, "document.getElementById('acquisition-nav').click()")
        _wait(window, "document.querySelector('h1').textContent==='获取与同步'")
        _evaluate(window, "document.getElementById('custom-nav').click()")
        _wait(window, "$('archive-rows').innerText.includes('新增')")
        _evaluate(window, "document.getElementById('archive-start').click()")
        _wait(window, "$('archive-rows').innerText.includes('未变化') && $('archive-progress').textContent.includes('跳过')", 1500)
        assert (output / "Mod-A.7z").stat().st_mtime_ns == stamp
        for name, status in statuses.items():
            row = db._conn.execute(
                "SELECT deploy_status, last_known_path FROM mods WHERE display_name=? OR title=?",
                (name, name),
            ).fetchone()
            assert row[0] == status
            assert Path(row[1]).resolve() == (source / name).resolve()
        app.processEvents()
    finally:
        window.close()
        for _ in range(50):
            if not window.isVisible():
                break
            QTest.qWait(20)


def _arm_controlled_failure(window, enabled: list[bool]) -> None:
    tool = window.bridge._archive_controller.tool
    original = BandizipTool.compress

    def compress(exe, archive, folder, level, cancel):
        if folder.name == "Fail-Mod" and enabled[0]:
            raise ArchiveToolError("受控失败：源文件被占用")
        return original(tool, exe, archive, folder, level, cancel)

    tool.compress = compress


def _use_archive_paths(window, source: Path, output: Path) -> None:
    payload = f"""
      $('archive-source').value = {json.dumps(str(source))};
      $('archive-output').value = {json.dumps(str(output))};
      $('archive-tool').value = {json.dumps(str(BC))};
      $('archive-open').checked = false;
    """
    _evaluate(window, payload)
    QTest.qWait(900)
    _evaluate(window, payload)


def test_failed_mod_stays_visible_and_only_that_mod_is_retried(tmp_path: Path):
    assert BC.is_file()
    db = DatabaseManager.instance()
    db.upsert_game(GameInfo(app_id=APP, name="UI Archive", folder_name="UIArchive"))
    source = tmp_path / "source"
    output = tmp_path / "out"
    for name, external in (("Keep-A", "ui-keep-a"), ("Keep-B", "ui-keep-b"), ("Fail-Mod", "ui-fail")):
        folder = source / name
        folder.mkdir(parents=True)
        (folder / "note.txt").write_text(name, encoding="utf-8")
        created = create_test_mod_identity(
            db, platform=PLATFORM_OTHER, title=name, external_id=external,
            app_id=APP, game_name="UI Archive",
        )
        prove_managed_folder(
            db, folder, handle=created.mod_id, title=name, app_id=APP,
            game_name="UI Archive", platform=PLATFORM_OTHER,
        )
    app = QApplication.instance() or QApplication([])
    enabled = [True]
    window = WebLibraryWindow(LibraryAdapter(db, writable=True))
    window.resize(1680, 980)
    window.show()
    try:
        _wait(window, "typeof S!=='undefined' && S.assets.length===3 && !!document.getElementById('custom-nav')")
        _evaluate(window, "document.getElementById('custom-nav').click()")
        _wait(window, "$('archive-source').value.length>0")
        _use_archive_paths(window, source, output)
        _arm_controlled_failure(window, enabled)
        _evaluate(window, "document.getElementById('archive-start').click()")
        _wait(window, "$('archive-progress').textContent.includes('压缩完成：成功 2，跳过 0，失败 1')", 2000)
        progress = _evaluate(window, "$('archive-progress').textContent")
        rows = _evaluate(window, "$('archive-rows').innerText")
        log = _evaluate(window, "$('archive-log').innerText")
        assert "压缩完成：成功 2，跳过 0，失败 1" in progress
        assert "失败：Fail-Mod" not in progress
        assert "Fail-Mod" in rows and "失败" in rows and "受控失败：源文件被占用" in rows
        assert "[ERROR]" in log and "Fail-Mod — 受控失败：源文件被占用" in log
        _evaluate(window, "document.getElementById('library-nav').click()")
        _wait(window, "document.querySelector('h1').textContent==='资产库'")
        _evaluate(window, "document.getElementById('custom-nav').click()")
        _wait(window, "$('archive-progress').textContent.includes('压缩完成：成功 2，跳过 0，失败 1')")
        assert "受控失败：源文件被占用" in _evaluate(window, "$('archive-rows').innerText")
    finally:
        window.close()
        for _ in range(50):
            if not window.isVisible():
                break
            QTest.qWait(20)
    stamps = {name: (output / f"{name}.7z").stat().st_mtime_ns for name in ("Keep-A", "Keep-B")}
    assert not (output / "Fail-Mod.7z").exists()
    restarted = WebLibraryWindow(LibraryAdapter(db, writable=True))
    restarted.resize(1680, 980)
    restarted.show()
    try:
        _wait(restarted, "typeof S!=='undefined' && !!document.getElementById('custom-nav')")
        _evaluate(restarted, "document.getElementById('custom-nav').click()")
        _wait(restarted, "$('archive-progress').textContent.includes('压缩完成：成功 2，跳过 0，失败 1')")
        assert "受控失败：源文件被占用" in _evaluate(restarted, "$('archive-rows').innerText")
        enabled[0] = False
        _use_archive_paths(restarted, source, output)
        _arm_controlled_failure(restarted, enabled)
        _evaluate(restarted, "document.getElementById('archive-start').click()")
        _wait(restarted, "$('archive-progress').textContent.includes('跳过 2') && $('archive-rows').innerText.includes('成功')", 2000)
        assert (output / "Fail-Mod.7z").is_file()
        assert {name: (output / f"{name}.7z").stat().st_mtime_ns for name in ("Keep-A", "Keep-B")} == stamps
    finally:
        restarted.close()
        for _ in range(50):
            if not restarted.isVisible():
                break
            QTest.qWait(20)
    recorded = sqlite3.connect(records_path_for(Path(db.db_path)).resolve().as_uri() + "?mode=ro", uri=True)
    recorded.row_factory = sqlite3.Row
    recorded.execute("PRAGMA query_only=ON")
    items = recorded.execute(
        "SELECT mod_name, status, message FROM run_items WHERE mod_name='Fail-Mod' ORDER BY id"
    ).fetchall()
    recorded.close()
    assert [row["status"] for row in items] == ["failed", "success"]
    assert items[0]["message"] == "受控失败：源文件被占用"


_LAYOUT_JS = r"""
(() => {
  try {
    const box = (el) => {
      if (!el) throw new Error('missing element');
      const r = el.getBoundingClientRect();
      return {
        x: r.left, y: r.top, w: r.width, h: r.height,
        sw: el.scrollWidth, sh: el.scrollHeight, cw: el.clientWidth, ch: el.clientHeight,
        vis: r.width > 1 && r.height > 1
      };
    };
    document.getElementById('archive-start').scrollIntoView({block:'nearest', inline:'nearest'});
    document.getElementById('archive-save').scrollIntoView({block:'nearest', inline:'nearest'});
    return JSON.stringify({
      space: box(document.getElementById('custom-space')),
      settings: box(document.querySelector('#custom-space [aria-label="压缩设置"]')),
      records: box(document.querySelector('#custom-space [aria-label="压缩记录"]')),
      logPanel: box(document.querySelector('#custom-space [aria-label="执行日志"]')),
      progress: box(document.getElementById('archive-progress')),
      log: box(document.getElementById('archive-log')),
      table: box(document.querySelector('.archive-table-wrap')),
      start: box(document.getElementById('archive-start')),
      save: box(document.getElementById('archive-save')),
      failed: document.getElementById('archive-failed').textContent,
      progressText: document.getElementById('archive-progress').textContent,
      rowText: document.getElementById('archive-rows').innerText,
      logText: document.getElementById('archive-log').innerText,
      vw: window.innerWidth,
      vh: window.innerHeight
    });
  } catch (error) {
    return JSON.stringify({error: String(error)});
  }
})()
"""
EVIDENCE = Path(__file__).resolve().parents[1] / "_tmp" / "agent_runs" / "custom_archive_ui"


def _rect(item: dict):
    from tests.helpers.ui_layout_contract import Rect
    return Rect(item["x"], item["y"], item["w"], item["h"])


def _assert_archive_geometry(geom: dict, *, failures: int, long_error: str = "") -> None:
    from tests.helpers.ui_layout_contract import contained_in, horizontal_overflow, overlaps

    space = _rect(geom["space"])
    settings = _rect(geom["settings"])
    records = _rect(geom["records"])
    log_panel = _rect(geom["logPanel"])
    start = _rect(geom["start"])
    save = _rect(geom["save"])
    table = _rect(geom["table"])
    log_box = _rect(geom["log"])
    progress = _rect(geom["progress"])
    assert geom["space"]["sh"] <= geom["space"]["ch"] + 2
    assert contained_in(settings, space)
    assert contained_in(records, space)
    assert contained_in(log_panel, space)
    assert contained_in(start, settings)
    assert contained_in(save, settings)
    assert not overlaps(settings, records)
    assert not overlaps(settings, log_panel)
    assert not overlaps(records, log_panel)
    assert not horizontal_overflow(settings, space)
    assert not horizontal_overflow(records, space)
    assert not horizontal_overflow(log_panel, space)
    assert geom["start"]["vis"] and geom["save"]["vis"]
    assert geom["progress"]["h"] <= 40
    assert geom["log"]["h"] <= 160
    # Idle compact logs may be short; active/failure logs keep a usable scroll area.
    if failures or "正在" in geom.get("progressText", "") or "[ERROR]" in geom.get("logText", ""):
        assert geom["log"]["ch"] >= 56
        assert log_box.h >= 56
    else:
        assert geom["log"]["ch"] >= 24
        assert log_box.h >= 24
    assert log_panel.y + 1 >= max(settings.bottom, records.bottom) - 8
    assert int(geom["failed"]) == failures
    assert "失败：" not in geom["progressText"]
    if failures:
        assert "失败" in geom["rowText"]
        assert geom["table"]["sh"] >= geom["table"]["ch"] - 1
    if long_error:
        assert long_error in geom["rowText"]
        assert long_error in geom["logText"]
        assert geom["table"]["sw"] <= geom["table"]["cw"] + 2
    assert geom["log"]["sw"] <= geom["log"]["cw"] + 2
    assert table.h >= 80
    assert progress.h < 48


def _seed_layout_window(tmp_path: Path):
    DatabaseManager.reset_instance()
    db = DatabaseManager.instance(tmp_path / "archive_layout.db")
    db.upsert_game(GameInfo(app_id=APP, name="UI Archive", folder_name="UIArchive"))
    folder = tmp_path / "source" / "Keep-A"
    folder.mkdir(parents=True)
    (folder / "note.txt").write_text("keep", encoding="utf-8")
    created = create_test_mod_identity(
        db, platform=PLATFORM_OTHER, title="Keep-A", external_id="ui-layout-a",
        app_id=APP, game_name="UI Archive",
    )
    prove_managed_folder(
        db, folder, handle=created.mod_id, title="Keep-A", app_id=APP,
        game_name="UI Archive", platform=PLATFORM_OTHER,
    )
    app = QApplication.instance() or QApplication([])
    window = WebLibraryWindow(LibraryAdapter(db, writable=True))
    return app, db, window


def _paint_failures(window, count: int, *, running: bool = False, long_error: str = "") -> None:
    long_error = long_error or ("压缩工具退出码 1：" + ("很长错误" * 40) if count else "")
    items = []
    logs = []
    lines = [f"压缩完成：成功 {max(0, 408 if count == 17 else 0)}，跳过 0，失败 {count}"]
    for index in range(count):
        message = long_error if index == 0 and long_error else f"失败原因 {index}"
        name = f"Fail-{index:03d}"
        items.append({
            "id": index + 1, "at": "12:00:00", "name": name, "kind": "error",
            "status": "failed", "size": None, "message": message, "can_open": False,
        })
        logs.append({"id": index + 1, "at": "12:00:00", "level": "ERROR", "message": f"{name} — {message}"})
        lines.append(f"失败：{name} — {message}")
    if not count:
        items.append({
            "id": 1, "at": "12:00:00", "name": "Keep-A", "kind": "skip",
            "status": "skipped", "size": 12, "message": "", "can_open": False,
        })
        logs.append({"id": 1, "at": "12:00:00", "level": "INFO", "message": "Keep-A 未变化"})
    progress = "正在压缩 12/425…" if running else "\n".join(lines)
    payload = {
        "stats": {
            "total": max(count, 1), "compressed": 0, "skipped": 0 if count else 1,
            "failed": count,
        },
        "items": items, "logs": logs, "progress": progress, "running": running,
        "page": 0, "pages": 1, "open_token": "",
    }
    _evaluate(window, f"renderArchive({json.dumps(payload, ensure_ascii=False)})")
    QTest.qWait(80)


def test_archive_log_state_matches_task_and_idle_is_compact(tmp_path: Path):
    """Running must not show idle placeholder; idle log must stay compact."""
    EVIDENCE.mkdir(parents=True, exist_ok=True)
    app, db, window = _seed_layout_window(tmp_path)
    window.resize(1280, 720)
    window.show()
    try:
        _wait(window, "typeof S!=='undefined' && S.assets.length>=1 && !!document.getElementById('custom-nav')")
        _evaluate(window, "document.getElementById('custom-nav').click()")
        _wait(window, "!document.getElementById('custom-space').hidden && !!document.getElementById('archive-start')")
        _evaluate(window, "refreshArchive = async () => {}; archivePulling = true; archiveEpoch = 1e15;")
        _evaluate(
            window,
            "renderArchive("
            + json.dumps(
                {
                    "stats": {"total": 0, "compressed": 0, "skipped": 0, "failed": 0},
                    "items": [],
                    "logs": [],
                    "progress": "",
                    "running": False,
                    "page": 0,
                    "pages": 1,
                    "open_token": "",
                },
                ensure_ascii=False,
            )
            + ")"
        )
        QTest.qWait(80)
        idle = json.loads(_evaluate(window, _LAYOUT_JS) or "{}")
        assert "error" not in idle, idle
        assert "尚未执行任务" in idle["logText"]
        assert idle["log"]["h"] <= 56, idle["log"]
        assert _evaluate(window, "document.querySelector('#custom-space .custom-log-panel').dataset.state") == "idle"
        assert window.grab().save(str(EVIDENCE / "idle-compact-1280.png"))

        _evaluate(
            window,
            "renderArchive("
            + json.dumps(
                {
                    "stats": {"total": 0, "compressed": 0, "skipped": 0, "failed": 0},
                    "items": [],
                    "logs": [],
                    "progress": "正在检查已注册 Mod…",
                    "running": True,
                    "page": 0,
                    "pages": 1,
                    "open_token": "",
                },
                ensure_ascii=False,
            )
            + ")"
        )
        QTest.qWait(80)
        running = json.loads(_evaluate(window, _LAYOUT_JS) or "{}")
        assert "error" not in running, running
        assert "尚未执行任务" not in running["logText"]
        assert "正在检查已注册 Mod" in running["logText"] or "正在等待日志" in running["logText"]
        assert _evaluate(window, "document.querySelector('#custom-space .custom-log-panel').dataset.state") == "running"
        assert running["log"]["h"] >= 56
        assert running["start"]["vis"]
        assert _evaluate(
            window,
            "(()=>{const r=document.getElementById('archive-format').getBoundingClientRect();"
            "const b=document.querySelector('#custom-space .custom-settings-body').getBoundingClientRect();"
            "return r.bottom<=b.bottom+1 && r.height>0;})()",
        )
        assert window.grab().save(str(EVIDENCE / "running-waiting-1280.png"))

        # Common settings visible at 1280 without requiring advanced open.
        assert _evaluate(window, "document.getElementById('archive-level').getBoundingClientRect().height > 0")
        assert _evaluate(window, "!!document.querySelector('#custom-space .archive-advanced')")
    finally:
        window.close()
        for _ in range(50):
            if not window.isVisible():
                break
            QTest.qWait(20)
        db.close()
        DatabaseManager.reset_instance()


def test_archive_failure_counts_keep_approved_layout(tmp_path: Path):
    EVIDENCE.mkdir(parents=True, exist_ok=True)
    app, db, window = _seed_layout_window(tmp_path)
    window.resize(1680, 980)
    window.show()
    try:
        _wait(window, "typeof S!=='undefined' && S.assets.length>=1 && !!document.getElementById('custom-nav')")
        _evaluate(window, "document.getElementById('custom-nav').click()")
        _wait(window, "!document.getElementById('custom-space').hidden && !!document.getElementById('archive-start')")
        _evaluate(window, "refreshArchive = async () => {}; archivePulling = true; archiveEpoch = 1e15;")
        long_error = "压缩工具退出码 1：" + ("很长错误" * 40)
        for count in (0, 1, 17, 100):
            _paint_failures(window, count, long_error=long_error if count else "")
            _evaluate(window, "archivePulling = true; archiveEpoch = 1e15;")
            geom = json.loads(_evaluate(window, _LAYOUT_JS) or "{}")
            assert "error" not in geom, geom
            _assert_archive_geometry(geom, failures=count, long_error=long_error if count else "")
            assert window.grab().save(str(EVIDENCE / f"fail-{count}-1680.png"))
        _paint_failures(window, 17, running=True)
        running = json.loads(_evaluate(window, _LAYOUT_JS) or "{}")
        assert "error" not in running, running
        _assert_archive_geometry(running, failures=17)
        assert running["progressText"] == "正在压缩 12/425…"
        assert window.grab().save(str(EVIDENCE / "running-17-1680.png"))
        window.resize(1100, 800)
        QTest.qWait(120)
        _paint_failures(window, 17, long_error=long_error)
        narrow = json.loads(_evaluate(window, _LAYOUT_JS) or "{}")
        assert "error" not in narrow, narrow
        _assert_archive_geometry(narrow, failures=17, long_error=long_error)
        assert window.grab().save(str(EVIDENCE / "fail-17-1100.png"))
        _evaluate(window, "document.querySelector('.archive-table-wrap').scrollTop = 80")
        _evaluate(window, "$('archive-log').scrollTop = 40")
        QTest.qWait(40)
        scrolled = json.loads(_evaluate(window, _LAYOUT_JS) or "{}")
        assert "error" not in scrolled, scrolled
        _assert_archive_geometry(scrolled, failures=17, long_error=long_error)
        assert window.grab().save(str(EVIDENCE / "fail-17-scrolled.png"))
        assert _evaluate(window, "document.getElementById('library-nav').getBoundingClientRect().height > 20")
        app.processEvents()
    finally:
        window.close()
        for _ in range(50):
            if not window.isVisible():
                break
            QTest.qWait(20)
        db.close()
        DatabaseManager.reset_instance()
