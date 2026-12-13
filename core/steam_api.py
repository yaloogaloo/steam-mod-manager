"""Steam Web API client with SQLite snapshot interception."""

from __future__ import annotations

import logging
import time
from collections.abc import Callable, Iterator, Mapping, Sequence
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path
from typing import Any, TypeVar
from urllib.parse import urlparse

import requests
from requests.adapters import HTTPAdapter
from urllib3.util.retry import Retry

from .db_manager import DatabaseManager, get_db
from .game_info import GameInfo
from .models import ModMetadata
from .sanitize import sanitize_folder_name
from .scraper import WorkshopPageScraper

logger = logging.getLogger(__name__)

T = TypeVar("T")

STEAM_PUBLISHED_FILE_DETAILS_URL = (
    "https://api.steampowered.com/ISteamRemoteStorage/"
    "GetPublishedFileDetails/v1/"
)
STEAM_APPDETAILS_URL = "https://store.steampowered.com/api/appdetails"

DEFAULT_BATCH_SIZE = 100
# GetPublishedFileDetails posts stay at or below this. A few hundred ids
# overflow a single response body.
PUBLISHED_DETAILS_CHUNK = 100
PUBLISHED_DETAILS_WORKERS = 3
DEFAULT_TIMEOUT = 10
DEFAULT_USER_AGENT = (
    "SteamModManager/0.1 (+https://github.com/local/steam-mod-manager; desktop)"
)

# Manual refresh path only (``refresh_details``). Cached ``get_details_batch``
# keeps ``DEFAULT_TIMEOUT`` and does not use these retries.
REFRESH_CONNECT_TIMEOUT = 10.0
REFRESH_READ_TIMEOUT = 30.0
REFRESH_MAX_ATTEMPTS = 3
# Backoff after failed attempts 1 / 2 / 3 before the next try (or final return).
REFRESH_BACKOFF_SEC = (1.0, 3.0, 5.0)

# Steam GetPublishedFileDetails ``result`` codes we surface distinctly.
_STEAM_RESULT_NOT_FOUND = 9
_STEAM_RESULT_ACCESS_DENIED = 15


class SteamAPIError(Exception):
    """Raised when the Steam Web API returns an unexpected response."""


def _resolve_proxies(
    proxies: Mapping[str, str | None] | None = None,
    *,
    proxy_url: str | None = None,
) -> dict[str, str] | None:
    """
    Reuse Sync Center / Archive proxy contract (same as Mod.io).

    Explicit ``proxies`` / ``proxy_url`` win; otherwise ``archive_proxies_dict``.
    Never force a permanent NO_PROXY that bypasses the user's proxy settings —
    that caused ``api.steampowered.com`` HTTPS timeouts on networks that need
    the configured proxy.
    """
    if proxies is not None:
        cleaned = {
            str(k): str(v)
            for k, v in proxies.items()
            if v is not None and str(v).strip()
        }
        return cleaned or None
    if proxy_url is not None:
        url = str(proxy_url or "").strip()
        return {"http": url, "https": url} if url else None
    try:
        from services.archive import archive_proxies_dict

        return archive_proxies_dict(None)
    except Exception as exc:  # noqa: BLE001
        logger.warning(
            "Steam API proxy resolution failed; using direct: %s", exc
        )
        return None


def _build_session(
    user_agent: str,
    *,
    proxies: dict[str, str] | None = None,
) -> requests.Session:
    session = requests.Session()
    # Ignore process env proxies; apply Sync Center / archive proxy explicitly.
    session.trust_env = False
    session.proxies.clear()
    if proxies:
        session.proxies.update(proxies)
    session.headers.setdefault("User-Agent", user_agent)
    retry = Retry(
        total=2,
        connect=2,
        read=2,
        backoff_factor=0.3,
        status_forcelist=(429, 500, 502, 503, 504),
        allowed_methods=frozenset({"GET", "POST", "HEAD"}),
        raise_on_status=False,
    )
    adapter = HTTPAdapter(max_retries=retry)
    session.mount("https://", adapter)
    session.mount("http://", adapter)
    return session


def _format_steam_network_error(
    exc: BaseException,
    *,
    url: str,
    proxy_enabled: bool,
) -> str:
    """Classify transport failures without treating them as empty Steam payloads."""
    hostname = "api.steampowered.com"
    try:
        hostname = urlparse(url).hostname or hostname
    except Exception:  # noqa: BLE001
        pass
    name = type(exc).__name__
    cause = getattr(exc, "__cause__", None) or getattr(exc, "args", [None])[0]
    for candidate in (exc, cause):
        cname = type(candidate).__name__ if candidate is not None else ""
        text = str(candidate or "")
        if "ConnectTimeout" in cname or "ConnectTimeout" in text:
            name = "ConnectTimeout"
            break
        if (
            "ReadTimeout" in cname
            or "ReadTimeout" in text
            or "timed out" in text.lower()
        ):
            name = "ReadTimeout"
            break
        if "ProxyError" in cname:
            name = "ProxyError"
            break
        if "SSLError" in cname:
            name = "SSLError"
            break
        if "ConnectionError" in cname:
            name = "ConnectionError"
            break
    proxy_label = "proxy=enabled" if proxy_enabled else "proxy=direct"
    status = getattr(getattr(exc, 'response', None), 'status_code', None)
    if status is not None:
        name = f'HTTP {status}' + (' 限流，请稍后重试' if status == 429 else ' 来源不存在' if status == 404 else '')
    return f"Steam API network failure: {name} {hostname} ({proxy_label})"


def _steam_result_fetch_error(result: int, file_id: str) -> str:
    """Map Steam ``result`` codes to distinct non-network failure messages."""
    if result == _STEAM_RESULT_NOT_FOUND:
        return f"Steam Workshop item not found (result=9) id={file_id}"
    if result == _STEAM_RESULT_ACCESS_DENIED:
        return f"Steam Workshop item access denied (result=15) id={file_id}"
    if result == 0:
        return f"Steam API returned empty result (result=0) id={file_id}"
    return f"Steam API result code: {result} id={file_id}"


class SteamWorkshopClient:
    """
    Fetch Workshop / Store metadata with SQLite-first caching.

    Flow: **query DB → network only for misses → upsert DB**.
    """

    def __init__(
        self,
        *,
        session: requests.Session | None = None,
        timeout: float = DEFAULT_TIMEOUT,
        batch_size: int = DEFAULT_BATCH_SIZE,
        request_interval: float = 0.2,
        user_agent: str = DEFAULT_USER_AGENT,
        enable_scrape_fallback: bool = True,
        db: DatabaseManager | None = None,
        proxies: Mapping[str, str | None] | None = None,
        proxy_url: str | None = None,
    ) -> None:
        from services.business_resources import current_resources
        resources = current_resources()
        self._details_url = resources.steam_api_url if resources and resources.steam_api_url else STEAM_PUBLISHED_FILE_DETAILS_URL
        self._refresh_timeout = (1.0, 2.0) if resources and resources.steam_api_url else (REFRESH_CONNECT_TIMEOUT, REFRESH_READ_TIMEOUT)
        self.timeout = timeout
        self.batch_size = max(1, min(batch_size, 100))
        self.request_interval = max(0.0, request_interval)
        self.enable_scrape_fallback = enable_scrape_fallback
        self._owns_session = session is None
        self._proxies = _resolve_proxies(proxies, proxy_url=proxy_url)
        self._session = session or _build_session(
            user_agent, proxies=self._proxies
        )
        if session is not None:
            self._session.trust_env = False
            self._session.headers.setdefault("User-Agent", user_agent)
            if self._proxies:
                self._session.proxies.clear()
                self._session.proxies.update(self._proxies)
        self._last_request_at = 0.0
        self._scraper: WorkshopPageScraper | None = None
        self._failed_app_ids: set[str] = set()
        self.db = db or get_db()
        logger.info(
            "Steam API HTTP proxy %s",
            "enabled" if self._proxies else "disabled",
        )

    @property
    def session(self) -> requests.Session:
        return self._session

    def close(self) -> None:
        if self._scraper is not None:
            self._scraper.close()
            self._scraper = None
        if self._owns_session:
            self._session.close()

    def _get_scraper(self) -> WorkshopPageScraper:
        if self._scraper is None:
            self._scraper = WorkshopPageScraper(
                session=self._session,
                timeout=self.timeout,
            )
        return self._scraper

    def __enter__(self) -> SteamWorkshopClient:
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()

    def _request(
        self,
        method: str,
        url: str,
        *,
        timeout: float | tuple[float, float] | None = None,
        **kwargs: Any,
    ) -> requests.Response:
        if self._proxies:
            kwargs.setdefault("proxies", self._proxies)
        kwargs.setdefault("timeout", timeout if timeout is not None else self.timeout)
        self._throttle()
        return self._session.request(method, url, **kwargs)

    # ------------------------------------------------------------------
    # Games — SQLite first
    # ------------------------------------------------------------------

    def get_app_name(self, app_id: int | str, *, english: bool = True) -> str | None:
        info = self.get_game_info(app_id, english=english)
        if info.fetch_error and not info.name:
            return None
        name = info.name.strip()
        if name.startswith("App_") and info.fetch_error:
            return None
        return name or None

    def get_game_folder_name(self, app_id: int | str) -> str:
        info = self.get_game_info(app_id)
        return info.folder_name or info.display_name

    def get_game_info(self, app_id: int | str, *, english: bool = True) -> GameInfo:
        """
        Resolve Store metadata. Never raises.

        1. ``SELECT`` from ``games``
        2. On miss → Store API
        3. On success → ``INSERT`` / upsert
        """
        key = str(app_id).strip()
        if not key or key == "0" or not key.isdigit():
            return GameInfo.fallback(0, "missing app id")

        numeric_id = int(key)
        fallback = GameInfo.fallback(numeric_id)

        try:
            cached = self.db.get_game(numeric_id)
            if cached and cached.name:
                return cached

            if key in self._failed_app_ids:
                return fallback

            payload = self._fetch_appdetails_payload(key, english=english)
            if payload is None:
                self._failed_app_ids.add(key)
                return fallback

            name = str(payload.get("name") or "").strip()
            header = str(payload.get("header_image") or "").strip()
            desc = str(payload.get("short_description") or "").strip()
            if not name:
                self._failed_app_ids.add(key)
                return fallback

            info = GameInfo(
                app_id=numeric_id,
                name=name,
                header_image=header,
                short_description=desc,
                folder_name=sanitize_folder_name(name, fallback=fallback.name),
            )
            self.db.upsert_game(info)
            self._failed_app_ids.discard(key)
            return info
        except Exception as exc:  # noqa: BLE001
            logger.warning(
                "get_game_info(%s) failed (%s) — using %s",
                key,
                exc,
                fallback.name,
            )
            self._failed_app_ids.add(key)
            return fallback

    def resolve_game_names(
        self,
        metas: Sequence[ModMetadata],
        *,
        on_progress: Callable[[int, int], None] | None = None,
        max_workers: int = 8,
    ) -> None:
        """Fill ``meta.game_name`` using DB-first unique AppID resolution."""
        if not metas:
            return

        for meta in metas:
            if not meta.app_id and meta.source_path:
                inferred = _infer_app_id_from_path(meta.source_path)
                if inferred:
                    meta.app_id = inferred

        resolved: dict[int, str] = {}
        missing: list[int] = []
        for meta in metas:
            app_id = int(meta.app_id or 0)
            if not app_id:
                resolved[0] = "Unknown Game"
                continue
            if app_id in resolved:
                continue
            cached = self.db.get_game(app_id)
            if cached and cached.name:
                resolved[app_id] = cached.folder_name or cached.display_name
            else:
                missing.append(app_id)

        if missing:
            workers = max(1, min(max_workers, len(missing)))

            def _fetch(app_id: int) -> tuple[int, GameInfo]:
                with SteamWorkshopClient(
                    timeout=self.timeout,
                    enable_scrape_fallback=False,
                    request_interval=0.05,
                    db=self.db,
                    proxies=self._proxies,
                ) as client:
                    return app_id, client.get_game_info(app_id)

            done = 0
            with ThreadPoolExecutor(max_workers=workers) as pool:
                futures = {pool.submit(_fetch, aid): aid for aid in missing}
                for fut in as_completed(futures):
                    app_id, info = fut.result()
                    resolved[app_id] = info.folder_name or info.display_name
                    done += 1
                    if on_progress:
                        on_progress(done, len(missing))

        for meta in metas:
            app_id = int(meta.app_id or 0)
            meta.game_name = resolved.get(
                app_id,
                f"App_{app_id}" if app_id else "Unknown Game",
            )
        if on_progress and not missing:
            on_progress(len(metas), len(metas))

    def _fetch_appdetails_payload(
        self, app_id: str, *, english: bool
    ) -> dict[str, Any] | None:
        params: dict[str, str] = {"appids": app_id}
        if english:
            params["l"] = "english"
        try:
            response = self._request(
                "GET",
                STEAM_APPDETAILS_URL,
                params=params,
                timeout=self.timeout,
            )
            response.raise_for_status()
            payload = response.json()
        except requests.RequestException as exc:
            logger.warning(
                "Store appdetails failed for %s (%s) — will use App_%s",
                app_id,
                exc,
                app_id,
            )
            return None
        except ValueError as exc:
            logger.warning("Store appdetails JSON error for %s: %s", app_id, exc)
            return None

        entry = payload.get(str(app_id)) if isinstance(payload, dict) else None
        if not isinstance(entry, dict) or not entry.get("success"):
            logger.info("Store returned no data for app %s", app_id)
            return None
        data = entry.get("data")
        return data if isinstance(data, dict) else None

    # ------------------------------------------------------------------
    # Mods — SQLite first, network only for misses
    # ------------------------------------------------------------------

    def get_details(self, published_file_id: str | int) -> ModMetadata:
        results = self.get_details_batch([str(published_file_id)])
        if not results:
            return ModMetadata(
                published_file_id=str(published_file_id),
                fetch_error="Empty response from Steam API",
            )
        return results[0]

    def refresh_details(
        self,
        published_file_ids: Sequence[str | int],
        *,
        on_progress: Callable[[int, int], None] | None = None,
        scrape_workers: int = 4,
        enable_scrape_fallback: bool | None = None,
    ) -> list[ModMetadata]:
        """
        Force network re-fetch for the given Workshop IDs (ignores SQLite cache).

        Returns ``ModMetadata`` list only — does **not** write ``mods`` rows.
        Workshop ``published_file_id`` is not ``mods.mod_id``; callers must
        UPDATE the existing entity by internal PK (see metadata_refresh).

        Manual-refresh path: connect/read timeouts + up to 3 attempts with
        backoff (1s / 3s / 5s). Does not change ``get_details_batch`` caching.

        Workshop HTML scrape is off by default here so a single-mod refresh does
        not fan out into page scrapes (including unrelated concurrent noise).
        Pass ``enable_scrape_fallback=True`` to restore scrape after API retries.
        """
        ids = [str(i).strip() for i in published_file_ids if str(i).strip()]
        if not ids:
            return []

        # Refresh defaults to API-only unless the caller explicitly opts in.
        use_scrape = (
            False
            if enable_scrape_fallback is None
            else bool(enable_scrape_fallback)
        )

        fetched: dict[str, ModMetadata] = {}
        total = len(ids)
        done = 0
        for chunk in _chunked(ids, self.batch_size):
            batch = self._request_published_file_details_refresh(list(chunk))
            if use_scrape:
                batch = self._parallel_scrape_fallback(
                    batch, max_workers=scrape_workers
                )
            # Provider-only: never upsert by published_file_id (Workshop ≠ PK).
            # Callers (metadata_refresh) UPDATE the existing mods.mod_id row.
            for meta in batch:
                fetched[meta.published_file_id] = meta
            done += len(chunk)
            if on_progress:
                on_progress(done, total)

        return [fetched.get(mid) or ModMetadata(
            published_file_id=mid,
            fetch_error="Empty response from Steam API",
        ) for mid in ids]

    def get_published_file_details_once(
        self,
        published_file_ids: Sequence[str | int],
        *,
        timeout: float = 8,
        localize: bool = False,
    ) -> list[ModMetadata]:
        """GetPublishedFileDetails for every id, in posts of at most 100.

        A few hundred Workshop records do not fit in one response. Chunks run
        with a small pool and are merged back into the caller's id order.
        ``localize=False`` keeps this off the per-id community page fetch.
        """
        ids = [str(i).strip() for i in published_file_ids if str(i).strip()]
        if not ids:
            return []
        chunks = [
            ids[start:start + PUBLISHED_DETAILS_CHUNK]
            for start in range(0, len(ids), PUBLISHED_DETAILS_CHUNK)
        ]

        def _post(chunk: list[str]) -> list[ModMetadata]:
            return self._request_published_file_details(
                chunk,
                timeout=timeout,
                disable_adapter_retries=True,
                localize=localize,
            )

        if len(chunks) == 1:
            parts = [_post(chunks[0])]
        else:
            parts = [None] * len(chunks)
            workers = min(PUBLISHED_DETAILS_WORKERS, len(chunks))
            with ThreadPoolExecutor(max_workers=workers) as pool:
                futures = {pool.submit(_post, chunk): index for index, chunk in enumerate(chunks)}
                for future in as_completed(futures):
                    index = futures[future]
                    try:
                        parts[index] = future.result()
                    except Exception as exc:  # noqa: BLE001
                        logger.warning("Steam details chunk %s failed: %s", index, exc)
                        parts[index] = [
                            ModMetadata(published_file_id=fid, fetch_error=str(exc))
                            for fid in chunks[index]
                        ]
        by_id: dict[str, ModMetadata] = {}
        for part in parts:
            for meta in part or []:
                by_id[str(meta.published_file_id)] = meta
        return [
            by_id.get(fid) or ModMetadata(
                published_file_id=fid,
                fetch_error="ID missing from Steam API response",
            )
            for fid in ids
        ]

    def get_details_batch(
        self,
        published_file_ids: Sequence[str | int],
        *,
        on_progress: Callable[[int, int], None] | None = None,
        scrape_workers: int = 12,
    ) -> list[ModMetadata]:
        """
        Resolve Workshop IDs with DB interception for **existing** entities.

        Workshop ``published_file_id`` is never treated as ``mods.mod_id``.
        Cache hits resolve Workshop → Internal PK; network results UPDATE
        existing rows only via :meth:`DatabaseManager.upsert_mods` (no INSERT).
        """
        ids = [str(i) for i in published_file_ids if str(i).strip()]
        if not ids:
            return []

        cached_by_workshop: dict[str, ModMetadata] = {}
        for wid in ids:
            entity = self.db.resolve_steam_entity_mod_id(wid)
            if entity is None:
                continue
            row = self.db.get_mod(entity)
            if row is None:
                continue
            # Preserve Workshop axis on the returned stub for callers.
            if not str(row.published_file_id or "").strip():
                row.published_file_id = wid
            cached_by_workshop[wid] = row

        missing = [
            wid
            for wid in ids
            if wid not in cached_by_workshop or not cached_by_workshop[wid].title
        ]

        fetched: dict[str, ModMetadata] = {}
        if missing:
            total_missing = len(missing)
            done = 0
            for chunk in _chunked(missing, self.batch_size):
                batch = self._request_published_file_details(list(chunk))
                if self.enable_scrape_fallback:
                    batch = self._parallel_scrape_fallback(
                        batch, max_workers=scrape_workers
                    )
                to_store: list[ModMetadata] = []
                for meta in batch:
                    fetched[meta.published_file_id] = meta
                    if meta.title and not meta.fetch_error:
                        # Bind internal_id when entity already exists.
                        entity = self.db.resolve_steam_entity_mod_id(
                            meta.published_file_id,
                            app_id=int(meta.app_id or 0),
                        )
                        if entity:
                            meta.internal_id = entity
                            to_store.append(meta)
                if to_store:
                    self.db.upsert_mods(to_store)
                done += len(chunk)
                if on_progress:
                    # Progress over full requested set (cached + fetched)
                    hit = len(ids) - total_missing
                    on_progress(hit + done, len(ids))
        elif on_progress:
            on_progress(len(ids), len(ids))

        ordered: list[ModMetadata] = []
        for mid in ids:
            if mid in fetched and fetched[mid].title:
                ordered.append(fetched[mid])
            elif mid in cached_by_workshop and cached_by_workshop[mid].title:
                ordered.append(cached_by_workshop[mid])
            elif mid in fetched:
                ordered.append(fetched[mid])
            else:
                ordered.append(
                    ModMetadata(
                        published_file_id=mid,
                        fetch_error="Not in local DB and network fetch failed",
                    )
                )
        return ordered

    def _parallel_scrape_fallback(
        self,
        batch: list[ModMetadata],
        *,
        max_workers: int = 12,
    ) -> list[ModMetadata]:
        need_idx = [
            i for i, meta in enumerate(batch) if meta.fetch_error or not meta.title
        ]
        if not need_idx:
            return batch

        results = list(batch)
        workers = max(1, min(max_workers, len(need_idx)))

        def _scrape_one(meta: ModMetadata) -> ModMetadata:
            with WorkshopPageScraper(timeout=self.timeout) as scraper:
                try:
                    scraped = scraper.fetch(meta.published_file_id)
                except requests.RequestException as exc:
                    logger.warning(
                        "Workshop page scrape failed for %s: %s",
                        meta.published_file_id,
                        exc,
                    )
                    return meta
                if scraped.title and not scraped.fetch_error:
                    scraped.source_path = meta.source_path
                    return scraped
                if scraped.fetch_error and meta.fetch_error:
                    scraped.fetch_error = (
                        f"{meta.fetch_error}; scrape: {scraped.fetch_error}"
                    )
                return scraped if scraped.title else meta

        with ThreadPoolExecutor(max_workers=workers) as pool:
            future_map = {pool.submit(_scrape_one, batch[i]): i for i in need_idx}
            for fut in as_completed(future_map):
                idx = future_map[fut]
                try:
                    results[idx] = fut.result()
                except Exception as exc:  # noqa: BLE001
                    logger.warning("Scrape worker failed: %s", exc)
        return results

    def download_preview(
        self,
        preview_url: str,
        dest_path: str | Path,
        *,
        overwrite: bool = True,
    ) -> Path | None:
        if not preview_url:
            return None

        dest = Path(dest_path)
        if dest.exists() and not overwrite:
            return dest
        dest.parent.mkdir(parents=True, exist_ok=True)

        try:
            response = self._request(
                "GET",
                preview_url,
                timeout=self.timeout,
                stream=True,
            )
            response.raise_for_status()
            if not dest.suffix:
                content_type = (response.headers.get("Content-Type") or "").lower()
                ext = _ext_from_content_type(content_type) or ".jpg"
                dest = dest.with_suffix(ext)
            with dest.open("wb") as fh:
                for block in response.iter_content(chunk_size=64 * 1024):
                    if block:
                        fh.write(block)
            return dest
        except requests.RequestException as exc:
            logger.warning("Failed to download preview %s: %s", preview_url, exc)
            if dest.exists():
                try:
                    dest.unlink()
                except OSError:
                    pass
            return None

    def fetch_and_save_cover(
        self,
        metadata: ModMetadata,
        dest_dir: str | Path,
        *,
        filename: str = "preview",
    ) -> Path | None:
        if not metadata.preview_url:
            return None
        dest_dir = Path(dest_dir)
        url_path = metadata.preview_url.split("?", 1)[0]
        suffix = Path(url_path).suffix.lower()
        if suffix not in {".jpg", ".jpeg", ".png", ".gif", ".webp"}:
            suffix = ""
        target = dest_dir / f"{filename}{suffix}"
        saved = self.download_preview(metadata.preview_url, target)
        if saved:
            metadata.cover_path = str(saved)
        return saved

    def _request_without_adapter_retries(
        self,
        method: str,
        url: str,
        *,
        timeout: float | tuple[float, float],
        **kwargs: Any,
    ) -> requests.Response:
        """One-shot HTTP call without urllib3 Retry (manual refresh owns backoff)."""
        if self._proxies:
            kwargs.setdefault("proxies", self._proxies)
        kwargs["timeout"] = timeout
        self._throttle()
        session = requests.Session()
        session.trust_env = False
        session.headers.update(dict(self._session.headers))
        if self._proxies:
            session.proxies.clear()
            session.proxies.update(self._proxies)
        adapter = HTTPAdapter(max_retries=0)
        session.mount("https://", adapter)
        session.mount("http://", adapter)
        try:
            from services.business_resources import current_resources, _scope
            resources = current_resources()
            if resources and resources.steam_public:
                source_network = getattr(resources, 'steam_source_network_active', lambda: False)()
                if method != 'POST' or url != STEAM_PUBLISHED_FILE_DETAILS_URL or (self._proxies and not source_network):
                    raise PermissionError('仅允许无代理的固定 Steam 元数据接口')
                from services.business_resources import resolve_steam_addresses
                if not source_network:
                    _scope.get().steam_addresses = resolve_steam_addresses()
                kwargs['allow_redirects'] = False
                kwargs['stream'] = True
                response = session.request(method, url, **kwargs)
                try:
                    if 300 <= response.status_code < 400:
                        raise PermissionError('Steam 来源重定向被拒绝')
                    response.raise_for_status()
                    blocks, total = [], 0
                    for block in response.iter_content(65536):
                        total += len(block)
                        if total > 16 * 1024 * 1024:
                            raise ValueError('Steam 元数据响应超过 16 MiB 限制')
                        blocks.append(block)
                    response._content = b''.join(blocks)
                    _scope.get().network.append({'url':url,'status':response.status_code,'bytes':total})
                    return response
                finally:
                    response.close()
            return session.request(method, url, **kwargs)
        finally:
            session.close()

    def _request_published_file_details_refresh(
        self, published_file_ids: Sequence[str]
    ) -> list[ModMetadata]:
        """
        GetPublishedFileDetails with connect/read timeouts and 3 attempts.

        Used only by ``refresh_details``. On exhaustion, returns ModMetadata
        rows with the last visible ``fetch_error`` (no silent swallow).
        Application-level backoff owns retries (no urllib3 Retry stacking).
        """
        ids = [str(fid).strip() for fid in published_file_ids if str(fid).strip()]
        if not ids:
            return []

        timeout = self._refresh_timeout
        last_batch: list[ModMetadata] | None = None

        for attempt in range(1, REFRESH_MAX_ATTEMPTS + 1):
            batch = self._request_published_file_details(
                ids,
                timeout=timeout,
                disable_adapter_retries=True,
            )
            last_batch = batch
            if not _batch_needs_network_retry(batch):
                if attempt > 1:
                    logger.info(
                        "Steam refresh API succeeded on attempt %s/%s for %s id(s)",
                        attempt,
                        REFRESH_MAX_ATTEMPTS,
                        len(ids),
                    )
                return batch

            err_sample = next(
                (m.fetch_error for m in batch if m.fetch_error),
                "unknown network error",
            )
            delay = REFRESH_BACKOFF_SEC[
                min(attempt - 1, len(REFRESH_BACKOFF_SEC) - 1)
            ]
            if attempt >= REFRESH_MAX_ATTEMPTS:
                logger.error(
                    "Steam refresh API failed after %s attempts for %s: %s",
                    REFRESH_MAX_ATTEMPTS,
                    ",".join(ids),
                    err_sample,
                )
                break

            logger.warning(
                "Steam refresh API attempt %s/%s failed (%s); retry in %.0fs",
                attempt,
                REFRESH_MAX_ATTEMPTS,
                err_sample,
                delay,
            )
            time.sleep(delay)

        return last_batch or [
            ModMetadata(
                published_file_id=fid,
                fetch_error="Steam API refresh failed",
            )
            for fid in ids
        ]

    def _request_published_file_details(
        self,
        published_file_ids: Sequence[str],
        *,
        timeout: float | tuple[float, float] | None = None,
        disable_adapter_retries: bool = False,
        localize: bool = True,
    ) -> list[ModMetadata]:
        form: dict[str, str | int] = {"itemcount": len(published_file_ids)}
        for index, file_id in enumerate(published_file_ids):
            form[f"publishedfileids[{index}]"] = file_id

        req_timeout = self.timeout if timeout is None else timeout
        proxy_on = bool(self._proxies)
        logger.info(
            "Calling Steam GetPublishedFileDetails count=%s proxy=%s",
            len(published_file_ids),
            "enabled" if proxy_on else "direct",
        )
        try:
            if disable_adapter_retries:
                response = self._request_without_adapter_retries(
                    "POST",
                    self._details_url,
                    data=form,
                    timeout=req_timeout,
                )
            else:
                response = self._request(
                    "POST",
                    self._details_url,
                    data=form,
                    timeout=req_timeout,
                )
            response.raise_for_status()
            payload = response.json()
        except requests.RequestException as exc:
            msg = _format_steam_network_error(
                exc,
                url=self._details_url,
                proxy_enabled=proxy_on,
            )
            logger.error("%s original=%s", msg, exc)
            return [
                ModMetadata(published_file_id=fid, fetch_error=msg)
                for fid in published_file_ids
            ]
        except ValueError as exc:
            logger.error("Invalid JSON from Steam API: %s", exc)
            return [
                ModMetadata(
                    published_file_id=fid,
                    fetch_error=f"Invalid JSON from Steam API: {exc}",
                )
                for fid in published_file_ids
            ]

        try:
            details = payload["response"]["publishedfiledetails"]
        except (KeyError, TypeError):
            logger.error("Unexpected Steam API payload shape")
            return [
                ModMetadata(
                    published_file_id=fid,
                    fetch_error="Unexpected Steam API payload shape",
                )
                for fid in published_file_ids
            ]

        if not isinstance(details, list) or not details:
            logger.error(
                "Steam API returned empty publishedfiledetails for %s id(s)",
                len(published_file_ids),
            )
            return [
                ModMetadata(
                    published_file_id=fid,
                    fetch_error="Steam API returned empty publishedfiledetails",
                )
                for fid in published_file_ids
            ]

        by_id: dict[str, ModMetadata] = {}
        for item in details:
            if not isinstance(item, dict):
                continue
            file_id = str(item.get("publishedfileid", "") or "")
            result = int(item.get("result", 0) or 0)
            if result != 1:
                by_id[file_id] = ModMetadata(
                    published_file_id=file_id,
                    fetch_error=_steam_result_fetch_error(result, file_id),
                )
            else:
                by_id[file_id] = ModMetadata.from_api_response(item)

        ordered: list[ModMetadata] = []
        for file_id in published_file_ids:
            meta = by_id.get(file_id)
            if meta is None:
                meta = ModMetadata(
                    published_file_id=file_id,
                    fetch_error="ID missing from Steam API response",
                )
            ordered.append(meta)
        if not localize:
            return ordered
        return self._prefer_schinese_text(ordered)

    def _prefer_schinese_text(
        self,
        batch: list[ModMetadata],
        *,
        max_workers: int = 8,
    ) -> list[ModMetadata]:
        """Overlay author Simplified Chinese title/description from Workshop pages.

        ``GetPublishedFileDetails`` has no language parameter. Community pages
        accept ``l=schinese``; missing Chinese localizations still return the
        author's original text — never machine-translated. Failures keep API text.
        User display overrides are enforced later by metadata_ownership / refresh.
        """
        need = [
            i
            for i, meta in enumerate(batch)
            if meta.title and not meta.fetch_error
        ]
        if not need:
            return batch
        results = list(batch)
        workers = max(1, min(max_workers, len(need)))

        def _one(meta: ModMetadata) -> ModMetadata:
            try:
                with WorkshopPageScraper(timeout=self.timeout) as scraper:
                    localized = scraper.fetch(meta.published_file_id, language="schinese")
            except requests.RequestException as exc:
                logger.info(
                    "schinese workshop page skipped for %s: %s",
                    meta.published_file_id,
                    exc,
                )
                return meta
            if not localized.title or localized.fetch_error:
                return meta
            meta.title = localized.title
            if localized.description:
                meta.description = localized.description
            if not meta.preview_url and localized.preview_url:
                meta.preview_url = localized.preview_url
            return meta

        with ThreadPoolExecutor(max_workers=workers) as pool:
            future_map = {pool.submit(_one, batch[i]): i for i in need}
            for fut in as_completed(future_map):
                idx = future_map[fut]
                try:
                    results[idx] = fut.result()
                except Exception as exc:  # noqa: BLE001
                    logger.info("schinese overlay worker failed: %s", exc)
        return results

    def _throttle(self) -> None:
        if self.request_interval <= 0:
            return
        elapsed = time.monotonic() - self._last_request_at
        remaining = self.request_interval - elapsed
        if remaining > 0:
            time.sleep(remaining)
        self._last_request_at = time.monotonic()


def _is_retryable_steam_fetch_error(error: str | None) -> bool:
    """True for transient transport failures worth refreshing again."""
    text = str(error or "").lower()
    if not text:
        return False
    needles = (
        "timeout",
        "timed out",
        "connecttimeout",
        "readtimeout",
        "connection aborted",
        "connection reset",
        "temporarily unavailable",
        "name or service not known",
        "failed to resolve",
        "max retries exceeded",
        "connectionerror",
        "sslerror",
        "proxyerror",
        "10060",  # Windows WSAETIMEDOUT
        "10054",  # connection reset
    )
    return any(n in text for n in needles)


def _batch_needs_network_retry(batch: list[ModMetadata]) -> bool:
    """Retry when every requested id failed with a transient network error."""
    if not batch:
        return True
    if any(m.title and not m.fetch_error for m in batch):
        return False
    return all(_is_retryable_steam_fetch_error(m.fetch_error) for m in batch)


def _infer_app_id_from_path(source_path: str | Path) -> int:
    path = Path(source_path)
    parent = path.parent.name
    if parent.isdigit():
        return int(parent)
    return 0


def _chunked(items: Sequence[T], size: int) -> Iterator[Sequence[T]]:
    for start in range(0, len(items), size):
        yield items[start : start + size]


def _ext_from_content_type(content_type: str) -> str | None:
    mapping = {
        "image/jpeg": ".jpg",
        "image/jpg": ".jpg",
        "image/png": ".png",
        "image/gif": ".gif",
        "image/webp": ".webp",
    }
    mime = content_type.split(";", 1)[0].strip()
    return mapping.get(mime)
