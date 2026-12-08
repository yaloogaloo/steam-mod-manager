"""The editor saves one Mod draft with game-scoped type validation."""
import json
import sqlite3

import pytest
from PySide6.QtWidgets import QApplication

from frontend.library_adapter import LibraryAdapter
from frontend.web_bridge import LibraryBridge
from tools.wh3_deploy_validation import APP_ID, initialize


def test_editor_commits_all_fields_and_rolls_back_a_failed_write(tmp_path, monkeypatch):
    app = QApplication.instance() or QApplication([])
    resources, folder, workshop_file, identity = initialize(tmp_path / 'editor')
    db = resources.db
    bridge = LibraryBridge(LibraryAdapter(db, writable=True), resources=resources)
    mod_id = identity.mod_id
    try:
        with resources.bind():
            db.add_mod_tag(mod_id, 'category', '保留标签')
            db.update_mod_user_metadata(mod_id, {'favorite': True})
        snapshot = bridge.execute('library', {'game': APP_ID})
        item = snapshot['assets'][0]
        context = {'game': str(APP_ID), 'snapshot': snapshot['snapshot'],
                   'token': item['token'], 'internal_id': identity.internal_id}
        catalog = bridge.execute('mod-types', context)
        catalog = bridge.execute_command('type-create', {
            **context, 'version': catalog['version'], 'name': '验收类型',
        })
        type_id = next(row['type_id'] for row in catalog['types'] if row['name'] == '验收类型')
        custom_path = tmp_path / 'test-deploy-target'
        custom_path.mkdir()
        bridge._custom_paths[identity.internal_id] = str(custom_path.resolve())
        fields = {'display_name': '编辑后名称', 'custom_description': '用户描述', 'user_notes': '个人备注',
                  'source_url': 'https://example.com/mod', 'platform': 'other',
                  'custom_deploy_path': str(custom_path.resolve()), 'type_id': type_id}
        command = {**context, 'fields': fields, 'type_version': catalog['version']}
        sidecar = folder / '.info/metadata.json'
        before = sidecar.read_bytes()

        with pytest.raises(RuntimeError, match='类型目录已变化'):
            bridge.execute_command('metadata-save', {**command, 'type_version': 'old'})
        with pytest.raises(ValueError, match='类型不存在'):
            bridge.execute_command('metadata-save', {**command, 'fields': {**fields, 'type_id': True}})
        with db._conn:
            db._conn.execute("""CREATE TEMP TRIGGER editor_fail BEFORE UPDATE OF user_override_fields ON mods
                                BEGIN SELECT RAISE(ABORT, 'simulated write failure'); END""")
        with pytest.raises(sqlite3.IntegrityError, match='simulated write failure'):
            bridge.execute_command('metadata-save', command)
        assert db.get_mod_type_id(mod_id) is None
        assert db.get_mod_display_info(mod_id).user_display_name != fields['display_name']
        assert sidecar.read_bytes() == before
        with db._conn:
            db._conn.execute('DROP TRIGGER editor_fail')

        assert bridge.execute_command('metadata-save', command)['success']
        with sqlite3.connect(db.db_path) as reopened:
            reopened.row_factory = sqlite3.Row
            row = reopened.execute('SELECT * FROM mods WHERE mod_id=?', (mod_id,)).fetchone()
            assert tuple(row[key] for key in ('internal_id', 'workspace_id', 'app_id', 'external_id')) == (
                identity.internal_id, identity.workspace_id, APP_ID, '902100',
            )
            for key, value in fields.items():
                assert row[key] == value
            assert row['favorite'] == 1 and row['last_known_path'] == str(folder)
        projected = json.loads(sidecar.read_text(encoding='utf-8'))
        assert projected['display_name'] == fields['display_name']
        assert projected['internal_id'] == identity.internal_id
        assert db.get_category_tags(mod_id) == ['保留标签']
        assert db.get_mod_deploy_info(mod_id).deploy_status == 'not_deployed'
        assert not list(custom_path.iterdir())
        assert workshop_file.read_bytes() == b'WORKSHOP-ORIGINAL'
        assert (folder / 'library-only.pack').read_bytes() == b'LIBRARY-PRESERVE'

        # The DB remains authoritative if the existing sidecar projection fails.
        monkeypatch.setattr('services.info_sidecar.write_sidecar_for_mod', lambda *args, **kwargs: None)
        result = bridge.execute_command('metadata-save', {**command, 'fields': {**fields, 'type_id': None}})
        assert result['success'] and '归档元数据同步失败' in result['message']
        assert db.get_mod_type_id(mod_id) is None
        bridge.execute_command('type-set', {**context, 'version': catalog['version'], 'type_id': type_id})
        assert db.get_mod_type_id(mod_id) == type_id
    finally:
        bridge.shutdown()
        db.close()
