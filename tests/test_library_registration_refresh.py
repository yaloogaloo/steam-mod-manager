"""A successful registration joins the current game list without a game switch."""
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

COUNT = 24


def _js(window, code):
    result = []
    window.page.runJavaScript(code, result.append)
    for _ in range(400):
        if result:
            return result[0]
        QTest.qWait(10)
        time.sleep(0.002)
    raise AssertionError('JavaScript callback timed out')


def _wait(window, code, rounds=800):
    for _ in range(rounds):
        if _js(window, 'Boolean(' + code + ')'):
            return
        QTest.qWait(10)
        time.sleep(0.002)
    raise AssertionError(code + ' :: ' + str(_js(window, """JSON.stringify({
      error: $('registration-error') && $('registration-error').textContent,
      dialog: $('registration-dialog') && $('registration-dialog').open,
      count: S.assets && S.assets.length,
      summary: $('summary') && $('summary').textContent,
      epoch: S.epoch
    })""")))


def _sample(window):
    return json.loads(_js(window, """JSON.stringify({
      scroll: $('viewport').scrollTop,
      order: S.rows.map(a => a.internal_id),
      names: S.rows.map(a => a.name),
      current: S.current && S.current.internal_id,
      assets: S.assets.length,
      summary: $('summary').textContent,
      all: $('all-count').textContent,
      matches: $('results').textContent
    })"""))


def _seed(path: Path):
    db = DatabaseManager(path)
    db._conn.execute("INSERT INTO games(app_id,name,updated_at) VALUES(42,'Browse Game','2024-01-01'),(43,'Other Game','2024-01-01')")
    base = datetime(2024, 1, 1, tzinfo=timezone.utc)
    identities = []
    middle = None
    for index in range(COUNT):
        identity = str(uuid4())
        stamp = (base + timedelta(days=index)).isoformat()
        db._conn.execute(
            """INSERT INTO mods(mod_id,app_id,internal_id,workspace_id,title,updated_at,platform,deploy_status,local_size_bytes,local_size_status)
               VALUES(?,?,?,?,?,?,?,'not_deployed',0,'ok')""",
            (1000 + index, 42, identity, f'browse-{index:02d}', f'稳定卡片 {index:02d}', stamp, 'steam'),
        )
        identities.append(identity)
        if index == 12:
            middle = identity
    db._conn.commit()
    return db, identities, middle


def _register(window, name, url):
    _js(window, """
      openRegistration();
      $('registration-platform').value='Other';
      $('registration-platform').onchange();
      $('registration-name').value=%s;
      $('registration-url').value=%s;
      $('import-form').requestSubmit();
    """ % (json.dumps(name), json.dumps(url)))
    _wait(window, "!$('registration-confirm').hidden&&!$('registration-preview').hidden")
    _js(window, "$('registration-confirm').click()")
    _wait(window, "!$('registration-dialog').open&&!S.busy")


@pytest.mark.timeout(180)
def test_registration_joins_the_open_library_without_reordering_it(tmp_path):
    app = QApplication.instance() or QApplication([])
    root = tmp_path / 'register-refresh'
    (root / 'data').mkdir(parents=True)
    (root / 'mod').mkdir()
    db, identities, middle = _seed(root / 'data' / 'library.db')
    resources = BusinessResources(root, db)
    window = WebLibraryWindow(LibraryAdapter(db, writable=True), resources=resources)
    window.resize(1100, 720)
    window.show()
    try:
        _wait(window, "typeof S!=='undefined'&&S.snapshot&&S.assets.length===" + str(COUNT))
        _js(window, """
          const index = S.rows.findIndex(a => a.internal_id === %s);
          const row = Math.floor(index / S.columns);
          $('viewport').scrollTop = Math.max(0, row * S.cell - S.cell);
          renderGrid();
          inspect(S.rows[index]);
        """ % json.dumps(middle))
        _wait(window, "S.details&&S.details.internal_id===" + json.dumps(middle))
        QTest.qWait(80)
        before = _sample(window)
        assert before['current'] == middle
        assert before['scroll'] > 0
        before_index = before['order'].index(middle)

        _register(window, '新注册甲', 'https://example.org/mods/fresh-a')
        first = _sample(window)
        assert first['assets'] == COUNT + 1
        assert first['all'] == str(COUNT + 1)
        assert first['order'][:-1] == before['order']
        assert first['order'][-1] not in identities
        assert first['names'][-1] == '新注册甲'
        assert first['current'] == middle
        assert first['scroll'] == before['scroll']
        assert abs(first['order'].index(middle) - before_index) == 0
        _js(window, "$('viewport').scrollTop=$('viewport').scrollHeight;renderGrid()")
        assert _js(window, "document.querySelector('.card.current')===null||document.querySelector('.card.current').dataset.internalId===" + json.dumps(middle))
        assert _js(window, "[...document.querySelectorAll('.card')].some(card=>card.querySelector('.card-title').textContent==='新注册甲')")
        _js(window, "$('viewport').scrollTop=%s;renderGrid()" % before['scroll'])
        created = first['order'][-1]
        assert db.find_mod_by_internal_id(created)

        _register(window, '新注册乙', 'https://example.org/mods/fresh-b')
        second = _sample(window)
        assert second['assets'] == COUNT + 2
        assert second['order'][:-2] == before['order']
        assert second['order'][-2:] != [created, created]
        assert second['names'][-2:] == ['新注册甲', '新注册乙']
        assert len(set(second['order'])) == COUNT + 2
        assert second['current'] == middle
        assert second['scroll'] == before['scroll']

        _js(window, "document.querySelector('[data-command=edit]').click()")
        _wait(window, "$('editor').open")
        _js(window, "$('edit-name').value='已编辑卡片';$('edit-form').requestSubmit()")
        _wait(window, "!$('editor').open&&!S.busy&&S.current&&S.current.name==='已编辑卡片'")
        edited = _sample(window)
        assert edited['order'] == second['order']
        assert edited['current'] == middle
        assert edited['scroll'] == before['scroll']
        assert edited['names'][edited['order'].index(middle)] == '已编辑卡片'

        _js(window, "$('search').value='新注册乙';filter()")
        filtered = _sample(window)
        assert filtered['names'] == ['新注册乙']
        assert filtered['assets'] == COUNT + 2
        _js(window, "$('search').value='不存在的筛选';filter()")
        hidden = _sample(window)
        assert hidden['names'] == []
        assert hidden['assets'] == COUNT + 2
        _js(window, "$('search').value='';filter()")
        restored = _sample(window)
        assert set(restored['order']) == set(second['order'])
        assert restored['names'][restored['order'].index(middle)] == '已编辑卡片'

        _js(window, "$('game').value='43';$('game').dispatchEvent(new Event('change'))")
        _wait(window, "!$('refresh').disabled&&S.assets.length===0")
        _js(window, "$('game').value='42';$('game').dispatchEvent(new Event('change'))")
        _wait(window, "!$('refresh').disabled&&S.assets.length===" + str(COUNT + 2))
        switched = _sample(window)
        assert created in switched['order']
        assert '新注册乙' in switched['names']
        assert switched['assets'] == COUNT + 2
    finally:
        window.bridge.shutdown()
        window.close()
        app.processEvents()
        db.close()
