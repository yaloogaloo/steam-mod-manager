"""Static guard: author CSS must not force closed <dialog> into document flow.

Chromium UA hides closed dialogs with ``dialog:not([open]) { display:none }``.
Any author ``display:`` on a dialog selector without ``[open]`` / ``:not([open])``
can override that rule, leaving the modal visible in normal flow (page scroll,
wrong workspace leakage). This is the batch-share / snapshot cross-workspace
regression class.
"""
from __future__ import annotations

import re
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[1]
CSS = REPO / "frontend" / "web" / "style.css"

# Match author rules that target dialog elements and set display.
_RULE = re.compile(
    r"(?P<selectors>[^{}]+)\{(?P<body>[^{}]*)\}",
    re.MULTILINE,
)
_DISPLAY = re.compile(r"(?:^|;)\s*display\s*:", re.IGNORECASE)
# Subject (right-most simple selector) is the dialog element itself.
_DIALOG_SUBJECT = re.compile(
    r"^(dialog|#[a-zA-Z0-9_-]*dialog)([.:\[][^\s]*|::[^\s]*)*$",
    re.IGNORECASE,
)


def _subject(selector: str) -> str:
    # Drop trailing pseudo-elements; keep the right-most compound after combinators.
    token = re.split(r"\s*[>+~\s]\s*", selector.strip())[-1]
    return token


def _iter_display_dialog_rules(css: str):
    # Strip comments so commented examples do not trip the gate.
    cleaned = re.sub(r"/\*.*?\*/", "", css, flags=re.DOTALL)
    for match in _RULE.finditer(cleaned):
        selectors = " ".join(match.group("selectors").split())
        body = match.group("body")
        if not _DISPLAY.search(body):
            continue
        parts = [p.strip() for p in selectors.split(",") if p.strip()]
        for part in parts:
            subject = _subject(part)
            if not _DIALOG_SUBJECT.match(subject):
                continue
            # Safe: explicitly closed-state hide, or open-state display only.
            if "[open]" in subject or ":not([open])" in subject:
                continue
            yield part, body.strip()


def test_author_css_does_not_force_display_on_closed_dialogs():
    css = CSS.read_text(encoding="utf-8")
    offenders = list(_iter_display_dialog_rules(css))
    assert not offenders, (
        "Author CSS sets display on <dialog> without [open]/:not([open]) gating; "
        "closed dialogs may enter document flow and leak across workspaces:\n"
        + "\n".join(f"  {sel} {{ {body[:120]} }}" for sel, body in offenders)
    )


def test_batch_share_open_state_still_uses_flex_layout():
    css = CSS.read_text(encoding="utf-8")
    assert re.search(
        r"#batch-share-dialog\[open\][^{]*\{[^}]*display\s*:\s*flex",
        css,
    ), "Opened batch-share dialog must keep flex layout under [open]"


def test_static_guard_detects_ungated_display_fixture():
    """Meta-check: the detector must fail on the historical anti-pattern."""
    bad = "#batch-share-dialog{width:100%;display:flex;flex-direction:column}"
    hits = list(_iter_display_dialog_rules(bad))
    assert hits and hits[0][0].startswith("#batch-share-dialog")
    good = "#batch-share-dialog[open]{display:flex}#batch-share-dialog:not([open]){display:none}"
    assert list(_iter_display_dialog_rules(good)) == []
