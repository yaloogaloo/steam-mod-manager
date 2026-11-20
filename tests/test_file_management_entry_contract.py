"""Unified multi-file entry threshold + incomplete-list maintenance on both refresh paths."""
from __future__ import annotations

import json
import time
import zipfile
from pathlib import Path
from types import SimpleNamespace

import pytest
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication

from core.db_manager import DatabaseManager
from core.game_info import GameInfo
from core.mod_platform import (
    PLATFORM_NEXUS,
    PLATFORM_OTHER,
    SOURCE_TYPE_OTHER,
    ModFileEntry,
    ModFilesBundle,
)
from frontend.library_adapter import LibraryAdapter
from frontend.registration import rescan
from frontend.web_window import WebLibraryWindow
from services.business_resources import BusinessResources
from services.deploy import DeploySourceError, prepare_deploy_content
from services.importers.source_files import persist_reconciled_managed_files
from services.mod_refresh import reconcile_local_state
from tests.helpers.identity import create_test_mod_identity, prove_managed_folder

APP_ID = 424246


def _zip(path: Path, name: str, payload: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(path, "w") as archive:
        archive.writestr(name, payload.encode("utf-8"))


def _evaluate(window, code: str):
    box: list = []
    window.page.runJavaScript(code, box.append)
    for _ in range(400):
        if box:
            return box[0]
        QTest.qWait(10)
        time.sleep(0.002)
    raise AssertionError(code)


def _wait(window, code: str, rounds: int = 800) -> None:
    for _ in range(rounds):
        if _evaluate(window, f"Boolean({code})"):
            return
        QTest.qWait(10)
        time.sleep(0.002)
    raise AssertionError(code)


def _seed(root: Path):
    (root / "data").mkdir(parents=True)
    (root / "config").mkdir()
    library = root / "mod" / "EntryGame"
    library.mkdir(parents=True)
    game = root / "games" / "EntryGame"
    mods = game / "mods"
    mods.mkdir(parents=True)
    capabilities = Path(__file__).resolve().parents[1] / "config" / "game_capabilities.json"
    (root / "config" / "game_capabilities.json").write_bytes(capabilities.read_bytes())
    db = DatabaseManager(root / "data" / "mod_manager.db")
    db.upsert_game(GameInfo(app_id=APP_ID, name="Entry Game", folder_name="EntryGame"))
    db.update_game_deploy_config(
        APP_ID,
        name="Entry Game",
        install_path=str(game),
        mod_path=str(mods),
        deploy_type="folder_copy",
    )
    handles: dict[str, object] = {}

    one = library / "OneZip"
    one.mkdir()
    _zip(one / "only.zip", "a.txt", "ONE")
    (one / "readme.txt").write_text("docs", encoding="utf-8")
    created = create_test_mod_identity(
        db,
        platform=PLATFORM_OTHER,
        title="OneZip",
        external_id="one-zip",
        app_id=APP_ID,
        game_name="Entry Game",
    )
    prove_managed_folder(
        db,
        one,
        handle=created.mod_id,
        title="OneZip",
        app_id=APP_ID,
        game_name="Entry Game",
        platform=PLATFORM_OTHER,
    )
    handles["one"] = str(created.mod_id)
    handles["one_path"] = one

    two = library / "TwoZip"
    two.mkdir()
    _zip(two / "a.zip", "a.txt", "A")
    _zip(two / "b.zip", "b.txt", "B")
    created = create_test_mod_identity(
        db,
        platform=PLATFORM_OTHER,
        title="TwoZip",
        external_id="two-zip",
        app_id=APP_ID,
        game_name="Entry Game",
    )
    prove_managed_folder(
        db,
        two,
        handle=created.mod_id,
        title="TwoZip",
        app_id=APP_ID,
        game_name="Entry Game",
        platform=PLATFORM_OTHER,
    )
    handles["two"] = str(created.mod_id)

    incomplete = library / "IncompleteFour"
    incomplete.mkdir()
    names = [f"voice-{i}.zip" for i in range(4)]
    for i, name in enumerate(names):
        _zip(incomplete / name, f"v{i}.txt", f"V{i}")
    created = create_test_mod_identity(
        db,
        platform=PLATFORM_OTHER,
        title="IncompleteFour",
        external_id="incomplete-four",
        app_id=APP_ID,
        game_name="Entry Game",
    )
    prove_managed_folder(
        db,
        incomplete,
        handle=created.mod_id,
        title="IncompleteFour",
        app_id=APP_ID,
        game_name="Entry Game",
        platform=PLATFORM_OTHER,
    )
    db.set_mod_files(
        created.mod_id,
        ModFilesBundle(
            files=[
                ModFileEntry(
                    id="keep-0",
                    filename=names[0],
                    path=names[0],
                    name=names[0],
                    display_name=names[0],
                    source_type=SOURCE_TYPE_OTHER,
                    selected_for_deploy=True,
                    enabled=True,
                    metadata={"description": "KEEP-NOTE"},
                )
            ]
        ),
    )
    handles["incomplete"] = str(created.mod_id)
    handles["incomplete_path"] = incomplete
    handles["incomplete_names"] = names

    nexus = library / "NexusOne"
    nexus.mkdir()
    _zip(nexus / "main.zip", "m.txt", "M")
    created = create_test_mod_identity(
        db,
        platform=PLATFORM_NEXUS,
        title="NexusOne",
        external_id="91001",
        app_id=APP_ID,
        game_name="Entry Game",
        source_url="https://www.nexusmods.com/entrygame/mods/91001",
    )
    prove_managed_folder(
        db,
        nexus,
        handle=created.mod_id,
        title="NexusOne",
        app_id=APP_ID,
        game_name="Entry Game",
        platform=PLATFORM_NEXUS,
    )
    db.set_mod_files(
        created.mod_id,
        ModFilesBundle(
            files=[
                ModFileEntry(
                    id="n1",
                    filename="main.zip",
                    path="main.zip",
                    source_type="nexus",
                    selected_for_deploy=True,
                    enabled=True,
                )
            ]
        ),
    )
    handles["nexus"] = str(created.mod_id)

    return BusinessResources(root, db), handles


def test_persist_reconcile_fills_incomplete_other_list(tmp_path: Path) -> None:
    resources, handles = _seed(tmp_path / "reconcile")
    db = resources.db
    folder = handles["incomplete_path"]
    before = db.get_mod_files(handles["incomplete"]).files
    assert len(before) == 1 and before[0].id == "keep-0"
    changed = persist_reconciled_managed_files(
        db, handles["incomplete"], folder, platform=PLATFORM_OTHER, sync_sidecar=False
    )
    assert changed is True
    after = db.get_mod_files(handles["incomplete"]).files
    assert len(after) == 4
    assert after[0].id == "keep-0"
    assert (after[0].metadata or {}).get("description") == "KEEP-NOTE"
    assert after[0].selected_for_deploy is True
    again = persist_reconciled_managed_files(
        db, handles["incomplete"], folder, platform=PLATFORM_OTHER, sync_sidecar=False
    )
    assert again is False
    assert len(db.get_mod_files(handles["incomplete"]).files) == 4
    db.close()


def test_content_rescan_and_local_refresh_both_fill_incomplete_list(tmp_path: Path) -> None:
    resources, handles = _seed(tmp_path / "rescan-refresh")
    db = resources.db
    folder = handles["incomplete_path"]
    names = handles["incomplete_names"]
    assert len(db.get_mod_files(handles["incomplete"]).files) == 1

    bridge = SimpleNamespace(adapter=SimpleNamespace(db=db))
    asset = SimpleNamespace(
        mod_pk=handles["incomplete"],
        platform=PLATFORM_OTHER,
        managed_path=str(folder),
    )
    status = rescan(bridge, asset, folder)
    assert isinstance(status, str)
    files = db.get_mod_files(handles["incomplete"]).files
    assert len(files) == 4
    assert files[0].id == "keep-0"
    assert (files[0].metadata or {}).get("description") == "KEEP-NOTE"

    db.set_mod_files(
        handles["incomplete"],
        ModFilesBundle(
            files=[
                ModFileEntry(
                    id="keep-0",
                    filename=names[0],
                    path=names[0],
                    source_type=SOURCE_TYPE_OTHER,
                    selected_for_deploy=True,
                    enabled=True,
                    metadata={"description": "KEEP-NOTE"},
                )
            ]
        ),
    )
    assert len(db.get_mod_files(handles["incomplete"]).files) == 1
    # Metadata refresh / local reconcile must complete the list too (not only
    # content-rescan or Inspector detail). Implementation may fill via sidecar
    # archive merge and/or persist_reconciled_managed_files.
    local = reconcile_local_state(handles["incomplete"], folder, db=db)
    assert local.folder_present
    files = db.get_mod_files(handles["incomplete"]).files
    assert len(files) == 4
    assert files[0].id == "keep-0"
    assert files[0].selected_for_deploy is True
    assert (files[0].metadata or {}).get("description") == "KEEP-NOTE"
    db.close()


def test_multi_unit_empty_selection_does_not_sniff_all(tmp_path: Path) -> None:
    resources, handles = _seed(tmp_path / "deploy-empty")
    db = resources.db
    folder = handles["incomplete_path"]
    names = handles["incomplete_names"]
    persist_reconciled_managed_files(
        db, handles["incomplete"], folder, platform=PLATFORM_OTHER, sync_sidecar=False
    )
    files = db.get_mod_files(handles["incomplete"]).files
    assert len(files) == 4
    for entry in files:
        entry.set_selection(False)
    db.set_mod_files(handles["incomplete"], ModFilesBundle(files=files))
    with pytest.raises(DeploySourceError, match="没有勾选要部署的文件"):
        prepare_deploy_content(handles["incomplete"], folder, db=db)
    # Single-unit asset still deploys at asset scope even when the sole row is unchecked.
    one_path = handles["one_path"]
    persist_reconciled_managed_files(
        db, handles["one"], one_path, platform=PLATFORM_OTHER, sync_sidecar=False
    )
    one_files = db.get_mod_files(handles["one"]).files
    assert len(one_files) == 1
    one_files[0].set_selection(False)
    db.set_mod_files(handles["one"], ModFilesBundle(files=one_files))
    content, _allowed, stage, _overlay = prepare_deploy_content(
        handles["one"], one_path, db=db
    )
    assert content.is_dir()
    if stage is not None:
        import shutil

        shutil.rmtree(stage, ignore_errors=True)
    db.close()


@pytest.mark.timeout(180)
def test_unified_entry_threshold_other_and_nexus(tmp_path: Path) -> None:
    resources, handles = _seed(tmp_path / "entry-ui")
    app = QApplication.instance() or QApplication([])
    window = WebLibraryWindow(LibraryAdapter(resources.db, writable=True), resources=resources)
    window.resize(1280, 800)
    window.show()
    try:
        _wait(window, 'typeof S!=="undefined" && S.assets.length===4')

        def _sync_files() -> None:
            _evaluate(
                window,
                "window.__smmFilesSynced=null;(async()=>{"
                "const a=S.current;const synced=await rpc('ensure-managed-files',{token:a.token});"
                "S.details={...S.details,files:synced.files};rememberDetail(a.internal_id,S.details);"
                "drawInspector(a,S.details);window.__smmFilesSynced=synced.count;})()",
            )
            _wait(window, "window.__smmFilesSynced!=null")

        _evaluate(window, "inspect(S.assets.find(a=>a.name==='OneZip'))")
        _wait(window, "S.current&&S.current.name==='OneZip'&&S.details&&!S.details.preview")
        # Detail click must not reconcile; file-management entry owns the sync.
        assert len(resources.db.get_mod_files(handles["one"]).files) == 0
        _sync_files()
        assert _evaluate(window, "!$('inspector-file-toggle') && !$('inspector-files')")
        assert len(resources.db.get_mod_files(handles["one"]).files) == 1

        _evaluate(window, "inspect(S.assets.find(a=>a.name==='TwoZip'))")
        _wait(window, "S.current&&S.current.name==='TwoZip'&&S.details&&!S.details.preview")
        _sync_files()
        assert _evaluate(window, "!!$('inspector-file-toggle')")
        _evaluate(window, "$('inspector-file-toggle').click()")
        _wait(window, "!$('inspector-files').hidden")
        assert _evaluate(
            window,
            "document.querySelector('#inspector-section-title .inspector-file-count').textContent==='(2)'",
        )
        assert _evaluate(window, "!document.querySelector('#inspector-files .inspector-file-type')")

        _evaluate(window, "inspect(S.assets.find(a=>a.name==='NexusOne'))")
        _wait(window, "S.current&&S.current.name==='NexusOne'&&S.details&&!S.details.preview")
        assert _evaluate(window, "!$('inspector-file-toggle') && !$('inspector-files')")

        _evaluate(window, "inspect(S.assets.find(a=>a.name==='IncompleteFour'))")
        _wait(window, "S.current&&S.current.name==='IncompleteFour'&&S.details&&!S.details.preview")
        assert len(resources.db.get_mod_files(handles["incomplete"]).files) == 1
        _sync_files()
        assert _evaluate(window, "!!$('inspector-file-toggle')")
        _evaluate(window, "$('inspector-file-toggle').click()")
        _wait(window, "!$('inspector-files').hidden")
        assert _evaluate(
            window,
            "document.querySelector('#inspector-section-title .inspector-file-count').textContent==='(4)'",
        )
        after = resources.db.get_mod_files(handles["incomplete"]).files
        assert len(after) == 4
        assert after[0].id == "keep-0"
        assert (after[0].metadata or {}).get("description") == "KEEP-NOTE"
    finally:
        window.bridge.shutdown()
        window.close()
        app.processEvents()
        resources.db.close()
