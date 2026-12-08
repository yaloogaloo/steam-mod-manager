"""Named-pipe Python Runtime proof with an explicit native host response substitute."""
import json

from tests.helpers.ipc_backend import IsolatedBackend
from tests.helpers.p2_scenes import seed_visual_library
from tests.test_oauth_json_import import client_file


def test_writable_python_runtime_import_and_restart(tmp_path):
    root = tmp_path / 'lib'
    seed_visual_library(root, mods=2, archive_failures=0)
    path = client_file(tmp_path / '桌面客户端 fixture.json')
    backend = IsolatedBackend(root, writable=True, host_result={'cancelled': False, 'path': str(path)})
    try:
        request_id = 'oauth-ipc-valid'
        call = backend.call('command', {'action': 'cloud-command', 'arguments': json.dumps({'action': 'client'})},
                            request_id=request_id)
        assert call['result']['status'] == 'imported' and call['result']['client'] is True
        replies = [json.loads(item['payload']) for item in backend.events if item.get('name') == 'bridge.response']
        assert [item.get('progress') for item in replies if item.get('request') == request_id] == [
            'selecting', 'validating', 'saving',
        ]
        saved = root / 'data/cloud-backup/smm-drive-private/credentials.dpapi'
        encrypted = saved.read_bytes()
        invalid = tmp_path / 'invalid.json'
        invalid.write_text('{malformed', encoding='utf-8')
        for label, candidate, reason in [
            ('malformed', invalid, '不是有效的 JSON'),
            ('missing-fields', client_file(tmp_path / 'invalid-fields.json', client=''), '缺少有效客户端字段'),
            ('missing-file', tmp_path / 'absent.json', '已不存在'),
        ]:
            backend.host_result = {'cancelled': False, 'path': str(candidate)}
            reply = backend.call('command', {'action': 'cloud-command', 'arguments': '{"action":"client"}'},
                                 request_id=f'oauth-ipc-{label}')
            assert reply['code'] == 'client_validation_failed' and reason in reply['error']
            assert saved.read_bytes() == encrypted
        backend.host_result = {'cancelled': False, 'path': str(path)}
        again = backend.call('command', {'action': 'cloud-command', 'arguments': '{"action":"client"}'},
                             request_id='oauth-ipc-unchanged')
        assert again['result']['status'] == 'unchanged' and saved.read_bytes() == encrypted
        state = backend.call('request', {'operation': 'cloud-state', 'arguments': '{}'})['result']
        assert state['client'] and state['connection'] == 'disconnected'
        backend.host_result = {'cancelled': True, 'path': ''}
        cancelled = backend.call('command', {'action': 'cloud-command', 'arguments': '{"action":"client"}'})
        assert cancelled['result']['status'] == 'cancelled'
    finally:
        backend.close()
    restarted = IsolatedBackend(root, writable=True)
    try:
        state = restarted.call('request', {'operation': 'cloud-state', 'arguments': '{}'})['result']
        assert state['client'] and state['connection'] == 'disconnected'
    finally:
        restarted.close()

