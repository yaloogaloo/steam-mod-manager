"""Safe ModRemover: undeploy → library folder → DB."""

from __future__ import annotations

import os
import stat
from pathlib import Path

import pytest

from core.db_manager import DatabaseManager
from core.models import ModMetadata
from services.file_ops import INFO_DIR_NAME, METADATA_FILENAME, ArchiveTreeLocked, remove_directory_tree
from services.mod_remove import ModRemover
from tests.helpers.identity import bind_managed_path, create_steam_test_mod, write_info_sidecar


@pytest.fixture()
def db(tmp_path: Path) -> DatabaseManager:
    DatabaseManager.reset_instance()
    manager = DatabaseManager.instance(tmp_path / "remove.db")
    yield manager
    manager.close()
    DatabaseManager.reset_instance()


def test_remove_mod_deletes_library_and_db(tmp_path: Path, db: DatabaseManager) -> None:
    library = tmp_path / "mod"
    folder = library / "Game" / "9901"
    folder.mkdir(parents=True)
    (folder / "file.txt").write_text("x", encoding="utf-8")
    other = library / "Game" / "9902"
    other.mkdir(parents=True)
    (other / "keep.txt").write_text("keep", encoding="utf-8")

    db.update_game_deploy_config(
        1, name="Game", install_path=str(tmp_path / "g"), mod_path=str(tmp_path / "g")
    )
    created = create_steam_test_mod(db, external_id="9901", title="R", app_id=1)
    pk = str(created.mod_id)
    write_info_sidecar(
        folder,
        internal_id=str(created.internal_id),
        title="R",
        external_id="9901",
        workspace_id=str(created.workspace_id or "9901"),
        app_id=1,
        game_name="Game",
    )
    bind_managed_path(db, pk, folder, title="R", game_name="Game")

    db.add_category_tag(pk, "Fix")

    out = ModRemover(library, db=db).remove_mod(str(created.internal_id))
    assert out["success"] is True
    assert out.get("internal_id") == str(created.internal_id)
    assert str(out.get("internal_id")) != pk
    assert out.get("deleted_path"), out
    assert not folder.exists()
    assert other.exists()
    assert db.get_mod(pk) is None
    assert db.get_mod_tags(pk) == []


def test_remove_directory_tree_clears_readonly_bit(tmp_path: Path) -> None:
    folder = tmp_path / "archive"
    nested = folder / "nested"
    nested.mkdir(parents=True)
    target = nested / "readonly.txt"
    target.write_bytes(b"locked-bit")
    os.chmod(target, stat.S_IREAD)
    remove_directory_tree(folder)
    assert not folder.exists()


def test_remove_directory_tree_locked_file_has_no_winerror_text(tmp_path: Path, monkeypatch) -> None:
    folder = tmp_path / "archive"
    folder.mkdir()
    (folder / "busy.txt").write_bytes(b"busy")

    def blocked(path, *args, **kwargs):
        raise PermissionError(13, "Access is denied", path)

    monkeypatch.setattr(os, "unlink", blocked)
    with pytest.raises(ArchiveTreeLocked) as caught:
        remove_directory_tree(folder)
    message = str(caught.value)
    assert "仅注销，保留本地文件" in message
    assert "WinError" not in message
    assert "Traceback" not in message
    assert "Access is denied" not in message
