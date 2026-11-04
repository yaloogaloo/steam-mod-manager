"""Batch Mod-type assignment must update every checked asset, including off-screen ones."""
import json
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from uuid import uuid4

import pytest
from PySide6.QtCore import QPoint, Qt
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication

from core.db_manager import DatabaseManager
from frontend.library_adapter import LibraryAdapter
from frontend.web_window import WebLibraryWindow
from services.business_resources import BusinessResources
from services.mod_type_catalog import ModTypeCatalog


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
      busy: S.busy, results: $('results') && $('results').textContent,
      count: $('selected-count') && $('selected-count').textContent,
      menu: $('batch-type-menu') && $('batch-type-menu').matches(':popover-open'),
      owner: $('batch-type-menu') && $('batch-type-menu').dataset.owner,
      trace: S.trace || null
    })""")))


def _mouse(window, point):
    QTest.mouseClick(
        window.view.focusProxy(), Qt.MouseButton.LeftButton, Qt.KeyboardModifier.NoModifier,
        QPoint(round(point['x']), round(point['y'])),
    )
    QTest.qWait(40)


def _seed(path: Path):
    db = DatabaseManager(path)
    db._conn.execute("INSERT INTO games(app_id,name,updated_at) VALUES(42,'Batch Game','2024-01-01'),(43,'Other Game','2024-01-01')")
    root = path.parent.parent / 'mod' / 'Batch Game'
    identities = []
    base = datetime(2024, 1, 1, tzinfo=timezone.utc)
    for index in range(10):
        identity = str(uuid4())
        folder = root / f'card-{index:02d}'
        info = folder / '.info'
        info.mkdir(parents=True)
        (info / 'metadata.json').write_text(json.dumps({
            'internal_id': identity, 'workspace_id': f'batch-{index:02d}', 'title': f'卡片 {index:02d}', 'marker': 'keep'
        }, ensure_ascii=False), encoding='utf-8')
        (info / 'internal_id').write_text(identity, encoding='utf-8')
        db._conn.execute(
            """INSERT INTO mods(mod_id,app_id,internal_id,workspace_id,title,updated_at,platform,deploy_status,
               local_size_bytes,local_size_status,last_known_path,favorite)
               VALUES(?,?,?,?,?,?,?,'not_deployed',0,'ok',?,0)""",
            (2000 + index, 42, identity, f'batch-{index:02d}', f'卡片 {index:02d}',
             (base + timedelta(days=index)).isoformat(), 'steam', str(folder)),
        )
        identities.append(identity)
    db._conn.execute(
        """INSERT INTO mod_tags(mod_id, tag_type, tag_value, created_at, updated_at)
           VALUES(2001,'user','保留标签','2024-01-01','2024-01-01')"""
    )
    db._conn.commit()
    catalog = ModTypeCatalog(path.parent / 'mod_types.json')
    catalog.reload()
    catalog.add_type(42, '装备')
    catalog.add_type(42, '服装')
    for index in range(12):
        catalog.add_type(42, f'类型{index:02d}')
    catalog.add_type(43, '另一游戏类型')
    return db, identities


@pytest.mark.timeout(180)
def test_seven_checked_mods_take_the_batch_type(tmp_path):
    app = QApplication.instance() or QApplication([])
    root = tmp_path / 'batch-seven'
    (root / 'data').mkdir(parents=True)
    db, identities = _seed(root / 'data' / 'library.db')
    resources = BusinessResources(root, db)
    window = WebLibraryWindow(LibraryAdapter(db, writable=True), resources=resources)
    window.resize(1280, 820)
    window.show()
    try:
        _wait(window, "typeof S!=='undefined'&&S.snapshot&&S.assets.length===10")
        _js(window, """
          S.trace = [];
          const original = rpc;
          rpc = function(op, args, writable) {
            S.trace.push({op: op, ids: args && args.internal_ids || null, one: args && args.internal_id || null, type_id: args && Object.prototype.hasOwnProperty.call(args, 'type_id') ? args.type_id : null});
            return original(op, args, writable);
          };
          inspect(S.rows.find(a => a.internal_id === %s));
        """ % json.dumps(identities[0]))
        _wait(window, "S.details&&S.details.internal_id===" + json.dumps(identities[0]))
        _js(window, """
          S.selected.clear();
          for (const id of %s) {
            const asset = S.rows.find(a => a.internal_id === id);
            const box = document.querySelector('.card[data-internal-id="' + id + '"] .check');
            if (box && !box.checked) box.click();
            else if (!S.selected.has(asset.token)) toggleSelection(asset.token);
          }
          const saved = $('viewport').scrollTop;
          $('viewport').scrollTop = 0;
          renderGrid();
          $('viewport').scrollTop = Math.max(saved, $('viewport').scrollHeight);
          renderGrid();
        """ % json.dumps(identities[:7]))
        _wait(window, "$('selected-count').textContent==='7 项已勾选' && S.selected.size===7")
        before = json.loads(_js(window, """JSON.stringify({
          scroll: $('viewport').scrollTop,
          order: S.rows.map(a => a.internal_id),
          current: S.current.internal_id,
          selected: S.assets.filter(a => S.selected.has(a.token)).map(a => a.internal_id)
        })"""))
        assert set(before['selected']) == set(identities[:7])
        assert before['current'] == identities[0]
        assert before['scroll'] > 0

        button = json.loads(_js(window, """JSON.stringify((() => {
          const rect = $('batch-type').getBoundingClientRect();
          return {x: rect.left + rect.width / 2, y: rect.top + rect.height / 2, text: $('batch-type').textContent};
        })())"""))
        assert button['text'] == '设置类型'
        _mouse(window, button)
        _wait(window, "$('batch-type-menu').matches(':popover-open') && !$('inspector-type-menu').matches(':popover-open')")
        probe = json.loads(_js(window, """JSON.stringify((() => {
          const menu = $('batch-type-menu');
          const action = $('inspector-type-action').getBoundingClientRect();
          const ax = action.left + action.width / 2, ay = action.top + action.height / 2;
          const under = document.elementFromPoint(ax, ay);
          const option = [...menu.querySelectorAll('[role=option]')].find(el => el.querySelector('span').textContent === '装备');
          const rect = option.getBoundingClientRect();
          const x = rect.left + rect.width / 2, y = rect.top + rect.height / 2;
          const hit = document.elementFromPoint(x, y);
          return {
            x, y, owner: menu.dataset.owner, labels: [...menu.querySelectorAll('[role=option] span:first-child')].map(el => el.textContent),
            hitId: hit && hit.id, hitRole: hit && hit.getAttribute('role'), hitText: hit && hit.textContent,
            underId: under && under.id, underRole: under && under.getAttribute('role'), underText: under && under.textContent,
            action: {x: ax, y: ay}
          };
        })())"""))
        assert probe['owner'] == 'batch', probe
        assert probe['labels'][1] == '装备'
        assert '另一游戏类型' not in probe['labels']
        assert probe['hitRole'] == 'option', probe
        _mouse(window, probe)
        _wait(window, "!$('batch-type-menu').matches(':popover-open')&&!$('inspector-type-menu').matches(':popover-open')&&!S.busy")
        trace = json.loads(_js(window, 'JSON.stringify(S.trace)'))
        typed = [item for item in trace if item['op'] in ('batch-type-set', 'type-set')]
        assert typed, trace
        assert typed[-1]['op'] == 'batch-type-set', typed
        assert set(typed[-1]['ids']) == set(identities[:7]), typed
        _wait(window, "S.assets.filter(a => %s.includes(a.internal_id)).every(a => a.type==='装备')" % json.dumps(identities[:7]))
        after = json.loads(_js(window, """JSON.stringify({
          scroll: $('viewport').scrollTop,
          order: S.rows.map(a => a.internal_id),
          current: S.current && S.current.internal_id,
          selected: S.selected.size,
          types: Object.fromEntries(S.assets.map(a => [a.internal_id, a.type])),
          inspector: $('inspector-type-action') && $('inspector-type-action').textContent
        })"""))
        assert after['order'] == before['order']
        assert after['scroll'] == before['scroll']
        assert after['current'] == identities[0]
        assert after['selected'] == 7
        assert [after['types'][identity] for identity in identities[:7]] == ['装备'] * 7
        assert [after['types'][identity] for identity in identities[7:]] == ['类型未知'] * 3
        assert '装备' in after['inspector']
        for index, identity in enumerate(identities):
            pk = db.find_mod_by_internal_id(identity)
            assert db.get_mod_type_id(pk) == (1 if index < 7 else None)
            folder = root / 'mod' / 'Batch Game' / f'card-{index:02d}' / '.info' / 'metadata.json'
            assert json.loads(folder.read_text(encoding='utf-8'))['marker'] == 'keep'
        assert db._conn.execute("SELECT tag_value FROM mod_tags WHERE mod_id=2001").fetchone()[0] == '保留标签'
        favorite, deploy_status = db._conn.execute('SELECT favorite, deploy_status FROM mods WHERE mod_id=2003').fetchone()
        assert favorite == 0 and deploy_status == 'not_deployed'

        _js(window, "$('viewport').scrollTop=0;renderGrid()")
        visible = json.loads(_js(window, "JSON.stringify([...document.querySelectorAll('.card')].map(card => card.querySelector('.type-label') ? card.querySelector('.type-label').textContent : ''))"))
        shown = [name for name in visible if name]
        assert shown
        assert set(shown) == {'装备'}

        _js(window, "$('game').value='43';$('game').dispatchEvent(new Event('change'))")
        _wait(window, "!$('refresh').disabled&&S.assets.length===0")
        _js(window, "$('game').value='42';$('game').dispatchEvent(new Event('change'))")
        _wait(window, "!$('refresh').disabled&&S.assets.length===10")
        persisted = json.loads(_js(window, "JSON.stringify(S.assets.filter(a => a.type==='装备').map(a => a.internal_id))"))
        assert set(persisted) == set(identities[:7])

        # Inspector A stays put while B/C/D are batch-typed, then a single edit touches only A.
        _js(window, "S.selected.clear();selectionUI();renderGrid();inspect(S.assets.find(a => a.internal_id===%s));" % json.dumps(identities[0]))
        _wait(window, "S.details&&S.details.internal_id===" + json.dumps(identities[0]))
        _js(window, """
          S.selected.clear();
          for (const id of %s) toggleSelection(S.assets.find(a => a.internal_id===id).token);
        """ % json.dumps(identities[1:4]))
        _wait(window, "S.selected.size===3 && $('selected-count').textContent==='3 项已勾选'")
        _js(window, "$('batch-type').click()")
        _wait(window, "$('batch-type-menu').dataset.owner==='batch' && !$('inspector-type-menu').matches(':popover-open')")
        _js(window, "document.querySelector('#batch-type-menu [data-value=\"2\"]').click()")
        _wait(window, "!S.busy&&S.assets.find(a => a.internal_id===%s).type==='服装'" % json.dumps(identities[1]))
        isolated = json.loads(_js(window, "JSON.stringify(Object.fromEntries(S.assets.map(a => [a.internal_id, a.type])))"))
        assert isolated[identities[0]] == '装备'
        assert [isolated[identity] for identity in identities[1:4]] == ['服装', '服装', '服装']
        _js(window, "$('inspector-type-action').click()")
        _wait(window, "$('inspector-type-menu').dataset.owner==='inspector'")
        _js(window, "document.querySelector('#inspector-type-menu [data-value=\"2\"]').click()")
        _wait(window, "!S.busy&&S.assets.find(a => a.internal_id===%s).type==='服装'" % json.dumps(identities[0]))
        final = [db.get_mod_type_id(db.find_mod_by_internal_id(identity)) for identity in identities[:4]]
        assert final == [2, 2, 2, 2]
        assert db.get_mod_type_id(db.find_mod_by_internal_id(identities[4])) == 1
        assert _js(window, 'S.current.internal_id') == identities[0]
    finally:
        window.close()
        QTest.qWait(30)
        db.close()


@pytest.mark.timeout(180)
def test_toolbar_type_menu_survives_an_inspector_type_request(tmp_path):
    """A late Inspector type response must not turn the toolbar action into a single-mod save."""
    app = QApplication.instance() or QApplication([])
    root = tmp_path / 'batch-race'
    (root / 'data').mkdir(parents=True)
    db, identities = _seed(root / 'data' / 'library.db')
    resources = BusinessResources(root, db)
    window = WebLibraryWindow(LibraryAdapter(db, writable=True), resources=resources)
    window.resize(1280, 820)
    window.show()
    try:
        _wait(window, "typeof S!=='undefined'&&S.assets.length===10")
        _js(window, "inspect(S.assets.find(a => a.internal_id===%s))" % json.dumps(identities[0]))
        _wait(window, "S.details&&$('inspector-type-action')")
        picked = identities[1:8]
        _js(window, """
          S.trace = [];
          S.allowType = false;
          S.releaseType = null;
          const original = rpc;
          rpc = function(op, args, writable) {
            S.trace.push(op);
            if (op === 'mod-types' && !S.allowType) {
              return new Promise(resolve => { S.releaseType = () => resolve(original(op, args, writable)); });
            }
            return original(op, args, writable);
          };
          S.selected.clear();
          for (const id of %s) toggleSelection(S.assets.find(a => a.internal_id===id).token);
          $('inspector-type-action').click();
        """ % json.dumps(picked))
        _wait(window, 'typeof S.releaseType==="function"')
        _js(window, "$('batch-type').click()")
        _wait(window, "$('batch-type-menu').matches(':popover-open')")
        _js(window, "S.allowType=true; S.releaseType(); drawInspector(S.current, S.details);")
        _wait(window, "$('batch-type-menu').matches(':popover-open') && !$('inspector-type-menu').matches(':popover-open')")
        assert _js(window, "$('batch-type-menu').dataset.owner") == 'batch'
        _js(window, "document.querySelector('#batch-type-menu [data-value=\"1\"]').click()")
        _wait(window, "!S.busy && S.assets.filter(a => %s.includes(a.internal_id)).every(a => a.type==='装备')" % json.dumps(picked))
        assert 'type-set' not in json.loads(_js(window, 'JSON.stringify(S.trace)'))
        assert _js(window, "S.assets.find(a => a.internal_id===%s).type" % json.dumps(identities[0])) != '装备'
        for index, identity in enumerate(identities):
            assert db.get_mod_type_id(db.find_mod_by_internal_id(identity)) == (1 if identity in picked else None)
        assert _js(window, 'S.current.internal_id') == identities[0]
        assert _js(window, 'S.selected.size') == 7
    finally:
        window.close()
        QTest.qWait(30)
        db.close()
