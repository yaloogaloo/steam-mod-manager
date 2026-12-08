"""Self-contained browser-save fixtures and real Bridge / worker / SQLite verification."""

import base64
import json
import shutil
import sys
import time
from email.message import EmailMessage
from pathlib import Path

from PySide6.QtWidgets import QApplication

from core.db_manager import DatabaseManager, GameInfo
from frontend.library_adapter import LibraryAdapter
from frontend.web_bridge import LibraryBridge
from services.business_resources import BusinessResources, checked_sandbox_root
from services.info_asset_runtime import load_usable_live_manifest
from services.mutation_context import activate_test_context

GAME = 1091500
MIB = 1024 * 1024
PNG = base64.b64decode(
    'iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAwMCAO+j3x0AAAAASUVORK5CYII='
)


def mod_url(mod_id, slug='cyberpunk2077'):
    return f'https://www.nexusmods.com/{slug}/mods/{mod_id}'


def html(mod_id, *, slug='cyberpunk2077', image=False):
    url = mod_url(mod_id, slug)
    picture = '<img src="cid:thumb@example.invalid">' if image else ''
    return (
        f'<html><head><title>Fixture {mod_id} at Nexus Mods</title>'
        f'<meta property="og:title" content="Fixture {mod_id}">'
        f'<meta property="og:url" content="{url}"></head>'
        f'<body><h1>Fixture {mod_id}</h1>{picture}</body></html>'
    )


def make_mhtml(path, mod_id, *, boundary, cte, large=False):
    page = EmailMessage()
    page.set_content(html(mod_id, image=True), subtype='html', cte=cte)
    page['Content-Location'] = mod_url(mod_id)
    thumbnail = EmailMessage()
    thumbnail.set_content(PNG, maintype='image', subtype='png')
    thumbnail['Content-ID'] = '<thumb@example.invalid>'
    thumbnail['Content-Location'] = 'https://example.invalid/thumb.png'
    with path.open('wb') as out:
        out.write(f'MIME-Version: 1.0\r\nContent-Type: multipart/related; boundary="{boundary}"\r\n\r\n'.encode())
        for part in (page, thumbnail):
            out.write(f'--{boundary}\r\n'.encode())
            out.write(part.as_bytes().replace(b'\n', b'\r\n'))
        if large:
            out.write(f'--{boundary}\r\n'.encode())
            out.write(b'Content-Type: application/octet-stream\r\n'
                      b'Content-Location: https://example.invalid/captured.bin\r\n'
                      b'Content-Transfer-Encoding: base64\r\n\r\n')
            block = (base64.b64encode(b'A' * 57) + b'\r\n') * 1024
            for _ in range(432):
                out.write(block)
        out.write(f'--{boundary}--\r\n'.encode())
    return path


def registered_reply(app, bridge, args):
    replies = []

    def collect(raw):
        replies.append(json.loads(raw))

    bridge.response.connect(collect)
    try:
        bridge.command(str(time.monotonic_ns()), 'offline-register', json.dumps(args))
        deadline = time.monotonic() + 35
        while not replies and time.monotonic() < deadline:
            app.processEvents()
            time.sleep(.01)
        assert len(replies) == 1, replies
        return replies[0]
    finally:
        bridge.response.disconnect(collect)


def main(root):
    root = checked_sandbox_root(root)
    activate_test_context([root])
    incoming = root / 'incoming'
    incoming.mkdir()
    (root / 'data').mkdir()
    (root / 'mod').mkdir()
    db = DatabaseManager(db_path=root / 'data/mod_manager.db')
    resources = BusinessResources(root, db)
    with resources.bind():
        db.upsert_game(GameInfo(app_id=GAME, name='Cyberpunk 2077', folder_name='Cyberpunk2077'))
    app = QApplication([])
    bridge = LibraryBridge(LibraryAdapter(db, writable=True), resources=resources)
    context = {'game': str(GAME), 'snapshot': bridge.execute('library', {'game': GAME})['snapshot']}

    def preview(paths):
        return bridge.execute('offline-preview', {**context, 'paths': [str(p) for p in paths]})

    large = make_mhtml(
        incoming / 'Large-Capture-at-Cyberpunk-2077-Nexus-Mods-and-community-www.nexusmods.com.mhtml',
        41002, boundary='----BrowserCapture-A', cte='quoted-printable', large=True,
    )
    assert large.stat().st_size > 32 * MIB
    alias = make_mhtml(incoming / 'browser-save.MHT', 41003, boundary='Browser_B', cte='base64')
    regular = incoming / 'standard.html'
    regular.write_text(html(41001), encoding='utf8')
    repeat = incoming / 'same-source.htm'
    shutil.copyfile(regular, repeat)
    wrong_game = incoming / 'wrong-game.html'
    wrong_game.write_text(html(41004, slug='stardewvalley'), encoding='utf8')
    empty = incoming / 'empty.html'
    empty.touch()
    no_identity = incoming / 'no-identity.html'
    no_identity.write_text('<html><title>Unrelated</title><p>No mod metadata</p></html>', encoding='utf8')
    corrupt = incoming / 'corrupt.mhtml'
    corrupt.write_bytes(b'Content-Type: multipart/related; boundary=absent\r\n\r\nMissing MIME parts')
    unsupported = incoming / 'wrong.txt'
    unsupported.write_text(html(41006), encoding='utf8')
    too_large = incoming / 'oversize.mhtml'
    too_large_html = incoming / 'oversize.html'
    for path, size in ((too_large, 64 * MIB + 1), (too_large_html, 32 * MIB + 1)):
        with path.open('wb') as out:
            out.truncate(size)
    denied = incoming / 'external-reference.html'
    denied.write_text(html(41007).replace('</body>', '<img src="file:///C:/outside.png"></body>'), encoding='utf8')
    missing = incoming / 'nonexistent.html'

    try:
        paths = [large, alias, regular, repeat, wrong_game, empty, no_identity,
                 corrupt, unsupported, too_large, too_large_html, denied, missing]
        result = preview(paths)
        rows = result['rows']
        assert [row['state'] for row in rows] == [
            'new', 'new', 'new', 'repeated', 'game_conflict', 'parse_failed',
            'identity_unrecognized', 'parse_failed', 'unsupported_format',
            'size_limit', 'size_limit', 'resource_rejected', 'file_unavailable',
        ], rows
        assert rows[0]['external_id'] == '41002' and rows[0]['format'] == 'MHTML'
        assert rows[1]['format'] == 'MHTML' and rows[1]['resources'] == 1
        assert rows[9]['format'] == 'MHTML' and '64 MiB' in rows[9]['message']
        assert rows[10]['format'] == 'HTML' and '32 MiB' in rows[10]['message']
        assert rows[9]['status_label'] == '超出大小限制'
        summary = {category['state']: category['count'] for category in result['summary']}
        assert summary['repeated'] == 1 and summary['size_limit'] == 2 and summary['parse_failed'] == 2
        assert rows[0]['identity_confirmation'] == {'required': False, 'game_slug': 'cyberpunk2077'}
        assert not any(row['enabled'] for row in rows[4:])
        assert not bridge.adapter.assets(GAME)
        registration = {**context, 'preview': result['preview']}
        assert 'error' in registered_reply(app, bridge, {**registration, 'ids': ['0', '9']})
        assert 'error' in registered_reply(app, bridge, {**registration, 'ids': ['2', '3']})
        reply = registered_reply(app, bridge, {**registration, 'ids': ['0', '1', '2']})
        assert 'result' in reply, reply
        assert [item['state'] for item in reply['result']['items']] == ['success'] * 3, reply
        with resources.bind():
            for asset in bridge.adapter.assets(GAME):
                info = Path(asset.managed_path) / '.info'
                sidecar = json.loads((info / 'metadata.json').read_text(encoding='utf8'))
                assert sidecar['internal_id'] == asset.internal_id
                assert load_usable_live_manifest(info / 'offline/index.html') is not None
        existing = preview(paths[:3])
        assert [row['state'] for row in existing['rows']] == ['existing'] * 3
        reply = registered_reply(app, bridge, {**context, 'preview': existing['preview'], 'ids': ['0']})
        assert 'result' in reply, reply
        assert reply['result']['items'][0]['state'] == 'skipped', reply
    finally:
        while not bridge.shutdown():
            app.processEvents()
            time.sleep(.01)
        db.close()

    reopened = DatabaseManager.open_existing(root / 'data/mod_manager.db', read_only=True)
    try:
        assert [tuple(row) for row in reopened._conn.execute(
            'SELECT app_id, external_id FROM mods ORDER BY external_id'
        )] == [(GAME, '41001'), (GAME, '41002'), (GAME, '41003')]
    finally:
        reopened.close()


if __name__ == '__main__':
    main(Path(sys.argv[1]))
