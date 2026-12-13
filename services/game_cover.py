"""Landscape game headers shared by every workspace and the metadata vault.

The durable copy is ``data/game_covers/<app_id>.jpg``. Steam's local
``appcache/librarycache/<app_id>_header.jpg`` is preferred. A missing file
is copied from the regenerable header cache, or downloaded once from the
Steam CDN. Cloud sync stores the SHA-256 beside the game document and the
bytes under ``blobs/game_covers/``.
"""
from __future__ import annotations

import base64
import hashlib
import logging
import os
import threading
from pathlib import Path

logger = logging.getLogger(__name__)

_inflight: set[int] = set()
_guard = threading.Lock()


def covers_dir() -> Path:
    return game_covers_dir()


def game_covers_dir() -> Path:
    from core.paths import data_dir

    path = data_dir() / "game_covers"
    path.mkdir(parents=True, exist_ok=True)
    if not os.environ.get("PYTEST_CURRENT_TEST"):
        from core.paths import get_cache_dir

        migrate_header_cache(path, get_cache_dir() / "headers")
    return path


def migrate_header_cache(covers: Path, headers: Path) -> int:
    """Move leftover ``cache/headers/<app_id>.jpg`` into ``data/game_covers``.

    The larger file wins. Equal size keeps the newer mtime. Empty and
    non-image files are discarded. The legacy directory is removed when
    every file has been handled.
    """
    source = Path(headers)
    target = Path(covers)
    if not source.is_dir():
        return 0
    target.mkdir(parents=True, exist_ok=True)
    moved = 0
    pending = False
    for incoming in list(source.glob("*.jpg")):
        app_name = incoming.stem
        if not app_name.isdigit():
            pending = True
            continue
        try:
            payload = incoming.read_bytes()
        except OSError:
            pending = True
            continue
        if not _looks_like_image(payload):
            incoming.unlink(missing_ok=True)
            continue
        dest = target / f"{int(app_name)}.jpg"
        try:
            if dest.is_file():
                current = dest.read_bytes()
                incoming_newer = incoming.stat().st_mtime > dest.stat().st_mtime
                if current == payload or (len(current) > len(payload)) or (
                    len(current) == len(payload) and not incoming_newer
                ):
                    incoming.unlink(missing_ok=True)
                    continue
            from services.mutation_context import assert_mutation_allowed

            assert_mutation_allowed(dest)
            temporary = dest.with_suffix(".jpg.part")
            temporary.write_bytes(payload)
            temporary.replace(dest)
            incoming.unlink(missing_ok=True)
            moved += 1
        except (OSError, RuntimeError):
            pending = True
    if not pending:
        try:
            if not any(source.iterdir()):
                source.rmdir()
        except OSError:
            pass
    return moved


def library_header_file(app_id: int, *roots: str | Path) -> Path | None:
    """Steam's local banner: ``appcache/librarycache/<appid>_header.jpg``."""
    name = f"{int(app_id)}_header.jpg"
    candidates: list[Path] = []
    if not os.environ.get("PYTEST_CURRENT_TEST"):
        try:
            import winreg
            with winreg.OpenKey(winreg.HKEY_CURRENT_USER, r"Software\Valve\Steam") as key:
                steam_path, _kind = winreg.QueryValueEx(key, "SteamPath")
                candidates.append(Path(str(steam_path)))
        except OSError:
            pass
    for raw in roots:
        path = Path(str(raw or ""))
        for parent in (path, *path.parents):
            if parent.name.lower() in {"steamapps", "steam"}:
                candidates.append(parent if parent.name.lower() == "steam" else parent.parent)
                break
        if path.name.lower() == "steam":
            candidates.append(path)
    seen: set[str] = set()
    for root in candidates:
        key = str(root).lower()
        if not key or key in seen:
            continue
        seen.add(key)
        candidate = root / "appcache" / "librarycache" / name
        try:
            if candidate.is_file() and candidate.stat().st_size >= 8:
                return candidate
        except OSError:
            continue
    return None


def _looks_like_image(data: bytes) -> bool:
    if len(data) < 8:
        return False
    if data[:3] == b"\xff\xd8\xff":
        return True
    return data[:8] == b"\x89PNG\r\n\x1a\n"


class GameCoverService:
    """One AppID, one landscape cover, one cloud hash."""

    def __init__(self, root: Path | None = None) -> None:
        self._root = Path(root) if root is not None else None

    def directory(self) -> Path:
        if self._root is not None:
            self._root.mkdir(parents=True, exist_ok=True)
            return self._root
        return covers_dir()

    def path_for(self, app_id: int) -> Path:
        return self.directory() / f"{int(app_id)}.jpg"

    def cached(self, app_id: int) -> Path | None:
        if int(app_id) <= 0:
            return None
        path = self.path_for(app_id)
        try:
            if path.is_file() and path.stat().st_size >= 8:
                return path
        except OSError:
            return None
        return None

    def read(self, app_id: int) -> bytes:
        path = self.cached(app_id)
        if path is None:
            return b""
        return path.read_bytes()

    def digest(self, app_id: int) -> str:
        data = self.read(app_id)
        if not data:
            return ""
        return hashlib.sha256(data).hexdigest()

    def store(self, app_id: int, data: bytes) -> Path:
        if int(app_id) <= 0 or not _looks_like_image(data):
            raise ValueError("game cover is empty or not an image")
        path = self.path_for(app_id)
        from services.mutation_context import assert_mutation_allowed

        assert_mutation_allowed(path)
        path.parent.mkdir(parents=True, exist_ok=True)
        temporary = path.with_suffix(".jpg.part")
        temporary.write_bytes(data)
        temporary.replace(path)
        return path

    def adopt_local(self, app_id: int, *steam_roots: str | Path) -> Path | None:
        """Copy a banner that is already on this machine. No network."""
        current = self.cached(app_id)
        if current is not None:
            return current
        source = library_header_file(app_id, *steam_roots)
        if source is None and not os.environ.get("PYTEST_CURRENT_TEST"):
            from services.game_header import cached_header

            source = cached_header(app_id)
        if source is None:
            return None
        try:
            return self.store(app_id, source.read_bytes())
        except (OSError, ValueError):
            logger.debug("local game cover copy skipped for %s", app_id, exc_info=True)
            return None

    def fetch(self, app_id: int, *steam_roots: str | Path) -> Path | None:
        adopted = self.adopt_local(app_id, *steam_roots)
        if adopted is not None:
            return adopted
        restored = self.restore_from_cloud(app_id)
        if restored is not None:
            return restored
        from services.game_header import download_header

        downloaded = download_header(int(app_id))
        if downloaded is None:
            return None
        try:
            return self.store(app_id, Path(downloaded).read_bytes())
        except (OSError, ValueError):
            logger.debug("game cover store skipped for %s", app_id, exc_info=True)
            return None

    def ensure_all_async(self, app_ids, on_ready=None) -> None:
        """Fill missing covers off the UI thread. One worker, one AppID at a time."""
        pending: list[int] = []
        for raw in app_ids:
            try:
                app_id = int(raw)
            except (TypeError, ValueError):
                continue
            if app_id <= 0 or self.cached(app_id) is not None:
                continue
            with _guard:
                if app_id in _inflight:
                    continue
                _inflight.add(app_id)
            pending.append(app_id)
        if not pending:
            return

        def run() -> None:
            for app_id in pending:
                path = None
                try:
                    path = self.fetch(app_id)
                except Exception:
                    logger.debug("game cover fetch failed for %s", app_id, exc_info=True)
                finally:
                    with _guard:
                        _inflight.discard(app_id)
                if path is not None and on_ready is not None:
                    try:
                        on_ready(app_id, path)
                    except Exception:
                        logger.debug("game cover callback failed for %s", app_id, exc_info=True)

        threading.Thread(target=run, name="game-covers", daemon=True).start()

    def store_bytes(self, app_id: int, data: bytes) -> Path | None:
        try:
            return self.store(app_id, data)
        except (OSError, ValueError):
            return None

    def restore(self, app_id: int, data: bytes) -> Path | None:
        return self.store_bytes(app_id, data)

    def ensure(self, app_id: int, network: bool = True, *steam_roots: str | Path) -> Path | None:
        adopted = self.adopt_local(app_id, *steam_roots)
        if adopted is not None:
            return adopted
        restored = self.restore_from_cloud(app_id)
        if restored is not None:
            return restored
        if network and not os.environ.get("PYTEST_CURRENT_TEST"):
            return self.fetch(app_id, *steam_roots)
        return None

    def restore_from_cloud(self, app_id: int) -> Path | None:
        """Fill a missing banner from the vault when the catalog recorded its hash."""
        if int(app_id) <= 0 or self.cached(app_id) is not None:
            return self.cached(app_id)
        try:
            from services.cloud_metadata_sync import current_engine

            engine = current_engine()
            getter = getattr(getattr(engine, "local", None), "get_mod", None)
            if not callable(getter):
                return None
            card = getter(f"game:{int(app_id)}")
            if not isinstance(card, dict) or not str(card.get("game_cover_sha256") or "").strip():
                return None
            engine._restore_game_cover(card)
        except Exception:
            logger.debug("game cover cloud restore skipped for %s", app_id, exc_info=True)
            return None
        return self.cached(app_id)

    def ensure_async(self, app_id: int) -> None:
        self.ensure_all_async([app_id])

    def data_url(self, app_id: int) -> str:
        data = self.read(app_id)
        if not data or len(data) > 500_000:
            return ""
        return "data:image/jpeg;base64," + base64.b64encode(data).decode("ascii")


steam_header_file = library_header_file
