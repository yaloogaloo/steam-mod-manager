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
from .freshness import content_outdated
from .cloud_auth import (CloudAuthRequired, CloudCancelled, CloudDependencyError, CloudError,
                         CredentialVault, RestoreConflict, authorize)
from .google_drive import check_cancel
from .import_trace import trace
from .queue import Queue, DEFAULTS
from .recovery import materialize_mod, read_mod_manifest, restore_mod, restore_mod_isolated, restore_snapshot, snapshot
from .repository import Repository
from .session import open_drive

log = logging.getLogger(__name__)


def public_failure(exc):
    """User-facing cloud message. SQLite text stays in the log."""
    import sqlite3
    if isinstance(exc, sqlite3.Error):
        return '云端备份索引暂时不可用，请重试。'
    text = str(exc).strip()
    lowered = text.casefold()
    if 'no such table' in lowered or 'sqlite' in lowered or 'traceback' in lowered:
        return '云端备份索引暂时不可用，请重试。'
    if isinstance(exc, CloudError):
        return text or '云端操作失败，请重试。'
    return '云端备份状态暂时无法读取。'


def _retry_task_ids(args):
    """Selected failure-list rows. None retries every failed row in the batch."""
    from .batch_store import BatchError

    if 'task_ids' not in args and 'task_id' not in args:
        return None
    raw = args['task_ids'] if 'task_ids' in args else [args.get('task_id')]
    if isinstance(raw, (str, int)):
        raw = [raw]
    if not isinstance(raw, (list, tuple)) or not raw:
        raise BatchError('INVALID_REQUEST')
    try:
        return [int(item) for item in raw]
    except (TypeError, ValueError) as exc:
        raise BatchError('INVALID_REQUEST') from exc


PAGE = 60
MOD_PAGE = 50
SIZE_CONFIRM = 1024 ** 3
_ACTIVE_PHASES = ('SCANNING', 'PACKAGING', 'VERIFYING', 'UPLOADING', 'REMOTE_VERIFYING', 'COMMITTING')
_NON_FINAL_BATCH_STATES = ('QUEUED', 'RUNNING', 'PAUSING', 'PAUSED', 'BLOCKED')
_DISPLAY_STAGE = {
    'PENDING': 'WAITING',
    'SCANNING': 'SCANNING',
    'PACKAGING': 'ARCHIVING',
    'VERIFYING': 'HASHING',
    'UPLOADING': 'UPLOADING',
    'REMOTE_VERIFYING': 'VERIFYING',
    'COMMITTING': 'COMMITTING',
    'COMPLETED': 'COMPLETED',
    'SKIPPED': 'SKIPPED',
    'FAILED': 'FAILED',
    'PAUSED': 'PAUSED',
    'CANCELLED': 'CANCELLED',
}


class Controller:
    def __init__(self, resources, *, launch_browser=None, v2_enabled=None, v2_drive_factory=None):
        self.resources = resources
        self.db = resources.db
        self.library = resources.path('mod')
        self.data = resources.path('data/cloud-backup')
        self.work = resources.path('_tmp/cloud-backup')
        self.vault = CredentialVault(self.data)
        from .current_assets import CurrentAssets
        from .current_index import ensure as ensure_current_schema
        self.current_assets = CurrentAssets(
            self.db, self.library, resources.path('_tmp/cloud-assets'),
            self.vault, self._current_account,
        )
        ensure_current_schema(self.db)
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
        self.v2_enabled = True if v2_enabled is None else bool(v2_enabled)
        self._ensure_batch_schema()
        self._v2_drive_factory = v2_drive_factory
        self._v2_engine_inst = None
        self._v2_reconciled = False
        self._v2_worker = None
        self._v2_wake = Event()
        self._v2_ops = []
        self._v2_speed = {'task_id': None, 'bytes': 0, 'ts': 0.0, 'bps': 0.0}
        self._v2_history = {}
        self._v2_selected_batch = ''
        self._v2_error = ''
        self._v2_error_game_key = ''
        self._v2_errors = {}
        self._v2_last_restore = None
        try:
            self.client_configured = bool(self.vault.load().get('client'))
        except CloudError as exc:
            self.message = str(exc)

    def _ensure_batch_schema(self):
        """Open the v2 scheduler database so its batch tables exist before the first query."""
        if not self._v2_active():
            return
        try:
            from .batch_store import BatchStore
            BatchStore(self.data, self.db.db_path)
        except Exception:
            log.exception('SMM cloud batch schema was not created')

    def _current_account(self, expected):
        ctx = assert_mutation_allowed(self.data, self.db.db_path)
        namespace = ('stage23-isolated' if ctx.mode == 'test'
                     or os.environ.get('SMM_CLOUD_ISOLATED_NAMESPACE') == '1' else 'production')
        if self._v2_drive_factory is not None:
            account = expected[1] if expected else self._v2_account()
            return self._v2_drive_factory(account, self.closing.is_set), account
        drive = open_drive(self.vault, cancelled=self.closing.is_set, namespace=namespace)
        try:
            identity = drive.about()['user']['permissionId']
            if not isinstance(identity, str) or not identity:
                raise CloudAuthRequired('Google Drive 未提供帐户标识。')
            client = self.vault.load()['client']['installed']['client_id']
            return drive, stable_key(client, identity)
        except Exception:
            drive.session.close()
            raise

    @staticmethod
    def _system_browser(url):
        try:
            os.startfile(url)
            return True
        except (AttributeError, OSError):
            return False

    def stage1_scheduler(self, *, lease_seconds=30.0):
        """Return the v2 game backup scheduler under an active mutation context."""
        assert_mutation_allowed(self.data, self.db.db_path)
        from .batch_store import BatchStore
        from .scheduler import Scheduler

        self.db.ensure_cloud_game_identity()
        return Scheduler(BatchStore(self.data, self.db.db_path), lease_seconds=lease_seconds)

    def stage23_engine(self, *, drive_factory=None, lease_seconds=30.0):
        """Game backup engine: isolated namespace in test mode, production Drive root in production mode."""
        from .pipeline import GameBackupEngine

        ctx = assert_mutation_allowed(self.data, self.db.db_path)
        scheduler = self.stage1_scheduler(lease_seconds=lease_seconds)
        namespace = (
            'stage23-isolated'
            if ctx.mode == 'test' or os.environ.get('SMM_CLOUD_ISOLATED_NAMESPACE') == '1'
            else 'production'
        )

        def default_drive(account, cancelled):
            drive = open_drive(self.vault, cancelled=cancelled, namespace=namespace)
            try:
                identity = drive.about()['user']['permissionId']
                client = self.vault.load()['client']['installed']['client_id']
                if not isinstance(identity, str) or not identity or account != stable_key(client, identity):
                    raise CloudAuthRequired('OAuth 账号与该游戏批次不一致。')
                return drive
            except Exception:
                drive.session.close()
                raise

        return GameBackupEngine(
            scheduler,
            self.resources,
            drive_factory or default_drive,
            self.vault,
            shutdown_requested=self.closing.is_set,
        )

    def start(self, operation, args=None):
        args = args or {}
        assert_mutation_allowed(self.data, self.work)
        if str(operation).startswith('v2-'):
            self._v2_command(operation, args)
            return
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
        self._v2_wake.set()
        engine = self._v2_engine_inst
        if engine is not None:
            abort = getattr(engine, 'abort_active_network', None)
            if callable(abort):
                abort()

    def idle(self, timeout):
        if self.thread:
            self.thread.join(timeout)
        if self._v2_worker:
            self._v2_worker.join(timeout)
        return (self.thread is None or not self.thread.is_alive()) and (
            self._v2_worker is None or not self._v2_worker.is_alive()
        )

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
        if self._v2_active():
            try:
                v2 = self._v2_state(args)
                state['v2'] = v2
                state['restore_output'] = self.restore_output
                if not raw_mods:
                    state['local_count'] = v2['global_mod_total']
            except Exception as exc:
                log.exception('SMM cloud v2 state query error')
                state['v2'] = {
                    'enabled': True,
                    'error': public_failure(exc),
                    'games': [],
                    'global_mod_total': state.get('local_count', 0),
                }
        return state

    def _v2_active(self):
        if not self.v2_enabled:
            return False
        try:
            assert_mutation_allowed(self.data, self.db.db_path)
            return True
        except PermissionError:
            return False

    def _v2_engine(self):
        if not self._v2_active():
            raise CloudError('游戏备份调度尚未启用。')
        if self._v2_engine_inst is None:
            engine = self.stage23_engine(drive_factory=self._v2_drive_factory)
            if not self._v2_reconciled:
                engine.store.reconcile_startup_batches()
                self._v2_reconciled = True
            self._v2_engine_inst = engine
            self.db.game_backup_engine = engine
            self.db.cloud_backup_account = self.account or ""
        return self._v2_engine_inst

    def _v2_account(self, args=None):
        acct = (args or {}).get('account') or self.account
        if not acct and self._v2_drive_factory is not None:
            acct = 'account'
        if not acct:
            raise CloudError('请先连接 Google Drive。')
        return acct

    def _v2_start_worker(self):
        with self.lock:
            if self.closing.is_set():
                return
            if self._v2_worker is None or not self._v2_worker.is_alive():
                self._v2_worker = Thread(target=self._v2_loop, name='SMM Drive v2 worker', daemon=False)
                self._v2_worker.start()
            self._v2_wake.set()

    def _set_v2_error(self, message, game_key=''):
        msg = str(message or '').strip()
        gk = str(game_key or '')
        with self.lock:
            if msg:
                self._v2_errors[gk] = msg
                self._v2_error = msg
                self._v2_error_game_key = gk
            else:
                self._v2_errors.pop(gk, None)
                if self._v2_error_game_key == gk:
                    self._v2_error = ''
                    self._v2_error_game_key = ''

    def _clear_v2_error(self, game_key=None):
        with self.lock:
            if game_key is None:
                self._v2_errors.clear()
                self._v2_error = ''
                self._v2_error_game_key = ''
            else:
                gk = str(game_key)
                self._v2_errors.pop(gk, None)
                if self._v2_error_game_key == gk:
                    self._v2_error = ''
                    self._v2_error_game_key = ''

    def _get_v2_error(self, game_key=''):
        gk = str(game_key or '')
        with self.lock:
            if gk in self._v2_errors:
                return self._v2_errors[gk]
            if self._v2_error and self._v2_error_game_key == gk:
                return self._v2_error
            return ''

    def _resolve_v2_game_key(self, engine, args):
        if args.get('game_key'):
            return str(args['game_key'])
        raw_app_id = args.get('app_id')
        if raw_app_id is not None and str(raw_app_id).strip() != '':
            try:
                aid = int(raw_app_id)
                if aid > 0:
                    return f'steam:{aid}'
                if aid < 0:
                    from contextlib import closing
                    import sqlite3
                    from core.cloud_game_identity import canonical_uuid
                    with closing(sqlite3.connect(self.db.db_path.as_uri() + '?mode=ro', uri=True)) as conn:
                        row = conn.execute('SELECT cloud_game_uuid FROM games WHERE app_id = ?', (aid,)).fetchone()
                        cu = canonical_uuid(row[0] if row else None)
                        if cu:
                            return f'custom:{cu}'
            except Exception:
                pass
        if args.get('batch_id'):
            try:
                b_row = engine.store.batch(str(args['batch_id']))
                return str(b_row.get('game_key') or '')
            except Exception:
                pass
        return ''

    def _v2_command(self, operation, args):
        from uuid import uuid4
        from .batch_store import BatchError

        engine = self._v2_engine()
        if operation == 'v2-select-batch':
            self._v2_selected_batch = str(args.get('batch_id') or '')
            return
        acct = self._v2_account(args)
        cmd_game_key = self._resolve_v2_game_key(engine, args)
        self._clear_v2_error(cmd_game_key if cmd_game_key else None)
        try:
            if operation == 'v2-create':
                app_id = int(args['app_id'])
                req = str(args.get('request_id') or uuid4().hex)
                mod_ids = args.get('mod_ids')
                mode = args.get('mode')
                if mod_ids is not None:
                    try:
                        mod_ids = [int(mid) for mid in mod_ids]
                    except (TypeError, ValueError) as exc:
                        raise CloudError('备份 Mod 列表无效。') from exc
                batch_id = engine.store.create(acct, app_id, req, mod_ids=mod_ids, mode=mode)
                self._v2_selected_batch = batch_id
                self._v2_start_worker()
                return
            if operation == 'v2-pause':
                engine.store.request_stop(acct, str(args['batch_id']), cancel=False)
                self._v2_wake.set()
                return
            if operation == 'v2-cancel':
                engine.store.request_stop(acct, str(args['batch_id']), cancel=True)
                self._v2_wake.set()
                return
            if operation == 'v2-cancel-task':
                tid = args.get('task_id')
                if tid is None:
                    raise BatchError('INVALID_REQUEST')
                engine.cancel_task(acct, str(args['batch_id']), int(tid))
                self._v2_wake.set()
                return
            if operation == 'v2-resume':
                engine.store.resume(acct, str(args['batch_id']))
                self._v2_start_worker()
                return
            if operation in ('v2-retry-task', 'v2-retry-failed'):
                task_ids = _retry_task_ids(args)
                if operation == 'v2-retry-task' and not task_ids:
                    raise BatchError('INVALID_REQUEST')
                engine.retry_failed(acct, str(args['batch_id']), task_ids=task_ids)
                self._v2_start_worker()
                return
        except BatchError as exc:
            raise CloudError(str(exc)) from exc
        if operation in ('v2-history', 'v2-restore', 'v2-restore-batch'):
            if operation == 'v2-restore-batch':
                if not args.get('batch_id') and not args.get('manifest_ref'):
                    raise CloudError('整批恢复需要指定批次或云端清单。')
                if args.get('target_dir'):
                    assert_mutation_allowed(Path(args['target_dir']).absolute())
            with self.lock:
                self._v2_ops.append((operation, dict(args, account=acct)))
            self._v2_start_worker()
            return
        raise CloudError('未知的游戏备份操作。')

    def _v2_loop(self):
        engine = self._v2_engine()
        while not self.closing.is_set():
            op = None
            args = {}
            op_game_key = ''
            with self.lock:
                if self._v2_ops:
                    op, args = self._v2_ops.pop(0)
            try:
                if op == 'v2-history':
                    game_key = str(args['game_key'])
                    op_game_key = game_key
                    self._v2_history[game_key] = engine.history(args['account'], game_key)
                    self._clear_v2_error(game_key)
                    continue
                if op == 'v2-restore':
                    from .current_index import has_current
                    if has_current(self.db, str(args['mod_uuid'])):
                        raise CloudError('此 Mod 已迁移为当前正式资产，请使用「恢复当前资产」。')
                    op_game_key = str(args['game_key'])
                    restore_root = self.resources.path('_tmp/v2_restore')
                    restore_root.mkdir(parents=True, exist_ok=True)
                    target = args.get('target_dir') or str(
                        restore_root / f"{str(args['mod_uuid'])[:16]}_{int(time.time() * 1000)}"
                    )
                    restored = engine.restore_version(
                        args['account'], op_game_key, str(args['mod_uuid']),
                        str(args['version_ref']), target
                    )
                    self.restore_output = str(restored)
                    self._clear_v2_error(op_game_key)
                    continue
                if op == 'v2-restore-batch':
                    op_game_key = str(args['game_key'])
                    restore_root = self.resources.path('_tmp/v2_restore')
                    assert_mutation_allowed(restore_root)
                    restore_root.mkdir(parents=True, exist_ok=True)
                    batch_id = str(args.get('batch_id') or '')
                    manifest_ref = str(args.get('manifest_ref') or '')
                    from .current_index import statuses
                    candidates = engine.store.tasks(batch_id, limit=1000) if batch_id else []
                    while candidates:
                        chunk = statuses(self.db, (task['mod_uuid'] for task in candidates))
                        if any(item['published'] for item in chunk.values()):
                            raise CloudError('此历史批次包含已迁移的 Mod，请按 Mod 恢复当前资产。')
                        if len(candidates) < 1000:
                            break
                        candidates = engine.store.tasks(batch_id, after=candidates[-1]['task_id'], limit=1000)
                    target = args.get('target_dir') or str(
                        restore_root / f"batch_{(batch_id or manifest_ref)[:16]}_{int(time.time() * 1000)}"
                    )
                    assert_mutation_allowed(Path(target).absolute())
                    result = engine.restore_batch(
                        account=args['account'],
                        game_key=op_game_key,
                        batch_id=batch_id,
                        manifest_ref=manifest_ref,
                        target_dir=target,
                        overwrite=bool(args.get('overwrite', False)),
                    )
                    if isinstance(result, dict):
                        result.setdefault('game_key', op_game_key)
                    if result.get('ok'):
                        self.restore_output = str(result.get('target_dir') or target)
                        self._clear_v2_error(op_game_key)
                    else:
                        self._set_v2_error(str(result.get('code') or 'RESTORE_FAILED'), op_game_key)
                    self._v2_last_restore = result
                    continue
                acct = self.account or ('account' if self._v2_drive_factory is not None else '')
                if acct:
                    active_b = engine.store.active_batch(acct)
                    op_game_key = str((active_b or {}).get('game_key') or '')
                    ran = engine.run_next(acct)
                    if ran is not None:
                        if op_game_key:
                            self._clear_v2_error(op_game_key)
                        continue
            except CloudCancelled:
                if self.closing.is_set():
                    break
            except Exception as exc:
                self._set_v2_error(public_failure(exc), op_game_key)
                log.exception('SMM cloud v2 worker error (op=%s, game=%s)', op or 'run_next', op_game_key or '-')
            self._v2_wake.wait(1)
            self._v2_wake.clear()

    @staticmethod
    def _parse_mod_files_stats(raw_json):
        if not raw_json or raw_json == '{}':
            return 0, 0
        try:
            data = json.loads(raw_json)
        except (ValueError, TypeError):
            return 0, 0
        files = data.get('files') if isinstance(data, dict) else None
        if not isinstance(files, list):
            return 0, 0
        total_size = 0
        for item in files:
            if isinstance(item, dict):
                sz = item.get('size') or item.get('file_size') or 0
                try:
                    total_size += max(0, int(sz))
                except (ValueError, TypeError):
                    pass
        return len(files), total_size

    @staticmethod
    def _compute_display_stage(task_state, current_phase):
        state = str(task_state or '')
        phase = str(current_phase or '')
        if state in ('COMPLETED', 'SKIPPED'):
            return 'COMPLETED'
        if state in ('PAUSED', 'FAILED', 'CANCELLED'):
            if phase in _ACTIVE_PHASES:
                return _DISPLAY_STAGE.get(phase, phase)
            return 'WAITING'
        if state == 'PENDING':
            return 'WAITING'
        if state in _ACTIVE_PHASES:
            return _DISPLAY_STAGE.get(state, state)
        return _DISPLAY_STAGE.get(phase, 'WAITING')

    @staticmethod
    def _enrich_task(task, mod_names):
        uid = task.get('mod_uuid') or ''
        task['mod_name'] = mod_names.get(uid) or mod_names.get(uid.lower()) or uid
        state = task.get('task_state') or ''
        phase = task.get('current_phase') or ''
        task['display_stage'] = Controller._compute_display_stage(state, phase)
        arch_state = task.get('archive_state') or ''
        cbytes = int(task.get('confirmed_bytes') or 0)
        task['can_reuse_archive'] = arch_state == 'SEALED'
        task['can_resume_upload'] = arch_state == 'SEALED' and (cbytes > 0 or bool(task.get('checkpoint')))
        return task

    def _v2_state(self, args):
        from contextlib import closing
        import sqlite3
        from core.cloud_game_identity import canonical_uuid

        engine = self._v2_engine()
        acct = self.account or ('account' if self._v2_drive_factory is not None else None)
        with closing(sqlite3.connect(self.db.db_path.as_uri() + '?mode=ro', uri=True)) as conn:
            conn.row_factory = sqlite3.Row
            game_names = {}
            game_uuids = {}
            for r in conn.execute('SELECT app_id, name, cloud_game_uuid FROM games'):
                aid = int(r['app_id'])
                game_names[aid] = r['name'] or ''
                game_uuids[aid] = r['cloud_game_uuid'] or ''
            count_rows = list(conn.execute(
                'SELECT COALESCE(app_id, -1) AS aid, COUNT(*) AS cnt FROM mods GROUP BY COALESCE(app_id, -1)'
            ))
            game_counts = {int(r['aid']): int(r['cnt']) for r in count_rows}
            global_mod_total = sum(game_counts.values())
            games = [
                {'app_id': aid, 'name': game_names.get(aid) or f'App {aid}', 'count': cnt}
                for aid, cnt in sorted(game_counts.items(), key=lambda item: (game_names.get(item[0]) or '').casefold())
            ]

            selected_app_id = None
            raw_app_id = args.get('app_id')
            if raw_app_id is not None and str(raw_app_id).strip() != '':
                try:
                    parsed_app_id = int(raw_app_id)
                    if parsed_app_id in game_counts or parsed_app_id in game_names:
                        selected_app_id = parsed_app_id
                except (ValueError, TypeError):
                    pass
            if selected_app_id is None and args.get('v2_batch_id'):
                try:
                    b_row = engine.store.batch(str(args['v2_batch_id']))
                    selected_app_id = int(b_row['local_game_id'])
                except Exception:
                    pass
            if selected_app_id is None and games:
                selected_app_id = games[0]['app_id']

            selected_game_key = ''
            if selected_app_id is not None:
                if selected_app_id > 0:
                    selected_game_key = f'steam:{selected_app_id}'
                elif selected_app_id < 0:
                    cu = canonical_uuid(game_uuids.get(selected_app_id))
                    if cu:
                        selected_game_key = f'custom:{cu}'

            mod_rows = []
            if selected_app_id is not None:
                mod_rows = list(conn.execute("""
                    SELECT
                        mod_id,
                        internal_id,
                        COALESCE(NULLIF(TRIM(display_name), ''), NULLIF(TRIM(title), ''), internal_id) AS resolved_name,
                        COALESCE(platform, '') AS platform,
                        COALESCE(mod_files, '{}') AS mod_files,
                        COALESCE(cloud_backed_up_hash, '') AS cloud_backed_up_hash,
                        COALESCE(local_archive_token, '') AS local_archive_token
                    FROM mods
                    WHERE COALESCE(app_id, -1) = ?
                    ORDER BY mod_id
                """, (selected_app_id,)))

        mod_names = {}
        for r in mod_rows:
            raw_id = r['internal_id'] or ''
            name = r['resolved_name'] or raw_id
            mod_names[raw_id] = name
            cu = canonical_uuid(raw_id)
            if cu:
                mod_names[cu] = name
            mod_names[raw_id.lower()] = name

        task_filter = str(args.get('v2_task_filter') or '')
        task_page = max(0, int(args.get('v2_task_page', 0) or 0))
        requested_batch_id = str(args.get('v2_batch_id') or self._v2_selected_batch or '')
        if selected_game_key:
            snap = engine.store.game_batch_snapshot(
                acct,
                selected_game_key,
                selected_batch_id=requested_batch_id,
                state_filter=task_filter,
                offset=task_page * PAGE,
                limit=PAGE,
                batch_limit=50,
            )
        else:
            snap = {
                'all_batches': [],
                'active_batches': [],
                'history_batches': [],
                'active_batch': None,
                'selected_batch': None,
                'selected_batch_id': '',
                'tasks': [],
                'task_total': 0,
                'current_task': None,
            }

        batches = snap['all_batches']
        for b in batches:
            b['game_name'] = game_names.get(b['local_game_id']) or b['game_key']
            b['items'] = engine.store.batch_detail_tasks(b['batch_id'])
        active_batches = snap['active_batches']
        history_batches = snap['history_batches']
        active_batch = snap['active_batch']
        selected_batch = snap['selected_batch']
        selected_id = snap['selected_batch_id']
        if not active_batch and self._v2_selected_batch and any(
            b['batch_id'] == self._v2_selected_batch for b in history_batches
        ):
            self._v2_selected_batch = ''

        active_global_batch = engine.store.active_batch(acct)
        if active_global_batch is not None:
            active_global_batch['game_name'] = (
                game_names.get(active_global_batch['local_game_id']) or active_global_batch['game_key']
            )

        latest_states = engine.store.latest_mod_states(acct, selected_game_key) if selected_game_key else {}
        storage_stats = engine.store.storage_summary(
            acct,
            selected_game_key,
            batch_id=active_batch['batch_id'] if active_batch else '',
        )

        backed_up_count = 0
        pending_count = 0
        outdated_count = 0
        failed_sources = []
        last_backup_at = None
        all_game_mods = []
        from datetime import datetime
        from .current_index import statuses
        live_states = statuses(self.db, (row['internal_id'] for row in mod_rows))
        for batch in history_batches:
            for task in batch.get('items', ()):
                if live_states.get(task.get('mod_uuid'), {}).get('published'):
                    task['current_managed'] = True
                    task['version_ref'] = ''
                    task['archive_drive_id'] = ''
        for r in mod_rows:
            raw_id = r['internal_id'] or ''
            uid = canonical_uuid(raw_id) or raw_id.lower()
            st = latest_states.get(uid)
            current = live_states.get(uid) or {}
            current_published = bool(current.get('published'))
            has_committed = bool(
                st and (
                    st.get('task_state') in ('COMPLETED', 'SKIPPED')
                    or st.get('last_backup_at') is not None
                    or bool(st.get('last_version_ref'))
                )
            )
            has_committed = has_committed or current_published
            # Latest backup task is the only failure membership. A stale
            # cloud_current_assets SYNC_FAILED row is not a current backup failure.
            is_failed = bool(st and st.get('task_state') == 'FAILED')
            stale = content_outdated(r['cloud_backed_up_hash'], r['local_archive_token'])
            if is_failed and has_committed:
                cloud_state = 'backed_up_update_failed'
            elif is_failed:
                cloud_state = 'failed'
            elif has_committed and stale:
                cloud_state = 'outdated'
            elif has_committed:
                cloud_state = 'backed_up'
            else:
                cloud_state = 'pending'
            if cloud_state in ('backed_up', 'backed_up_update_failed'):
                backed_up_count += 1
            elif cloud_state == 'outdated':
                outdated_count += 1
            elif cloud_state == 'pending':
                pending_count += 1
            if is_failed and st is not None:
                failed_sources.append(st)
            mod_last_backup = (datetime.fromisoformat(current['synced_at']).timestamp()
                               if current_published and current.get('synced_at')
                               else st.get('last_backup_at') if st else None)
            if mod_last_backup is not None and (last_backup_at is None or mod_last_backup > last_backup_at):
                last_backup_at = mod_last_backup
            json_files, json_size = self._parse_mod_files_stats(r['mod_files'])
            source_bytes = int(st.get('last_source_bytes') or 0) if st else 0
            member_count = int(st.get('last_member_count') or 0) if st else 0
            all_game_mods.append({
                'mod_id': int(r['mod_id']),
                'mod_uuid': uid,
                'name': r['resolved_name'] or raw_id,
                'source_type': r['platform'] or 'other',
                'local_size_bytes': source_bytes if source_bytes > 0 else json_size,
                'source_files_count': member_count if member_count > 0 else json_files,
                'has_committed': has_committed,
                'cloud_state': cloud_state,
                'archive_bytes': current.get('bytes') if current_published else int(st.get('last_archive_bytes') or st.get('archive_bytes') or 0) if st else 0,
                'archive_sha256': current.get('sha256') if current_published else (st.get('last_archive_sha256') or st.get('archive_sha256') or '') if st else '',
                'version_ref': '' if current_published else (st.get('last_version_ref') or st.get('version_ref') or '') if st else '',
                'current_published': current_published,
                'asset_status': current.get('status') or '',
                'last_backup_at': mod_last_backup,
                'error_code': (st.get('error_code') or '') if (st and is_failed) else '',
                'error_reason': (st.get('error_reason') or '') if (st and is_failed) else '',
            })

        mod_search = str(args.get('mod_search') or '').casefold().strip()
        mod_status = str(args.get('mod_status') or '').strip()
        mod_source = str(args.get('mod_source') or '').strip()
        filtered_mods = all_game_mods
        if mod_status == 'backed_up':
            filtered_mods = [m for m in filtered_mods if m['cloud_state'] in ('backed_up', 'backed_up_update_failed')]
        elif mod_status == 'failed':
            filtered_mods = [m for m in filtered_mods if m['cloud_state'] in ('failed', 'backed_up_update_failed')]
        elif mod_status == 'pending':
            filtered_mods = [m for m in filtered_mods if m['cloud_state'] == 'pending']
        elif mod_status == 'outdated':
            filtered_mods = [m for m in filtered_mods if m['cloud_state'] == 'outdated']
        if mod_source:
            filtered_mods = [m for m in filtered_mods if m['source_type'] == mod_source]
        if mod_search:
            filtered_mods = [
                m for m in filtered_mods
                if mod_search in m['name'].casefold()
                or mod_search in m['mod_uuid'].casefold()
                or mod_search in str(m['mod_id'])
                or mod_search in m['source_type'].casefold()
            ]
        game_mods_total = len(filtered_mods)
        game_mods_pages = max(1, (game_mods_total + MOD_PAGE - 1) // MOD_PAGE)
        mod_page = max(0, min(int(args.get('mod_page', 0) or 0), game_mods_pages - 1))
        game_mods = filtered_mods[mod_page * MOD_PAGE:(mod_page + 1) * MOD_PAGE]

        local_total = len(mod_rows)
        failed_count = len(failed_sources)
        game_info = None
        if selected_app_id is not None:
            game_info = {
                'app_id': selected_app_id,
                'name': game_names.get(selected_app_id) or f'App {selected_app_id}',
                'game_key': selected_game_key,
                'local_total': local_total,
                'backed_up_count': backed_up_count,
                'pending_count': pending_count,
                'outdated_count': outdated_count,
                'failed_count': failed_count,
                'coverage_pct': round((backed_up_count / local_total) * 100.0, 1) if local_total else 0.0,
                'cloud_bytes': storage_stats['game_cloud_bytes'],
                'last_backup_at': last_backup_at,
            }

        storage = {
            'account_limit_bytes': int(self.quota['limit']) if ('limit' in self.quota and self.quota['limit'] is not None) else 0,
            'account_used_bytes': int(self.quota.get('usage') or 0),
            'smm_total_bytes': storage_stats['smm_total_bytes'],
            'game_cloud_bytes': storage_stats['game_cloud_bytes'],
            'active_batch_added_bytes': storage_stats['active_batch_added_bytes'],
        }

        tasks = snap['tasks']
        task_total = snap['task_total']
        for t in tasks:
            self._enrich_task(t, mod_names)

        current_task = None
        speed_bps = 0.0
        cur = snap['current_task']
        moving = False
        if active_batch and cur:
            self._enrich_task(cur, mod_names)
            current_task = cur
            moving = (
                active_batch.get('state') == 'RUNNING'
                and not active_batch.get('stop_action')
                and cur.get('task_state') in _ACTIVE_PHASES
            )
        if not moving:
            self._v2_speed = {'task_id': None, 'bytes': 0, 'ts': 0.0, 'bps': 0.0}
            if active_batch is not None and active_batch.get('state') != 'RUNNING':
                active_batch['eta_seconds'] = None
        else:
            now = time.monotonic()
            prev = self._v2_speed
            cbytes = int(cur.get('confirmed_bytes') or 0)
            if prev['task_id'] == cur['task_id'] and now > prev['ts'] and cbytes >= prev['bytes']:
                if cbytes > prev['bytes']:
                    prev['bps'] = (cbytes - prev['bytes']) / (now - prev['ts'])
                    prev['bytes'] = cbytes
                    prev['ts'] = now
                speed_bps = prev['bps']
            else:
                self._v2_speed = {'task_id': cur['task_id'], 'bytes': cbytes, 'ts': now, 'bps': 0.0}
            remaining = max(0, int(active_batch.get('total_bytes') or 0) - int(active_batch.get('uploaded_bytes') or 0))
            if speed_bps > 0 and remaining > 0:
                active_batch['eta_seconds'] = round(remaining / speed_bps, 1)
            else:
                active_batch['eta_seconds'] = None

        failed_tasks = []
        for st in sorted(
            failed_sources,
            key=lambda item: (float(item.get('updated_at') or 0), int(item.get('task_id') or 0)),
            reverse=True,
        ):
            ft = dict(st)
            self._enrich_task(ft, mod_names)
            phase = ft.get('current_phase') or ''
            failed_tasks.append({
                'task_id': ft['task_id'],
                'batch_id': ft['batch_id'],
                'mod_id': ft['mod_id'],
                'mod_uuid': ft['mod_uuid'],
                'mod_name': ft['mod_name'],
                'failed_stage': _DISPLAY_STAGE.get(phase, phase or 'FAILED'),
                'error_code': ft.get('error_code') or '',
                'error_reason': ft.get('error_reason') or '',
                'failed_at': ft.get('updated_at'),
                'attempt_count': int(ft.get('attempt_count') or 0),
                'checkpoint': ft.get('checkpoint') or '',
                'can_reuse_archive': ft['can_reuse_archive'],
                'can_resume_upload': ft['can_resume_upload'],
            })

        if acct and active_global_batch and active_global_batch['state'] in ('QUEUED', 'RUNNING'):
            if self._v2_worker is None or not self._v2_worker.is_alive():
                self._v2_start_worker()

        if args.get('clear_error') and selected_game_key:
            self._clear_v2_error(selected_game_key)
        last_restore = self._v2_last_restore
        if (
            isinstance(last_restore, dict)
            and last_restore.get('game_key')
            and selected_game_key
            and last_restore.get('game_key') != selected_game_key
        ):
            last_restore = None

        return {
            'enabled': True,
            'global_mod_total': global_mod_total,
            'games': games,
            'game': game_info,
            'storage': storage,
            'game_mods': game_mods,
            'game_mods_total': game_mods_total,
            'game_mods_page': mod_page,
            'game_mods_pages': game_mods_pages,
            'batches': batches,
            'active_batches': active_batches,
            'history_batches': history_batches,
            'active_global_batch': active_global_batch,
            'selected_batch_id': selected_id,
            'selected_batch': selected_batch,
            'active_batch': active_batch,
            'current_task': current_task,
            'speed_bps': speed_bps,
            'tasks': tasks,
            'task_total': task_total,
            'task_page': task_page,
            'task_filter': task_filter,
            'failed_tasks': failed_tasks,
            'history': self._v2_history.get(selected_game_key, []),
            'last_restore': last_restore,
            'error': self._get_v2_error(selected_game_key),
        }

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
        next_current_sync = 0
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
                elif repository and time.monotonic() >= next_current_sync:
                    next_current_sync = time.monotonic() + 15
                    with self.resources.bind():
                        self.current_assets.sync_backlog()
                elif repository and not self.stop_queue and self._next(repository):
                    continue
                elif not self._v2_active() and repository and not self.plan and time.monotonic() - self.last_scan >= 45 and self.queue.prefs()['automatic']:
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
        if operation == 'restore-current':
            from uuid import uuid4
            with self.resources.bind():
                target = self.current_assets.root / 'recovery' / uuid4().hex
                self.restore_output = str(self.current_assets.restore_current(args.get('mod_uuid'), target))
            return repository
        if operation == 'resume-startup':
            if not repository and self.vault.load().get('authorization'):
                repository = self._connect(repository)
            if not self._v2_active() and self.queue.prefs()['automatic']:
                self._scan()
            return repository
        if operation == 'scan':
            if not self._v2_active():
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
            if not self._v2_active():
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
                from services.cloud_metadata_sync import metadata_yields_to_backup
                with metadata_yields_to_backup():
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

