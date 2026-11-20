"""WH3 Workshop read-only probe: legitimate Junctions pass; unsafe links stay rejected.

Write authorization via ``checked_resource_path`` / ``validate_write`` must remain
strict — this suite proves the diagnostic split, not a write widen.
"""
from __future__ import annotations

import os
import subprocess
from pathlib import Path

import pytest

from services.business_resources import checked_resource_path
from services.wh3_workshop_probe import probe_wh3_workshop_member

WH3 = 1142710


def _junction(link: Path, target: Path) -> None:
    if os.name != "nt":
        link.symlink_to(target, target_is_directory=True)
        return
    link.parent.mkdir(parents=True, exist_ok=True)
    result = subprocess.run(
        ["cmd", "/d", "/c", "mklink", "/J", str(link), str(target)],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        check=False,
    )
    if result.returncode != 0:
        pytest.skip("junction creation unavailable: " + (result.stderr or result.stdout or ""))


def _layout(tmp_path: Path):
    library = tmp_path / "library"
    managed = library / "Some Mod"
    managed.mkdir(parents=True)
    (managed / "payload.pack").write_bytes(b"PACK")
    workshop = tmp_path / "steamapps" / "workshop" / "content" / str(WH3)
    workshop.mkdir(parents=True)
    return library, managed, workshop


def test_checked_resource_path_still_rejects_legit_junction(tmp_path: Path):
    """Regression anchor: write-oriented check remains RED on Junction leaves."""
    library, managed, workshop = _layout(tmp_path)
    link = workshop / "1001"
    _junction(link, managed)
    with pytest.raises(PermissionError) as raised:
        checked_resource_path(workshop, link)
    assert "1001" in str(raised.value)


def test_legitimate_workshop_junction_probe_passes(tmp_path: Path):
    library, managed, workshop = _layout(tmp_path)
    link = workshop / "1001"
    _junction(link, managed)
    # Precondition: old path would fail
    with pytest.raises(PermissionError):
        checked_resource_path(workshop, link)
    result = probe_wh3_workshop_member(
        workshop_path=str(workshop),
        workspace_id="1001",
        managed_path=str(managed),
        library_root=library,
    )
    assert result.ok is True
    assert result.via_junction is True
    assert result.pack_count >= 1
    assert result.warning == ""


def test_out_of_root_junction_rejected(tmp_path: Path):
    library, _managed, workshop = _layout(tmp_path)
    outside = tmp_path / "outside" / "foreign"
    outside.mkdir(parents=True)
    (outside / "x.pack").write_bytes(b"X")
    link = workshop / "1002"
    _junction(link, outside)
    result = probe_wh3_workshop_member(
        workshop_path=str(workshop),
        workspace_id="1002",
        managed_path=str(library / "Some Mod"),
        library_root=library,
    )
    assert result.ok is False
    assert result.code == "out_of_root"


def test_broken_junction_rejected(tmp_path: Path):
    library, managed, workshop = _layout(tmp_path)
    missing = tmp_path / "gone" / "missing"
    # Create junction to a path that will not exist (parent may be created by mklink)
    missing.parent.mkdir(parents=True, exist_ok=True)
    link = workshop / "1003"
    _junction(link, missing)
    # Ensure target does not exist
    if missing.exists():
        if missing.is_dir():
            missing.rmdir()
        else:
            missing.unlink()
    result = probe_wh3_workshop_member(
        workshop_path=str(workshop),
        workspace_id="1003",
        managed_path=str(managed),
        library_root=library,
    )
    assert result.ok is False
    assert result.code in {"broken_junction", "out_of_root", "target_mismatch"}


def test_loop_junction_rejected(tmp_path: Path):
    if os.name != "nt":
        pytest.skip("loop junction fixture uses Windows junctions")
    library, managed, workshop = _layout(tmp_path)
    a = workshop / "1004"
    b = tmp_path / "loop_b"
    b.mkdir()
    # A -> B, then replace B with junction to A (cycle)
    _junction(a, b)
    b.rmdir()
    _junction(b, a)
    result = probe_wh3_workshop_member(
        workshop_path=str(workshop),
        workspace_id="1004",
        managed_path=str(managed),
        library_root=library,
    )
    assert result.ok is False
    assert result.code in {"loop_junction", "broken_junction", "out_of_root"}


def test_target_mismatch_rejected(tmp_path: Path):
    library, managed, workshop = _layout(tmp_path)
    other = library / "Other Mod"
    other.mkdir()
    (other / "y.pack").write_bytes(b"Y")
    link = workshop / "1005"
    _junction(link, other)
    result = probe_wh3_workshop_member(
        workshop_path=str(workshop),
        workspace_id="1005",
        managed_path=str(managed),
        library_root=library,
    )
    assert result.ok is False
    assert result.code == "target_mismatch"


def test_missing_pack_diagnosis(tmp_path: Path):
    library = tmp_path / "library"
    managed = library / "Empty Mod"
    managed.mkdir(parents=True)
    workshop = tmp_path / "steamapps" / "workshop" / "content" / str(WH3)
    workshop.mkdir(parents=True)
    link = workshop / "1006"
    _junction(link, managed)
    result = probe_wh3_workshop_member(
        workshop_path=str(workshop),
        workspace_id="1006",
        managed_path=str(managed),
        library_root=library,
    )
    assert result.ok is False
    assert result.code == "missing_pack"
    assert "包缺失" in result.warning


def test_plain_directory_with_pack_passes(tmp_path: Path):
    library, managed, workshop = _layout(tmp_path)
    # Copy-like plain workshop folder (no junction)
    plain = workshop / "1007"
    plain.mkdir()
    (plain / "z.pack").write_bytes(b"Z")
    result = probe_wh3_workshop_member(
        workshop_path=str(workshop),
        workspace_id="1007",
        managed_path=str(managed),
        library_root=library,
    )
    assert result.ok is True
    assert result.via_junction is False
    assert result.pack_count >= 1


def test_workshop_write_protection_unchanged(tmp_path: Path):
    from core.db_manager import DatabaseManager
    from services.production_resources import ProductionResources

    root = tmp_path / "app"
    (root / "data").mkdir(parents=True)
    library, managed, workshop = _layout(tmp_path / "prod")
    link = workshop / "1008"
    _junction(link, managed)
    game = tmp_path / "game"
    game.mkdir()
    db = DatabaseManager(root / "data" / "mod_manager.db")
    db.update_game_deploy_config(
        WH3,
        install_path=str(game),
        mod_path=str(game / "data"),
        workshop_path=str(workshop),
    )
    resources = ProductionResources(root, db, library)
    try:
        probe = probe_wh3_workshop_member(
            workshop_path=str(workshop),
            workspace_id="1008",
            managed_path=str(managed),
            library_root=library,
        )
        assert probe.ok is True
        with pytest.raises(PermissionError):
            resources.validate_write(link / "payload.pack")
        with pytest.raises(PermissionError):
            resources.validate_write(workshop / "1008" / "payload.pack")
    finally:
        db.close()


def test_deployment_helper_prefers_probe_over_validate(tmp_path: Path):
    """deployment.wh3_row_warning must tolerate Junctions that validate() rejects."""
    from types import SimpleNamespace
    from frontend.deployment import wh3_row_warning

    library, managed, workshop = _layout(tmp_path)
    link = workshop / "2001"
    _junction(link, managed)

    class FakeResources:
        def path(self, name):
            assert name == "mod"
            return library

        def validate(self, value):
            raise PermissionError(f"资源路径包含链接或 reparse point：{value}")

    asset = SimpleNamespace(
        workspace_id="2001",
        managed_path=str(managed),
    )
    config = SimpleNamespace(workshop_path=str(workshop))
    with pytest.raises(PermissionError):
        FakeResources().validate(link)
    assert wh3_row_warning(FakeResources(), config, asset) == ""
