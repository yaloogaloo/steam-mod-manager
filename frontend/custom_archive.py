"""Bridge adapter for the custom Mod archive workspace.

Long scans and compression run on one background thread. Directory dialogs
stay on the GUI thread. This module does not write the SMM business database.
"""
from __future__ import annotations

import threading
from pathlib import Path

from services.custom_features.archive_records import PAGE_SIZE, ArchiveStore, records_path_for
from services.custom_features.bandizip import BandizipTool
from services.custom_features.mod_archive import (
    clean_settings,
    execute_archive,
    load_targets,
    now_text,
    prepare_settings,
)

ARCHIVE_ACTIONS = {
    "archive-save",
    "archive-pick-source",
    "archive-pick-output",
    "archive-pick-tool",
    "archive-start",
    "archive-stop",
    "archive-reveal",
    "archive-open",
}


class ArchiveController:
    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._cancel = threading.Event()
        self._thread: threading.Thread | None = None
        self.tool = BandizipTool()
        self.running = False
        self.game_id = ""
        self.run_id = ""
        self.progress_text = ""
        self._open_token = ""
        self._open_path = ""

    def snapshot(self) -> dict:
        with self._lock:
            return {
                "running": self.running,
                "game_id": self.game_id,
                "run_id": self.run_id,
                "progress_text": self.progress_text,
                "open_token": self._open_token,
                "open_path": self._open_path,
            }

    def start(self, bridge, raw: dict) -> dict:
        game_id = _require_game(bridge, raw.get("game"))
        settings = prepare_settings({**raw, "game_id": game_id}, create_output=True)
        with self._lock:
            if self.running:
                raise RuntimeError("已有压缩任务正在执行")
            self.running = True
            self.game_id = game_id
            self.run_id = ""
            self.progress_text = "正在检查已注册 Mod…"
            self._open_token = ""
            self._open_path = ""
            self._cancel = threading.Event()
        thread = threading.Thread(
            target=self._run,
            args=(bridge, settings, self._cancel),
            name="smm-mod-archive",
            daemon=False,
        )
        try:
            store_for(bridge).save_settings(game_id, settings, now_text())
            with self._lock:
                self._thread = thread
            thread.start()
        except Exception:
            with self._lock:
                self.running = False
                self._thread = None
            raise
        return {"started": True, "game_id": game_id}

    def stop(self) -> dict:
        self._cancel.set()
        self.tool.cancel_active()
        return {"stopping": True}

    def reveal(self, token: str) -> dict:
        with self._lock:
            if not token or token != self._open_token or not self._open_path:
                return {"opened": False}
            path = self._open_path
            self._open_token = ""
        _open_directory(path)
        return {"opened": True}

    def idle(self, timeout: float) -> bool:
        thread = self._thread
        if thread is not None and thread.is_alive():
            thread.join(timeout)
        with self._lock:
            alive = self._thread.is_alive() if self._thread is not None else False
        return not alive and not self.running

    def _run(self, bridge, settings: dict, cancel: threading.Event) -> None:
        store = store_for(bridge)
        result = {"state": "failed", "summary": "压缩任务失败", "run_id": ""}
        try:
            targets = load_targets(bridge.adapter.db, int(settings["game_id"]), Path(settings["source_dir"]))

            def on_status(text: str) -> None:
                with self._lock:
                    self.progress_text = text

            def on_run(run_id: str) -> None:
                with self._lock:
                    self.run_id = run_id

            result = execute_archive(
                store, targets, settings, self.tool, cancel, on_status=on_status, on_run=on_run,
            )
        except Exception as exc:
            result = {"state": "failed", "summary": str(exc), "run_id": self.run_id}
            with self._lock:
                self.progress_text = str(exc)
        finally:
            with self._lock:
                self.running = False
                self.progress_text = result.get("summary") or self.progress_text
                self._thread = None
                if result.get("state") == "finished" and settings.get("open_output") and result.get("run_id"):
                    self._open_token = str(result["run_id"])
                    self._open_path = settings["output_dir"]


def store_for(bridge) -> ArchiveStore:
    path = records_path_for(Path(bridge.adapter.db.db_path))
    current = getattr(bridge, "_archive_store", None)
    if current is None or current.path != path:
        current = ArchiveStore(path)
        bridge._archive_store = current
    return current


def controller_for(bridge) -> ArchiveController:
    current = getattr(bridge, "_archive_controller", None)
    if current is None:
        current = ArchiveController()
        bridge._archive_controller = current
    return current


def archive_state(bridge, args: dict) -> dict:
    game_id = _require_game(bridge, args.get("game"))
    page = int(args.get("page") or 0)
    store = store_for(bridge)
    settings = store.settings_for(game_id)
    live = controller_for(bridge).snapshot()
    run_id = live["run_id"] if live["running"] and live["game_id"] == game_id else ""
    if not run_id:
        latest = store.latest_run(game_id)
        run_id = latest["run_id"] if latest is not None else ""
    if run_id:
        page_data = store.items_page(run_id, page, PAGE_SIZE)
        logs = store.logs_for(run_id)
        run = store.run_by_id(run_id)
        summary = run["summary"] if run is not None else ""
    else:
        page_data = {"total": 0, "page": 0, "pages": 1, "compressed": 0, "skipped": 0, "failed": 0, "items": []}
        logs = []
        summary = ""
    progress = live["progress_text"] if live["running"] else summary
    if live["running"] and live["game_id"] != game_id:
        progress = "其他游戏的归档任务正在运行"
    items = []
    for row in page_data["items"]:
        archive = str(row.get("archive_path") or "")
        items.append({
            "id": row["id"],
            "at": row["created_at"],
            "name": row["mod_name"],
            "kind": row["kind"],
            "status": row["status"],
            "size": row["archive_size"],
            "message": row["message"],
            "can_open": bool(archive) and Path(archive).is_file(),
        })
    return {
        "game_id": game_id,
        "settings": settings,
        "running": live["running"],
        "job_game": live["game_id"],
        "progress": progress,
        "open_token": live["open_token"] if live["game_id"] == game_id else "",
        "stats": {
            "total": page_data["total"],
            "compressed": page_data["compressed"],
            "skipped": page_data["skipped"],
            "failed": page_data["failed"],
        },
        "page": page_data["page"],
        "pages": page_data["pages"],
        "items": items,
        "logs": [{"id": row["id"], "at": row["at"], "level": row["level"], "message": row["message"]} for row in logs],
    }


def archive_command(bridge, action: str, args: dict) -> dict:
    if action == "archive-stop":
        return controller_for(bridge).stop()
    if action == "archive-reveal":
        return controller_for(bridge).reveal(str(args.get("token") or ""))
    if action == "archive-open":
        return _open_item(bridge, args)
    game_id = _require_game(bridge, args.get("game"))
    if action == "archive-pick-source":
        return _pick_directory("选择 Mod 源目录")
    if action == "archive-pick-output":
        return _pick_directory("选择压缩输出目录")
    if action == "archive-pick-tool":
        return _pick_tool()
    if action == "archive-save":
        settings = clean_settings({**args, "game_id": game_id})
        saved = store_for(bridge).save_settings(game_id, settings, now_text())
        return {"saved": True, "settings": saved, "message": "已保存当前游戏的默认设置"}
    if action == "archive-start":
        return controller_for(bridge).start(bridge, {**args, "game": game_id})
    raise PermissionError("Unsupported archive command")


def _require_game(bridge, game) -> str:
    key = str(game or "").strip()
    known = {str(item.key) for item in bridge.adapter.games()}
    if key not in known:
        raise RuntimeError("请选择有效的游戏")
    return key


def _pick_directory(title: str) -> dict:
    from PySide6.QtWidgets import QApplication, QFileDialog
    selected = QFileDialog.getExistingDirectory(QApplication.activeWindow(), title, "")
    if not selected:
        return {"cancelled": True}
    return {"cancelled": False, "path": str(Path(selected))}


def _pick_tool() -> dict:
    from PySide6.QtWidgets import QApplication, QFileDialog
    selected, _ = QFileDialog.getOpenFileName(
        QApplication.activeWindow(), "选择压缩工具", "", "Executable (*.exe)"
    )
    if not selected:
        return {"cancelled": True}
    return {"cancelled": False, "path": str(Path(selected))}


def _open_item(bridge, args: dict) -> dict:
    game_id = _require_game(bridge, args.get("game"))
    item_id = int(args.get("item_id"))
    store = store_for(bridge)
    with store._lock:
        row = store._conn.execute(
            "SELECT archive_path, game_id, run_id FROM run_items WHERE id=?",
            (item_id,),
        ).fetchone()
    if row is None or str(row["game_id"]) != game_id:
        raise RuntimeError("找不到这条压缩记录")
    archive = Path(str(row["archive_path"] or ""))
    run = store.run_by_id(str(row["run_id"]))
    if run is None or not archive.is_file():
        raise RuntimeError("归档文件不存在")
    output = Path(str(run["output_dir"]))
    if archive.resolve().parent != output.resolve():
        raise RuntimeError("记录中的归档不在本次输出目录")
    _open_directory(archive.parent)
    return {"opened": True}


def _open_directory(path: str | Path) -> None:
    from PySide6.QtCore import QUrl
    from PySide6.QtGui import QDesktopServices
    folder = Path(path)
    if not folder.is_dir():
        raise RuntimeError("目录不存在")
    if not QDesktopServices.openUrl(QUrl.fromLocalFile(str(folder))):
        raise RuntimeError("无法打开目录")
