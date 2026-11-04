"""Independent archive-record database. It is not the SMM business database."""
from __future__ import annotations

from pathlib import Path

from services.custom_features.archive_records import SUGGESTED_SETTINGS, ArchiveStore


def _values(source: str, output: str, tool: str, level: int = 9) -> dict:
    return {
        "source_dir": source,
        "output_dir": output,
        "tool_path": tool,
        "format": "7z",
        "level": level,
        "open_output": False,
    }


def test_settings_are_stored_per_game_and_defaults_are_not_a_rule(tmp_path: Path):
    store = ArchiveStore(tmp_path / "custom_features" / "mod_archive_records.db")
    unset = store.settings_for("1091500")
    assert unset["saved"] is False
    assert unset["source_dir"] == SUGGESTED_SETTINGS["source_dir"]
    store.save_settings("1091500", _values(r"E:\one", r"F:\one", r"D:\one\bc.exe", 9), "2026-10-27 13:00:00")
    store.save_settings("220", _values(r"E:\two", r"G:\two", r"D:\two\bc.exe", 5), "2026-10-27 13:01:00")
    assert store.settings_for("1091500")["source_dir"] == r"E:\one"
    assert store.settings_for("220")["output_dir"] == r"G:\two"
    assert store.settings_for("220")["level"] == 5
    assert store.settings_for("999")["saved"] is False
    store.close()


def test_failed_attempt_does_not_erase_the_success_snapshot(tmp_path: Path):
    store = ArchiveStore(tmp_path / "records.db")
    success = {
        "game_id": "7",
        "internal_id": "id-a",
        "mod_pk": 4,
        "output_identity": "out",
        "config_fingerprint": "cfg",
        "source_identity": "src",
        "source_folder": r"E:\src\Mod",
        "archive_path": r"F:\out\Mod.7z",
        "content_fingerprint": "finger-a",
        "archive_size": 120,
        "archive_mtime_ns": 50,
        "succeeded_at": "2026-10-27 13:00:00",
    }
    store.write_success(success)
    run_id = store.begin_run("7", r"E:\src", r"F:\out", "2026-10-27 13:05:00")
    store.add_item({
        "run_id": run_id,
        "game_id": "7",
        "internal_id": "id-a",
        "mod_name": "Mod",
        "kind": "error",
        "status": "failed",
        "archive_path": "",
        "archive_size": None,
        "message": "压缩失败",
        "created_at": "2026-10-27 13:05:01",
    })
    store.finish_run(run_id, "finished", "完成 · 压缩 0 · 跳过 0 · 失败 1", "2026-10-27 13:05:02")
    snap = store.snapshot("7", "id-a", "out", "cfg")
    assert snap["content_fingerprint"] == "finger-a"
    assert snap["archive_size"] == 120
    page = store.items_page(run_id, 0)
    assert page["failed"] == 1 and page["compressed"] == 0
    assert page["items"][0]["status"] == "failed"

    for index in range(25):
        store.add_item({
            "run_id": run_id,
            "game_id": "7",
            "internal_id": f"id-{index}",
            "mod_name": f"Mod {index}",
            "kind": "skip",
            "status": "skipped",
            "archive_path": "",
            "archive_size": None,
            "message": "",
            "created_at": "2026-10-27 13:06:00",
        })
    first = store.items_page(run_id, 0)
    second = store.items_page(run_id, 1)
    assert first["total"] == 26 and len(first["items"]) == 20 and len(second["items"]) == 6
    assert first["items"][0]["status"] == "failed" and first["items"][0]["message"] == "压缩失败"
    assert store.snapshot("8", "id-a", "out", "cfg") is None
    store.add_item({
        "run_id": run_id,
        "game_id": "7",
        "internal_id": "id-late",
        "mod_name": "Late Fail",
        "kind": "error",
        "status": "failed",
        "archive_path": "",
        "archive_size": None,
        "message": "受控失败",
        "created_at": "2026-10-27 13:07:00",
    })
    visible = store.items_page(run_id, 0, 2)
    assert [row["status"] for row in visible["items"]] == ["failed", "failed"]
    assert "Late Fail" in [row["mod_name"] for row in visible["items"]]
    assert visible["failed"] == 2
    store.close()
