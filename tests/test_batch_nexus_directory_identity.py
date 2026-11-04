"""Batch directory Nexus identity: per-child Mod scope, not batch-root uniqueness."""
from __future__ import annotations

import json
import time
from pathlib import Path

import pytest
from PySide6.QtWidgets import QApplication

from frontend.library_adapter import LibraryAdapter
from frontend.web_bridge import LibraryBridge
from tools.web_order_sandbox import initialize


def _chrome_like_mhtml(
    path: Path,
    *,
    slug: str,
    mod_id: str,
    title: str = "Sample Mod",
    extra_body: str = "",
) -> Path:
    boundary = "----MultipartBoundary_SmmBatchNexus"
    html = (
        "<!DOCTYPE html><html><head>"
        f'<meta property="og:url" content="https://www.nexusmods.com/{slug}/mods/{mod_id}">'
        f'<meta property="og:title" content="{title}">'
        f"<title>{title} at Nexus Mods</title>"
        "</head><body>"
        f'<div data-mod-id="{mod_id}"><h1>{title}</h1><p>Nexus Mods offline page</p></div>'
        f"{extra_body}"
        "</body></html>"
    )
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


@pytest.fixture
def batch_reg(tmp_path):
    app = QApplication.instance() or QApplication([])
    r = initialize(tmp_path / "batch-nexus-id")
    r.path("incoming").mkdir()
    r.db.update_game_deploy_config(1091500, name="Cyberpunk 2077", deploy_type="folder_copy")
    r.db.update_game_deploy_config(916440, name="Anno 1800", deploy_type="folder_copy")
    b = LibraryBridge(LibraryAdapter(r.db, writable=True), resources=r)

    def context(game: int):
        snapshot = b.execute("library", {"game": game})
        return {"game": str(game), "snapshot": snapshot["snapshot"]}

    yield app, r, b, context
    while not b.shutdown():
        app.processEvents()
        time.sleep(0.01)
    r.db.close()


def _wait(app, condition, *, seconds: float = 20.0) -> None:
    end = time.monotonic() + seconds
    while not condition():
        app.processEvents()
        time.sleep(0.01)
        assert time.monotonic() < end, "worker timeout"


def _command(app, bridge, action, args):
    messages = []
    bridge.response.connect(lambda raw: messages.append(json.loads(raw)))
    rid = "batch-nexus-" + str(time.monotonic_ns())
    bridge.command(rid, action, json.dumps(args))
    _wait(app, lambda: any(m["request"] == rid for m in messages))
    return next(m for m in messages if m["request"] == rid)


def _mod_folder(root: Path, name: str, *, mod_id: str | None, title: str | None = None) -> Path:
    folder = root / name
    folder.mkdir(parents=True)
    (folder / "payload.archive").write_bytes(f"body-{name}".encode())
    if mod_id is not None:
        _chrome_like_mhtml(
            folder / f"{name}.mhtml",
            slug="cyberpunk2077",
            mod_id=mod_id,
            title=title or name,
        )
    return folder


def test_batch_preview_accepts_distinct_nexus_ids(batch_reg) -> None:
    app, r, b, context = batch_reg
    del app
    args = context(1091500)
    root = r.path("incoming/poses-batch")
    root.mkdir()
    _mod_folder(root, "Mod-A", mod_id="100", title="Pose A")
    _mod_folder(root, "Mod-B", mod_id="200", title="Pose B")
    _mod_folder(root, "Mod-C", mod_id="300", title="Pose C")

    preview = b.execute(
        "registration-preview",
        {
            **args,
            "kind": "local",
            "platform": "Nexus",
            "format": "batch",
            "source": str(root),
            "title": "",
            "url": "",
        },
    )
    assert len(preview["batch_candidates"]) == 3
    by_name = {c["name"]: c for c in preview["batch_candidates"]}
    assert by_name["Mod-A"]["external_id"] == "100"
    assert by_name["Mod-B"]["external_id"] == "200"
    assert by_name["Mod-C"]["external_id"] == "300"
    assert by_name["Mod-A"]["source_url"].endswith("/mods/100")
    assert "identity_error" not in by_name["Mod-A"]
    # Batch root must not collapse to a single shared identity.
    assert not preview.get("external_id")


def test_batch_import_persists_independent_nexus_identities(batch_reg) -> None:
    app, r, b, context = batch_reg
    args = context(1091500)
    root = r.path("incoming/poses-register")
    root.mkdir()
    _mod_folder(root, "Mod-A", mod_id="100", title="Pose A")
    _mod_folder(root, "Mod-B", mod_id="200", title="Pose B")
    _mod_folder(root, "Mod-C", mod_id="300", title="Pose C")
    args = {
        **args,
        "kind": "local",
        "platform": "Nexus",
        "format": "batch",
        "batch_directory": True,
        "source": str(root),
        "title": "",
        "url": "",
    }
    preview = b.execute("registration-preview", args)
    reply = _command(
        app,
        b,
        "import-folder",
        {**args, "registration_draft": preview["draft"], "confirm_nexus_identity": True},
    )
    assert "error" not in reply, reply
    assert reply["result"]["state"] in {"success", "partial"}
    items = reply["result"]["items"]
    assert len(items) == 3
    assert all(i["state"] == "success" for i in items)

    rows = r.db.list_mod_list_items(game_id=1091500)
    assert len(rows) == 3
    by_ext = {}
    for row in rows:
        info = r.db.get_mod_display_info(row["mod_id"])
        backup = r.db.get_mod_backup_row(row["mod_id"])
        by_ext[str(info.external_id)] = {
            "source_url": str(info.source_url or ""),
            "internal_id": backup["internal_id"],
            "name": row["name"],
        }
    assert set(by_ext) == {"100", "200", "300"}
    assert by_ext["100"]["source_url"].endswith("/mods/100")
    assert by_ext["200"]["source_url"].endswith("/mods/200")
    assert by_ext["300"]["source_url"].endswith("/mods/300")
    assert len({v["internal_id"] for v in by_ext.values()}) == 3


def test_batch_missing_identity_does_not_mark_siblings_as_conflict(batch_reg) -> None:
    _app, r, b, context = batch_reg
    args = context(1091500)
    root = r.path("incoming/missing-one")
    root.mkdir()
    _mod_folder(root, "HasId", mod_id="100")
    _mod_folder(root, "NoId", mod_id=None)
    _mod_folder(root, "AlsoHas", mod_id="200")

    preview = b.execute(
        "registration-preview",
        {
            **args,
            "kind": "local",
            "platform": "Nexus",
            "format": "batch",
            "source": str(root),
            "title": "",
            "url": "",
        },
    )
    by_name = {c["name"]: c for c in preview["batch_candidates"]}
    assert by_name["HasId"]["external_id"] == "100"
    assert by_name["AlsoHas"]["external_id"] == "200"
    assert "identity_error" in by_name["NoId"]
    assert "冲突" not in by_name["NoId"]["identity_error"]
    assert "identity_error" not in by_name["HasId"]
    assert "identity_error" not in by_name["AlsoHas"]


def test_batch_only_conflicted_child_is_marked(batch_reg) -> None:
    app, r, b, context = batch_reg
    args = context(1091500)
    root = r.path("incoming/one-conflict")
    root.mkdir()
    ok = _mod_folder(root, "OkMod", mod_id="100")
    del ok
    conflict = root / "ConflictMod"
    conflict.mkdir()
    (conflict / "payload.archive").write_bytes(b"x")
    _chrome_like_mhtml(conflict / "a.mhtml", slug="cyberpunk2077", mod_id="111", title="A")
    _chrome_like_mhtml(conflict / "b.mhtml", slug="cyberpunk2077", mod_id="222", title="B")
    _mod_folder(root, "OtherOk", mod_id="300")

    preview = b.execute(
        "registration-preview",
        {
            **args,
            "kind": "local",
            "platform": "Nexus",
            "format": "batch",
            "source": str(root),
            "title": "",
            "url": "",
        },
    )
    by_name = {c["name"]: c for c in preview["batch_candidates"]}
    assert by_name["OkMod"]["external_id"] == "100"
    assert by_name["OtherOk"]["external_id"] == "300"
    assert "冲突" in by_name["ConflictMod"]["identity_error"]
    assert "identity_error" not in by_name["OkMod"]

    args = {
        **args,
        "kind": "local",
        "platform": "Nexus",
        "format": "batch",
        "batch_directory": True,
        "source": str(root),
        "title": "",
        "url": "",
    }
    reply = _command(
        app,
        b,
        "import-folder",
        {**args, "registration_draft": preview["draft"], "confirm_nexus_identity": True},
    )
    assert "error" not in reply, reply
    items = {Path(i["id"]).name if "id" in i else Path(i.get("source", "")).name: i for i in reply["result"]["items"]}
    # item keys vary; match by name field / source path
    by_item = {}
    for item in reply["result"]["items"]:
        name = item.get("name") or Path(item.get("id") or item.get("source") or "").name
        by_item[name] = item
    assert by_item["OkMod"]["state"] == "success"
    assert by_item["OtherOk"]["state"] == "success"
    assert by_item["ConflictMod"]["state"] == "failed"
    assert "冲突" in (by_item["ConflictMod"].get("message") or "")


def test_recommendation_links_do_not_create_false_conflict(batch_reg) -> None:
    _app, r, b, context = batch_reg
    args = context(1091500)
    root = r.path("incoming/recs")
    root.mkdir()
    folder = root / "MainMod"
    folder.mkdir()
    (folder / "payload.archive").write_bytes(b"main")
    recs = (
        '<aside class="related">'
        '<a href="https://www.nexusmods.com/cyberpunk2077/mods/99901">Recommended A</a>'
        '<a href="https://www.nexusmods.com/cyberpunk2077/mods/99902">Recommended B</a>'
        "</aside>"
    )
    _chrome_like_mhtml(
        folder / "main.mhtml",
        slug="cyberpunk2077",
        mod_id="555",
        title="Main",
        extra_body=recs,
    )
    preview = b.execute(
        "registration-preview",
        {
            **args,
            "kind": "local",
            "platform": "Nexus",
            "format": "batch",
            "source": str(root),
            "title": "",
            "url": "",
        },
    )
    cand = preview["batch_candidates"][0]
    assert cand["external_id"] == "555"
    assert "identity_error" not in cand


def test_single_mod_directory_identity_still_works(batch_reg) -> None:
    _app, r, b, context = batch_reg
    args = context(1091500)
    source = r.path("incoming/single-arasaka")
    source.mkdir()
    (source / "payload.archive").write_bytes(b"ARCHIVE")
    _chrome_like_mhtml(
        source / "page.mhtml",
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
    assert draft["external_id"] == "7125"
    assert draft["source_url"].endswith("/mods/7125")

    conflict = r.path("incoming/single-conflict")
    conflict.mkdir()
    (conflict / "payload.archive").write_bytes(b"x")
    _chrome_like_mhtml(conflict / "a.mhtml", slug="cyberpunk2077", mod_id="1")
    _chrome_like_mhtml(conflict / "b.mhtml", slug="cyberpunk2077", mod_id="2")
    with pytest.raises(ValueError, match="冲突"):
        b.execute(
            "registration-preview",
            {
                **args,
                "kind": "local",
                "platform": "Nexus",
                "format": "folder",
                "source": str(conflict),
                "title": "",
                "url": "",
            },
        )


def test_other_batch_directory_unaffected(batch_reg) -> None:
    app, r, b, context = batch_reg
    args = context(916440)
    root = r.path("incoming/other-batch")
    root.mkdir()
    for name in ("One", "Two"):
        folder = root / name
        folder.mkdir()
        (folder / "mod.pak").write_bytes(name.encode())
    args = {
        **args,
        "kind": "local",
        "platform": "Other",
        "format": "batch",
        "batch_directory": True,
        "source": str(root),
        "title": "",
        "url": "",
    }
    preview = b.execute("registration-preview", args)
    assert len(preview["batch_candidates"]) == 2
    assert preview["platform"] == "Other"
    reply = _command(app, b, "import-folder", {**args, "registration_draft": preview["draft"]})
    assert "error" not in reply, reply
    assert sum(i["state"] == "success" for i in reply["result"]["items"]) == 2
