"""Historical Other file lists with one of many archives must be completed safely.

Isolated library only. Does not touch production data or E:\\mod.
"""
from __future__ import annotations

import json
import time
import zipfile
from pathlib import Path

import pytest
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication

from core.db_manager import DatabaseManager
from core.game_info import GameInfo
from core.mod_platform import (
    FILE_ROLE_NEXUS_MAIN,
    FILE_ROLE_NEXUS_OPTIONAL,
    FILE_ROLE_UNKNOWN,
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
from services.importers.source_files import reconcile_other_managed_files
from tests.helpers.identity import create_steam_test_mod, create_test_mod_identity, prove_managed_folder


APP_ID = 424245
ZIPS = (
    'Voice-A.zip',
    'Voice-B.zip',
    'Voice-C.zip',
    'Voice-D-with-a-very-long-archive-name-for-ellipsis.zip',
)
KEEP_ID = 'keep-historical-voice-a'
KEEP_NOTE = '历史说明必须保留'


def _zip(path: Path, inner: str, payload: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(path, 'w') as archive:
        archive.writestr(inner, payload.encode('utf-8'))


def _seed(root: Path):
    (root / 'data').mkdir(parents=True)
    (root / 'config').mkdir()
    library = root / 'mod' / 'VoiceGame'
    library.mkdir(parents=True)
    game = root / 'games' / 'VoiceGame'
    mods = game / 'mods'
    mods.mkdir(parents=True)
    capabilities = Path(__file__).resolve().parents[1] / 'config' / 'game_capabilities.json'
    (root / 'config' / 'game_capabilities.json').write_bytes(capabilities.read_bytes())
    db = DatabaseManager(root / 'data' / 'mod_manager.db')
    db.upsert_game(GameInfo(app_id=APP_ID, name='Voice Game', folder_name='VoiceGame'))
    db.update_game_deploy_config(
        APP_ID, name='Voice Game', install_path=str(game), mod_path=str(mods), deploy_type='folder_copy',
    )
    handles: dict[str, str] = {}

    incomplete = library / 'VoicePack'
    incomplete.mkdir()
    for index, name in enumerate(ZIPS):
        _zip(incomplete / name, f'voice-{index}.txt', f'VOICE-{index}')
    created = create_test_mod_identity(
        db, platform=PLATFORM_OTHER, title='VoicePack', external_id='voice-pack',
        app_id=APP_ID, game_name='Voice Game',
    )
    prove_managed_folder(
        db, incomplete, handle=created.mod_id, title='VoicePack', app_id=APP_ID,
        game_name='Voice Game', platform=PLATFORM_OTHER,
    )
    db.set_mod_files(created.mod_id, ModFilesBundle(files=[
        ModFileEntry(
            id=KEEP_ID,
            filename=ZIPS[0],
            path=ZIPS[0],
            name='Main File',
            display_name=ZIPS[0],
            source_type=SOURCE_TYPE_OTHER,
            file_role=FILE_ROLE_UNKNOWN,
            type=FILE_TYPE_MAIN,
            selected_for_deploy=True,
            enabled=True,
            metadata={'description': KEEP_NOTE},
        ),
    ]))
    db.update_mod_user_metadata(created.mod_id, {'custom_description': 'MOD-DESC-KEEP'})
    db.add_category_tag(created.mod_id, '语音')
    handles['incomplete'] = str(created.mod_id)

    loose = library / 'SteamLoose'
    loose.mkdir()
    (loose / 'module.pak').write_bytes(b'PAK')
    (loose / 'payload.txt').write_text('STEAM', encoding='utf-8')
    steam = create_steam_test_mod(db, external_id='42424501', title='SteamLoose', app_id=APP_ID, game_name='Voice Game')
    prove_managed_folder(db, loose, handle=steam.mod_id, title='SteamLoose', app_id=APP_ID, game_name='Voice Game')
    handles['steam'] = str(steam.mod_id)

    nexus = library / 'NexusTwo'
    nexus.mkdir()
    _zip(nexus / 'Main-1.zip', 'main.txt', 'MAIN')
    _zip(nexus / 'Opt-1.zip', 'opt.txt', 'OPT')
    created = create_test_mod_identity(
        db, platform=PLATFORM_NEXUS, title='NexusTwo', external_id='42424502',
        app_id=APP_ID, game_name='Voice Game',
        source_url='https://www.nexusmods.com/voicegame/mods/42424502',
    )
    prove_managed_folder(
        db, nexus, handle=created.mod_id, title='NexusTwo', app_id=APP_ID,
        game_name='Voice Game', platform=PLATFORM_NEXUS,
    )
    db.set_mod_files(created.mod_id, ModFilesBundle(files=[
        ModFileEntry(
            id='nexus-main', filename='Main-1.zip', path='Main-1.zip',
            file_role=FILE_ROLE_NEXUS_MAIN, source_type=SOURCE_TYPE_NEXUS,
            type=FILE_TYPE_MAIN, selected_for_deploy=True, enabled=True,
            metadata={'category': 'Main', 'description': '主体'},
        ),
        ModFileEntry(
            id='nexus-opt', filename='Opt-1.zip', path='Opt-1.zip',
            file_role=FILE_ROLE_NEXUS_OPTIONAL, source_type=SOURCE_TYPE_NEXUS,
            type=FILE_TYPE_OPTIONAL, selected_for_deploy=False, enabled=False,
            metadata={'category': 'Optional'},
        ),
    ]))
    handles['nexus'] = str(created.mod_id)
    return BusinessResources(root, db), handles, mods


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
    state = _evaluate(window, "JSON.stringify({busy:S.busy,status:($('inspector-files-status')||{}).textContent,results:$('results').textContent,name:S.current?.name,count:document.querySelector('#inspector-section-title .inspector-file-count')?.textContent})")
    raise AssertionError(condition + ' :: ' + str(state))


def _open(window, name: str) -> None:
    _evaluate(window, f"inspect(S.assets.find(a=>a.name==={json.dumps(name)}))")
    _wait(window, f"!!S.details && !S.details.preview && S.current?.name==={json.dumps(name)}", rounds=800)


def _ensure_managed_files(window) -> None:
    """File-list reconcile is owned by file management, not every detail click."""
    _evaluate(
        window,
        "window.__smmFilesSynced=null;(async()=>{"
        "const a=S.current;const synced=await rpc('ensure-managed-files',{token:a.token});"
        "S.details={...S.details,files:synced.files};rememberDetail(a.internal_id,S.details);"
        "drawInspector(a,S.details);window.__smmFilesSynced=synced.count;})()",
    )
    _wait(window, "window.__smmFilesSynced!=null", rounds=800)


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


def _command(window, action: str) -> None:
    assert _evaluate(window, f"!document.querySelector('[data-command={action}]').disabled")
    _evaluate(window, f"document.querySelector('[data-command={action}]').click()")
    _wait(window, "!S.busy && $('results').textContent==='操作成功'", rounds=800)


def _bundle(resources, handle: str) -> dict[str, ModFileEntry]:
    return {entry.filename: entry for entry in resources.db.get_mod_files(handle).files}


def test_reconcile_other_managed_files_is_idempotent(tmp_path: Path) -> None:
    folder = tmp_path / 'pack'
    folder.mkdir()
    for index, name in enumerate(ZIPS):
        _zip(folder / name, f'v{index}.txt', f'V{index}')
    existing = ModFilesBundle(files=[
        ModFileEntry(
            id=KEEP_ID,
            filename=ZIPS[0],
            path=ZIPS[0],
            selected_for_deploy=False,
            enabled=False,
            source_type=SOURCE_TYPE_OTHER,
            file_role=FILE_ROLE_UNKNOWN,
            metadata={'description': KEEP_NOTE},
        ),
    ])
    first, changed = reconcile_other_managed_files(existing, folder)
    assert changed is True
    assert len(first.files) == 4
    assert first.files[0].id == KEEP_ID
    assert first.files[0].selected_for_deploy is False
    assert (first.files[0].metadata or {}).get('description') == KEEP_NOTE
    assert {e.filename for e in first.files} == set(ZIPS)
    again, changed_again = reconcile_other_managed_files(first, folder)
    assert changed_again is False
    assert [e.id for e in again.files] == [e.id for e in first.files]
    assert again.files[0].selected_for_deploy is False
    assert (again.files[0].metadata or {}).get('description') == KEEP_NOTE


@pytest.mark.timeout(240)
def test_incomplete_other_file_list_completes_in_inspector(tmp_path):
    resources, handles, mods = _seed(tmp_path / 'business')
    before = _bundle(resources, handles['incomplete'])
    assert list(before) == [ZIPS[0]]
    assert before[ZIPS[0]].id == KEEP_ID
    assert before[ZIPS[0]].selected_for_deploy is True
    assert (before[ZIPS[0]].metadata or {}).get('description') == KEEP_NOTE

    app = QApplication.instance() or QApplication([])
    window = WebLibraryWindow(LibraryAdapter(resources.db, writable=True), resources=resources)
    window.resize(1440, 860)
    window.show()
    try:
        _wait(window, 'typeof S!=="undefined" && S.assets.length===3', rounds=800)
        _open(window, 'VoicePack')
        _ensure_managed_files(window)
        assert _evaluate(window, "window.__smmFilesSynced===4")
        _files(window)
        assert _evaluate(window, "document.querySelector('#inspector-section-title .inspector-file-count').textContent==='(4)'")
        assert _evaluate(window, "document.querySelectorAll('.inspector-file-row').length===4")
        assert _evaluate(window, "!document.querySelector('#inspector-files .inspector-file-type')")
        assert _evaluate(window, _row(ZIPS[0], "const note=row.closest('.inspector-file').querySelector('.inspector-file-note');return row.querySelector('[data-file-select]').checked && note.textContent===" + json.dumps(KEEP_NOTE) + ";"))
        for name in ZIPS[1:]:
            assert _evaluate(window, _row(name, "return !!row && !row.querySelector('[data-file-select]').checked && !row.closest('.inspector-file').querySelector('.inspector-file-note');")), name

        after = _bundle(resources, handles['incomplete'])
        assert set(after) == set(ZIPS)
        assert after[ZIPS[0]].id == KEEP_ID
        assert after[ZIPS[0]].selected_for_deploy is True
        assert (after[ZIPS[0]].metadata or {}).get('description') == KEEP_NOTE
        assert resources.db.get_mod_display_info(handles['incomplete']).custom_description == 'MOD-DESC-KEEP'
        assert resources.db.get_category_tags(handles['incomplete']) == ['语音']
        for name in ZIPS[1:]:
            assert after[name].id != KEEP_ID
            assert after[name].selected_for_deploy is False

        _evaluate(window, "$('inspector-file-toggle').click()")
        _wait(window, "$('inspector-files').hidden")
        _files(window)
        assert _evaluate(window, "document.querySelector('#inspector-section-title .inspector-file-count').textContent==='(4)'")
        _evaluate(window, "inspect(S.assets.find(a=>a.name==='VoicePack'))")
        _wait(window, "!!S.details && S.current?.name==='VoicePack'")
        _files(window)
        assert _evaluate(window, "document.querySelectorAll('.inspector-file-row').length===4")
        assert len(resources.db.get_mod_files(handles['incomplete']).files) == 4
        ids_once = [e.id for e in resources.db.get_mod_files(handles['incomplete']).files]
        _open(window, 'SteamLoose')
        _open(window, 'VoicePack')
        _files(window)
        assert [e.id for e in resources.db.get_mod_files(handles['incomplete']).files] == ids_once
        assert _evaluate(window, "document.querySelector('#inspector-section-title .inspector-file-count').textContent==='(4)'")

        _toggle(window, ZIPS[1])
        _note(window, ZIPS[1], '新补条目说明')
        mid = _bundle(resources, handles['incomplete'])
        assert mid[ZIPS[0]].id == KEEP_ID
        assert mid[ZIPS[0]].selected_for_deploy is True
        assert (mid[ZIPS[0]].metadata or {}).get('description') == KEEP_NOTE
        assert mid[ZIPS[1]].selected_for_deploy is True
        assert (mid[ZIPS[1]].metadata or {}).get('description') == '新补条目说明'
        assert mid[ZIPS[2]].selected_for_deploy is False
        assert mid[ZIPS[3]].selected_for_deploy is False
        assert not (mid[ZIPS[2]].metadata or {}).get('description')

        _command(window, 'deploy')
        dest = mods / 'VoicePack'
        assert (dest / 'voice-0.txt').read_text(encoding='utf-8') == 'VOICE-0'
        assert (dest / 'voice-1.txt').read_text(encoding='utf-8') == 'VOICE-1'
        assert not (dest / 'voice-2.txt').exists()
        assert not (dest / 'voice-3.txt').exists()
        assert not (dest / ZIPS[0]).exists()

        _open(window, 'NexusTwo')
        _files(window)
        assert _evaluate(window, "document.querySelector('#inspector-section-title .inspector-file-count').textContent==='(2)'")
        assert _evaluate(window, _row('Main-1.zip', "return row.querySelector('.inspector-file-type-label').textContent==='Main' && row.querySelector('[data-file-select]').checked && row.closest('.inspector-file').querySelector('.inspector-file-note').textContent==='主体';"))
        assert _evaluate(window, _row('Opt-1.zip', "return row.querySelector('.inspector-file-type-label').textContent==='Opt' && !row.querySelector('[data-file-select]').checked;"))

        _open(window, 'SteamLoose')
        assert _evaluate(window, "!$('inspector-file-toggle') && !$('inspector-files')")

        assert window.bridge.shutdown()
        window.close()
        app.processEvents()
        again = WebLibraryWindow(LibraryAdapter(resources.db, writable=True), resources=resources)
        again.resize(1280, 800)
        again.show()
        try:
            _wait(again, 'typeof S!=="undefined" && S.assets.length===3')
            _open(again, 'VoicePack')
            _files(again)
            assert _evaluate(again, "document.querySelector('#inspector-section-title .inspector-file-count').textContent==='(4)'")
            assert _evaluate(again, _row(ZIPS[0], "return row.querySelector('[data-file-select]').checked && row.closest('.inspector-file').querySelector('.inspector-file-note').textContent===" + json.dumps(KEEP_NOTE) + ";"))
            assert _evaluate(again, _row(ZIPS[1], "return row.querySelector('[data-file-select]').checked && row.closest('.inspector-file').querySelector('.inspector-file-note').textContent==='新补条目说明';"))
            assert len(resources.db.get_mod_files(handles['incomplete']).files) == 4
            assert resources.db.get_mod_files(handles['incomplete']).files[0].id == KEEP_ID
        finally:
            again.bridge.shutdown()
            again.close()
            app.processEvents()
    finally:
        if window.isVisible():
            window.bridge.shutdown()
            window.close()
            app.processEvents()
