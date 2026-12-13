"""Formal Qt: batch registration pins every new Mod, not only the last success."""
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


def _wait(window, code, rounds=800):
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
      summary: $('summary') && $('summary').textContent,
      epoch: S.epoch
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


def _make_batch(root: Path, names: list[str]) -> Path:
    root.mkdir(parents=True, exist_ok=True)
    for name in names:
        folder = root / name
        folder.mkdir(parents=True, exist_ok=True)
        (folder / "payload.pak").write_bytes(f"body-{name}".encode())
    return root


def _batch_register(
    window,
    resources,
    names: list[str],
    *,
    label: str,
    expect_added: int | None = None,
):
    before_count = int(_js(window, "S.assets.length"))
    added = len(names) if expect_added is None else int(expect_added)
    batch = _make_batch(resources.path("incoming") / label, names)
    resources.select_input(batch)
    _js(
        window,
        """
      openRegistration();
      $('local-platform').value='Other';
      updateLocalPlatform();
      setWizardInputMode('batch');
      $('import-source').value=%s;
      $('registration-next').click();
    """
        % json.dumps(str(batch)),
    )
    _wait(window, "$('registration-dialog').dataset.stage==='review'")
    _js(window, "$('registration-next').click()")
    _wait(window, "!$('registration-confirm').hidden&&$('registration-dialog').dataset.stage==='confirm'")
    candidates = json.loads(
        _js(
            window,
            "JSON.stringify((registrationDraft&&registrationDraft.preview&&registrationDraft.preview.batch_candidates)||[])",
        )
    )
    assert [c["name"] for c in candidates] == sorted(names, key=str.lower)
    _js(window, "$('registration-confirm').click()")
    _wait(window, "!$('registration-dialog').open&&!S.busy", rounds=2000)
    _wait(window, f"S.assets.length>={before_count + added}")
    return candidates


@pytest.mark.timeout(240)
def test_batch_registration_pins_all_new_mods_in_items_order(tmp_path, monkeypatch):
    app = QApplication.instance()
    if app is None:
        app = QApplication([])
    root = tmp_path / "batch-pin"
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
        """
            % json.dumps(middle),
        )
        _wait(window, "S.details&&S.details.internal_id===" + json.dumps(middle))
        QTest.qWait(80)
        before = _sample(window)
        assert before["current"] == middle
        assert before["scroll"] > 0
        assert set(before["order"]) == set(old_ids)

        _js(
            window,
            """
          for (const id of %s) {
            const asset = S.assets.find(a => a.internal_id === id);
            if (asset) toggleSelection(asset.token);
          }
        """
            % json.dumps([old_ids[0], old_ids[2]]),
        )
        _wait(window, "S.selected.size===2")
        before = _sample(window)

        # --- single URL registration: 1/1 pin ---
        _register_url(window, "Single-New", "https://example.org/mods/single-new")
        single = _sample(window)
        assert single["assets"] == OLD_COUNT + 1
        assert single["names"][0] == "Single-New"
        assert single["order"][1:] == before["order"]
        assert single["current"] == middle
        assert single["scroll"] == before["scroll"]
        assert set(single["selected"]) == {old_ids[0], old_ids[2]}
        single_id = single["order"][0]

        # --- batch 2/2 ---
        _batch_register(window, resources, ["Mod-A", "Mod-B"], label="batch-two")
        two = _sample(window)
        assert two["names"][:2] == ["Mod-A", "Mod-B"]
        assert two["order"][2] == single_id
        assert two["order"][3:] == before["order"]
        assert two["current"] == middle
        assert two["scroll"] == before["scroll"]
        assert set(two["selected"]) == {old_ids[0], old_ids[2]}
        # Full row order (including off-screen), not only painted cards.
        assert set(two["order"]) == set(
            json.loads(_js(window, "JSON.stringify(S.assets.map(a => a.internal_id))"))
        )

        # --- batch 5/5 ---
        five_names = [f"Pack-{i}" for i in range(5)]
        _batch_register(window, resources, five_names, label="batch-five")
        five = _sample(window)
        assert five["names"][:5] == sorted(five_names, key=str.lower)
        assert five["names"][5:7] == ["Mod-A", "Mod-B"]
        assert five["order"][7] == single_id
        assert five["order"][8:] == before["order"]
        assert five["current"] == middle
        assert five["scroll"] == before["scroll"]

        # --- consecutive batch ---
        _batch_register(window, resources, ["Zulu", "Alpha"], label="batch-next")
        nxt = _sample(window)
        assert nxt["names"][:2] == ["Alpha", "Zulu"]
        assert nxt["names"][2:7] == sorted(five_names, key=str.lower)
        assert nxt["order"][9] == single_id
        assert nxt["order"][10:] == before["order"]
        assert nxt["current"] == middle
        assert nxt["scroll"] == before["scroll"]
        order_after_batches = nxt["order"][:]

        # --- edit / refresh must not re-pin ---
        _js(window, "document.querySelector('[data-command=edit]').click()")
        _wait(window, "$('editor').open")
        _js(window, "$('edit-name').value='已编辑卡片';$('edit-name').dispatchEvent(new Event('input',{bubbles:true}));$('edit-form').requestSubmit()")
        _wait(window, "!$('editor').open&&!S.busy&&S.current&&S.current.name==='已编辑卡片'")
        edited = _sample(window)
        assert edited["order"] == order_after_batches
        assert edited["current"] == middle
        assert edited["scroll"] == before["scroll"]

        _js(window, "$('refresh').click()")
        _wait(window, "!$('refresh').disabled&&S.assets.length===" + str(len(order_after_batches)))
        refreshed = _sample(window)
        assert refreshed["order"] == order_after_batches
        assert refreshed["current"] == middle

        # --- partial failure ---
        from services.importers.other import OtherImporter

        original = OtherImporter.import_mod

        def fail_bad(self, **kwargs):
            if kwargs.get("title") == "Bad":
                raise OSError("forced batch item failure")
            return original(self, **kwargs)

        monkeypatch.setattr(OtherImporter, "import_mod", fail_bad)
        before_partial = _sample(window)
        _batch_register(
            window,
            resources,
            ["Good", "Bad", "Also"],
            label="batch-partial",
            expect_added=2,
        )
        partial = _sample(window)
        assert partial["names"][:2] == ["Also", "Good"]
        assert "Bad" not in partial["names"]
        assert partial["order"][2:] == before_partial["order"]
        assert partial["current"] == middle
        assert set(partial["selected"]) == {old_ids[0], old_ids[2]}
    finally:
        _release_library_window(window, db, app)


def _release_library_window(window, database, app):
    """Reuse the process QApplication and drop WebEngine and SQLite handles."""
    from PySide6.QtCore import QUrl
    application = app or QApplication.instance()
    if window is not None:
        try:
            window.hide()
        except RuntimeError:
            window = None
    if window is not None:
        page = getattr(window, "page", None)
        if page is not None:
            try:
                page.setUrl(QUrl("about:blank"))
            except RuntimeError:
                pass
        bridge = getattr(window, "bridge", None)
        if bridge is not None and application is not None:
            for _ in range(20):
                try:
                    idle = bool(bridge.shutdown())
                except RuntimeError:
                    idle = True
                application.processEvents()
                if idle:
                    break
                QTest.qWait(50)
        try:
            window.close()
            window.deleteLater()
        except RuntimeError:
            pass
    if application is not None:
        for _ in range(5):
            application.processEvents()
            QTest.qWait(10)
    if database is not None:
        database.close()
