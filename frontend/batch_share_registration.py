"""Batch register from paste text — parse/validate then reuse Steam/Nexus importers."""
from __future__ import annotations

import json
import time
from secrets import token_urlsafe

from PySide6.QtCore import QObject, QThread, Qt, Signal, Slot

from core.sanitize import sanitize_folder_name
from services.batch_share_parse import (
    SOURCE_NEXUS,
    SOURCE_STEAM,
    items_as_dicts,
    nexus_slug_for_app,
    parse_share_text,
)
from services.importers.duplicate_check import find_duplicate_mod
from services.importers.nexus_registration_identity import check_game

ACTIONS = {"batch-share-register"}


def preview(bridge, args):
    bridge._command_game(args)
    bridge.adapter._write()
    if int(args["game"]) <= 0:
        raise ValueError("注册前需要选择明确的目标游戏")
    text = args.get("text")
    if not isinstance(text, str) or not text.strip():
        raise ValueError("请粘贴分享文字、Mod ID 或网页链接")
    if len(text) > 200_000:
        raise ValueError("粘贴内容过长")
    default_source = str(args.get("default_source") or SOURCE_NEXUS).strip().lower()
    if default_source not in {SOURCE_NEXUS, SOURCE_STEAM}:
        raise ValueError("无链接 ID 默认来源无效")
    game_id = int(args["game"])
    slug = nexus_slug_for_app(game_id)
    parsed = parse_share_text(text, default_source=default_source, nexus_slug=slug)
    rows = []
    seen_keys: set[tuple[str, str]] = set()
    for index, item in enumerate(parsed):
        row = {
            "id": str(index),
            "source": item.source,
            "external_id": item.external_id,
            "url": item.url,
            "kind": item.kind,
            "raw": item.raw,
            "note": item.note,
            "state": "blocked",
            "enabled": False,
            "message": item.note or "无法注册",
        }
        if item.conflict or item.kind == "unsupported_url" or not item.url or not item.source:
            mismatch = "不匹配" in (item.note or "")
            row.update(
                state="game_mismatch" if mismatch else "blocked",
                message=item.note or "无法解析为可注册身份",
                enabled=False,
            )
            rows.append(row)
            continue
        key = (item.source, item.external_id)
        if key in seen_keys:
            row.update(state="duplicate_batch", message="本批重复，已保留首次出现", enabled=False)
            rows.append(row)
            continue
        seen_keys.add(key)
        confirmation = {}
        if item.source == SOURCE_NEXUS:
            try:
                confirmation = check_game(bridge.adapter.db, game_id, item.url)
            except ValueError as exc:
                row.update(
                    state="game_mismatch",
                    message=str(exc),
                    enabled=False,
                )
                rows.append(row)
                continue
            if confirmation.get("required"):
                row.update(
                    state="game_mismatch",
                    message=confirmation.get("message")
                    or "Nexus 游戏归属未确认；请先切换到正确游戏或改用完整匹配链接",
                    identity_confirmation=confirmation,
                    enabled=False,
                )
                rows.append(row)
                continue
        duplicate = find_duplicate_mod(
            bridge.adapter.db,
            platform="Nexus" if item.source == SOURCE_NEXUS else "Steam",
            external_id=item.external_id,
            source_url=item.url,
            app_id=game_id,
        )
        if duplicate:
            info = bridge.adapter.db.get_mod_backup_row(duplicate.mod_id)
            row.update(
                state="existing",
                message="已存在，确认时将跳过",
                enabled=True,
                existing_internal_id=info.get("internal_id") if info else "",
            )
        else:
            row.update(state="ready", message="可注册 · 不下载本体", enabled=True)
        rows.append(row)

    token = token_urlsafe(24)
    ready = [r for r in rows if r["enabled"] and r["state"] == "ready"]
    bridge._batch_share_previews = {
        token: {
            "game": str(args["game"]),
            "snapshot": args["snapshot"],
            "created": time.monotonic(),
            "default_source": default_source,
            "rows": rows,
            "text": text,
        }
    }
    return {
        "preview": token,
        "rows": rows,
        "counts": {
            "parsed": len(parsed),
            "unique": len(seen_keys),
            "ready": len(ready),
            "existing": sum(1 for r in rows if r["state"] == "existing"),
            "blocked": sum(1 for r in rows if r["state"] in {"blocked", "game_mismatch", "duplicate_batch"}),
        },
        "nexus_slug": slug or "",
        "game": str(args["game"]),
        "items": items_as_dicts(parsed),
    }


def start(bridge, request_id, action, args):
    bridge._command_game(args)
    bridge.adapter._write()
    r = bridge.resources
    if r is None:
        raise PermissionError("缺少隔离业务资源")
    draft = getattr(bridge, "_batch_share_previews", {}).get(args.get("preview"))
    if (
        not draft
        or draft["game"] != str(args["game"])
        or draft["snapshot"] != args["snapshot"]
        or time.monotonic() - draft["created"] > 600
    ):
        raise ValueError("批量预览已过期，请重新解析")
    ids = args.get("ids")
    if not isinstance(ids, list) or not ids or len(ids) > 200 or len(set(ids)) != len(ids):
        raise ValueError("需要明确且不重复的注册选择")
    rows = {row["id"]: row for row in draft["rows"]}
    if any(i not in rows or not rows[i]["enabled"] for i in ids):
        raise PermissionError("选择包含不允许注册的项目")
    # Existing assets are skippable; only ready/existing enabled rows are accepted.
    selected = [rows[i] for i in ids if rows[i]["state"] in {"ready", "existing"}]
    if not selected:
        raise ValueError("没有可提交的项目")

    worker = _BatchShareWorker(
        bridge=bridge,
        game_id=int(args["game"]),
        selected=selected,
        resources=r,
    )
    job = _BatchShareJob(bridge, request_id, args, worker)
    worker.progress.connect(job.progress, Qt.ConnectionType.QueuedConnection)
    worker.item_done.connect(job.item_done, Qt.ConnectionType.QueuedConnection)
    worker.failed.connect(job.failure, Qt.ConnectionType.QueuedConnection)
    worker.finished.connect(job.finished, Qt.ConnectionType.QueuedConnection)
    bridge._jobs[request_id] = worker
    bridge._acquisition[request_id] = job.row
    worker.start()


class _BatchShareWorker(QThread):
    progress = Signal(str)
    item_done = Signal(dict)
    failed = Signal(str)

    def __init__(self, *, bridge, game_id, selected, resources):
        super().__init__(bridge)
        self.bridge = bridge
        self.game_id = game_id
        self.selected = list(selected)
        self.resources = resources
        self.batch_items: list[dict] = []

    def run(self):
        try:
            with self.resources.bind():
                game = self.resources.db.get_game(self.game_id)
                game_name = game.name if game else f"App_{self.game_id}"
                total = len(self.selected)
                for index, row in enumerate(self.selected, start=1):
                    self.progress.emit(f"批量注册 {index}/{total} · {row.get('external_id') or row.get('url')}")
                    item = self._register_one(row, game_name=game_name)
                    self.batch_items.append(item)
                    self.item_done.emit(dict(item))
        except Exception as exc:  # noqa: BLE001
            self.failed.emit(str(exc))

    def _register_one(self, row: dict, *, game_name: str) -> dict:
        base = {
            "id": row["id"],
            "source": row["source"],
            "external_id": row["external_id"],
            "url": row["url"],
            "name": row["external_id"],
        }
        if row["state"] == "existing":
            return {
                **base,
                "state": "skipped",
                "message": "已存在，已跳过",
                "internal_id": row.get("existing_internal_id") or "",
            }
        platform = "Nexus" if row["source"] == SOURCE_NEXUS else "Steam"
        duplicate = find_duplicate_mod(
            self.resources.db,
            platform=platform,
            external_id=row["external_id"],
            source_url=row["url"],
            app_id=self.game_id,
        )
        if duplicate:
            info = self.resources.db.get_mod_backup_row(duplicate.mod_id)
            return {
                **base,
                "state": "skipped",
                "message": "已存在，已跳过",
                "internal_id": info.get("internal_id") if info else "",
            }
        folder = (
            self.resources.path("cache/registration")
            / f"batch-share-{row['id']}"
            / sanitize_folder_name(row["external_id"], fallback="Empty_Mod")
        )
        folder.mkdir(parents=True, exist_ok=True)
        before = {r[0] for r in self.resources.db._conn.execute("SELECT mod_id FROM mods")}
        try:
            if row["source"] == SOURCE_STEAM:
                from services.importers.steam import SteamImporter

                result = SteamImporter(db=self.resources.db).import_mod(
                    workshop_id=row["external_id"],
                    source_folder=folder,
                    title="",
                    app_id=self.game_id,
                    game_name=game_name,
                    library_root=self.resources.path("mod"),
                )
            else:
                from services.importers.nexus import NexusImporter

                result = NexusImporter(db=self.resources.db).import_mod(
                    source_folder=folder,
                    title="",
                    nexus_url=row["url"],
                    nexus_id=row["external_id"],
                    app_id=self.game_id,
                    game_name=game_name,
                    library_root=self.resources.path("mod"),
                )
            if not result.success:
                raise RuntimeError(result.error or "来源注册失败")
            info = self.resources.db.get_mod_backup_row(result.mod_id)
            path = self.resources.validate(info["last_known_path"])
            from services.content_status_eval import persist_evaluated_content_status

            status = persist_evaluated_content_status(
                result.mod_id, path, db=self.resources.db, notify_projection=False
            )
            if status != "content_missing":
                raise RuntimeError("无本体注册的内容状态不符合合同")
            if folder.exists() and not any(folder.iterdir()):
                folder.rmdir()
            return {
                **base,
                "state": "success",
                "message": "注册成功 · 待补齐内容",
                "internal_id": info["internal_id"],
                "mod_pk": str(result.mod_id),
            }
        except Exception as exc:  # noqa: BLE001
            self.resources.db._conn.rollback()
            created = [
                pk[0]
                for pk in self.resources.db._conn.execute("SELECT mod_id FROM mods")
                if pk[0] not in before
            ]
            for pk in created:
                self.resources.db.delete_mod_record(pk)
            return {**base, "state": "failed", "message": str(exc)}


class _BatchShareJob(QObject):
    def __init__(self, bridge, request_id, args, worker):
        super().__init__(bridge)
        self.bridge = bridge
        self.request_id = request_id
        self.args = args
        self.worker = worker
        self.error = None
        self.row = {
            "id": request_id,
            "game": str(args["game"]),
            "game_name": bridge.adapter.db.get_game(int(args["game"])).name,
            "action": "batch-share-register",
            "name": "智能批量注册",
            "state": "running",
            "message": "正在按现有注册链逐项注册",
            "items": [],
        }

    @Slot(str)
    def progress(self, message):
        self.row["message"] = message

    @Slot(dict)
    def item_done(self, item):
        self.row["items"] = list(self.worker.batch_items)

    @Slot(str)
    def failure(self, message):
        self.error = message

    @Slot()
    def finished(self):
        if not self.worker.wait(5000):
            from PySide6.QtCore import QTimer

            QTimer.singleShot(200, self.finished)
            return
        items = list(self.worker.batch_items)
        successes = sum(i["state"] == "success" for i in items)
        skipped = sum(i["state"] == "skipped" for i in items)
        failed = sum(i["state"] == "failed" for i in items)
        self.row.update(
            items=items,
            state=(
                "partial"
                if failed and successes + skipped
                else "failed"
                if failed or self.error
                else "success"
            ),
            message=(
                f"成功 {successes} · 跳过 {skipped} · 失败 {failed}"
                + (f" · {self.error}" if self.error and not items else "")
            ),
        )
        with self.bridge._lock:
            self.bridge._busy.discard(self.args["_busy_key"])
            self.bridge._jobs.pop(self.request_id, None)
            previews = getattr(self.bridge, "_batch_share_previews", {})
            previews.pop(self.args.get("preview"), None)
        self.bridge.response.emit(
            json.dumps({"request": self.request_id, "result": dict(self.row)}, ensure_ascii=False)
        )
        self.worker.deleteLater()
        self.deleteLater()
