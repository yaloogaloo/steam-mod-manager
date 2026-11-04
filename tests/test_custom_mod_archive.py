"""Incremental Mod archive behavior. All files stay under the pytest temp root."""
from __future__ import annotations

import hashlib
import os
import subprocess
import threading
from pathlib import Path

import pytest

from core.db_manager import DatabaseManager
from core.game_info import GameInfo
from core.mod_platform import PLATFORM_OTHER
from services.custom_features.archive_records import ArchiveStore
from services.custom_features.bandizip import BandizipTool
from services.custom_features.mod_archive import (
    ArchiveCancelled,
    ArchiveToolError,
    config_fingerprint,
    execute_archive,
    hash_file,
    load_targets,
    path_identity,
)
from tests.helpers.identity import create_test_mod_identity, prove_managed_folder

APP = 880001
APP_B = 880002
BC = Path(r"D:\Software\Bandzip\bc.exe")
_MAGIC = b"7z\xbc\xaf\x27\x1c"


class FakeTool:
    def __init__(self):
        self.calls: list[tuple] = []
        self.mutate = None
        self.fail_partial_test = False
        self.stub = False
        self.fail_name = ""

    def compress(self, exe, archive, folder, level, cancel):
        self.calls.append(("compress", folder.name, int(level)))
        if folder.name == self.fail_name:
            raise ArchiveToolError("受控失败：源文件被占用")
        if cancel.is_set():
            raise ArchiveCancelled()
        if self.mutate is not None:
            self.mutate(folder)
        if self.stub:
            archive.write_bytes(_MAGIC + b"short")
            return
        archive.write_bytes(_MAGIC + folder.name.encode("utf-8") + b"|ok|" + str(level).encode() + b"\0" * 40)

    def test(self, exe, archive, cancel):
        self.calls.append(("test", archive.name))
        if cancel.is_set():
            raise ArchiveCancelled()
        data = archive.read_bytes()
        if self.fail_partial_test and archive.name.endswith(".partial.7z"):
            raise ArchiveToolError("归档校验失败")
        if b"corrupt" in data or not data.startswith(_MAGIC) or len(data) <= 32:
            raise ArchiveToolError("归档校验失败")


def _db():
    return DatabaseManager.instance()


def _game(db, app: int, name: str) -> None:
    db.upsert_game(GameInfo(app_id=app, name=name, folder_name=name))


def _mod(db, app: int, game_name: str, folder: Path, external: str, title: str | None = None):
    folder.mkdir(parents=True, exist_ok=True)
    (folder / "note.txt").write_text(external, encoding="utf-8")
    nested = folder / "nested" / "pack"
    nested.mkdir(parents=True, exist_ok=True)
    (nested / "inner.txt").write_text("inner", encoding="utf-8")
    created = create_test_mod_identity(
        db, platform=PLATFORM_OTHER, title=title or folder.name,
        external_id=external, app_id=app, game_name=game_name,
    )
    prove_managed_folder(
        db, folder, handle=created.mod_id, title=title or folder.name,
        app_id=app, game_name=game_name, platform=PLATFORM_OTHER,
    )
    return created


def _settings(source: Path, output: Path, tool: Path, game: int = APP, level: int = 9) -> dict:
    return {
        "game_id": str(game),
        "source_dir": str(source),
        "output_dir": str(output),
        "tool_path": str(tool),
        "format": "7z",
        "level": level,
        "open_output": False,
    }


def _run(store, db, settings, tool, cancel=None, notes=None):
    targets = load_targets(db, int(settings["game_id"]), Path(settings["source_dir"]))

    def on_status(text: str) -> None:
        if notes is not None:
            notes.append(text)

    return execute_archive(store, targets, settings, tool, cancel or threading.Event(), on_status=on_status)


def _names(store, game: int) -> list[tuple[str, str, str]]:
    run = store.latest_run(str(game))
    page = store.items_page(run["run_id"], 0, 50)
    return [(row["mod_name"], row["kind"], row["status"]) for row in page["items"]]


def _tree_hash(root: Path) -> str:
    digest = hashlib.sha256()
    for path in sorted(item for item in root.rglob("*") if item.is_file()):
        digest.update(str(path.relative_to(root)).encode("utf-8"))
        digest.update(path.read_bytes())
    return digest.hexdigest()


def test_incremental_rounds_skip_real_compress_calls(tmp_path: Path):
    db = _db()
    _game(db, APP, "Archive Game")
    source = tmp_path / "source"
    output = tmp_path / "out"
    other = tmp_path / "out-other"
    tool_path = tmp_path / "tool.exe"
    tool_path.write_bytes(b"tool")
    _mod(db, APP, "Archive Game", source / "Mod-A", "arc-a")
    _mod(db, APP, "Archive Game", source / "Mod-B", "arc-b")
    _mod(db, APP, "Archive Game", source / "Mod-C", "arc-c")
    (source / "NotRegistered").mkdir()
    (source / "NotRegistered" / "skip.txt").write_text("no", encoding="utf-8")
    outside = tmp_path / "outside" / "Elsewhere"
    _mod(db, APP, "Archive Game", outside, "arc-out")
    store = ArchiveStore(tmp_path / "records.db")
    tool = FakeTool()
    settings = _settings(source, output, tool_path)
    before = _tree_hash(source)
    notes: list[str] = []
    first = _run(store, db, settings, tool, notes=notes)
    assert any(text.startswith("正在处理 1 / 3") for text in notes)
    assert first["compressed"] == 3 and first["skipped"] == 0 and first["failed"] == 0
    assert {path.name for path in output.glob("*.7z")} == {"Mod-A.7z", "Mod-B.7z", "Mod-C.7z"}
    assert not (output / "NotRegistered.7z").exists()
    assert not (output / "Elsewhere.7z").exists()
    assert _tree_hash(source) == before
    assert [kind for _, kind, status in _names(store, APP)] == ["new", "new", "new"]

    tool.calls.clear()
    second = _run(store, db, settings, tool)
    assert second["skipped"] == 3 and second["compressed"] == 0
    assert tool.calls == []

    (source / "Mod-B" / "note.txt").write_text("changed", encoding="utf-8")
    _mod(db, APP, "Archive Game", source / "Mod-D", "arc-d")
    tool.calls.clear()
    third = _run(store, db, settings, tool)
    assert third["compressed"] == 2 and third["skipped"] == 2
    assert [call[1] for call in tool.calls if call[0] == "compress"] == ["Mod-B", "Mod-D"]
    kinds = {name: kind for name, kind, _status in _names(store, APP)}
    assert kinds == {"Mod-A": "skip", "Mod-B": "update", "Mod-C": "skip", "Mod-D": "new"}

    (output / "Mod-A.7z").unlink()
    tool.calls.clear()
    fourth = _run(store, db, settings, tool)
    assert [call[1] for call in tool.calls if call[0] == "compress"] == ["Mod-A"]
    assert fourth["compressed"] == 1 and fourth["skipped"] == 3

    kept = {path.name: path.read_bytes() for path in output.glob("*.7z")}
    tool.calls.clear()
    switched = _run(store, db, _settings(source, other, tool_path), tool)
    assert switched["compressed"] == 4 and switched["skipped"] == 0
    assert {path.name for path in other.glob("*.7z")} == set(kept)
    assert {path.name: path.read_bytes() for path in output.glob("*.7z")} == kept

    tool.calls.clear()
    back = _run(store, db, settings, tool)
    assert back["skipped"] == 4 and back["compressed"] == 0
    assert tool.calls == []
    store.close()


def test_content_archive_and_path_edges(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    db = _db()
    _game(db, APP, "Archive Game")
    source = tmp_path / "source"
    output = tmp_path / "out"
    tool_path = tmp_path / "tool.exe"
    tool_path.write_bytes(b"tool")
    folder = source / "[第一后裔] 瓦尔比"
    _mod(db, APP, "Archive Game", folder, "arc-cn", title="[第一后裔] 瓦尔比")
    (folder / "nested" / "pack" / "inner.txt").write_text("v1", encoding="utf-8")
    store = ArchiveStore(tmp_path / "records.db")
    tool = FakeTool()
    settings = _settings(source, output, tool_path)
    hashed = {"n": 0}
    real_hash = hash_file

    def counting(path, cancel=None):
        hashed["n"] += 1
        return real_hash(path, cancel)

    monkeypatch.setattr("services.custom_features.mod_archive.hash_file", counting)
    _run(store, db, settings, tool)
    first_hashes = hashed["n"]
    assert first_hashes > 0
    assert (output / "[第一后裔] 瓦尔比.7z").is_file()

    tool.calls.clear()
    hashed["n"] = 0
    _run(store, db, settings, tool)
    assert tool.calls == [] and hashed["n"] == 0

    note = folder / "note.txt"
    os.utime(note, ns=(1_700_000_000_000_000_000, 1_700_000_000_000_000_000))
    tool.calls.clear()
    hashed["n"] = 0
    touched = _run(store, db, settings, tool)
    assert touched["skipped"] == 1 and touched["compressed"] == 0
    assert tool.calls == [] and hashed["n"] == 1

    original = note.read_bytes()
    note.write_bytes(b"Z" * len(original))
    tool.calls.clear()
    changed = _run(store, db, settings, tool)
    assert changed["compressed"] == 1
    assert [name for name, _level in ((call[1], call[2]) for call in tool.calls if call[0] == "compress")] == ["[第一后裔] 瓦尔比"]
    assert any(call[0] == "test" and str(call[1]).endswith(".partial.7z") for call in tool.calls)

    note.write_text("restored-name", encoding="utf-8")
    renamed = folder / "renamed.txt"
    note.rename(renamed)
    tool.calls.clear()
    _run(store, db, settings, tool)
    assert any(call[0] == "compress" for call in tool.calls)
    renamed.rename(note)

    (folder / "nested" / "pack" / "inner.txt").write_text("v2", encoding="utf-8")
    tool.calls.clear()
    _run(store, db, settings, tool)
    assert tool.calls and tool.calls[0][0] == "compress"

    good = (output / "[第一后裔] 瓦尔比.7z").read_bytes()
    damaged = bytearray(good)
    damaged[-8:] = b"corrupt!"
    archive = output / "[第一后裔] 瓦尔比.7z"
    archive.write_bytes(damaged)
    tool.calls.clear()
    _run(store, db, settings, tool)
    assert "compress" in [call[0] for call in tool.calls]
    assert archive.read_bytes().startswith(_MAGIC)

    tool.fail_partial_test = True
    note.write_text("needs-update", encoding="utf-8")
    before = archive.read_bytes()
    snap_before = store.snapshot(
        str(APP),
        load_targets(db, APP, source)[0].internal_id,
        __import__("services.custom_features.mod_archive", fromlist=["path_identity"]).path_identity(output),
        __import__("services.custom_features.mod_archive", fromlist=["config_fingerprint"]).config_fingerprint(9),
    )["content_fingerprint"]
    tool.calls.clear()
    failed = _run(store, db, settings, tool)
    assert failed["failed"] == 1 and failed["compressed"] == 0
    assert archive.read_bytes() == before
    snap_after = store.snapshot(
        str(APP),
        load_targets(db, APP, source)[0].internal_id,
        __import__("services.custom_features.mod_archive", fromlist=["path_identity"]).path_identity(output),
        __import__("services.custom_features.mod_archive", fromlist=["config_fingerprint"]).config_fingerprint(9),
    )
    assert snap_after["content_fingerprint"] == snap_before
    tool.fail_partial_test = False

    stranger = output / "Stranger.7z"
    # A second mod whose folder name collides with an unmanaged archive.
    other = source / "Stranger"
    _mod(db, APP, "Archive Game", other, "arc-stranger")
    stranger.write_bytes(b"not-ours-archive-contents!!")
    owned = stranger.read_bytes()
    tool.calls.clear()
    blocked = _run(store, db, settings, tool)
    assert blocked["failed"] >= 1
    assert stranger.read_bytes() == owned
    assert all(call[1] != "Stranger" for call in tool.calls if call[0] == "compress")

    tool.stub = True
    note.write_text("stub-me", encoding="utf-8")
    tool.calls.clear()
    stubbed = _run(store, db, settings, tool)
    assert stubbed["failed"] >= 1
    assert any(row[2] == "failed" and row[0].startswith("[第一后裔]") for row in _names(store, APP))
    store.close()


def test_source_change_during_compress_is_not_a_success(tmp_path: Path):
    db = _db()
    _game(db, APP, "Archive Game")
    source = tmp_path / "source"
    output = tmp_path / "out"
    tool_path = tmp_path / "tool.exe"
    tool_path.write_bytes(b"tool")
    folder = source / "Mod-A"
    _mod(db, APP, "Archive Game", folder, "arc-drift")
    store = ArchiveStore(tmp_path / "records.db")
    tool = FakeTool()

    def mutate(path: Path):
        (path / "note.txt").write_text("changed-while-compressing", encoding="utf-8")

    tool.mutate = mutate
    result = _run(store, db, _settings(source, output, tool_path), tool)
    assert result["compressed"] == 0 and result["failed"] == 1
    assert not (output / "Mod-A.7z").exists()
    assert list(output.glob("*.partial.7z")) == []
    assert "源目录在压缩期间发生变化" in _names(store, APP)[0][0] or any(
        "源目录在压缩期间发生变化" in row["message"]
        for row in store.items_page(store.latest_run(str(APP))["run_id"], 0)["items"]
    )
    store.close()


def test_stop_keeps_completed_work_and_restart_skips_it(tmp_path: Path):
    db = _db()
    _game(db, APP, "Archive Game")
    source = tmp_path / "source"
    output = tmp_path / "out"
    tool_path = tmp_path / "tool.exe"
    tool_path.write_bytes(b"tool")
    _mod(db, APP, "Archive Game", source / "Mod-A", "arc-stop-a")
    _mod(db, APP, "Archive Game", source / "Mod-B", "arc-stop-b")
    records = tmp_path / "records.db"
    store = ArchiveStore(records)
    tool = FakeTool()
    started = threading.Event()
    original = tool.compress

    def compress(exe, archive, folder, level, cancel):
        if folder.name == "Mod-B":
            started.set()
            if not cancel.wait(3):
                raise AssertionError("stop was not requested")
            raise ArchiveCancelled()
        return original(exe, archive, folder, level, cancel)

    tool.compress = compress
    cancel = threading.Event()
    holder: dict = {}

    def runner():
        holder["result"] = _run(store, db, _settings(source, output, tool_path), tool, cancel)

    thread = threading.Thread(target=runner)
    thread.start()
    assert started.wait(3)
    cancel.set()
    thread.join(5)
    assert holder["result"]["state"] == "stopped"
    assert (output / "Mod-A.7z").is_file()
    assert not (output / "Mod-B.7z").exists()
    assert list(output.glob("*.partial.7z")) == []
    store.close()

    resumed = ArchiveStore(records)
    again = FakeTool()
    result = _run(resumed, db, _settings(source, output, tool_path), again)
    assert [call[1] for call in again.calls if call[0] == "compress"] == ["Mod-B"]
    assert result["skipped"] == 1 and result["compressed"] == 1
    resumed.close()


def test_games_and_unsafe_paths_stay_isolated(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    db = _db()
    _game(db, APP, "Game One")
    _game(db, APP_B, "Game Two")
    source_a = tmp_path / "a"
    source_b = tmp_path / "b"
    output = tmp_path / "shared-out"
    tool_path = tmp_path / "tool.exe"
    tool_path.write_bytes(b"tool")
    _mod(db, APP, "Game One", source_a / "Same", "arc-game-a")
    _mod(db, APP_B, "Game Two", source_b / "Same", "arc-game-b")
    store = ArchiveStore(tmp_path / "records.db")
    tool = FakeTool()
    first = _run(store, db, _settings(source_a, output, tool_path, APP), tool)
    assert first["compressed"] == 1
    owned = (output / "Same.7z").read_bytes()
    tool.calls.clear()
    second = _run(store, db, _settings(source_b, output, tool_path, APP_B), tool)
    assert second["failed"] == 1 and second["compressed"] == 0
    assert (output / "Same.7z").read_bytes() == owned
    assert tool.calls == []

    nested_out = source_a / "Same" / "backup"
    with pytest.raises(ValueError, match="输出目录"):
        _run(store, db, _settings(source_a, nested_out, tool_path, APP), tool)
    missing = tmp_path / "missing-tool.exe"
    with pytest.raises(ValueError, match="找不到压缩工具"):
        _run(store, db, _settings(source_a, tmp_path / "fresh-out", missing, APP), tool)

    real = __import__("services.custom_features.mod_archive", fromlist=["is_reparse"]).is_reparse

    def linked(path: Path) -> bool:
        return path.name == "link" or real(path)

    monkeypatch.setattr("services.custom_features.mod_archive.is_reparse", linked)
    (source_a / "Same" / "link").mkdir()
    tool.calls.clear()
    unsafe = _run(store, db, _settings(source_a, output, tool_path, APP), tool)
    assert unsafe["failed"] == 1 and unsafe["compressed"] == 0
    assert tool.calls == []
    store.close()


def test_bandizip_cli_on_a_small_isolated_tree(tmp_path: Path):
    assert BC.is_file(), "本机 Bandizip bc.exe 不存在，不能把其他格式当成 7z 成功"
    db = _db()
    _game(db, APP, "Archive Game")
    source = tmp_path / "source"
    output = tmp_path / "out"
    folder = source / "Mod 中文"
    _mod(db, APP, "Archive Game", folder, "arc-bc", title="Mod 中文")
    (folder / "nested" / "pack" / "inner.txt").write_text("中文内容", encoding="utf-8")
    plain = source / "Level"
    _mod(db, APP, "Archive Game", plain, "arc-level")
    (plain / "big.txt").write_bytes(b"A" * 80_000)
    store = ArchiveStore(tmp_path / "records.db")

    class Counting(BandizipTool):
        def __init__(self):
            super().__init__()
            self.compress_calls = 0

        def compress(self, exe, archive, folder, level, cancel):
            self.compress_calls += 1
            return super().compress(exe, archive, folder, level, cancel)

    tool = Counting()
    settings = _settings(source, output, BC)
    first = _run(store, db, settings, tool)
    assert first["compressed"] == 2 and tool.compress_calls == 2
    archive = output / "Mod 中文.7z"
    assert archive.read_bytes()[:6] == _MAGIC
    calls = tool.compress_calls
    second = _run(store, db, settings, tool)
    assert second["skipped"] == 2 and second["compressed"] == 0
    assert tool.compress_calls == calls

    extracted = tmp_path / "extracted"
    flags = subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0
    completed = subprocess.run(
        [str(BC), "x", "-y", "-aoa", "-o:" + str(extracted), str(archive)],
        capture_output=True, shell=False, timeout=30, creationflags=flags,
    )
    assert completed.returncode == 0
    assert (extracted / "Mod 中文" / "note.txt").is_file()
    assert (extracted / "Mod 中文" / "nested" / "pack" / "inner.txt").read_text(encoding="utf-8") == "中文内容"

    fast = output / "level0.7z"
    best = output / "level9.7z"
    tool.compress(BC, fast, plain, 0, threading.Event())
    tool.compress(BC, best, plain, 9, threading.Event())
    assert best.stat().st_size < fast.stat().st_size

    bad = tmp_path / "bad.7z"
    data = bytearray(archive.read_bytes())
    data[-4] ^= 0xFF
    bad.write_bytes(data)
    with pytest.raises(ArchiveToolError):
        tool.test(BC, bad, threading.Event())

    archive.write_bytes(data)
    before = tool.compress_calls
    third = _run(store, db, settings, tool)
    assert third["compressed"] == 1 and third["skipped"] == 1
    assert tool.compress_calls == before + 1
    assert archive.read_bytes()[:6] == _MAGIC
    store.close()


def test_named_failure_is_kept_and_only_that_mod_is_retried(tmp_path: Path):
    db = _db()
    _game(db, APP, "Archive Game")
    source = tmp_path / "source"
    output = tmp_path / "out"
    tool_path = tmp_path / "tool.exe"
    tool_path.write_bytes(b"tool")
    _mod(db, APP, "Archive Game", source / "Keep-A", "keep-a")
    _mod(db, APP, "Archive Game", source / "Keep-B", "keep-b")
    _mod(db, APP, "Archive Game", source / "Fail-Mod", "fail-mod")
    store = ArchiveStore(tmp_path / "records.db")
    tool = FakeTool()
    tool.fail_name = "Fail-Mod"
    settings = _settings(source, output, tool_path)
    first = _run(store, db, settings, tool)
    assert first["compressed"] == 2 and first["skipped"] == 0 and first["failed"] == 1
    assert "压缩完成：成功 2，跳过 0，失败 1" in first["summary"]
    assert "失败：Fail-Mod — 受控失败：源文件被占用" in first["summary"]
    assert not (output / "Fail-Mod.7z").exists()
    stamps = {name: (output / f"{name}.7z").stat().st_mtime_ns for name in ("Keep-A", "Keep-B")}
    failed_row = next(row for row in store.items_page(first["run_id"], 0, 10)["items"] if row["status"] == "failed")
    assert failed_row["mod_name"] == "Fail-Mod"
    assert failed_row["message"] == "受控失败：源文件被占用"
    logs = store.logs_for(first["run_id"])
    assert any(row["level"] == "ERROR" and row["message"] == "Fail-Mod — 受控失败：源文件被占用" for row in logs)
    assert logs[-1]["message"].startswith("压缩完成：成功 2，跳过 0，失败 1")
    assert "失败：Fail-Mod — 受控失败：源文件被占用" in logs[-1]["message"]

    tool.fail_name = ""
    tool.calls.clear()
    second = _run(store, db, settings, tool)
    assert second["compressed"] == 1 and second["skipped"] == 2 and second["failed"] == 0
    assert [call[1] for call in tool.calls if call[0] == "compress"] == ["Fail-Mod"]
    assert {name: (output / f"{name}.7z").stat().st_mtime_ns for name in ("Keep-A", "Keep-B")} == stamps
    assert (output / "Fail-Mod.7z").is_file()
    kept = store.items_page(first["run_id"], 0, 10)["items"]
    assert any(row["status"] == "failed" and row["mod_name"] == "Fail-Mod" for row in kept)
    snap = store.snapshot(str(APP), failed_row["internal_id"], path_identity(output), config_fingerprint(9))
    assert snap is not None and snap["archive_path"].endswith("Fail-Mod.7z")
    store.close()
