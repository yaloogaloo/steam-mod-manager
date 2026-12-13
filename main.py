"""
Steam Workshop Mod Manager — application entry point.

Default: launch the WPF + WebView2 desktop host (``python main.py``).
Qt WebEngine remains available via ``--host qt``.
CLI subcommands (scan / fetch / sync) remain available for scripting.
"""

from __future__ import annotations

import argparse
import logging
import sys


def _configure_logging(verbose: bool = False, *, crash_hooks: bool = True) -> None:
    level = logging.DEBUG if verbose else logging.INFO
    logging.basicConfig(
        level=level,
        format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
        datefmt="%H:%M:%S",
    )
    if not crash_hooks:
        import faulthandler
        faulthandler.enable(all_threads=True)
        return
    from services.crash_trace import install_crash_hooks

    install_crash_hooks()
    from services.runtime_identity import log_archive_runtime_identity

    log_archive_runtime_identity(logging.getLogger(__name__), prefix="[RUNTIME]")


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="steam-mod-manager",
        description="Backup, organize, and visualize downloaded Steam Workshop mods.",
    )
    parser.add_argument(
        "-v",
        "--verbose",
        action="store_true",
        help="Enable debug logging",
    )

    parser.add_argument('--read-only', action='store_true', help='Open the desktop UI with native read-only data access')
    parser.add_argument('--validation-root', help='Run the Qt WebEngine release candidate against an existing isolated resource root')
    parser.add_argument(
        '--host',
        choices=('qt', 'webview2'),
        default='webview2',
        help='GUI host: webview2 (default WPF) or qt (temporary WebEngine rollback)',
    )
    parser.add_argument(
        '--isolated-root',
        help='WebView2/Qt isolation root under _tmp (required with --writable for safe writes)',
    )
    parser.add_argument(
        '--writable',
        action='store_true',
        help='With --host webview2 --isolated-root, open the isolated database for writes',
    )
    parser.add_argument(
        '--allow-production',
        action='store_true',
        help='Explicit production-write flag for WebView2 (optional; bare python main.py already admits daily production writes)',
    )
    parser.add_argument(
        '--evidence',
        help='Optional evidence directory for WebView2 host logs / probes',
    )
    parser.add_argument(
        '--user-data',
        help='WebView2 user-data directory (development / probe isolation)',
    )
    parser.add_argument(
        '--probe',
        action='store_true',
        help='WebView2 automated probe mode (development / tests only)',
    )
    parser.add_argument(
        '--scenario',
        help='WebView2 probe scenario name (development / tests only)',
    )
    parser.add_argument(
        '--host-stub',
        help='WebView2 native-dialog stub file (development / tests only)',
    )
    parser.add_argument(
        '--client-width',
        type=float,
        help='WebView2 CSS viewport width for probe visual acceptance (development / tests only)',
    )
    parser.add_argument(
        '--client-height',
        type=float,
        help='WebView2 CSS viewport height for probe visual acceptance (development / tests only)',
    )
    sub = parser.add_subparsers(dest="command")

    scan_cmd = sub.add_parser("scan", help="Scan a Steam workshop directory for Mod IDs")
    scan_cmd.add_argument("workshop_dir", help="Path to Steam workshop content directory")
    scan_cmd.add_argument(
        "--flat",
        action="store_true",
        help="Only scan the given directory (do not recurse into appid folders)",
    )

    fetch_cmd = sub.add_parser("fetch", help="Fetch Steam metadata for one or more Mod IDs")
    fetch_cmd.add_argument("ids", nargs="+", help="Published file ID(s)")

    sync_cmd = sub.add_parser(
        "sync",
        help="Scan, rename-copy, download covers, and archive offline pages",
    )
    sync_cmd.add_argument("workshop_dir", help="Steam workshop content directory")
    sync_cmd.add_argument("target_dir", help="Managed library (destination) directory")
    sync_cmd.add_argument(
        "--no-skip-existing",
        action="store_true",
        help="Do not skip mods already present in the target library",
    )
    sync_cmd.add_argument(
        "--no-archive",
        action="store_true",
        help="Skip offline Workshop page archiving",
    )
    sync_cmd.add_argument(
        "--no-covers",
        action="store_true",
        help="Skip downloading preview covers",
    )
    sync_cmd.add_argument(
        "--overwrite",
        action="store_true",
        help="Overwrite existing managed folders / archived pages",
    )
    sync_cmd.add_argument(
        "--flat",
        action="store_true",
        help="Only scan the given workshop directory (no appid recursion)",
    )

    backfill_cmd = sub.add_parser(
        "backfill",
        help="Generate missing .info/index.html fallback pages in a library",
    )
    backfill_cmd.add_argument(
        "target_dir",
        nargs="?",
        default=None,
        help="Managed library directory (default: <project>/mod)",
    )

    recovery_cmd = sub.add_parser("cloud-recovery", help="Open a separate empty library for Drive recovery")
    recovery_cmd.add_argument("root", help="New or previously initialized cloud recovery root under _tmp")
    recovery_cmd.add_argument("--host", choices=("qt", "webview2"), default="webview2")

    return parser


def cmd_scan(workshop_dir: str, *, recursive: bool) -> int:
    from core.scanner import WorkshopScanner

    scanner = WorkshopScanner(workshop_dir)
    mods = scanner.scan(recursive=recursive)
    print(f"Found {len(mods)} mod folder(s) under: {scanner.workshop_root}")
    for mod in mods:
        print(f"  {mod.published_file_id}  ->  {mod.path}")
    return 0


def cmd_fetch(ids: list[str]) -> int:
    from core.steam_api import SteamWorkshopClient

    with SteamWorkshopClient() as client:
        metas = client.get_details_batch(ids)

    for meta in metas:
        if meta.fetch_error:
            print(f"[{meta.published_file_id}] ERROR: {meta.fetch_error}")
            continue
        print(f"[{meta.published_file_id}] {meta.title}")
        print(f"  preview : {meta.preview_url or '(none)'}")
        print(f"  app_id  : {meta.app_id}")
        print(f"  size    : {meta.file_size} bytes")
        print(f"  url     : {meta.workshop_url}")
        if meta.tags:
            print(f"  tags    : {', '.join(meta.tags)}")
    return 0


def cmd_sync(args: argparse.Namespace) -> int:
    from services.sync import ModSyncService, SyncOptions

    options = SyncOptions(
        skip_existing=not args.no_skip_existing,
        archive_pages=not args.no_archive,
        download_covers=not args.no_covers,
        overwrite_files=args.overwrite,
        recursive_scan=not args.flat,
    )

    def on_progress(phase: str, current: int, total: int, message: str) -> None:
        total = max(total, 1)
        pct = int(current / total * 100)
        print(f"[{phase} {pct:3d}%] {message}")

    with ModSyncService(args.workshop_dir, args.target_dir) as service:
        result = service.sync(options, on_progress=on_progress)

    print()
    print(
        f"Done. success={len(result.success)} "
        f"skipped={len(result.skipped)} "
        f"failed={len(result.failed)}"
    )
    for meta, err in result.failed:
        mid = meta.published_file_id if meta else "?"
        print(f"  FAIL [{mid}] {err}")
    return 1 if result.failed and not result.success else 0


def cmd_backfill(target_dir: str | None) -> int:
    from core.paths import default_mod_library
    from services.archive import backfill_offline_pages

    root = target_dir or str(default_mod_library())
    created = backfill_offline_pages(root)
    print(f"Backfilled {created} offline page(s) under: {root}")
    return 0


def _notify_already_running() -> None:
    """Tell the user a GUI is already open — no DB, no MainWindow."""
    logging.getLogger(__name__).error("Steam Mod Manager 已经运行")
    import os

    if os.environ.get("SMM_TEST_DB", "").strip():
        return
    try:
        from PySide6.QtWidgets import QApplication, QMessageBox

        app = QApplication.instance()
        if app is None:
            app = QApplication([])
        QMessageBox.information(
            None,
            "Steam Mod Manager",
            "Steam Mod Manager 已经运行",
        )
    except Exception:  # noqa: BLE001
        pass


def launch_gui(*, next_frontend: bool = True, read_only: bool = False, validation_root: str | None = None) -> int:
    if validation_root:
        from frontend.web_application import run_validation
        return run_validation(validation_root)
    from services.app_instance import acquire_instance_lock

    if not acquire_instance_lock():
        _notify_already_running()
        return 1
    if next_frontend:
        from services.app_instance import release_instance_lock
        try:
            return _run_gui(next_frontend=True, read_only=read_only)
        finally:
            release_instance_lock()
    return _run_gui()


def launch_webview2_gui(
    *,
    isolated_root: str | None = None,
    writable: bool = False,
    allow_production: bool = False,
    read_only: bool = False,
    evidence: str | None = None,
    user_data: str | None = None,
    extra: list[str] | None = None,
) -> int:
    """Python daily WebView2 path. Parent does not take the writer lock.

    Bare ``python main.py`` (no isolated root, not read-only) admits production
    writes through the same ``require_production_admission`` path as Qt, without
    requiring the user to type ``--allow-production``. Packaged candidate Start
    Menu never uses this launcher.
    """
    from desktop.webview2_dev_launch import launch_webview2_host

    daily_production = not isolated_root and not read_only
    allow_qt_fallback = not isolated_root and not evidence and "--probe" not in (extra or [])
    try:
        rc = launch_webview2_host(
            isolated_root=isolated_root,
            writable=writable,
            allow_production=allow_production or daily_production,
            read_only=read_only,
            evidence=evidence,
            user_data=user_data,
            extra=extra,
            python_daily_entry=daily_production,
        )
    except RuntimeError as exc:
        if not allow_qt_fallback:
            raise
        logging.warning("WebView2 host unavailable (%s); falling back to Qt WebEngine host (--host qt).", exc)
        return launch_gui(next_frontend=True, read_only=read_only)
    if allow_qt_fallback and rc in (-2147450730, 0x80008096):
        logging.warning("WebView2 host exited with missing .NET Desktop Runtime (%s); falling back to Qt WebEngine host (--host qt).", rc)
        return launch_gui(next_frontend=True, read_only=read_only)
    return rc


def _run_gui(*, next_frontend: bool = True, read_only: bool = False) -> int:
    if next_frontend:
        # Production opt-in stays at the canonical application entry boundary.
        from frontend.admission import require_production_admission
        require_production_admission(read_only=read_only)
        from services.mutation_context import activate_production_context, reset_mutation_context
        from frontend.web_application import run
        token = None if read_only else activate_production_context()
        try:
            return run(read_only=read_only)
        finally:
            if token is not None:
                reset_mutation_context(token)

def main(argv: list[str] | None = None) -> int:
    argv = list(sys.argv[1:] if argv is None else argv)
    parser = build_parser()

    cli_commands = {"scan", "fetch", "sync", "backfill", "cloud-recovery"}
    if argv and argv[0] in cli_commands:
        args = parser.parse_args(argv)
        if args.command == "cloud-recovery":
            from services.cloud_backup.recovery import initialize_workspace

            _configure_logging(verbose=args.verbose, crash_hooks=False)
            try:
                root = initialize_workspace(args.root)
            except (OSError, ValueError, PermissionError) as exc:
                parser.error(str(exc))
            if args.host == "qt":
                return launch_gui(validation_root=str(root))
            return launch_webview2_gui(isolated_root=str(root), writable=True)
        _configure_logging(verbose=args.verbose)

        if args.command == "scan":
            return cmd_scan(args.workshop_dir, recursive=not args.flat)
        if args.command == "fetch":
            return cmd_fetch(args.ids)
        if args.command == "sync":
            return cmd_sync(args)
        if args.command == "backfill":
            return cmd_backfill(args.target_dir)

    if argv and argv[0] in {"-h", "--help"}:
        parser.print_help()
        print("\nWithout a subcommand, the WebView2 desktop host is launched.")
        print("Default (production writable): python main.py")
        print("Isolation: python main.py --isolated-root <dir> --writable")
        print("Qt rollback: python main.py --host qt")
        return 0

    verbose = "-v" in argv or "--verbose" in argv
    gui, _qt_arguments = parser.parse_known_args(argv)
    if gui.read_only or gui.validation_root or gui.isolated_root:
        sys.dont_write_bytecode = True
    _configure_logging(verbose=verbose, crash_hooks=not (gui.read_only or gui.validation_root or gui.isolated_root))
    if gui.read_only and gui.validation_root:
        parser.error('--read-only and --validation-root cannot be combined')
    if gui.host == "webview2":
        if gui.validation_root:
            parser.error("--validation-root is Qt WebEngine only; use --isolated-root with --host webview2")
        if gui.writable and not gui.isolated_root:
            parser.error("--writable requires --isolated-root")
        if gui.allow_production and gui.isolated_root:
            parser.error("--allow-production cannot be combined with --isolated-root")
        if gui.allow_production and gui.read_only:
            parser.error("--allow-production cannot be combined with --read-only")
        host_extra: list[str] = list(_qt_arguments)
        if gui.probe:
            host_extra.append("--probe")
        if gui.scenario:
            host_extra.extend(["--scenario", gui.scenario])
        if gui.host_stub:
            host_extra.extend(["--host-stub", gui.host_stub])
        if gui.client_width:
            host_extra.extend(["--client-width", str(gui.client_width)])
        if gui.client_height:
            host_extra.extend(["--client-height", str(gui.client_height)])
        # Do not import Qt WebEngine or acquire the writer lock in this parent process.
        return launch_webview2_gui(
            isolated_root=gui.isolated_root,
            writable=gui.writable,
            allow_production=gui.allow_production,
            read_only=gui.read_only,
            evidence=gui.evidence,
            user_data=gui.user_data,
            extra=host_extra,
        )
    if gui.isolated_root or gui.writable or gui.allow_production or gui.evidence:
        parser.error("--isolated-root/--writable/--allow-production/--evidence require --host webview2")
    return launch_gui(next_frontend=True, read_only=gui.read_only,
                      validation_root=gui.validation_root)


if __name__ == "__main__":
    sys.exit(main())
