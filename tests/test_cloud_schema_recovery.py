"""Current-asset index must exist on open_existing libraries, and query failures keep the account."""
from __future__ import annotations

import sqlite3
from pathlib import Path

from core.db_manager import DatabaseManager
from services.business_resources import BusinessResources
from services.cloud_backup.controller import Controller, public_failure
from services.mutation_context import activate_test_context, reset_mutation_context


ROOT = Path(__file__).resolve().parents[1]
JS = (ROOT / 'frontend/web/cloud_backup.js').read_text(encoding='utf-8')
HOST = (ROOT / 'desktop/webview2_host/MainWindow.xaml.cs').read_text(encoding='utf-8')


def test_open_existing_gains_current_asset_and_batch_tables(tmp_path):
    root = tmp_path / 'lib'
    (root / 'data').mkdir(parents=True)
    (root / 'mod').mkdir()
    db_path = root / 'data' / 'mod_manager.db'
    token = activate_test_context([root])
    db = DatabaseManager(db_path)
    try:
        db._conn.execute('DROP TRIGGER IF EXISTS cloud_current_metadata_observed')
        db._conn.execute('DROP TABLE cloud_current_assets')
        db._conn.commit()
        db.close()
        DatabaseManager.reset_instance()
        reopened = DatabaseManager.open_existing(db_path, read_only=False)
        assert reopened._conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='cloud_current_assets'"
        ).fetchone() is None
        resources = BusinessResources(root, reopened)
        ctrl = Controller(resources)
        try:
            assert reopened._conn.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='cloud_current_assets'"
            ).fetchone() is not None
            assert (resources.path('data/cloud-backup') / 'scheduler-v2.sqlite3').is_file()
            ctrl.connection = 'connected'
            ctrl.user = 'keep@example.test'
            ctrl.account = 'acct'

            def boom(_args):
                raise sqlite3.OperationalError('no such table: cloud_current_assets')

            ctrl._v2_state = boom
            state = ctrl.state({})
            assert state['connection'] == 'connected'
            assert state['user'] == 'keep@example.test'
            assert 'no such table' not in state['v2']['error']
            assert 'sqlite' not in state['v2']['error'].casefold()
        finally:
            ctrl.stop()
            ctrl.idle(2)
            reopened.close()
    finally:
        reset_mutation_context(token)


def test_public_failure_hides_sqlite_text():
    assert 'no such table' not in public_failure(sqlite3.OperationalError('no such table: cloud_current_assets'))


def test_cloud_backup_script_updates_and_uploads_without_deleting_local_files():
    assert 'window.confirm' not in JS
    assert 'window.alert' not in JS
    assert 'migrate-current' not in JS
    assert 'startCurrentMigration' not in JS
    assert '迁移当前游戏资产' not in JS
    assert '才会清理 SMM 托管的本体文件' not in JS
    assert "cloudCommand('v2-create'" in JS
    assert '将全量打包并覆盖上传当前游戏的全部本地 Mod 归档，是否继续？' in JS
    assert '本地文件会保留' in JS
    assert "$('v2-btn-incremental').onclick = () => startV2Backup('update')" in JS
    assert "$('v2-btn-full').onclick = () => startV2Backup('upload')" in JS


def test_webview2_disables_browser_chrome():
    block = HOST.split('void ApplyHostBrowserPolicy()', 1)[1].split('async Task StartHostAsync()', 1)[0]
    for name in (
        'AreDefaultContextMenusEnabled = false',
        'IsGeneralAutofillEnabled = false',
        'AreBrowserAcceleratorKeysEnabled = false',
        'IsStatusBarEnabled = false',
    ):
        assert name in block
    assert 'CoreWebView2InitializationCompleted' in HOST
