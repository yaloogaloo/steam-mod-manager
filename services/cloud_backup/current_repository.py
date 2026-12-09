"""Drive operations for the single authoritative asset and its mutable mod.json."""

import hashlib
from pathlib import Path

from .assets import json_bytes
from .google_drive import hashes
from .repository_v2 import GameRepository, TransferError


class CurrentRepository(GameRepository):
    def _directory(self, game, mod, *, create):
        parent = self._parent(game, mod_uuid=mod, kind='mod', create=create)
        return self._folder(parent, 'current-assets', 'Current Asset', create=create)

    def read_current(self, game, mod):
        try:
            directory = self._directory(game, mod, create=False)
        except TransferError as exc:
            if exc.code == 'REMOTE_OBJECT_MISSING':
                return None, None
            raise
        matches = self._find(directory, 'pointer', 'mod.json')
        if len(matches) > 1:
            raise TransferError('云端存在多个当前资产清单。')
        if not matches:
            return None, None
        pointer_id = matches[0]['id']
        return pointer_id, self._get_json(pointer_id, 'current', directory, game, mod)

    def _verify_sha256(self, row, props):
        self._verify_bytes(row, props, allow_readback=False)
        if not row.get('sha256Checksum'):
            with self._temporary() as temp:
                self._download(row['id'], Path(temp) / 'sha256', props)

    def reuse_verified_current(self, game, mod, *, sha256, size, archive_format):
        """Adopt an existing current object only when it matches the local bytes."""
        _, body = self.read_current(game, mod)
        if body is None:
            return None
        ref = body.get('asset') or {}
        if (ref.get('sha256'), ref.get('size'), ref.get('format')) != (sha256, size, archive_format):
            raise TransferError('已存在内容不同的云端正式资产，保留双方内容。', code='CURRENT_CONFLICT')
        row, actual = self._check_blob(game, mod, ref, 'archive')
        self._verify_sha256(row, actual)
        return body

    def publish_blob(self, game, mod, path, *, kind='archive', existing_backup=False):
        size, sha256, md5 = hashes(path, self.drive.cancelled)
        props = self._properties(kind, game, mod, size=size, sha256=sha256, md5=md5)
        ref = {'sha256': sha256, 'size': size, 'md5': md5, 'storage': 'current'}
        if existing_backup and kind == 'archive':
            try:
                parent = self._parent(game, mod_uuid=mod, kind='archive', create=False)
            except TransferError as exc:
                if exc.code != 'REMOTE_OBJECT_MISSING':
                    raise
            else:
                matches = self._find(parent, 'asset', props['asset'])
                if len(matches) == 1:
                    row, actual = self._read_row(matches[0]['id'], kind, parent, game, mod, expected=props)
                    self._verify_sha256(row, actual)
                    return dict(ref, id=row['id'], storage='legacy')
        directory = self._directory(game, mod, create=True)
        suffix = '.zip' if kind == 'archive' else '.image'
        file_id = self._publish(path, kind, game, mod, directory, props,
                                lambda: None, lambda _: None, display_name=sha256 + suffix)
        row, actual = self._read_row(file_id, kind, directory, game, mod, expected=props)
        self._verify_sha256(row, actual)
        return dict(ref, id=file_id)

    def put_current(self, game, mod, body, *, previous):
        directory = self._directory(game, mod, create=True)
        pointer_id, observed = self.read_current(game, mod)
        if observed == body:
            return pointer_id
        if observed != previous:
            raise TransferError('远端当前资产已被其他操作修改，请重新核对。', code='CURRENT_CONFLICT')
        data = json_bytes(body)
        from .repository_v2 import METADATA_LIMIT
        if len(data) > METADATA_LIMIT:
            raise TransferError('当前资产清单超出写入限制。')
        props = self._properties('current', game, mod, size=len(data),
                                 sha256=hashlib.sha256(data).hexdigest(),
                                 md5=hashlib.md5(data, usedforsecurity=False).hexdigest())
        if pointer_id:
            result = self._call(self.drive.replace_json, pointer_id, data, dict(props, pointer='mod.json'))
            if result['id'] != pointer_id:
                raise TransferError('当前资产清单 ID 发生变化。')
        else:
            # Reserving an ID before sending makes a lost response repeatable.
            key = 'current-pointer:' + props['asset']
            saved = self.journal(key) or {}
            pointer_id = saved.get('id') or self._call(self.drive.reserve_id)
            self.journal(key, {'id': pointer_id})
            metadata = {'name': 'mod.json', 'mimeType': 'application/json', 'parents': [directory],
                        'appProperties': dict(props, pointer='mod.json')}
            with self._temporary() as temp:
                path = Path(temp) / 'mod.json'
                path.write_bytes(data)
                result = self._call(self.drive.upload, path, metadata, pointer_id, None,
                                    lambda _: None, lambda _: None)
            if result.get('id') != pointer_id:
                raise TransferError('创建的当前资产清单 ID 不符。')
        if self.read_current(game, mod) != (pointer_id, body):
            raise TransferError('当前资产清单读回校验失败。')
        return pointer_id

    def _check_blob(self, game, mod, ref, kind):
        parent = (self._parent(game, mod_uuid=mod, kind='archive', create=False)
                  if ref['storage'] == 'legacy' else self._directory(game, mod, create=False))
        props = self._properties(kind, game, mod, size=ref['size'], sha256=ref['sha256'], md5=ref['md5'])
        return self._read_row(ref['id'], kind, parent, game, mod, expected=props)

    def fetch_current_blob(self, game, mod, ref, partial):
        _, props = self._check_blob(game, mod, ref, 'archive')
        if hasattr(self.drive, 'download_resumable'):
            self._call(self.drive.download_resumable, ref['id'], partial, props)
        else:
            self._download(ref['id'], partial, props)

    def retire_blob(self, game, mod, ref, *, kind='archive'):
        _, current = self.read_current(game, mod)
        if not current or any(
            item and item.get('id') == ref['id'] for item in (current.get('asset'), current.get('cover'))
        ):
            return False
        try:
            self._check_blob(game, mod, ref, kind)
        except TransferError as exc:
            if exc.code == 'REMOTE_OBJECT_MISSING':
                return True
            raise
        if kind == 'archive' and ref['storage'] == 'legacy':
            try:
                receipts = self._parent(game, mod_uuid=mod, kind='receipt', create=False)
            except TransferError as exc:
                if exc.code != 'REMOTE_OBJECT_MISSING':
                    raise
            else:
                for row in self._find(receipts, 'type', 'receipt'):
                    if (row.get('appProperties') or {}).get('scope') != self.scope:
                        continue
                    receipt = self._get_json(row['id'], 'receipt', receipts, game, mod)
                    archive = receipt.get('archive')
                    if not isinstance(archive, dict) or not archive.get('id'):
                        raise TransferError('发现无法核实的历史归档引用，保留旧对象。')
                    if archive['id'] == ref['id']:
                        return False
        self._call(self.drive.delete_file, ref['id'])
        return True
