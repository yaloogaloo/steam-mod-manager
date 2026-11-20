"""Safety of Qt renderer recovery: no command replay, orphan request cleanup."""
from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path
from uuid import uuid4

import pytest
from PySide6.QtWidgets import QApplication

from core.db_manager import DatabaseManager
from frontend.library_adapter import LibraryAdapter
from frontend.web_bridge import LibraryBridge
from frontend.web_engine_runtime import OCCLUSION_FLAG, prepare_webengine


def _bridge(tmp_path):
    QApplication.instance() or QApplication([])
    path = tmp_path / "fixture.db"
    db = DatabaseManager(path)
    db._conn.execute("INSERT INTO games(app_id,name,updated_at) VALUES(42,'Game','2026-01-01')")
    db._conn.execute(
        "INSERT INTO mods(mod_id,app_id,internal_id,workspace_id,title,updated_at,local_size_bytes,"
        "local_size_status,type_id,deploy_status) VALUES(17,42,?,'external-17','Title','2026-01-01',0,'ok',3,'not_deployed')",
        (str(uuid4()),),
    )
    db._conn.commit()
    db.close()
    ro = DatabaseManager.open_existing(path)
    return LibraryBridge(LibraryAdapter(ro)), ro


def test_abandon_clears_orphan_requests_without_replay(tmp_path):
    bridge, db = _bridge(tmp_path)
    try:
        with bridge._lock:
            bridge._requests.update({"r1", "r2", "r3"})
            before = bridge._generation
        result = bridge.abandon_frontend_session(reason="unit")
        assert result["abandoned_requests"] == 3
        assert result["replay"] is False
        assert result["generation_bumped"] is True
        with bridge._lock:
            assert bridge._requests == set()
            assert bridge._generation == before + 1
    finally:
        assert bridge.shutdown()
        db.close()


def test_abandon_keeps_generation_while_busy(tmp_path):
    bridge, db = _bridge(tmp_path)
    try:
        with bridge._lock:
            bridge._requests.add("orphan")
            bridge._busy.add("internal-busy")
            before = bridge._generation
        result = bridge.abandon_frontend_session(reason="busy-unit")
        assert result["abandoned_requests"] == 1
        assert result["busy"] == ["internal-busy"]
        assert result["generation_bumped"] is False
        assert result["replay"] is False
        with bridge._lock:
            assert bridge._requests == set()
            assert bridge._generation == before
            assert "internal-busy" in bridge._busy
    finally:
        with bridge._lock:
            bridge._busy.clear()
        assert bridge.shutdown()
        db.close()


def test_chromium_flags_and_share_gl_before_qapplication():
    repo = str(Path(__file__).resolve().parents[1])
    script = (
        "import os, sys\n"
        f"sys.path.insert(0, {repo!r})\n"
        "from frontend.web_engine_runtime import prepare_webengine, OCCLUSION_FLAG\n"
        "from PySide6.QtCore import QCoreApplication, Qt\n"
        "from PySide6.QtWidgets import QApplication\n"
        "os.environ.pop('QTWEBENGINE_CHROMIUM_FLAGS', None)\n"
        "assert QCoreApplication.instance() is None\n"
        "prepare_webengine()\n"
        "assert OCCLUSION_FLAG in os.environ.get('QTWEBENGINE_CHROMIUM_FLAGS','')\n"
        "assert '--disable-gpu' not in os.environ.get('QTWEBENGINE_CHROMIUM_FLAGS','')\n"
        "assert QCoreApplication.testAttribute(Qt.ApplicationAttribute.AA_ShareOpenGLContexts)\n"
        "app = QApplication([])\n"
        "assert QCoreApplication.testAttribute(Qt.ApplicationAttribute.AA_ShareOpenGLContexts)\n"
        "print(os.environ['QTWEBENGINE_CHROMIUM_FLAGS'])\n"
        "print('ok')\n"
    )
    completed = subprocess.run([sys.executable, "-c", script], check=False, capture_output=True, text=True, timeout=45)
    assert completed.returncode == 0, completed.stdout + completed.stderr
    assert OCCLUSION_FLAG in completed.stdout
    assert "ok" in completed.stdout


def test_controlled_restore_requires_confirm_by_default():
    text = Path("frontend/web_window.py").read_text(encoding="utf-8")
    assert "abandon_frontend_session" in text
    assert "QMessageBox" in text
    assert "SMM_WEBENGINE_AUTO_RECOVER" in text
    assert "commands are not replayed" in text
    assert "self.view.setHtml(self._page_html" in text
