"""Recover a Workshop display title before a ``Mod_<id>`` placeholder is shown."""

from __future__ import annotations

import json
import logging
import os
import re
import threading
from html import unescape
from pathlib import Path

from core.models import is_unknown_mod_title

log = logging.getLogger(__name__)

_TITLE_DIV = re.compile(
    r'<div[^>]*class="[^"]*\bworkshopItemTitle\b[^"]*"[^>]*>(.*?)</div>',
    re.IGNORECASE | re.DOTALL,
)
_TITLE_TAG = re.compile(r"<title[^>]*>(.*?)</title>", re.IGNORECASE | re.DOTALL)
_TAGS = re.compile(r"<[^>]+>")
_ACF_TITLE = re.compile(r'"(?:title|name)"\s+"([^"]+)"', re.IGNORECASE)
_VDF_TITLE = re.compile(r'"(?:title|name|Name)"\s+"([^"]+)"')
_STEAM_SUFFIX = ":: Steam Workshop"
_scheduled: set[str] = set()
_scheduled_guard = threading.Lock()


def is_placeholder_workshop_title(title: str | None, workshop_id: str = "") -> bool:
    """True for an empty title, a numeric id, or the internal ``Mod_<id>`` folder name."""
    text = str(title or "").strip()
    if is_unknown_mod_title(text, published_file_id=workshop_id):
        return True
    wid = str(workshop_id or "").strip()
    if wid and text in {f"Mod_{wid}", f"Mod-{wid}", f"Mod {wid}"}:
        return True
    return bool(re.fullmatch(r"Mod[_ \-]\d+", text))


def title_from_workshop_html(html: str) -> str:
    """Read ``workshopItemTitle`` first, then the document ``<title>``."""
    text = str(html or "")
    for pattern in (_TITLE_DIV, _TITLE_TAG):
        match = pattern.search(text)
        if match is None:
            continue
        title = _clean_title(match.group(1))
        if title and not is_placeholder_workshop_title(title):
            return title
    return ""


def title_from_acf(text: str, workshop_id: str) -> str:
    """Read a title stored beside this Workshop id in an ``appworkshop`` manifest."""
    wid = str(workshop_id or "").strip()
    if not wid or not text:
        return ""
    marker = text.find(f'"{wid}"')
    if marker < 0:
        return ""
    window = text[marker:marker + 4000]
    for raw in _ACF_TITLE.findall(window):
        title = _clean_title(raw)
        if title and not is_placeholder_workshop_title(title, wid):
            return title
    return ""


def recover_local_title(folder, workshop_id: str = "", *, acf_text: str = "") -> str:
    """Local title chain: saved Workshop page, ``.acf``, then manifest / ``.vdf``."""
    wid = str(workshop_id or "").strip()
    root = Path(folder) if folder else None
    if root is not None and root.is_file():
        root = root.parent
    if acf_text:
        found = title_from_acf(acf_text, wid)
        if found:
            return found
    if root is None or not root.is_dir():
        return ""
    for relative in ((".info", "offline", "index.html"), (".info", "index.html")):
        page = root.joinpath(*relative)
        found = _title_in_file(page)
        if found:
            return found
    found = title_from_acf(_acf_text_for_folder(root), wid)
    if found:
        return found
    for name in ("manifest.json", "mod.json", "info.json"):
        found = _json_title(root / name, wid)
        if found:
            return found
    try:
        children = list(root.iterdir())
    except OSError:
        children = []
    for child in children:
        if child.suffix.casefold() == ".vdf" and child.is_file():
            found = _vdf_title(child, wid)
            if found:
                return found
    return ""


def apply_recovered_title(title: str, workshop_id: str, *, html: str = "", folder=None, acf_text: str = "") -> str:
    """Replace a placeholder with a title taken from HTML or local files."""
    wid = str(workshop_id or "").strip()
    current = str(title or "").strip()
    if not is_placeholder_workshop_title(current, wid):
        return current
    found = title_from_workshop_html(html) if html else ""
    if not found:
        found = recover_local_title(folder, wid, acf_text=acf_text)
    return found or current


def schedule_workshop_title_fill(db, mod_pk, workshop_id: str) -> None:
    """One background page read. It does not run on the save or sync request."""
    if os.environ.get("PYTEST_CURRENT_TEST"):
        return
    wid = str(workshop_id or "").strip()
    if not wid.isdigit():
        return
    with _scheduled_guard:
        if wid in _scheduled:
            return
        _scheduled.add(wid)

    def work() -> None:
        try:
            from core.scraper import WorkshopPageScraper

            with WorkshopPageScraper(timeout=12) as scraper:
                scraped = scraper.fetch(wid, language="schinese")
            title = str(getattr(scraped, "title", "") or "").strip()
            if not title or is_placeholder_workshop_title(title, wid):
                return
            with db._lock:
                row = db._conn.execute(
                    "SELECT title, display_name FROM mods WHERE mod_id = ?",
                    (int(mod_pk),),
                ).fetchone()
                if row is None or str(row["display_name"] or "").strip():
                    return
                if not is_placeholder_workshop_title(row["title"], wid):
                    return
                db._conn.execute(
                    "UPDATE mods SET title = ? WHERE mod_id = ?",
                    (title, int(mod_pk)),
                )
                db._conn.commit()
        except Exception:
            log.debug("workshop title fill skipped for %s", wid, exc_info=True)

    threading.Thread(target=work, name="workshop-title", daemon=True).start()


def _acf_text_for_folder(root: Path) -> str:
    app_name = root.parent.name
    if not app_name.isdigit():
        return ""
    from services.workshop_acf import acf_path_for

    path = acf_path_for(root.parent.parent, int(app_name))
    if path is None:
        return ""
    try:
        return path.read_text(encoding="utf-8", errors="ignore")
    except OSError:
        return ""


def _clean_title(raw: str) -> str:
    text = unescape(_TAGS.sub(" ", str(raw or "")))
    text = text.replace(_STEAM_SUFFIX, " ")
    return " ".join(text.split()).strip(" :-")


def _title_in_file(path: Path) -> str:
    try:
        if not path.is_file() or path.stat().st_size <= 0:
            return ""
        html = path.read_text(encoding="utf-8", errors="ignore")[:262144]
    except OSError:
        return ""
    return title_from_workshop_html(html)


def _json_title(path: Path, workshop_id: str) -> str:
    try:
        if not path.is_file():
            return ""
        data = json.loads(path.read_text(encoding="utf-8")[:65536])
    except (OSError, UnicodeError, ValueError):
        return ""
    if not isinstance(data, dict):
        return ""
    for key in ("title", "name", "Name", "Title"):
        title = _clean_title(str(data.get(key) or ""))
        if title and not is_placeholder_workshop_title(title, workshop_id):
            return title
    return ""


def _vdf_title(path: Path, workshop_id: str) -> str:
    try:
        text = path.read_text(encoding="utf-8", errors="ignore")[:65536]
    except OSError:
        return ""
    for raw in _VDF_TITLE.findall(text):
        title = _clean_title(raw)
        if title and not is_placeholder_workshop_title(title, workshop_id):
            return title
    return ""
