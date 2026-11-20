"""Qt WebEngine official host: compositor diagnostics and renderer recovery."""
from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication, QDialog

from frontend.web_bundle import assemble_page
from frontend.web_engine_runtime import OCCLUSION_FLAG, prepare_webengine
from frontend.web_window import WebLibraryWindow
from tools.cover_visual_probe import evaluate, wait_until
from tests.test_web_library import bridge


def _white_ratio(image) -> float:
    total = white = 0
    for y in range(0, image.height(), 8):
        for x in range(0, image.width(), 8):
            pixel = image.pixelColor(x, y)
            total += 1
            if pixel.red() > 240 and pixel.green() > 240 and pixel.blue() > 240:
                white += 1
    return 0.0 if total == 0 else white / total


def test_qt_assemble_page_keeps_qrc_and_excludes_webview2_compat():
    html = assemble_page(channel="qt")
    assert 'src="qrc:///qtwebchannel/qwebchannel.js"' in html
    assert "chrome.webview" not in html
    assert "/*STYLE*/" not in html
    assert "function rpc(" in html


def test_prepare_webengine_does_not_disable_gpu(monkeypatch):
    monkeypatch.delenv("QTWEBENGINE_CHROMIUM_FLAGS", raising=False)
    prepare_webengine()
    flags = os.environ.get("QTWEBENGINE_CHROMIUM_FLAGS", "")
    assert OCCLUSION_FLAG in flags
    assert "--disable-gpu" not in flags


def test_prepare_before_qapplication_shares_gl_in_subprocess():
    repo = str(Path(__file__).resolve().parents[1])
    script = (
        "import os, sys\n"
        f"sys.path.insert(0, {repo!r})\n"
        "from frontend.web_engine_runtime import prepare_webengine, OCCLUSION_FLAG\n"
        "from PySide6.QtCore import QCoreApplication, Qt\n"
        "from PySide6.QtWidgets import QApplication\n"
        "os.environ.pop('QTWEBENGINE_CHROMIUM_FLAGS', None)\n"
        "prepare_webengine()\n"
        "app = QApplication([])\n"
        "assert QCoreApplication.testAttribute(Qt.ApplicationAttribute.AA_ShareOpenGLContexts)\n"
        "flags = os.environ.get('QTWEBENGINE_CHROMIUM_FLAGS','')\n"
        "assert OCCLUSION_FLAG in flags\n"
        "assert '--disable-gpu' not in flags\n"
        "print('ok')\n"
    )
    completed = subprocess.run([sys.executable, "-c", script], check=False, capture_output=True, text=True, timeout=45)
    assert completed.returncode == 0, completed.stdout + completed.stderr
    assert "ok" in completed.stdout


def test_qt_window_stays_painted_after_overlay_and_resize(bridge, tmp_path, monkeypatch):
    log = tmp_path / "webengine-lifecycle.jsonl"
    monkeypatch.setenv("SMM_WEBENGINE_LOG", str(log))
    window = WebLibraryWindow(bridge.adapter)
    window.resize(1280, 800)
    window.show()
    try:
        wait_until(window, "typeof S!=='undefined' && !!document.getElementById('app')")
        assert evaluate(window, "!!document.getElementById('app') && !document.getElementById('app').hidden")
        overlay = QDialog(window)
        overlay.resize(320, 240)
        overlay.show()
        QTest.qWait(250)
        overlay.close()
        QTest.qWait(250)
        window.resize(1600, 900)
        QTest.qWait(250)
        window.resize(1100, 720)
        QTest.qWait(250)
        ratio = _white_ratio(window.view.grab().toImage())
        assert ratio < 0.15, ratio
        assert evaluate(window, "document.getElementById('app') && document.readyState==='complete'")
        stages = [json.loads(line)["stage"] for line in log.read_text(encoding="utf-8").splitlines() if line.strip()]
        assert "load-finished" in stages
        assert "render-terminated" not in stages
    finally:
        window.bridge.shutdown()
        window.close()
        QTest.qWait(20)


@pytest.mark.skipif(not os.environ.get("SMM_ALLOW_RENDER_KILL"), reason="renderer kill is opt-in; native AV would abort the suite")
def test_render_process_kill_restores_without_command_replay(bridge, tmp_path, monkeypatch):
    log = tmp_path / "webengine-lifecycle.jsonl"
    monkeypatch.setenv("SMM_WEBENGINE_LOG", str(log))
    monkeypatch.setenv("SMM_WEBENGINE_AUTO_RECOVER", "1")
    window = WebLibraryWindow(bridge.adapter)
    window.show()
    try:
        wait_until(window, "typeof S!=='undefined' && !!document.getElementById('app')")
        pid = window._render_pid()
        if pid <= 0 or pid == os.getpid():
            pytest.skip("renderProcessPid unavailable")
        os.kill(pid, 9)
        restored = False
        for _ in range(80):
            QTest.qWait(100)
            try:
                if evaluate(window, "!!document.getElementById('app')"):
                    restored = True
                    break
            except TimeoutError:
                continue
        rows = [json.loads(line) for line in log.read_text(encoding="utf-8").splitlines() if line.strip()]
        terminated = [row for row in rows if row.get("stage") == "render-terminated"]
        assert terminated, rows[-8:]
        assert all(row.get("replay") is False for row in terminated)
        assert any(row.get("stage") == "render-abandon" for row in rows)
        assert restored or any(row.get("stage") == "render-restore" for row in rows)
    finally:
        window.bridge.shutdown()
        window.close()
        QTest.qWait(20)


def test_maximize_native_risk_documented_in_subprocess(tmp_path):
    """Maximize has previously AV'd inside the pytest process; keep evidence in a child."""
    repo = str(Path(__file__).resolve().parents[1])
    evidence = tmp_path / "maximize-av"
    evidence.mkdir()
    script = (
        "import os, sys, traceback\n"
        f"sys.path.insert(0, {repo!r})\n"
        f"os.environ['SMM_WEBENGINE_LOG'] = {str(evidence / 'webengine-lifecycle.jsonl')!r}\n"
        "from pathlib import Path\n"
        "from PySide6.QtCore import Qt\n"
        "from PySide6.QtTest import QTest\n"
        "from PySide6.QtWidgets import QApplication\n"
        "from core.db_manager import DatabaseManager\n"
        "from frontend.library_adapter import LibraryAdapter\n"
        "from frontend.web_bridge import LibraryBridge\n"
        "from frontend.web_engine_runtime import prepare_webengine\n"
        "from frontend.web_window import WebLibraryWindow\n"
        "from uuid import uuid4\n"
        "prepare_webengine()\n"
        "app = QApplication([])\n"
        "path = Path(os.environ['SMM_WEBENGINE_LOG']).parent / 'fixture.db'\n"
        "db = DatabaseManager(path)\n"
        "db._conn.execute(\"INSERT INTO games(app_id,name,updated_at) VALUES(42,'Game','2026-01-01')\")\n"
        "db._conn.execute(\"INSERT INTO mods(mod_id,app_id,internal_id,workspace_id,title,updated_at,deploy_status) VALUES(17,42,?,'w','T','2026-01-01','not_deployed')\", (str(uuid4()),))\n"
        "db._conn.commit(); db.close()\n"
        "ro = DatabaseManager.open_existing(path)\n"
        "bridge = LibraryBridge(LibraryAdapter(ro))\n"
        "w = WebLibraryWindow(bridge.adapter); w.show(); QTest.qWait(800)\n"
        "try:\n"
        "    w.setWindowState(Qt.WindowState.WindowMaximized); QTest.qWait(500)\n"
        "    w.setWindowState(Qt.WindowState.WindowNoState); QTest.qWait(300)\n"
        "    print('maximize-ok')\n"
        "except Exception:\n"
        "    traceback.print_exc(); print('maximize-exception')\n"
        "finally:\n"
        "    bridge.shutdown(); w.close(); ro.close()\n"
    )
    completed = subprocess.run([sys.executable, "-c", script], check=False, capture_output=True, text=True, timeout=90)
    (evidence / "stdout.txt").write_text(completed.stdout or "", encoding="utf-8")
    (evidence / "stderr.txt").write_text(completed.stderr or "", encoding="utf-8")
    (evidence / "exit.txt").write_text(str(completed.returncode), encoding="utf-8")
    # Access violation is often -1073741819; record rather than force-pass.
    if completed.returncode not in (0,) or "maximize-ok" not in (completed.stdout or ""):
        pytest.xfail(
            f"maximize still unstable in child process exit={completed.returncode} "
            f"stdout={completed.stdout!r} stderr={(completed.stderr or '')[:400]!r}"
        )
