"""Render the bundled SMM cloud page using the real Qt WebEngine window."""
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
        wait_until(window, "S.space==='cloud' && $('cloud-assets-body').textContent.includes('Synthetic test case')")
        controller = window.bridge.cloud
        controller.connection = 'connected'
        controller.user = 'synthetic@example.test'
        controller.quota = {'limit': '10737418240', 'usage': '5368709120'}
        controller.root_id = 'synthetic'
        controller.account = 'fixture'
        wait_until(window, "$('cloud-assets-body').querySelector('[data-cloud-upload]') !== null")
        dpr = evaluate(window, 'window.devicePixelRatio')
        for theme in ('dark', 'light'):
            controller.queue.prefs({'light_theme': theme == 'light'})
            wait_until(window, f"$('cloud-space').dataset.theme==={json.dumps(theme)}")
            QTest.qWait(500)
            metrics = json.loads(evaluate(window, """JSON.stringify({
                panel: $('cloud-space').getBoundingClientRect().height,
                scroll: $('cloud-space').querySelector('.cloud-table-scroll').getBoundingClientRect().width,
                buttonWidths: [...$('cloud-assets-body').querySelectorAll('button')].map(b => [
                    b.getBoundingClientRect().width, b.scrollWidth, b.clientWidth,
                    b.getBoundingClientRect().right, $('cloud-space').querySelector('.cloud-table-scroll').getBoundingClientRect().right
                ]),
                hidden: document.querySelector('.workspace').hidden,
                background: getComputedStyle($('app')).getPropertyValue('--bg').trim(),
                dpr: window.devicePixelRatio
            })"""))
            assert metrics['panel'] > 200 and metrics['scroll'] > 700
            assert metrics['hidden'] and len(metrics['buttonWidths']) == 2
            assert metrics['background'] == ('#f2f5f4' if theme == 'light' else '#151c20')
            assert all(width > 34 and scroll <= client and right < edge
                       for width, scroll, client, right, edge in metrics['buttonWidths'])
            prefix = os.environ.get('SMM_CLOUD_UI_EVIDENCE')
            destination = Path(prefix) if prefix else tmp_path
            destination.mkdir(parents=True, exist_ok=True)
            filename = destination / f'{viewport[0]}x{viewport[1]}-{theme}-dpr{dpr}.png'
            frame = window.grab()
            pixels = frame.toImage()
            colors = {pixels.pixel(x, y) for x in range(10, pixels.width(), 13)
                      for y in range(10, pixels.height(), 13)}
            assert len(colors) > 20, 'Qt compositor captured a blank or unpainted frame'
            assert frame.save(str(filename))
            filename.with_suffix('.json').write_text(json.dumps(metrics, indent=2), encoding='utf-8')
        controller.queue.download('fixture', 'task-1', {'direction': 'download', 'id': 'fixture',
                                                       'name': 'Synthetic long download ZIP 测试.zip', 'size': 1000})
        controller.queue.status('fixture', 'task-1', status='downloading', progress=450)
        evaluate(window, "$('cloud-tab-tasks').click()")
        assert evaluate(window, "!$('cloud-view-tasks').hidden && $('cloud-view-assets').hidden")
        wait_until(window, "$('cloud-tasks-body').querySelector('progress')?.value===450")
        QTest.qWait(130)
        assert window.grab().save(str(destination / f'{viewport[0]}x{viewport[1]}-tasks-dpr{dpr}.png'))
        evaluate(window, "$('library-nav').click()")
        assert evaluate(window, "$('cloud-space').hidden && !document.querySelector('.workspace').hidden")
    finally:
        window.close()
        window.deleteLater()
        app.processEvents()

