"""Other-source Inspector file list, deploy checkbox, and per-file notes.

Isolated library only. Screenshots go to ``_tmp/agent_runs/other-file-management``.
"""
import json
import time
import zipfile
from pathlib import Path

import pytest
from PySide6.QtCore import QRect
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication

from core.db_manager import DatabaseManager
from core.game_info import GameInfo
from core.mod_platform import (
    FILE_ROLE_NEXUS_MAIN,
    FILE_ROLE_NEXUS_OPTIONAL,
    FILE_TYPE_MAIN,
    FILE_TYPE_OPTIONAL,
    PLATFORM_NEXUS,
    PLATFORM_OTHER,
    SOURCE_TYPE_NEXUS,
    SOURCE_TYPE_OTHER,
    ModFileEntry,
    ModFilesBundle,
)
from frontend.library_adapter import LibraryAdapter
from frontend.web_window import WebLibraryWindow
from services.business_resources import BusinessResources
from services.importers.source_files import is_directory_content_unit
from tests.helpers.identity import create_test_mod_identity, prove_managed_folder


APP_ID = 424244
GAMMA = 'Gamma-Extra-archive-with-a-very-long-file-name-that-must-ellipsis.zip'
EVIDENCE = Path(__file__).resolve().parents[1] / '_tmp' / 'agent_runs' / 'other-file-management'
LONG_NOTE = '这是一段很长的文件说明，用来确认说明不会撑破 Inspector，悬停可以查看完整内容。'


def _zip(path: Path, name: str, payload: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(path, 'w') as archive:
        archive.writestr(name, payload.encode('utf-8'))


def _entry(filename: str, *, role: str, source: str, selected: bool, category: str = '', description: str = '', file_id: str = '') -> ModFileEntry:
    meta = {'category': category} if category else {}
    if description:
        meta['description'] = description
    return ModFileEntry(
        id=file_id or filename,
        filename=filename,
        path=filename,
        file_role=role,
        source_type=source,
        type=FILE_TYPE_MAIN if role == FILE_ROLE_NEXUS_MAIN else FILE_TYPE_OPTIONAL,
        selected_for_deploy=selected,
        enabled=selected,
        metadata=meta,
    )


def _seed(root: Path):
    (root / 'data').mkdir(parents=True)
    (root / 'config').mkdir()
    library = root / 'mod' / 'OtherGame'
    library.mkdir(parents=True)
    game = root / 'games' / 'OtherGame'
    mods = game / 'mods'
    mods.mkdir(parents=True)
    capabilities = Path(__file__).resolve().parents[1] / 'config' / 'game_capabilities.json'
    (root / 'config' / 'game_capabilities.json').write_bytes(capabilities.read_bytes())
    db = DatabaseManager(root / 'data' / 'mod_manager.db')
    db.upsert_game(GameInfo(app_id=APP_ID, name='Other Game', folder_name='OtherGame'))
    db.update_game_deploy_config(
        APP_ID, name='Other Game', install_path=str(game), mod_path=str(mods), deploy_type='folder_copy',
    )
    handles: dict[str, str] = {}

    pack = library / 'OtherPack'
    pack.mkdir()
    _zip(pack / 'Alpha-Main.zip', 'alpha.txt', 'ALPHA')
    _zip(pack / 'Beta-Pack.zip', 'beta.txt', 'BETA')
    _zip(pack / GAMMA, 'gamma.txt', 'GAMMA')
    created = create_test_mod_identity(
        db, platform=PLATFORM_OTHER, title='OtherPack', external_id='other-pack',
        app_id=APP_ID, game_name='Other Game',
    )
    prove_managed_folder(
        db, pack, handle=created.mod_id, title='OtherPack', app_id=APP_ID,
        game_name='Other Game', platform=PLATFORM_OTHER,
    )
    db.update_mod_user_metadata(created.mod_id, {'custom_description': 'PACK-DESC-KEEP'})
    db.add_category_tag(created.mod_id, '保留标签')
    db.set_mod_type_id(created.mod_id, 7)
    handles['pack'] = str(created.mod_id)

    loose = library / 'OtherLoose'
    loose.mkdir()
    (loose / 'module.pak').write_bytes(b'PAK')
    (loose / 'extra.dll').write_bytes(b'DLL')
    (loose / 'config.json').write_text('{"k":1}', encoding='utf-8')
    (loose / 'preview.png').write_bytes(b'PNG')
    created = create_test_mod_identity(
        db, platform=PLATFORM_OTHER, title='OtherLoose', external_id='other-loose',
        app_id=APP_ID, game_name='Other Game',
    )
    prove_managed_folder(
        db, loose, handle=created.mod_id, title='OtherLoose', app_id=APP_ID,
        game_name='Other Game', platform=PLATFORM_OTHER,
    )
    handles['loose'] = str(created.mod_id)

    legacy = library / 'OtherLegacy'
    legacy.mkdir()
    _zip(legacy / 'Legacy-A.zip', 'legacy-a.txt', 'LEGACY-A')
    _zip(legacy / 'Legacy-B.zip', 'legacy-b.txt', 'LEGACY-B')
    _zip(legacy / 'Legacy-C.zip', 'legacy-c.txt', 'LEGACY-C')
    created = create_test_mod_identity(
        db, platform=PLATFORM_OTHER, title='OtherLegacy', external_id='other-legacy',
        app_id=APP_ID, game_name='Other Game',
    )
    prove_managed_folder(
        db, legacy, handle=created.mod_id, title='OtherLegacy', app_id=APP_ID,
        game_name='Other Game', platform=PLATFORM_OTHER,
    )
    db.set_mod_files(created.mod_id, ModFilesBundle(files=[
        _entry('Legacy-A.zip', role='unknown', source=SOURCE_TYPE_OTHER, selected=True, description='历史说明保持', file_id='legacy-a'),
        _entry('Legacy-B.zip', role='unknown', source=SOURCE_TYPE_OTHER, selected=True, file_id='legacy-b'),
        _entry('Legacy-C.zip', role='unknown', source=SOURCE_TYPE_OTHER, selected=False, file_id='legacy-c'),
    ]))
    db.update_mod_user_metadata(created.mod_id, {'custom_description': 'LEGACY-DESC-KEEP'})
    handles['legacy'] = str(created.mod_id)

    nexus = library / 'NexusSample'
    nexus.mkdir()
    _zip(nexus / 'Main-1.zip', 'main-1.txt', 'MAIN-1')
    _zip(nexus / 'Optional-Voice.zip', 'voice.txt', 'VOICE')
    created = create_test_mod_identity(
        db, platform=PLATFORM_NEXUS, title='NexusSample', external_id='42424402',
        app_id=APP_ID, game_name='Other Game', source_url='https://www.nexusmods.com/othergame/mods/42424402',
    )
    prove_managed_folder(
        db, nexus, handle=created.mod_id, title='NexusSample', app_id=APP_ID,
        game_name='Other Game', platform=PLATFORM_NEXUS,
    )
    db.set_mod_files(created.mod_id, ModFilesBundle(files=[
        _entry('Main-1.zip', role=FILE_ROLE_NEXUS_MAIN, source=SOURCE_TYPE_NEXUS, selected=True, category='Main', description='主体文件说明'),
        _entry('Optional-Voice.zip', role=FILE_ROLE_NEXUS_OPTIONAL, source=SOURCE_TYPE_NEXUS, selected=False, category='Optional'),
    ]))
    handles['nexus'] = str(created.mod_id)
    return BusinessResources(root, db), handles, mods, loose


def _evaluate(window, script):
    result = []
    window.page.runJavaScript(script, result.append)
    for _ in range(150):
        if result:
            return result[0]
        QTest.qWait(20)
    raise AssertionError('JavaScript callback timed out')


def _wait(window, condition: str, rounds: int = 400) -> None:
    for _ in range(rounds):
        if _evaluate(window, condition):
            return
        time.sleep(0.01)
        QTest.qWait(20)
    state = _evaluate(window, "JSON.stringify({busy:S.busy,status:($('inspector-files-status')||{}).textContent,results:$('results').textContent,name:S.current?.name})")
    raise AssertionError(condition + ' :: ' + str(state))


def _open(window, name: str) -> None:
    _evaluate(window, f"inspect(S.assets.find(a=>a.name==={json.dumps(name)}))")
    _wait(window, f"!!S.details && S.current?.name==={json.dumps(name)}", rounds=800)


def _files(window) -> None:
    _evaluate(window, "if (!$('inspector-files') || $('inspector-files').hidden) $('inspector-file-toggle').click()")
    _wait(window, "!$('inspector-files').hidden && document.querySelector('#inspector-section-title .inspector-section-label').textContent==='文件管理'")


def _row(name: str, script: str) -> str:
    return (
        "(()=>{const row=[...document.querySelectorAll('.inspector-file-row')]"
        f".find(r=>r.dataset.fileName==={json.dumps(name)});{script}}})()"
    )


def _toggle(window, name: str) -> None:
    _evaluate(window, _row(name, "row.querySelector('[data-file-select]').click();"))
    _wait(window, "!S.busy && !($('inspector-files-status') && $('inspector-files-status').textContent)")


def _note(window, name: str, value: str) -> None:
    _evaluate(window, _row(name, "row.querySelector('[data-file-note]').click();"))
    _wait(window, "!!document.querySelector('#inspector-files textarea')")
    _evaluate(window, "document.querySelector('#inspector-files textarea').value=" + json.dumps(value))
    _evaluate(window, "document.querySelector('[data-file-note-save]').click()")
    _wait(window, "!S.busy && !document.querySelector('#inspector-files textarea')")


def _shot(window, name: str) -> None:
    EVIDENCE.mkdir(parents=True, exist_ok=True)
    window.view.grab().save(str(EVIDENCE / f'{name}-window.png'))
    rect = json.loads(_evaluate(window, "JSON.stringify($('inspector').getBoundingClientRect())"))
    pixmap = window.view.grab()
    ratio = window.devicePixelRatioF()
    cropped = pixmap.copy(QRect(
        round(rect['x'] * ratio), round(rect['y'] * ratio),
        max(1, round(rect['width'] * ratio)), max(1, round(rect['height'] * ratio)),
    ))
    cropped.save(str(EVIDENCE / f'{name}.png'))


def _command(window, action: str) -> None:
    assert _evaluate(window, f"!document.querySelector('[data-command={action}]').disabled"), _evaluate(
        window, f"document.querySelector('[data-command={action}]')?.title || 'missing {action}'",
    )
    _evaluate(window, f"document.querySelector('[data-command={action}]').click()")
    _wait(window, f"!S.busy && $('results').textContent==='操作成功'", rounds=800)


def _bundle(resources, handle: str) -> dict:
    return {entry.filename: entry for entry in resources.db.get_mod_files(handle).files}


@pytest.mark.timeout(240)
def test_other_source_file_management_and_deploy_selection(tmp_path):
    resources, handles, mods, loose_folder = _seed(tmp_path / 'business')
    legacy_before = {entry.filename: entry for entry in resources.db.get_mod_files(handles['legacy']).files}
    assert resources.db.get_mod_files(handles['pack']).files == []
    assert resources.db.get_mod_files(handles['loose']).files == []
    app = QApplication.instance() or QApplication([])
    window = WebLibraryWindow(LibraryAdapter(resources.db, writable=True), resources=resources)
    window.resize(1440, 860)
    window.show()
    try:
        _wait(window, 'typeof S!=="undefined" && S.assets.length===4', rounds=800)

        _open(window, 'OtherLegacy')
        _files(window)
        assert _evaluate(window, "document.querySelector('#inspector-section-title .inspector-file-count').textContent==='(3)'")
        assert _evaluate(window, "!document.querySelector('#inspector-files .inspector-file-type')")
        assert _evaluate(window, "document.querySelectorAll('#inspector-files [data-file-note]').length===3")
        assert _evaluate(window, _row('Legacy-A.zip', "const note=row.closest('.inspector-file').querySelector('.inspector-file-note');return row.querySelector('[data-file-select]').checked && note.textContent==='历史说明保持';"))
        assert _evaluate(window, _row('Legacy-C.zip', "return !row.querySelector('[data-file-select]').checked && !row.closest('.inspector-file').querySelector('.inspector-file-note');"))
        legacy_after = _bundle(resources, handles['legacy'])
        assert [legacy_after[name].id for name in ('Legacy-A.zip', 'Legacy-B.zip', 'Legacy-C.zip')] == ['legacy-a', 'legacy-b', 'legacy-c']
        assert legacy_after['Legacy-A.zip'].id == legacy_before['Legacy-A.zip'].id
        assert (legacy_after['Legacy-A.zip'].metadata or {}).get('description') == '历史说明保持'
        assert legacy_after['Legacy-C.zip'].selected_for_deploy is False
        assert resources.db.get_mod_display_info(handles['legacy']).custom_description == 'LEGACY-DESC-KEEP'

        _open(window, 'OtherPack')
        assert _evaluate(window, "$('inspector-description').textContent.includes('PACK-DESC-KEEP')")
        footer = _evaluate(window, "JSON.stringify(document.querySelector('.inspector-footer').getBoundingClientRect())")
        _files(window)
        assert _evaluate(window, "JSON.stringify(document.querySelector('.inspector-footer').getBoundingClientRect())") == footer
        assert _evaluate(window, "document.querySelector('#inspector-section-title .inspector-file-count').textContent==='(3)'")
        assert _evaluate(window, "!document.querySelector('#inspector-files .inspector-file-type')")
        assert _evaluate(window, "document.querySelectorAll('.inspector-file-row').length===3")
        assert _evaluate(window, _row('Alpha-Main.zip', "return row.querySelector('[data-file-select]').checked && !row.closest('.inspector-file').querySelector('.inspector-file-note');"))
        assert _evaluate(window, _row('Beta-Pack.zip', "return !row.querySelector('[data-file-select]').checked;"))
        assert _evaluate(window, _row(GAMMA, "return row.querySelector('.inspector-file-name').scrollWidth>row.querySelector('.inspector-file-name').clientWidth && row.querySelector('.inspector-file-name').title===row.dataset.fileName;"))
        _shot(window, 'other-pack-files')
        _toggle(window, 'Beta-Pack.zip')
        _note(window, 'Alpha-Main.zip', '主体文件')
        _note(window, 'Beta-Pack.zip', '可选资源')
        _note(window, GAMMA, LONG_NOTE)
        assert _evaluate(window, _row(GAMMA, "const note=row.closest('.inspector-file').querySelector('.inspector-file-note');return note.textContent===" + json.dumps(LONG_NOTE) + " && note.scrollWidth>note.clientWidth;"))
        _note(window, GAMMA, '')
        assert _evaluate(window, _row(GAMMA, "return !row.closest('.inspector-file').querySelector('.inspector-file-note');"))
        pack = _bundle(resources, handles['pack'])
        assert set(pack) == {'Alpha-Main.zip', 'Beta-Pack.zip', GAMMA}
        assert pack['Alpha-Main.zip'].selected_for_deploy is True
        assert pack['Beta-Pack.zip'].selected_for_deploy is True
        assert pack[GAMMA].selected_for_deploy is False
        assert (pack['Alpha-Main.zip'].metadata or {}).get('description') == '主体文件'
        assert (pack['Beta-Pack.zip'].metadata or {}).get('description') == '可选资源'
        assert not (pack[GAMMA].metadata or {}).get('description')
        assert resources.db.get_mod_display_info(handles['pack']).custom_description == 'PACK-DESC-KEEP'
        assert resources.db.get_category_tags(handles['pack']) == ['保留标签']
        assert resources.db.get_mod_type_id(handles['pack']) == 7
        _evaluate(window, "$('inspector-file-toggle').click()")
        _wait(window, "$('inspector-files').hidden && !$('inspector-description').hidden")
        _files(window)
        assert _evaluate(window, _row('Alpha-Main.zip', "return row.querySelector('[data-file-select]').checked && row.closest('.inspector-file').querySelector('.inspector-file-note').textContent==='主体文件';"))
        assert _evaluate(window, _row('Beta-Pack.zip', "return row.querySelector('[data-file-select]').checked && row.closest('.inspector-file').querySelector('.inspector-file-note').textContent==='可选资源';"))
        assert _evaluate(window, _row(GAMMA, "return !row.querySelector('[data-file-select]').checked && !row.closest('.inspector-file').querySelector('.inspector-file-note');"))

        _command(window, 'deploy')
        dest = mods / 'OtherPack'
        assert (dest / 'alpha.txt').read_text(encoding='utf-8') == 'ALPHA'
        assert (dest / 'beta.txt').read_text(encoding='utf-8') == 'BETA'
        assert not (dest / 'gamma.txt').exists()
        assert not (dest / 'Alpha-Main.zip').exists()
        assert not (dest / GAMMA).exists()
        _command(window, 'undeploy')
        assert not (dest / 'alpha.txt').exists()
        _open(window, 'OtherPack')
        _files(window)
        _toggle(window, 'Alpha-Main.zip')
        _toggle(window, GAMMA)
        assert _bundle(resources, handles['pack'])['Alpha-Main.zip'].selected_for_deploy is False
        assert _bundle(resources, handles['pack'])['Beta-Pack.zip'].selected_for_deploy is True
        assert _bundle(resources, handles['pack'])[GAMMA].selected_for_deploy is True
        _command(window, 'deploy')
        assert not (dest / 'alpha.txt').exists()
        assert (dest / 'beta.txt').read_text(encoding='utf-8') == 'BETA'
        assert (dest / 'gamma.txt').read_text(encoding='utf-8') == 'GAMMA'

        # N == 1 directory unit: multi-file management entry must stay hidden.
        # Asset-level deploy still works; internal pak/dll are not split into rows.
        _open(window, 'OtherLoose')
        assert _evaluate(window, "!$('inspector-file-toggle') && !$('inspector-files')")
        assert 'module.pak' not in _evaluate(window, "$('inspector').innerText")
        assert 'extra.dll' not in _evaluate(window, "$('inspector').innerText")
        loose_files = resources.db.get_mod_files(handles['loose']).files
        assert len(loose_files) == 1 and is_directory_content_unit(loose_files[0])
        loose_id = loose_files[0].id
        _command(window, 'deploy')
        loose_dest = mods / 'OtherLoose'
        assert (loose_dest / 'module.pak').is_file()
        assert (loose_dest / 'extra.dll').is_file()
        assert (loose_dest / 'config.json').is_file()
        from services.info_sidecar import rescan_mod_folder
        rescanned = rescan_mod_folder(loose_folder, mod_id=handles['loose'], db=resources.db)
        assert len(rescanned.files) == 1
        assert rescanned.files[0].id == loose_id
        assert is_directory_content_unit(rescanned.files[0])

        _open(window, 'NexusSample')
        _files(window)
        assert _evaluate(window, "document.querySelector('#inspector-section-title .inspector-file-count').textContent==='(2)'")
        assert _evaluate(window, _row('Main-1.zip', "return row.querySelector('.inspector-file-type-label').textContent==='Main' && row.querySelector('[data-file-select]').checked && row.closest('.inspector-file').querySelector('.inspector-file-note').textContent==='主体文件说明';"))
        assert _evaluate(window, _row('Optional-Voice.zip', "return row.querySelector('.inspector-file-type-label').textContent==='Opt' && !row.querySelector('[data-file-select]').checked && !row.closest('.inspector-file').querySelector('.inspector-file-note');"))
        _evaluate(window, _row('Main-1.zip', "row.querySelector('.inspector-file-type').click();"))
        _wait(window, "$('file-type-menu').matches(':popover-open')")
        _evaluate(window, "document.querySelector('#file-type-menu [data-value=\"Optional\"]').click()")
        _wait(window, "!S.busy && !$('file-type-menu').matches(':popover-open')")
        nexus = _bundle(resources, handles['nexus'])
        assert nexus['Main-1.zip'].file_role == FILE_ROLE_NEXUS_OPTIONAL
        assert nexus['Main-1.zip'].selected_for_deploy is True
        assert (nexus['Main-1.zip'].metadata or {}).get('description') == '主体文件说明'
        _toggle(window, 'Optional-Voice.zip')
        nexus = _bundle(resources, handles['nexus'])
        assert nexus['Optional-Voice.zip'].file_role == FILE_ROLE_NEXUS_OPTIONAL
        assert nexus['Optional-Voice.zip'].selected_for_deploy is True
        assert nexus['Main-1.zip'].selected_for_deploy is True

        assert window.bridge.shutdown()
        window.close()
        app.processEvents()
        again = WebLibraryWindow(LibraryAdapter(resources.db, writable=True), resources=resources)
        again.resize(1280, 800)
        again.show()
        try:
            _wait(again, 'typeof S!=="undefined" && S.assets.length===4')
            _open(again, 'OtherPack')
            _files(again)
            assert _evaluate(again, "document.querySelector('#inspector-section-title .inspector-file-count').textContent==='(3)' && !document.querySelector('#inspector-files .inspector-file-type')")
            assert _evaluate(again, _row('Alpha-Main.zip', "return !row.querySelector('[data-file-select]').checked && row.closest('.inspector-file').querySelector('.inspector-file-note').textContent==='主体文件';"))
            assert _evaluate(again, _row('Beta-Pack.zip', "return row.querySelector('[data-file-select]').checked && row.closest('.inspector-file').querySelector('.inspector-file-note').textContent==='可选资源';"))
            assert _evaluate(again, _row(GAMMA, "return row.querySelector('[data-file-select]').checked && !row.closest('.inspector-file').querySelector('.inspector-file-note');"))
            _open(again, 'OtherLoose')
            assert _evaluate(again, "!$('inspector-file-toggle') && !$('inspector-files')")
            assert len(resources.db.get_mod_files(handles['loose']).files) == 1
            assert is_directory_content_unit(resources.db.get_mod_files(handles['loose']).files[0])
            _shot(again, 'other-restored')
        finally:
            again.bridge.shutdown()
            again.close()
            app.processEvents()
    finally:
        if window.isVisible():
            window.bridge.shutdown()
            window.close()
            app.processEvents()
