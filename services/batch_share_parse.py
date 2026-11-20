"""Parse shared Mod list text into source identities (no registration / no DB writes).

Extracts Nexus / Steam URLs and structural Mod IDs from paste dumps. Does not
guess every number in natural language. Callers build URLs and run the existing
registration chain.
"""
from __future__ import annotations

import re
from dataclasses import asdict, dataclass
from urllib.parse import parse_qs, urlsplit

from services.metadata_owner_guard import _NEXUS_SLUG_APP

SOURCE_NEXUS = "nexus"
SOURCE_STEAM = "steam"

_URL_NEXUS = re.compile(
    r"https?://(?:www\.)?nexusmods\.com/([a-z0-9_-]+)/mods/(\d+)(?:[/?#][^\s]*)?",
    re.IGNORECASE,
)
_URL_STEAM = re.compile(
    r"https?://steamcommunity\.com/sharedfiles/filedetails/\?(?:[^#\s]*&)?id=(\d+)",
    re.IGNORECASE,
)
_URL_GENERIC = re.compile(r"https?://[^\s<>\"']+", re.IGNORECASE)
_WRAPPED_ID = re.compile(
    r"[（(\[【]\s*(\d{2,12})\s*[）)\]】]"
)
_VERSION_OR_DATE = re.compile(
    r"\b\d{1,4}(?:\.\d+){1,3}\b|\b\d{4}[-/]\d{1,2}[-/]\d{1,2}\b"
)
_TOKEN_SPLIT = re.compile(r"[\s,，、;；|/\\]+")


@dataclass(frozen=True)
class ParsedShareItem:
    source: str  # nexus | steam | ""
    external_id: str
    url: str
    kind: str  # url | wrapped_id | bare_id | unsupported_url
    raw: str
    note: str = ""
    conflict: bool = False


def nexus_slug_for_app(app_id: int | str) -> str | None:
    try:
        target = int(app_id)
    except (TypeError, ValueError):
        return None
    for slug, known in _NEXUS_SLUG_APP.items():
        if int(known) == target:
            return slug
    return None


def build_nexus_url(*, slug: str, mod_id: str) -> str:
    clean_slug = str(slug or "").strip().lower()
    mid = str(mod_id or "").strip()
    if not clean_slug or clean_slug not in _NEXUS_SLUG_APP:
        raise ValueError("当前游戏没有已映射的 Nexus slug，无法从纯数字生成 Nexus 链接")
    if not mid.isdigit() or int(mid) <= 0:
        raise ValueError("无效的 Nexus Mod ID")
    return f"https://www.nexusmods.com/{clean_slug}/mods/{mid}"


def build_steam_url(mod_id: str) -> str:
    mid = str(mod_id or "").strip()
    if not mid.isdigit() or int(mid) <= 0:
        raise ValueError("无效的 Steam Workshop ID")
    return f"https://steamcommunity.com/sharedfiles/filedetails/?id={mid}"


def parse_share_text(
    text: str,
    *,
    default_source: str = SOURCE_NEXUS,
    nexus_slug: str | None = None,
) -> list[ParsedShareItem]:
    """Return first-seen-order items. Duplicates keep the first occurrence only."""
    source = str(default_source or SOURCE_NEXUS).strip().lower()
    if source not in {SOURCE_NEXUS, SOURCE_STEAM}:
        raise ValueError("无链接 ID 默认来源只支持 nexus 或 steam")
    body = str(text or "")
    if not body.strip():
        return []

    claimed: list[tuple[int, int]] = []
    staged: list[ParsedShareItem] = []

    def _overlap(start: int, end: int) -> bool:
        return any(not (end <= a or start >= b) for a, b in claimed)

    def _claim(start: int, end: int, item: ParsedShareItem) -> None:
        if _overlap(start, end):
            return
        claimed.append((start, end))
        staged.append(item)

    for match in _URL_NEXUS.finditer(body):
        slug, mid = match.group(1).lower(), match.group(2)
        url = f"https://www.nexusmods.com/{slug}/mods/{mid}"
        note = ""
        if nexus_slug and slug != str(nexus_slug).lower():
            note = f"Nexus 游戏路径为 {slug}，与当前游戏 slug {nexus_slug} 不匹配"
        _claim(
            match.start(),
            match.end(),
            ParsedShareItem(
                source=SOURCE_NEXUS,
                external_id=mid,
                url=url,
                kind="url",
                raw=match.group(0),
                note=note,
                conflict=bool(note),
            ),
        )

    for match in _URL_STEAM.finditer(body):
        mid = match.group(1)
        _claim(
            match.start(),
            match.end(),
            ParsedShareItem(
                source=SOURCE_STEAM,
                external_id=mid,
                url=build_steam_url(mid),
                kind="url",
                raw=match.group(0),
            ),
        )

    for match in _URL_GENERIC.finditer(body):
        if _overlap(match.start(), match.end()):
            continue
        raw = match.group(0).rstrip(").,]＞》\"'")
        host = (urlsplit(raw).hostname or "").lower()
        if host in {"nexusmods.com", "www.nexusmods.com"} or host == "steamcommunity.com":
            # Known hosts that failed structured extract (bad path / query).
            _claim(
                match.start(),
                match.end(),
                ParsedShareItem(
                    source="",
                    external_id="",
                    url=raw,
                    kind="unsupported_url",
                    raw=raw,
                    note="已识别为链接但无法解析为受支持的 Nexus / Steam Workshop 身份",
                    conflict=True,
                ),
            )
        else:
            _claim(
                match.start(),
                match.end(),
                ParsedShareItem(
                    source="",
                    external_id="",
                    url=raw,
                    kind="unsupported_url",
                    raw=raw,
                    note=f"不支持的域名：{host or '未知'}",
                    conflict=True,
                ),
            )

    for match in _WRAPPED_ID.finditer(body):
        if _overlap(match.start(), match.end()):
            continue
        mid = match.group(1)
        try:
            item = _from_bare_id(mid, source=source, nexus_slug=nexus_slug, kind="wrapped_id", raw=match.group(0))
        except ValueError as exc:
            item = ParsedShareItem(
                source=source,
                external_id=mid,
                url="",
                kind="wrapped_id",
                raw=match.group(0),
                note=str(exc),
                conflict=True,
            )
        _claim(match.start(), match.end(), item)

    # Bare digit tokens on the remaining text after scrubbing versions/dates/URLs/wrapped.
    remainder = body
    for start, end in sorted(claimed, reverse=True):
        remainder = remainder[:start] + (" " * (end - start)) + remainder[end:]
    remainder = _VERSION_OR_DATE.sub(" ", remainder)
    for token in _TOKEN_SPLIT.split(remainder):
        piece = token.strip()
        if not piece or not piece.isdigit():
            continue
        if len(piece) < 2 or len(piece) > 12:
            continue
        # Years alone are not Mod IDs.
        if len(piece) == 4 and piece.startswith(("19", "20")):
            continue
        idx = remainder.find(piece)
        if idx < 0:
            continue
        # Map back approximately; bare ids are accepted as structural tokens only.
        try:
            item = _from_bare_id(piece, source=source, nexus_slug=nexus_slug, kind="bare_id", raw=piece)
        except ValueError as exc:
            item = ParsedShareItem(
                source=source,
                external_id=piece,
                url="",
                kind="bare_id",
                raw=piece,
                note=str(exc),
                conflict=True,
            )
        # Use a synthetic span in remainder coordinates — de-dupe by identity below.
        staged.append(item)
        remainder = remainder[:idx] + (" " * len(piece)) + remainder[idx + len(piece) :]

    return _dedupe_first_seen(staged)


def _from_bare_id(
    mid: str,
    *,
    source: str,
    nexus_slug: str | None,
    kind: str,
    raw: str,
) -> ParsedShareItem:
    if source == SOURCE_STEAM:
        return ParsedShareItem(
            source=SOURCE_STEAM,
            external_id=mid,
            url=build_steam_url(mid),
            kind=kind,
            raw=raw,
        )
    if not nexus_slug:
        raise ValueError("当前游戏没有已验证的 Nexus slug，无法从纯数字生成链接")
    return ParsedShareItem(
        source=SOURCE_NEXUS,
        external_id=mid,
        url=build_nexus_url(slug=nexus_slug, mod_id=mid),
        kind=kind,
        raw=raw,
    )


def _dedupe_first_seen(items: list[ParsedShareItem]) -> list[ParsedShareItem]:
    seen: set[tuple[str, str]] = set()
    out: list[ParsedShareItem] = []
    for item in items:
        key = (item.source or item.kind, item.external_id or item.url or item.raw)
        if key in seen:
            continue
        seen.add(key)
        out.append(item)
    return out


def items_as_dicts(items: list[ParsedShareItem]) -> list[dict]:
    return [asdict(item) for item in items]
