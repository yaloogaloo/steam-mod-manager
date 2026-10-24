"""Stellar Blade deploy: configured mod directory plus explicit install paths.

Strategy = path mapping only. Extraction, checkbox selection, copy, and
manifest writes stay on the existing ModDeployer pipeline.

Download origin is not an input. ``.pak`` / ``.utoc`` / ``.ucas`` are not
separate deploy types. The configured ``game.mod_path`` is the only default
directory. Special targets are relative to a verified game root
(``install_path`` or the standard suffix of ``mod_path``).
"""

from __future__ import annotations

import logging
from pathlib import Path

from services.deploy_rules.base import (
    DeployContext,
    DeployStrategy,
    StrategyResult,
    inert_strategy_deploy,
    is_rel_path_allowed,
)
from services.deploy_rules.generic import deploy_folder_name, deploy_wrapper_folder
from services.deploy_rules.manifest import (
    DeployManifest,
    ManifestFileEntry,
    load_manifest,
    remove_empty_parents,
)
from services.file_ops import INFO_DIR_NAME, LEGACY_INFO_DIR_NAME
from services.importers.local_scanner import is_skipped_mod_path_part

logger = logging.getLogger(__name__)

STELLAR_BLADE_APP_ID = 3489700
DEPLOY_TYPE_STELLAR_BLADE = "stellar_blade"

_MISSING_MOD_PATH = "请先配置游戏部署目录"
_UNRESOLVED_SPECIAL = (
    "剑星部署失败：无法从当前游戏安装目录可靠定位特殊目标"
    "（LogicMods / Win64 / UE4SS）。请确认游戏根目录下存在 SB 文件夹。"
    "未猜测部署位置。"
)
_AMBIGUOUS_PREFIX = (
    "剑星部署失败：以下文件没有可识别的安装路径，已停止部署，未写入游戏目录："
)

_IGNORE_DIR_NAMES = frozenset(
    {INFO_DIR_NAME, LEGACY_INFO_DIR_NAME, "历史版本", "__MACOSX"}
)
_DANGEROUS_SUFFIXES = frozenset({".dll", ".exe", ".asi", ".lua"})
_ENTRY_TYPE = "folder_copy"

# Longest marker wins. A match cannot consume the filename itself.
_MARKERS: tuple[tuple[tuple[str, ...], str], ...] = (
    (("sb", "binaries", "win64", "ue4ss", "mods"), "ue4ss"),
    (("binaries", "win64", "ue4ss", "mods"), "ue4ss"),
    (("ue4ss", "mods"), "ue4ss"),
    (("sb", "binaries", "win64"), "win64"),
    (("binaries", "win64"), "win64"),
    (("sb", "content", "paks", "~mods"), "mods"),
    (("content", "paks", "~mods"), "mods"),
    (("paks", "~mods"), "mods"),
    (("sb", "content", "paks", "logicmods"), "logic"),
    (("content", "paks", "logicmods"), "logic"),
    (("paks", "logicmods"), "logic"),
    (("customnanosuitsystem",), "cns"),
)

_MOD_PATH_SUFFIXES: tuple[tuple[str, ...], ...] = (
    ("sb", "content", "paks", "~mods"),
    ("sb", "content", "paks", "logicmods"),
    ("content", "paks", "~mods"),
    ("content", "paks", "logicmods"),
    ("paks", "~mods"),
    ("paks", "logicmods"),
)


def split_install_marker(relative: str) -> tuple[str, str] | None:
    """Return ``(kind, remainder)`` for an explicit install path.

    ``kind`` is ``mods`` / ``logic`` / ``win64`` / ``ue4ss`` / ``cns``.
    Remainder keeps the archive's relative structure after the marker.
    Accepts ``/`` and ``\\``. Returns None when the path has no marker.
    """
    parts = _relative_parts(relative)
    if len(parts) < 2:
        return None
    folded = tuple(part.casefold() for part in parts)
    best: tuple[int, int, str, int] | None = None
    for marker, kind in _MARKERS:
        length = len(marker)
        # Leave at least the filename unmatched.
        for index in range(0, len(folded) - length):
            if folded[index : index + length] != marker:
                continue
            # Longer marker, then the earliest one.
            score = (length, -index)
            if best is None or score > (best[0], best[1]):
                best = (length, -index, kind, index + length)
    if best is None:
        return None
    kind = best[2]
    remainder = "/".join(parts[best[3] :])
    if not remainder or remainder == ".." or "/../" in f"/{remainder}/":
        return None
    if any(part in {"", ".", ".."} for part in remainder.split("/")):
        return None
    return kind, remainder


def resolve_stellar_blade_game_root(
    install_path: str,
    mod_path: str,
) -> Path | None:
    """Verified game root (the directory that contains ``SB``).

    Prefers ``install_path`` when it is a Stellar Blade root. Otherwise derives
    the root from a standard ``mod_path`` suffix. Two disagreeing roots are
    not guessed.
    """
    from_install = _root_from_install(install_path)
    from_mods = _root_from_mod_path(mod_path)
    if from_install is not None and from_mods is not None:
        if from_install != from_mods:
            return None
        return from_install
    if from_install is not None:
        return from_install
    return from_mods


def stellar_blade_game_root_for_context(ctx: DeployContext) -> Path | None:
    """Game root for an active Stellar Blade deploy context, else None."""
    if not _context_is_stellar_blade(ctx):
        return None
    config = ctx.config
    return resolve_stellar_blade_game_root(
        str(getattr(config, "install_path", "") or ""),
        str(getattr(config, "mod_path", "") or ""),
    )


def stellar_blade_prune_stops(ctx: DeployContext) -> list[Path]:
    """Game directories empty-parent pruning must not delete."""
    root = stellar_blade_game_root_for_context(ctx)
    if root is None:
        return []
    return [
        root / "SB",
        root / "SB" / "Content" / "Paks",
        root / "SB" / "Binaries" / "Win64",
    ]


def _context_is_stellar_blade(ctx: DeployContext) -> bool:
    if str(getattr(ctx, "deploy_type", "") or "").strip() == DEPLOY_TYPE_STELLAR_BLADE:
        return True
    from services.deploy_rules.game_capabilities import (
        CAPABILITY_STELLAR_BLADE_LAYOUT,
        supports_game_capability,
    )

    return supports_game_capability(
        getattr(ctx, "app_id", 0), CAPABILITY_STELLAR_BLADE_LAYOUT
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


def _accept_game_root(root: Path) -> Path | None:
    """Return the directory that contains ``SB``, when that folder exists."""
    try:
        name = root.name.casefold()
        if name == "content" and root.parent.name.casefold() == "sb":
            root = root.parent.parent
        elif name == "sb":
            if not (root / "Content").is_dir() and not (root / "Binaries").is_dir():
                return None
            parent = root.parent
            if parent == root:
                return None
            root = parent
        if root.name.casefold() == "sb":
            return None
        if (root / "SB").is_dir():
            return root.resolve()
    except OSError:
        return None
    return None


def _strip_suffix(path: Path, suffix: tuple[str, ...]) -> Path | None:
    parts = [part.casefold() for part in path.parts]
    if len(parts) <= len(suffix) or parts[-len(suffix) :] != list(suffix):
        return None
    node = path
    for _ in suffix:
        node = node.parent
    if node == path or not node.parts:
        return None
    return node


def _root_from_install(install_path: str) -> Path | None:
    raw = str(install_path or "").strip()
    if not raw:
        return None
    return _accept_game_root(Path(raw).expanduser())


def _root_from_mod_path(mod_path: str) -> Path | None:
    raw = str(mod_path or "").strip()
    if not raw:
        return None
    path = Path(raw).expanduser()
    for suffix in _MOD_PATH_SUFFIXES:
        node = _strip_suffix(path, suffix)
        if node is None:
            continue
        accepted = _accept_game_root(node)
        if accepted is not None:
            return accepted
    return None


def _safe_folder_name(name: str) -> str:
    cleaned = "".join(
        "_" if ch in '<>:"/\\|?*' or ord(ch) < 32 else ch for ch in str(name or "")
    ).strip(" .")
    if cleaned in {"", ".", ".."}:
        return ""
    return cleaned


def _archive_stems(ctx: DeployContext) -> list[str]:
    folder = ctx.library_folder()
    try:
        from services.deploy import collect_deploy_archives

        token = ctx.mod_pk or ctx.internal_id
        if token:
            found = collect_deploy_archives(token, folder)
            stems = [_safe_folder_name(path.stem) for path in found]
            stems = [stem for stem in stems if stem]
            if stems:
                return stems
    except Exception:  # noqa: BLE001
        logger.debug("stellar blade archive stem lookup failed", exc_info=True)
    stems: list[str] = []
    if not folder.is_dir():
        return stems
    from services.importers.archive import is_archive_path

    try:
        children = sorted(folder.iterdir(), key=lambda item: item.name.lower())
    except OSError:
        return stems
    for path in children:
        if path.is_file() and is_archive_path(path):
            stem = _safe_folder_name(path.stem)
            if stem:
                stems.append(stem)
    return stems


def _loose_wrapper_name(ctx: DeployContext) -> str | None:
    """Folder name for unmarked loose files. None when it cannot be formed."""
    library = _safe_folder_name(ctx.library_folder().name) or "Mod"
    try:
        library_wrapped = deploy_wrapper_folder(library, ctx.workspace_id)
    except ValueError:
        library_wrapped = ""
    content = ctx.content_root()
    overlays = tuple(getattr(ctx, "extract_overlay_roots", ()) or ())
    same_tree = False
    try:
        same_tree = content.resolve() == ctx.library_folder().resolve() and not overlays
    except OSError:
        same_tree = False
    if same_tree:
        return _safe_folder_name(library_wrapped) or None
    stems = _archive_stems(ctx)
    if len(stems) == 1:
        try:
            wrapped = deploy_wrapper_folder(stems[0], ctx.workspace_id)
        except ValueError:
            return None
        return _safe_folder_name(wrapped) or None
    return _safe_folder_name(library_wrapped) or None


def _iter_tree_files(root: Path) -> list[tuple[Path, Path]]:
    from services.deploy_fs import safe_iter_files
    from services.importers.archive import is_archive_path

    out: list[tuple[Path, Path]] = []
    if not root.is_dir():
        return out
    for path in safe_iter_files(root):
        if path.name.startswith("."):
            continue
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


def _foreign_folder(ctx: DeployContext, folder: Path) -> bool:
    """True when *folder* already holds files this Mod does not own."""
    from services.deploy_fs import safe_has_any_file

    try:
        if not folder.exists() or not safe_has_any_file(folder):
            return False
    except OSError:
        return False
    manifest = load_manifest(ctx.library_folder())
    if manifest is None:
        return True
    me = str(ctx.mod_pk or "").strip()
    claimed = str(manifest.mod_id or "").strip()
    if me and claimed and claimed != me:
        return True
    try:
        prefix = folder.resolve()
    except OSError:
        prefix = folder
    for entry in manifest.files:
        if not entry.target:
            continue
        try:
            Path(entry.target).resolve().relative_to(prefix)
        except (OSError, ValueError):
            continue
        return False
    return True


def _reserve_folder_name(
    ctx: DeployContext,
    mod_path: Path,
    desired: str,
    reserved: set[str],
) -> str | None:
    name = _safe_folder_name(desired)
    if not name:
        return None
    if name.casefold() not in reserved and not _foreign_folder(ctx, mod_path / name):
        reserved.add(name.casefold())
        return name
    workspace = str(ctx.workspace_id or "").strip()
    if not workspace:
        return None
    try:
        alt = _safe_folder_name(deploy_folder_name(workspace))
    except ValueError:
        alt = ""
    if not alt or alt.casefold() == name.casefold():
        alt = _safe_folder_name(f"{name}_{workspace}")
    candidate = alt
    index = 2
    while candidate.casefold() in reserved or _foreign_folder(
        ctx, mod_path / candidate
    ):
        candidate = _safe_folder_name(f"{alt}_{index}")
        index += 1
        if index > 50 or not candidate:
            return None
    reserved.add(candidate.casefold())
    return candidate


def _group_is_ambiguous(items: list[tuple[Path, Path]]) -> bool:
    """Lone dll/lua/exe groups have no safe install target."""
    if not items:
        return False
    safe = False
    dangerous = False
    for _src, rel in items:
        if rel.suffix.casefold() in _DANGEROUS_SUFFIXES:
            dangerous = True
        else:
            safe = True
    return dangerous and not safe


def _special_target(
    kind: str,
    remainder: str,
    *,
    mod_path: Path,
    game_root: Path | None,
) -> Path | None:
    rel = Path(remainder)
    if kind == "mods":
        return mod_path / rel
    if kind == "cns":
        return mod_path / "CustomNanosuitSystem" / rel
    if game_root is None:
        return None
    if kind == "logic":
        return game_root / "SB" / "Content" / "Paks" / "LogicMods" / rel
    if kind == "win64":
        return game_root / "SB" / "Binaries" / "Win64" / rel
    if kind == "ue4ss":
        return game_root / "SB" / "Binaries" / "Win64" / "ue4ss" / "Mods" / rel
    return None


class StellarBladeStrategy(DeployStrategy):
    """Map Stellar Blade content onto the configured mod directory and game root."""

    deploy_type = DEPLOY_TYPE_STELLAR_BLADE

    def plan(self, ctx: DeployContext) -> StrategyResult:
        mod_raw = str(ctx.config.mod_path or "").strip()
        if not mod_raw:
            return StrategyResult(
                success=False,
                error=_MISSING_MOD_PATH,
                deploy_type=self.deploy_type,
            )
        mod_path = Path(mod_raw).expanduser()
        game_root = resolve_stellar_blade_game_root(
            str(ctx.config.install_path or ""),
            mod_raw,
        )
        loose_name = _loose_wrapper_name(ctx)
        files = _payload_files(ctx)
        if not files:
            return StrategyResult(
                success=False,
                error="没有可部署的文件",
                deploy_type=self.deploy_type,
            )

        specials: list[tuple[Path, str, str]] = []
        ordinary: list[tuple[Path, Path]] = []
        unresolved: list[str] = []
        for src, rel in files:
            marker = split_install_marker(rel.as_posix())
            if marker is None:
                ordinary.append((src, rel))
                continue
            kind, remainder = marker
            target = _special_target(
                kind, remainder, mod_path=mod_path, game_root=game_root
            )
            if target is None:
                unresolved.append(rel.as_posix())
                continue
            specials.append((src, kind, str(target)))

        if unresolved:
            return StrategyResult(
                success=False,
                error=_UNRESOLVED_SPECIAL,
                deploy_type=self.deploy_type,
            )

        ordinary_entries, ordinary_error = _map_ordinary(
            ctx, mod_path, ordinary, loose_name
        )
        if ordinary_error:
            return StrategyResult(
                success=False,
                error=ordinary_error,
                deploy_type=self.deploy_type,
            )

        entries: list[ManifestFileEntry] = []
        for src, _kind, target in specials:
            entries.append(
                ManifestFileEntry(
                    source=str(src),
                    target=str(Path(target)),
                    type=_ENTRY_TYPE,
                )
            )
        entries.extend(ordinary_entries)
        deduped = _dedupe_last_target(entries)
        if not deduped:
            return StrategyResult(
                success=False,
                error="没有可部署的文件",
                deploy_type=self.deploy_type,
            )
        return StrategyResult(
            success=True,
            target=str(mod_path),
            copied_files=len(deduped),
            deploy_type=self.deploy_type,
            files=deduped,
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

        stop_roots: list[Path] = []
        mod_raw = str(ctx.config.mod_path or "").strip()
        if mod_raw:
            try:
                stop_roots.append(Path(mod_raw).expanduser().resolve())
            except OSError:
                pass
        for extra in stellar_blade_prune_stops(ctx):
            try:
                stop_roots.append(extra.resolve())
            except OSError:
                stop_roots.append(extra)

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
            try:
                resolved = target.resolve()
            except OSError:
                resolved = target
            for stop_at in stop_roots:
                try:
                    if resolved.is_relative_to(stop_at):
                        remove_empty_parents(target, stop_at=stop_at)
                        break
                except (OSError, ValueError):
                    continue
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


def _payload_files(ctx: DeployContext) -> list[tuple[Path, Path]]:
    """Selected content as ``(absolute source, relative path)``."""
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

    found: list[tuple[Path, Path]] = []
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
            found.append((resolved, rel))
    return found


def _map_ordinary(
    ctx: DeployContext,
    mod_path: Path,
    ordinary: list[tuple[Path, Path]],
    loose_name: str | None,
) -> tuple[list[ManifestFileEntry], str]:
    if not ordinary:
        return [], ""
    groups: dict[str, list[tuple[Path, Path]]] = {}
    for src, rel in ordinary:
        key = "" if len(rel.parts) == 1 else rel.parts[0]
        groups.setdefault(key, []).append((src, rel))

    ambiguous: list[str] = []
    for items in groups.values():
        if _group_is_ambiguous(items):
            ambiguous.extend(rel.as_posix() for _src, rel in items)
    if ambiguous:
        shown = "、".join(ambiguous[:6])
        return [], _AMBIGUOUS_PREFIX + shown

    reserved: set[str] = set()
    entries: list[ManifestFileEntry] = []
    for key, items in groups.items():
        if key == "":
            if not loose_name:
                return [], "剑星部署失败：无法为散装文件生成独立目录名"
            folder = _reserve_folder_name(ctx, mod_path, loose_name, reserved)
        else:
            try:
                desired = deploy_wrapper_folder(key, ctx.workspace_id)
            except ValueError:
                desired = ""
            folder = _reserve_folder_name(
                ctx, mod_path, _safe_folder_name(desired) or key, reserved
            )
        if not folder:
            return [], "剑星部署失败：部署目录与已有 Mod 冲突，且缺少 Workspace ID，无法区分"
        for src, rel in items:
            if key == "":
                dest = mod_path / folder / rel.name
            else:
                tail = Path(*rel.parts[1:]) if len(rel.parts) > 1 else Path(rel.name)
                dest = mod_path / folder / tail
            entries.append(
                ManifestFileEntry(
                    source=str(src),
                    target=str(dest),
                    type=_ENTRY_TYPE,
                )
            )
    return entries, ""


def _dedupe_last_target(entries: list[ManifestFileEntry]) -> list[ManifestFileEntry]:
    order: list[str] = []
    chosen: dict[str, ManifestFileEntry] = {}
    for entry in entries:
        try:
            key = str(Path(entry.target).resolve()).casefold()
        except OSError:
            key = str(entry.target).casefold()
        if key not in chosen:
            order.append(key)
        chosen[key] = entry
    return [chosen[key] for key in order]


__all__ = [
    "DEPLOY_TYPE_STELLAR_BLADE",
    "STELLAR_BLADE_APP_ID",
    "StellarBladeStrategy",
    "resolve_stellar_blade_game_root",
    "split_install_marker",
    "stellar_blade_game_root_for_context",
    "stellar_blade_prune_stops",
]
