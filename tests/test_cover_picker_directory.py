"""Cover file dialogs start in the last cover folder or Pictures, never Temp."""
import tempfile
from pathlib import Path

from PySide6.QtCore import QSettings, QStandardPaths
from PySide6.QtWidgets import QApplication

from services.importers.import_settings import (
    cover_picker_directory,
    pictures_directory,
    remember_cover_directory,
)


class _Resources:
    production = False

    def __init__(self, root: Path):
        self.root = root

    def path(self, relative: str) -> Path:
        target = self.root / relative
        target.parent.mkdir(parents=True, exist_ok=True)
        return target


def test_cover_picker_prefers_memory_then_pictures_and_never_temp(tmp_path, monkeypatch):
    QApplication.instance() or QApplication([])
    pictures = tmp_path / "Pictures"
    pictures.mkdir()
    remembered = tmp_path / "LastCovers"
    remembered.mkdir()
    temp = tmp_path / "AppTemp"
    temp.mkdir()
    monkeypatch.setattr(tempfile, "gettempdir", lambda: str(temp))
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path / "Local"))
    monkeypatch.setattr(
        QStandardPaths,
        "writableLocation",
        staticmethod(lambda kind: str(pictures) if kind == QStandardPaths.PicturesLocation else ""),
    )
    resources = _Resources(tmp_path / "isolate")
    assert cover_picker_directory(resources) == str(pictures)
    assert pictures_directory() == str(pictures)
    assert "Temp" not in Path(cover_picker_directory(resources)).parts

    chosen_cover = remembered / "cover.png"
    chosen_cover.write_bytes(b"png")
    remember_cover_directory(resources, chosen_cover)
    assert cover_picker_directory(resources) == str(remembered)

    store = QSettings(str(resources.path("cache/import_preferences.ini")), QSettings.IniFormat)
    store.setValue("last_cover_dir", str(temp))
    store.sync()
    chosen = cover_picker_directory(resources)
    assert chosen == str(pictures)
    assert not Path(chosen).resolve().is_relative_to(temp.resolve())
