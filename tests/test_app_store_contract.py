"""AppStore is the only game context, and the shared tokens stay in the bundle."""
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
WEB = REPO / "frontend" / "web"


def test_store_is_the_first_script_and_css_tokens_lead_the_bundle():
    bundle = (WEB / "bundle.json").read_text(encoding="utf-8")
    assert bundle.index('"store.js"') < bundle.index('"app.js"')
    assert bundle.index('"tokens.css"') < bundle.index('"style.css"')
    store = (WEB / "store.js").read_text(encoding="utf-8")
    assert "currentAppId" in store and "noteWrite" in store and "S.assets" in store
    tokens = (WEB / "tokens.css").read_text(encoding="utf-8")
    assert "--radius-control: 6px" in tokens
    assert "--radius-card: 8px" in tokens
    assert "--radius-badge: 4px" in tokens
    css = (WEB / "style.css").read_text(encoding="utf-8")
    assert "border-radius: var(--radius-control)" in css
    assert "border-radius: var(--radius-badge)" in css
    assert ".workbench-tabs button.active" in css
    assert "border-bottom:var(--tab-underline-active)" in css


def test_workspaces_publish_writes_and_read_the_store_game():
    app = (WEB / "app.js").read_text(encoding="utf-8")
    acquire = (WEB / "acquisition.js").read_text(encoding="utf-8")
    cloud = (WEB / "cloud_backup.js").read_text(encoding="utf-8")
    assert "AppStore.adopt" in app and "AppStore.noteWrite" in app
    assert "AppStore.currentAppId" in acquire
    assert "AppStore.takeStale('library')" in acquire
    assert "AppStore.noteWrite" in cloud and "AppStore.subscribe" in cloud
    assert "cloudView.appId &&" not in cloud.split("function cloudResolveAppId", 1)[1].split("function ", 1)[0]
