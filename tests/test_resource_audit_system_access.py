"""Resource audit: OS plumbing and the granted archive tool, never wider.

ArchiveXL (Nexus 4198) and Valby Outfit (Nexus 16187, ``.rar``) both failed
deploys with ``业务出现未准入的资源访问``. The audit treated CPython's own
subprocess plumbing as unadmitted business paths:

* ``open('nul')`` — Windows NUL device used by ``platform.system()`` probes.
* ``open(<int fd>)`` — CPython's subprocess stdout/stderr pipe handles.
* ``subprocess.Popen`` of the bundled UnRAR/7z extractor.

These tests pin the corrected boundary: that plumbing and that one exact
extraction command line are admitted, while every other file path, traversal,
device path and external program stays denied.
"""

from __future__ import annotations

import io
import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

from core.db_manager import DatabaseManager
from services import business_resources
from services.business_resources import BusinessResources, archive_tool_runner

REPO = Path(__file__).resolve().parents[1]


@pytest.fixture()
def resources(tmp_path: Path):
    root = tmp_path / "business"
    for name in ("data", "mod", "cache", "config", "logs", "incoming", "bin/tools"):
        (root / name).mkdir(parents=True, exist_ok=True)
    (root / "config" / "game_capabilities.json").write_bytes(
        (REPO / "config" / "game_capabilities.json").read_bytes()
    )
    DatabaseManager.reset_instance()
    db = DatabaseManager(root / "data" / "mod_manager.db")
    source = root / "mod" / "Game" / "Archive Mod"
    source.mkdir(parents=True)
    archive = source / "payload.rar"
    archive.write_bytes(b"Rar!\x1a\x07\x00")
    yield BusinessResources(root, db), archive
    db.close()
    DatabaseManager.reset_instance()


def _unrar(resources: BusinessResources) -> Path:
    """Copy the bundled UnRAR inside the isolated root (production layout)."""
    tool = resources.path("bin/tools/UnRAR.exe")
    shutil.copy2(REPO / "bin" / "tools" / "UnRAR.exe", tool)
    return tool


def _patch_tool(monkeypatch: pytest.MonkeyPatch, tool: Path) -> None:
    monkeypatch.setattr(
        "services.importers.archive.resolve_bundled_unrar_tool", lambda: tool
    )
    monkeypatch.setattr(
        "services.importers.archive.find_system_unrar_executable", lambda: None
    )
    monkeypatch.setattr("services.importers.archive.find_7z_executable", lambda: None)


def test_null_device_and_pipe_descriptors_are_admitted(resources) -> None:
    """``os.devnull`` and CPython subprocess pipe descriptors are not paths."""
    resources, _archive = resources
    with resources.bind() as scope:
        with open(os.devnull, "w", encoding="utf-8") as sink:
            sink.write("discarded")
        read_fd, write_fd = os.pipe()
        with io.open(read_fd, "rb") as reader, io.open(write_fd, "wb") as writer:
            writer.write(b"x")
            writer.flush()
            assert reader.read(1) == b"x"
    assert scope.violations == []


def test_granted_archive_tool_runs_under_audit(
    resources, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The exact granted extractor command runs; nothing else changes."""
    resources, archive = resources
    tool = _unrar(resources)
    _patch_tool(monkeypatch, tool)
    with resources.bind() as scope:
        with archive_tool_runner([str(tool)], archive):
            completed = subprocess.run(
                [str(tool)],
                capture_output=True,
                text=True,
                check=False,
            )
        assert completed.returncode is not None
    assert scope.violations == []


def test_granted_tool_cannot_run_a_different_command(
    resources, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The grant is one exact command line, not a reusable tool permission."""
    resources, archive = resources
    tool = _unrar(resources)
    _patch_tool(monkeypatch, tool)
    with pytest.raises(PermissionError):
        with resources.bind() as scope:
            with archive_tool_runner([str(tool), "x", "payload.rar"], archive):
                raised = False
                try:
                    subprocess.run([str(tool), "lb", "payload.rar"], check=False)
                except PermissionError:
                    raised = True
                assert raised
    assert scope.violations


def test_ungranted_external_program_is_denied(resources) -> None:
    resources, _archive = resources
    with pytest.raises(PermissionError):
        with resources.bind() as scope:
            raised = False
            try:
                subprocess.run([sys.executable, "-c", "pass"], check=False)
            except PermissionError:
                raised = True
            assert raised
    assert scope.violations


def test_grant_rejects_a_foreign_executable(resources) -> None:
    resources, archive = resources
    with pytest.raises(PermissionError):
        with archive_tool_runner([sys.executable], archive):
            pass


def test_path_outside_root_is_still_denied(resources) -> None:
    resources, _archive = resources
    outside = REPO / "main.py"
    with pytest.raises(PermissionError):
        with resources.bind() as scope:
            raised = False
            try:
                outside.open("rb").close()
            except PermissionError:
                raised = True
            assert raised
    assert scope.violations


def test_traversal_and_absolute_write_outside_root_are_denied(
    resources, tmp_path: Path
) -> None:
    resources, _archive = resources
    escape = tmp_path / "business" / ".." / "escape.txt"
    with pytest.raises(PermissionError):
        with resources.bind() as scope:
            raised = 0
            for target in (escape, tmp_path / "outside.txt"):
                try:
                    target.open("w", encoding="utf-8").close()
                except PermissionError:
                    raised += 1
            assert raised == 2
    assert scope.violations


def test_nul_exemption_is_device_only_not_a_name_pattern() -> None:
    """Only the reserved NUL device is exempt; no name/pattern whitelist."""
    assert business_resources._is_nt_null_device("nul")
    assert business_resources._is_nt_null_device(" NUL ")
    assert not business_resources._is_nt_null_device("nul.txt")
    assert not business_resources._is_nt_null_device("con")
    assert not business_resources._is_nt_null_device(r"\\.\PhysicalDrive0")
    assert not business_resources._is_nt_null_device(r"D:\Games\nul")
    assert not business_resources._descriptor_is_not_a_file(-1)


def test_audit_predicates_are_typed_not_name_based() -> None:
    """Guards the fix itself: no string blacklist/whitelist of paths."""
    assert business_resources._is_nt_null_device("nul")
    assert business_resources._is_nt_null_device(" NUL ")
    assert not business_resources._is_nt_null_device("nul.txt")
    assert not business_resources._is_nt_null_device("con")
    assert not business_resources._is_nt_null_device(r"D:\Games\nul")
    assert not business_resources._descriptor_is_not_a_file(-1)
    read_fd, write_fd = os.pipe()
    try:
        if os.name == "nt":
            assert business_resources._descriptor_is_not_a_file(read_fd)
            assert business_resources._descriptor_is_not_a_file(write_fd)
    finally:
        os.close(read_fd)
        os.close(write_fd)
