"""Cyberpunk 2077 deploy: configured mod directory plus verified game-root trees.

STRATEGY SCOPE (same contract as every ``DeployStrategy``)

Strategy = path mapping only. Extraction, checkbox selection, copy, backup,
verify, and manifest writes stay on the existing ModDeployer pipeline
(``Resolve → FilePlan → Backup → Apply → Verify → Manifest``).

RULES IMPLEMENTED

1. Download origin is not an input: every source site maps the same way. No
   per-extension or per-source deploy backend.
2. Plain loose ``.archive`` payload always lands in
   ``<game root>/archive/pc/mod/`` by basename — never in an extra
   ``<ModName>/`` wrapper, and **independent of** ``game.mod_path``. The user
   is not required to set ``mod_path`` to that folder.
3. Explicit install structures are anchored and mapped onto the game root:

   =========================  ===========================================
   ``archive/pc/mod/...``     ``<game root>/archive/pc/mod/...``
   ``r6/...``                 ``<game root>/r6/...``
   ``bin/x64/...``            ``<game root>/bin/x64/...``
   ``red4ext/...``            ``<game root>/red4ext/...``
   ``engine/...``             ``<game root>/engine/...``
   ``mods/<REDmod>/...``      ``<game root>/mods/<REDmod>/...``
   =========================  ===========================================

   Leading packaging wrappers are dropped by anchoring, never by "strip N
   parent folders". ``.archive`` files under ``red4ext/`` or a REDmod tree
   keep that structure — they are not relocated by extension alone.
4. REDmod folders (valid ``info.json`` plus content directories) keep their
   own folder under ``<game root>/mods/``. Their ``.archive`` files are never
   split out into ``archive/pc/mod``.
5. The game root comes from the registered/verified ``game.install_path``
   only. It is never derived by walking up parent folders, string
   replacement, or guessing an install location. Game-root targets that
   cannot be resolved refuse the deploy instead of writing a guess.
6. Scattered non-``.archive`` files with no recognizable structure follow
   the configured directory (``game.mod_path``) by basename. There is no
   DLL / Lua / INI / RED4ext target inference and no manual install wizard.

REDmod *file* deployment only — this module never installs REDmod DLC, starts
REDlauncher, compiles REDmod content, or edits game launch settings.
"""

from __future__ import annotations

import json
import logging
from pathlib import Path

from services.deploy_rules.base import (
    DeployContext,
    DeployStrategy,
    StrategyResult,
    inert_strategy_deploy,
    is_rel_path_allowed,
)
from services.deploy_rules.manifest import (
    DeployManifest,
    ManifestFileEntry,
    remove_empty_parents,
)
from services.file_ops import INFO_DIR_NAME, LEGACY_INFO_DIR_NAME
from services.importers.local_scanner import is_skipped_mod_path_part

logger = logging.getLogger(__name__)

CYBERPUNK_2077_APP_ID = 1091500
DEPLOY_TYPE_CYBERPUNK_2077 = "cyberpunk_2077"

_ENTRY_TYPE = "folder_copy"
_MISSING_MOD_PATH = "请先配置游戏部署目录"
_NO_PAYLOAD = "没有可部署的文件"
_UNRESOLVED_GAME_ROOT = (
    "赛博朋克 2077 部署失败：无法从当前游戏安装目录可靠定位游戏根目录"
    "（r6 / bin/x64 / red4ext / engine / mods）。请确认游戏设置中的安装目录后重试。"
    "未猜测部署位置，未写入游戏目录。"
)
_DROPPED_DUPLICATE = (
    "赛博朋克 2077 部署：以下目标由多个文件映射到同一路径，已保留先出现的文件："
)

_IGNORE_DIR_NAMES = frozenset(
    {INFO_DIR_NAME, LEGACY_INFO_DIR_NAME, "历史版本", "__MACOSX"}
)

_KIND_MOD_DIR = "mod_dir"
_KIND_GAME = "game"

# Canonical Cyberpunk archive Mod folder under the verified game root.
# Loose ``.archive`` and explicit ``archive/pc/mod/...`` trees always use this
# path — never ``game.mod_path``.
_ARCHIVE_PC_MOD = Path("archive") / "pc" / "mod"


def _is_loose_game_archive_name(name: str) -> bool:
    """True for a bare Cyberpunk ``.archive`` filename (not ``.archive.xl``)."""
    folded = str(name or "").casefold()
    return folded.endswith(".archive") and not folded.endswith(".archive.xl")


# Explicit install structures. ``allowed_first`` constrains nested *child
# folders* under the marker (e.g. red4ext/plugins/...); a single file directly
# on the marker (red4ext/RED4ext.dll) is always accepted. An empty set means
# the marker itself is specific enough. ``min_rest`` is the minimum number of
# path parts that must remain (the filename included).
_MARKERS: tuple[tuple[tuple[str, ...], str, frozenset[str], int], ...] = (
    (("archive", "pc", "mod"), _KIND_MOD_DIR, frozenset(), 1),
    (("bin", "x64"), _KIND_GAME, frozenset(), 1),
    (("red4ext",), _KIND_GAME, frozenset({"plugins", "mods", "logs"}), 1),
    (("engine",), _KIND_GAME, frozenset({"config", "internals", "mods", "tools"}), 1),
    (
        ("r6",),
        _KIND_GAME,
        frozenset({"scripts", "tweaks", "config", "input", "cache", "bin"}),
        1,
    ),
    (("mods",), _KIND_GAME, frozenset(), 2),
)

# Folders that make a Cyberpunk 2077 install root recognizable.
_GAME_ROOT_MARKERS: tuple[tuple[str, ...], ...] = (
    ("bin", "x64"),
    ("archive", "pc"),
    ("r6",),
    ("red4ext",),
    ("engine",),
)

# REDmod content directories required next to ``info.json``.
_REDMOD_CONTENT_DIRS = frozenset({"archives", "scripts", "tweaks", "r6", "reds"})

# Empty-parent pruning stops: game structure folders are never removed.
_EMPTY_PARENT_STOPS: tuple[str, ...] = (
    "archive",
    "archive/pc",
    "archive/pc/mod",
    "r6",
    "r6/scripts",
    "r6/tweaks",
    "r6/config",
    "r6/input",
    "bin/x64",
    "bin/x64/plugins",
    "bin/x64/plugins/cyber_engine_tweaks",
    "bin/x64/plugins/cyber_engine_tweaks/mods",
    "red4ext",
    "red4ext/plugins",
    "engine",
    "engine/config",
    "engine/internals",
    "mods",
)


def _relative_parts(relative: str) -> tuple[str, ...]:
    text = str(relative or "").strip().replace("\\", "/").lstrip("/")
    if not text:
        return ()
    parts: list[str] = []
    for part in text.split("/"):
        if part in {"", "."}:
            continue
        parts.append(part)
    return tuple(parts)


def _safe_folder_name(name: str) -> str:
    cleaned = "".join(
        "_" if ch in '<>:"/\\|?*' or ord(ch) < 32 else ch for ch in str(name or "")
    ).strip(" .")
    if cleaned in {"", ".", ".."}:
        return ""
    return cleaned


def split_install_marker(relative: str) -> tuple[str, str] | None:
    """Return ``(kind, remainder)`` for an explicit install path.

    ``kind`` is ``mod_dir`` (canonical ``archive/pc/mod`` under the game root)
    or ``game`` (verified game root). ``mod_dir`` drops the ``archive/pc/mod``
    anchor so the caller can re-attach it under ``install_path``. ``game``
    keeps the game folder — ``r6`` / ``bin/x64`` / ``red4ext`` / ``engine`` /
    ``mods`` — in canonical lower case so a mixed-case package cannot create
    a second folder.

    Accepts ``/`` and ``\\`` and compares case-insensitively. Returns None
    when the relative path has no recognizable game structure — the caller
    then falls back to the configured mod directory.
    """
    parts = _relative_parts(relative)
    if len(parts) < 2:
        return None
    folded = tuple(part.casefold() for part in parts)
    best: tuple[int, int, str, int, tuple[str, ...]] | None = None
    for marker, kind, allowed_first, min_rest in _MARKERS:
        size = len(marker)
        # Leave at least ``min_rest`` parts unmatched (the filename included).
        for index in range(0, len(folded) - size):
            if folded[index : index + size] != marker:
                continue
            rest = parts[index + size :]
            if len(rest) < min_rest:
                continue
            # allowed_first constrains *child folders* under the marker
            # (e.g. red4ext/plugins/...). A single file sitting directly on the
            # marker — red4ext/RED4ext.dll — is valid game structure and must
            # not be rejected (else it falls through to mod_path/basename).
            if (
                allowed_first
                and len(rest) > 1
                and rest[0].casefold() not in allowed_first
            ):
                continue
            # Longest marker wins, then the earliest one.
            score = (size, -index)
            if best is None or score > (best[0], best[1]):
                best = (size, -index, kind, index + size, marker)
    if best is None:
        return None
    kind = best[2]
    tail = parts[best[3] :]
    if kind == _KIND_MOD_DIR:
        remainder_parts = tail
    else:
        remainder_parts = best[4] + tail
    remainder = "/".join(remainder_parts)
    if not remainder:
        return None
    if any(part in {"", ".", ".."} for part in remainder.split("/")):
        return None
    return kind, remainder


def resolve_cyberpunk_2077_game_root(install_path: str) -> Path | None:
    """Verified Cyberpunk 2077 root from the registered ``game.install_path``.

    Returns None when the configured install directory is empty, missing, or
    does not hold the game's own folder markers. Never walks up parents and
    never rewrites an unrelated path into a guessed install location.
    """
    raw = str(install_path or "").strip()
    if not raw:
        return None
    try:
        root = Path(raw).expanduser()
        if not root.is_dir():
            return None
        for marker in _GAME_ROOT_MARKERS:
            node = root
            for part in marker:
                node = node / part
            if node.is_dir():
                return root.resolve()
    except OSError:
        return None
    return None


def _context_is_cyberpunk_2077(ctx: DeployContext) -> bool:
    if str(getattr(ctx, "deploy_type", "") or "").strip() == (
        DEPLOY_TYPE_CYBERPUNK_2077
    ):
        return True
    from services.deploy_rules.game_capabilities import (
        CAPABILITY_CYBERPUNK_2077_LAYOUT,
        supports_game_capability,
    )

    return supports_game_capability(
        getattr(ctx, "app_id", 0), CAPABILITY_CYBERPUNK_2077_LAYOUT
    )


def cyberpunk_2077_game_root_for_context(ctx: DeployContext) -> Path | None:
    """Game root for an active Cyberpunk 2077 deploy context, else None."""
    if not _context_is_cyberpunk_2077(ctx):
        return None
    return resolve_cyberpunk_2077_game_root(
        str(getattr(ctx.config, "install_path", "") or "")
    )


def read_redmod_info(info_path: Path) -> dict | None:
    """Minimal REDmod ``info.json`` validation (dict + usable ``name``)."""
    try:
        raw = json.loads(Path(info_path).read_text(encoding="utf-8", errors="replace"))
    except (OSError, ValueError):
        return None
    if not isinstance(raw, dict):
        return None
    name = raw.get("name")
    if not isinstance(name, str) or not name.strip():
        return None
    version = raw.get("version", "")
    if version not in (None, "") and not isinstance(version, (str, int, float)):
        return None
    return raw


def is_redmod_folder(folder: Path) -> dict | None:
    """Validated REDmod metadata for *folder*, else None.

    Requires a parseable ``info.json`` **and** at least one REDmod content
    directory, so an arbitrary ``info.json`` is not treated as a REDmod.
    """
    info_path = Path(folder) / "info.json"
    if not info_path.is_file():
        return None
    meta = read_redmod_info(info_path)
    if meta is None:
        return None
    try:
        children = {child.name.casefold() for child in Path(folder).iterdir() if child.is_dir()}
    except OSError:
        return None
    if not children & _REDMOD_CONTENT_DIRS:
        return None
    return meta


def _iter_tree_files(root: Path) -> list[tuple[Path, Path]]:
    from services.deploy_fs import safe_iter_files
    from services.importers.archive import is_archive_path

    out: list[tuple[Path, Path]] = []
    if not root.is_dir():
        return out
    for path in safe_iter_files(root):
        if path.name.startswith("."):
            continue
        # Leftover packaging archives are extract units, never deploy payload.
        if is_archive_path(path.name):
            continue
        try:
            rel = path.resolve().relative_to(root.resolve())
        except (OSError, ValueError):
            continue
        if any(
            part in _IGNORE_DIR_NAMES or is_skipped_mod_path_part(part)
            for part in rel.parts
        ):
            continue
        if ".." in rel.parts:
            continue
        out.append((path, rel))
    return out


def _payload_files(ctx: DeployContext) -> list[tuple[Path, Path, Path]]:
    """Selected content as ``(absolute source, relative path, tree root)``."""
    overlays = [
        Path(root)
        for root in (getattr(ctx, "extract_overlay_roots", ()) or ())
        if root
    ]
    trees: list[Path] = []
    if overlays:
        trees.extend(overlays)
        managed = ctx.content_root()
        try:
            if managed.resolve() not in {path.resolve() for path in trees}:
                trees.append(managed)
        except OSError:
            trees.append(managed)
    else:
        trees.append(ctx.content_root())

    found: list[tuple[Path, Path, Path]] = []
    seen: set[Path] = set()
    managed_root = ctx.library_folder()
    for root in trees:
        try:
            is_managed = root.resolve() == managed_root.resolve()
        except OSError:
            is_managed = False
        for src, rel in _iter_tree_files(root):
            if is_managed and not is_rel_path_allowed(
                managed_root, src, ctx.allowed_rel_paths
            ):
                continue
            try:
                resolved = src.resolve()
            except OSError:
                resolved = src
            if resolved in seen:
                continue
            seen.add(resolved)
            found.append((resolved, rel, root))
    return found


def _redmod_units(
    files: list[tuple[Path, Path, Path]],
) -> list[tuple[tuple[str, ...], str]]:
    """Validated REDmod folders in the payload as ``(relative folder, name)``.

    The target folder name is the package folder name, or ``info.json:name``
    when the REDmod files sit at the root of the package (a wrapper folder or
    a per-archive extract stem must not become the REDmod name).
    """
    units: list[tuple[tuple[str, ...], str]] = []
    for src, rel, tree_root in files:
        parts = rel.parts
        if not parts or parts[-1].casefold() != "info.json":
            continue
        if not is_redmod_folder(src.parent):
            continue
        parent = parts[:-1]
        at_tree_root = False
        try:
            at_tree_root = src.parent.resolve() == Path(tree_root).resolve()
        except OSError:
            at_tree_root = not parent
        if parent and not at_tree_root:
            desired = parent[-1]
            if desired.casefold() == "mods":
                # ``mods/info.json`` is the container, not a REDmod folder.
                continue
        else:
            meta = read_redmod_info(src) or {}
            desired = str(meta.get("name") or "")
        name = _safe_folder_name(desired)
        if not name:
            continue
        if (parent, name) not in units:
            units.append((parent, name))
    return units


def _owning_redmod(
    units: list[tuple[tuple[str, ...], str]],
    parts: tuple[str, ...],
) -> tuple[tuple[str, ...], str] | None:
    """Deepest validated REDmod folder that contains *parts*."""
    best: tuple[tuple[str, ...], str] | None = None
    folded = tuple(part.casefold() for part in parts)
    for unit_parts, name in units:
        size = len(unit_parts)
        if size > len(folded):
            continue
        if folded[:size] != tuple(part.casefold() for part in unit_parts):
            continue
        if best is None or size > len(best[0]):
            best = (unit_parts, name)
    return best


def _entry(source: Path, target: Path) -> ManifestFileEntry:
    return ManifestFileEntry(
        source=str(source),
        target=str(Path(target)),
        type=_ENTRY_TYPE,
    )


def _dedupe_first_target(
    entries: list[ManifestFileEntry],
    *,
    dropped: list[str] | None = None,
) -> list[ManifestFileEntry]:
    """Keep the first (most explicit) entry per resolved target path."""
    out: list[ManifestFileEntry] = []
    seen: set[str] = set()
    for entry in entries:
        try:
            key = str(Path(entry.target).resolve()).casefold()
        except OSError:
            key = str(entry.target).casefold()
        if key in seen:
            if dropped is not None:
                dropped.append(entry.target)
            continue
        seen.add(key)
        out.append(entry)
    return out


def _prune_stops(mod_dir: Path | None, game_root: Path | None) -> list[Path]:
    raw: list[Path] = []
    if mod_dir is not None:
        raw.append(mod_dir)
    if game_root is not None:
        raw.extend(game_root / Path(rel) for rel in _EMPTY_PARENT_STOPS)
        raw.append(game_root)
    stops: list[Path] = []
    for path in raw:
        try:
            stops.append(path.resolve())
        except OSError:
            stops.append(path)
    return stops


def _deepest_stop(target: Path, stops: list[Path]) -> Path | None:
    best: Path | None = None
    for stop in stops:
        try:
            if not target.is_relative_to(stop):
                continue
        except (ValueError, OSError):
            continue
        if best is None or len(str(stop)) > len(str(best)):
            best = stop
    return best


class Cyberpunk2077Strategy(DeployStrategy):
    """Map Cyberpunk 2077 content onto the configured mod dir and game root."""

    deploy_type = DEPLOY_TYPE_CYBERPUNK_2077

    def plan(self, ctx: DeployContext) -> StrategyResult:
        mod_raw = str(ctx.config.mod_path or "").strip()
        if not mod_raw:
            return StrategyResult(
                success=False,
                error=_MISSING_MOD_PATH,
                deploy_type=self.deploy_type,
            )
        mod_dir = Path(mod_raw).expanduser()
        game_root = cyberpunk_2077_game_root_for_context(ctx)
        files = _payload_files(ctx)
        if not files:
            return StrategyResult(
                success=False,
                error=_NO_PAYLOAD,
                deploy_type=self.deploy_type,
            )

        units = _redmod_units(files)
        entries: list[ManifestFileEntry] = []
        game_targets: list[tuple[Path, str]] = []
        loose: list[tuple[Path, Path]] = []

        for src, rel, _tree_root in files:
            parts = rel.parts
            unit = _owning_redmod(units, parts) if units else None
            if unit is not None:
                unit_parts, name = unit
                tail = Path(*parts[len(unit_parts) :])
                game_targets.append((src, str(Path("mods") / name / tail)))
                continue
            marker = split_install_marker(rel.as_posix())
            if marker is None:
                # Loose ``.archive`` → <game root>/archive/pc/mod/<basename>.
                # Independent of mod_path. Other loose files stay on mod_path.
                if _is_loose_game_archive_name(rel.name):
                    game_targets.append(
                        (src, str(_ARCHIVE_PC_MOD / rel.name))
                    )
                else:
                    loose.append((src, rel))
                continue
            kind, remainder = marker
            if kind == _KIND_MOD_DIR:
                # Explicit archive/pc/mod trees always use the game root, not
                # the user-configured mod_path.
                game_targets.append(
                    (src, str(_ARCHIVE_PC_MOD / Path(remainder)))
                )
            else:
                game_targets.append((src, remainder))

        if game_targets and game_root is None:
            return StrategyResult(
                success=False,
                error=_UNRESOLVED_GAME_ROOT,
                deploy_type=self.deploy_type,
            )
        if game_targets:
            assert game_root is not None
            for src, relative in game_targets:
                entries.append(_entry(src, game_root / Path(relative)))

        # No recognizable structure and not a loose ``.archive``: configured
        # mod directory by basename.
        for src, rel in loose:
            entries.append(_entry(src, mod_dir / rel.name))

        dropped: list[str] = []
        files_out = _dedupe_first_target(entries, dropped=dropped)
        if dropped:
            logger.warning(
                "%s %s", _DROPPED_DUPLICATE, "、".join(dropped[:6])
            )
        if not files_out:
            return StrategyResult(
                success=False,
                error=_NO_PAYLOAD,
                deploy_type=self.deploy_type,
            )
        return StrategyResult(
            success=True,
            target=str(mod_dir),
            copied_files=len(files_out),
            deploy_type=self.deploy_type,
            files=files_out,
        )

    def deploy(self, ctx: DeployContext) -> StrategyResult:
        """Inert — Core Apply consumes ``plan()`` FilePlan entries."""
        return inert_strategy_deploy(self.deploy_type)

    def undeploy(
        self,
        ctx: DeployContext,
        manifest: DeployManifest | None,
    ) -> StrategyResult:
        if manifest is None or not manifest.files:
            return StrategyResult(success=True, deploy_type=self.deploy_type)

        mod_raw = str(ctx.config.mod_path or "").strip()
        mod_dir = Path(mod_raw).expanduser() if mod_raw else None
        stops = _prune_stops(mod_dir, cyberpunk_2077_game_root_for_context(ctx))

        errors: list[str] = []
        removed = 0
        for entry in manifest.files:
            target = Path(entry.target)
            try:
                if target.is_file() or (target.exists() and not target.is_dir()):
                    target.unlink()
                    removed += 1
            except OSError as exc:
                errors.append(f"{target}: {exc}")
                continue
            stop = _deepest_stop(target, stops)
            if stop is not None:
                remove_empty_parents(target, stop_at=stop)
        if errors:
            return StrategyResult(
                success=False,
                error="部分文件删除失败：" + "; ".join(errors[:3]),
                copied_files=removed,
                deploy_type=self.deploy_type,
            )
        return StrategyResult(
            success=True,
            copied_files=removed,
            deploy_type=self.deploy_type,
        )


__all__ = [
    "CYBERPUNK_2077_APP_ID",
    "DEPLOY_TYPE_CYBERPUNK_2077",
    "Cyberpunk2077Strategy",
    "cyberpunk_2077_game_root_for_context",
    "is_redmod_folder",
    "read_redmod_info",
    "resolve_cyberpunk_2077_game_root",
    "split_install_marker",
]
