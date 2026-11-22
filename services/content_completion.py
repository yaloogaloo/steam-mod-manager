"""Bounded multi-package admission around the existing archive extractor.

Steam publishes extracted paths from each archive into one directory tree, so
those paths stay unique. Other sources keep one original archive per source
unit; member names may repeat across archives and are not merged. Within one
archive, admission still refuses traversal, illegal paths, links, and duplicate
members. Publish targets are never overwritten. Nothing is published here; the
caller commits once against the original entity.
"""
from contextlib import contextmanager
from pathlib import Path
import hashlib
import logging
import os
import shutil
import stat
import time
from uuid import uuid4

from services.archive_admission import MAX_FILES, MAX_BYTES, MAX_FILE_BYTES, safe_member

logger = logging.getLogger(__name__)

LEASE_FILENAME = ".smm_cc_lease"
# Workspaces older than this with a dead/missing lease owner are reclaimable.
DEFAULT_ORPHAN_AGE_SECONDS = 2 * 60 * 60
# After a crash the lease PID is dead; wait briefly before reclaim (PID reuse).
DEFAULT_DEAD_LEASE_GRACE_SECONDS = 5 * 60


def members(source):
    from services.archive_admission import inspect_archive
    _, entries = inspect_archive(source)
    for item in entries:
        yield item.name, item.directory, item.size or 0


def digest(path, cancel_check):
    result=hashlib.sha256()
    with path.open('rb') as stream:
        while block:=stream.read(1024*1024):
            cancel_check();result.update(block)
    return result.digest()


def directory_entries(resources, root):
    pending=[root]
    while pending:
        folder=pending.pop()
        for path in folder.iterdir():
            resources.validate(path)
            mode=path.lstat()
            if stat.S_ISLNK(mode.st_mode) or getattr(mode,'st_file_attributes',0)&0x400:
                raise ValueError('不支持目录链接')
            is_dir=stat.S_ISDIR(mode.st_mode)
            if not is_dir and not stat.S_ISREG(mode.st_mode):raise ValueError('不支持特殊文件')
            yield path.relative_to(root).as_posix(),is_dir,mode.st_size if not is_dir else 0
            if is_dir:pending.append(path)


def _write_lease(workspace: Path) -> None:
    payload = f"{os.getpid()}\n{time.time():.3f}\n"
    (workspace / LEASE_FILENAME).write_text(payload, encoding="utf-8")


def _read_lease(workspace: Path) -> tuple[int | None, float | None]:
    lease = workspace / LEASE_FILENAME
    try:
        lines = lease.read_text(encoding="utf-8").splitlines()
        pid = int(lines[0].strip())
        started = float(lines[1].strip()) if len(lines) > 1 else None
        return pid, started
    except (OSError, ValueError, IndexError):
        return None, None


def _pid_alive(pid: int | None) -> bool:
    if pid is None or pid <= 0:
        return False
    try:
        os.kill(pid, 0)
    except OSError:
        return False
    except Exception:
        return False
    return True


def reclaim_orphaned_workspaces(
    root: Path | None = None,
    *,
    max_age_seconds: float = DEFAULT_ORPHAN_AGE_SECONDS,
    dead_lease_grace_seconds: float = DEFAULT_DEAD_LEASE_GRACE_SECONDS,
    dry_run: bool = False,
) -> dict[str, object]:
    """Remove abandoned ``cache/content_completion/<hex>`` workspaces.

    Active leases (live owner PID) are never removed. Crash leftovers keep a
    lease with a dead PID; age-only orphans (pre-lease era) are removed after
    ``max_age_seconds``. Scoped to content_completion only — not a global wipe.
    """
    if root is None:
        return {
            "candidates": 0,
            "removed": 0,
            "freed_bytes": 0,
            "dry_run": bool(dry_run),
            "paths": [],
            "skipped": True,
            "reason": "no_root",
        }
    base = Path(root)
    if not base.is_dir():
        return {
            "candidates": 0,
            "removed": 0,
            "freed_bytes": 0,
            "dry_run": bool(dry_run),
            "paths": [],
        }
    now = time.time()
    to_remove: list[Path] = []
    try:
        children = list(base.iterdir())
    except OSError:
        return {
            "candidates": 0,
            "removed": 0,
            "freed_bytes": 0,
            "dry_run": bool(dry_run),
            "paths": [],
        }
    for child in children:
        if not child.is_dir():
            continue
        try:
            mtime = float(child.stat().st_mtime)
        except OSError:
            continue
        age = now - mtime
        pid, started = _read_lease(child)
        if pid is not None and _pid_alive(pid):
            continue
        if pid is not None and not _pid_alive(pid):
            lease_age = (now - started) if started is not None else age
            if lease_age < float(dead_lease_grace_seconds):
                continue
            to_remove.append(child)
            continue
        # No lease (legacy crash / kill before lease existed): age gate only.
        if age >= float(max_age_seconds):
            to_remove.append(child)

    removed = 0
    freed = 0
    paths: list[str] = []
    for path in to_remove:
        size = 0
        try:
            for f in path.rglob("*"):
                if f.is_file():
                    try:
                        size += int(f.stat().st_size)
                    except OSError:
                        pass
        except OSError:
            pass
        paths.append(str(path))
        if dry_run:
            removed += 1
            freed += size
            continue
        try:
            shutil.rmtree(path)
            removed += 1
            freed += size
        except OSError as exc:
            logger.warning("content_completion orphan reclaim failed %s: %s", path, exc)

    return {
        "candidates": len(to_remove),
        "removed": removed,
        "freed_bytes": freed,
        "dry_run": bool(dry_run),
        "paths": paths,
    }


@contextmanager
def prepare(resources, sources, *, platform, cancel_check=lambda:None):
    """Validate all inputs first, extract into owned cache, yield publish files."""
    if not sources or len(sources)>32:raise ValueError('请选择 1–32 个输入包')
    sources=[resources.validate(p) for p in sources]
    if len(set(sources))!=len(sources):raise ValueError('不能重复选择同一个压缩包')
    if any(not resources.input_allowed(p) for p in sources):raise PermissionError('输入未获选择器授权')
    directory = len(sources)==1 and sources[0].is_dir()
    if not directory and any(not p.is_file() for p in sources):raise ValueError('多个输入必须都是压缩包')
    if not directory and len({p.name.casefold() for p in sources})!=len(sources):raise ValueError('来源包文件名重名，未覆盖')
    if sum(p.stat().st_size for p in sources if p.is_file())>MAX_BYTES:raise ValueError('输入包总体积超过限额')
    cc_root = resources.path('cache/content_completion')
    try:
        reclaim_orphaned_workspaces(cc_root, dry_run=False)
    except Exception as exc:
        logger.warning("content_completion orphan reclaim skipped: %s", exc)
    workspace=cc_root/uuid4().hex
    workspace.mkdir(parents=True)
    _write_lease(workspace)
    try:
        files=[];actual_total=actual_count=0;paths=set();directories=set()
        merge_members=platform.lower()=='steam'
        if directory:
            for name,is_dir,_ in directory_entries(resources,sources[0]):
                safe_member(name)
                if not is_dir:
                    item=sources[0]/name
                    from services.importers.archive import ARCHIVE_SUFFIXES
                    if item.suffix.lower() in ARCHIVE_SUFFIXES:raise ValueError('目录中的 ZIP / 7z/RAR 等压缩包请通过压缩包选择器单独选择')
                    frozen=workspace/'directory'/name
                    frozen.parent.mkdir(parents=True,exist_ok=True)
                    copied=0
                    with item.open('rb') as src,frozen.open('xb') as dst:
                        while block:=src.read(1024*1024):
                            cancel_check();copied+=len(block)
                            if copied>MAX_FILE_BYTES or actual_total+copied>MAX_BYTES:raise ValueError('输入文件超过限额')
                            dst.write(block)
                    actual_total+=copied;actual_count+=1
                    if actual_total>MAX_BYTES or actual_count>MAX_FILES:raise ValueError('内容体积或文件数超过限额')
                    files.append((frozen,Path(name)))
        else:
            from services.archive_admission import extract_archive,storage_name
            for index,source in enumerate(sources):
                cancel_check()
                frozen=workspace/'inputs'/str(index)/source.name
                frozen.parent.mkdir(parents=True)
                fingerprint=digest(source,cancel_check)
                with source.open('rb') as src,frozen.open('xb') as dst:
                    copied=0
                    while block:=src.read(1024*1024):
                        cancel_check();copied+=len(block)
                        if copied>MAX_BYTES:raise ValueError('输入包体积超过限额')
                        dst.write(block)
                if digest(frozen,cancel_check)!=fingerprint:raise ValueError('输入包已变化，请重新选择')
                dest=workspace/str(index)
                extract_archive(frozen,dest,max_bytes=MAX_BYTES-actual_total,max_file_bytes=MAX_FILE_BYTES,max_files=MAX_FILES-actual_count,cancel_check=cancel_check)
                actual=0
                for item in dest.rglob('*'):
                    resources.validate(item)
                    if item.is_file():
                        relative=safe_member(item.relative_to(dest).as_posix())
                        key=relative.as_posix().casefold()
                        if merge_members:
                            if key in paths:raise ValueError('多包路径重名，未覆盖：'+str(relative))
                            parents={p.as_posix().casefold() for p in relative.parents if p.parts}
                            if key in directories or parents & paths:raise ValueError('多包文件与目录冲突：'+str(relative))
                            paths.add(key);directories.update(parents)
                        size=item.stat().st_size
                        actual+=size;actual_total+=size;actual_count+=1
                        if size>MAX_FILE_BYTES or actual_total>MAX_BYTES or actual_count>MAX_FILES:raise ValueError('实际内容超过限额')
                        if actual>MAX_BYTES:raise ValueError('实际解包内容超过限额')
                        if platform.lower()=='steam':files.append((item,Path(item.relative_to(dest))))
                if platform.lower()!='steam':files.append((frozen,Path(storage_name(frozen,cancel_check))))
        if len({relative.as_posix().casefold() for item,relative in files})!=len(files):raise ValueError('来源包归档路径重名，未覆盖')
        cancel_check()
        yield files
    finally:
        resources.validate(workspace)
        shutil.rmtree(workspace)
