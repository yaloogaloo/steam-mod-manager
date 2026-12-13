"""Launch the WPF + WebView2 host from a Python development entry.

Parent ``main.py`` must not acquire the writer lock or import Qt WebEngine.
The host starts one ``desktop.smm_runtime`` child that owns Bridge + lock.
"""
from __future__ import annotations

import logging
import os
import shutil
import subprocess
import sys
from pathlib import Path

logger = logging.getLogger(__name__)

REPO_ROOT = Path(__file__).resolve().parents[1]
HOST_PROJECT = REPO_ROOT / "desktop" / "webview2_host" / "SmmDesktop.csproj"
PUBLISHED_HOST_DIR = REPO_ROOT / "desktop" / "webview2_host" / "publish"
DEV_HOST_DIR = PUBLISHED_HOST_DIR
DEV_HOST_EXE = DEV_HOST_DIR / "SmmDesktop.exe"


def resolve_host_output_dir(explicit: str | Path | None = None) -> Path:
    """Prefer an explicit / env output dir so acceptance builds never overwrite a live EXE."""
    raw = explicit or os.environ.get("SMM_WEBVIEW2_HOST_DIR") or ""
    if str(raw).strip():
        return Path(str(raw).strip()).expanduser().resolve()
    return DEV_HOST_DIR


def _host_sources() -> list[Path]:
    host_dir = HOST_PROJECT.parent
    return [
        HOST_PROJECT,
        host_dir / "InstallPaths.cs",
        host_dir / "MainWindow.xaml.cs",
        host_dir / "HostOptions.cs",
        host_dir / "PageAssembler.cs",
        host_dir / "PipeHost.cs",
        host_dir / "NativeDialogs.cs",
    ]


def _host_out_of_date(exe: Path) -> bool:
    if not exe.is_file():
        return True
    host_mtime = exe.stat().st_mtime
    return any(src.is_file() and src.stat().st_mtime > host_mtime for src in _host_sources())


def resolve_dotnet() -> str:
    """Prefer the repo-local SDK (reliable under agent/pytest), then PATH."""
    local = REPO_ROOT / "_tmp" / "tools" / "dotnet10" / "dotnet.exe"
    if local.is_file() and (local.parent / "sdk").is_dir():
        return str(local)
    found = shutil.which("dotnet")
    if found:
        return found
    raise RuntimeError(
        "dotnet SDK not found (_tmp/tools/dotnet10 or PATH); cannot build WebView2 host"
    )


def ensure_host_executable(
    *,
    rebuild: bool = False,
    output_dir: str | Path | None = None,
) -> Path:
    """Build SmmDesktop.exe into ``_tmp`` when missing or host sources changed.

    Packaged candidate EXEs are not reused for ``python main.py --host webview2``
    so ``--repo`` preference and other host fixes always apply.

    Set ``SMM_WEBVIEW2_HOST_DIR`` (or ``output_dir``) to build into a parallel
    folder when the default ``webview2_dev/host`` EXE is locked by a live window.
    """
    host_dir = resolve_host_output_dir(output_dir)
    host_exe = host_dir / "SmmDesktop.exe"
    if not rebuild and not _host_out_of_date(host_exe):
        return host_exe

    host_dir.mkdir(parents=True, exist_ok=True)
    dotnet = resolve_dotnet()
    if not HOST_PROJECT.is_file():
        raise RuntimeError(f"missing host project: {HOST_PROJECT}")
    logger.info("building WebView2 host -> %s", host_dir)
    env = os.environ.copy()
    dotnet_root = str(Path(dotnet).resolve().parent)
    if (Path(dotnet_root) / "sdk").is_dir():
        env["DOTNET_ROOT"] = dotnet_root
        env["DOTNET_MULTILEVEL_LOOKUP"] = "0"
        env["PATH"] = dotnet_root + os.pathsep + env.get("PATH", "")
    completed = subprocess.run(
        [
            dotnet,
            "publish",
            str(HOST_PROJECT),
            "-c",
            "Release",
            "-r",
            "win-x64",
            "--self-contained",
            "true",
            "-o",
            str(host_dir),
            "--verbosity",
            "minimal",
        ],
        cwd=str(REPO_ROOT),
        env=env,
        check=False,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
    )
    if completed.returncode != 0 or not host_exe.is_file():
        raise RuntimeError(
            "dotnet publish failed for SmmDesktop:\n"
            + (completed.stdout or "")
            + (completed.stderr or "")
        )
    return host_exe


def build_host_argv(
    *,
    python_exe: str | Path,
    repo_root: Path = REPO_ROOT,
    isolated_root: str | Path | None = None,
    writable: bool = False,
    allow_production: bool = False,
    read_only: bool = False,
    evidence: str | Path | None = None,
    user_data: str | Path | None = None,
    extra: list[str] | None = None,
) -> list[str]:
    """CLI args for SmmDesktop.exe. Does not include the executable path."""
    python_exe = str(Path(python_exe).resolve())
    argv = [
        "--repo",
        str(Path(repo_root).resolve()),
        "--python",
        python_exe,
    ]
    if isolated_root:
        argv.extend(["--isolated-root", str(Path(isolated_root).resolve())])
        if writable:
            argv.append("--writable")
    elif allow_production and not read_only:
        # Daily python main.py admits production writes here. Packaged candidate
        # Start Menu never calls this module, so it stays read-only by default.
        argv.append("--allow-production")
    # else read-only / no flag: host adds --read-only for production preview
    if evidence:
        argv.extend(["--evidence", str(Path(evidence).resolve())])
    if user_data:
        argv.extend(["--user-data", str(Path(user_data).resolve())])
    if extra:
        argv.extend(extra)
    return argv


def launch_webview2_host(
    *,
    isolated_root: str | Path | None = None,
    writable: bool = False,
    allow_production: bool = False,
    read_only: bool = False,
    evidence: str | Path | None = None,
    user_data: str | Path | None = None,
    extra: list[str] | None = None,
    rebuild_host: bool = False,
    python_daily_entry: bool = False,
) -> int:
    """Start WPF host and wait until it exits. Returns the host process exit code."""
    if isolated_root and allow_production:
        raise ValueError("--isolated-root and --allow-production cannot be combined")
    if writable and not isolated_root:
        raise ValueError("--writable requires --isolated-root")
    if read_only and allow_production:
        raise ValueError("--read-only and --allow-production cannot be combined")

    host = ensure_host_executable(rebuild=rebuild_host)
    argv = build_host_argv(
        python_exe=sys.executable,
        repo_root=REPO_ROOT,
        isolated_root=isolated_root,
        writable=writable,
        allow_production=allow_production,
        read_only=read_only,
        evidence=evidence,
        user_data=user_data,
        extra=extra,
    )
    env = os.environ.copy()
    # Keep a custom host-output override for child rebuilds / diagnostics.
    host_dir = str(host.parent.resolve())
    env["SMM_WEBVIEW2_HOST_DIR"] = host_dir
    env["SMM_PYTHON"] = str(Path(sys.executable).resolve())
    env.pop("SMM_ALLOW_PRODUCTION_BACKEND", None)
    # Parent is only a launcher — never a second Bridge / writer.
    env.pop("PYTEST_CURRENT_TEST", None)
    if python_daily_entry:
        # Marks the runtime child as the python main.py daily context. Does not
        # bypass require_production_admission; packaged candidate never sets this.
        env["SMM_PYTHON_DAILY_ENTRY"] = "1"
    else:
        env.pop("SMM_PYTHON_DAILY_ENTRY", None)
    try:
        dotnet = resolve_dotnet()
        dotnet_root = str(Path(dotnet).resolve().parent)
        if (Path(dotnet_root) / "sdk").is_dir() or (Path(dotnet_root) / "shared").is_dir():
            env["DOTNET_ROOT"] = dotnet_root
            env["DOTNET_MULTILEVEL_LOOKUP"] = "0"
            env["PATH"] = dotnet_root + os.pathsep + env.get("PATH", "")
    except RuntimeError:
        pass

    logger.info("starting WebView2 host %s %s", host, " ".join(argv))
    completed = subprocess.run(
        [str(host), *argv],
        cwd=str(REPO_ROOT),
        env=env,
        check=False,
    )
    return int(completed.returncode)
