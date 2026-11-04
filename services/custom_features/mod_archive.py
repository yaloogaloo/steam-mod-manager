"""Incremental 7z plans for registered Mod folders.

The source tree is read-only. Archives are written only under the chosen
output directory, and only after a temporary archive has been checked.
"""
from __future__ import annotations

import ctypes
import hashlib
import json
import os
import threading
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path

from services.custom_features.archive_records import ArchiveStore


class ArchiveCancelled(Exception):
    pass


class ArchiveToolError(Exception):
    pass


class UnsafePath(Exception):
    pass


_SEVEN_ZIP_MAGIC = b"7z\xbc\xaf\x27\x1c"
_REPARSE = 0x400
_INVALID_ATTRIBUTES = 0xFFFFFFFF


@dataclass
class ModTarget:
    game_id: str
    internal_id: str
    mod_pk: int
    name: str
    folder: str = ""
    problem: str = ""


def now_text() -> str:
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def clock_text() -> str:
    return datetime.now().strftime("%H:%M:%S")


def path_identity(path: Path) -> str:
    return os.path.normcase(os.path.normpath(str(path.resolve())))


def config_fingerprint(level: int) -> str:
    payload = json.dumps(
        {"format": "7z", "level": int(level), "recursive": True, "storeroot": True},
        sort_keys=True,
        separators=(",", ":"),
    )
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def assert_7z_file(path: Path) -> None:
    if not path.is_file():
        raise ArchiveToolError("压缩结果不存在")
    if path.stat().st_size <= 32:
        raise ArchiveToolError("压缩结果无效")
    with path.open("rb") as handle:
        if handle.read(6) != _SEVEN_ZIP_MAGIC:
            raise ArchiveToolError("输出不是 7z 归档")


def is_reparse(path: Path) -> bool:
    try:
        if path.is_symlink():
            return True
        junction = getattr(path, "is_junction", None)
        if callable(junction) and junction():
            return True
    except OSError:
        return True
    if os.name != "nt" or not path.exists():
        return False
    attrs = ctypes.windll.kernel32.GetFileAttributesW(str(path))
    if attrs == _INVALID_ATTRIBUTES:
        return False
    return bool(attrs & _REPARSE)


def _path_has_reparse(path: Path) -> bool:
    current = Path(path.absolute().anchor)
    for part in path.absolute().parts[1:]:
        current = current / part
        if current.exists() and is_reparse(current):
            return True
    return False


def _contains(parent: Path, child: Path) -> bool:
    try:
        child.resolve().relative_to(parent.resolve())
    except (ValueError, OSError):
        return False
    return True


def clean_settings(raw: dict) -> dict:
    """Accept saved form values without requiring the directories to exist yet."""
    source_text = str(raw.get("source_dir") or "").strip()
    output_text = str(raw.get("output_dir") or "").strip()
    tool_text = str(raw.get("tool_path") or "").strip()
    fmt = str(raw.get("format") or "7z").strip().lower()
    if fmt != "7z":
        raise ValueError("本功能只支持 7z")
    try:
        level = int(raw.get("level", 9))
    except (TypeError, ValueError) as exc:
        raise ValueError("压缩级别必须是 0 到 9") from exc
    if level < 0 or level > 9:
        raise ValueError("压缩级别必须是 0 到 9")
    source = Path(source_text)
    output = Path(output_text)
    tool = Path(tool_text)
    for label, path in (("源目录", source), ("输出目录", output), ("压缩工具", tool)):
        if not str(path) or not path.is_absolute():
            raise ValueError(f"{label}需要使用绝对路径")
    return {
        "source_dir": str(source),
        "output_dir": str(output),
        "tool_path": str(tool),
        "format": "7z",
        "level": level,
        "open_output": bool(raw.get("open_output")),
        "game_id": str(raw.get("game_id") or raw.get("game") or ""),
    }


def prepare_settings(raw: dict, *, create_output: bool) -> dict:
    cleaned = clean_settings(raw)
    source = Path(cleaned["source_dir"])
    output = Path(cleaned["output_dir"])
    tool = Path(cleaned["tool_path"])
    if _path_has_reparse(source) or _path_has_reparse(output) or _path_has_reparse(tool):
        raise ValueError("路径包含符号链接或 Junction")
    if not source.is_dir():
        raise ValueError("源目录不存在")
    if is_reparse(source):
        raise ValueError("源目录是符号链接或 Junction")
    if not tool.is_file():
        raise ValueError("找不到压缩工具")
    source_r = source.resolve()
    output_r = output.resolve()
    if source_r == output_r or _contains(source_r, output_r) or _contains(output_r, source_r):
        raise ValueError("输出目录不能位于源目录之内，也不能包含源目录")
    if create_output:
        output_r.mkdir(parents=True, exist_ok=True)
    elif not output_r.is_dir():
        raise ValueError("输出目录不存在")
    if is_reparse(output_r):
        raise ValueError("输出目录是符号链接或 Junction")
    return {
        "source_dir": str(source_r),
        "output_dir": str(output_r),
        "tool_path": str(tool.resolve()),
        "format": "7z",
        "level": cleaned["level"],
        "open_output": cleaned["open_output"],
        "game_id": cleaned["game_id"],
    }


def hash_file(path: Path, cancel: threading.Event | None = None) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        while True:
            if cancel is not None and cancel.is_set():
                raise ArchiveCancelled()
            chunk = handle.read(1024 * 1024)
            if not chunk:
                break
            digest.update(chunk)
    return digest.hexdigest()


def _walk(root: Path, cancel: threading.Event | None) -> tuple[list[Path], list[str]]:
    files: list[Path] = []
    dirs: list[str] = []
    stack = [root]
    while stack:
        if cancel is not None and cancel.is_set():
            raise ArchiveCancelled()
        current = stack.pop()
        try:
            entries = list(os.scandir(current))
        except OSError as exc:
            raise UnsafePath(f"无法读取目录 {current.name}") from exc
        for entry in entries:
            path = Path(entry.path)
            if is_reparse(path):
                raise UnsafePath(f"包含符号链接或 Junction：{path.name}")
            try:
                path.resolve().relative_to(root.resolve())
            except (ValueError, OSError) as exc:
                raise UnsafePath(f"路径超出源目录：{path.name}") from exc
            if entry.is_dir(follow_symlinks=False):
                dirs.append(path.relative_to(root).as_posix())
                stack.append(path)
            elif entry.is_file(follow_symlinks=False):
                files.append(path)
    return files, dirs


def scan_folder(
    store: ArchiveStore,
    internal_id: str,
    source_identity: str,
    folder: Path,
    cancel: threading.Event | None = None,
) -> str:
    if is_reparse(folder):
        raise UnsafePath("注册目录是符号链接或 Junction")
    cached = store.file_map(internal_id, source_identity)
    files, dirs = _walk(folder, cancel)
    rows: list[tuple[str, int, int, str]] = []
    hashed: list[list[str]] = []
    for path in files:
        if cancel is not None and cancel.is_set():
            raise ArchiveCancelled()
        if is_reparse(path):
            raise UnsafePath(f"包含符号链接或 Junction：{path.name}")
        rel = path.relative_to(folder).as_posix()
        try:
            stat = path.stat()
        except OSError as exc:
            raise UnsafePath(f"无法读取文件 {rel}") from exc
        previous = cached.get(rel)
        if previous and previous[0] == stat.st_size and previous[1] == stat.st_mtime_ns:
            digest = previous[2]
        else:
            digest = hash_file(path, cancel)
        rows.append((rel, int(stat.st_size), int(stat.st_mtime_ns), digest))
        hashed.append([rel, digest])
    store.replace_file_cache(internal_id, source_identity, rows)
    payload = json.dumps(
        {"dirs": sorted(dirs), "files": sorted(hashed)},
        ensure_ascii=False,
        separators=(",", ":"),
    )
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def load_targets(db, game_id: int, source: Path) -> list[ModTarget]:
    source_r = source.resolve()
    game = str(int(game_id))
    with db._lock:
        rows = db._conn.execute(
            """
            SELECT mod_id, internal_id, display_name, title, last_known_path
            FROM mods WHERE app_id=?
            ORDER BY mod_id
            """,
            (int(game_id),),
        ).fetchall()
    targets: list[ModTarget] = []
    for row in rows:
        internal_id = str(row["internal_id"] or "").strip()
        stored = str(row["last_known_path"] or "").strip()
        name = str(row["display_name"] or "").strip() or str(row["title"] or "").strip()
        pk = int(row["mod_id"])
        raw = Path(stored) if stored else None
        if not internal_id:
            if raw is not None and raw.is_absolute() and _parent_under(raw, source_r):
                targets.append(ModTarget(game, "", pk, name or str(pk), stored, "没有有效的 Mod 身份"))
            continue
        if raw is None or not raw.is_absolute():
            continue
        if is_reparse(raw):
            if _parent_under(raw, source_r):
                targets.append(ModTarget(game, internal_id, pk, name or raw.name, stored, "注册目录是符号链接或 Junction，已跳过"))
            continue
        if not raw.exists():
            if _parent_under(raw, source_r):
                targets.append(ModTarget(game, internal_id, pk, name or raw.name, stored, "没有有效本地文件夹，已跳过"))
            continue
        try:
            resolved = raw.resolve()
            resolved.relative_to(source_r)
        except (ValueError, OSError):
            continue
        if resolved == source_r:
            targets.append(ModTarget(game, internal_id, pk, name or raw.name, stored, "注册路径不是源目录下的 Mod 文件夹"))
            continue
        if not resolved.is_dir():
            targets.append(ModTarget(game, internal_id, pk, name or raw.name, stored, "注册路径不是文件夹，已跳过"))
            continue
        display = name or resolved.name
        targets.append(ModTarget(game, internal_id, pk, display, str(resolved)))
    targets.sort(key=lambda item: (item.name.casefold(), item.internal_id))
    return targets


def _parent_under(raw: Path, source: Path) -> bool:
    parent = raw.parent
    if not parent.exists() or is_reparse(parent):
        return False
    try:
        parent.resolve().relative_to(source.resolve())
    except (ValueError, OSError):
        return False
    return True


def _archive_name(folder: Path) -> str:
    name = folder.name.strip()
    if not name or name in {".", ".."}:
        raise UnsafePath("Mod 文件夹名称无效")
    return name + ".7z"


def _discard_temp(temp: Path, output: Path) -> None:
    try:
        if path_identity(temp.parent) != path_identity(output):
            return
    except OSError:
        return
    if not temp.name.endswith(".partial.7z"):
        return
    try:
        if temp.is_file():
            temp.unlink()
    except OSError:
        pass


def _summary(
    compressed: int,
    skipped: int,
    failed: int,
    failures: list[tuple[str, str]] | None = None,
) -> str:
    text = f"压缩完成：成功 {compressed}，跳过 {skipped}，失败 {failed}"
    if not failures:
        return text
    return "\n".join([text, *[f"失败：{name} — {message}" for name, message in failures]])


def execute_archive(
    store: ArchiveStore,
    targets: list[ModTarget],
    settings: dict,
    tool,
    cancel: threading.Event,
    on_status=None,
    on_run=None,
) -> dict:
    prepared = prepare_settings(settings, create_output=True)
    source = Path(prepared["source_dir"])
    output = Path(prepared["output_dir"])
    tool_path = Path(prepared["tool_path"])
    level = int(prepared["level"])
    game_id = str(prepared["game_id"])
    source_identity = path_identity(source)
    output_identity = path_identity(output)
    fingerprint_config = config_fingerprint(level)
    started = now_text()
    run_id = store.begin_run(game_id, str(source), str(output), started)
    if on_run is not None:
        on_run(run_id)

    def status(text: str) -> None:
        if on_status is not None:
            on_status(text)

    def log(level_name: str, message: str) -> None:
        store.add_log(run_id, clock_text(), level_name, message)

    compressed = skipped = failed = 0
    failures: list[tuple[str, str]] = []
    total = len(targets)
    state = "finished"
    summary = ""

    def record_failure(target: ModTarget, message: str) -> None:
        nonlocal failed
        text = message or "压缩失败"
        failed += 1
        failures.append((target.name, text))
        _item(store, run_id, target, "error", "failed", "", None, text)
        log("ERROR", f"{target.name} — {text}")

    status("正在检查已注册 Mod…")
    log("SCAN", f"正在检查已注册 Mod… 共 {total} 个")
    try:
        for index, target in enumerate(targets, 1):
            if cancel.is_set():
                raise ArchiveCancelled()
            status(f"正在处理 {index} / {total} · {target.name}")
            if target.problem or not target.folder:
                record_failure(target, target.problem or "没有有效本地文件夹，已跳过")
                continue
            folder = Path(target.folder)
            try:
                content = scan_folder(store, target.internal_id, source_identity, folder, cancel)
                final = output / _archive_name(folder)
                action, reason = _decide(
                    store, tool, tool_path, cancel, target, content, final,
                    output_identity, fingerprint_config, game_id,
                )
            except ArchiveCancelled:
                raise
            except (UnsafePath, ArchiveToolError, OSError, ValueError) as exc:
                record_failure(target, str(exc))
                continue
            if action == "skip":
                claim_error = store.ensure_own_claim(
                    output_identity, path_identity(final), game_id, target.internal_id
                )
                if claim_error:
                    record_failure(target, claim_error)
                    continue
                skipped += 1
                size = final.stat().st_size if final.is_file() else None
                _item(store, run_id, target, "skip", "skipped", str(final), size, "内容未变化")
                log("SKIP", f"{target.name} — 内容未变化")
                continue
            exists = final.exists()
            claim_error = store.take_claim(
                output_identity, path_identity(final), game_id, target.internal_id, exists
            )
            if claim_error:
                record_failure(target, claim_error)
                continue
            kind = "update" if store.has_success(game_id, target.internal_id, output_identity) else "new"
            if kind == "new":
                log("NEW", f"{target.name} — 尚无压缩记录")
            else:
                log("UPDATE", f"{target.name} — {reason or '检测到内容更新'}")
            temp = output / f".{target.internal_id}.partial.7z"
            _discard_temp(temp, output)
            try:
                log("COMPRESS", f"{target.name} — 开始压缩")
                tool.compress(tool_path, temp, folder, level, cancel)
                assert_7z_file(temp)
                tool.test(tool_path, temp, cancel)
                again = scan_folder(store, target.internal_id, source_identity, folder, cancel)
                if again != content:
                    raise UnsafePath("源目录在压缩期间发生变化")
                os.replace(temp, final)
                stat = final.stat()
                store.write_success({
                    "game_id": game_id,
                    "internal_id": target.internal_id,
                    "mod_pk": target.mod_pk,
                    "output_identity": output_identity,
                    "config_fingerprint": fingerprint_config,
                    "source_identity": source_identity,
                    "source_folder": str(folder),
                    "archive_path": str(final),
                    "content_fingerprint": content,
                    "archive_size": int(stat.st_size),
                    "archive_mtime_ns": int(stat.st_mtime_ns),
                    "succeeded_at": now_text(),
                })
                compressed += 1
                _item(store, run_id, target, kind, "success", str(final), int(stat.st_size), "压缩完成")
                log("DONE", f"{target.name} — 压缩完成")
            except ArchiveCancelled:
                _discard_temp(temp, output)
                _item(store, run_id, target, "stopped", "stopped", "", None, "任务已停止")
                raise
            except Exception as exc:
                _discard_temp(temp, output)
                record_failure(target, str(exc))
        summary = _summary(compressed, skipped, failed, failures)
        status(summary)
        log("DONE", summary)
    except ArchiveCancelled:
        state = "stopped"
        summary = "已停止，剩余 Mod 未处理"
        status(summary)
        log("STOP", summary)
    store.finish_run(run_id, state, summary, now_text())
    return {
        "run_id": run_id,
        "state": state,
        "summary": summary,
        "compressed": compressed,
        "skipped": skipped,
        "failed": failed,
    }


def _decide(store, tool, tool_path, cancel, target, content, final, output_identity, config_fp, game_id):
    snap = store.snapshot(game_id, target.internal_id, output_identity, config_fp)
    if snap is None or path_identity(Path(snap["archive_path"])) != path_identity(final) or snap["content_fingerprint"] != content:
        reason = "检测到内容更新" if snap is not None else ""
        if snap is not None and not final.is_file():
            reason = "归档不存在，需要重新压缩"
        return "write", reason
    if not final.is_file():
        return "write", "归档不存在，需要重新压缩"
    stat = final.stat()
    if int(stat.st_size) != int(snap["archive_size"]):
        return "write", "归档大小与记录不一致"
    if int(stat.st_mtime_ns) != int(snap["archive_mtime_ns"]):
        try:
            tool.test(tool_path, final, cancel)
            assert_7z_file(final)
        except ArchiveCancelled:
            raise
        except (ArchiveToolError, OSError, ValueError):
            return "write", "归档校验失败"
        fresh = final.stat()
        store.touch_archive_stat(
            game_id, target.internal_id, output_identity, config_fp,
            int(fresh.st_size), int(fresh.st_mtime_ns),
        )
    return "skip", ""


def _item(store, run_id, target: ModTarget, kind: str, status: str, archive_path: str, size, message: str) -> None:
    store.add_item({
        "run_id": run_id,
        "game_id": target.game_id,
        "internal_id": target.internal_id,
        "mod_name": target.name,
        "kind": kind,
        "status": status,
        "archive_path": archive_path,
        "archive_size": size,
        "message": message,
        "created_at": now_text(),
    })
