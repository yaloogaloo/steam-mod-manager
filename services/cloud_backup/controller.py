"""One background worker for OAuth and the durable transfer queue."""
from __future__ import annotations

from dataclasses import replace
import json
import logging
import os
from pathlib import Path
import shutil
from threading import Event, RLock, Thread
from tempfile import TemporaryDirectory
import time
from uuid import uuid4

from services.business_resources import checked_resource_path
from services.mutation_context import assert_mutation_allowed

from .assets import Asset, inventory, prepare_mod, stable_key
from .cloud_auth import (CloudAuthRequired, CloudCancelled, CloudDependencyError, CloudError,
                         CredentialVault, RestoreConflict, authorize)
from .google_drive import check_cancel
from .import_trace import trace
from .queue import Queue, DEFAULTS
from .recovery import materialize_mod, read_mod_manifest, restore_mod, restore_mod_isolated, restore_snapshot, snapshot
from .repository import Repository
from .session import open_drive

log = logging.getLogger(__name__)
PAGE = 60
SIZE_CONFIRM = 1024 ** 3


class Controller:
    def __init__(self, resources, *, launch_browser=None):
        self.resources = resources
        self.db = resources.db
        self.library = resources.path('mod')
        self.data = resources.path('data/cloud-backup')
        self.work = resources.path('_tmp/cloud-backup')
        self.vault = CredentialVault(self.data)
        self.queue = Queue(self.data)
        self.launch_browser = launch_browser or self._system_browser
        self.lock = RLock()
        self.cancel = Event()
        self._preempt_scan = Event()
        self.wake = Event()
        self.closing = Event()
        self.thread = None
        self.operations = []
        self.mods = []
        self.remote = []
        self.quota = {}
        self.user = ''
        self.root_id = ''
        self.account = ''
        self.connection = 'disconnected'
        self.message = ''
        self.plan = None
        self.active = ''
        self.activity = ''
        self.last_scan = 0.0
        self.stop_queue = False
        self.diagnostic = None
        self.restore_output = ''
        self.library_revision = 0
        self.client_configured = False
        try:
            self.client_configured = bool(self.vault.load().get('client'))
        except CloudError as exc:
            self.message = str(exc)

    @staticmethod
    def _system_browser(url):
        try:
            os.startfile(url)
            return True
        except (AttributeError, OSError):
            return False

    def stage1_scheduler(self, *, lease_seconds=30.0):
        """Exercise v2 only in an explicit isolation context.

        The production controller keeps using v1. No v2 publisher is wired.
        """
        if assert_mutation_allowed(self.data, self.db.db_path).mode != 'test':
            raise CloudError('游戏备份调度尚未启用。')
        from .batch_store import BatchStore
        from .scheduler import Scheduler

        self.db.ensure_cloud_game_identity()
        return Scheduler(BatchStore(self.data, self.db.db_path), lease_seconds=lease_seconds)

    def stage23_engine(self, *, drive_factory=None, lease_seconds=30.0):
        """Explicit isolated entry to game backup; the application's v1 worker is separate."""
        from .pipeline import GameBackupEngine

        scheduler = self.stage1_scheduler(lease_seconds=lease_seconds)

        def isolated_drive(account, cancelled):
            drive = open_drive(self.vault, cancelled=cancelled, namespace='stage23-isolated')
            try:
                identity = drive.about()['user']['permissionId']
                client = self.vault.load()['client']['installed']['client_id']
                if not isinstance(identity, str) or not identity or account != stable_key(client, identity):
                    raise CloudAuthRequired('OAuth 账号与该游戏批次不一致。')
                return drive
            except Exception:
                drive.session.close()
                raise

        return GameBackupEngine(scheduler, self.resources, drive_factory or isolated_drive, self.vault)

    def start(self, operation, args=None):
        args = args or {}
        assert_mutation_allowed(self.data, self.work)
        with self.lock:
            if self.closing.is_set():
                raise CloudError('窗口正在关闭。')
            if operation == 'client' and (self.activity == 'client' or any(op == 'client' for op, _ in self.operations)):
                raise CloudError('OAuth 客户端正在校验，请等待本次导入完成。')
            if operation in ('pause', 'cancel'):
                self._pause(args.get('task', ''))
                return
            if len(self.operations) >= 8:
                raise CloudError('云端操作过多，请等当前检查完成。')
            priority = operation in ('client', 'connect', 'authorize', 'disconnect')
            if priority:
                idx = 0
                while idx < len(self.operations) and self.operations[idx][0] in (
                    'client', 'connect', 'authorize', 'disconnect'
                ):
                    idx += 1
                self.operations.insert(idx, (operation, args))
                self._preempt_scan.set()
            else:
                self.operations.append((operation, args))
            if self.thread is None or not self.thread.is_alive():
                self.thread = Thread(target=self._run, name='SMM Drive worker', daemon=False)
                self.thread.start()
            self.wake.set()

    def stop(self):
        self.closing.set()
        self.cancel.set()
        self.wake.set()

    def idle(self, timeout):
        if self.thread:
            self.thread.join(timeout)
        return self.thread is None or not self.thread.is_alive()

    def _pause(self, task):
        if task and task != self.active:
            row = self.queue.status(self.account, task) if self.account else None
            if row and row['status'] == 'queued':
                self.queue.status(self.account, task, status='paused')
        else:
            if self.active:
                self.stop_queue = True
            self.cancel.set()

    def state(self, args):
        if args.get('revision_only') is True:
            return {'library_revision': self.library_revision}
        with self.lock:
            raw_mods, remote = self.mods, self.remote
            prefs = self.queue.prefs() if self.queue.path.is_file() else dict(DEFAULTS)
            tasks = list(reversed(self.queue.rows(self.account))) if self.account else []
            plan = self.plan[1] if self.plan else None
            state = {'connection': self.connection, 'client': self.client_configured,
                     'user': self.user, 'quota': self.quota, 'root_id': self.root_id,
                     'message': self.message, 'activity': self.activity, 'plan': plan,
                     'settings': prefs, 'diagnostic': self.diagnostic,
                     'restore_output': self.restore_output}
        by_owner = {}
        for row in remote:
            if row['kind'] == 'metadata':
                by_owner.setdefault(row['owner'], []).append(row)
        local_ids = {row['id'] for row in raw_mods}
        uploads = {row['asset_key']: row['status'] for row in tasks}
        backup_rows = []
        for local in raw_mods:
            revisions = by_owner.get(local['id'], ())
            match = next((row for row in revisions if row['revision'] == local['fingerprint'] and row['complete']), None)
            state_name = 'complete' if match and not local['missing'] else 'partial' if revisions else 'pending'
            if any(uploads.get(row['key']) in ('queued', 'uploading') for row in revisions):
                state_name = 'partial'
            backup_rows.append(dict(local, cloud=state_name, versions=revisions))
        for owner, items in by_owner.items():
            if owner not in local_ids:
                row = items[0]
                backup_rows.append({'id': owner, 'name': row['name'].removesuffix('.json'), 'game': row.get('game', ''),
                                    'app_id': row['app_id'], 'source': row['source'], 'count': None, 'bytes': None,
                                    'files': [], 'cloud': 'remote', 'versions': items})
        query = str(args.get('search', '')).casefold().strip()
        filters = {key: str(args.get(key, '')) for key in ('app_id', 'source', 'cloud')}
        visible = [row for row in backup_rows
                   if all(not value or str(row[key]) == value for key, value in filters.items())
                   and (not query or any(query in str(value).casefold() for value in
                        (row['name'], row['game'], row['id'], *(item['name'] for item in row['files']))))]
        page = max(0, min(int(args.get('page', 0)), max(0, (len(visible) - 1) // PAGE)))
        task_page = max(0, min(int(args.get('task_page', 0)), max(0, (len(tasks) - 1) // PAGE)))
        state.update({
            'rows': visible[page * PAGE:(page + 1) * PAGE], 'page': page, 'total': len(visible),
            'games': sorted({(row['app_id'], row['game']) for row in backup_rows}, key=lambda item: item[1]),
            'sources': sorted({row['source'] for row in backup_rows if row['source']}),
            'local_count': len(raw_mods), 'complete': sum(row['cloud'] == 'complete' for row in backup_rows),
            'pending': sum(row['status'] in ('queued', 'uploading', 'downloading') for row in tasks),
            'database': [row for row in remote if row['kind'] == 'database'][:PAGE],
            'tasks': [self._public_task(row) for row in tasks[task_page * PAGE:(task_page + 1) * PAGE]],
            'task_page': task_page, 'task_total': len(tasks),
        })
        return state

    @staticmethod
    def _public_task(row):
        payload = json.loads(row['payload'])
        return {field: row[field] for field in ('asset_key', 'status', 'progress', 'error')} | {
            'direction': payload.get('direction', 'upload'), 'name': payload['name'], 'size': payload['size'],
            'can_isolate': row['status'] == 'failed' and row['error'].startswith('恢复冲突：'),
            'file_id': payload.get('id', '') if payload.get('direction') == 'download' else '',
        }

    def _run(self):
        repository = None
        while not self.closing.is_set():
            operation = ''
            try:
                with self.lock:
                    if self.operations:
                        operation, args = self.operations.pop(0)
                        self.cancel.clear()
                        self.activity = operation
                if operation == 'client':
                    repository = self._import_client(args, repository)
                elif operation in ('connect', 'authorize') and 'complete' in args:
                    repository = self._connect_request(operation, args, repository)
                elif operation:
                    repository = self._operation(operation, args, repository)
                elif repository and not self.stop_queue and self._next(repository):
                    continue
                elif repository and not self.plan and time.monotonic() - self.last_scan >= 45 and self.queue.prefs()['automatic']:
                    self.cancel.clear()
                    self._automatic(repository)
                else:
                    self.wake.wait(1)
                    self.wake.clear()
            except CloudCancelled as exc:
                self.message = str(exc)
                if self.connection == 'authorizing':
                    self.connection = 'disconnected'
            except CloudAuthRequired as exc:
                self.connection, self.message = 'expired', str(exc)
                self._close_repository(repository)
                repository = None
            except (CloudError, OSError, ValueError, KeyError, TypeError) as exc:
                self.message = str(exc) if isinstance(exc, CloudError) else '云端操作失败，请检查本地文件或备份清单。'
                if self.connection in ('authorizing', 'connecting'):
                    self.connection = 'disconnected'
            except Exception:
                log.error('SMM cloud worker operation failed (%s)', operation)
                self.message = '云端操作失败，请检查依赖和本地存储。'
                if self.connection in ('authorizing', 'connecting'):
                    self.connection = 'disconnected'
            finally:
                self.activity = ''
                if operation in ('prepare', 'confirm', 'discard') and self.plan is None:
                    self._cleanup_staging()
        for pending, args in self.operations:
            if pending in ('client', 'connect', 'authorize') and 'complete' in args:
                args['complete'](error='窗口关闭，OAuth 请求未执行。', code='oauth_shutdown')
        self.operations.clear()
        self._close_repository(repository)
        self.plan = None
        self._cleanup_staging()

    @staticmethod
    def _close_repository(repository):
        if repository:
            session = repository.drive.session
            session.close()

    def _connect(self, repository, *, cancelled=None, on_phase=lambda _phase: None):
        self.connection = 'connecting'
        drive = open_drive(self.vault, cancelled=cancelled or self._cancelled)
        try:
            about = drive.about()
            info = about['user']
            permission_id = info.get('permissionId')
            if not isinstance(permission_id, str) or not permission_id:
                raise CloudError('Google Drive 未返回有效账号标识。')
            on_phase('drive-identity-verified')
            account = stable_key(self.vault.load()['client']['installed']['client_id'], permission_id)
            opened = Repository(drive, self.vault, self.queue, account)
            root_id = opened.discover()
            self.queue.reset(account)
            self._refresh_remote(opened)
            check_cancel(cancelled or self._cancelled)
            on_phase('drive-api-verified')
        except Exception:
            drive.session.close()
            # Keep a retryable disconnected state if remote discovery itself fails.
            raise
        self._close_repository(repository)
        self.account, self.root_id = account, root_id
        self.user = info.get('emailAddress') or info.get('displayName', '')
        self.quota = about.get('storageQuota', {})
        self.connection = 'connected'
        self.stop_queue = False
        return opened

    def _connect_request(self, operation, args, repository):
        started = time.monotonic()
        request_id = args['request_id']
        complete = args['complete']
        progress = args['progress']
        cancel = args['cancel']

        def cancelled():
            return cancel.is_set() or self.closing.is_set()

        def phase(value):
            trace(request_id, value, 'ok', started=started)
            progress(value)

        phase('connect-request-started')
        self.message = ''
        status = 'disconnected'
        try:
            if cancelled():
                raise CloudCancelled('已取消 Google Drive 连接。')
            if operation == 'authorize' or not self.vault.load().get('authorization'):
                self.connection = 'authorizing'
                authorize(self.vault, self.launch_browser, cancelled, on_phase=phase)
            repository = self._connect(repository, cancelled=cancelled, on_phase=phase)
        except CloudCancelled:
            outcome = {'result': {'status': 'cancelled'}}
        except CloudAuthRequired as exc:
            status = 'expired'
            outcome = {'error': str(exc), 'code': 'authorization_expired'}
        except CloudDependencyError as exc:
            outcome = {'error': str(exc), 'code': 'sdk_missing'}
        except CloudError as exc:
            outcome = {'error': str(exc), 'code': 'connect_failed'}
        except Exception:
            log.error('SMM OAuth connection failed')
            outcome = {'error': 'Google Drive 连接失败。请检查网络后重试。', 'code': 'connect_failed'}
        else:
            repository.drive.cancelled = self._cancelled
            complete(result={'status': 'connected', 'connection': self.connection, 'user': self.user})
            return repository
        self._disconnect(None, local_only=False)
        self.connection = status
        try:
            self._close_repository(repository)
        except Exception:
            log.warning('Drive session did not close cleanly after OAuth request')
        complete(**outcome)
        return None

    def _cancelled(self):
        return self.cancel.is_set() or self.closing.is_set()

    def _import_client(self, args, repository):
        complete = args['complete']
        request_id = args.get('request_id')
        progress = args.get('progress')
        started = time.monotonic()
        saving = None
        expires_at = args.get('expires_at')

        def check_request():
            if self.closing.is_set():
                raise CloudCancelled('窗口正在关闭，OAuth 客户端配置未保存。')
            if expires_at is not None and time.monotonic() >= expires_at:
                raise CloudCancelled('OAuth 客户端导入等待超时，配置未保存。请重试。')

        def on_saving():
            nonlocal saving
            check_request()
            trace(request_id, 'validating', 'ok', started=started)
            saving = time.monotonic()
            trace(request_id, 'saving', 'start')
            if progress is not None:
                progress('saving')

        trace(request_id, 'validating', 'start')
        try:
            check_request()
            changed = self.vault.set_client(args['path'], on_saving=on_saving)
            if not changed:
                trace(request_id, 'validating', 'unchanged', started=started)
            else:
                trace(request_id, 'saving', 'ok', started=saving)
            if changed:
                previous = repository
                repository = None
                self._disconnect(None, local_only=False)
                try:
                    self._close_repository(previous)
                except Exception:
                    log.warning('Previous Drive session did not close cleanly after OAuth client replacement')
            with self.lock:
                self.client_configured = True
                result = {'status': 'imported' if changed else 'unchanged',
                          'client': True, 'connection': self.connection, 'user': self.user}
        except CloudCancelled as exc:
            trace(request_id, 'validating', 'failed', started=started, code='import_expired')
            complete(error=str(exc), code='import_expired')
        except CloudError as exc:
            code = 'vault_write_failed' if saving is not None else 'client_validation_failed'
            trace(request_id, 'saving' if saving is not None else 'validating', 'failed',
                  started=saving if saving is not None else started, code=code)
            complete(error=str(exc), code=code)
        except Exception:
            log.error('SMM OAuth client import failed')
            complete(error='OAuth 客户端导入失败，请检查 SMM 的加密配置存储。', code='import_failed')
        else:
            complete(result=result)
        return repository

    def _operation(self, operation, args, repository):
        self.message = ''
        if operation == 'resume-startup':
            if not repository and self.vault.load().get('authorization'):
                repository = self._connect(repository)
            if self.queue.prefs()['automatic']:
                self._scan()
            return repository
        if operation == 'scan':
            self._scan()
            if not repository and self.vault.load().get('authorization'):
                return self._connect(repository)
            return repository
        if operation in ('connect', 'authorize'):
            if operation == 'authorize' or not self.vault.load().get('authorization'):
                self.connection = 'authorizing'
                authorize(self.vault, self.launch_browser, self._cancelled)
            return self._connect(repository)
        if operation == 'disconnect':
            self._disconnect(repository)
            return None
        if operation == 'theme':
            self.queue.prefs({'light_theme': args.get('light_theme') is True})
            return repository
        if not repository or self.connection != 'connected':
            raise CloudError('请先连接 Google Drive。')
        if operation == 'refresh':
            repository.discover()
            self.quota = repository.drive.about().get('storageQuota', {})
            self._refresh_remote(repository)
            self._scan()
        elif operation == 'prepare':
            self.plan = None
            self._prepare(repository, args)
        elif operation == 'confirm':
            if not self.plan or self.plan[1]['token'] != args.get('token'):
                raise CloudError('备份预检已失效，请重新统计。')
            assets, summary = self.plan
            self.quota = repository.drive.about().get('storageQuota', {})
            summary['available'] = self._available()
            self._enroll(repository, assets, summary)
            self.plan = None
        elif operation == 'discard':
            self.plan = None
            self._cleanup_staging()
        elif operation == 'retry':
            key = args['task']
            row = self.queue.status(self.account, key)
            if not row:
                raise CloudError('传输任务不存在。')
            if row['status'] not in ('failed', 'paused'):
                return repository
            self.queue.status(self.account, key, status='queued', error='')
            self.stop_queue = False
        elif operation == 'download':
            self._enqueue_download(repository, args['id'], isolated=args.get('isolated') is True)
        elif operation == 'policy':
            self._set_policy(args)
        elif operation == 'diagnostic':
            from .diagnostic import run_diagnostic
            self.diagnostic = {'state': 'running'}
            try:
                self.diagnostic = run_diagnostic(self)
            except Exception:
                self.diagnostic = {'state': 'failed'}
                raise
        return repository

    def _disconnect(self, repository, local_only=True):
        if local_only:
            self.vault.disconnect()
        self._close_repository(repository)
        self.connection, self.user, self.account, self.root_id = 'disconnected', '', '', ''
        self.quota, self.remote, self.plan = {}, [], None

    def _scan(self):
        self._preempt_scan.clear()
        try:
            mods = inventory(
                self.db,
                self.library,
                cancelled=lambda: self._cancelled() or self._preempt_scan.is_set(),
            )
        except CloudCancelled:
            if self._preempt_scan.is_set() and not self._cancelled():
                return []
            raise
        with self.lock:
            self.mods = [mod.view() for mod in mods]
        self.last_scan = time.monotonic()
        return mods

    def _refresh_remote(self, repository):
        names = {mod['app_id']: mod['game'] for mod in self.mods}
        if not names:
            with self.db._lock:
                names = {
                    int(row['app_id']): str(row['name'])
                    for row in self.db._conn.execute('SELECT app_id, name FROM games WHERE name IS NOT NULL')
                    if row['app_id'] is not None and row['name']
                }
        objects = []
        for row in repository.objects.values():
            props = row['appProperties']
            if props['type'] == 'blob':
                continue
            app_id = int(props.get('game') or 0)
            objects.append({'id': row['id'], 'key': props['asset'], 'name': row['name'],
                            'kind': props['type'], 'owner': props['owner'], 'source': props['source'],
                            'complete': props.get('complete') == '1',
                            'revision': props['revision'], 'app_id': app_id,
                            'game': names.get(app_id) or props.get('gameName') or (str(app_id) if app_id else '未关联游戏'),
                            'created': row.get('createdTime', ''), 'size': int(props['size'])})
        self.remote = sorted(objects, key=lambda item: item['created'], reverse=True)

    def _stage(self, asset):
        if not asset.staged:
            return asset
        directory = checked_resource_path(self.work, self.work / 'queue')
        path = checked_resource_path(directory, directory / asset.key)
        assert_mutation_allowed(path)
        directory.mkdir(parents=True, exist_ok=True)
        if not path.exists():
            Path(asset.path).replace(path)
        return replace(asset, path=str(path))

    def _prepare(self, repository, args, *, automatic=False):
        scope = args.get('scope')
        if scope not in ('selection', 'game', 'all', 'database', 'metadata'):
            raise CloudError('请选择有效的备份范围。')
        selected = args.get('ids', []) if scope == 'selection' else None
        app_id = int(args['app_id']) if scope == 'game' else None
        prefs = self.queue.prefs()
        types = self._type_catalog()
        assert_mutation_allowed(self.work)
        self.work.mkdir(parents=True, exist_ok=True)
        assets, count, missing, logical = {}, 0, 0, 0
        if scope == 'database':
            with TemporaryDirectory(dir=self.work) as directory:
                asset = self._stage(snapshot(self.resources, Path(directory), self._cancelled))
            assets[asset.key] = asset
        else:
            mods = inventory(self.db, self.library, app_id=app_id, selected=selected, cancelled=self._cancelled)
            if scope == 'all':
                self.mods = [mod.view() for mod in mods]
            for mod in mods:
                check_cancel(self._cancelled)
                missing += len(mod.missing) or int(not mod.archives and not mod.loose)
                if scope != 'metadata' and not mod.archives and not mod.loose:
                    continue
                with TemporaryDirectory(dir=self.work) as directory:
                    prepared = prepare_mod(mod, Path(directory), self.db,
                                           metadata=prefs['metadata'] or scope == 'metadata',
                                           type_name=types.resolve_name(mod.row['app_id'], mod.row['type_id']),
                                           remote_keys=repository.objects if scope == 'metadata' else None,
                                           cancelled=self._cancelled)
                    count += 1
                    logical += sum(item.kind == 'blob' for item in prepared)
                    for item in prepared:
                        assets.setdefault(item.key, self._stage(item))
        self.quota = repository.drive.about().get('storageQuota', {})
        pending = [item for key, item in assets.items() if key not in repository.objects]
        summary = {'token': uuid4().hex, 'mods': count, 'files': logical, 'missing': missing,
                   'existing': len(assets) - len(pending), 'bytes': sum(item.size for item in pending),
                   'available': self._available(), 'scope': scope}
        if not assets:
            self.message = '所选范围没有可备份的本地资产。'
            return
        large = count > 1 and summary['bytes'] >= SIZE_CONFIRM
        if not automatic and (scope in ('all', 'metadata') or large):
            self.plan = (list(assets.values()), summary)
        else:
            self._enroll(repository, assets.values(), summary)

    def _type_catalog(self):
        from services.mod_type_catalog import ModTypeCatalog
        catalog = ModTypeCatalog(self.resources.path('data/mod_types.json'))
        catalog.reload(read_only=True)
        return catalog

    def _available(self):
        if not self.quota or 'limit' not in self.quota:
            return None
        return max(0, int(self.quota['limit']) - int(self.quota.get('usage', 0)))

    def _enroll(self, repository, assets, summary):
        if summary['available'] is not None and summary['bytes'] > summary['available']:
            raise CloudError('云盘可用容量不足，备份未加入队列。')
        self.queue.enroll_all(repository.account, assets)
        self.stop_queue = False
        self.message = '备份任务已加入队列。'

    def _enqueue_download(self, repository, file_id, *, isolated=False):
        row, props = repository.require_object(file_id)
        if props['type'] not in ('metadata', 'database'):
            raise CloudError('请选择 Mod 或数据库恢复点。')
        key = ('download-isolated:' if isolated else 'download:') + props['asset']
        self.queue.download(self.account, key, {'direction': 'download', 'id': file_id,
                                                 'name': row['name'], 'size': int(props['size']),
                                                 'manifest_size': int(props['size']), 'isolated': isolated})
        self.stop_queue = False

    def _next(self, repository):
        task = self.queue.next(self.account)
        if task is None:
            return False
        key = task['asset_key']
        payload = json.loads(task['payload'])
        download = payload.get('direction') == 'download'
        self.active = key
        self.cancel.clear()
        self.queue.status(self.account, key, status='downloading' if download else 'uploading', error='')
        try:
            if download:
                self._download(repository, key, payload)
            else:
                asset = Asset(**payload)
                self._check_upload_path(asset)
                repository.publish(asset)
                if asset.kind in ('metadata', 'database'):
                    self._refresh_remote(repository)
                if asset.staged and asset.key not in self.queue.staged_paths():
                    Path(asset.path).unlink(missing_ok=True)
        except CloudCancelled:
            self.queue.status(self.account, key, status='queued' if self.closing.is_set() else 'paused')
        except CloudAuthRequired:
            self.queue.status(self.account, key, status='queued', error='Google Drive 需要重新授权。')
            raise
        except Exception as exc:
            error = str(exc) if isinstance(exc, CloudError) else '本地文件、版本清单或传输状态不可用。'
            if isinstance(exc, RestoreConflict):
                error = '恢复冲突：' + error
            self.queue.status(self.account, key, status='failed', error=error)
            if not isinstance(exc, (CloudError, ValueError, OSError, KeyError)):
                log.error('SMM cloud transfer failed (%s)', type(exc).__name__)
        finally:
            self.active = ''
        return True

    def _check_upload_path(self, asset):
        root = self.work / 'queue' if asset.staged else self.library
        source = checked_resource_path(root, Path(asset.path))
        if not asset.staged and self.resources.game_target(source):
            raise CloudError('游戏目录不属于云端备份范围。')

    def _download(self, repository, key, payload):
        self.work.mkdir(parents=True, exist_ok=True)
        with TemporaryDirectory(dir=self.work) as directory:
            work = Path(directory)
            path = work / 'object'
            def progress(n):
                self.queue.status(self.account, key, progress=n)
            props = repository.fetch(payload['id'], path, progress)
            if props['type'] == 'database':
                recovery = self.resources.path('_tmp/cloud-recovery') / uuid4().hex
                self.restore_output = str(restore_snapshot(path, recovery, self.db, self._cancelled))
                actual = payload['size']
            elif props['type'] == 'metadata':
                manifest = read_mod_manifest(path, props)
                referenced = {item['sha256']: item['size'] for item in manifest['objects']}
                metadata_size = payload['manifest_size']
                self.queue.download_size(self.account, key, metadata_size + sum(referenced.values()))
                staged = materialize_mod(manifest, repository, work, self._cancelled,
                                         lambda n: progress(metadata_size + n))
                if payload.get('isolated'):
                    recovery = self.resources.path('_tmp/cloud-recovery') / uuid4().hex
                    self.restore_output = str(restore_mod_isolated(recovery, manifest, staged, self._cancelled))
                else:
                    self.restore_output = str(restore_mod(self.resources, manifest, staged, self._cancelled))
                    self.library_revision += 1
                actual = metadata_size + sum(referenced.values())
                self._scan()
            else:
                raise CloudError('云端对象不是可恢复的版本。')
        self.queue.status(self.account, key, progress=actual, status='done')

    def _set_policy(self, args):
        update = {key: bool(args[key]) for key in DEFAULTS if isinstance(args.get(key), bool)}
        old = self.queue.prefs()
        if update.get('automatic') and not old['automatic']:
            mods = self._scan()
            self.queue.observe(self.account, self._observations(mods))
        self.queue.prefs(update)

    @staticmethod
    def _observations(mods):
        return {mod.id: stable_key(mod.fingerprint, mod.row, mod.managed.stat().st_mtime_ns if mod.managed else 0)
                for mod in mods if mod.archives or mod.loose}

    def _automatic(self, repository):
        mods = self._scan()
        observations = self._observations(mods)
        known = self.queue.observe(self.account)
        if known is None:
            self.queue.observe(self.account, observations)
            return
        changed = [key for key, value in observations.items() if known.get(key) != value]
        if changed:
            self._prepare(repository, {'scope': 'selection', 'ids': changed}, automatic=True)
            self.queue.observe(self.account, observations)

    def _cleanup_staging(self):
        try:
            directory = checked_resource_path(self.work, self.work / 'queue')
            if not directory.is_dir() or not self.queue.path.is_file():
                return
            retained = self.queue.staged_paths()
            for item in directory.iterdir():
                if item.is_file() and item.name not in retained:
                    path = checked_resource_path(directory, item)
                    assert_mutation_allowed(path)
                    path.unlink()
        except (OSError, ValueError):
            log.warning('SMM cloud staging cleanup deferred')

