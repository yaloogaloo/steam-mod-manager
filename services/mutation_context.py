"""Explicit boundary for production Mod mutations.

Test and diagnostic code may call the real cover, metadata, backup, deploy,
and order-projection services. Those services write only when a context is
active:

* ``test`` — every target path must sit under an explicit temporary root, and
  must not resolve into production ``config/`` / ``data/`` / ``mod/``
* ``production`` — activated only by the application entry point

No context means refuse. There is no fallback to the current library, the
first visible card, or a path-prefix guess such as ``E:\\mod``.

When test mode is active, ``core.paths`` helpers redirect durable project
paths (config / data / load_order / default library) under the first test
root so agent scripts cannot silently reuse production ``config/load_order``.
"""

from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path


class MutationBoundaryError(RuntimeError):
    """A mutation was attempted without an explicit, matching context."""


@dataclass(frozen=True)
class MutationContext:
    mode: str
    roots: tuple[Path, ...]


class _Token:
    """Previous context, so activate/reset works across Qt worker threads.

    ``contextvars`` do not cross ``QThread``. A process-wide value does:
    the application opts into production once, and a test process opts
    into a temporary root once.
    """

    def __init__(self, previous: MutationContext | None) -> None:
        self.previous = previous


_CURRENT: MutationContext | None = None

# In-process admission only — never an environment variable. Granted solely by
# ``frontend.admission.require_production_admission`` (application entry), so a
# bare ``python -c`` cannot call ``activate_production_context`` alone.
_PRODUCTION_ADMISSION = False

# services/mutation_context.py → parents[1] == project root
_PROJECT_ROOT = Path(__file__).resolve().parents[1]


def current_mutation_context() -> MutationContext | None:
    return _CURRENT


def test_isolate_root() -> Path | None:
    """First active test root, or ``None`` outside test mode."""
    ctx = _CURRENT
    if ctx is None or ctx.mode != "test" or not ctx.roots:
        return None
    return ctx.roots[0]


def production_protected_paths() -> tuple[Path, ...]:
    """Resolved production trees that test mode must never write."""
    root = _PROJECT_ROOT.resolve()
    return (
        (root / "config").resolve(),
        (root / "data").resolve(),
        (root / "mod").resolve(),
    )


def describe_writable_targets() -> dict[str, str]:
    """Diagnostic map of active mutation mode and path redirects."""
    ctx = _CURRENT
    iso = test_isolate_root()
    return {
        "mode": ctx.mode if ctx is not None else "none",
        "isolate_root": str(iso) if iso is not None else "",
        "roots": ",".join(str(r) for r in (ctx.roots if ctx else ())),
        "config_redirect": str(iso / "config") if iso is not None else "",
        "load_order_redirect": (
            str(iso / "config" / "load_order") if iso is not None else ""
        ),
        "data_redirect": str(iso / "data") if iso is not None else "",
    }


def activate_test_context(roots: list[Path | str]) -> _Token:
    """Allow mutations only under these temporary roots."""
    global _CURRENT
    resolved = tuple(_resolve_root(root) for root in roots)
    if not resolved:
        raise MutationBoundaryError(
            "test mutation context requires an explicit temporary root"
        )
    for root in resolved:
        _assert_root_not_production(root)
    token = _Token(_CURRENT)
    _CURRENT = MutationContext(mode="test", roots=resolved)
    return token


def grant_production_admission() -> None:
    """Mark that the application entry completed production admission.

    Called only from ``require_production_admission``. Not an environment flag.
    """
    if os.environ.get("PYTEST_CURRENT_TEST") or os.environ.get("SMM_TEST_DB"):
        raise MutationBoundaryError(
            "production admission cannot be granted from a test process"
        )
    global _PRODUCTION_ADMISSION
    _PRODUCTION_ADMISSION = True


def clear_production_admission() -> None:
    """Drop production admission (logout / context reset / probe cleanup)."""
    global _PRODUCTION_ADMISSION
    _PRODUCTION_ADMISSION = False


def activate_production_context() -> _Token:
    """Allow production mutations. Call this only from the application entry.

    Requires a prior ``require_production_admission`` → ``grant_production_admission``
    in this process. A pytest process cannot opt in (``SMM_TEST_DB`` /
    ``PYTEST_CURRENT_TEST``). A bare script cannot activate production by
    calling this function alone.
    """
    if os.environ.get("PYTEST_CURRENT_TEST") or os.environ.get("SMM_TEST_DB"):
        raise MutationBoundaryError(
            "production context cannot be activated from a test process"
        )
    if not _PRODUCTION_ADMISSION:
        raise MutationBoundaryError(
            "production context refused: require_production_admission was not granted"
        )
    global _CURRENT
    token = _Token(_CURRENT)
    _CURRENT = MutationContext(mode="production", roots=())
    return token


def reset_mutation_context(token: _Token) -> None:
    global _CURRENT
    previous = token.previous
    _CURRENT = previous
    if previous is None or previous.mode != "production":
        clear_production_admission()


def suspend_mutation_context() -> _Token:
    """Clear the context. Tests use this to prove the default is refuse."""
    global _CURRENT
    token = _Token(_CURRENT)
    _CURRENT = None
    clear_production_admission()
    return token


def assert_mutation_allowed(*paths: Path | str | None) -> MutationContext:
    """Refuse the write unless the active context explicitly allows it.

    Production mode is itself the permission (the process opted in).
    Test mode refuses when any target is missing, outside its roots, or
    resolves into a production protected tree.
    """
    ctx = _CURRENT
    if ctx is None:
        raise MutationBoundaryError(
            "mutation refused: no explicit test or production context"
        )
    if ctx.mode == "production":
        return ctx
    if ctx.mode != "test":
        raise MutationBoundaryError(f"mutation refused: unknown context mode {ctx.mode}")
    cleaned = [Path(path) for path in paths if path]
    if not cleaned:
        raise MutationBoundaryError(
            "mutation refused: test context has no explicit target path"
        )
    for path in cleaned:
        kind = _target_kind(path)
        if _is_production_protected(path):
            raise MutationBoundaryError(
                f"mutation refused: test mode cannot write production "
                f"target_type={kind} path={_diagnostic_path(path)}"
            )
        if not any(_is_under(path, root) for root in ctx.roots):
            raise MutationBoundaryError(
                f"mutation refused: {kind} path {_diagnostic_path(path)} "
                f"is outside the temporary data root "
                f"(roots={','.join(str(r) for r in ctx.roots)})"
            )
    return ctx


def _assert_root_not_production(root: Path) -> None:
    proj = _PROJECT_ROOT.resolve()
    forbidden = {proj, *production_protected_paths()}
    if root in forbidden:
        raise MutationBoundaryError(
            f"test mutation root refused: {root} is a production path "
            f"(use a directory under _tmp/)"
        )


def _target_kind(path: Path) -> str:
    name = path.name.casefold()
    text = str(path).replace("\\", "/").casefold()
    if name == "wh3.json" or text.endswith("/load_order/wh3.json"):
        return "wh3_load_order"
    if name == "used_mods.txt":
        return "wh3_used_mods"
    if name.endswith(".json") and "load_order" in text:
        return "load_order_json"
    if name == "mod_manager.db" or name.startswith("mod_manager.db"):
        return "sqlite_db"
    if "manifest" in name:
        return "deploy_manifest"
    return "file"


def _diagnostic_path(path: Path) -> str:
    try:
        return str(path.expanduser().resolve())
    except OSError:
        return str(path.expanduser())


def _resolve_root(root: Path | str) -> Path:
    path = Path(root).expanduser()
    path.mkdir(parents=True, exist_ok=True)
    return path.resolve()


def _is_production_protected(path: Path) -> bool:
    try:
        resolved = path.expanduser().resolve()
    except OSError:
        resolved = path.expanduser().absolute()
    for protected in production_protected_paths():
        try:
            if resolved == protected or resolved.is_relative_to(protected):
                return True
        except (OSError, ValueError, AttributeError):
            continue
    return False


def _is_under(path: Path, root: Path) -> bool:
    """True when *path* resolves under *root*.

    Uses ``resolve()`` so a junction/reparse that escapes the temporary root
    cannot pass a lexical prefix check.
    """
    try:
        candidate = path.expanduser()
        if not candidate.is_absolute():
            candidate = Path.cwd() / candidate
        candidate.resolve().relative_to(root.resolve())
    except (OSError, ValueError):
        return False
    return True
