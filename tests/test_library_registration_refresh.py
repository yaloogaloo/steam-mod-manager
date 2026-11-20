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
from services.mod_type_catalog import ModTypeCatalog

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
    db._conn.execute(
        """INSERT INTO mod_tags(mod_id, tag_type, tag_value, created_at, updated_at)
           VALUES(1000,'user','保留标签','2024-01-01','2024-01-01')"""
    )
    db._conn.commit()
    catalog = ModTypeCatalog(path.parent / 'mod_types.json')
    catalog.reload()
    catalog.add_type(42, '服装')
    catalog.add_type(43, '另一游戏类型')
    return db, identities, middle


def _register(window, name, url):
    _js(window, """
      openRegistration();
      setWizardInputMode('url');
      $('registration-platform').value='Other';
      $('registration-platform').onchange();
      $('registration-name').value=%s;
      $('registration-url').value=%s;
      $('registration-next').click();
    """ % (json.dumps(name), json.dumps(url)))
    _wait(window, "$('registration-dialog').dataset.stage==='review'")
    _js(window, "$('registration-next').click()")
    _wait(window, "!$('registration-confirm').hidden&&$('registration-dialog').dataset.stage==='confirm'")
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
        assert first['names'][0] == '新注册甲'
        assert first['order'][1:] == before['order']
        assert first['current'] == middle
        assert first['scroll'] == before['scroll']
        assert first['order'].index(middle) == before_index + 1
        _js(window, """
          const saved = $('viewport').scrollTop;
          $('viewport').scrollTop = 0;
          renderGrid();
          globalThis.topShowsNew = [...document.querySelectorAll('.card-title')].some(node => node.textContent === '新注册甲');
          $('viewport').scrollTop = saved;
          renderGrid();
        """)
        assert _js(window, 'globalThis.topShowsNew')
        assert _sample(window)['scroll'] == before['scroll']
        created = first['order'][0]
        assert db.find_mod_by_internal_id(created)

        _register(window, '新注册乙', 'https://example.org/mods/fresh-b')
        second = _sample(window)
        assert second['assets'] == COUNT + 2
        assert second['names'][:2] == ['新注册乙', '新注册甲']
        assert second['order'][2:] == before['order']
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

        _js(window, """
          for (const asset of S.rows.filter(row => row.name.startsWith('稳定卡片')).slice(0, 3)) {
            const box = document.querySelector('.card[data-internal-id="' + asset.internal_id + '"] .check');
            if (box) box.click();
            else toggleSelection(asset.token);
          }
        """)
        _wait(window, "$('batch-type') && !$('selection-tools').hidden && S.selected.size===3")
        picked = json.loads(_js(window, "JSON.stringify(S.assets.filter(a=>S.selected.has(a.token)).map(a=>a.internal_id))"))
        assert len(picked) == 3
        assert created not in picked
        assert all(name.startswith('稳定卡片') for name in json.loads(_js(window, "JSON.stringify(S.assets.filter(a=>S.selected.has(a.token)).map(a=>a.name))")))
        _js(window, "$('batch-type').click()")
        _wait(window, "$('batch-type-menu').matches(':popover-open')")
        labels = _js(window, "[...$('batch-type-menu').querySelectorAll('[role=option] span:first-child')].map(node=>node.textContent).join('|')")
        assert labels == '未设置类型|服装'
        _js(window, "document.querySelector('#batch-type-menu [data-value=\"1\"]').click()")
        _wait(window, "!$('batch-type-menu').matches(':popover-open')&&!S.busy&&S.assets.filter(a=>%s.includes(a.internal_id)).every(a=>a.type==='服装')" % json.dumps(picked))
        typed = _sample(window)
        assert typed['order'] == edited['order']
        assert typed['scroll'] == before['scroll']
        assert typed['current'] == middle
        assert _js(window, 'S.selected.size') == 3
        assert set(_js(window, "JSON.stringify(S.assets.filter(a=>a.type==='服装').map(a=>a.internal_id))") and json.loads(_js(window, "JSON.stringify(S.assets.filter(a=>a.type==='服装').map(a=>a.internal_id))"))) == set(picked)
        for identity in identities:
            pk = db.find_mod_by_internal_id(identity)
            info = db.get_mod_display_info(pk)
            assert info.type_id == (1 if identity in picked else None)
            assert info.favorite is False
            assert db._conn.execute('SELECT deploy_status FROM mods WHERE internal_id=?', (identity,)).fetchone()[0] == 'not_deployed'
        assert db._conn.execute("SELECT tag_value FROM mod_tags WHERE mod_id=1000").fetchone()[0] == '保留标签'
        assert db.get_mod_files(db.find_mod_by_internal_id(picked[0])).files == []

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
        assert set(json.loads(_js(window, "JSON.stringify(S.assets.filter(a=>a.type==='服装').map(a=>a.internal_id))"))) == set(picked)
    finally:
        window.bridge.shutdown()
        window.close()
        app.processEvents()
        db.close()
