"""Single HTML assembly for Qt WebEngine and WebView2. Source remains frontend/web."""
from __future__ import annotations

import json
from pathlib import Path

WEB_ROOT = Path(__file__).resolve().parent / "web"


def bundle_manifest() -> dict:
    return json.loads((WEB_ROOT / "bundle.json").read_text(encoding="utf-8"))


def assemble_page(*, channel: str = "qt") -> str:
    html = (WEB_ROOT / "index.html").read_text(encoding="utf-8")
    manifest = bundle_manifest()
    css = "\n".join((WEB_ROOT / name).read_text(encoding="utf-8") for name in manifest["css"])
    scripts = "\n".join((WEB_ROOT / name).read_text(encoding="utf-8") for name in manifest["js"])
    if channel == "webview2":
        compat = (WEB_ROOT / "qwebchannel_compat.js").read_text(encoding="utf-8")
        html = html.replace(
            '<script src="qrc:///qtwebchannel/qwebchannel.js"></script>',
            "<script>" + compat + "</script>",
        )
    html = html.replace("/*STYLE*/", css)
    html = html.replace("/*SCRIPT*/", scripts)
    return html
