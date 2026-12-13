"""Steam store header banners.

Regenerable files live in ``cache/headers/<appid>.jpg`` (see
``core.paths.headers_cache_dir``). A missing file is filled from Steam's
local ``librarycache`` by the acquisition page, or from the store CDN.
Newer apps publish ``header.jpg`` under a content hash, not the legacy path.
"""
from __future__ import annotations

import json
import threading
from pathlib import Path
from urllib.parse import urlsplit

HEADER_URLS = (
    "https://shared.akamai.steamstatic.com/store_item_assets/steam/apps/{app_id}/header.jpg",
    "https://cdn.cloudflare.steamstatic.com/steam/apps/{app_id}/header.jpg",
)

_inflight: set[int] = set()
_guard = threading.Lock()


def header_cache_path(app_id: int) -> Path:
    from core.paths import headers_cache_dir

    return headers_cache_dir() / f"{int(app_id)}.jpg"


def cached_header(app_id: int) -> Path | None:
    path = header_cache_path(app_id)
    try:
        if path.is_file() and path.stat().st_size > 32:
            return path
    except OSError:
        return None
    return None


_HEADER_USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)


def _default_fetch(url: str) -> bytes:
    import urllib.request

    request = urllib.request.Request(
        url,
        headers={
            "User-Agent": _HEADER_USER_AGENT,
            "Accept": "image/avif,image/webp,image/apng,image/jpeg,image/*;q=0.8,*/*;q=0.5",
        },
    )
    with urllib.request.urlopen(request, timeout=8) as response:
        return response.read(2 * 1024 * 1024)


def _image_bytes(payload: bytes) -> bool:
    return len(payload) > 32 and (
        payload[:2] == b"\xff\xd8" or payload[:8] == b"\x89PNG\r\n\x1a\n"
    )


def _allowed_header_url(url: str) -> bool:
    parts = urlsplit(str(url or "").strip())
    host = (parts.hostname or "").lower()
    if parts.scheme != "https" or not host:
        return False
    return (
        host == "steamstatic.com"
        or host.endswith(".steamstatic.com")
        or host.endswith(".akamaihd.net")
        or host.endswith(".steamusercontent.com")
    )


def _store_header_url(app_id: int, fetch) -> str:
    """Public appdetails ``header_image``. Legacy ``/apps/<id>/header.jpg`` is 404 for new apps."""
    url = f"https://store.steampowered.com/api/appdetails?appids={int(app_id)}&filters=basic"
    try:
        payload = fetch(url)
    except Exception:
        return ""
    if not isinstance(payload, (bytes, bytearray)):
        return ""
    try:
        body = json.loads(bytes(payload).decode("utf-8", "replace"))
    except ValueError:
        return ""
    block = body.get(str(int(app_id))) if isinstance(body, dict) else None
    data = block.get("data") if isinstance(block, dict) else None
    image = str((data or {}).get("header_image") or "").split("?", 1)[0].strip()
    if image.lower().endswith((".jpg", ".jpeg", ".png", ".webp")) and _allowed_header_url(image):
        return image
    return ""


def _save_header(path: Path, payload: bytes) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_suffix(".part")
    temporary.write_bytes(payload)
    temporary.replace(path)
    return path


def download_header(app_id: int, fetch=None) -> Path | None:
    """Return the cached banner. Download only when the cache file is absent."""
    existing = cached_header(app_id)
    if existing is not None:
        return existing
    getter = fetch or _default_fetch
    path = header_cache_path(app_id)
    candidates = [template.format(app_id=int(app_id)) for template in HEADER_URLS]
    for url in candidates:
        try:
            payload = getter(url)
        except Exception:
            continue
        if isinstance(payload, (bytes, bytearray)) and _image_bytes(bytes(payload)):
            return _save_header(path, bytes(payload))
    resolved = _store_header_url(app_id, getter)
    if not resolved or resolved in candidates:
        return None
    try:
        payload = getter(resolved)
    except Exception:
        return None
    if isinstance(payload, (bytes, bytearray)) and _image_bytes(bytes(payload)):
        return _save_header(path, bytes(payload))
    return None


def ensure_header_async(app_id: int, fetch=None, on_ready=None) -> None:
    """Start one background download. A cache hit or an in-flight id does nothing.

    ``on_ready(app_id, path)`` runs after the file is on disk so the page can
    refresh the banner without waiting for the next user action.
    """
    gid = int(app_id)
    if gid <= 0 or cached_header(gid) is not None:
        return
    with _guard:
        if gid in _inflight:
            return
        _inflight.add(gid)

    def run() -> None:
        try:
            saved = download_header(gid, fetch)
            if saved is not None and on_ready is not None:
                on_ready(gid, saved)
        finally:
            with _guard:
                _inflight.discard(gid)

    threading.Thread(target=run, name=f"smm-header-{gid}", daemon=True).start()
