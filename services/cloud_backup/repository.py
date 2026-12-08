"""Drive object and folder identities for SMM. Only marked descendants are admitted."""
from collections import deque
import hashlib
import re
from pathlib import Path

from .assets import DIGEST, FORMAT, KINDS, stable_key
from .cloud_auth import CloudError
from .google_drive import FOLDER, RetryUpload, check_cancel, hashes, verify_remote


def parse_object(row, namespace):
    props = row.get('appProperties') or {}
    if (row.get('trashed') or not row.get('id') or row.get('mimeType') == FOLDER
            or props.get('scope') != 'smm:' + namespace or props.get('version') != str(FORMAT)
            or props.get('type') not in KINDS or not DIGEST.fullmatch(props.get('sha256', ''))
            or not re.fullmatch(r'[0-9]{1,16}', props.get('size', ''))
            or str(row.get('size')) != props['size']
            or stable_key(props['type'], props['sha256']) != props.get('asset')
            or (row.get('sha256Checksum') and row['sha256Checksum'].lower() != props['sha256'])):
        raise CloudError('云端资产身份或大小无效。')
    return props


class Repository:
    def __init__(self, drive, vault, queue, account):
        self.drive = drive
        self.vault = vault
        self.queue = queue
        self.account = account
        self.folders = {}
        self.objects = {}
        self.ids = {}

    def discover(self):
        root = self.drive.root()
        folders, objects, ids = {root: 'root'}, {}, {}
        pending = deque([root])
        prefix = f'smm:{self.drive.namespace}:'
        while pending:
            parents = [pending.popleft() for _ in range(min(30, len(pending)))]
            for row in self.drive.children(parents):
                parent = next((value for value in row.get('parents', ()) if value in folders), None)
                if not parent:
                    continue
                if row.get('mimeType') == FOLDER:
                    folder_id = row['id']
                    marker = (row.get('appProperties') or {}).get('folder', '')
                    mark = marker[len(prefix):] if marker.startswith(prefix) else ''
                    above = folders[parent]
                    valid = ((above == 'root' and mark in KINDS)
                             or (above == 'blob' and mark.startswith('game:'))
                             or (above.startswith('game:') and mark.startswith('mod:')))
                    if valid and folder_id not in folders:
                        folders[folder_id] = mark
                        pending.append(folder_id)
                    continue
                try:
                    props = parse_object(row, self.drive.namespace)
                except CloudError:
                    continue
                if not self._matches_parent(props, folders[parent]):
                    continue
                key = props['asset']
                if key in objects and objects[key]['id'] != row['id']:
                    raise CloudError('SMM 云端目录中发现同一资产的重复对象。')
                objects[key] = row
                ids[row['id']] = row
        self.folders, self.objects, self.ids = folders, objects, ids
        self.queue.save_folders(self.account, folders)
        return root

    @staticmethod
    def _matches_parent(props, marker):
        kind = props['type']
        if kind == 'blob':
            return bool(props.get('owner')) and marker == 'mod:' + props['owner']
        return marker == kind

    def reserve_parent(self, asset):
        drive = self.drive
        root = drive.root()
        label = {'blob': 'Mods', 'metadata': 'Metadata', 'database': 'Database'}
        parent = drive.folder(root, asset.kind, label[asset.kind])
        marker = asset.kind
        if asset.kind == 'blob':
            game = str(asset.app_id)
            parent = drive.folder(parent, 'game:' + game, f'{game}_{asset.game}'[:180])
            marker = 'mod:' + asset.owner
            parent = drive.folder(parent, marker, asset.title[:180] or asset.owner)
        self.folders[parent] = marker
        return parent

    def require_object(self, file_id):
        if file_id not in self.ids:
            raise CloudError('资产不在当前 SMM 云端目录中，请刷新云端资产。')
        row = self.drive.file(file_id)
        props = parse_object(row or {}, self.drive.namespace)
        if not any(self._matches_parent(props, self.folders.get(parent, ''))
                   for parent in row.get('parents', ())):
            raise CloudError('云端资产已移动或身份不匹配。')
        if props['asset'] != self.ids[file_id]['appProperties']['asset']:
            raise CloudError('云端资产已变更。')
        return row, props

    def publish(self, asset):
        local = Path(asset.path)
        before = local.stat()
        if hashes(local, self.drive.cancelled) != (asset.size, asset.sha, asset.md5):
            raise CloudError('本地资产已变化，请重新选择备份范围。')
        task = self.queue.status(self.account, asset.key)
        for key in asset.dependencies:
            if key not in self.objects:
                raise CloudError('部分资源尚未完成上传。请先重试失败的文件。')
        props = asset.properties(self.drive.namespace)
        file_id = task['file_id']
        stored = self.objects.get(asset.key)
        row = self.drive.file(stored['id']) if stored else self.drive.file(file_id) if file_id else None
        if row and row.get('trashed'):
            row, file_id = None, ''
        if row:
            previous = parse_object(row, self.drive.namespace)
            parent = next((value for value in row.get('parents', ())
                           if self._matches_parent(previous, self.folders.get(value, ''))), None)
            if parent is None and task['parent'] in row.get('parents', ()):
                # The persisted parent must resolve through the current marked hierarchy.
                self.discover()
                parent = next((value for value in row.get('parents', ())
                               if self._matches_parent(previous, self.folders.get(value, ''))), None)
            if parent is None or previous['asset'] != asset.key:
                raise CloudError('云端对象不在可信目录中，或内容身份不符。')
            verify_remote(row, previous, parent, asset.md5)
            file_id = row['id']
        else:
            parent = self.reserve_parent(asset)
            if not file_id or task['progress'] == asset.size and task['status'] == 'done':
                file_id = self.drive.reserve_id()
            if task['parent'] and parent != task['parent']:
                file_id = self.drive.reserve_id()
            self.queue.status(self.account, asset.key, file_id=file_id, parent=parent)
            session_key = 'upload:' + hashlib.sha256(f'{self.account}:{file_id}'.encode()).hexdigest()

            def persist(url):
                self.vault.update(session_key, url)

            mime = 'application/json' if asset.kind == 'metadata' else 'application/octet-stream'
            metadata = {'name': asset.name, 'mimeType': mime, 'parents': [parent], 'appProperties': props}
            for attempt in range(2):
                session = self.vault.load().get(session_key)
                try:
                    row = self.drive.upload(
                        local, metadata, file_id, session, persist,
                        lambda offset: self.queue.status(self.account, asset.key, progress=offset),
                    )
                    break
                except RetryUpload:
                    if attempt:
                        raise
                    check_cancel(self.drive.cancelled)
            if row.get('id') != file_id:
                raise CloudError('上传返回的云端文件 ID 与预留 ID 不符。')
            verify_remote(row, props, parent, asset.md5)
        after = local.stat()
        if (after.st_size, after.st_mtime_ns) != (before.st_size, before.st_mtime_ns):
            raise CloudError('上传期间本地资产已变化。')
        self.queue.status(self.account, asset.key, status='done', progress=asset.size,
                          error='', file_id=file_id, parent=parent)
        if 'upload:' + hashlib.sha256(f'{self.account}:{file_id}'.encode()).hexdigest() in self.vault.load():
            self.vault.update('upload:' + hashlib.sha256(f'{self.account}:{file_id}'.encode()).hexdigest(), None)
        self.objects[asset.key] = row
        self.ids[file_id] = row
        return row

    def fetch(self, file_id, path, progress=lambda _: None):
        _, props = self.require_object(file_id)
        self.drive.download(file_id, path, props, progress)
        return props

