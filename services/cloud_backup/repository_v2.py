"""Immutable ZIPs, Mod receipts and game manifests in an account-scoped Drive tree."""

import hashlib
import json
import os
from pathlib import Path
import re
from tempfile import TemporaryDirectory
import time

from services.mutation_context import assert_mutation_allowed

from .assets import DIGEST, json_bytes, stable_key
from .cloud_auth import CloudAuthRequired, CloudCancelled, CloudError
from .google_drive import Drive, DriveQuota, FOLDER, RetryUpload, _literal, check_cancel, hashes


SCHEMA = 2
METADATA_LIMIT = 64 * 1024 * 1024
PROGRESS_STEP = 8 * 1024 * 1024
MIMES = {'archive': 'application/zip', 'receipt': 'application/json', 'manifest': 'application/json',
         'cover': 'application/octet-stream', 'current': 'application/json'}
FINAL_TASK_STATES = frozenset(('COMPLETED', 'SKIPPED', 'FAILED', 'CANCELLED'))
GOOD_TASK_STATES = frozenset(('COMPLETED', 'SKIPPED'))


class TransferError(CloudError):
    def __init__(self, message, *, code='REMOTE_VERIFY_FAILED', task_id=None):
        super().__init__(message)
        self.code = code
        self.task_id = task_id


class TransferBlocked(TransferError):
    def __init__(self, message, *, code, retry_after=0):
        super().__init__(message, code=code)
        self.retry_after = retry_after


def _digest(value):
    return isinstance(value, str) and DIGEST.fullmatch(value) is not None


def _object_id(value):
    return (isinstance(value, str) and 0 < len(value) <= 250 and value.isascii()
            and all(c.isalnum() or c in '_-:/.' for c in value))


_UNSAFE_DRIVE_CHARS = re.compile(r'[/\\:*?"<>|\x00-\x1f\x7f]+')
_WHITESPACE = re.compile(r'\s+')


def safe_drive_label(text: str, max_len: int = 48) -> str:
    raw = str(text or '')
    cleaned = _UNSAFE_DRIVE_CHARS.sub(' ', raw)
    cleaned = _WHITESPACE.sub(' ', cleaned).strip(' .')
    if max_len > 0 and len(cleaned) > max_len:
        cleaned = cleaned[:max_len].rstrip(' .')
    return cleaned


def _utc_stamp() -> str:
    return time.strftime('%Y%m%d-%H%M%S', time.gmtime())


class GameRepository:
    def __init__(self, drive, vault, account, journal, work):
        if not isinstance(account, str) or not account:
            raise ValueError('account must be the authenticated Drive account key')
        self.drive = drive
        self.vault = vault
        self.account = account
        self.journal = journal
        self.work = Path(work)
        self.scope = 'smm-v2:' + drive.namespace
        if isinstance(drive, Drive):
            drive.respect_retry_after = True

    def _call(self, method, *args, **kwargs):
        try:
            return method(*args, **kwargs)
        except CloudAuthRequired as exc:
            raise TransferBlocked(str(exc), code='AUTH_REQUIRED') from exc
        except DriveQuota as exc:
            raise TransferBlocked(str(exc), code='QUOTA_EXHAUSTED') from exc
        except RetryUpload as exc:
            raise TransferBlocked(str(exc), code=exc.code, retry_after=max(1, exc.retry_after)) from exc

    def _check_cancel(self):
        check_cancel(self.drive.cancelled)

    def _temporary(self):
        assert_mutation_allowed(self.work)
        self.work.mkdir(parents=True, exist_ok=True)
        return TemporaryDirectory(prefix='r-', dir=self.work)

    def _find(self, parent, prop, value, *, folder=False):
        try:
            if isinstance(self.drive, Drive):
                condition = f'{_literal(parent)} in parents and ' + self.drive.property_query(prop, value)
                if folder:
                    condition += f' and mimeType = {_literal(FOLDER)}'
                rows = self.drive.list_files(condition)
            else:
                rows = self.drive.children([parent])
            found = []
            for row in rows:
                self._check_cancel()
                if (not row.get('trashed') and (row.get('appProperties') or {}).get(prop) == value
                        and (row.get('mimeType') == FOLDER) == folder):
                    found.append(row)
            return found
        except CloudAuthRequired as exc:
            raise TransferBlocked(str(exc), code='AUTH_REQUIRED') from exc
        except DriveQuota as exc:
            raise TransferBlocked(str(exc), code='QUOTA_EXHAUSTED') from exc
        except RetryUpload as exc:
            raise TransferBlocked(str(exc), code=exc.code, retry_after=max(1, exc.retry_after)) from exc

    def _folder(self, parent, key, label, *, create):
        marker = f'smm:{self.drive.namespace}:{key}'
        if create:
            file_id = self._call(self.drive.folder, parent, key, label)
        else:
            found = self._find(parent, 'folder', marker, folder=True)
            if not found:
                raise TransferError('云端备份目录缺失。', code='REMOTE_OBJECT_MISSING')
            if len(found) != 1:
                raise TransferError('发现重复的云端目录。')
            file_id = found[0]['id']
        row = self._call(self.drive.file, file_id)
        if not row or row.get('trashed'):
            raise TransferError('云端备份目录缺失。', code='REMOTE_OBJECT_MISSING')
        if row.get('mimeType') != FOLDER or (row.get('appProperties') or {}).get('folder') != marker:
            raise TransferError('云端备份目录的标记错误。')
        if parent == 'root' and parent not in row.get('parents', ()):
            root = self._call(self.drive.file, 'root') or {}
            if root.get('id'):
                parent = root['id']
            elif any(item.get('id') == file_id for item in self._find('root', 'folder', marker, folder=True)):
                return file_id
            else:
                raise TransferError('云端备份目录已移动。')
        if row.get('parents') != [parent]:
            raise TransferError('云端备份目录已移动。')
        return file_id

    def _account_label(self) -> str:
        return f'Account--{self.account[:8]}'

    @staticmethod
    def _game_label(game_key: str, game_name: str = '') -> str:
        base = game_key.replace(':', '-')
        safe = safe_drive_label(game_name)
        return f'{base}--{safe}' if safe else base

    @staticmethod
    def _mod_label(mod_uuid: str, mod_name: str = '') -> str:
        safe = safe_drive_label(mod_name)
        return f'{safe}--{mod_uuid[:8]}' if safe else mod_uuid

    def _parent(self, game_key, *, mod_uuid=None, kind, create, game_name='', mod_name=''):
        root_name = 'SMM' if self.drive.namespace == 'production' else 'SMM-' + self.drive.namespace
        root = self._folder('root', 'root', root_name, create=create)
        versioned = self._folder(root, 'v2', 'Game Backups', create=create)
        account = self._folder(versioned, 'a:' + stable_key(self.account), self._account_label(), create=create)
        game = self._folder(account, 'g:' + stable_key(game_key), self._game_label(game_key, game_name), create=create)
        if kind == 'game':
            return game
        if kind == 'manifest':
            return self._folder(game, 'manifests', 'Batches', create=create)
        if kind not in ('mod', 'archive', 'receipt') or not mod_uuid:
            raise ValueError('archive and receipt objects need a Mod')
        mods = self._folder(game, 'mods', 'Mods', create=create)
        mod = self._folder(mods, 'm:' + stable_key(mod_uuid), self._mod_label(mod_uuid, mod_name), create=create)
        if kind == 'mod':
            return mod
        return self._folder(mod, kind, 'Archives' if kind == 'archive' else 'Versions', create=create)

    def _asset(self, kind, game_key, mod_uuid, digest):
        return stable_key(self.scope, self.account, kind, game_key, mod_uuid, digest)

    def _properties(self, kind, game_key, mod_uuid, *, size, sha256, md5):
        return {'scope': self.scope, 'asset': self._asset(kind, game_key, mod_uuid, sha256),
                'type': kind, 'sha256': sha256, 'md5': md5, 'size': str(size)}

    @staticmethod
    def _mime_matches(kind, actual):
        expected = MIMES[kind]
        if actual == expected:
            return True
        if kind == 'cover' and isinstance(actual, str) and actual != FOLDER and actual.startswith('image/'):
            return True
        return False

    def _read_row(self, file_id, kind, parent, game_key, mod_uuid, *, expected=None):
        if not _object_id(file_id):
            raise TransferError('云端文件 ID 无效。')
        row = self._call(self.drive.file, file_id)
        if not row or row.get('trashed'):
            raise TransferError('云端备份对象缺失。', code='REMOTE_OBJECT_MISSING')
        props = row.get('appProperties') or {}
        digest, size, md5 = props.get('sha256'), props.get('size'), props.get('md5')
        if (row.get('id') != file_id or row.get('parents') != [parent] or not self._mime_matches(kind, row.get('mimeType'))
                or props.get('scope') != self.scope or props.get('type') != kind or not _digest(digest)
                or not isinstance(md5, str) or len(md5) != 32 or not all(c in '0123456789abcdef' for c in md5)
                or not isinstance(size, str) or not size.isascii() or not size.isdecimal()
                or not 0 < len(size) <= 16 or int(size) <= 0 or str(row.get('size')) != size
                or props.get('asset') != self._asset(kind, game_key, mod_uuid, digest)
                or expected is not None and props != expected):
            raise TransferError('云端对象的标记、目录、内容身份或大小不符。')
        return row, props

    def _verify_bytes(self, row, props, *, allow_readback=True):
        sha256, md5 = row.get('sha256Checksum'), row.get('md5Checksum')
        if sha256 or md5:
            if (sha256 and (not isinstance(sha256, str) or sha256.lower() != props['sha256'])
                    or md5 and (not isinstance(md5, str) or md5.lower() != props['md5'])):
                raise TransferError('云端文件摘要与封存件不一致。')
        elif allow_readback:
            with self._temporary() as temp:
                path = Path(temp) / 'check'
                self._download(row['id'], path, props)

    def _download(self, file_id, target, props):
        try:
            self._call(self.drive.download, file_id, target, props, lambda _: None)
        except (TransferError, CloudCancelled):
            raise
        except CloudError as exc:
            raise TransferError(str(exc)) from exc
        try:
            if hashes(target, self.drive.cancelled)[:2] != (int(props['size']), props['sha256']):
                raise TransferError('云端读回的大小或 SHA-256 校验失败。')
        except OSError:
            raise TransferError('云端读回文件无法校验。') from None

    def _find_object(self, parent, props, prior):
        rows = self._find(parent, 'asset', props['asset'])
        if len(rows) > 1:
            raise TransferError('云端发现同一备份对象的多个版本副本。')
        known = prior.get('id')
        if known:
            current = self._call(self.drive.file, known)
            if current and not current.get('trashed'):
                if rows and rows[0]['id'] != known:
                    raise TransferError('预留对象与云端发现的对象冲突。')
                return known, known
            if current or prior.get('verified'):
                known = None
        return (rows[0]['id'] if rows else None), known

    def _publish(self, path, kind, game_key, mod_uuid, parent, props, on_verifying, progress, *, display_name=None):
        key = 'v2-object:' + props['asset']
        prior = self.journal(key) or {}
        if prior.get('parent') and prior['parent'] != parent:
            raise TransferError('云端对象意图的目标目录发生变化。')
        found, reserved = self._find_object(parent, props, prior)
        if found:
            file_id = found
        else:
            file_id = reserved or self._call(self.drive.reserve_id)
            if not _object_id(file_id):
                raise TransferError('Google Drive 未提供有效的预留文件 ID。')
            if not reserved:
                self.journal(key, {'id': file_id, 'parent': parent, 'offset': 0, 'verified': False})
            session_key = 'v2-upload:' + stable_key(self.scope, self.account, file_id)
            file_name = display_name or (props['asset'] + ('.zip' if kind == 'archive' else '.json'))
            metadata = {'name': file_name,
                        'mimeType': MIMES[kind], 'parents': [parent], 'appProperties': props}
            last_offset = prior.get('offset', 0) if reserved else 0
            last_write = time.monotonic()

            def confirmed(offset):
                nonlocal last_offset, last_write
                if (abs(offset - last_offset) >= PROGRESS_STEP or time.monotonic() - last_write >= 1
                        or offset == int(props['size']) or offset < last_offset):
                    self.journal(key, {'offset': offset})
                    last_offset, last_write = offset, time.monotonic()
                progress(offset)

            def send():
                return self.drive.upload(
                    path, metadata, file_id, self.vault.load().get(session_key),
                    lambda url: self.vault.update(session_key, url), confirmed,
                )

            for attempt in range(2):
                try:
                    returned = self._call(send)
                    if returned.get('id') != file_id:
                        raise TransferError('上传返回的文件 ID 与预留对象不一致。')
                    break
                except TransferBlocked as exc:
                    if exc.code != 'NETWORK_UNAVAILABLE':
                        raise
                    check = self._call(self.drive.file, file_id)
                    if check and not check.get('trashed'):
                        break
                    if attempt or exc.retry_after > 1:
                        raise
                    for _ in range(4):
                        self._check_cancel()
                        time.sleep(0.25)
        on_verifying()
        row, actual = self._read_row(file_id, kind, parent, game_key, mod_uuid, expected=props)
        self._verify_bytes(row, actual)
        self.journal(key, {'id': file_id, 'parent': parent, 'offset': int(props['size']), 'verified': True})
        session_key = 'v2-upload:' + stable_key(self.scope, self.account, file_id)
        if session_key in self.vault.load():
            self.vault.update(session_key, None)
        return file_id

    def _get_json(self, file_id, kind, parent, game_key, mod_uuid):
        row, props = self._read_row(file_id, kind, parent, game_key, mod_uuid)
        if int(props['size']) > METADATA_LIMIT:
            raise TransferError('云端元数据超过读取限制。')
        self._verify_bytes(row, props, allow_readback=False)
        with self._temporary() as temp:
            path = Path(temp) / 'manifest'
            self._download(file_id, path, props)
            try:
                value = json.loads(path.read_bytes())
            except (ValueError, OSError, RecursionError):
                raise TransferError('云端备份元数据格式无效。') from None
        if (not isinstance(value, dict) or value.get('schema') != SCHEMA or value.get('kind') != kind
                or value.get('account') != self.account or value.get('game_key') != game_key
                or (mod_uuid and value.get('mod_uuid') != mod_uuid)):
            raise TransferError('备份元数据账户、游戏或格式不符。')
        return value

    def _commit_json(self, kind, game_key, mod_uuid, parent, content, *, display_name=None):
        data = json_bytes(content)
        if len(data) > METADATA_LIMIT:
            raise TransferError('云端元数据超过写入限制。')
        with self._temporary() as temp:
            path = Path(temp) / 'commit'
            path.write_bytes(data)
            props = self._properties(kind, game_key, mod_uuid, size=len(data),
                                     sha256=hashlib.sha256(data).hexdigest(),
                                     md5=hashlib.md5(data, usedforsecurity=False).hexdigest())
            file_id = self._publish(path, kind, game_key, mod_uuid, parent, props,
                                    lambda: None, lambda _: None, display_name=display_name)
        if self._get_json(file_id, kind, parent, game_key, mod_uuid) != json.loads(data):
            raise TransferError('远端元数据读回与待提交内容不一致。')
        return file_id

    def publish_mod(self, task, sealed, *, on_remote_verify=lambda: None,
                    on_commit=lambda: None, progress=lambda _: None,
                    game_name='', mod_name=''):
        game_key, mod_uuid, source_revision = (task[key] for key in ('game_key', 'mod_uuid', 'source_revision'))
        game_name = game_name or task.get('game_name', '')
        mod_name = mod_name or task.get('mod_name', '')
        if ((game_key, mod_uuid, source_revision) != (sealed.game_key, sealed.mod_uuid, sealed.source_revision)
                or not isinstance(sealed.manifest, dict)):
            raise TransferError('本地封存件身份与 Mod 任务不符。', code='VERIFY_FAILED')
        try:
            stamp = sealed.path.stat()
            size, sha256, md5 = hashes(sealed.path, self.drive.cancelled)
        except OSError:
            raise TransferError('本地封存件已丢失或不可读。', code='VERIFY_FAILED') from None
        if (size, sha256) != (sealed.archive_bytes, sealed.archive_sha256):
            raise TransferError('本地封存件已损坏或发生变化。', code='VERIFY_FAILED')
        parent = self._parent(game_key, mod_uuid=mod_uuid, kind='archive', create=True,
                              game_name=game_name, mod_name=mod_name)
        props = self._properties('archive', game_key, mod_uuid, size=size, sha256=sha256, md5=md5)
        archive_label = safe_drive_label(mod_name or mod_uuid, 36) or mod_uuid[:36]
        archive_name = f'{archive_label}--{sha256[:12]}.zip'
        archive_id = self._publish(sealed.path, 'archive', game_key, mod_uuid, parent, props,
                                   on_remote_verify, progress, display_name=archive_name)
        try:
            after = sealed.path.stat()
        except OSError:
            raise TransferError('上传期间本地封存件已丢失。', code='VERIFY_FAILED') from None
        if (stamp.st_dev, stamp.st_ino, stamp.st_size, stamp.st_mtime_ns, stamp.st_ctime_ns) != (
                after.st_dev, after.st_ino, after.st_size, after.st_mtime_ns, after.st_ctime_ns):
            raise TransferError('上传期间本地封存件发生变化。', code='VERIFY_FAILED')
        on_commit()
        receipt = {'schema': SCHEMA, 'kind': 'receipt', 'account': self.account, 'game_key': game_key,
                   'mod_uuid': mod_uuid, 'source_revision': source_revision,
                   'archive': {'id': archive_id, 'sha256': sha256, 'size': size, 'md5': md5,
                               'source_bytes': sealed.source_bytes, 'member_count': sealed.member_count,
                               'format_version': sealed.archive_format_version, 'manifest': sealed.manifest}}
        directory = self._parent(game_key, mod_uuid=mod_uuid, kind='receipt', create=True,
                                 game_name=game_name, mod_name=mod_name)
        rev8 = (source_revision or sha256)[:8]
        receipt_name = f'v-{_utc_stamp()}--{rev8}.json'
        receipt_id = self._commit_json('receipt', game_key, mod_uuid, directory, receipt,
                                       display_name=receipt_name)
        return {'receipt_id': receipt_id, 'archive_id': archive_id, 'receipt': receipt}

    def _verify_receipt(self, game_key, mod_uuid, receipt_id):
        directory = self._parent(game_key, mod_uuid=mod_uuid, kind='receipt', create=False)
        receipt = self._get_json(receipt_id, 'receipt', directory, game_key, mod_uuid)
        archive = receipt.get('archive')
        if (not isinstance(archive, dict) or not isinstance(archive.get('manifest'), dict)
                or not _digest(archive.get('sha256')) or not isinstance(archive.get('md5'), str)
                or type(archive.get('size')) is not int or archive['size'] <= 0
                or not _object_id(archive.get('id')) or not isinstance(receipt.get('source_revision'), str)):
            raise TransferError('Mod receipt 的归档引用无效。')
        parent = self._parent(game_key, mod_uuid=mod_uuid, kind='archive', create=False)
        props = self._properties('archive', game_key, mod_uuid, size=archive['size'],
                                 sha256=archive['sha256'], md5=archive['md5'])
        row, props = self._read_row(archive['id'], 'archive', parent, game_key, mod_uuid, expected=props)
        self._verify_bytes(row, props)
        return receipt, props

    def _manifest_items(self, game_key, tasks):
        result, seen = [], set()
        for task in tasks:
            status, mod_uuid, task_id = (task[key] for key in ('task_state', 'mod_uuid', 'task_id'))
            if task.get('game_key', game_key) != game_key or mod_uuid in seen or status not in FINAL_TASK_STATES:
                raise TransferError('游戏清单含有重复、跨游戏或未终结的 Mod。')
            seen.add(mod_uuid)
            entry = {'task_id': task_id, 'mod_uuid': mod_uuid, 'task_state': status,
                     'source_revision': task['source_revision']}
            if status in GOOD_TASK_STATES:
                receipt_id = task.get('version_ref')
                try:
                    receipt, _ = self._verify_receipt(game_key, mod_uuid, receipt_id)
                    if (receipt['source_revision'] != task['source_revision']
                            or receipt['archive']['sha256'] != task.get('content_sha256')):
                        raise TransferError('Mod receipt 与任务来源或归档摘要不符。')
                except TransferBlocked:
                    raise
                except TransferError as exc:
                    raise TransferError(str(exc), code=exc.code, task_id=task_id) from exc
                entry.update(version_ref=receipt_id, content_sha256=task['content_sha256'])
            else:
                entry['error_code'] = task.get('error_code') or ''
            result.append(entry)
        return sorted(result, key=lambda entry: entry['task_id'])

    def publish_manifest(self, batch, tasks, *, game_name=''):
        game_key = batch['game_key']
        game_name = game_name or batch.get('game_name', '')
        if batch.get('account_key', self.account) != self.account:
            raise TransferError('游戏批次的账户不匹配。')
        content = {'schema': SCHEMA, 'kind': 'manifest', 'account': self.account, 'game_key': game_key,
                   'batch_id': batch['batch_id'], 'tasks': self._manifest_items(game_key, tasks)}
        directory = self._parent(game_key, kind='manifest', create=True, game_name=game_name)
        manifest_name = f"batch-{_utc_stamp()}--{str(batch['batch_id'])[:8]}.json"
        return self._commit_json('manifest', game_key, None, directory, content, display_name=manifest_name)

    def list_manifests(self, game_key):
        """Return cloud history objects. Call read_manifest to establish recoverability."""
        try:
            directory = self._parent(game_key, kind='manifest', create=False)
        except TransferError as exc:
            if exc.code == 'REMOTE_OBJECT_MISSING':
                return []
            raise
        rows = self._find(directory, 'type', 'manifest')
        return [row for row in rows if (row.get('appProperties') or {}).get('scope') == self.scope]

    def read_manifest(self, game_key, file_id):
        directory = self._parent(game_key, kind='manifest', create=False)
        value = self._get_json(file_id, 'manifest', directory, game_key, None)
        try:
            tasks = value['tasks']
            if not isinstance(tasks, list) or not _object_id(value.get('batch_id')):
                raise TransferError('游戏清单内容无效。')
            if self._manifest_items(game_key, tasks) != tasks:
                raise TransferError('游戏清单格式不一致。')
        except (KeyError, TypeError, ValueError):
            raise TransferError('游戏清单内容无效。') from None
        return value

    def download_version(self, game_key, mod_uuid, receipt_id, target):
        receipt, props = self._verify_receipt(game_key, mod_uuid, receipt_id)
        target = Path(target)
        assert_mutation_allowed(target)
        target.parent.mkdir(parents=True, exist_ok=True)
        if target.exists():
            raise FileExistsError(target)
        with TemporaryDirectory(prefix='z-', dir=target.parent) as temp:
            local = Path(temp) / 'download'
            self._download(receipt['archive']['id'], local, props)
            self._check_cancel()
            if os.name == 'nt':
                local.rename(target)
            else:
                os.link(local, target)
        return receipt

    def _upsert_sidecar(self, parent, filename, kind, content):
        data = json_bytes(content)
        if len(data) > METADATA_LIMIT:
            raise TransferError('云端元数据超过写入限制。')
        digest = hashlib.sha256(data).hexdigest()
        md5 = hashlib.md5(data, usedforsecurity=False).hexdigest()
        existing = [
            row for row in self._find(parent, 'sidecar', filename)
            if (row.get('appProperties') or {}).get('scope') == self.scope
        ]
        for row in existing:
            if (row.get('appProperties') or {}).get('sha256') == digest:
                return {'file_id': row['id'], 'created': False, 'updated': False, 'name': filename}
        props = {
            'scope': self.scope,
            'type': kind,
            'sidecar': filename,
            'sha256': digest,
            'md5': md5,
            'size': str(len(data)),
        }
        file_id = self._call(self.drive.reserve_id)
        if not _object_id(file_id):
            raise TransferError('Google Drive 未提供有效的预留文件 ID。')
        metadata = {
            'name': filename,
            'mimeType': 'application/json',
            'parents': [parent],
            'appProperties': props,
        }
        with self._temporary() as temp:
            path = Path(temp) / filename
            path.write_bytes(data)
            returned = self._call(
                self.drive.upload, path, metadata, file_id, None, lambda _: None, lambda _: None
            )
        if returned.get('id') != file_id:
            raise TransferError('上传返回的文件 ID 与预留对象不一致。')
        for old in existing:
            if old['id'] != file_id:
                self._call(self.drive.delete_file, old['id'])
        return {'file_id': file_id, 'created': not existing, 'updated': bool(existing), 'name': filename}

    def upsert_game_metadata(self, game_key, *, game_name='', app_id=None, extra=None):
        parent = self._parent(game_key, kind='game', create=True, game_name=game_name)
        content = {
            'schema': SCHEMA,
            'kind': 'game_meta',
            'account': self.account,
            'game_key': game_key,
            'game_name': game_name or '',
            'app_id': app_id,
        }
        if isinstance(extra, dict):
            content.update(extra)
        return self._upsert_sidecar(parent, 'game.json', 'game_meta', content)

    def upsert_mod_metadata(self, game_key, mod_uuid, *, mod_name='', game_name='', app_id=None, extra=None):
        parent = self._parent(game_key, mod_uuid=mod_uuid, kind='mod', create=True,
                              game_name=game_name, mod_name=mod_name)
        content = {
            'schema': SCHEMA,
            'kind': 'mod_meta',
            'account': self.account,
            'game_key': game_key,
            'mod_uuid': mod_uuid,
            'mod_name': mod_name or '',
            'game_name': game_name or '',
            'app_id': app_id,
        }
        if isinstance(extra, dict):
            content.update(extra)
        return self._upsert_sidecar(parent, 'mod.json', 'mod_meta', content)

    def list_batch_manifests(self, game_key):
        return self.list_manifests(game_key)

    def get_batch_manifest(self, file_id, game_key=None):
        if game_key is not None:
            return self.read_manifest(game_key, file_id)
        if not _object_id(file_id):
            raise TransferError('云端文件 ID 无效。')
        row = self._call(self.drive.file, file_id)
        if not row or row.get('trashed'):
            raise TransferError('云端备份对象缺失。', code='REMOTE_OBJECT_MISSING')
        props = row.get('appProperties') or {}
        digest, size = props.get('sha256'), props.get('size')
        if (props.get('scope') != self.scope or props.get('type') != 'manifest'
                or not _digest(digest) or not isinstance(size, str) or not size.isdecimal()
                or int(size) <= 0 or int(size) > METADATA_LIMIT):
            raise TransferError('云端批次清单元数据无效。')
        with self._temporary() as temp:
            path = Path(temp) / 'manifest.json'
            self._download(file_id, path, props)
            try:
                value = json.loads(path.read_bytes())
            except (ValueError, OSError, RecursionError):
                raise TransferError('云端备份元数据格式无效。') from None
        if (not isinstance(value, dict) or value.get('schema') != SCHEMA
                or value.get('kind') != 'manifest' or value.get('account') != self.account
                or not isinstance(value.get('tasks'), list)):
            raise TransferError('备份元数据账户、游戏或格式不符。')
        return value

    def delete_version_if_unreferenced(self, game_key, mod_uuid, receipt_id) -> dict:
        referenced_by = []
        for row in self.list_batch_manifests(game_key):
            manifest = self.get_batch_manifest(row['id'])
            for item in manifest.get('tasks') or ():
                if not isinstance(item, dict):
                    continue
                if item.get('version_ref') == receipt_id or item.get('receipt_id') == receipt_id:
                    referenced_by.append(manifest.get('batch_id') or row['id'])
                    break
        if referenced_by:
            return {'deleted': False, 'code': 'VERSION_REFERENCED', 'referenced_by': referenced_by}

        receipt_dir = self._parent(game_key, mod_uuid=mod_uuid, kind='receipt', create=False)
        receipt = self._get_json(receipt_id, 'receipt', receipt_dir, game_key, mod_uuid)
        archive_id = (receipt.get('archive') or {}).get('id') or ''
        if archive_id:
            from .current_repository import CurrentRepository

            _, current = CurrentRepository(
                self.drive, self.vault, self.account, self.journal, self.work
            ).read_current(game_key, mod_uuid)
            if current and current.get('asset', {}).get('id') == archive_id:
                return {'deleted': False, 'code': 'CURRENT_ASSET_REFERENCED', 'referenced_by': []}

        self._call(self.drive.delete_file, receipt_id)

        archive_still_referenced = False
        if archive_id:
            remaining = [
                row for row in self._find(receipt_dir, 'type', 'receipt')
                if row['id'] != receipt_id and (row.get('appProperties') or {}).get('scope') == self.scope
            ]
            for rem in remaining:
                rem_receipt = self._get_json(rem['id'], 'receipt', receipt_dir, game_key, mod_uuid)
                if (rem_receipt.get('archive') or {}).get('id') == archive_id:
                    archive_still_referenced = True
                    break

        archive_deleted = False
        if archive_id and not archive_still_referenced:
            self._call(self.drive.delete_file, archive_id)
            archive_deleted = True

        return {
            'deleted': True,
            'receipt_id': receipt_id,
            'archive_deleted': archive_deleted,
            'archive_id': archive_id,
        }

    def migrate_game_layout(self, game_key, *, app_id=None, game_name='', mod_names=None, dry_run=False) -> dict:
        mod_names = dict(mod_names or {})
        actions = []
        rollback_actions = []
        created_sidecars = []
        renamed_count = 0
        skipped_count = 0

        try:
            root_name = 'SMM' if self.drive.namespace == 'production' else 'SMM-' + self.drive.namespace
            root_id = self._folder('root', 'root', root_name, create=False)
            v2_id = self._folder(root_id, 'v2', 'Game Backups', create=False)
            account_id = self._folder(v2_id, 'a:' + stable_key(self.account), self._account_label(), create=False)
            game_id = self._folder(account_id, 'g:' + stable_key(game_key),
                                   self._game_label(game_key, game_name), create=False)
        except TransferError as exc:
            if exc.code == 'REMOTE_OBJECT_MISSING':
                return {
                    'game_key': game_key,
                    'dry_run': bool(dry_run),
                    'actions': [],
                    'created_sidecars': [],
                    'renamed_count': 0,
                    'skipped_count': 0,
                    'rollback_plan': {'actions': [], 'created_sidecars': []},
                }
            raise

        candidates = [
            ('account', account_id, self._account_label()),
            ('game', game_id, self._game_label(game_key, game_name)),
        ]

        manifests_found = self._find(game_id, 'folder', f'smm:{self.drive.namespace}:manifests', folder=True)
        if manifests_found:
            candidates.append(('manifests', manifests_found[0]['id'], 'Batches'))

        matched_mods = []
        mods_found = self._find(game_id, 'folder', f'smm:{self.drive.namespace}:mods', folder=True)
        if mods_found:
            mods_id = mods_found[0]['id']
            prefix = f'smm:{self.drive.namespace}:m:'
            mod_by_hash = {stable_key(uid): (uid, name) for uid, name in mod_names.items()}
            for child in self._call(self.drive.children, [mods_id]):
                self._check_cancel()
                if child.get('trashed') or child.get('mimeType') != FOLDER:
                    continue
                marker = (child.get('appProperties') or {}).get('folder') or ''
                if not marker.startswith(prefix):
                    continue
                mod_hash = marker[len(prefix):]
                if mod_hash in mod_by_hash:
                    uid, mname = mod_by_hash[mod_hash]
                    matched_mods.append((uid, mname))
                    candidates.append(('mod', child['id'], self._mod_label(uid, mname)))

        for role, fid, target_name in candidates:
            row = self._call(self.drive.file, fid)
            if not row or row.get('trashed'):
                continue
            old_name = row.get('name') or ''
            if old_name == target_name:
                skipped_count += 1
                actions.append({
                    'file_id': fid,
                    'role': role,
                    'old_name': old_name,
                    'new_name': target_name,
                    'status': 'skipped',
                })
                continue
            if not dry_run:
                self._call(self.drive.rename_file, fid, target_name)
            renamed_count += 1
            entry = {
                'file_id': fid,
                'role': role,
                'old_name': old_name,
                'new_name': target_name,
                'status': 'planned' if dry_run else 'renamed',
            }
            actions.append(entry)
            rollback_actions.append({
                'file_id': fid,
                'role': role,
                'old_name': old_name,
                'new_name': target_name,
            })

        if not dry_run:
            game_meta = self.upsert_game_metadata(game_key, game_name=game_name, app_id=app_id)
            if game_meta.get('created'):
                created_sidecars.append(game_meta['file_id'])
            for uid, mname in matched_mods:
                mod_meta = self.upsert_mod_metadata(
                    game_key, uid, mod_name=mname, game_name=game_name, app_id=app_id
                )
                if mod_meta.get('created'):
                    created_sidecars.append(mod_meta['file_id'])

        rollback_plan = {
            'actions': rollback_actions,
            'created_sidecars': list(created_sidecars),
        }
        return {
            'game_key': game_key,
            'dry_run': bool(dry_run),
            'actions': actions,
            'created_sidecars': list(created_sidecars),
            'renamed_count': renamed_count,
            'skipped_count': skipped_count,
            'rollback_plan': rollback_plan,
        }

    def rollback_layout(self, rollback_plan: dict) -> dict:
        plan = rollback_plan.get('rollback_plan') if isinstance(rollback_plan, dict) and 'rollback_plan' in rollback_plan else rollback_plan
        plan = plan if isinstance(plan, dict) else {}
        restored_count = 0
        deleted_sidecars = 0
        for item in reversed(plan.get('actions') or ()):
            fid = item.get('file_id')
            old_name = item.get('old_name')
            if fid and old_name is not None:
                self._call(self.drive.rename_file, fid, old_name)
                restored_count += 1
        for sidecar_id in plan.get('created_sidecars') or ():
            if sidecar_id:
                self._call(self.drive.delete_file, sidecar_id)
                deleted_sidecars += 1
        return {
            'restored_count': restored_count,
            'deleted_sidecars': deleted_sidecars,
        }
