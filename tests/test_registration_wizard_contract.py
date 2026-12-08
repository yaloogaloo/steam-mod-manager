"""Static + directed contract for the unified Add-Mod wizard."""
from __future__ import annotations

import re
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
WEB = REPO / "frontend" / "web"


def test_wizard_html_has_unified_modes_and_steps():
    html = (WEB / "index.html").read_text(encoding="utf-8")
    dialog = html[html.index('id="registration-dialog"') : html.index("</dialog>", html.index('id="registration-dialog"'))]
    for mode in ("folder", "zip", "batch", "url", "offline", "workshop"):
        assert f'data-reg-mode="{mode}"' in dialog
    assert "选择来源与方式" in dialog
    assert "填写 Mod 信息" in dialog
    assert "确认并注册" in dialog
    assert "下一步：填写信息" in dialog
    assert 'id="other-create-inline"' in dialog
    assert "预览注册" in dialog  # hidden sync submit retained for pipeline
    # Duplicate visible selectors removed
    assert "导入本地内容" not in dialog
    assert "使用旧版对应来源身份规则" not in dialog


def test_wizard_js_mode_maps_to_pipeline():
    js = (WEB / "registration.js").read_text(encoding="utf-8")
    assert "wizardInputMode" in js
    assert "setWizardInputMode" in js
    assert "选择 Mod 压缩包" in js
    assert "选择批量父目录" in js
    assert "下一步：确认预览" in js
    # Must keep existing RPC actions
    for action in ("registration-preview", "import-folder", "import-zip", "registration-save"):
        assert action in js


def test_other_reuses_common_wizard():
    other = (WEB / "other_registration.js").read_text(encoding="utf-8")
    assert "wizard-belonging" in other or "fillOtherBelongingSelect" in other
    assert "other-import-panel" not in other
    assert "prompt(" not in other
    assert "openOtherRegistration" in other
    html = (WEB / "index.html").read_text(encoding="utf-8")
    assert "other-import-panel" not in html
    assert 'id="wizard-belonging"' in html


def test_registration_dialog_display_is_open_gated():
    css = (WEB / "style.css").read_text(encoding="utf-8")
    assert re.search(r"#registration-dialog:not\(\[open\]\)\s*\{[^}]*display\s*:\s*none", css)
    assert re.search(r"#registration-dialog\[open\]\s*\{[^}]*display\s*:\s*flex", css)
    # No ungated display on the dialog root
    for match in re.finditer(r"#registration-dialog([^{]*)\{([^}]*)\}", css):
        sel, body = match.group(1), match.group(2)
        if "display" not in body:
            continue
        subject = "#registration-dialog" + sel.split(",")[0]
        # footer / scroll / nested are fine
        if any(x in subject for x in ("footer", "wizard", "header", "form", " ")):
            continue
        assert "[open]" in subject or ":not([open])" in subject, subject
