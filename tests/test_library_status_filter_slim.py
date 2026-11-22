"""Library primary status menu: four deploy/content keys + real disable only."""
from __future__ import annotations

from pathlib import Path

from ui.library_query import (
    FILTER_DISABLED,
    ModFilterIndex,
    matches_status_filter,
)


REPO = Path(__file__).resolve().parents[1]
INDEX = REPO / "frontend" / "web" / "index.html"
APP_JS = REPO / "frontend" / "web" / "app.js"

ALLOWED = (
    ("all", "全部状态"),
    ("deployed", "已部署"),
    ("undeployed", "未部署"),
    ("content_missing", "内容缺失"),
    ("disabled", "已禁用"),
)
REMOVED = (
    "anomaly",
    "invalid",
    "conflict",
    "offline_present",
    "offline_missing",
    "error",
)


def test_status_select_options_are_slimmed():
    html = INDEX.read_text(encoding="utf-8")
    start = html.index('<select id="status"')
    end = html.index("</select>", start)
    block = html[start:end]
    for value, label in ALLOWED:
        assert f'value="{value}"' in block
        assert label in block
    for value in REMOVED:
        assert f'value="{value}"' not in block
    # Exactly five options in the primary status menu.
    assert block.count("<option ") == 5


def test_legacy_status_values_sanitize_in_app_js():
    text = APP_JS.read_text(encoding="utf-8")
    assert "LIBRARY_STATUS_FILTERS" in text
    assert "sanitizeLibraryStatusFilter" in text
    assert "sanitizeLibraryStatusFilter()" in text
    for value in REMOVED:
        assert f"'{value}'" not in text.split("LIBRARY_STATUS_FILTERS")[1].split(")")[0]


def _index(*, enabled: bool, deployed: bool = True) -> ModFilterIndex:
    return ModFilterIndex(
        mod_id="1" if enabled else "2",
        display_name="On" if enabled else "Off",
        steam_name="",
        notes="",
        game_name="Game",
        favorite=False,
        deployed=deployed,
        has_offline=False,
        mtime=1.0,
        sort_name="x",
        enabled=enabled,
        content_status="healthy",
    )


def test_disabled_filter_uses_mods_enabled_not_deploy_status():
    enabled = _index(enabled=True, deployed=True)
    disabled = _index(enabled=False, deployed=True)
    assert matches_status_filter(enabled, FILTER_DISABLED) is False
    assert matches_status_filter(disabled, FILTER_DISABLED) is True
    # Deployed-but-disabled is still a meaningful distinct state.
    assert disabled.deployed is True
