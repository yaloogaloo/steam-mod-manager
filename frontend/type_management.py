"""Thin adapter for the original game-scoped Type ID catalog and DAL."""
from dataclasses import asdict
from pathlib import Path
from services.mod_type_catalog import ModTypeCatalog

ACTIONS={'type-set','type-create','type-delete','type-rename'}


def catalog(bridge):
    store=ModTypeCatalog(Path(bridge.adapter.db.db_path).parent/'mod_types.json')
    store.reload(read_only=True)
    return store


def _type_scope_app_id(bridge, args, asset=None):
    from core.other_game_group import is_custom_app_id, is_other_group_key
    if is_other_group_key(args['game']):
        if asset is not None:
            return int(asset.app_id)
        belonging = args.get('belonging_app_id')
        if belonging is not None and is_custom_app_id(belonging):
            return int(belonging)
        raise ValueError('「其它」下请先选中 Mod，再管理其所属游戏的类型')
    return int(args['game'])


def state(bridge,args):
    bridge._command_game(args)
    store=catalog(bridge)
    asset = None
    if args.get('token'):
        asset = bridge._command_asset(args)[0]
    game=_type_scope_app_id(bridge,args,asset)
    types=[asdict(t) for t in store.list_types(game)]
    return {'types':types,'version':bridge._version(types),'writable':bridge.adapter.writable,
            'belonging_app_id':game}


def validate_type_selection(current, version, type_id):
    if version != current['version']:
        raise RuntimeError('类型目录已变化，请重新加载类型选项')
    if type_id is not None and (
        type(type_id) is not int or not any(row['type_id'] == type_id for row in current['types'])
    ):
        raise ValueError('类型不存在或不属于当前游戏')


def execute(bridge,action,args):
    with bridge._lock,bridge.adapter.db._lock,bridge.resources.bind():
        bridge._command_game(args)
        asset = bridge._command_asset(args)[0] if action=='type-set' or args.get('token') else None
        current=state(bridge,args)
        raw=args.get('type_id')
        validate_type_selection(current, args.get('version'), None if action == 'type-create' else raw)
        if action=='type-set':
            bridge.adapter.db.set_mod_type_id(asset.mod_pk,raw)
        else:
            store=catalog(bridge);game=_type_scope_app_id(bridge,args,asset)
            bridge.resources.validate_write(store.path)
            if store.path.is_file():
                from uuid import uuid4
                import shutil
                recovery=bridge.resources.path('data/type_catalog_recovery')/uuid4().hex
                recovery.mkdir(parents=True)
                shutil.copy2(store.path,recovery/'mod_types.json')
            if action in ('type-create','type-rename'):
                name=args.get('name')
                if not isinstance(name,str) or not name.strip() or len(name)>100 or any(ord(c)<32 for c in name):
                    raise ValueError('类型名称须为 1–100 个字符')
                if action=='type-create':store.add_type(game,name.strip())
                else:store.rename_type(game,raw,name.strip())
            elif action=='type-delete':
                if raw is None or args.get('confirm') is not True:raise ValueError('请确认删除类型并解除本游戏成员绑定')
                store.delete_type(game,raw,bridge.adapter.db)
            else:raise PermissionError('未知类型操作')
        return {'success':True,'message':'类型已保存','selected_type_id':bridge.adapter.db.get_mod_type_id(asset.mod_pk) if asset else None,**state(bridge,args)}
