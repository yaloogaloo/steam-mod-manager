"""Isolated WebView2 live acceptance for 批量注册 (parallel host build)."""
from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
from pathlib import Path
from uuid import uuid4

from core.db_manager import DatabaseManager

REPO = Path(__file__).resolve().parents[1]
EVIDENCE = REPO / "_tmp" / "agent_runs" / "batch_share_accept"
HOST_DIR = EVIDENCE / "host"
FIXTURE = REPO / "tests" / "fixtures" / "batch_share" / "stardew_share_37.txt"
STARDEW = 413150


def _seed_stardew(root: Path) -> Path:
    data = root / "data"
    data.mkdir(parents=True, exist_ok=True)
    (root / "mod").mkdir(exist_ok=True)
    (root / "incoming").mkdir(exist_ok=True)
    (root / "cache").mkdir(exist_ok=True)
    db_path = data / "mod_manager.db"
    db = DatabaseManager(db_path)
    db._conn.execute(
        "INSERT INTO games(app_id,name,updated_at) VALUES(?,?,'2026-01-01')",
        (STARDEW, "星露谷物语"),
    )
    # One existing asset so the library is non-empty and session order can be observed.
    db._conn.execute(
        "INSERT INTO mods(mod_id,app_id,internal_id,workspace_id,title,updated_at,"
        "local_size_bytes,local_size_status,deploy_status,platform) "
        "VALUES(1,?,?,?,'Existing Stardew','2026-01-01',0,'ok','not_deployed','nexus')",
        (STARDEW, str(uuid4()), "existing-1"),
    )
    db._conn.commit()
    db.close()
    (data / "mod_types.json").write_text(
        json.dumps({"games": {str(STARDEW): {"types": [{"id": 3, "name": "Type"}]}}}),
        encoding="utf-8",
    )
    return db_path


def test_batch_share_live_webview2_acceptance(tmp_path):
    root = tmp_path / "sandbox"
    _seed_stardew(root)
    evidence = EVIDENCE / "webview2"
    if evidence.exists():
        shutil.rmtree(evidence, ignore_errors=True)
    evidence.mkdir(parents=True, exist_ok=True)
    HOST_DIR.mkdir(parents=True, exist_ok=True)
    shutil.copy2(FIXTURE, evidence / "batch-share-input.txt")

    # Parallel host output — never overwrite the user's live SmmDesktop.exe.
    env = {
        **os.environ,
        "SMM_PYTHON": sys.executable,
        "SMM_WEBVIEW2_HOST_DIR": str(HOST_DIR),
    }
    env.pop("PYTEST_CURRENT_TEST", None)

    completed = subprocess.run(
        [
            sys.executable,
            str(REPO / "main.py"),
            "--host",
            "webview2",
            "--isolated-root",
            str(root),
            "--writable",
            "--evidence",
            str(evidence),
            "--probe",
            "--scenario",
            "batch-share",
            "--user-data",
            str(tmp_path / "wv2"),
        ],
        cwd=str(REPO),
        env=env,
        timeout=420,
        check=False,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
    )

    probe_path = evidence / "probe.json"
    assert probe_path.is_file(), completed.stdout + "\n" + completed.stderr
    probe = json.loads(probe_path.read_text(encoding="utf-8"))
    (evidence / "acceptance-summary.json").write_text(
        json.dumps({"returncode": completed.returncode, "probe": probe}, ensure_ascii=False, indent=2),
        encoding="utf-8",
    )
    scenario = probe.get("scenario") or {}
    assert probe.get("ok") is True, scenario
    assert scenario.get("ok") is True, scenario

    entry = scenario.get("entry") or {}
    assert entry.get("hasAdd") is True
    assert entry.get("hasBatch") is True
    assert entry.get("addLeftOfBatch") is True

    add_mod = scenario.get("addMod") or {}
    assert add_mod.get("open") is True

    assert (scenario.get("autoParse") or {}).get("done") is True, scenario.get("autoParse")
    assert (scenario.get("manualParse") or {}).get("done") is True, scenario.get("manualParse")

    preview = scenario.get("previewMeta") or {}
    assert int(preview.get("parsed") or 0) >= 37, preview
    assert int(preview.get("ready") or 0) >= 1, preview
    urls = preview.get("urls") or []
    assert any("nexusmods.com/stardewvalley/mods/45720" in str(u) for u in urls), urls

    layout = scenario.get("layout") or {}
    assert layout.get("footerInDialog") is True, layout
    assert layout.get("textFillsPaste") is True, layout
    assert layout.get("columnsBalanced") is True, layout
    assert layout.get("headingAboveText") is True, layout
    assert layout.get("textWiderThan200") is True, layout
    assert layout.get("parseVisible") is True, layout
    assert int(layout.get("rowCount") or 0) >= 37, layout
    assert float(layout.get("textWidth") or 0) >= 280, layout

    confirm = scenario.get("confirm") or {}
    assert confirm.get("confirmed") is True, confirm

    cancel = scenario.get("cancelReopen") or {}
    assert cancel.get("closed") is True
    assert cancel.get("addStill") is True

    for name in (
        "acquire_entry.png",
        "add_mod.png",
        "batch_share_open.png",
        "batch_share_preview.png",
        "batch_share_manual_parse.png",
        "batch_share_after_confirm.png",
        "library_after_batch.png",
    ):
        assert (evidence / "scenes" / name).is_file(), name

    log = (evidence / "python-backend.log").read_text(encoding="utf-8")
    assert "writable=True production=False" in log
    assert str(REPO / "data" / "mod_manager.db") not in log
    assert completed.returncode == 0

    # DB writes stayed in the isolated tree.
    db = DatabaseManager(root / "data" / "mod_manager.db")
    count = db._conn.execute(
        "SELECT COUNT(*) FROM mods WHERE app_id=?",
        (STARDEW,),
    ).fetchone()[0]
    db.close()
    assert count >= 2  # existing + at least one new registration


def test_stardew_fixture_has_exactly_37_ids():
    from services.batch_share_parse import parse_share_text

    text = FIXTURE.read_text(encoding="utf-8")
    items = parse_share_text(text, default_source="nexus", nexus_slug="stardewvalley")
    assert len(items) == 37
    assert items[0].external_id == "45720"
    assert all(i.source == "nexus" for i in items)
