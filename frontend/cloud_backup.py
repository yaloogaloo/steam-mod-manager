"""Cloud workspace adapter shared by the Qt and WebView2 hosts."""
import time
from threading import Event

from services.cloud_backup.cloud_auth import CloudError
from services.cloud_backup.controller import Controller
from services.cloud_backup.import_trace import safe_request_id, trace

CLOUD_ACTIONS = frozenset('client connect authorize cancel-connect disconnect scan refresh prepare confirm discard retry download theme '
                          'pause cancel policy diagnostic open-drive open-recovery '
                          'migrate-current restore-current '
                          'v2-create v2-pause v2-cancel v2-resume v2-retry-task v2-retry-failed v2-history v2-restore v2-restore-batch v2-select-batch'.split())


def init_cloud(bridge):
    if bridge.resources is None:
        return None
    controller = Controller(bridge.resources)
    bridge.adapter.db.cloud_assets = controller.current_assets
    if controller.vault.path.is_file():
        controller.start('resume-startup')
    return controller


def cloud_state(bridge, args):
    controller = bridge.cloud
    if controller is None:
        return {'connection': 'readonly'}
    return controller.state(args)


def _oauth_request(bridge, request_id, emit, cancel=None):
    request_id = safe_request_id(request_id)
    if not request_id:
        raise ValueError('OAuth 导入请求 ID 无效。')
    with bridge._lock:
        active = bridge._oauth_import
        if active == request_id:
            return
        if active is not None:
            emit(error='已有 OAuth 请求正在处理，请等待本次操作完成。', code='import_busy')
            return
        bridge._oauth_import = request_id
        bridge._oauth_cancel = cancel
    started = time.monotonic()

    def complete(**outcome):
        with bridge._lock:
            if bridge._oauth_import != request_id:
                return
            bridge._oauth_import = None
            bridge._oauth_cancel = None
        result = outcome.get('result', {})
        trace(request_id, 'bridge-terminal', result.get('status', 'failed'),
              started=started, code=outcome.get('code', '-'))
        emit(**outcome)

    def progress(stage):
        with bridge._lock:
            if bridge._oauth_import == request_id:
                emit(progress=stage)

    return progress, complete, started


def _import_client(bridge, request_id, emit):
    from frontend import host_ops

    lifecycle = _oauth_request(bridge, request_id, emit)
    if lifecycle is None:
        return
    progress, complete, started = lifecycle
    title = '导入 SMM Desktop OAuth 客户端'
    filter_name = 'Google OAuth 客户端 (*.json)'
    selected = False
    try:
        progress('selecting')
        trace(request_id, 'picker', 'start')
        host = host_ops.get()
        choose = getattr(host, 'pick_oauth_client', None)
        path = choose(title, filter_name, request_id) if choose else host.pick_open_file(title, filter_name)
        trace(request_id, 'picker', 'selected' if path else 'cancelled', started=started)
        if not path:
            complete(result={'status': 'cancelled'})
            return
        selected = True
        progress('validating')
        bridge.cloud.start('client', {'path': path, 'request_id': request_id, 'complete': complete,
                                      'progress': progress, 'expires_at': time.monotonic() + 20})
    except TimeoutError:
        complete(error='Windows 文件选择器未返回结果，请关闭选择器后重试。', code='picker_timeout')
    except ConnectionError:
        complete(error='SMM 与 Windows 宿主的连接已断开，请重新启动 SMM 后重试。', code='pipe_disconnected')
    except CloudError as exc:
        complete(error=str(exc), code='import_unavailable')
    except (OSError, RuntimeError):
        if selected:
            complete(error='OAuth 客户端导入未能启动，请重试。', code='import_start_failed')
        else:
            complete(error='Windows 文件选择器未能返回所选文件，请重试。', code='picker_failed')
    except Exception:
        complete(error='OAuth 客户端导入未能启动，请重试。', code='import_start_failed')


def cloud_command(bridge, args, complete, *, request_id=''):
    from frontend import host_ops

    controller = bridge.cloud
    if controller is None:
        raise PermissionError('当前只读或没有可写云端资源上下文。')
    action = args.get('action') if isinstance(args, dict) else None
    if action not in CLOUD_ACTIONS:
        raise ValueError('未知云端备份操作。')
    if action == 'client':
        _import_client(bridge, request_id, complete)
        return None
    if action in ('connect', 'authorize'):
        cancel = Event()
        lifecycle = _oauth_request(bridge, request_id, complete, cancel)
        if lifecycle:
            progress, terminal, _ = lifecycle
            try:
                controller.start(action, {'request_id': request_id, 'progress': progress, 'complete': terminal,
                                          'cancel': cancel})
            except CloudError as exc:
                terminal(error=str(exc), code='connect_unavailable')
            except Exception:
                terminal(error='无法启动 Google Drive 连接。请重试。', code='connect_start_failed')
        return None
    if action == 'cancel-connect':
        with bridge._lock:
            cancel = bridge._oauth_cancel if args.get('oauth_id') == bridge._oauth_import else None
            if cancel is not None:
                cancel.set()
        return {'cancel_requested': cancel is not None}
    elif action == 'open-drive':
        from urllib.parse import quote
        root = controller.root_id
        if not root:
            raise RuntimeError('请先连接 Google Drive。')
        return {'opened': host_ops.get().open_url('https://drive.google.com/drive/folders/' + quote(root, safe=''))}
    elif action == 'open-recovery':
        path = controller.restore_output
        return {'opened': bool(path and host_ops.get().open_path(path))}
    elif action == 'migrate-current':
        if controller.connection != 'connected':
            raise CloudError('请先连接 Google Drive。')
        app_id = args.get('app_id')
        if type(app_id) is not int or not app_id or controller.db.get_game(app_id) is None:
            raise ValueError('请先选择要迁移的游戏。')
        ids = args.get('mod_ids')
        if ids is not None and (not isinstance(ids, list) or not ids or len(ids) > 2000
                                or any(type(value) is not int or value <= 0 for value in ids)):
            raise ValueError('请选择有效的 Mod。')
        import json
        with bridge.resources.bind(), controller.db._lock:
            rows = controller.db._conn.execute("""
                SELECT m.internal_id FROM mods m
                LEFT JOIN cloud_current_assets c ON m.internal_id=c.internal_id
                WHERE m.app_id=? AND m.last_known_path<>'' AND c.current_json IS NULL
                    AND m.content_status='healthy'
                    AND (? IS NULL OR m.mod_id IN (SELECT value FROM json_each(?)))
            """, (app_id, json.dumps(ids) if ids else None, json.dumps(ids))).fetchall()
            for row in rows:
                controller.current_assets.enqueue_import(row[0])
        controller.wake.set()
        return {'started': bool(rows), 'message': f'{len(rows)} 个 Mod 已排队逐项验证及迁移'}
    controller.start(action, args)
    return {'started': True}

