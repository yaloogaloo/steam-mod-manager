"""Create / rename / list custom games under the virtual 「其它」 group."""
from __future__ import annotations

ACTIONS = {'other-game-create', 'other-game-rename'}


def _require_other_group(args):
    from core.other_game_group import is_other_group_key
    if not is_other_group_key(args.get('game')):
        raise PermissionError('仅「其它」分组可管理自定义所属游戏')


def serialize_games(db):
    from core.other_game_group import list_custom_games
    return [{'app_id': int(g.app_id), 'name': g.name} for g in list_custom_games(db)]


def create(bridge, args):
    from core.other_game_group import (
        display_custom_game_name,
        ensure_custom_game,
        find_custom_game_by_name,
    )
    with bridge._lock, bridge.adapter.db._lock:
        bridge._command_game(args)
        _require_other_group(args)
        name = display_custom_game_name(args.get('name'))
        if not name:
            raise ValueError('请填写所属游戏名称')
        if len(name) > 200 or any(ord(c) < 32 for c in name):
            raise ValueError('游戏名称最多 200 个字符，且不能包含控制字符')
        clash = find_custom_game_by_name(bridge.adapter.db, name)
        if clash is not None:
            raise ValueError(f'已存在同名所属游戏「{clash.name}」，请直接从列表选择或换一个名称')
        game = ensure_custom_game(bridge.adapter.db, name)
        games = serialize_games(bridge.adapter.db)
        return {
            'success': True,
            'message': f'已创建并选中所属游戏「{game.name}」',
            'game': {'app_id': int(game.app_id), 'name': game.name},
            'games': games,
        }


def rename(bridge, args):
    from core.db_manager import GameInfo
    from core.other_game_group import (
        display_custom_game_name,
        find_custom_game_by_name,
        is_custom_app_id,
        normalize_custom_game_name,
    )
    with bridge._lock, bridge.adapter.db._lock:
        bridge._command_game(args)
        _require_other_group(args)
        raw_id = args.get('app_id')
        try:
            app_id = int(raw_id)
        except (TypeError, ValueError):
            raise ValueError('无效的所属游戏') from None
        if not is_custom_app_id(app_id):
            raise ValueError('只能重命名「其它」内的自定义游戏')
        existing = bridge.adapter.db.get_game(app_id)
        if existing is None:
            raise LookupError('所属游戏不存在')
        name = display_custom_game_name(args.get('name'))
        if not name:
            raise ValueError('请填写所属游戏名称')
        clash = find_custom_game_by_name(bridge.adapter.db, name)
        if clash is not None and int(clash.app_id) != app_id:
            raise ValueError(f'已存在同名所属游戏「{clash.name}」')
        if normalize_custom_game_name(existing.name) == normalize_custom_game_name(name) and existing.name == name:
            games = serialize_games(bridge.adapter.db)
            return {'success': True, 'message': '名称未变化', 'games': games,
                    'game': {'app_id': app_id, 'name': existing.name}}
        bridge.adapter.db.upsert_game(GameInfo(
            app_id=app_id,
            name=name,
            header_image=existing.header_image or '',
            short_description=existing.short_description or '',
        ))
        games = serialize_games(bridge.adapter.db)
        return {
            'success': True,
            'message': f'已保存为「{name}」',
            'game': {'app_id': app_id, 'name': name},
            'games': games,
        }
