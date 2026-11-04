"""Read-only acceptance: Workshop / offline / content-add result shapes vs registrationNewIds.

Does not re-test batch URL/folder/ZIP pin behavior already covered elsewhere.
Does not modify production source. Isolated library only.
"""
from __future__ import annotations

import json
import time
from datetime import datetime, timedelta, timezone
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


def _js(window, code):
    box = []
    window.page.runJavaScript(code, box.append)
    for _ in range(400):
        if box:
            return box[0]
        QTest.qWait(10)
        time.sleep(0.002)
    raise AssertionError(code)


def _wait(window, code, rounds=800):
    for _ in range(rounds):
        if _js(window, "Boolean(" + code + ")"):
            return
        QTest.qWait(10)
        time.sleep(0.002)
    raise AssertionError(code)


def _seed(path: Path):
    db = DatabaseManager(path)
    db._conn.execute(
        "INSERT INTO games(app_id,name,updated_at) VALUES(42,'Browse Game','2024-01-01')"
    )
    base = datetime(2024, 1, 1, tzinfo=timezone.utc)
    ids = []
    for index in range(6):
        identity = str(uuid4())
        db._conn.execute(
            """INSERT INTO mods(mod_id,app_id,internal_id,workspace_id,title,updated_at,platform,deploy_status,local_size_bytes,local_size_status)
               VALUES(?,?,?,?,?,?,?,'not_deployed',0,'ok')""",
            (
                2000 + index,
                42,
                identity,
                f"pin-{index:02d}",
                f"已有卡片 {index:02d}",
                (base + timedelta(days=index)).isoformat(),
                "steam",
            ),
        )
        ids.append(identity)
    db._conn.commit()
    ModTypeCatalog(path.parent / "mod_types.json").reload()
    return db, ids


@pytest.mark.timeout(120)
def test_workshop_offline_content_add_pin_shapes(tmp_path):
    app = QApplication.instance() or QApplication([])
    root = tmp_path / "pin-shapes"
    (root / "data").mkdir(parents=True)
    (root / "mod").mkdir()
    db, old_ids = _seed(root / "data" / "library.db")
    resources = BusinessResources(root, db)
    window = WebLibraryWindow(LibraryAdapter(db, writable=True), resources=resources)
    window.resize(1000, 700)
    window.show()
    try:
        _wait(window, "typeof registrationNewIds==='function'&&S.assets.length===6")
        previous = old_ids[:]
        shapes = json.loads(
            _js(
                window,
                """
          (() => {
            const previous = new Set(%s);
            const workshop = registrationNewIds(previous, {items: [
              {state:'success', internal_id:'new-w1'},
              {state:'updated', internal_id:%s},
              {state:'skipped', internal_id:%s},
              {state:'success', internal_id:'new-w2'},
              {state:'failed', internal_id:'failed-w'},
              {state:'success', internal_id:'new-w1'}
            ]});
            const offline = registrationNewIds(previous, {items: [
              {state:'success', internal_id:'new-o1'},
              {state:'skipped', internal_id:%s},
              {state:'success', internal_id:'new-o2'},
              {state:'failed', internal_id:'failed-o'}
            ]});
            const contentAdd = registrationNewIds(previous, {
              success:true, internal_id:%s, message:'已一次性补齐同一 Mod'
            });
            const duplicate = registrationNewIds(previous, {
              success:true, duplicate:true, internal_id:%s
            });
            return JSON.stringify({workshop, offline, contentAdd, duplicate});
          })()
        """
                % (
                    json.dumps(previous),
                    json.dumps(old_ids[0]),
                    json.dumps(old_ids[1]),
                    json.dumps(old_ids[2]),
                    json.dumps(old_ids[3]),
                    json.dumps(old_ids[4]),
                ),
            )
        )
        assert shapes["workshop"] == ["new-w1", "new-w2"]
        assert shapes["offline"] == ["new-o1", "new-o2"]
        assert shapes["contentAdd"] == []
        assert shapes["duplicate"] == []

        # Apply workshop pins into the live full session order without inventing UI.
        order_before = json.loads(_js(window, "JSON.stringify(S.sessionOrder)"))
        assert len(order_before) == 6
        _js(
            window,
            """
          const created = [
            {internal_id:'new-w1', token:'tok-w1', name:'W1', platform:'steam', sort_ranks:{mtime:0,name:0}},
            {internal_id:'new-w2', token:'tok-w2', name:'W2', platform:'steam', sort_ranks:{mtime:0,name:0}}
          ];
          S.assets = [...created, ...S.assets];
          S.pinnedNewIds = %s;
          filter();
        """
            % json.dumps(shapes["workshop"]),
        )
        after = json.loads(
            _js(
                window,
                """JSON.stringify({
            session: S.sessionOrder,
            names: S.rows.map(a => a.name),
            pinned: S.pinnedNewIds
          })""",
            )
        )
        assert after["session"][:2] == ["id:new-w1", "id:new-w2"]
        assert after["session"][2:] == order_before
        assert after["pinned"] in ([], None) or after["pinned"] == []
        assert after["names"][:2] == ["W1", "W2"]

        # content-add shaped empty pin must not move existing members.
        mid = old_ids[3]
        before_again = json.loads(_js(window, "JSON.stringify(S.sessionOrder)"))
        _js(
            window,
            """
          S.pinnedNewIds = registrationNewIds(new Set(S.assets.map(a => String(a.internal_id||''))), {
            success:true, internal_id:%s
          });
          filter();
        """
            % json.dumps(mid),
        )
        assert json.loads(_js(window, "JSON.stringify(S.sessionOrder)")) == before_again
        assert _js(window, "S.pinnedNewIds.length") == 0
    finally:
        window.bridge.shutdown()
        window.close()
        app.processEvents()
        db.close()
