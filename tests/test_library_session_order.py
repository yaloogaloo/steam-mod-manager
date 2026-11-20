"""Session order is the full game set. Filters must not drop new-registration pins."""
from __future__ import annotations

import json
import time
import zipfile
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

OLD_COUNT = 24


def _js(window, code):
    result = []
    window.page.runJavaScript(code, result.append)
    for _ in range(400):
        if result:
            return result[0]
        QTest.qWait(10)
        time.sleep(0.002)
    raise AssertionError("JavaScript callback timed out")


def _wait(window, code, rounds=1200):
    for _ in range(rounds):
        if _js(window, "Boolean(" + code + ")"):
            return
        QTest.qWait(10)
        time.sleep(0.002)
    raise AssertionError(
        code
        + " :: "
        + str(
            _js(
                window,
                """JSON.stringify({
      error: $('registration-error') && $('registration-error').textContent,
      dialog: $('registration-dialog') && $('registration-dialog').open,
      count: S.assets && S.assets.length,
      names: (S.rows||[]).slice(0,4).map(a=>a.name)
    })""",
            )
        )
    )


def _sample(window):
    return json.loads(
        _js(
            window,
            """JSON.stringify({
      scroll: $('viewport').scrollTop,
      order: S.rows.map(a => a.internal_id),
      names: S.rows.map(a => a.name),
      session: (S.sessionOrder || []).map(key => key.startsWith('id:') ? key.slice(3) : key),
      current: S.current && S.current.internal_id,
      selected: [...S.selected].map(token => {
        const asset = S.assets.find(a => a.token === token);
        return asset && asset.internal_id;
      }).filter(Boolean),
      assets: S.assets.length
    })""",
        )
    )


def _seed(path: Path):
    db = DatabaseManager(path)
    db._conn.execute(
        "INSERT INTO games(app_id,name,updated_at) VALUES(42,'Browse Game','2024-01-01')"
    )
    base = datetime(2024, 1, 1, tzinfo=timezone.utc)
    identities = []
    middle = None
    for index in range(OLD_COUNT):
        identity = str(uuid4())
        stamp = (base + timedelta(days=index)).isoformat()
        db._conn.execute(
            """INSERT INTO mods(mod_id,app_id,internal_id,workspace_id,title,updated_at,platform,deploy_status,local_size_bytes,local_size_status)
               VALUES(?,?,?,?,?,?,?,'not_deployed',0,'ok')""",
            (
                1000 + index,
                42,
                identity,
                f"browse-{index:02d}",
                f"稳定卡片 {index:02d}",
                stamp,
                "steam",
            ),
        )
        identities.append(identity)
        if index == 12:
            middle = identity
    db._conn.commit()
    ModTypeCatalog(path.parent / "mod_types.json").reload()
    return db, identities, middle


def _register_url(window, name, url):
    _js(
        window,
        """
      openRegistration();
      setWizardInputMode('url');
      $('registration-platform').value='Other';
      $('registration-platform').onchange();
      $('registration-name').value=%s;
      $('registration-url').value=%s;
      $('registration-next').click();
    """
        % (json.dumps(name), json.dumps(url)),
    )
    _wait(window, "$('registration-dialog').dataset.stage==='review'")
    _js(window, "$('registration-next').click()")
    _wait(window, "!$('registration-confirm').hidden&&$('registration-dialog').dataset.stage==='confirm'")
    _js(window, "$('registration-confirm').click()")
    _wait(window, "!$('registration-dialog').open&&!S.busy")


def _register_local(window, resources, kind: str, title: str, source: Path):
    resources.select_input(source if source.is_dir() else source.parent)
    mode = {"folder": "folder", "batch": "batch", "zip": "zip"}.get(kind, "folder")
    _js(
        window,
        """
      openRegistration();
      $('local-platform').value='Other';
      updateLocalPlatform();
      setWizardInputMode(%s);
      $('import-source').value=%s;
      $('import-title').value=%s;
      $('registration-next').click();
    """
        % (json.dumps(mode), json.dumps(str(source)), json.dumps(title)),
    )
    _wait(window, "$('registration-dialog').dataset.stage==='review'")
    _js(window, "$('registration-next').click()")
    _wait(window, "!$('registration-confirm').hidden&&$('registration-dialog').dataset.stage==='confirm'")
    _js(window, "$('registration-confirm').click()")
    _wait(window, "!$('registration-dialog').open&&!S.busy", rounds=2000)


@pytest.mark.timeout(240)
def test_filter_hides_new_mod_but_full_session_order_keeps_the_pin(tmp_path):
    app = QApplication.instance() or QApplication([])
    root = tmp_path / "session-order"
    (root / "data").mkdir(parents=True)
    (root / "mod").mkdir()
    (root / "incoming").mkdir()
    db, old_ids, middle = _seed(root / "data" / "library.db")
    resources = BusinessResources(root, db)
    window = WebLibraryWindow(LibraryAdapter(db, writable=True), resources=resources)
    window.resize(1100, 720)
    window.show()
    try:
        _wait(window, "typeof S!=='undefined'&&S.snapshot&&S.assets.length===" + str(OLD_COUNT))
        _js(
            window,
            """
          const index = S.rows.findIndex(a => a.internal_id === %s);
          const row = Math.floor(index / S.columns);
          $('viewport').scrollTop = Math.max(0, row * S.cell - S.cell);
          renderGrid();
          inspect(S.rows[index]);
          const asset = S.assets.find(a => a.internal_id === %s);
          if (asset) toggleSelection(asset.token);
        """
            % (json.dumps(middle), json.dumps(old_ids[1])),
        )
        _wait(window, "S.details&&S.details.internal_id===" + json.dumps(middle) + "&&S.selected.size===1")
        before = _sample(window)
        assert before["current"] == middle
        assert before["scroll"] > 0
        assert before["session"] == before["order"]
        assert set(before["session"]) == set(old_ids)

        _js(window, "$('search').value='稳定';filter()")
        filtered = _sample(window)
        assert filtered["names"] == before["names"]
        assert filtered["session"] == before["session"]
        assert filtered["current"] == middle
        probe = json.loads(
            _js(
                window,
                """
          (() => {
          const index = S.rows.findIndex(a => a.internal_id === %s);
          const row = Math.floor(index / S.columns);
          const viewport = $('viewport');
          viewport.scrollTop = Math.max(S.cell || 0, row * S.cell - S.cell);
          renderGrid();
          return JSON.stringify({
            cell: S.cell, columns: S.columns, index: index, row: row,
            scroll: viewport.scrollTop,
            height: viewport.scrollHeight, client: viewport.clientHeight
          });
          })()
        """
                % json.dumps(middle),
            )
        )
        assert probe["scroll"] > 0, probe
        parked = _sample(window)

        _register_url(window, "Hidden-New", "https://example.org/mods/hidden-new")
        hidden = _sample(window)
        assert hidden["assets"] == OLD_COUNT + 1
        assert "Hidden-New" not in hidden["names"]
        assert hidden["order"] == before["order"]
        assert hidden["session"][0] not in old_ids
        assert hidden["session"][1:] == before["session"]
        assert len(hidden["session"]) == len(set(hidden["session"])) == OLD_COUNT + 1
        assert hidden["current"] == middle
        assert hidden["scroll"] == parked["scroll"]
        assert hidden["selected"] == [old_ids[1]]
        hidden_id = hidden["session"][0]

        _js(window, "$('search').value='';filter()")
        cleared = _sample(window)
        assert cleared["names"][0] == "Hidden-New"
        assert cleared["order"][0] == hidden_id
        assert cleared["order"][1:] == before["order"]
        assert cleared["session"] == cleared["order"]
        assert cleared["current"] == middle

        folder = root / "incoming" / "LocalFolder"
        folder.mkdir(parents=True)
        (folder / "payload.pak").write_bytes(b"folder-body")
        _register_local(window, resources, "folder", "Local-Folder", folder)
        folded = _sample(window)
        assert folded["names"][0] == "Local-Folder"
        assert folded["names"][1] == "Hidden-New"
        assert folded["order"][2:] == before["order"]
        assert folded["current"] == middle
        assert folded["selected"] == [old_ids[1]]

        archive = root / "incoming" / "local-one.zip"
        with zipfile.ZipFile(archive, "w") as handle:
            handle.writestr("payload.pak", b"zip-body")
        _register_local(window, resources, "zip", "Local-Zip", archive)
        zipped = _sample(window)
        assert zipped["names"][0] == "Local-Zip"
        assert zipped["names"][1] == "Local-Folder"
        assert zipped["names"][2] == "Hidden-New"
        assert zipped["order"][3:] == before["order"]
        assert zipped["session"] == zipped["order"]
        assert len(zipped["session"]) == len(set(zipped["session"]))
        assert zipped["current"] == middle

        _register_url(window, "Hidden-New", "https://example.org/mods/hidden-new")
        duplicate = _sample(window)
        assert duplicate["assets"] == zipped["assets"]
        assert duplicate["order"] == zipped["order"]
        assert duplicate["session"] == zipped["session"]
        # Confirm on an existing identity is the explicit "查看已有 Mod" action.
        assert duplicate["current"] == hidden_id

        _js(window, "$('library-sort').value='name';$('library-sort').dispatchEvent(new Event('change'))")
        _wait(window, "S.rows.length===S.assets.length&&S.rows.every((a,i)=>a.sort_ranks.name===i)")
        by_name = _sample(window)
        assert by_name["scroll"] == 0
        assert by_name["names"] == sorted(by_name["names"], key=str.casefold)
        assert by_name["session"] == by_name["order"]
    finally:
        window.bridge.shutdown()
        window.close()
        app.processEvents()
        db.close()
