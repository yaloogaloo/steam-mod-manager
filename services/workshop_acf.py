"""Steam ``appworkshop_<appid>.acf`` installed-item index.

The file sits next to ``steamapps/workshop/content`` and lists every installed
Workshop item with ``timeupdated`` and ``size``. Parsing it replaces a walk of
each subscribed folder.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from pathlib import Path

_ITEM_RE = re.compile(r'"(\d+)"\s*\{([^{}]*)\}', re.DOTALL)
_KEY_RE = re.compile(r'"(\d+)"\s*\{')
_FIELD_RE = re.compile(r'"(size|timeupdated)"\s+"(\d+)"')
_SUBSCRIPTION_SECTIONS = ("WorkshopItemsInstalled", "WorkshopItemDetails")


@dataclass(frozen=True)
class InstalledWorkshopItem:
    workshop_id: str
    time_updated: int
    size: int


def acf_path_for(workshop_dir: Path, app_id: int) -> Path | None:
    """Return the game's workshop manifest, if it is next to this content folder."""
    name = f"appworkshop_{int(app_id)}.acf"
    root = Path(workshop_dir)
    candidates = (
        root.parent.parent / name,  # steamapps/workshop/appworkshop_<appid>.acf
        root.parent / name,
        root / name,
    )
    for path in candidates:
        if path.is_file():
            return path
    return None


def parse_installed_items(text: str) -> dict[str, InstalledWorkshopItem]:
    """Parse ``WorkshopItemsInstalled``. Missing section yields an empty map."""
    marker = text.find('"WorkshopItemsInstalled"')
    if marker < 0:
        return {}
    opening = text.find("{", marker)
    if opening < 0:
        return {}
    depth = 0
    end = -1
    for index in range(opening, len(text)):
        char = text[index]
        if char == "{":
            depth += 1
        elif char == "}":
            depth -= 1
            if depth == 0:
                end = index
                break
    if end < 0:
        return {}
    body = text[opening : end + 1]
    found: dict[str, InstalledWorkshopItem] = {}
    for workshop_id, block in _ITEM_RE.findall(body):
        fields = {key: int(value) for key, value in _FIELD_RE.findall(block)}
        stamp = int(fields.get("timeupdated") or 0)
        if stamp <= 0:
            continue
        found[workshop_id] = InstalledWorkshopItem(
            workshop_id=workshop_id,
            time_updated=stamp,
            size=int(fields.get("size") or 0),
        )
    return found


def _section_body(text: str, name: str) -> str:
    """Return the interior of one top-level ACF section, including nested braces."""
    marker = text.find(f'"{name}"')
    if marker < 0:
        return ""
    opening = text.find("{", marker + len(name) + 2)
    if opening < 0:
        return ""
    depth = 0
    for index in range(opening, len(text)):
        char = text[index]
        if char == "{":
            depth += 1
        elif char == "}":
            depth -= 1
            if depth == 0:
                return text[opening + 1 : index]
    return ""


def parse_subscription_ids(text: str) -> set[str]:
    """Every subscribed Workshop id in the manifest.

    ``WorkshopItemsInstalled`` lists downloaded items. ``WorkshopItemDetails``
    also lists subscriptions Steam has not finished downloading, and those
    blocks contain nested braces. A zero ``timeupdated`` still counts: the
    id is subscribed even when the content folder does not exist yet.
    """
    found: set[str] = set()
    for name in _SUBSCRIPTION_SECTIONS:
        body = _section_body(text, name)
        if not body:
            continue
        for workshop_id in _KEY_RE.findall(body):
            if workshop_id.isdigit() and int(workshop_id) > 0:
                found.add(workshop_id)
    return found


def local_content_ids(workshop_dir: Path) -> set[str]:
    """Numeric ``content/<app_id>/<workshop_id>`` directories."""
    root = Path(workshop_dir)
    found: set[str] = set()
    try:
        children = list(root.iterdir())
    except OSError:
        return found
    for child in children:
        name = child.name
        if name.isdigit() and int(name) > 0 and child.is_dir():
            found.add(name)
    return found


def load_subscription_ids(workshop_dir: Path, app_id: int) -> set[str]:
    """Union of the manifest subscription set and the local content directories.

    A missing manifest leaves the directory set. A missing directory does not
    remove an id that the manifest already lists.
    """
    found = local_content_ids(workshop_dir)
    path = acf_path_for(workshop_dir, app_id)
    if path is None:
        return found
    try:
        text = _read_acf_text(path)
    except (OSError, PermissionError):
        return found
    found.update(parse_subscription_ids(text))
    return found


def load_installed_items(workshop_dir: Path, app_id: int) -> dict[str, InstalledWorkshopItem] | None:
    """Load the manifest. ``None`` means the file is absent, not an empty install."""
    path = acf_path_for(workshop_dir, app_id)
    if path is None:
        return None
    try:
        text = _read_acf_text(path)
    except (OSError, PermissionError):
        return None
    return parse_installed_items(text)


def _read_acf_text(path: Path) -> str:
    """Steam writes this manifest as UTF-8 or UTF-16. Both have to parse."""
    raw = path.read_bytes()
    if raw.startswith(b"\xff\xfe") or raw.startswith(b"\xfe\xff"):
        return raw.decode("utf-16")
    if b"\x00" in raw[:200]:
        return raw.decode("utf-16-le", errors="replace")
    return raw.decode("utf-8-sig", errors="replace")
