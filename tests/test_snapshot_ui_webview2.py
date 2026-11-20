"""Isolated WebView2 visual + business acceptance for deployment snapshots."""
from __future__ import annotations

import json
import os
import shutil
import struct
import subprocess
import sys
import zlib
from pathlib import Path
from uuid import uuid4

from core.db_manager import DatabaseManager
from frontend.library_adapter import LibraryAdapter
from frontend.web_bridge import LibraryBridge
from services import deployment_record
from tools.web_order_sandbox import initialize

REPO = Path(__file__).resolve().parents[1]
EVIDENCE = REPO / "_tmp" / "agent_runs" / "snapshot_refactor"
HOST_DIR = EVIDENCE / "host"
REFERENCE = REPO / "_tmp" / "reference" / "snapshot-approved.png"
WH3 = 1142710


def _png(path: Path, rgb=(40, 120, 90)) -> None:
    """Write a tiny solid PNG without third-party deps."""
    width = height = 48
    raw = b"".join(b"\x00" + bytes(rgb) * width for _ in range(height))
    compressed = zlib.compress(raw, 9)

    def chunk(tag: bytes, data: bytes) -> bytes:
        return struct.pack(">I", len(data)) + tag + data + struct.pack(">I", zlib.crc32(tag + data) & 0xFFFFFFFF)

    ihdr = struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0)
    path.write_bytes(
        b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", ihdr) + chunk(b"IDAT", compressed) + chunk(b"IEND", b"")
    )


def _seed_snapshot_states(root: Path) -> Path:
    resources = initialize(root)
    db = resources.db
    mods = db._conn.execute(
        "SELECT mod_id, internal_id, title, deploy_status, last_known_path FROM mods WHERE app_id=? ORDER BY mod_id",
        (WH3,),
    ).fetchall()
    assert len(mods) >= 3
    deployed = [m for m in mods if m["deploy_status"] == "deployed"]
    undeployed = [m for m in mods if m["deploy_status"] != "deployed"]
    assert len(deployed) >= 2 and undeployed

    # Give one deployed mod a real cover file; leave another without cover.
    cover_mod = deployed[0]
    cover_path = Path(cover_mod["last_known_path"]) / ".info" / "cover.png"
    cover_path.parent.mkdir(parents=True, exist_ok=True)
    _png(cover_path)
    db._conn.execute(
        "UPDATE mods SET cover_path=? WHERE mod_id=?",
        (str(cover_path), cover_mod["mod_id"]),
    )
    db._conn.commit()

    # Snapshot currently contains the two deployed mods.
    record = deployment_record.create_or_update_record(
        WH3,
        "一周目·美化·优化",
        mod_ids=[m["mod_id"] for m in deployed],
        db=db,
    )

    # Create missing + extra: undeploy one snapshot member, deploy the third.
    missing_pk = deployed[1]["mod_id"]
    extra_pk = undeployed[0]["mod_id"]
    db._conn.execute("UPDATE mods SET deploy_status='not_deployed' WHERE mod_id=?", (missing_pk,))
    db._conn.execute("UPDATE mods SET deploy_status='deployed' WHERE mod_id=?", (extra_pk,))
    db._conn.commit()

    # Sanity via bridge state.
    bridge = LibraryBridge(LibraryAdapter(db, writable=True), resources=resources)
    snap = bridge.execute("library", {"game": WH3})
    state = bridge.execute(
        "deployment-snapshots",
        {"game": str(WH3), "snapshot": snap["snapshot"], "record_id": int(record.id)},
    )
    counts = state["comparison"]["counts"]
    assert counts["normal"] >= 1
    assert counts["missing"] >= 1
    assert counts["extra"] >= 1
    bridge.shutdown()
    return resources.root


def test_reference_image_exists_at_approved_size():
    assert REFERENCE.is_file(), f"approved reference missing: {REFERENCE}"
    data = REFERENCE.read_bytes()
    assert data[:8] == b"\x89PNG\r\n\x1a\n"
    width, height = struct.unpack(">II", data[16:24])
    assert (width, height) == (1672, 941)


def test_snapshot_ui_live_webview2_acceptance(tmp_path):
    root = tmp_path / "sandbox"
    _seed_snapshot_states(root)
    evidence = EVIDENCE / "webview2"
    if evidence.exists():
        shutil.rmtree(evidence, ignore_errors=True)
    evidence.mkdir(parents=True, exist_ok=True)
    HOST_DIR.mkdir(parents=True, exist_ok=True)
    shutil.copy2(REFERENCE, evidence / "snapshot-approved.png")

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
            "snapshot-ui",
            "--user-data",
            str(tmp_path / "wv2"),
            "--client-width",
            "1672",
            "--client-height",
            "941",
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

    layout = scenario.get("layout") or {}
    assert layout.get("hasUpdate") is True
    assert layout.get("hasRename") is True
    assert layout.get("hasDelete") is True
    assert layout.get("legendHorizontal") is True
    assert layout.get("legendBottomOfSide") is True
    assert layout.get("dotLeftOfCover") is True
    assert layout.get("coverLeftOfText") is True
    assert layout.get("hasNormal") is True
    assert layout.get("hasMissing") is True
    assert layout.get("hasExtra") is True
    assert layout.get("noGroupSections") is True
    assert "正常" in str(layout.get("legendText") or "")
    assert "缺失部署" in str(layout.get("legendText") or "")
    assert "额外部署" in str(layout.get("legendText") or "")
    assert "共同成员" not in str(layout.get("titleText") or "")
    assert abs(float(layout.get("innerW") or 0) - 1672) <= 4, layout
    assert abs(float(layout.get("innerH") or 0) - 941) <= 8, layout

    assert (scenario.get("sameName") or {}).get("rejected") is True
    assert (scenario.get("updateDialog") or {}).get("opened") is True
    assert (scenario.get("currentDeploy") or {}).get("visible") is True

    for name in (
        "snapshot_ui_main.png",
        "snapshot_ui_layout.png",
        "snapshot_ui_same_name.png",
        "snapshot_ui_update_dialog.png",
        "snapshot_ui_current_deploy.png",
    ):
        assert (evidence / "scenes" / name).is_file(), name

    log = (evidence / "python-backend.log").read_text(encoding="utf-8")
    assert "writable=True production=False" in log
    assert str(REPO / "data" / "mod_manager.db") not in log
    assert completed.returncode == 0


def test_snapshot_update_persists_after_reopen(tmp_path):
    root = tmp_path / "persist"
    resources = initialize(root)
    db = resources.db
    bridge = LibraryBridge(LibraryAdapter(db, writable=True), resources=resources)
    snap = bridge.execute("library", {"game": WH3})
    args = {"game": str(WH3), "snapshot": snap["snapshot"]}
    state = bridge.execute("deployment-snapshots", args)
    created = bridge.execute_command(
        "snapshot-save",
        {**args, "version": state["version"], "name": "PersistMe"},
    )
    rid = created["record_id"]
    before = deployment_record.get_record_mod_ids(rid, db=db)
    # Shrink current deployed set then update.
    pk = sorted(before, key=int)[0]
    db._conn.execute("UPDATE mods SET deploy_status='not_deployed' WHERE mod_id=?", (pk,))
    db._conn.commit()
    snap = bridge.execute("library", {"game": WH3})
    args = {"game": str(WH3), "snapshot": snap["snapshot"]}
    state = bridge.execute("deployment-snapshots", args)
    bridge.execute_command(
        "snapshot-update",
        {**args, "version": state["version"], "record_id": rid, "confirm": True},
    )
    bridge.shutdown()

    # Re-open DB like a restart.
    db2 = DatabaseManager(root / "data" / "mod_manager.db")
    after = deployment_record.get_record_mod_ids(rid, db=db2)
    assert pk not in after
    assert len(after) == len(before) - 1
    db2.close()
