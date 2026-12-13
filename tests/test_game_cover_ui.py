"""The same game cover is the identity mark on every workspace."""
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
INDEX = (ROOT / "frontend" / "web" / "index.html").read_text(encoding="utf-8")
STYLE = (ROOT / "frontend" / "web" / "style.css").read_text(encoding="utf-8")
CLOUD = (ROOT / "frontend" / "web" / "cloud_backup.css").read_text(encoding="utf-8")
STORE = (ROOT / "frontend" / "web" / "store.js").read_text(encoding="utf-8")
APP = (ROOT / "frontend" / "web" / "app.js").read_text(encoding="utf-8")
ACQUIRE = (ROOT / "frontend" / "web" / "acquisition.js").read_text(encoding="utf-8")


def test_library_refresh_stays_on_the_tab_row():
    assert "header-actions" not in INDEX
    assert 'class="browse-tab-actions"' in INDEX
    assert 'id="library-add"' in INDEX
    assert 'id="refresh"' in INDEX
    assert 'id="workspace-refresh"' not in INDEX
    assert "refreshActiveSpace" in ACQUIRE
    assert "workspace-refresh" not in ACQUIRE
    assert ".icon-button" in STYLE
    assert "width: 32px" in STYLE
    assert "height: 32px" in STYLE


def test_failed_task_actions_keep_a_140px_slot():
    block = CLOUD.split(".cloud-tasks-table th:nth-child(4)", 1)[1].split(".cloud-failed-table", 1)[0]
    assert "width: 140px" in block
    assert "flex-shrink: 0" in block
    assert "white-space: nowrap" in block
    assert "justify-content: flex-end" in block
    assert "gap: 6px" in block
    assert "height: 26px" in block
    assert "padding: 0 10px" in block
    assert "border-radius: var(--radius-control)" in block or "border-radius: 6px" in block


def test_every_game_identity_reads_the_store_cover():
    for slot in ("game-picker-cover", "cloud-game-cover", "deployment-game-mark", "acq-game-cover"):
        assert f'id="{slot}"' in INDEX
    assert "cover_url" in STORE
    assert "setCover" in STORE
    assert "paintSharedGameCover" in APP
    assert "gameCoverHtml" in APP
    assert "width: 36px" in STYLE and "height: 20px" in STYLE
    assert "width: 64px" in STYLE and "height: 36px" in STYLE
    assert "width: 64px; height: 36px" in CLOUD
    assert "AppStore.setCover" in ACQUIRE
    assert "AppStore.setGames" in APP
