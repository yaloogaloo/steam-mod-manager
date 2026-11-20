"""Static UI contract for 批量注册 entry (no production writes)."""
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]


def test_acquisition_page_has_batch_share_button_and_dialog():
    html = (REPO / "frontend" / "web" / "index.html").read_text(encoding="utf-8")
    assert 'id="acquisition-add"' in html
    assert 'id="batch-share-open"' in html
    assert "批量注册" in html
    assert 'id="batch-share-dialog"' in html
    assert "确认批量注册" in html
    # Button sits beside 添加 Mod inside the same registration entry.
    entry = html.split('class="registration-entry"', 1)[1].split("</section>", 1)[0]
    assert "acquisition-add" in entry and "batch-share-open" in entry
    assert entry.index("acquisition-add") < entry.index("batch-share-open")


def test_batch_share_assets_bundled_and_styled():
    bundle = (REPO / "frontend" / "web" / "bundle.json").read_text(encoding="utf-8")
    assert "batch_share.js" in bundle
    html = (REPO / "frontend" / "web" / "index.html").read_text(encoding="utf-8")
    assert 'class="batch-share-paste"' in html
    assert "<h3>粘贴分享内容</h3>" in html
    assert 'id="batch-share-text"' in html
    # Label must not wrap the textarea (organization-dialog label rules break width).
    paste = html.split('class="batch-share-paste"', 1)[1].split("</section>", 1)[0]
    assert "<textarea" in paste and "</label>" not in paste
    css = (REPO / "frontend" / "web" / "style.css").read_text(encoding="utf-8")
    assert "#batch-share-dialog #batch-share-text" in css
    assert "width:100%" in css
    assert "minmax(0,1fr) minmax(0,1fr)" in css
    js = (REPO / "frontend" / "web" / "batch_share.js").read_text(encoding="utf-8")
    assert "batch-share-preview" in js
    assert "batch-share-register" in js
    assert "registrationNewIds" in js
    assert "scheduleBatchShareParse" in js
    assert "runBatchShareParse" in js
