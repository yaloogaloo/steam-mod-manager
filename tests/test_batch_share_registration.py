"""Batch share registration reuses existing importers (isolated DB only)."""
from __future__ import annotations

import json
import time

import pytest
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication

from frontend.batch_share_registration import preview as preview_batch_share
from frontend.batch_share_registration import start as start_batch
from frontend.library_adapter import LibraryAdapter
from frontend.registration import execute as registration_execute
from frontend.registration import preview as registration_preview
from frontend.web_bridge import LibraryBridge
from tools.web_order_sandbox import initialize

STARDEW = 413150
SAMPLE = """
（45720）意大利乡村城镇美化
（49397）sdv光影
https://www.nexusmods.com/stardewvalley/mods/20972
https://www.nexusmods.com/cyberpunk2077/mods/12
https://steamcommunity.com/sharedfiles/filedetails/?id=888001122
"""


@pytest.fixture
def setup(tmp_path):
    app = QApplication.instance() or QApplication([])
    root = initialize(tmp_path / "batch-share")
    root.path("incoming").mkdir(exist_ok=True)
    root.db.update_game_deploy_config(STARDEW, name="Stardew Valley", deploy_type="folder_copy")
    bridge = LibraryBridge(LibraryAdapter(root.db, writable=True), resources=root)
    snap = bridge.execute("library", {"game": STARDEW})
    args = {"game": str(STARDEW), "snapshot": snap["snapshot"]}
    yield app, root, bridge, args
    bridge.shutdown()
    root.db.close()


def test_preview_marks_ready_mismatch_and_steam(setup):
    _, root, bridge, args = setup
    result = preview_batch_share(
        bridge,
        {
            **args,
            "text": SAMPLE,
            "default_source": "nexus",
        },
    )
    by_id = {row["external_id"]: row for row in result["rows"] if row.get("external_id")}
    assert by_id["45720"]["state"] == "ready"
    assert by_id["49397"]["state"] == "ready"
    assert by_id["20972"]["state"] == "ready"
    assert by_id["12"]["state"] == "game_mismatch"
    assert by_id["888001122"]["state"] == "ready"
    assert by_id["888001122"]["source"] == "steam"
    assert result["counts"]["ready"] >= 4


def test_batch_register_reuses_importer_and_skips_existing(setup):
    app, root, bridge, args = setup
    preview = preview_batch_share(
        bridge,
        {
            **args,
            "text": "（45720）a\n（49397）b\n（45720）dup",
            "default_source": "nexus",
        },
    )
    ready_ids = [row["id"] for row in preview["rows"] if row["state"] == "ready"]
    assert len(ready_ids) == 2

    # Seed one as already registered via the same importer path.
    draft = registration_preview(
        bridge,
        {
            **args,
            "kind": "url",
            "platform": "Nexus",
            "url": "https://www.nexusmods.com/stardewvalley/mods/45720",
            "title": "",
        },
    )
    first = registration_execute(
        bridge,
        "registration-save",
        {**args, "draft": draft["draft"], "confirm_nexus_identity": True},
    )
    assert first["success"] is True

    # Refresh preview so 45720 becomes existing.
    preview2 = preview_batch_share(
        bridge,
        {
            **args,
            "text": "（45720）a\n（49397）b",
            "default_source": "nexus",
        },
    )
    assert {r["external_id"]: r["state"] for r in preview2["rows"] if r.get("external_id")} == {
        "45720": "existing",
        "49397": "ready",
    }
    ids = [r["id"] for r in preview2["rows"] if r["enabled"]]

    done = []

    def on_response(payload):
        data = json.loads(payload)
        if data.get("request") == "batch-1":
            done.append(data)

    bridge.response.connect(on_response)
    start_batch(
        bridge,
        "batch-1",
        "batch-share-register",
        {**args, "preview": preview2["preview"], "ids": ids, "_busy_key": "acquire:" + str(STARDEW)},
    )
    bridge._busy.add("acquire:" + str(STARDEW))
    for _ in range(800):
        if done:
            break
        QTest.qWait(20)
        app.processEvents()
        time.sleep(0.01)
    assert done, "batch worker did not finish"
    result = done[0]["result"]
    assert result["action"] == "batch-share-register"
    states = {item["external_id"]: item["state"] for item in result["items"]}
    assert states["45720"] == "skipped"
    assert states["49397"] == "success"
    # Real DB rows via existing registration chain.
    row = root.db._conn.execute(
        "SELECT COUNT(*) FROM mods WHERE app_id=? AND lower(platform)='nexus'",
        (STARDEW,),
    ).fetchone()[0]
    assert row >= 2
