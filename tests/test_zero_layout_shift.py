"""Main workspace anchors must not move when inline status copy appears or disappears.

The document under test is the WebView2 frontend bundle. The harness is the
in-process Qt WebEngine window that loads that same HTML, CSS and script.
"""
from __future__ import annotations

from pathlib import Path
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication

from frontend.library_adapter import LibraryAdapter
from frontend.web_window import WebLibraryWindow
from tools.cover_visual_probe import evaluate, wait_until

from tests.test_cloud_backup import make_mod, worlds  # pytest fixture


PAGES = (
    ('library-nav', "!document.querySelector('.workspace').hidden",
     ['#summary', '.browse-tabs', '#grid']),
    ('deployment-nav', "!$('deployment-space').hidden",
     ['.deployment-heading', '#deployment-list']),
    ('acquisition-nav', "!$('acquisition-space').hidden",
     ['#sync-form', '#acquisition-tasks']),
    ('cloud-nav', "S.space==='cloud' && !$('cloud-space').hidden",
     ['.cloud-row1', '.cloud-row2', '#v2-mods-table thead']),
)

STRESS = r"""
(() => {
  const long = '布局偏移探测'.repeat(24);
  const results = $('results');
  results.hidden = false;
  results.textContent = '操作失败：' + long;
  $('acquisition-message').textContent = '操作失败：' + long;
  $('sync-note').textContent = long;
  $('snapshot-status').hidden = false;
  $('snapshot-status').textContent = '读取失败：' + long;
  $('order-save-status').dataset.state = 'error';
  $('order-save-status').textContent = '保存失败 ' + long;
  $('cloud-client-status').textContent = long;
  $('cloud-worker-status').textContent = long;
  for (const id of ['v2-global-slot-banner', 'v2-pipeline-strip', 'v2-restore-feedback']) {
    const node = $(id);
    node.hidden = false;
    node.textContent = long;
  }
  $('settings-error').textContent = '保存失败：' + long;
  $('edit-error').hidden = false;
  $('edit-error').textContent = '保存失败：' + long;
  return true;
})()
"""


def _tops(window, selectors):
    script = "JSON.stringify([" + ",".join(
        f"(document.querySelector({sel!r})||{{getBoundingClientRect:()=>({{top:null}})}}).getBoundingClientRect().top"
        for sel in selectors
    ) + "])"
    import json
    values = json.loads(evaluate(window, script))
    assert all(value is not None for value in values), selectors
    return [round(float(value), 2) for value in values]


def _stable_tops(window, selectors):
    last = None
    for _ in range(30):
        current = _tops(window, selectors)
        if current == last:
            return current
        last = current
        QTest.qWait(40)
    return last


def test_status_toggles_do_not_shift_workspace_anchors(worlds):
    source, _ = worlds
    make_mod(source, 'Shift Probe', 'nexus', {'a.bin': b'abc'})
    app = QApplication.instance() or QApplication([])
    window = WebLibraryWindow(LibraryAdapter(source.db, writable=True), resources=source)
    window.resize(1280, 720)
    window.show()
    try:
        wait_until(window, "typeof S!=='undefined' && !!S.snapshot && !!document.querySelector('#grid')")
        assert evaluate(window, "document.getElementById('cloud-disconnected-banner')===null")
        assert evaluate(window, "document.getElementById('cloud-error-banner')===null")
        for nav, ready, anchors in PAGES:
            evaluate(window, f"$({nav!r}).click()")
            wait_until(window, ready)
            before = _stable_tops(window, anchors)
            evaluate(window, STRESS)
            after = _tops(window, anchors)
            assert after == before, (nav, list(zip(anchors, before, after)))
            if nav == 'acquisition-nav':
                acquire_top = _tops(window, ['#acquisition-tasks'])
                for key in ('changes', 'interrupted', 'running'):
                    evaluate(window, f"document.querySelector('[data-acq-filter=\"{key}\"]').click()")
                    QTest.qWait(40)
                    assert _tops(window, ['#acquisition-tasks']) == acquire_top, key
                import json
                controls = ['#sync-game-settings', '#acq-register-menu', '#sync-foot', '.acq-primary-row']
                idle = json.loads(evaluate(window, r"""
(() => {
  const form = $('sync-form');
  form.dataset.workshop = '1';
  paintSyncStart({workshop_enabled:true, sync_allowed:true, live:null, tasks:[], checkpoint:null});
  const box = document.querySelector('.acq-hero-actions').getBoundingClientRect();
  const tops = (selectors) => selectors.map(sel => {
    const node = document.querySelector(sel);
    return node ? Math.round(node.getBoundingClientRect().top * 100) / 100 : null;
  });
  const progress = $('sync-progress').getBoundingClientRect();
  return JSON.stringify({
    tops: tops(['#sync-game-settings', '#acq-register-menu', '#sync-foot', '.acq-primary-row']),
    height: Math.round(box.height * 100) / 100,
    progressHeight: progress.height,
    progressDisplay: getComputedStyle($('sync-progress')).display
  });
})()
"""))
                running = json.loads(evaluate(window, r"""
(() => {
  paintSyncStart({
    workshop_enabled:true, sync_allowed:true,
    live:{paused:false, stats:{subscribed:566, due:5, done:3, skipped:198}, items:[{id:'1', state:'waiting'}]},
    tasks:[{state:'running', percent:40}], checkpoint:null
  });
  const box = document.querySelector('.acq-hero-actions').getBoundingClientRect();
  const tops = ['#sync-game-settings', '#acq-register-menu', '#sync-foot', '.acq-primary-row'].map(sel => {
    const node = document.querySelector(sel);
    return node ? Math.round(node.getBoundingClientRect().top * 100) / 100 : null;
  });
  const progress = $('sync-progress').getBoundingClientRect();
  const summary = syncStatusLine('syncing', {subscribed:566, done:3, skipped:198, due:5}, {});
  $('sync-foot-summary').textContent = summary;
  return JSON.stringify({
    tops, height: Math.round(box.height * 100) / 100,
    progressHeight: progress.height,
    progressDisplay: getComputedStyle($('sync-progress')).display,
    syncing: $('sync-form').classList.contains('is-syncing'),
    summary
  });
})()
"""))
                assert idle['tops'] == running['tops'], (idle, running)
                assert idle['height'] == running['height'], (idle, running)
                assert running['progressDisplay'] == 'block'
                assert running['progressHeight'] == 2
                assert idle['progressHeight'] == 2
                assert running['syncing'] is True
                assert running['summary'].startswith('正在同步：已完成')
                settled = json.loads(evaluate(window, r"""
(() => {
  paintSyncStart({workshop_enabled:true, sync_allowed:true, live:null, tasks:[], checkpoint:{state:'done'}});
  const summary = syncStatusLine('idle', {}, parseSyncSummary('共扫描 1 项 · 快速跳过 1 项未变化 · 新增/更新 0 项 · 耗时 1.20s'));
  $('sync-foot-summary').textContent = summary;
  const box = document.querySelector('.acq-hero-actions').getBoundingClientRect();
  const tops = ['#sync-game-settings', '#acq-register-menu', '#sync-foot', '.acq-primary-row'].map(sel => {
    const node = document.querySelector(sel);
    return node ? Math.round(node.getBoundingClientRect().top * 100) / 100 : null;
  });
  return JSON.stringify({tops, height: Math.round(box.height * 100) / 100, summary});
})()
"""))
                assert settled['tops'] == idle['tops'], (idle, settled)
                assert settled['height'] == idle['height']
                assert settled['summary'].startswith('上次同步：耗时')
                assert controls == ['#sync-game-settings', '#acq-register-menu', '#sync-foot', '.acq-primary-row']
        chrome = ['.cloud-row1', '.cloud-row2', '.cloud-row3-bar']
        evaluate(window, "$('cloud-nav').click()")
        wait_until(window, "S.space==='cloud' && !$('cloud-space').hidden")
        chrome_top = _tops(window, chrome)
        wait_until(window, "!!$('v2-history-batches').querySelector('.cloud-history-empty-state')")
        for tab in ('tasks', 'failed', 'history', 'overview'):
            evaluate(window, f"$('cloud-tab-{tab}').click()")
            wait_until(window, f"!$('cloud-view-{tab}').hidden")
            assert _tops(window, chrome) == chrome_top, tab
        import json
        geometry = json.loads(evaluate(window, r"""
(() => {
      for (const id of ['v2-global-slot-banner', 'v2-pipeline-strip', 'v2-restore-feedback']) $(id).hidden = true;
      const tabs = ['overview', 'tasks', 'failed', 'history'];
  const barHeights = [];
  const slotHeights = [];
  const sheetTops = [];
  const historyLeft = [];
  let detached = false;
  let displayNone = false;
  let visibilityOpen = false;
  for (const tab of tabs) {
    $('cloud-tab-' + tab).click();
    const bar = document.querySelector('.cloud-row3-bar').getBoundingClientRect();
    const slot = document.querySelector('.cloud-row3-controls').getBoundingClientRect();
    const history = $('cloud-tab-history');
    const sheet = [...document.querySelectorAll('#cloud-view-' + tab + ' .cloud-tab-sheet')]
      .find(el => el.getClientRects().length);
    barHeights.push(Math.round(bar.height));
    slotHeights.push(Math.round(slot.height));
    sheetTops.push(sheet ? Math.round(sheet.getBoundingClientRect().top * 100) / 100 : null);
    historyLeft.push(Math.round(history.getBoundingClientRect().left * 100) / 100);
    if (!history.parentElement.classList.contains('cloud-subtabs')) detached = true;
    if (history.parentElement.classList.contains('cloud-row3-controls')) detached = true;
    for (const group of document.querySelectorAll('.cloud-ctrl-group:not(.is-active)')) {
      const style = getComputedStyle(group);
      if (style.display === 'none') displayNone = true;
      if (style.visibility !== 'hidden') visibilityOpen = true;
    }
  }
  const localBox = $('v2-history-batches').getBoundingClientRect();
  const remoteBox = document.querySelector('.cloud-history-remote').getBoundingClientRect();
  return JSON.stringify({barHeights, slotHeights, sheetTops, historyLeft, detached, displayNone, visibilityOpen,
    emptyVisible: !$('v2-task-empty').hidden && $('v2-task-live').hidden,
    pageText: $('v2-task-page-info').textContent,
    cardHidden: $('v2-task-live').hidden,
    historyGap: Math.round((remoteBox.top - localBox.bottom) * 100) / 100,
    restoreHeight: $('v2-restore-feedback').getBoundingClientRect().height,
    historyEmpty: !!$('v2-history-batches').querySelector('.cloud-history-empty-state')});
})()
"""))
        assert geometry['barHeights'] == [44, 44, 44, 44], geometry
        assert geometry['slotHeights'] == [44, 44, 44, 44], geometry
        assert geometry['sheetTops'][0] is not None
        assert geometry['sheetTops'] == [geometry['sheetTops'][0]] * 4, geometry
        assert geometry['historyLeft'] == [geometry['historyLeft'][0]] * 4, geometry
        assert geometry['detached'] is False
        assert geometry['displayNone'] is False
        assert geometry['visibilityOpen'] is False
        assert geometry['emptyVisible'] is True
        assert geometry['pageText'] == ''
        assert geometry['cardHidden'] is True
        assert geometry['historyEmpty'] is True
        assert geometry['restoreHeight'] == 0
        assert 0 <= geometry['historyGap'] <= 16, geometry
        assert evaluate(window, "document.querySelector('.cloud-history-tree-head')===null")
        assert evaluate(window, "$('v2-failed-summary').hidden===true")
        evaluate(window, "$('cloud-tab-tasks').click()")
        wait_until(window, "!$('cloud-view-tasks').hidden")
        task_anchors = ['#v2-task-table thead', '.cloud-row2']
        before = _stable_tops(window, task_anchors)
        evaluate(window, STRESS)
        assert _tops(window, task_anchors) == before
        evaluate(window, "$('cloud-tab-history').click()")
        wait_until(window, "!$('cloud-view-history').hidden")
        history_anchors = ['#v2-history-batches', '.cloud-row2']
        before = _stable_tops(window, history_anchors)
        evaluate(window, STRESS)
        assert _tops(window, history_anchors) == before
        evaluate(window, "$('snapshot-tab').click()")
        wait_until(window, "!$('snapshot-view').hidden")
        snap_anchors = ['#snapshot-list', '.deployment-heading']
        before = _stable_tops(window, snap_anchors)
        evaluate(window, STRESS)
        assert _tops(window, snap_anchors) == before
        grid_before = _tops(window, ['#grid'])
        evaluate(window, "$('app-settings').click()")
        wait_until(window, "!!$('app-settings-dialog').open")
        settings_box = json.loads(evaluate(window, r"""
(() => {
  const dialog = $('app-settings-dialog');
  const tabs = ['general', 'cloud', 'paths', 'backup', 'developer'];
  const heights = [];
  const tops = [];
  let progress = 0;
  for (const tab of tabs) {
    document.querySelector('[data-settings-tab="' + tab + '"]').click();
    const box = dialog.getBoundingClientRect();
    heights.push(Math.round(box.height));
    tops.push(Math.round(box.top));
    if (tab === 'cloud') progress = Math.round($('settings-sync-progress').getBoundingClientRect().height);
  }
  return JSON.stringify({heights, tops, progress});
})()
"""))
        assert len(set(settings_box['heights'])) == 1, settings_box
        assert len(set(settings_box['tops'])) == 1, settings_box
        assert settings_box['progress'] == 96, settings_box
        assert _tops(window, ['#grid']) == grid_before
        evaluate(window, "$('app-settings-dialog').close()")
    finally:
        window.close()
        window.deleteLater()
        app.processEvents()


def test_fixed_slot_contract_is_present():
    root = Path(__file__).resolve().parents[1]
    css = (root / 'frontend/web/style.css').read_text(encoding='utf-8')
    html = (root / 'frontend/web/index.html').read_text(encoding='utf-8')
    assert 'data-settings-panel="cloud"' in html
    assert '.settings-progress' in css and 'height: 96px' in css
    cloud = (root / 'frontend/web/cloud_backup.css').read_text(encoding='utf-8')
    assert 'height: 28px' in css
    assert '#snapshot-status' in css and 'height: 0' in css
    assert 'smm-flow-exempt' in cloud
    assert 'cloud-history-empty-state' in cloud
    assert '#v2-global-slot-banner[hidden]' not in cloud
