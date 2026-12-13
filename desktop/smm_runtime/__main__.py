"""python -m desktop.smm_runtime --pipe NAME --isolated-root PATH"""
from __future__ import annotations

import argparse
import json
import logging
import os
import sys
from pathlib import Path


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="SMM Python backend for WebView2")
    parser.add_argument("--pipe", required=True)
    parser.add_argument("--isolated-root")
    parser.add_argument("--read-only", action="store_true")
    parser.add_argument("--writable", action="store_true")
    parser.add_argument("--allow-production", action="store_true")
    parser.add_argument("--log-file")
    args = parser.parse_args(argv)
    handlers: list[logging.Handler] = [logging.StreamHandler(sys.stderr)]
    if args.log_file:
        Path(args.log_file).parent.mkdir(parents=True, exist_ok=True)
        handlers.append(logging.FileHandler(args.log_file, encoding="utf-8"))
    logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(name)s: %(message)s", handlers=handlers)
    os.environ.setdefault("QT_QPA_PLATFORM", "windows")
    from PySide6.QtCore import QTimer, Qt
    from PySide6.QtWidgets import QApplication
    from frontend import host_ops
    from frontend.library_adapter import LibraryAdapter
    from frontend.web_bridge import LibraryBridge
    from desktop.smm_runtime.pipe_session import IpcHostOps, PipeSession
    from desktop.smm_runtime.protocol import event, response
    from core.db_manager import DatabaseManager

    if "PySide6.QtWebEngineWidgets" in sys.modules or "frontend.web_window" in sys.modules:
        raise RuntimeError("独立后端不得初始化 QWebEngine 或 WebLibraryWindow")
    # --allow-production: explicit / packaged opt-in.
    # SMM_PYTHON_DAILY_ENTRY: set only by desktop.webview2_dev_launch for bare
    # python main.py (never by candidate Start Menu). Still runs
    # require_production_admission + writer lock below — not a bypass.
    allow_production = (
        args.allow_production
        or os.environ.get("SMM_ALLOW_PRODUCTION_BACKEND") == "1"
        or os.environ.get("SMM_PYTHON_DAILY_ENTRY") == "1"
    )
    if not args.isolated_root and not allow_production and not args.read_only:
        logging.error(
            "SMM_RUNTIME refuse: isolated-root or production daily entry required; "
            "packaged candidate without --allow-production stays read-only"
        )
        return 2

    app = QApplication.instance() or QApplication(["smm-backend"])
    app.setQuitOnLastWindowClosed(False)
    app.setOrganizationName("SteamModManager")
    app.setApplicationName("WorkshopLibrary")

    from desktop.smm_runtime.winpipe import connect_client
    try:
        handle = connect_client(args.pipe)
    except OSError as exc:
        logging.error("SMM_RUNTIME pipe-open-failed pid=%d pipe=%s win_error=%s",
                      os.getpid(), args.pipe, getattr(exc, "winerror", None) or exc.errno)
        return 1

    db = None
    resources = None
    token = None
    writer_locked = False
    if args.isolated_root:
        from services.business_resources import BusinessResources, checked_resource_path, checked_sandbox_root
        from services.mutation_context import activate_test_context

        root = checked_sandbox_root(args.isolated_root)
        database = checked_resource_path(root, root / "data" / "mod_manager.db")
        if args.writable:
            from services.app_instance import acquire_instance_lock, writer_lock_path_for_database

            for name in ("data", "mod", "games", "incoming", "cache"):
                (root / name).mkdir(parents=True, exist_ok=True)
            if not acquire_instance_lock(path=writer_lock_path_for_database(database)):
                logging.error("SMM_RUNTIME refuse: writer lock held lock=%s", writer_lock_path_for_database(database))
                return 4
            writer_locked = True
            token = activate_test_context([root])
            db = DatabaseManager.open_existing(database, read_only=False)
            db.ensure_workshop_sync_columns()
            resources = BusinessResources(root, db)
            writable = True
            logging.info("SMM_RUNTIME db=%s writable=True production=False", database)
        else:
            db = DatabaseManager.open_existing(database, read_only=True)
            writable = False
            logging.info("SMM_RUNTIME db=%s read_only=True production=False", database)
    elif allow_production and not args.read_only:
        from frontend.admission import require_production_admission
        from core.paths import DATA_DIR_NAME, DATABASE_FILENAME, project_root
        from desktop.smm_runtime.production_root import existing_production_root, is_install_tree
        from services.app_instance import acquire_instance_lock, writer_lock_path_for_database
        from services.mutation_context import activate_production_context
        from services.production_resources import ProductionResources
        from services.production_recovery import require_recovery_point
        from PySide6.QtCore import QSettings

        require_production_admission(read_only=False)
        root = existing_production_root()
        if root is None:
            candidate = project_root()
            if (candidate / DATA_DIR_NAME / DATABASE_FILENAME).is_file() and not is_install_tree(candidate):
                root = candidate.resolve()
        if root is None or is_install_tree(root):
            logging.error("SMM_RUNTIME refuse: no existing production database; candidate will not create one")
            return 3
        database = root / DATA_DIR_NAME / DATABASE_FILENAME
        if not acquire_instance_lock(path=writer_lock_path_for_database(database)):
            logging.error("SMM_RUNTIME refuse: writer lock held lock=%s", writer_lock_path_for_database(database))
            return 4
        writer_locked = True
        token = activate_production_context()
        library = Path(QSettings("SteamModManager", "WorkshopLibrary").value("paths/target_dir", "", str) or root / "mod")
        require_recovery_point(root, library)
        db = DatabaseManager.open_existing(database, read_only=False)
        db.ensure_workshop_sync_columns()
        resources = ProductionResources(root, db, library)
        writable = True
        logging.info("SMM_RUNTIME db=%s writable=True production=True", database)
    elif args.read_only:
        from frontend.readonly_runtime import install_readonly_runtime
        from desktop.smm_runtime.production_root import existing_production_database, is_install_tree
        from services.mutation_context import suspend_mutation_context

        database = existing_production_database()
        if database is None or is_install_tree(database.parent.parent):
            logging.error(
                "SMM_RUNTIME refuse: no existing production database in QSettings paths/application_dir; candidate will not create one"
            )
            return 3
        install_readonly_runtime(database)
        token = suspend_mutation_context()
        db = DatabaseManager.open_existing(database, read_only=True)
        writable = False
        logging.info("SMM_RUNTIME db=%s read_only=True production=True", database)
    else:
        logging.error("SMM_RUNTIME refuse: unreachable production gate")
        return 2

    bridge = LibraryBridge(LibraryAdapter(db, writable=writable), resources=resources)
    if writable and db is not None:
        try:
            from services.cloud_metadata_sync import start_metadata_runtime
            start_metadata_runtime(db)
        except Exception:
            logging.exception("cloud metadata sync did not start")
    # Probe-only: hold Bridge busy so host shutdown refusal can be verified without
    # interrupting a real filesystem transaction mid-write.
    hold_ms = int(os.environ.get("SMM_PROBE_HOLD_BUSY_MS") or "0")
    if hold_ms > 0:
        bridge._busy.add("probe-hold")
        QTimer.singleShot(max(hold_ms, 1), lambda: bridge._busy.discard("probe-hold"))
        logging.info("SMM_RUNTIME probe hold busy ms=%s", hold_ms)
    session = None

    def _text(value):
        if isinstance(value, str):
            return value
        return json.dumps(value, ensure_ascii=False)

    def dispatch(message: dict) -> None:
        cmd = str(message.get("cmd") or "")
        request_id = str(message.get("id") or "")
        params = message.get("params") or {}
        if cmd == "disconnect":
            if bridge.shutdown():
                app.quit()
            else:
                QTimer.singleShot(200, lambda: dispatch(message))
            return
        try:
            if cmd == "request":
                bridge.request(params["request_id"], params["operation"], _text(params["arguments"]))
            elif cmd == "command":
                if params.get("action") == "cloud-command" and request_id.startswith("oauth-"):
                    from services.cloud_backup.import_trace import trace

                    if params.get("request_id") != request_id:
                        raise ValueError("OAuth 导入请求 ID 不匹配。")
                    trace(request_id, "runtime-command", "received")
                bridge.command(params["request_id"], params["action"], _text(params["arguments"]))
            elif cmd == "acknowledge":
                bridge.acknowledge(params["request_id"])
            elif cmd == "remember_session":
                bridge.remember_session(str(params.get("game") or ""), str(params.get("space") or ""))
            elif cmd == "remember_registration":
                bridge.remember_registration(str(params.get("game") or ""), _text(params.get("choices") or "{}"))
            elif cmd == "shutdown":
                if bridge.shutdown():
                    session.send(response(request_id, ok=True, result={"closed": True}))
                    app.quit()
                else:
                    session.send(response(request_id, ok=True, result={"closed": False}))
            else:
                raise PermissionError("Unsupported IPC command")
        except Exception as exc:  # noqa: BLE001
            logging.exception("IPC command failed")
            payload = json.dumps({"request": request_id, "error": str(exc)}, ensure_ascii=False)
            session.send(event("bridge.response", payload))
            session.send(response(request_id, ok=False, error=str(exc)))

    session = PipeSession(handle, dispatch)
    host_ops.set_ops(IpcHostOps(session))
    bridge.response.connect(session.forward_bridge, Qt.QueuedConnection)
    session.send({"v": 1, "type": "hello", "ok": True})
    session.start()
    if os.environ.get("SMM_PROBE_EVENTS") == "1":
        def burst(index=0):
            if index >= 20:
                return
            session.send({"v": 1, "type": "evt", "name": "probe.tick", "seq": index, "payload": index})
            QTimer.singleShot(15, lambda: burst(index + 1))
        QTimer.singleShot(400, burst)
    try:
        return app.exec()
    finally:
        session.close()
        bridge.shutdown()
        try:
            from services.cloud_metadata_sync import stop_metadata_runtime
            stop_metadata_runtime()
        except Exception:
            logging.exception("cloud metadata sync did not stop")
        if db is not None:
            db.close()
        if token is not None:
            from services.mutation_context import reset_mutation_context
            reset_mutation_context(token)
        if writer_locked:
            from services.app_instance import release_instance_lock
            release_instance_lock()
        host_ops.set_ops(host_ops.HostOps())


if __name__ == "__main__":
    sys.exit(main())
