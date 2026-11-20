"""Fail-closed isolation for WH3 order / used_mods writes (incident gate).

Covers pytest paths and a non-pytest subprocess probe — the same class of
script that previously leaked into production ``config/load_order/wh3.json``.
"""
from __future__ import annotations

import hashlib
import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

from core.paths import load_order_dir, project_root
from services.mutation_context import (
    MutationBoundaryError,
    activate_test_context,
    assert_mutation_allowed,
    describe_writable_targets,
    reset_mutation_context,
    suspend_mutation_context,
)
from services.wh3_activation import save_saved_order, sync_used_mods_txt, used_mods_path

REPO = Path(__file__).resolve().parents[1]
PROD_WH3 = REPO / "config" / "load_order" / "wh3.json"
PROBE = (
    REPO
    / "_tmp"
    / "agent_runs"
    / "incident_isolation"
    / "non_pytest_order_probe.py"
)
EVIDENCE = REPO / "_tmp" / "agent_runs" / "incident_isolation"


def _sha(path: Path) -> str | None:
    if not path.is_file():
        return None
    return hashlib.sha256(path.read_bytes()).hexdigest()


def test_isolated_order_write_stays_under_tmp(tmp_path: Path):
    before = _sha(PROD_WH3)
    targets = describe_writable_targets()
    assert targets["mode"] == "test"
    assert targets["isolate_root"]
    order_dir = load_order_dir()
    assert order_dir.resolve() != (REPO / "config" / "load_order").resolve()
    assert "_tmp" in str(order_dir.resolve()) or "_smm_isolate" in str(
        order_dir.resolve()
    )
    token = "11111111-1111-4111-8111-111111111111"
    save_saved_order([token])
    written = order_dir / "wh3.json"
    assert written.is_file()
    assert token in written.read_text(encoding="utf-8")
    assert _sha(PROD_WH3) == before


def test_missing_context_refuses_order_write(tmp_path: Path):
    before = _sha(PROD_WH3)
    token = suspend_mutation_context()
    try:
        with pytest.raises(MutationBoundaryError, match="no explicit"):
            save_saved_order(["22222222-2222-4222-8222-222222222222"])
    finally:
        reset_mutation_context(token)
    assert _sha(PROD_WH3) == before


def test_explicit_production_order_path_refused(tmp_path: Path):
    before = _sha(PROD_WH3)
    with pytest.raises(MutationBoundaryError, match="production"):
        assert_mutation_allowed(PROD_WH3)
    assert _sha(PROD_WH3) == before


def test_unauthorized_absolute_path_refused(tmp_path: Path):
    foreign = Path("C:/Windows/Temp/smm_should_refuse_used_mods.txt")
    with pytest.raises(MutationBoundaryError):
        assert_mutation_allowed(foreign)


def test_used_mods_only_under_isolate(tmp_path: Path):
    install = tmp_path / "game_install"
    install.mkdir()
    target = used_mods_path(install)
    # sync with empty DB still needs mutation on target; may no-op if text equal
    from core.db_manager import DatabaseManager

    db = DatabaseManager(tmp_path / "iso.db")
    db.update_game_deploy_config(
        1142710,
        name="WH3",
        install_path=str(install),
        mod_path=str(tmp_path / "data"),
        workshop_path=str(tmp_path / "workshop" / "content" / "1142710"),
    )
    (tmp_path / "workshop" / "content" / "1142710").mkdir(parents=True)
    path, wrote = sync_used_mods_txt(db, library_root=tmp_path / "lib")
    assert path == target
    assert target.is_file() or wrote is False or target.is_file()
    # Production used_mods must remain untouched — we never pointed at it.
    assert str(target.resolve()).startswith(str(tmp_path.resolve()))
    db.close()


def test_production_root_cannot_be_test_root():
    with pytest.raises(MutationBoundaryError, match="production path"):
        activate_test_context([project_root()])


def test_non_pytest_probe_fail_closed_and_isolated():
    """Reproduce the incident entry (bare python) and prove the gate."""
    EVIDENCE.mkdir(parents=True, exist_ok=True)
    assert PROBE.is_file(), f"missing probe script {PROBE}"
    before = _sha(PROD_WH3)
    env = {**os.environ}
    env.pop("PYTEST_CURRENT_TEST", None)
    # Keep SMM_TEST_DB out so this matches an agent scratch process.
    env.pop("SMM_TEST_DB", None)
    completed = subprocess.run(
        [sys.executable, str(PROBE)],
        cwd=str(REPO),
        env=env,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        check=False,
        timeout=60,
    )
    report_path = EVIDENCE / "non_pytest_probe_report.json"
    assert report_path.is_file(), completed.stdout + completed.stderr
    report = json.loads(report_path.read_text(encoding="utf-8"))
    assert completed.returncode == 0, report
    assert report.get("no_context_refused") is True
    assert report.get("isolated_write_ok") is True
    assert report.get("prod_path_refused") is True
    assert report.get("production_wh3_unchanged") is True
    assert report.get("isolated_order_under_tmp") is True
    assert _sha(PROD_WH3) == before == report.get("prod_wh3_sha_before")
