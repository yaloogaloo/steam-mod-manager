"""Render the bundled SMM game-first Cloud Backup V2 page using the real Qt WebEngine window."""
import json
import os
from pathlib import Path

import pytest
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication

from frontend.library_adapter import LibraryAdapter
from frontend.web_window import WebLibraryWindow
from tools.cover_visual_probe import evaluate, wait_until

from tests.test_cloud_backup import make_mod, worlds  # pytest fixture


@pytest.mark.parametrize('viewport', [(1280, 720), (1672, 941)])
def test_cloud_workspace_actual_render(worlds, viewport, tmp_path):
    source, _ = worlds
    uid, _, _ = make_mod(source, 'Synthetic test case', 'nexus',
                         {'long-original-package-with-multiple-sections.zip': b'Mod'})
    with source.db._conn:
        source.db._conn.execute('UPDATE mods SET display_name=? WHERE internal_id=?',
                                ('测试 Mod · Synthetic test case ' * 8, uid))
    app = QApplication.instance() or QApplication([])
    window = WebLibraryWindow(LibraryAdapter(source.db, writable=True), resources=source)
    window.resize(*viewport)
    window.show()
    try:
        wait_until(window, "typeof S!=='undefined' && !!S.snapshot")
        evaluate(window, "$('cloud-nav').click()")
        wait_until(window, "S.space==='cloud' && $('v2-mods-body').textContent.includes('Synthetic test case')")
        controller = window.bridge.cloud
        controller.connection = 'connected'
        controller.user = 'synthetic@example.test'
        controller.quota = {'limit': '10737418240', 'usage': '5368709120'}
        controller.root_id = 'synthetic'
        controller.account = 'fixture'
        evaluate(window, "refreshCloud(true)")
        wait_until(window, "$('v2-mods-body').querySelector('[data-v2-mod-backup]') !== null && !$('v2-btn-full').disabled")
        assert evaluate(window, "$('v2-kpi-local').textContent") == '1'
        assert evaluate(window, "$('v2-kpi-pending').textContent") == '1'
        assert evaluate(window, "$('v2-kpi-backed-up').textContent") == '0'
        assert evaluate(window, "$('v2-kpi-failed').textContent") == '0'
        # 3-row UI/UX invariants: single game switcher, circular coverage ring, no 3rd goto-tasks button,
        # contextual hidden #v2-backup-selected, 8-col Mod table, 4-col Task table, no nested v-scroll
        assert evaluate(window, "$('v2-game-select') === null && Boolean($('v2-game-title').textContent.trim()) && Boolean($('v2-game-sub').textContent.trim())")
        assert evaluate(window, "$('v2-btn-goto-tasks') === null && $('v2-compact-kpi') === null && $('v2-kpi-cloud-bytes') === null")
        assert evaluate(window, "$('v2-kpi-coverage-ring') !== null && $('v2-kpi-coverage-ring-text').textContent.trim() === '0%'")
        assert evaluate(window, "$('v2-backup-selected').hidden === true")
        assert evaluate(window, "$('cloud-usage').textContent.includes('/') && $('v2-storage-smm').textContent.trim() !== ''")
        assert evaluate(window, "$('v2-mods-table').querySelectorAll('thead th').length") == 8
        assert evaluate(window, "$('v2-task-table').querySelectorAll('thead th').length") == 4
        assert evaluate(window, "!$('v2-hero-card').hidden && $('cloud-ctrl-overview').classList.contains('is-active') && getComputedStyle($('cloud-ctrl-tasks')).visibility==='hidden' && getComputedStyle($('cloud-ctrl-tasks')).display!=='none'")
        assert evaluate(window, "$('v2-pause').hidden && $('v2-resume').hidden && $('v2-cancel').hidden && $('v2-retry-failed').hidden")
        assert evaluate(window, "(() => { const el = $('cloud-view-overview').querySelector('.cloud-table-scroll'); return getComputedStyle(el).maxHeight === 'none' && el.scrollHeight <= el.clientHeight + 1; })()")
        dpr = evaluate(window, 'window.devicePixelRatio')
        prefix = os.environ.get('SMM_CLOUD_UI_EVIDENCE')
        destination = Path(prefix) if prefix else tmp_path
        destination.mkdir(parents=True, exist_ok=True)
        for theme in ('dark', 'light'):
            controller.queue.prefs({'light_theme': theme == 'light'})
            evaluate(window, "refreshCloud(true)")
            wait_until(window, f"$('cloud-space').dataset.theme==={json.dumps(theme)}")
            QTest.qWait(400)
            metrics = json.loads(evaluate(window, """JSON.stringify({
                panel: $('cloud-space').getBoundingClientRect().height,
                scroll: $('cloud-view-overview').querySelector('.cloud-table-scroll').getBoundingClientRect().width,
                buttonWidths: [...$('v2-mods-body').querySelectorAll('[data-v2-mod-backup]')].map(b => [
                    b.getBoundingClientRect().width, b.scrollWidth, b.clientWidth,
                    b.getBoundingClientRect().right, $('cloud-view-overview').querySelector('.cloud-table-scroll').getBoundingClientRect().right
                ]),
                hidden: document.querySelector('.workspace').hidden,
                background: getComputedStyle($('app')).getPropertyValue('--bg').trim(),
                dpr: window.devicePixelRatio
            })"""))
            assert metrics['panel'] > 200 and metrics['scroll'] > 700
            assert metrics['hidden'] and len(metrics['buttonWidths']) == 1
            assert metrics['background'] == ('#f2f5f4' if theme == 'light' else '#151c20')
            assert all(width > 34 and scroll <= client and right < edge
                       for width, scroll, client, right, edge in metrics['buttonWidths'])
            filename = destination / f'{viewport[0]}x{viewport[1]}-{theme}-dpr{dpr}.png'
            frame = window.grab()
            pixels = frame.toImage()
            colors = {pixels.pixel(x, y) for x in range(10, pixels.width(), 13)
                      for y in range(10, pixels.height(), 13)}
            assert len(colors) > 20, 'Qt compositor captured a blank or unpainted frame'
            assert frame.save(str(filename))
            filename.with_suffix('.json').write_text(json.dumps(metrics, indent=2), encoding='utf-8')
        # Create a synthetic V2 batch so the Tasks tab renders live task rows
        batch_id = controller._v2_engine().store.create('fixture', 480, 'ui-render-req', mode='full')
        evaluate(window, "$('cloud-tab-tasks').click(); refreshCloud(true);")
        assert evaluate(window, "!$('cloud-view-tasks').hidden && $('cloud-view-overview').hidden && !$('v2-hero-card').hidden && $('cloud-ctrl-tasks').classList.contains('is-active') && getComputedStyle($('cloud-ctrl-overview')).visibility==='hidden'")
        wait_until(window, "$('v2-tasks-body').querySelector('progress') !== null && $('v2-task-live').hidden===false && $('v2-task-empty').hidden===true")
        assert evaluate(window, "$('v2-tasks-body').querySelectorAll('tr:not(.cloud-detail) td').length") == 4
        assert evaluate(window, "$('v2-tasks-tab-badge').textContent === '排队中'")
        assert evaluate(window, "!$('v2-pause').hidden && !$('v2-cancel').hidden && $('v2-resume').hidden")
        evaluate(window, "$('v2-tasks-body').querySelector('[data-v2-task-expand]').click()")
        assert evaluate(window, "$('v2-tasks-body').querySelector('tr.cloud-detail') !== null")
        QTest.qWait(130)
        assert window.grab().save(str(destination / f'{viewport[0]}x{viewport[1]}-tasks-dpr{dpr}.png'))
        evaluate(window, "$('cloud-tab-failed').click()")
        assert evaluate(window, "!$('cloud-view-failed').hidden && $('cloud-view-tasks').hidden")
        # Mark synthetic batch completed so History tab renders real batch tree + full-batch restore button
        with controller._v2_engine().store._connect() as conn:
            conn.execute("UPDATE backup_batches SET state = 'COMPLETED', finished_at = created_at + 1 WHERE batch_id = ?", (batch_id,))
            conn.execute("UPDATE backup_tasks SET task_state = 'COMPLETED', version_ref = 'ver-ui-1', archive_drive_id = 'drv-ui-1' WHERE batch_id = ?", (batch_id,))
        evaluate(window, "$('cloud-tab-history').click(); refreshCloud(true);")
        assert evaluate(window, "!$('cloud-view-history').hidden && $('cloud-view-failed').hidden")
        wait_until(window, "$('v2-history-batches').querySelector('[data-v2-restore-batch]') !== null")
        assert evaluate(window, "$('v2-history-batches').querySelectorAll('[data-v2-history-batch]').length") == 1
        assert evaluate(window, "$('v2-history-batches').querySelectorAll('[data-v2-restore]').length") == 1
        evaluate(window, "$('library-nav').click()")
        assert evaluate(window, "$('cloud-space').hidden && !document.querySelector('.workspace').hidden")
    finally:
        window.close()
        window.deleteLater()
        app.processEvents()
