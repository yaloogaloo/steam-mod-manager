"""WebChannel queries and explicit business commands; no generic execution capability."""
import base64
import json
import hashlib
import logging
import os
from dataclasses import asdict
from pathlib import Path
from secrets import token_urlsafe
from threading import RLock
from urllib.parse import urlsplit
from uuid import UUID

from PySide6.QtCore import QObject, QRunnable, QThreadPool, Signal, Slot, QBuffer, QIODevice, Qt
from PySide6.QtGui import QImage
from .description_view import render_description
from .acquisition import ACTIONS as ACQUISITION_ACTIONS, start as start_acquisition
from .deployment import ACTIONS as ORDER_ACTIONS, state as order_state, execute as execute_order
from .offline_registration import ACTIONS as OFFLINE_ACTIONS, preview as preview_offline, start as start_offline
from .batch_share_registration import ACTIONS as BATCH_SHARE_ACTIONS, preview as preview_batch_share, start as start_batch_share
from .workshop import ACTIONS as WORKSHOP_ACTIONS, scan as scan_workshop, start as start_workshop
from .registration import ACTIONS as REGISTRATION_ACTIONS, preview as registration_preview, execute as execute_registration, managed as registration_managed, source_options as registration_source_options
from .app_settings import state as app_settings_state, save as save_app_settings
from .mod_operations import ACTIONS as MOD_ACTIONS, execute as execute_mod_operation, pick as pick_mod_file, source_url as mod_source_url
from .game_configuration import ACTIONS as GAME_ACTIONS, state as game_config_state, pick as pick_game_directory, save as save_game_config, create as create_game
from .game_configuration import check_paths as check_game_paths
from .snapshots import ACTIONS as SNAPSHOT_ACTIONS, state as snapshot_state, execute as execute_snapshot
from .type_management import ACTIONS as TYPE_ACTIONS, state as type_state, execute as execute_type, validate_type_selection
from .asset_management import ACTIONS as ASSET_ACTIONS, state as asset_state, execute as execute_asset
from .asset_management import conflict_report
from .deregistration import state as removal_state,execute as deregister_mod
from .batch_management import ACTIONS as BATCH_ACTIONS, state as batch_state, execute as execute_batch

logger = logging.getLogger(__name__)


def _library_header_file(app_id: int, *roots: str) -> Path | None:
    """Steam's local banner: ``appcache/librarycache/<appid>_header.jpg``."""
    from services.game_cover import steam_header_file
    return steam_header_file(app_id, *roots)


def scope_acquisition_state(game_id, jobs, services) -> dict:
    """Running queue, history and KPIs belong to one AppID.

    ``services`` is keyed by AppID. Other games stay in ``background`` so the
    current panel can show a chip without mixing their queue rows in.
    """
    gid = str(game_id)
    tasks = [dict(job) for job in jobs if str(job.get("game") or "") == gid]
    own = services.get(gid) or {}
    live = None
    if own:
        live = {
            "stats": dict(own.get("stats") or {}),
            "items": list(own.get("items") or []),
            "completed_items": list(own.get("completed_items") or []),
            "paused": bool(own.get("paused")),
        }
    background = []
    for other, info in services.items():
        if str(other) == gid:
            continue
        stats = info.get("stats") or {}
        total = int(stats.get("subscribed") or 0)
        due = int(stats.get("due") or 0)
        background.append({
            "game": str(other),
            "game_name": str(info.get("game_name") or other),
            "done": max(0, total - due),
            "total": total,
            "paused": bool(info.get("paused")),
        })
    return {"tasks": tasks, "live": live, "background": background}


def workshop_surface(workshop_path: str) -> dict:
    """Games without a configured Workshop directory do not offer incremental sync."""
    enabled = bool(str(workshop_path or "").strip())
    return {
        "workshop_enabled": enabled,
        "primary_action": "sync" if enabled else "local-add",
        "notice": (
            ""
            if enabled
            else "未配置创意工坊目录（可使用手动注册或配置来源目录）"
        ),
    }


def _jpeg_data_url(bridge, app_id: int, path: Path) -> str:
    cache = getattr(bridge, "_library_header_cache", None)
    if cache is None:
        cache = {}
        bridge._library_header_cache = cache
    try:
        stamp = path.stat().st_mtime_ns
    except OSError:
        return ""
    hit = cache.get(int(app_id))
    if hit and hit[0] == stamp:
        return hit[1]
    try:
        raw = path.read_bytes()
    except OSError:
        return ""
    image = QImage(str(path))
    if image.isNull():
        if raw[:2] == b"\xff\xd8":
            mime = "image/jpeg"
        elif raw[:8] == b"\x89PNG\r\n\x1a\n":
            mime = "image/png"
        else:
            return ""
        url = f"data:{mime};base64," + base64.b64encode(raw).decode("ascii")
        cache[int(app_id)] = (stamp, url)
        return url
    image = image.scaled(296, 140, Qt.KeepAspectRatioByExpanding, Qt.SmoothTransformation)
    buffer = QBuffer()
    buffer.open(QIODevice.WriteOnly)
    if not image.save(buffer, "JPEG", 80):
        return ""
    url = "data:image/jpeg;base64," + base64.b64encode(bytes(buffer.data())).decode("ascii")
    cache[int(app_id)] = (stamp, url)
    return url


def _library_header_data_url(bridge, app_id: int, *roots: str) -> str:
    path = _library_header_file(app_id, *roots)
    if path is None:
        return ""
    return _jpeg_data_url(bridge, app_id, path)


def ensure_other_file_list(bridge, asset) -> None:
    """Ensure managed content-unit rows match disk via the public list helper.

    Empty lists are indexed. Incomplete historical lists gain only missing
    archive rows; existing ids, checkboxes, notes and roles stay as stored.
    Idempotent when the disk set is unchanged. Discovery for Other archives
    remains the source adapter inside ``persist_reconciled_managed_files``.
    """
    if not bridge.adapter.writable:
        return
    folder = Path(str(getattr(asset, 'managed_path', '') or ''))
    if not folder.is_dir():
        return
    from services.cloud_backup.current_index import has_current
    from services.importers.source_files import persist_reconciled_managed_files

    if has_current(bridge.adapter.db, asset.internal_id):
        return

    try:
        persist_reconciled_managed_files(
            bridge.adapter.db,
            asset.mod_pk,
            folder,
            platform=getattr(asset, 'platform', ''),
            sync_sidecar=True,
        )
    except Exception:
        logger.warning('Managed file list reconcile skipped', exc_info=True)


ORGANIZE_ACTIONS = {'tag-add', 'tag-remove', 'collection-create', 'collection-rename', 'collection-delete', 'collection-add', 'collection-remove','collection-cover-pick','collection-cover-member','collection-move'}


class _OfflineLauncher(QObject):
    """GUI-thread receiver deliberately not registered with WebChannel."""
    @Slot(str,object,object)
    def open(self,request_id,args,result):
        self.parent()._launch_offline(request_id,args,result)


class _CommandTask(QRunnable):
    def __init__(self, bridge, request_id, action, args):
        super().__init__()
        self.bridge, self.request_id, self.action, self.args = bridge, request_id, action, args

    def run(self):
        queued_open=False
        try:
            from contextlib import nullcontext
            with self.bridge.resources.bind() if self.bridge.resources else nullcontext():
                result = self.bridge.execute_command(self.action, self.args)
            if self.action=='open-offline':
                queued_open=True
                self.bridge.offline_ready.emit(self.request_id,self.args,result)
                return
            message = {'request': self.request_id, 'result': result}
        except Exception as exc:
            message = {'request': self.request_id, 'error': str(exc)}
        finally:
            if not queued_open:
                with self.bridge._lock:
                    self.bridge._busy.discard(self.args.get('_busy_key', self.args.get('internal_id')))
        self.bridge.response.emit(json.dumps(message, ensure_ascii=False))


class _Task(QRunnable):
    def __init__(self, bridge, request_id, operation, args):
        super().__init__()
        self.bridge, self.request_id, self.operation, self.args = bridge, request_id, operation, args

    def run(self):
        try:
            result = self.bridge.execute(self.operation, self.args)
            message = {'request': self.request_id, 'result': result}
        except Exception as exc:
            message = {'request': self.request_id, 'error': str(exc)}
        self.bridge.response.emit(json.dumps(message, ensure_ascii=False))


def _asset_canonical(asset) -> str:
    from services.cloud_metadata_sync import canonical_id

    platform = str(getattr(asset, "platform", "") or "").lower()
    workshop = str(getattr(asset, "workspace_id", "") or "") if platform == "steam" else ""
    return canonical_id(
        platform=platform or "steam",
        app_id=int(getattr(asset, "app_id", 0) or 0),
        workshop_id=workshop,
        entity_uuid=str(getattr(asset, "internal_id", "") or ""),
    )


def _archive_failed_keys(bridge, game_value) -> set[str]:
    """Latest backup task is FAILED. A stale current-asset row is not a failure."""
    cloud = getattr(bridge, "cloud", None)
    if cloud is None:
        return set()
    text = str(game_value or "").strip()
    if not text or text == "__other__":
        return set()
    try:
        app_id = int(text)
    except (TypeError, ValueError):
        return set()
    if app_id > 0:
        game_key = f"steam:{app_id}"
    elif app_id < 0:
        try:
            row = cloud.db._conn.execute(
                "SELECT cloud_game_uuid FROM games WHERE app_id = ?",
                (app_id,),
            ).fetchone()
        except Exception:
            return set()
        token = ""
        if row is not None:
            token = str(row["cloud_game_uuid"] if hasattr(row, "keys") else row[0] or "")
        from core.cloud_game_identity import canonical_uuid
        token = canonical_uuid(token) or ""
        if not token:
            return set()
        game_key = f"custom:{token}"
    else:
        return set()
    try:
        from services.cloud_backup.batch_store import BatchStore
        store = BatchStore(cloud.data, cloud.db.db_path)
        rows = store.failed_tasks_for_game(cloud.account or None, game_key, limit=500)
    except Exception:
        return set()
    return {
        str(row.get("mod_uuid") or "").strip().lower()
        for row in rows
        if str(row.get("mod_uuid") or "").strip()
    }


def _display_cloud_status(row, asset, archive_keys, metadata_ids) -> str:
    identity = str(getattr(asset, "internal_id", "") or "").strip().lower()
    if identity and identity in archive_keys:
        return "ARCHIVE_FAILED"
    if asset is not None and _asset_canonical(asset) in metadata_ids:
        return "METADATA_FAILED"
    status = str((row or {}).get("status") or "")
    if status == "SYNC_FAILED":
        status = ""
    if status in ("UPLOADING", "UPDATE_PENDING"):
        return status
    if (row or {}).get("metadata_pending"):
        return "METADATA_PENDING"
    return status


class LibraryBridge(QObject):
    response = Signal(str)
    offline_ready = Signal(str,object,object)
    cloud_workspace_ready = Signal(str)

    def __init__(self, adapter, parent=None, *, resources=None):
        super().__init__(parent)
        if not adapter.writable and not getattr(adapter.db, '_read_only', False):
            raise PermissionError('Web frontend requires a native read-only database')
        if adapter.writable:
            adapter._write()
        self.adapter = adapter
        if resources is not None and (not adapter.writable or resources.db is not adapter.db):
            raise PermissionError('部署上下文必须绑定同一隔离可写数据库')
        self.resources = resources
        self._directory_choices = {}
        self._custom_paths = {}
        self._jobs = {}
        self._content_cancellations = {}
        self._acquisition = {}
        self._registration = {}
        self._workshop_scans = {}
        self._workshop_game = None
        self._order_errors = {}
        self.pool = QThreadPool(self)
        self.pool.setMaxThreadCount(4)
        # Order/snapshot writes must not queue behind cover-decode workers on the
        # shared pool — 40+ WH3 covers otherwise pin orderSaving for tens of seconds.
        self._order_pool = QThreadPool(self)
        self._order_pool.setMaxThreadCount(1)
        self._lock = RLock()
        self._assets = {}
        self._requests = set()
        self._offline_game = None
        self._offline_previews = {}
        self._batch_share_previews = {}
        self._closed = False
        self._generation = 0
        self._game = None
        self._snapshots = {}
        self._busy = set()
        self._offline_launcher=_OfflineLauncher(self)
        self.offline_ready.connect(self._offline_launcher.open,Qt.QueuedConnection)
        from frontend.cloud_backup import init_cloud
        self._oauth_import = None
        self._oauth_cancel = None
        self.cloud = init_cloud(self)
        self.cloud_workspace_watch = None
        if self.cloud is not None:
            from frontend.cloud_workspace_watch import CloudWorkspaceWatch
            self.cloud_workspace_watch = CloudWorkspaceWatch(self)
            self.cloud_workspace_ready.connect(self.cloud_workspace_watch.arm, Qt.QueuedConnection)

    def _notify_game_header(self, app_id: int, path: Path) -> None:
        """Push a freshly cached banner onto the open page from the download thread."""
        from PySide6.QtCore import QTimer

        def emit() -> None:
            url = _jpeg_data_url(self, int(app_id), Path(path))
            if not url:
                return
            try:
                stamp = Path(path).stat().st_mtime_ns
            except OSError:
                stamp = 0
            self.response.emit(json.dumps({
                'event': 'game-header',
                'app_id': int(app_id),
                'header_url': url,
                'stamp': stamp,
            }, ensure_ascii=False))

        QTimer.singleShot(0, self, emit)

    def _launch_offline(self,request_id,args,result):
        try:
            with self._lock:
                if self._closed:raise RuntimeError('窗口正在关闭')
                self._command_asset(args)
                from frontend import host_ops
                with self.resources.bind():
                    from services.offline_view_cache import require_offline_view_path
                    path=self.resources.validate(result['path'])
                    if require_offline_view_path(path) is None:raise PermissionError('不是权威离线恢复缓存路径')
                if not path.is_file():raise FileNotFoundError('恢复后的离线页面不存在')
                if not host_ops.get().open_path(path):raise RuntimeError('系统浏览器未能打开离线页面')
            message={'request':request_id,'result':{'success':True,'message':'已在系统默认浏览器打开完整离线页面','internal_id':args['internal_id']}}
        except Exception as exc:message={'request':request_id,'error':str(exc)}
        finally:self._busy.discard(args.get('_busy_key',args.get('internal_id')))
        self.response.emit(json.dumps(message,ensure_ascii=False))

    @Slot(str, str, str)
    def request(self, request_id, operation, arguments):
        if self._closed:
            return
        try:
            if operation not in {'bootstrap', 'library', 'detail', 'detail-preview', 'ensure-managed-files', 'cover', 'tags', 'acquisition','deployment','deployment-snapshots','registration-preview','workshop-scan','offline-preview','batch-share-preview','game-config','app-settings','metadata-sync','game-path-check','mod-types','asset-management','conflict-report','batch-management','deregister-preview','cloud-state','cloud-asset-states'}:
                raise PermissionError('Unsupported read capability')
            if len(arguments) > (400000 if operation in ('offline-preview','batch-management','batch-share-preview') else 2048) or len(request_id) > 100:
                raise ValueError('Request too large')
            args = json.loads(arguments)
            if not isinstance(args, dict):
                raise ValueError('Object arguments required')
            with self._lock:
                if len(self._requests) >= 32 or request_id in self._requests:
                    raise ValueError('Too many outstanding requests')
                self._requests.add(request_id)
                if operation == 'library':
                    self._generation += 1
                    self._game = str(args['game'])
                    args['_generation'] = self._generation
            # Version-only deployment reads are part of the order-save pipeline.
            # Running them on the shared pool under WebEngine processEvents has
            # the same cross-thread collapse as order-save (seconds→tens of seconds).
            if operation == 'deployment' and args.get('diagnose') is False:
                try:
                    result = self.execute(operation, args)
                    message = {'request': request_id, 'result': result}
                except Exception as exc:
                    message = {'request': request_id, 'error': str(exc)}
                finally:
                    with self._lock:
                        self._requests.discard(request_id)
                self.response.emit(json.dumps(message, ensure_ascii=False))
                return
            self.pool.start(_Task(self, request_id, operation, args))
        except Exception as exc:
            self.response.emit(json.dumps({'request': request_id, 'error': str(exc)}))

    @Slot(str)
    def acknowledge(self, request_id):
        with self._lock:
            self._requests.discard(request_id)

    @staticmethod
    def _session_settings():
        from PySide6.QtCore import QSettings
        return QSettings('SteamModManager', 'WorkshopLibrary')

    def _resolve_session_game(self, game):
        from core.other_game_group import OTHER_GROUP_KEY, OTHER_GROUP_NAME, is_other_group_key

        game_key = str(game or '').strip()
        if not game_key:
            return None
        if is_other_group_key(game_key):
            return OTHER_GROUP_KEY, '', OTHER_GROUP_NAME
        if game_key == '0':
            return '0', '', '未归属资产'
        try:
            app_id = int(game_key)
        except (ValueError, TypeError):
            return None
        info = self.adapter.db.get_game(app_id)
        if info is None:
            return None
        game_uuid = str(getattr(info, 'cloud_game_uuid', '') or '')
        if not game_uuid and app_id < 0:
            try:
                with self.adapter.db._lock:
                    row = self.adapter.db._conn.execute(
                        'SELECT cloud_game_uuid FROM games WHERE app_id = ?', (app_id,)
                    ).fetchone()
                if row and row[0]:
                    game_uuid = str(row[0])
            except Exception:
                game_uuid = ''
        return str(app_id), game_uuid, (info.name or '')

    @Slot(str,str)
    def remember_session(self,game,space):
        # Session UI preferences are not Mod business commands. Only the normal
        # production window persists the original settings keys.
        if self._closed or not getattr(self.resources,'production',False) or not self.adapter.writable:return
        resolved = self._resolve_session_game(game)
        if resolved is None:
            return
        canonical_key, game_uuid, game_name = resolved
        with self._lock:
            if not self._game or canonical_key in {g.key for g in self.adapter.games()}:
                self._game = canonical_key
        settings = self._session_settings()
        settings.setValue('ui/game_key', canonical_key)
        settings.setValue('ui/game_uuid', game_uuid)
        settings.setValue('ui/game_filter', game_name)
        page_index = {'acquire': 0, 'library': 1, 'deployment': 2}.get(str(space or '').strip())
        if page_index is not None:
            settings.setValue('ui/page_index', page_index)
        settings.sync()

    @Slot(str,str)
    def remember_registration(self,game,choices):
        if self._closed or not getattr(self.resources,'production',False) or not self.adapter.writable:return
        if game!=self._game or len(choices)>1024:return
        try:
            from .registration_preferences import write
            write(game,json.loads(choices))
        except (ValueError,TypeError):return

    @Slot(str, str, str)
    def command(self, request_id, action, arguments):
        accepted = False
        try:
            if self._closed:
                raise RuntimeError('窗口正在关闭')
            self.adapter._write()
            if action == 'cloud-command':
                if len(arguments) > 70000 or len(request_id) > 100:
                    raise ValueError('Request too large')
                from frontend.cloud_backup import cloud_command
                def complete(**outcome):
                    self.response.emit(json.dumps({'request': request_id, **outcome}, ensure_ascii=False))

                result = cloud_command(self, json.loads(arguments), complete, request_id=request_id)
                if result is not None:
                    complete(result=result)
                return
            from frontend.other_game_ops import ACTIONS as OTHER_GAME_ACTIONS
            if action not in MOD_ACTIONS | ASSET_ACTIONS | BATCH_ACTIONS | TYPE_ACTIONS | GAME_ACTIONS | OTHER_GAME_ACTIONS | {'settings-save', 'metadata-sync'} | ORGANIZE_ACTIONS | ACQUISITION_ACTIONS | ORDER_ACTIONS | SNAPSHOT_ACTIONS | REGISTRATION_ACTIONS | WORKSHOP_ACTIONS | OFFLINE_ACTIONS | BATCH_SHARE_ACTIONS | {'favorite-set', 'metadata-save', 'deploy', 'redeploy', 'undeploy','mod-deregister'}:
                raise PermissionError('Unsupported business command')
            if len(arguments) > (400000 if action in ORDER_ACTIONS | WORKSHOP_ACTIONS | OFFLINE_ACTIONS | BATCH_ACTIONS | BATCH_SHARE_ACTIONS else 70000) or len(request_id) > 100:
                raise ValueError('Request too large')
            args = json.loads(arguments)
            if not isinstance(args, dict):
                raise ValueError('Object arguments required')
            if action == 'metadata-sync':
                from services.cloud_metadata_sync import metadata_command
                flags = args.get('flags') if isinstance(args.get('flags'), dict) else None
                result = metadata_command(str(args.get('op') or ''), flags)
                self.response.emit(json.dumps({'request': request_id, 'result': result}, ensure_ascii=False))
                return
            if action=='content-cancel':
                # Cancellation only signals the existing job. It never gets a
                # second writer or waits for the long-running staging lock.
                asset=self._assets.get(args.get('token'))
                if (asset is None or args.get('snapshot')!=self._generation
                    or str(args.get('game'))!=self._game or args.get('internal_id')!=asset.internal_id):
                    raise RuntimeError('资产或游戏上下文已变化')
                cancel=self._content_cancellations.get(asset.internal_id)
                if cancel is None:raise RuntimeError('没有可取消的补齐任务')
                cancel.set()
                self.response.emit(json.dumps({'request':request_id,'result':{'success':True,'message':'已请求取消；当前解包结束后安全撤回'}}))
                return
            if action in {'workshop-sync-pause','workshop-sync-cancel','workshop-sync-item','workshop-sync-resume'}:
                from frontend.workshop import control as control_workshop, live_service
                args['_action'] = action
                if action != 'workshop-sync-resume' or live_service(self) is not None:
                    result = control_workshop(self, args)
                    self.response.emit(json.dumps({'request': request_id, 'result': result}, ensure_ascii=False))
                    return
                args['resume'] = True
                args['_full_sync'] = True
            with self._lock:
                from frontend.other_game_ops import ACTIONS as OTHER_GAME_ACTIONS
                if action in BATCH_ACTIONS | (TYPE_ACTIONS-{'type-set'}) | GAME_ACTIONS | OTHER_GAME_ACTIONS | {'settings-save'} | ORGANIZE_ACTIONS | ACQUISITION_ACTIONS | ORDER_ACTIONS | SNAPSHOT_ACTIONS | WORKSHOP_ACTIONS | OFFLINE_ACTIONS | BATCH_SHARE_ACTIONS | {'registration-save'}:
                    self._command_game(args)
                    if self.resources is None:
                        raise PermissionError('标签与合集需要明确的隔离资源上下文')
                    key = ('snapshot:' if action in SNAPSHOT_ACTIONS else 'order:' if action in ORDER_ACTIONS else 'acquire:' if action in ACQUISITION_ACTIONS | WORKSHOP_ACTIONS | OFFLINE_ACTIONS | BATCH_SHARE_ACTIONS | {'registration-save'} else 'organize:') + (self._game or '')
                else:
                    self._command_asset(args)
                    key = args['internal_id']
                if action in WORKSHOP_ACTIONS | OFFLINE_ACTIONS | BATCH_SHARE_ACTIONS and action!='pick-offline-pages' and action not in {'workshop-sync-pause','workshop-sync-cancel','workshop-sync-resume','workshop-sync-item'} and (self._workshop_game is not None or self._offline_game is not None):
                    raise RuntimeError('已有批量注册／同步任务，请等待完成后再提交')
                if action not in {'workshop-sync-pause','workshop-sync-cancel','workshop-sync-resume','workshop-sync-item'} and (self._workshop_game==self._game or self._offline_game==self._game):
                    raise RuntimeError('当前游戏有批量注册／同步任务正在执行，其他写入请等待')
                if action in WORKSHOP_ACTIONS | OFFLINE_ACTIONS | BATCH_SHARE_ACTIONS and any(a.internal_id in self._busy for a in self._assets.values()):
                    raise RuntimeError('存在未完成的 Mod 写入，请等待完成后再提交批量任务')
                args['_busy_key'] = key
                args['_request_id'] = request_id
                if action in ORDER_ACTIONS | SNAPSHOT_ACTIONS and (any(a.internal_id in self._busy for a in self._assets.values()) or 'acquire:'+self._game in self._busy):
                    raise RuntimeError('当前游戏存在未完成写入，请等待后刷新')
                if action not in ORDER_ACTIONS and 'order:'+self._game in self._busy:
                    raise RuntimeError('正在保存加载顺序，请等待')
                if key in self._busy or request_id in self._requests or len(self._requests) >= 32:
                    raise RuntimeError('操作正在执行，请等待')
                if action in {'deploy', 'redeploy', 'undeploy'} and self.resources is None:
                    raise PermissionError('缺少已准入的隔离部署资源上下文')
                self._busy.add(key)
                self._requests.add(request_id)
                accepted = True
            if action in OTHER_GAME_ACTIONS:
                from frontend.other_game_ops import create as create_other_game, rename as rename_other_game
                try:
                    result = create_other_game(self, args) if action == 'other-game-create' else rename_other_game(self, args)
                finally:
                    self._busy.discard(args['_busy_key'])
                self.response.emit(json.dumps({'request': request_id, 'result': result}, ensure_ascii=False))
                return
            if action == 'open-source':
                asset,_=self._command_asset(args)
                from frontend import host_ops
                if not host_ops.get().open_url(mod_source_url(self,asset)):raise RuntimeError('Windows 无法打开来源网页')
                self._busy.discard(args['_busy_key'])
                self.response.emit(json.dumps({'request':request_id,'result':{'success':True,'message':'已打开官方来源网页'}}))
            elif action in ('save-offline','refresh-metadata'):
                # Resolve existing system proxy outside the filesystem write scope.
                from services.proxy_resolver import resolve_proxy
                resolve_proxy()
                self.pool.start(_CommandTask(self,request_id,action,args))
            elif action in ('cover','import-offline','custom-deploy-pick'):
                if pick_mod_file(self,request_id,action,args):self.pool.start(_CommandTask(self,request_id,action,args))
            elif action == 'game-directory-pick':
                pick_game_directory(self,request_id,args)
            elif action=='collection-cover-pick':
                from frontend import host_ops
                selected=host_ops.get().pick_open_file('选择合集封面','Images (*.png *.jpg *.jpeg *.jfif *.webp)')
                self._command_game(args)
                if not selected:
                    self._busy.discard(args['_busy_key'])
                    self.response.emit(json.dumps({'request':request_id,'result':{'cancelled':True}}))
                else:
                    args['_selected_source']=str(self.resources.select_input(selected))
                    self.pool.start(_CommandTask(self,request_id,action,args))
            elif action in OFFLINE_ACTIONS:
                start_offline(self,request_id,action,args)
            elif action in BATCH_SHARE_ACTIONS:
                start_batch_share(self,request_id,action,args)
            elif action in WORKSHOP_ACTIONS:
                args['_action']=action
                args['_full_sync']=action=='workshop-sync-all' or bool(args.get('resume'))
                start_workshop(self,request_id,args)
            elif action == 'content-open':
                from services.cloud_backup.current_index import has_current
                if has_current(self.adapter.db, args['internal_id']):
                    self.pool.start(_CommandTask(self,request_id,action,args))
                    return
                with self._lock,self.resources.bind():
                    self._command_game(args)
                    _,path=registration_managed(self,args)
                from frontend import host_ops
                if not host_ops.get().open_path(path):
                    raise RuntimeError('无法打开已验证的托管目录')
                self._busy.discard(args['_busy_key'])
                self.response.emit(json.dumps({'request':request_id,'result':{'success':True,'managed_path':str(path),'message':'已打开当前 Mod 托管目录'}}))
            elif action == 'cloud-replace-zip':
                from frontend import host_ops
                from desktop.smm_runtime.pipe_session import IpcHostOps
                if args.get('_host_drop_failed'):
                    raise ValueError('无法读取拖放的本地 ZIP 文件。')
                if args.get('_host_drop') and not isinstance(host_ops.get(), IpcHostOps):
                    raise PermissionError('本地拖放必须由正式宿主提供源文件。')
                chosen = args.get('_host_drop') or host_ops.get().pick_open_file(
                    '替换当前 Mod 的云端资产', 'ZIP (*.zip)'
                )
                self._command_asset(args)
                if not chosen:
                    self._busy.discard(args['_busy_key'])
                    self.response.emit(json.dumps({'request':request_id,'result':{'cancelled':True}}))
                    return
                args['_selected_source'] = str(self.resources.select_input(chosen))
                self.pool.start(_CommandTask(self,request_id,action,args))
            elif action in ACQUISITION_ACTIONS:
                start_acquisition(self,request_id,action,args)
            elif action in {'deploy', 'redeploy', 'undeploy'}:
                self._start_deploy(request_id, action, args)
            elif action in ORDER_ACTIONS:
                # WebChannel slots run on the GUI thread. Order-save must stay
                # there: the same work on a QThreadPool worker collapses to
                # tens of seconds while Qt processEvents/WebEngine pumps
                # (cross-thread SQLite/IO under the UI event loop). Main-thread
                # save stays ~0.1s for 43 WH3 members.
                from contextlib import nullcontext
                try:
                    with self.resources.bind() if self.resources else nullcontext():
                        result = self.execute_command(action, args)
                    message = {'request': request_id, 'result': result}
                except Exception as exc:
                    message = {'request': request_id, 'error': str(exc)}
                finally:
                    with self._lock:
                        self._busy.discard(args['_busy_key'])
                        self._requests.discard(request_id)
                self.response.emit(json.dumps(message, ensure_ascii=False))
                return
            elif action in SNAPSHOT_ACTIONS:
                self._order_pool.start(_CommandTask(self, request_id, action, args))
            else:
                self.pool.start(_CommandTask(self, request_id, action, args))
        except Exception as exc:
            if accepted:
                with self._lock:
                    self._busy.discard(args['_busy_key'])
                    self._requests.discard(request_id)
                    if action in ACQUISITION_ACTIONS and not action.startswith('pick-import-'):
                        self._acquisition[request_id]={'id':request_id,'game':str(args['game']),'game_name':str(args['game']),'action':action,'name':str(args.get('title') or args.get('internal_id') or '未提交资源'),'state':'failed','message':str(exc)}
            self.response.emit(json.dumps({'request': request_id, 'error': str(exc)}, ensure_ascii=False))

    def _start_deploy(self, request_id, action, args):
        from services.deploy import ModDeployer
        from ui.deploy_thread import DeployWorker
        def preflight():
            with self._lock:
                if self._closed:
                    raise RuntimeError('窗口正在关闭')
                asset, info = self._command_asset(args)
            policy = self.inspector_actions(asset, info.source_url)
            choice = policy['undeploy'] if action == 'undeploy' else policy['primary']
            if not choice or choice['id'] != action or not choice['enabled']:
                raise PermissionError(choice['reason'] if choice else '部署状态不允许该操作')
        deployer = ModDeployer(library_root=self.resources.path('mod'), db=self.adapter.db,
                               resources=self.resources)
        def progress(text):
            self.response.emit(json.dumps({'request': request_id, 'progress': str(text)}, ensure_ascii=False))
        deployer.progress = progress
        worker = DeployWorker(args['internal_id'], self.resources.path('mod'), self,
                              action=action, deployer=deployer, resources=self.resources,
                              preflight=preflight)
        self._jobs[request_id] = worker
        def terminal(payload):
            with self._lock:
                self._busy.discard(args['internal_id'])
            success = bool(payload.get('success')) and payload.get('status') == 'SUCCESS'
            message = {'request': request_id}
            if success:
                result = {'internal_id': args['internal_id'], 'game': str(args['game']),
                    'snapshot': args['snapshot'], 'action': action, 'success': True, 'deployment': payload}
                # Undeploy may restore pre-deploy originals; tell the UI so leftover
                # disk files are not mistaken for a failed removal.
                if action == 'undeploy':
                    restored = int(payload.get('restored_files') or 0)
                    removed = int(payload.get('removed_files') or 0)
                    if restored > 0:
                        result['message'] = (
                            f'取消部署成功：已移除 {removed} 个托管文件，'
                            f'并恢复 {restored} 个安装前已存在的原文件'
                        )
                warnings = [str(item) for item in (payload.get('warnings') or []) if str(item).strip()]
                if warnings:
                    prefix = result.get('message')
                    result['message'] = (str(prefix) + ' ' if prefix else '') + ' '.join(warnings)
                    result['warnings'] = warnings
                message['result'] = result
            else:
                message['error'] = str(payload.get('error') or '部署未成功')
            self.response.emit(json.dumps(message, ensure_ascii=False))
        worker.deploy_finished.connect(terminal)
        worker.deploy_failed.connect(terminal)
        worker.finished.connect(lambda: (self._jobs.pop(request_id, None), worker.deleteLater()))
        worker.start()

    def _command_asset(self, args):
        from core.other_game_group import is_custom_app_id, is_other_group_key
        asset = self._assets.get(args.get('token'))
        if (asset is None or args.get('snapshot') != self._generation
                or self._snapshots.get(args.get('token')) != self._generation
                or str(args.get('game')) != self._game
                or args.get('internal_id') != asset.internal_id):
            raise RuntimeError('资产或游戏上下文已变化，请刷新后重试')
        info = self.adapter.verify(asset)
        # 「其它」aggregates many custom (negative) app_ids; never require
        # info.app_id == virtual group key.
        if is_other_group_key(self._game):
            if not is_custom_app_id(info.app_id):
                raise RuntimeError('游戏身份不匹配')
        elif str(info.app_id) != self._game:
            raise RuntimeError('游戏身份不匹配')
        return asset, info

    def execute_command(self, action, args):
        # Recheck inside the worker, then retain both locks through the DAL write.
        # A game switch may invalidate a queued command but cannot rebind one.
        self.adapter._write()
        if action=='mod-deregister':return deregister_mod(self,args)
        if action in BATCH_ACTIONS:
            return execute_batch(self,action,args)
        if action in ASSET_ACTIONS:
            return execute_asset(self,action,args)
        if action in TYPE_ACTIONS:
            return execute_type(self,action,args)
        if action in MOD_ACTIONS:
            return execute_mod_operation(self,action,args)
        if action == 'settings-save':
            return save_app_settings(self,args)
        if action == 'game-create':
            return create_game(self,args)
        if action == 'game-config-save':
            return save_game_config(self,args)
        if action in REGISTRATION_ACTIONS:
            return execute_registration(self,action,args)
        if action in SNAPSHOT_ACTIONS:
            return execute_snapshot(self,action,args)
        if action in ORDER_ACTIONS:
            return execute_order(self,action,args)
        if action in ORGANIZE_ACTIONS:
            return self.execute_organize(action, args)
        with self._lock, self.adapter.db._lock:
            if self._closed:
                raise RuntimeError('窗口正在关闭')
            asset, info = self._command_asset(args)
            payload = {'display_name': info.user_display_name,
                       'custom_description': info.custom_description,
                       'user_notes': info.user_notes, 'favorite': info.favorite}
            if action == 'favorite-set':
                if type(args.get('value')) is not bool:
                    raise ValueError('收藏状态必须为布尔值')
                payload['favorite'] = args['value']
            elif action == 'metadata-save':
                fields = args.get('fields')
                limits = {'display_name': 300, 'custom_description': 50000, 'user_notes': 10000, 'category': 200,
                          'platform':30,'source_url':4000,'custom_deploy_path':4000,'game_version':30}
                if not isinstance(fields, dict) or not {'display_name','custom_description','user_notes'}<=set(fields) or set(fields)-(set(limits)|{'type_id'}):
                    raise ValueError('编辑字段不符合白名单')
                for key, value in fields.items():
                    if key == 'type_id':
                        validate_type_selection(type_state(self, args), args.get('type_version'), value)
                        continue
                    limit=limits[key]
                    if not isinstance(value, str) or len(value) > limit:
                        raise ValueError('编辑内容超出允许长度')
                if 'platform' in fields:
                    from core.mod_platform import normalize_platform_if_known,get_available_sources
                    game=self.adapter.db.get_game(info.app_id)
                    if normalize_platform_if_known(fields['platform']) not in {p for p,label in get_available_sources(game.name,info.app_id)}:raise ValueError('该游戏不支持所选来源')
                if fields.get('source_url'):
                    url=urlsplit(fields['source_url'])
                    if url.scheme not in ('http','https') or not url.hostname or url.username or url.password or any(ord(c)<32 for c in fields['source_url']):raise ValueError('来源地址必须是合法 HTTP/HTTPS URL')
                if 'game_version' in fields:
                    from core.witcher3_game_version import is_witcher3_game,validate_witcher3_game_version
                    if not is_witcher3_game('',info.app_id):raise ValueError('仅 Witcher 3 支持版本字段')
                    validate_witcher3_game_version(fields['game_version'])
                custom=fields.get('custom_deploy_path',info.custom_deploy_path)
                if custom and custom!=info.custom_deploy_path:
                    from services.business_resources import checked_resource_path
                    path=Path(custom);checked_resource_path(path.resolve(),path)
                    if not path.is_dir() or str(path.resolve())!=self._custom_paths.get(asset.internal_id):raise ValueError('请通过目录选择器指定自定义部署目录')
                payload.update(fields)
            else:
                raise PermissionError('Unsupported business command')
            self.adapter.db.update_mod_user_metadata(asset.mod_pk, payload)
            saved = {'internal_id': asset.internal_id, 'game': self._game,
                     'snapshot': self._generation, 'action': action, 'success': True}
        if action == 'metadata-save' and self.resources is not None:
            projection_ok = True
            try:
                with self.resources.bind():
                    try:
                        folder = self.adapter.folder(asset)
                    except FileNotFoundError:
                        from services.mod_presence import persist_entity_metadata_to_backup
                        projection_ok = persist_entity_metadata_to_backup(asset.mod_pk, db=self.adapter.db)
                    else:
                        from services.info_sidecar import write_sidecar_for_mod
                        projection_ok = write_sidecar_for_mod(folder, asset.mod_pk, db=self.adapter.db) is not None
            except Exception:
                logger.exception('Mod %s saved, but metadata projection failed', asset.mod_pk)
                projection_ok = False
            if not projection_ok:
                saved['message'] = 'Mod 信息已保存到资产库，归档元数据同步失败。'
        return saved

    def _command_game(self, args):
        if (self._closed or args.get('snapshot') != self._generation
                or str(args.get('game')) != self._game
                or self._game not in {g.key for g in self.adapter.games()}):
            raise RuntimeError('游戏或资产快照已变化，请刷新后重试')

    @staticmethod
    def _version(value):
        return hashlib.sha256(json.dumps(value, sort_keys=True, ensure_ascii=False).encode()).hexdigest()

    def collection_version(self, record):
        return self._version([asdict(record), sorted(self.adapter.db.list_collection_member_ids(record.collection_id))])

    def tag_state(self, asset):
        info = self.adapter.verify(asset)
        tags = self.adapter.db.get_category_tags(asset.mod_pk)
        return {'tags': tags, 'available': self.adapter.db.list_all_category_tags(app_id=info.app_id),
                'version': self._version(sorted(tags)), 'internal_id': asset.internal_id}

    def execute_organize(self, action, args):
        from services import collection
        from core.other_game_group import is_other_group_key
        self.adapter._write()
        if self.resources is None:
            raise PermissionError('缺少标签与合集的隔离资源上下文')
        db = self.adapter.db
        with self._lock, db._lock, self.resources.bind():
            self._command_game(args)
            try:
                changed = 1
                result = {'game': self._game, 'action': action}
                if is_other_group_key(self._game) and action.startswith('collection-'):
                    raise PermissionError('「其它」聚合多款游戏：合集须在所属真实游戏上下文中管理，不能跨游戏合并')
                if action in ('tag-add', 'tag-remove'):
                    asset, _ = self._command_asset(args)
                    state = self.tag_state(asset)
                    if args.get('version') != state['version']:
                        raise RuntimeError('标签已经变化，请关闭后重新打开标签管理')
                    label = args.get('label')
                    if (not isinstance(label, str) or not label.strip() or len(label) > 80
                            or any(ord(c) < 32 or ord(c) == 127 for c in label)):
                        raise ValueError('标签须为 1–80 个字符，不能包含控制字符')
                    label = label.strip()
                    if action == 'tag-add':
                        changed = int(label not in state['tags'])
                        if changed:
                            db.add_mod_tag(asset.mod_pk, 'category', label)
                    else:
                        changed = db.remove_mod_tag(asset.mod_pk, 'category', label)
                    result.update(self.tag_state(asset))
                elif action == 'collection-create':
                    name = self._collection_name(args.get('name'))
                    record = collection.create_collection(self._game, name, db=db)
                    result['collection_id'] = str(record.collection_id)
                elif action=='collection-move':
                    records=collection.list_collections(self._game,db=db)
                    signature=[[str(c.collection_id),self.collection_version(c)] for c in records]
                    if args.get('versions')!=signature:raise RuntimeError('合集列表已变化，请刷新后重试')
                    ids=[str(c.collection_id) for c in records]
                    if args.get('source') not in ids or args.get('target') not in ids:raise ValueError('合集不属于当前游戏')
                    order=collection.move_collection_in_order(ids,args['source'],args['target'])
                    collection.reorder_collections(self._game,order,db=db)
                elif action in ('collection-rename', 'collection-delete', 'collection-add', 'collection-remove','collection-cover-pick','collection-cover-member'):
                    record = collection.get_collection(args.get('collection_id'), db=db)
                    if record is None or str(record.app_id) != self._game:
                        raise ValueError('合集不存在或不属于当前游戏')
                    if args.get('version') != self.collection_version(record):
                        raise RuntimeError('合集已经变化，请刷新后重试')
                    if action == 'collection-rename':
                        collection.rename_collection(record.collection_id, self._collection_name(args.get('name')), db=db)
                    elif action=='collection-cover-pick':
                        collection.set_collection_cover(record.collection_id,self.resources.validate(args['_selected_source']),db=db)
                    elif action=='collection-cover-member':
                        iid=args.get('internal_id')
                        if not isinstance(iid,str) or str(UUID(iid))!=iid:raise ValueError('成员必须使用冻结 UUID')
                        collection.set_collection_cover_from_member(record.collection_id,iid,db=db)
                    elif action == 'collection-delete':
                        if args.get('confirm') is not True:
                            raise ValueError('请确认仅删除合集及组织关系')
                        collection.delete_collection(record.collection_id, db=db)
                    else:
                        ids = args.get('internal_ids')
                        if not isinstance(ids, list) or not ids or len(ids) > 500:
                            raise ValueError('请选择 1–500 个同游戏 Mod')
                        for token in ids:
                            if not isinstance(token, str) or str(UUID(token)) != token:
                                raise ValueError('成员必须使用冻结 UUID')
                            pk = db.find_mod_by_internal_id(token)
                            info = db.get_mod_deploy_info(pk) if pk else None
                            if info is None or str(info.app_id) != self._game:
                                raise ValueError('不能使用其他游戏或失效的 Mod')
                        method = collection.add_mods_to_collection if action == 'collection-add' else collection.remove_mods_from_collection
                        changed = method(record.collection_id, ids, db=db)
                    result['collection_id'] = str(record.collection_id)
                else:
                    raise PermissionError('Unsupported organisation command')
                return {**result, 'success': True, 'changed': changed}
            except Exception:
                db._conn.rollback()
                raise

    @staticmethod
    def _collection_name(value):
        if (not isinstance(value, str) or not value.strip() or len(value) > 100
                or any(ord(c) < 32 or ord(c) == 127 for c in value)):
            raise ValueError('合集名称须为 1–100 个字符，不能包含控制字符')
        return value.strip()

    def _inspector_detail_payload(
        self, asset, info, *, description, source, size, evidence, actions, preview,
    ):
        return {
            'size': size,
            'deployment_evidence': evidence,
            'html': render_description(description),
            'description': description,
            'source': source,
            'preview': bool(preview),
            'internal_id': asset.internal_id,
            'workspace_id': asset.workspace_id,
            'mod_pk': asset.mod_pk,
            'source_url': info.source_url,
            'path': asset.managed_path,
            'notes': info.user_notes,
            'files': info.mod_files_json,
            'editable': {
                'display_name': info.user_display_name or '',
                'custom_description': info.custom_description or '',
                'user_notes': info.user_notes or '',
                'category': info.category or '',
            },
            'advanced': {
                'platform': info.platform,
                'source_url': info.source_url or '',
                'custom_deploy_path': info.custom_deploy_path or '',
                'game_version': info.game_version or '',
                'witcher3': int(info.app_id) == 292030,
            },
            'type_id': self.adapter.db.get_mod_type_id(asset.mod_pk),
            'tags': self.adapter.db.get_category_tags(asset.mod_pk),
            'actions': actions,
        }

    def inspector_actions_preview(self, asset):
        """SQLite deploy_status label only — mutating commands stay disabled."""
        with self.adapter.db._lock:
            row = self.adapter.db._conn.execute(
                "SELECT deploy_status FROM mods WHERE mod_id = ?",
                (asset.mod_pk,),
            ).fetchone()
        state = str(row['deploy_status'] or '') if row else ''
        reason = '正在确认部署授权与资源完整性；预览不可执行写入'
        if state == 'deployed':
            primary = {'id': 'redeploy', 'label': '重新部署', 'icon': 'refresh-cw',
                       'enabled': False, 'reason': reason}
            undeploy = {'id': 'undeploy', 'label': '取消部署', 'icon': 'package-minus',
                        'enabled': False, 'reason': reason}
        elif state == 'not_deployed':
            primary = {'id': 'deploy', 'label': '部署', 'icon': 'play',
                       'enabled': False, 'reason': reason}
            undeploy = None
        elif state == 'failed':
            primary = {'id': 'deploy', 'label': '重试部署', 'icon': 'refresh-cw',
                       'enabled': False, 'reason': reason}
            undeploy = None
        else:
            primary = {'id': 'unconfirmed', 'label': '确认状态中', 'icon': 'circle-alert',
                       'enabled': False, 'reason': reason}
            undeploy = None
        edit = {'id': 'edit', 'label': '编辑', 'icon': 'pencil',
                'enabled': False, 'reason': reason}
        return {'state': state or 'unknown', 'primary': primary, 'undeploy': undeploy,
                'edit': edit, 'menu': []}

    def inspector_actions(self, asset, source_url):
        from services.cloud_backup.current_index import has_current

        published = has_current(self.adapter.db, asset.internal_id)
        # Use the raw persisted fact: DAL list/display fallbacks turn empty status
        # into not_deployed. That fallback must not choose an operation slot.
        with self.adapter.db._lock:
            row = self.adapter.db._conn.execute(
                "SELECT internal_id, deploy_status, identity_status, content_status, "
                "is_invalid, conflict_status, platform FROM mods WHERE mod_id = ?",
                (asset.mod_pk,),
            ).fetchone()
        state = str(row['deploy_status'] or '') if row else ''
        source_platform=str(row['platform'] if row else asset.platform).lower()
        identity_ok = row is not None and str(row['internal_id']) == asset.internal_id
        try:
            UUID(asset.internal_id)
        except ValueError:
            identity_ok = False
        if not identity_ok:
            state = 'unknown'
        reason = '只读预览：未开放可写业务桥接'
        if not identity_ok or str(row['identity_status'] or '') not in ('', 'ok'):
            reason = '身份异常，不能执行部署；' + reason
        elif row['content_status'] == 'content_missing':
            reason = '内容缺失，不能执行部署；' + reason
        elif row['is_invalid'] or str(row['conflict_status'] or 'none') != 'none':
            reason = '存在异常或冲突标记，部署前置条件尚未验证；' + reason

        def action(key, label, icon, why):
            if self.adapter.writable:
                why = '该操作尚未完成可写迁移' if '只读预览' in why else why
            if key=='mod-deregister' and self.resources is not None and self.adapter.writable and identity_ok:
                return {'id':key,'label':label,'icon':icon,'enabled':True,'reason':''}
            if key in ('asset-management','tags','content-add','content-rescan','open-folder',
                       'cloud-replace-zip','cloud-publish-current','cloud-sync-workspace',
                       'enabled-set','mod-collections') and self.resources is not None and self.adapter.writable and identity_ok:
                if key == 'mod-collections':
                    from core.other_game_group import is_other_group_key
                    if is_other_group_key(str(self._game or '')):
                        return {'id': key, 'label': label, 'icon': icon, 'enabled': False,
                                'reason': '合集须在所属真实游戏中管理'}
                return {'id': key, 'label': label, 'icon': icon, 'enabled': True, 'reason': ''}
            if key in MOD_ACTIONS and self.adapter.writable and self.resources is not None and identity_ok:
                why=''
                try:
                    if key=='open-source':mod_source_url(self,asset)
                    elif key=='open-offline':
                        from services.offline.paths import resolve_offline_page
                        from services.info_asset_runtime import probe_offline_open
                        if not (asset.managed_path and resolve_offline_page(Path(asset.managed_path))) and not (lambda p: p.cache_hit or p.can_materialize)(probe_offline_open(asset.managed_path or None,mod_id=str(asset.mod_pk))):
                            why='未保存离线页面'
                    elif key=='save-offline' and source_platform not in ('steam','github','mod.io','modio'):why='此来源没有离线保存服务'
                    elif key=='import-offline' and source_platform!='nexus':why='旧版手动关联 HTML/MHTML 仅支持 Nexus'
                    elif key=='refresh-metadata':
                        platform=source_platform
                        if platform not in ('nexus','github','other','mod.io','modio','steam'):why='此来源没有原版元数据刷新服务'
                    if (not published and key not in ('open-source','cover','open-offline')
                            and not (asset.managed_path and Path(asset.managed_path).is_dir())):
                        why='托管目录缺失，需先补齐资源'
                except Exception as exc:why=str(exc)
                return {'id':key,'label':label,'icon':icon,'enabled':not bool(why),'reason':why}
            if key == 'edit' and self.adapter.writable and identity_ok:
                return {'id': key, 'label': label, 'icon': icon, 'enabled': True, 'reason': ''}
            return {'id': key, 'label': label, 'icon': icon, 'enabled': False, 'reason': why}

        deploy_allowed = False
        strategy_approved = False
        deploy_reason = '缺少已准入的隔离部署资源上下文'
        if self.resources is not None and identity_ok:
            try:
                with self.resources.bind():
                    self.resources.validate_deploy(asset.internal_id, scan=False, require_payload=False)
                    from services.mod_presence import deployment_capability
                    capability = deployment_capability(asset.mod_pk, db=self.adapter.db)
                    deploy_allowed = capability.allowed
                    deploy_reason = capability.reason or ''
                strategy_approved = True
                if deploy_allowed:
                    with self.resources.bind():
                        self.resources.validate_deploy(asset.internal_id, scan=False)
                if str(row['identity_status'] or '') not in ('', 'ok') or (row['content_status'] == 'content_missing' and capability.source_kind not in ('workshop', 'cloud')) or row['is_invalid'] or str(row['conflict_status'] or 'none') != 'none':
                    deploy_allowed, deploy_reason = False, '存在身份异常、失效或冲突标记'
            except Exception as exc:
                deploy_allowed = False
                deploy_reason = str(exc)

        def deploy_action(key, label, glyph):
            enabled = self.adapter.writable and strategy_approved and identity_ok and (key == 'undeploy' or deploy_allowed)
            hint = deploy_reason if '云端拉取' in deploy_reason else ''
            return {'id': key, 'label': label, 'icon': glyph, 'enabled': enabled,
                    'reason': hint if enabled else deploy_reason if self.adapter.writable else reason}

        if state == 'deployed':
            primary = deploy_action('redeploy', '重新部署', 'refresh-cw')
        elif state == 'not_deployed':
            primary = deploy_action('deploy', '部署', 'play')
        elif state == 'failed':
            # A confirmed failed command may be retried through the original
            # Deployer's recovery checks. Unknown status remains non-actionable.
            primary = deploy_action('deploy', '重试部署', 'refresh-cw')
        else:
            primary = action('unconfirmed', '状态异常' if state == 'failed' else '状态待确认',
                             'circle-alert', '部署状态未确认，不能默认按未部署处理；' + reason)
        try:
            url = str(source_url or '').strip()
            parsed = urlsplit(url)
            valid_url = (parsed.scheme in ('http', 'https') and bool(parsed.hostname)
                         and not parsed.username and not parsed.password
                         and not any(ord(c) < 32 or ord(c) == 127 for c in url))
        except ValueError:
            valid_url = False
        opening = '只读预览：尚未准入安全外部打开桥接'
        source_label = '打开创意工坊网页' if source_platform == 'steam' else '打开来源网页'
        source_item = action('open-source', source_label, 'external-link', opening if valid_url else '来源 URL 未通过校验；' + opening)
        offline_item = action('open-offline', '查看离线快照', 'file-text', '离线打开可能触发 CAS 资源物化；当前只读桥接未开放')
        if offline_item['enabled']:
            link_item = dict(offline_item)
            if source_item['enabled']:
                link_item['companion'] = {'id': 'open-source', 'label': '原网页', 'enabled': True, 'reason': '打开原来源网页'}
        else:
            link_item = source_item
        folder_item = action('open-folder', '打开本地文件夹', 'folder', '目录身份及路径未准入打开校验；' + opening)
        collection_item = action('mod-collections', '加入 / 移出 Mod 合集', 'layers', '只读模式：不能修改合集')
        enabled_item = action('enabled-set', '切换禁用状态', 'eye-off', '只读模式：不能切换启用状态')
        if enabled_item['enabled'] and identity_ok:
            mod_enabled = self.adapter.db.is_mod_enabled(asset.mod_pk)
            enabled_item['reason'] = '当前已启用，点击后禁用' if mod_enabled else '当前已禁用，点击后恢复启用'
        reregister_item = action('content-rescan', '重新注册', 'refresh', '只读模式：不允许更新内容状态')
        if reregister_item['enabled']:
            reregister_item['reason'] = '重新识别已登记内容，不新建 Mod'
        remove_item = action('mod-deregister', '从 SMM 移除 Mod...', 'circle-alert', '只读模式：不可注销记录')
        return {'state': state, 'primary': primary,
                'undeploy': deploy_action('undeploy', '取消部署', 'package-minus') if state == 'deployed' else None,
                'edit': action('edit', '编辑', 'pencil', '只读预览：编辑信息会写入 SQLite'),
                'menu': [
                    folder_item,
                    link_item,
                    collection_item,
                    enabled_item,
                    {'id': 'separator'},
                    reregister_item,
                    remove_item,
                ]}

    def _bootstrap_games(self) -> list[dict]:
        """Game list plus the shared cover. Local files only; the CDN fill stays off this read."""
        from services.game_cover import GameCoverService
        covers = GameCoverService()
        rows = []
        for game in self.adapter.games():
            row = asdict(game)
            try:
                app_id = int(str(game.app_id or "0"))
            except (TypeError, ValueError):
                app_id = 0
            cover_url = ""
            if app_id > 0:
                path = covers.ensure(app_id, network=False)
                if path is not None:
                    cover_url = _jpeg_data_url(self, app_id, path)
                elif not os.environ.get("PYTEST_CURRENT_TEST"):
                    covers.ensure_async(app_id)
            row["cover_url"] = cover_url
            rows.append(row)
        return rows

    def execute(self, operation, args):
        if operation == 'cloud-asset-states':
            from services.cloud_backup.current_index import statuses
            with self._lock:
                self._command_game(args)
                identities = {asset.internal_id for token, asset in self._assets.items()
                              if self._snapshots.get(token) == self._generation}
                rows = statuses(self.adapter.db, identities)
                archive = _archive_failed_keys(self, self._game)
                from services.cloud_metadata_sync import failed_metadata_canonical_ids
                metadata_failed = failed_metadata_canonical_ids()
                assets = {asset.internal_id: asset for asset in self._assets.values()}
                return {
                    uid: _display_cloud_status(rows.get(uid) or {}, assets.get(uid), archive, metadata_failed)
                    for uid in identities
                }
        if operation == 'cloud-state':
            from frontend.cloud_backup import cloud_state
            return cloud_state(self, args)
        if operation=='deregister-preview':
            with self._lock,self.adapter.db._lock:return removal_state(self,args)
        if operation=='conflict-report':
            with self._lock,self.adapter.db._lock:
                return conflict_report(self,args)
        if operation=='game-path-check':
            with self._lock,self.adapter.db._lock:
                return check_game_paths(self,args)
        if operation=='batch-management':
            with self._lock,self.adapter.db._lock:
                return batch_state(self,args)
        if operation=='asset-management':
            with self._lock,self.adapter.db._lock:
                return asset_state(self,args)
        if operation=='mod-types':
            with self._lock,self.adapter.db._lock:
                return type_state(self,args)
        if operation=='offline-preview':
            with self._lock,self.adapter.db._lock:
                return preview_offline(self,args)
        if operation=='batch-share-preview':
            with self._lock,self.adapter.db._lock:
                return preview_batch_share(self,args)
        if operation=='workshop-scan':
            with self._lock,self.adapter.db._lock:
                return scan_workshop(self,args)
        if operation=='registration-preview':
            with self._lock,self.adapter.db._lock:
                return registration_preview(self,args)
        if operation=='deployment-snapshots':
            with self._lock,self.adapter.db._lock:
                # Native readonly connections intentionally deny transaction commands.
                # data_version detects commits by other connections without weakening that guard.
                for _ in range(2):
                    before = self.adapter.db._conn.execute('PRAGMA data_version').fetchone()[0]
                    result = snapshot_state(self,args)
                    if before == self.adapter.db._conn.execute('PRAGMA data_version').fetchone()[0]:
                        return result
                raise RuntimeError('数据库正在变化，请刷新后重试')
        if operation=='deployment':
            diagnose = args.get('diagnose', True)
            if diagnose is not True and diagnose is not False:
                diagnose = True
            with self._lock,self.adapter.db._lock:
                return order_state(self,args,diagnose=bool(diagnose))
        if operation == 'app-settings':
            return app_settings_state(self)
        if operation == 'metadata-sync':
            from services.cloud_metadata_sync import metadata_status
            return metadata_status()
        if operation == 'game-config':
            with self._lock,self.adapter.db._lock:
                return game_config_state(self,args)
        if operation == 'acquisition':
            from core.other_game_group import is_other_group_key
            with self._lock, self.adapter.db._lock:
                requested = str(args.get('game') or '').strip()
                if requested:
                    apply_game = is_other_group_key(requested)
                    if not apply_game:
                        try:
                            apply_game = self.adapter.db._conn.execute(
                                'SELECT 1 FROM games WHERE app_id=?', (int(requested),)
                            ).fetchone() is not None
                        except (TypeError, ValueError):
                            apply_game = False
                    if apply_game:
                        self._game = requested
                other_group = is_other_group_key(self._game)
                if other_group:
                    game_config = None
                    eligible = set()
                else:
                    game_id = int(self._game or 0)
                    game_config = self.adapter.db.get_game_deploy_config(game_id)
                    eligible = {str(row[0]) for row in self.adapter.db._conn.execute(
                        "SELECT mod_id FROM mods WHERE app_id=? AND LOWER(platform)='steam' AND COALESCE(official_metadata_synced,0)=0",
                        (game_id,))}
                candidates=[{'token':token,'internal_id':asset.internal_id,'name':asset.name} for token,asset in self._assets.items() if str(asset.mod_pk) in eligible and self._snapshots.get(token)==self._generation]
                game_name, header_url, checkpoint = '', '', None
                scoped = scope_acquisition_state(self._game, [], {})
                surface = workshop_surface('')
                if not other_group:
                    game_row = self.adapter.db._conn.execute(
                        'SELECT name, header_url FROM games WHERE app_id=?', (game_id,)
                    ).fetchone()
                    if game_row is not None:
                        game_name, header_url = str(game_row['name'] or ''), str(game_row['header_url'] or '')
                    from services.game_header import cached_header, ensure_header_async
                    banner = cached_header(game_id)
                    if banner is None:
                        banner = _library_header_file(
                            game_id,
                            game_config.workshop_path if game_config else '',
                            game_config.install_path if game_config else '',
                        )
                    if banner is not None:
                        try:
                            from services.game_cover import GameCoverService
                            stored = GameCoverService().store_bytes(game_id, banner.read_bytes())
                            if stored is not None:
                                banner = stored
                        except (OSError, RuntimeError):
                            pass
                        encoded = _jpeg_data_url(self, game_id, banner)
                        if encoded:
                            header_url = encoded
                    elif not os.environ.get('PYTEST_CURRENT_TEST'):
                        ensure_header_async(game_id, on_ready=self._notify_game_header)
                    if not header_url.startswith(('http://', 'https://', 'data:')):
                        header_url = ''
                    surface = workshop_surface(game_config.workshop_path if game_config else '')
                    services_by_game = {}
                    own_service = None
                    for request_id, worker in list(self._jobs.items()):
                        job = self._acquisition.get(request_id) or {}
                        job_game = str(job.get('game') or '')
                        svc = getattr(worker, '_service', None)
                        if not job_game or svc is None:
                            continue
                        if hasattr(svc, 'export_queue_view'):
                            stats, items, completed = svc.export_queue_view()
                        else:
                            stats = dict(getattr(svc, 'queue_stats', {}) or {})
                            items = list(getattr(svc, 'queue_items', []) or [])
                            completed = list(getattr(svc, 'completed_items', []) or [])
                        services_by_game[job_game] = {
                            'stats': stats,
                            'items': items,
                            'completed_items': completed,
                            'game_name': job.get('game_name') or job_game,
                            'paused': bool(svc._pause.is_set()),
                        }
                        if job_game == str(game_id):
                            own_service = svc
                    scoped = scope_acquisition_state(
                        self._game, list(self._acquisition.values()), services_by_game,
                    )
                    present = self.adapter.db._conn.execute(
                        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='workshop_sync_checkpoint'"
                    ).fetchone()
                    if present:
                        import json as _json
                        row = self.adapter.db._conn.execute(
                            'SELECT * FROM workshop_sync_checkpoint WHERE app_id=?', (game_id,)
                        ).fetchone()
                        if row is not None:
                            state = str(row['state'] or '')
                            if state == 'running' and own_service is None:
                                state = 'interrupted'
                                self.adapter.db._conn.execute(
                                    "UPDATE workshop_sync_checkpoint SET state='interrupted' WHERE app_id=?",
                                    (game_id,),
                                )
                                self.adapter.db._conn.commit()
                            try:
                                pending = _json.loads(row['pending_json'] or '[]')
                                done = _json.loads(row['done_json'] or '[]')
                            except ValueError:
                                pending, done = [], []
                            changes = []
                            if 'changes_json' in row.keys():
                                try:
                                    loaded = _json.loads(row['changes_json'] or '[]')
                                    changes = loaded if isinstance(loaded, list) else []
                                except ValueError:
                                    changes = []
                            checkpoint = {
                                'state': state,
                                'total': int(row['total'] or 0),
                                'skipped': int(row['skipped'] or 0),
                                'pending': pending,
                                'done': done,
                                'changes': changes,
                                'message': str(row['message'] or ''),
                            }
                return {'game':self._game,'game_name':game_name,'header_url':header_url,
                    'checkpoint':checkpoint,'live':scoped['live'],'candidates':candidates,
                    'tasks':scoped['tasks'],'background':scoped['background'],
                    'incoming':str(self.resources.path('incoming')) if self.resources else '',
                    'archive_root':str(self.resources.path('mod')) if self.resources else '',
                    'import_allowed':bool(self.resources and self.adapter.writable),
                    'workshop_path':game_config.workshop_path if game_config else '',
                    'workshop_enabled':surface['workshop_enabled'],
                    'primary_action':surface['primary_action'],
                    'workshop_notice':surface['notice'],
                    'sync_public':bool(self.resources and self.resources.steam_public),
                    'sync_allowed':(not other_group) and bool(self.resources and (self.resources.steam_api_url or self.resources.steam_public) and self.adapter.writable)}
        if operation == 'bootstrap':
            from .registration_preferences import read as read_registration_preferences
            if getattr(self.resources, 'production', False):
                preferences = self._session_settings()
                session = {
                    'game_key': preferences.value('ui/game_key', '', str) or '',
                    'game_uuid': preferences.value('ui/game_uuid', '', str) or '',
                    'game_name': preferences.value('ui/game_filter', '', str) or '',
                    'page': preferences.value('ui/page_index', 1, int),
                }
            else:
                session = {}
            return {'games': self._bootstrap_games(), 'readOnly': not self.adapter.writable,
                    'session':session,
                    'registrationPreferences':{g.key:read_registration_preferences(g.key) for g in self.adapter.games()},
                    'registrationSources': registration_source_options(self), 'deployCommands': self.resources is not None, 'organizeCommands': self.resources is not None, 'production': bool(self.resources and type(self.resources).__name__=='ProductionResources')}
        if operation == 'library':
            from core.other_game_group import is_other_group_key
            game_key = str(args['game'])
            with self._lock:
                if '_generation' not in args:
                    self._generation += 1
                    self._game = game_key
                generation = args.get('_generation', self._generation)
            if game_key not in {g.key for g in self.adapter.games()}:
                raise LookupError('Unknown game')
            other_group = is_other_group_key(game_key)
            from .type_management import catalog
            type_catalog = catalog(self)
            if other_group:
                assets = self.adapter.assets_other_group()
                rows = {int(r['mod_pk']): r for r in self.adapter.db.list_mod_list_items(other_group=True)}
                definitions = []
            else:
                game = int(game_key)
                assets = self.adapter.assets(game)
                # Same DAL snapshot contract; no size scan, taxonomy migration or resolver writes.
                rows = {int(r['mod_pk']): r for r in self.adapter.db.list_mod_list_items(game_id=game)}
                definitions = type_catalog.list_types(game)
            from .library_query_adapter import query_projection
            query_data=query_projection(rows,self.adapter.db.get_mods_search_fields(rows),
                                        self.adapter.db.get_mods_tag_flags(rows))
            types = {t.type_id: t.name for t in definitions}
            type_names_by_game = {}
            _platform_label = {'steam': 'Steam', 'nexus': 'Nexus', 'github': 'GitHub',
                               'modio': 'mod.io', 'other': 'Other'}
            result, bindings = [], {}
            from services.cloud_backup.current_index import library_cloud_flags, statuses
            cloud_states = statuses(self.adapter.db, (asset.internal_id for asset in assets))
            cloud_hashes = {}
            mod_ids = [int(asset.mod_pk) for asset in assets]
            if mod_ids:
                marks = ",".join("?" * len(mod_ids))
                with self.adapter.db._lock:
                    for item in self.adapter.db._conn.execute(
                        f"SELECT mod_id, COALESCE(cloud_backed_up_hash, '') FROM mods WHERE mod_id IN ({marks})",
                        mod_ids,
                    ):
                        cloud_hashes[int(item[0])] = str(item[1] or "")
            archive_failed = _archive_failed_keys(self, game_key)
            from services.cloud_metadata_sync import failed_metadata_canonical_ids
            metadata_failed = failed_metadata_canonical_ids()
            for asset in assets:
                token = token_urlsafe(18)
                bindings[token] = asset
                row = rows[asset.mod_pk]
                cloud_state = cloud_states.get(asset.internal_id, {})
                source_label = (_platform_label.get(asset.platform.lower(), asset.platform) or '来源未知')
                game_name = asset.game_name or str(row.get('game_name') or '') or '未命名游戏'
                # 「其它」: card meta shows belonging game; source stays in source_platform.
                card_label = game_name if other_group else source_label
                tid = row.get('type_id')
                if other_group:
                    aid = int(asset.app_id or row.get('game_id') or 0)
                    if aid not in type_names_by_game:
                        type_names_by_game[aid] = {
                            t.type_id: t.name for t in type_catalog.list_types(aid)
                        }
                    type_label = (
                        type_names_by_game[aid].get(int(tid), '类型未知')
                        if tid is not None else '类型未知'
                    )
                else:
                    type_label = types.get(tid, '类型未知')
                cloud_flags = library_cloud_flags(
                    self.adapter.db, asset.mod_pk, asset.internal_id, row.get('last_known_path'),
                    cloud_hash=cloud_hashes.get(int(asset.mod_pk), ''),
                    published=bool(cloud_state.get('published')),
                )
                cloud_only = bool(cloud_flags['is_cloud_backed'])
                result.append({'token': token, 'internal_id': asset.internal_id,
                    'workspace_id': asset.workspace_id, 'name': asset.name,
                    'platform': card_label,
                    'source_platform': source_label,
                    'game_name': game_name if other_group else '',
                    'app_id': int(asset.app_id or row.get('game_id') or 0),
                    'meta_kind': 'game' if other_group else 'source',
                    'type_id': tid,
                    'type': type_label,
                    'size': row.get('local_size_bytes') if row.get('local_size_status') == 'ok' else None,
                    'deploy_state':row['deploy_status'],
                    'sync_status': str(row.get('sync_status') or ''),
                    'deployed': asset.deployed, 'favorite': asset.favorite,
                    'status': '' if cloud_only and asset.status in ('待补齐内容', '目录缺失') else asset.status,
                    'content_status': 'healthy' if cloud_only else row['content_status'],
                    **cloud_flags,
                    'cloud_backed': cloud_flags['is_cloud_backed'],
                    'cloud_status': _display_cloud_status(cloud_state, asset, archive_failed, metadata_failed),
                    **query_data[asset.mod_pk]})
            collections = []
            if not other_group:
                for collection in self.adapter.collections(int(game_key)):
                    members = self.adapter.members(collection.collection_id)
                    collections.append({'id': str(collection.collection_id), 'name': collection.name,
                        'cover':self.collection_cover_preview(collection),
                        'version': self.collection_version(collection),
                        'tokens': [t for t, a in bindings.items() if str(a.mod_pk) in members]})
            with self._lock:
                self._assets.update(bindings)
                self._snapshots.update({token: generation for token in bindings})
                # Retain one prior snapshot for in-flight readers, bound long-session memory.
                if len(self._assets) > max(10000, len(bindings) * 2):
                    self._assets = bindings
                    self._snapshots = {token: generation for token in bindings}
            custom_games = []
            if other_group:
                from frontend.other_game_ops import serialize_games
                custom_games = serialize_games(self.adapter.db)
            return {'assets': result, 'collections': collections, 'snapshot': generation,
                    'types': [asdict(t) for t in definitions],
                    'custom_games': custom_games}
        with self._lock:
            asset = self._assets.get(args.get('token'))
        if asset is None:
            raise LookupError('Expired asset snapshot; refresh the library')
        if operation == 'tags':
            self._command_asset(args)
            return self.tag_state(asset)
        if operation == 'ensure-managed-files':
            # Owned by Inspector file-management entry / asset-management — not
            # by every detail click. Idempotent when the disk set is unchanged.
            if not self.adapter.writable:
                raise PermissionError('只读模式：不能同步文件清单')
            ensure_other_file_list(self, asset)
            bundle = self.adapter.db.get_mod_files(asset.mod_pk)
            return {
                'internal_id': asset.internal_id,
                'files': bundle.to_json(),
                'count': len(bundle.files),
            }
        if operation == 'detail-preview':
            # DB-only first paint. No sidecar/backup FS, no directory walk, no
            # file-list reconcile. Mutating actions stay disabled until ``detail``.
            info = self.adapter.db.get_mod_display_info(asset.mod_pk)
            if info is None:
                raise LookupError('Mod 已不存在')
            custom = str(info.custom_description or '').strip()
            steam = str(info.steam_description or '').strip()
            if custom:
                description, source = custom, 'db.custom_description'
            elif steam:
                description, source = steam, 'db.steam_description'
            else:
                description, source = '', 'empty'
            size = None
            with self.adapter.db._lock:
                size_row = self.adapter.db._conn.execute(
                    'SELECT local_size_bytes, local_size_status FROM mods WHERE mod_id=?',
                    (asset.mod_pk,),
                ).fetchone()
            if size_row and str(size_row['local_size_status'] or '') == 'ok':
                try:
                    size = int(size_row['local_size_bytes'])
                except (TypeError, ValueError):
                    size = None
            return self._inspector_detail_payload(
                asset, info, description=description, source=source, size=size,
                evidence={'state': 'preview', 'message': '本地登记预览；权威部署授权仍在确认'},
                actions=self.inspector_actions_preview(asset), preview=True,
            )
        if operation == 'detail':
            # Read path only. File-list reconcile belongs to content-rescan /
            # writable file management — not every Inspector click.
            info = self.adapter.detail(asset)
            from services.deployment_inspection import inspect_deployment
            evidence=inspect_deployment(self.adapter.db,asset.mod_pk)
            return self._inspector_detail_payload(
                asset, info, description=info.description,
                source=info.description_source, size=self.adapter.local_size(asset),
                evidence=evidence, actions=self.inspector_actions(asset, info.source_url),
                preview=False,
            )
        if operation == 'cover':
            path = self.adapter.cover_file(asset)
            if path is None:
                return None
            image = QImage(str(path))
            if image.isNull():
                raise ValueError('封面文件无法解码')
            image = image.scaled(640, 400, Qt.KeepAspectRatio, Qt.SmoothTransformation)
            buffer = QBuffer()
            buffer.open(QIODevice.WriteOnly)
            if not image.save(buffer, 'JPEG', 85):
                raise ValueError('封面预览编码失败')
            return 'data:image/jpeg;base64,' + base64.b64encode(bytes(buffer.data())).decode('ascii')
        raise PermissionError('Unsupported read capability')

    def collection_cover_preview(self,record):
        if not record.cover_path:return None
        from services.collection_cover import relative_collection_cover_path
        from services.business_resources import checked_resource_path
        relative=str(record.cover_path).replace('\\','/')
        if relative!=relative_collection_cover_path(record.collection_id,Path(relative).suffix):return None
        path=checked_resource_path(Path(self.adapter.db.db_path).parent,Path(self.adapter.db.db_path).parent/relative)
        if not path.is_file():return None
        image=QImage(str(path))
        if image.isNull():return None
        image=image.scaled(320,160,Qt.KeepAspectRatio,Qt.SmoothTransformation)
        buffer=QBuffer();buffer.open(QIODevice.WriteOnly)
        if not image.save(buffer,'JPEG',80):return None
        return 'data:image/jpeg;base64,'+base64.b64encode(bytes(buffer.data())).decode('ascii')

    def frontend_work_active(self) -> bool:
        """True when a Python-side request/command/job still owns the Bridge."""
        with self._lock:
            if self._busy or self._jobs or self._requests:
                return True
        return self.pool.activeThreadCount() > 0 or self._order_pool.activeThreadCount() > 0

    def abandon_frontend_session(self, *, reason: str = '') -> dict:
        """Drop orphaned page request ids after the renderer dies.

        Does not stop pool workers or DeployWorker threads: an already accepted
        deploy/register/archive must finish against its frozen args. Generation
        is bumped only when no worker is active, so preflight snapshot checks
        cannot reject an in-flight job. Commands are never restarted here.
        """
        with self._lock:
            abandoned = len(self._requests)
            busy = sorted(self._busy)
            jobs = len(self._jobs)
            self._requests.clear()
            bumped = False
            if (
                not busy
                and not self._jobs
                and self.pool.activeThreadCount() == 0
                and self._order_pool.activeThreadCount() == 0
            ):
                self._generation += 1
                bumped = True
        logger.info(
            'frontend session abandoned reason=%s requests=%s busy=%s jobs=%s generation_bumped=%s',
            reason, abandoned, busy, jobs, bumped,
        )
        return {
            'abandoned_requests': abandoned,
            'busy': busy,
            'jobs': jobs,
            'generation_bumped': bumped,
            'replay': False,
        }

    def shutdown(self):
        if self.cloud_workspace_watch is not None:
            self.cloud_workspace_watch.stop()
        if self.cloud is not None:
            self.cloud.stop()
        archive = getattr(self, '_archive_controller', None)
        if archive is not None:
            archive.stop()
        self.pool.clear()
        self._order_pool.clear()
        # Do not kill a deployment thread midway through copy/restore. Refuse
        # the close while it finishes against its original frozen identity.
        jobs_idle = all(worker.wait(50) for worker in list(self._jobs.values()))
        archive_idle = archive.idle(3) if archive is not None else True
        pool_idle = self.pool.waitForDone(5000) and self._order_pool.waitForDone(5000)
        # Match frontend_work_active: _busy covers accepted work that has not
        # yet cleared its slot (deploy/register/archive bookkeeping).
        with self._lock:
            marked_busy = bool(self._busy or self._jobs)
        cloud_idle = self.cloud is None or self.cloud.idle(0.25)
        ready = pool_idle and jobs_idle and archive_idle and cloud_idle and not marked_busy
        if ready:
            self._closed = True
        return ready
