"""Read-only WH3 Workshop member probe.

Separates diagnostic access from write authorization. Legitimate
Workshop→SMM-library Junctions are accepted for *existence / pack*
checks only. Callers must still use ``validate_write`` / existing
deploy gates for any mutation — this module never grants write.
"""

from __future__ import annotations

import os
import stat
from dataclasses import dataclass
from pathlib import Path

from services.deploy_rules.pak_mod_path import iter_suffix_payload_files
from services.steam_sync_junction import (
    is_junction,
    paths_equivalent,
    resolve_junction_target,
)
from services.wh3_activation import workshop_content_root

_REPARSE = 0x400


@dataclass(frozen=True)
class Wh3WorkshopProbeResult:
    ok: bool
    warning: str = ""
    code: str = ""
    pack_count: int = 0
    via_junction: bool = False
    real_root: str = ""


def _lexists(path: Path) -> bool:
    try:
        os.lstat(path)
        return True
    except OSError:
        return False


def _is_reparse(path: Path) -> bool:
    try:
        info = path.lstat()
    except OSError:
        return False
    if path.is_symlink() or stat.S_ISLNK(info.st_mode):
        return True
    return bool(getattr(info, "st_file_attributes", 0) & _REPARSE)


def _ancestor_reparse_outside_leaf(path: Path, leaf: Path) -> Path | None:
    """Return the first reparse ancestor of *path* that is not *leaf* itself."""
    for candidate in (path, *path.parents):
        if candidate == leaf:
            continue
        if _is_reparse(candidate):
            return candidate
        if candidate.parent == candidate:
            break
    return None


def _under_root(path: Path, root: Path) -> bool:
    try:
        resolved = path.resolve()
        base = root.resolve()
    except OSError:
        return False
    try:
        return resolved == base or resolved.is_relative_to(base)
    except (ValueError, OSError):
        return False


def _count_packs(folder: Path) -> int:
    try:
        if not folder.is_dir():
            return 0
        return len(list(iter_suffix_payload_files(folder, suffix=".pack")))
    except OSError:
        return 0


def _fail(code: str, warning: str, **fields: object) -> Wh3WorkshopProbeResult:
    return Wh3WorkshopProbeResult(
        ok=False,
        code=code,
        warning=warning,
        pack_count=int(fields.get("pack_count") or 0),
        via_junction=bool(fields.get("via_junction") or False),
        real_root=str(fields.get("real_root") or ""),
    )


def probe_wh3_workshop_member(
    *,
    workshop_path: str,
    workspace_id: str,
    managed_path: str,
    library_root: str | Path,
) -> Wh3WorkshopProbeResult:
    """Diagnose one deployed WH3 Workshop member for the order workbench.

    Does not call ``checked_resource_path`` on Junction leaves. Does not
    authorize writes. Keeps membership warnings informational only.
    """
    wid = str(workspace_id or "").strip()
    if not wid.isascii() or not wid.isdigit():
        return _fail("bad_workspace_id", "Workshop 身份无效：保留已部署成员，投影可能无法解析")

    content = workshop_content_root(workshop_path)
    if content is None:
        return _fail("no_workshop", "未配置 Workshop 目录：保留已部署成员，投影可能无法解析")

    try:
        content_ok = content.is_dir()
    except OSError:
        content_ok = False
    if not content_ok:
        return _fail("workshop_missing", "Workshop 目录不可访问：保留已部署成员，投影可能无法解析")

    # Content root and its ancestors must not be unexpected reparses.
    bad = _ancestor_reparse_outside_leaf(content, content)
    if bad is not None:
        return _fail(
            "workshop_root_reparse",
            f"Workshop 根路径包含未授权链接：保留已部署成员（{bad}）",
        )

    native = content / wid
    if not _lexists(native):
        return _fail("missing_dir", "Workshop 包缺失：保留已部署成员，投影可能无法解析")

    library = Path(library_root)
    managed = Path(str(managed_path or "").strip()) if str(managed_path or "").strip() else None
    via_junction = is_junction(native)

    if via_junction:
        target = resolve_junction_target(native)
        if target is None:
            return _fail(
                "broken_junction",
                "Workshop 链接失效：保留已部署成员，投影可能无法解析",
                via_junction=True,
            )
        # Broken / dangling target
        try:
            target_live = target.exists()
        except OSError:
            target_live = False
        if not target_live:
            return _fail(
                "broken_junction",
                "Workshop 链接目标不存在：保留已部署成员，投影可能无法解析",
                via_junction=True,
                real_root=str(target),
            )
        # Loop / self-referential: target resolves back onto the junction path
        try:
            if paths_equivalent(target.resolve(), native) or is_junction(target):
                # Target itself being a junction is treated as unsafe chain for diagnostics.
                return _fail(
                    "loop_junction",
                    "Workshop 链接存在循环或不安全链：保留已部署成员，投影可能无法解析",
                    via_junction=True,
                    real_root=str(target),
                )
        except OSError:
            return _fail(
                "broken_junction",
                "Workshop 链接目标不可解析：保留已部署成员，投影可能无法解析",
                via_junction=True,
                real_root=str(target),
            )
        if not _under_root(target, library):
            return _fail(
                "out_of_root",
                "Workshop 链接目标越出已授权资源库：保留已部署成员，投影可能无法解析",
                via_junction=True,
                real_root=str(target),
            )
        if managed is not None and managed.parts:
            if not paths_equivalent(target, managed) and not paths_equivalent(
                target.resolve(), managed.resolve()
            ):
                return _fail(
                    "target_mismatch",
                    "Workshop 链接目标与已登记资源路径不一致：保留已部署成员，投影可能无法解析",
                    via_junction=True,
                    real_root=str(target),
                )
        real_root = target
    else:
        # Ordinary directory under workshop content — still reject reparse ancestors.
        bad = _ancestor_reparse_outside_leaf(native, native)
        if bad is not None:
            return _fail(
                "path_reparse",
                f"Workshop 路径包含未授权链接：保留已部署成员（{bad}）",
            )
        if not _under_root(native, content) and not str(native).startswith(str(content)):
            # Lexical under content (no resolve through foreign links).
            try:
                native.absolute().relative_to(content.absolute())
            except (ValueError, OSError):
                return _fail(
                    "escape",
                    "Workshop 路径逃逸配置目录：保留已部署成员，投影可能无法解析",
                )
        try:
            if not native.is_dir():
                return _fail("missing_dir", "Workshop 包缺失：保留已部署成员，投影可能无法解析")
        except OSError:
            return _fail("missing_dir", "Workshop 包不可访问：保留已部署成员，投影可能无法解析")
        real_root = native

    packs = _count_packs(real_root)
    if packs <= 0:
        return _fail(
            "missing_pack",
            "Workshop 包缺失：保留已部署成员，投影可能无法解析",
            via_junction=via_junction,
            real_root=str(real_root),
            pack_count=0,
        )
    return Wh3WorkshopProbeResult(
        ok=True,
        code="ok",
        pack_count=packs,
        via_junction=via_junction,
        real_root=str(real_root),
    )


_DEPLOY_SOURCE_REASONS = {
    "bad_workspace_id": "WH3 Workshop 身份无效",
    "no_workshop": "WH3 缺少有效 Workshop 目录",
    "workshop_missing": "Workshop 目录不可访问",
    "workshop_root_reparse": "Workshop 根路径包含未授权链接",
    "missing_dir": "Workshop 包缺失",
    "broken_junction": "Workshop 链接失效或目标不存在",
    "loop_junction": "Workshop 链接存在循环或不安全链",
    "out_of_root": "Workshop 链接目标越出已授权资源库",
    "target_mismatch": "Workshop 链接目标与已登记资源路径不一致",
    "path_reparse": "Workshop 路径包含未授权链接",
    "escape": "Workshop 路径逃逸配置目录",
    "missing_pack": "该 Mod 缺少原生 Workshop .pack；压缩包部署需单独校验解包目标",
}


def deploy_source_reason(result: Wh3WorkshopProbeResult) -> str:
    """User-facing deploy refusal text (not order-workbench diagnostics)."""
    if result.ok:
        return ""
    return _DEPLOY_SOURCE_REASONS.get(result.code) or (
        result.warning or "WH3 Workshop 来源不可用"
    )


def admit_wh3_workshop_source(
    *,
    workshop_path: str,
    workspace_id: str,
    managed_path: str,
    library_root: str | Path,
    require_payload: bool = True,
) -> Wh3WorkshopProbeResult:
    """Authorize a WH3 Workshop member for *source read* during deploy gates.

    Reuses :func:`probe_wh3_workshop_member`. Legitimate library-backed
    Junctions are admitted for reading packs. This never grants write and
    never replaces ``checked_resource_path`` / ``validate_write``.

    When ``require_payload`` is true (deploy / redeploy), a failed probe
    raises ``PermissionError`` with a deploy-facing reason. Soft gates and
    undeploy pass ``require_payload=False`` so a Junction leaf is not forced
    through write-oriented reparse rejection.
    """
    result = probe_wh3_workshop_member(
        workshop_path=workshop_path,
        workspace_id=workspace_id,
        managed_path=managed_path,
        library_root=library_root,
    )
    if require_payload and not result.ok:
        raise PermissionError(deploy_source_reason(result))
    return result
