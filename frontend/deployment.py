"""Order workbench. Membership and projection remain existing Backend-owned."""
import hashlib
import json
from pathlib import Path
from uuid import UUID
from contextlib import nullcontext
from services.order_backend import get_order_backend

ACTIONS={'order-save','order-retry'}


def wh3_row_warning(resources,config,asset):
    """Read-only WH3 workbench diagnosis. Never grants write; never auto-undeploys."""
    from services.wh3_workshop_probe import probe_wh3_workshop_member
    probe=probe_wh3_workshop_member(
        workshop_path=config.workshop_path if config else '',
        workspace_id=str(getattr(asset,'workspace_id','') or ''),
        managed_path=str(getattr(asset,'managed_path','') or ''),
        library_root=resources.path('mod'),
    )
    return '' if probe.ok else (probe.warning or 'Workshop 资源异常：保留已部署成员，投影可能无法解析')


def state(bridge,args, *, diagnose: bool = True):
    """Workbench snapshot.

    ``diagnose=True`` (UI reads) may probe Workshop for WH3 row warnings.
    Write admission must call ``diagnose=False``: warnings are not part of the
    version hash, and 40+ probes under the write lock stall order-save.
    """
    bridge._command_game(args)
    from core.other_game_group import is_other_group_key
    if is_other_group_key(args['game']):
        return {
            'game': str(args['game']),
            'version': '',
            'rows': [],
            'order': [],
            'enabled': False,
            'reason': '「其它」是多游戏聚合视图：加载顺序与投影须按所属真实游戏执行，不能合并部署上下文',
            'backend': None,
            'projection_error': '',
            'retry_projection': False,
        }
    game=int(args['game'])
    backend=get_order_backend(game)
    assets=[asset for asset in bridge.adapter.assets(game) if asset.deployed]
    flags=[tuple(r) for r in bridge.adapter.db._conn.execute('SELECT mod_id,internal_id,deploy_status,enabled FROM mods WHERE app_id=? ORDER BY mod_id',(game,))]
    inactive={str(row[0]) for row in flags if not row[3]}
    resources=bridge.resources
    config=bridge.adapter.db.get_game_deploy_config(game)
    reason=''
    if backend is None:reason='当前游戏没有加载顺序 Backend'
    elif game in (1158310,281990,1086940) and not getattr(resources,'production',False):reason='此环境未绑定当前游戏的用户配置投影目标'
    elif resources is None or not bridge.adapter.writable:reason='只读模式：不允许保存或投影'
    order_path=projection=None
    saved=[]
    if game==1142710:
        data_parent=Path(bridge.adapter.db.db_path).resolve().parent
        base=resources.root if resources else data_parent.parent if data_parent.name.casefold()=='data' else None
        if resources:
            order_path=resources.path('config/load_order/wh3.json')
            if config and config.install_path:projection=resources.validate(Path(config.install_path)/'used_mods.txt')
        elif base is not None:
            order_path=base/'config/load_order/wh3.json'
        from services.wh3_activation import (WH3_STATE_DIRNAME,WH3_ORDER_FILENAME,WH3_LEGACY_ORDER_FILENAME,
            canonicalize_wh3_order_tokens,merge_deployed_order)
        read_paths=([order_path] if order_path.is_file() else [base/'data'/WH3_STATE_DIRNAME/WH3_ORDER_FILENAME,base/'data'/WH3_LEGACY_ORDER_FILENAME]) if order_path else []
        for read_path in read_paths:
            if resources:resources.validate(read_path)
            if not read_path.is_file():continue
            payload=json.loads(read_path.read_text('utf8'))
            saved=payload.get('order',[]) if isinstance(payload,dict) else payload
            if not isinstance(saved,list):raise ValueError('加载顺序 JSON 无效，请先修复文件')
            saved,_=canonicalize_wh3_order_tokens(saved,bridge.adapter.db)
            break
        order=merge_deployed_order(saved,[a.internal_id for a in assets])
    elif game in (1158310,281990):
        from services.paradox_activation import _order_path
        with resources.bind() if resources else nullcontext(), resources.game_projection(game) if getattr(resources,'production',False) else nullcontext():
            order_path=_order_path(game)
            order=backend.get_current_order(db=bridge.adapter.db)
            if getattr(resources,'production',False):
                from services.paradox_activation import DLC_LOAD_FILENAME
                projection=resources.projection_directory(game)/DLC_LOAD_FILENAME
    elif game==1086940 and getattr(resources,'production',False):
        from services.bg3_activation import bg3_order_path,bg3_modsettings_path
        with resources.bind(),resources.game_projection(game):
            order_path=bg3_order_path()
            projection=bg3_modsettings_path()
            resources.validate(order_path)
            order=backend.get_current_order(db=bridge.adapter.db,library_root=resources.path('mod'))
    else:order=[a.internal_id for a in assets]
    unresolved={}
    if game==1086940 and getattr(resources,'production',False):
        from services.bg3_activation import inspect_bg3_membership
        with resources.bind(),resources.game_projection(game):
            report=inspect_bg3_membership(bridge.adapter.db,library_root=resources.path('mod'))
        unresolved={item.internal_id:'已部署但资源无法投影：'+item.code+' · '+item.message for item in report.unresolved}
        unresolved.update({iid:'自定义部署成员：按原游戏规则不参与 PAK 投影' for iid in report.skipped_custom})
    rows=[]
    rank={iid:i for i,iid in enumerate(order)}
    for asset in sorted(assets,key=lambda a:rank.get(a.internal_id,10**9)):
        iid=asset.internal_id
        warning='已部署但未启用：按游戏既有规则不参与投影' if str(asset.mod_pk) in inactive else ''
        if iid in unresolved:warning=unresolved[iid]
        if diagnose and resources and game==1142710 and not warning:
            try:
                UUID(iid)
                # Read-only diagnosis only. Never validate_write / never rglob-validate
                # the Workshop tree — legitimate Workshop→library Junctions are expected.
                warning=wh3_row_warning(resources,config,asset)
            except Exception as exc:
                warning='Workshop 诊断失败：保留已部署成员，由原 Backend 解析可投影资源：'+str(exc)
        token=next((t for t,a in bridge._assets.items() if a.internal_id==iid and bridge._snapshots.get(t)==bridge._generation),'')
        if not token:reason='资产快照已变化，请刷新后重试'
        rows.append({'internal_id':iid,'token':token,'name':asset.name,'platform':asset.platform,'warning':warning})
    order=[row['internal_id'] for row in rows]
    if game==1142710 and resources and (projection is None or not resources.game_target(config.install_path)):
        reason='缺少明确的游戏安装目录或 used_mods.txt 写入权限'
    with resources.game_projection(game) if game in (1158310,281990,1086940) and getattr(resources,'production',False) else nullcontext():
        projection_bytes=projection.read_bytes().hex() if projection and projection.is_file() else ''
    version=hashlib.sha256(json.dumps([game,order,flags,
        [(a.internal_id,a.mod_pk,a.managed_path) for a in assets],
        order_path.read_bytes().hex() if order_path and order_path.is_file() else '',
        projection_bytes,
        [config.install_path,config.mod_path,config.workshop_path] if config else None,
        resources.projection_version(game) if game in (1158310,281990,1086940) and getattr(resources,'production',False) else None],sort_keys=True).encode()).hexdigest()
    return {'game':str(game),'version':version,'rows':rows,'order':order,'enabled':not reason,
        'reason':reason,'backend':type(backend).__name__ if backend else None,
        'order_path':str(order_path or ''),'projection_path':str(projection or ''),
        'projection_error':bridge._order_errors.get(str(game),''),
        'retry_projection':bridge._order_errors.get(str(game),'').startswith('顺序 JSON 已保存')}


def _probe_order_save_delay(resources) -> float:
    """Isolation-only artificial delay for GUI-block probes. Never production."""
    import os
    import time

    raw = (os.environ.get('SMM_PROBE_ORDER_SAVE_DELAY_MS') or '').strip()
    if not raw:
        return 0.0
    if getattr(resources, 'production', False):
        raise PermissionError('probe order-save delay refused in production')
    ms = int(raw)
    if ms <= 0:
        return 0.0
    if ms > 10_000:
        raise ValueError('probe order-save delay capped at 10000ms')
    time.sleep(ms / 1000.0)
    return ms / 1000.0


def execute(bridge,action,args):
    from core.other_game_group import is_other_group_key
    if is_other_group_key(args['game']):
        raise PermissionError('「其它」聚合视图不能保存或投影跨游戏加载顺序')
    bridge.adapter._write()
    with bridge._lock,bridge.adapter.db._lock:
        # Admission snapshot only — skip WH3 Workshop probes (not in version hash).
        current=state(bridge,args,diagnose=False)
        if not current['enabled']:raise PermissionError(current['reason'])
        if args.get('version')!=current['version']:raise RuntimeError('已部署成员、顺序或投影文件已变化，请刷新后重试')
        resources=bridge.resources
        # Delay AFTER admission / BEFORE disk write so probes can observe
        # orderSaving=true while the order JSON is still the previous revision.
        probe_delay_s = _probe_order_save_delay(resources) if action == 'order-save' else 0.0
        projection_scope=resources.game_projection(int(args['game']),backup=True) if int(args['game']) in (1158310,281990,1086940) and getattr(resources,'production',False) else nullcontext()
        with resources.bind(),projection_scope:
            backend=get_order_backend(int(args['game']))
            if set(backend.get_sortable_mods(db=bridge.adapter.db,library_root=resources.path('mod')))!=set(current['order']):
                raise RuntimeError('Backend 与当前游戏的已部署成员集合不一致，拒绝写入')
            if action=='order-save':
                tokens=args.get('order')
                if not isinstance(tokens,list) or len(tokens)!=len(set(tokens)) or set(tokens)!=set(current['order']):
                    raise ValueError('只能排序当前游戏完整的已部署 UUID 成员集合')
                for token in tokens:UUID(token)
                try:backend.persist_order(tokens,db=bridge.adapter.db,library_root=resources.path('mod'))
                except Exception as exc:
                    bridge._order_errors[str(args['game'])]='排序保存失败，请重新读取文件状态：'+str(exc)
                    raise RuntimeError(bridge._order_errors[str(args['game'])]) from exc
            try:
                projected=backend.sync_projection(db=bridge.adapter.db,library_root=resources.path('mod'))
                if projected is not None and getattr(projected,'errors',None):
                    raise RuntimeError('；'.join(str(e) for e in projected.errors))
            except Exception as exc:
                bridge._order_errors[str(args['game'])]='顺序 JSON 已保存，但游戏投影失败；请修复后重试投影：'+str(exc)
                raise RuntimeError(bridge._order_errors[str(args['game'])]) from exc
            bridge._order_errors.pop(str(args['game']),None)
        # Admission snapshot after write — diagnose=False keeps the GUI-thread
        # save path fast and returns the version the next pending flush needs.
        latest = state(bridge, args, diagnose=False)
        payload = {
            'game': str(args['game']),
            'success': True,
            'message': '顺序已保存并完成游戏投影',
            'version': latest['version'],
        }
        # Probe metadata only when an isolation delay was explicitly requested.
        if probe_delay_s:
            payload['probe'] = {'delay_s': round(probe_delay_s, 4)}
    if action == 'order-save':
        try:
            from services.cloud_metadata_sync import remember_load_order
            remember_load_order(bridge.adapter.db, int(args['game']), list(args.get('order') or []))
        except Exception:
            pass
    return payload
