"""Optional exclusive-archive cleanup around the existing registration service.

CAS and external backups are never garbage-collected here. A same-volume
quarantine and durable journal preserve an explicit recovery path on failure.
"""
import json
import logging
import os
import uuid
from pathlib import Path

from services.business_resources import checked_resource_path
from services.file_ops import ArchiveTreeLocked, remove_directory_tree

logger = logging.getLogger(__name__)


def exclusive_archive(db, resources, mod_id):
    from services.path_lifecycle import resolve_managed_folder
    if resources.db is not db:
        raise PermissionError('当前库和这份登记不是同一套数据，不能删除文件')
    row = db.get_mod_backup_row(mod_id) or {}
    status = db._conn.execute('SELECT deploy_status FROM mods WHERE mod_id=?', (mod_id,)).fetchone()
    if not status or status[0] != 'not_deployed':
        raise PermissionError('仅未部署的 Mod 可以删除本地副本')
    root = resources.path('mod')
    path = resolve_managed_folder(row.get('internal_id', ''), library_root=root, db=db).path
    if path is None:
        raise PermissionError('找不到只属于这个 Mod 的本地目录，不能删除文件')
    path = checked_resource_path(root, path)
    if path == root or len(path.relative_to(root).parts) < 2:
        raise PermissionError('不能删除整个资源库或游戏的公共目录')
    if path.name == '.smm-unregister':
        raise PermissionError('不能删除注销恢复目录')
    for other in db._conn.execute('SELECT mod_id,last_known_path,cover_path,backup_cover_path,backup_offline_path,deploy_path FROM mods'):
        other = dict(other)
        if str(other.get('mod_id')) == str(mod_id):
            continue
        for key in ('last_known_path', 'cover_path', 'backup_cover_path', 'backup_offline_path', 'deploy_path'):
            value = other.get(key)
            if value:
                other_path = Path(value).resolve()
                if other_path.is_relative_to(path) or (key == 'last_known_path' and path.is_relative_to(other_path)):
                    raise PermissionError('这些文件与其他 Mod 共享，不能删除')
    for game in db.list_games():
        config = db.get_game_deploy_config(game.app_id)
        for raw in (config.install_path, config.mod_path, config.workshop_path):
            if raw:
                target = Path(raw).resolve()
                if path.is_relative_to(target) or target.is_relative_to(path):
                    raise PermissionError('这个目录和游戏或创意工坊目录重叠，不能删除')
    files = []
    for item in path.rglob('*'):
        checked_resource_path(root, item)
        if item.name == 'metadata.json' and item.parent.name == '.info' and item.parent.parent != path:
            raise PermissionError('这个目录里还包含另一个 Mod，不能整份删除')
        if item.is_file():
            if item.stat().st_nlink > 1:
                raise PermissionError('这些文件与其他内容共享链接，不能删除')
            files.append(item)
    return path, files


def remove_with_archive(service, resources, mod_id):
    db = service._database()
    with db._lock:
        path, files = exclusive_archive(db, resources, mod_id)
        from services.mutation_context import assert_mutation_allowed
        assert_mutation_allowed(path)
        # Opening all files without sharing on Windows rejects occupied inputs
        # before moving anything. Handles are released before the directory move.
        if os.name == 'nt':
            import ctypes
            from ctypes import wintypes
            kernel = ctypes.WinDLL('kernel32', use_last_error=True)
            create = kernel.CreateFileW
            create.argtypes = [wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD,
                               wintypes.LPVOID, wintypes.DWORD, wintypes.DWORD, wintypes.HANDLE]
            create.restype = wintypes.HANDLE
            kernel.CloseHandle.argtypes = [wintypes.HANDLE]
            handles = []
            try:
                for item in files:
                    handle = create(str(item), 0x80000000, 0, None, 3, 0, None)
                    if handle == ctypes.c_void_p(-1).value:
                        raise ArchiveTreeLocked(item, OSError(ctypes.get_last_error(), 'locked'))
                    handles.append(handle)
            finally:
                for handle in handles:
                    kernel.CloseHandle(handle)
        base = resources.path('mod/.smm-unregister') / uuid.uuid4().hex
        base.mkdir(parents=True)
        staged = base / 'archive'
        journal = base / 'operation.json'
        record = {'mod_pk': str(mod_id), 'internal_id': (db.get_mod_backup_row(mod_id) or {})['internal_id'], 'original': str(path), 'staged': str(staged),
                  'files': [str(f.relative_to(path)) for f in files], 'state': 'prepared'}
        def persist(state):
            record['state'] = state
            pending = journal.with_suffix('.tmp')
            with pending.open('w', encoding='utf-8') as stream:
                json.dump(record, stream, ensure_ascii=False, indent=2)
                stream.flush()
                os.fsync(stream.fileno())
            pending.replace(journal)
        persist('prepared')
        path.rename(staged)
        try:
            persist('staged')
            result = service.remove_mod_registration(mod_id)
            if not result.success:
                raise RuntimeError(result.error)
        except Exception:
            db._conn.rollback()
            try:
                staged.rename(path)
            except OSError as restore_error:
                raise RuntimeError('数据库注销失败；归档恢复受阻，文件保留于 '+str(staged)+'；恢复记录：'+str(journal)) from restore_error
            persist('rolled-back')
            raise
        try:
            persist('registration-removed')
            # Revalidate the actual staged tree immediately before recursive removal.
            checked_resource_path(resources.path('mod'), staged)
            for item in staged.rglob('*'):
                checked_resource_path(resources.path('mod'), item)
            remove_directory_tree(staged)
            persist('complete')
        except ArchiveTreeLocked as exc:
            logger.error('archive cleanup locked after deregistration staged=%s journal=%s', staged, journal)
            raise RuntimeError('登记已注销，但部分本地文件正被其他程序占用，暂时无法删除。剩余文件已隔离保留。请关闭占用该文件的程序后再清理。') from exc
        except Exception as exc:
            logger.error('archive cleanup incomplete staged=%s journal=%s: %s', staged, journal, exc)
            raise RuntimeError('登记已注销，但本地副本没有删干净。剩余文件已隔离保留，请稍后重试。') from exc
        result.filesystem_touched = True
        result.details.update({'removed_files': record['files'], 'journal': str(journal)})
        return result


def recover_pending(service, resources, operation_id):
    """Resume one recorded operation; restore files if registration survived.

    Not a WebChannel file API. Callers supply only the generated operation UUID.
    Repeated calls are safe; no CAS or external resource is ever removed.
    """
    token = uuid.UUID(operation_id).hex
    base = resources.path('mod/.smm-unregister') / token
    journal = checked_resource_path(resources.path('mod'), base / 'operation.json')
    record = json.loads(journal.read_text('utf-8'))
    staged = checked_resource_path(resources.path('mod'), base / 'archive')
    original = checked_resource_path(resources.path('mod'), record['original'])
    db = service._database()
    from services.mutation_context import assert_mutation_allowed
    assert_mutation_allowed(staged, original)
    with db._lock:
        row = db.get_mod_backup_row(record['mod_pk'])
        if row and row['internal_id'] != record['internal_id']:
            raise PermissionError('登记身份已变化，禁止恢复或清理')
        if staged.exists():
            for item in staged.rglob('*'):
                checked_resource_path(resources.path('mod'), item)
            if row:
                if original.exists():
                    raise PermissionError('原归档位置已被占用，保留暂存文件')
                staged.rename(original)
            else:
                remove_directory_tree(staged)
        record['state'] = 'rolled-back' if row else 'complete'
        pending = journal.with_suffix('.tmp')
        with pending.open('w', encoding='utf-8') as stream:
            json.dump(record, stream, ensure_ascii=False, indent=2)
            stream.flush()
            os.fsync(stream.fileno())
        pending.replace(journal)
        return record
