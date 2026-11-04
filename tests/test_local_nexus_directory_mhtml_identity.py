"""Local Nexus folder registration: discover identity from directory offline pages."""
from __future__ import annotations

from email.message import EmailMessage
from pathlib import Path

import pytest
from PySide6.QtWidgets import QApplication

from frontend.library_adapter import LibraryAdapter
from frontend.web_bridge import LibraryBridge
from services.importers.directory_batch import discover_offline_pages
from services.importers.offline_admission import resolve_directory_nexus_identity
from services.offline.mhtml import extract_mhtml
from services.offline.nexus_html_parser import parse_nexus_offline_html
from tools.web_order_sandbox import initialize


@pytest.fixture
def registration(tmp_path):
    app = QApplication.instance() or QApplication([])
    r = initialize(tmp_path / "local-nexus-mhtml")
    r.path("incoming").mkdir()
    for game, name in [
        (1091500, "Cyberpunk 2077"),
        (2054972, "Dragon's Dogma 2"),
        (916440, "Anno 1800"),
    ]:
        r.db.update_game_deploy_config(game, name=name, deploy_type="folder_copy")
    b = LibraryBridge(LibraryAdapter(r.db, writable=True), resources=r)

    def context(game):
        snapshot = b.execute("library", {"game": game})
        return {"game": str(game), "snapshot": snapshot["snapshot"]}

    yield app, r, b, context
    while not b.shutdown():
        app.processEvents()
    r.db.close()


def _chrome_like_mhtml(path: Path, *, slug: str, mod_id: str, title: str = "Sample Mod") -> Path:
    """Chrome-style multipart MHTML with Snapshot-Content-Location + og:url."""
    boundary = "----MultipartBoundary_SmmNexusIdentity"
    html = (
        "<!DOCTYPE html><html><head>"
        f'<meta property="og:url" content="https://www.nexusmods.com/{slug}/mods/{mod_id}">'
        f'<meta property="og:title" content="{title}">'
        f"<title>{title} at Nexus Mods</title>"
        "</head><body>"
        f'<div data-mod-id="{mod_id}"><h1>{title}</h1><p>Nexus Mods offline page</p></div>'
        "</body></html>"
    )
    # quoted-printable style soft breaks like browser saves
    qp_html = html.replace("=", "=3D")
    body = f"""From: <Saved by Browser>
Snapshot-Content-Location: https://www.nexusmods.com/{slug}/mods/{mod_id}?tab=description
Subject: {title}
Date: Sat, 25 Oct 2026 00:00:00 +0000
MIME-Version: 1.0
Content-Type: multipart/related;
\ttype="text/html";
\tboundary="{boundary}"

--{boundary}
Content-Type: text/html; charset="utf-8"
Content-Transfer-Encoding: quoted-printable
Content-Location: https://www.nexusmods.com/{slug}/mods/{mod_id}

{qp_html}

--{boundary}--
"""
    path.write_bytes(body.encode("utf-8"))
    return path


def test_mhtml_extracts_cyberpunk_7125(tmp_path: Path) -> None:
    mhtml = _chrome_like_mhtml(
        tmp_path / "arasaka.mhtml", slug="cyberpunk2077", mod_id="7125", title="Arasaka Cyberarms UV"
    )
    html, _assets, _cid = extract_mhtml(mhtml)
    index = tmp_path / "index.html"
    index.write_text(html, encoding="utf-8")
    candidates = parse_nexus_offline_html(index)
    assert candidates.source_url == "https://www.nexusmods.com/cyberpunk2077/mods/7125"
    assert candidates.external_id == "7125"
    assert "Arasaka" in (candidates.title or "")


def test_discover_offline_pages_includes_html_and_mhtml(tmp_path: Path) -> None:
    root = tmp_path / "mod"
    root.mkdir()
    (root / "payload.archive").write_bytes(b"mod-body")
    _chrome_like_mhtml(root / "page.mhtml", slug="cyberpunk2077", mod_id="7125")
    (root / "readme.html").write_text("<html><body>docs</body></html>", encoding="utf-8")
    found = discover_offline_pages(root)
    assert {p.name for p in found} == {"page.mhtml", "readme.html"}


def test_preview_uses_directory_mhtml_when_url_empty(registration) -> None:
    _app, r, b, context = registration
    args = context(1091500)
    source = r.path("incoming/arasaka-arms")
    source.mkdir()
    (source / "payload.archive").write_bytes(b"ARCHIVE")
    _chrome_like_mhtml(
        source / "Arasaka Cyberarms UV.mhtml",
        slug="cyberpunk2077",
        mod_id="7125",
        title="Arasaka Cyberarms UV",
    )
    draft = b.execute(
        "registration-preview",
        {
            **args,
            "kind": "local",
            "platform": "Nexus",
            "format": "folder",
            "source": str(source),
            "title": "",
            "url": "",
        },
    )
    assert draft["source_url"] == "https://www.nexusmods.com/cyberpunk2077/mods/7125"
    assert draft["external_id"] == "7125"
    assert draft["platform"] == "Nexus"


def test_preview_prefers_explicit_url_over_directory_page(registration) -> None:
    _app, r, b, context = registration
    args = context(1091500)
    source = r.path("incoming/explicit-url")
    source.mkdir()
    (source / "payload.archive").write_bytes(b"ARCHIVE")
    _chrome_like_mhtml(source / "page.mhtml", slug="cyberpunk2077", mod_id="7125")
    draft = b.execute(
        "registration-preview",
        {
            **args,
            "kind": "local",
            "platform": "Nexus",
            "format": "folder",
            "source": str(source),
            "title": "Manual",
            "url": "https://www.nexusmods.com/cyberpunk2077/mods/9999",
        },
    )
    assert draft["external_id"] == "9999"
    assert draft["source_url"].endswith("/mods/9999")


def test_directory_without_identity_still_requires_url(registration) -> None:
    _app, r, b, context = registration
    args = context(1091500)
    source = r.path("incoming/no-identity")
    source.mkdir()
    (source / "payload.archive").write_bytes(b"ARCHIVE")
    (source / "notes.html").write_text("<html><body>not nexus</body></html>", encoding="utf-8")
    with pytest.raises(ValueError, match="Nexus Mod 链接|离线网页"):
        b.execute(
            "registration-preview",
            {
                **args,
                "kind": "local",
                "platform": "Nexus",
                "format": "folder",
                "source": str(source),
                "title": "No id",
                "url": "",
            },
        )


def test_conflicting_directory_identities_are_rejected(registration) -> None:
    _app, r, b, context = registration
    args = context(1091500)
    source = r.path("incoming/conflict")
    source.mkdir()
    (source / "payload.archive").write_bytes(b"ARCHIVE")
    _chrome_like_mhtml(source / "a.mhtml", slug="cyberpunk2077", mod_id="7125")
    _chrome_like_mhtml(source / "b.mhtml", slug="cyberpunk2077", mod_id="8000")
    with pytest.raises(ValueError, match="冲突"):
        b.execute(
            "registration-preview",
            {
                **args,
                "kind": "local",
                "platform": "Nexus",
                "format": "folder",
                "source": str(source),
                "title": "",
                "url": "",
            },
        )


def test_other_platform_local_preview_unaffected(registration) -> None:
    _app, r, b, context = registration
    args = context(916440)
    source = r.path("incoming/other-mod")
    source.mkdir()
    (source / "mod.pak").write_bytes(b"PAK")
    draft = b.execute(
        "registration-preview",
        {
            **args,
            "kind": "local",
            "platform": "Other",
            "format": "folder",
            "source": str(source),
            "title": "Local Other",
            "url": "",
        },
    )
    assert draft["platform"] == "Other"
    assert draft["has_content"] is True


def test_resolve_directory_helper_returns_unique_identity(registration) -> None:
    _app, r, _b, _context = registration
    source = r.path("incoming/helper")
    source.mkdir()
    _chrome_like_mhtml(source / "page.mhtml", slug="cyberpunk2077", mod_id="7125")
    found = resolve_directory_nexus_identity(r, source)
    assert found is not None
    assert found["external_id"] == "7125"
    assert found["url"] == "https://www.nexusmods.com/cyberpunk2077/mods/7125"
