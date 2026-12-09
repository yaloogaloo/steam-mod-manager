"""Cloud backup uses real SQLite and package bytes with a Drive protocol fixture."""
from contextlib import closing
import hashlib
import json
import os
from pathlib import Path
import sqlite3
import sys
from threading import Event, Thread
import time
from types import ModuleType, SimpleNamespace
from urllib.error import HTTPError
from urllib.request import ProxyHandler, build_opener
from uuid import uuid4

import pytest

from core.db_manager import DatabaseManager
from core.game_info import GameInfo
from core.mod_platform import ModFileEntry, ModFilesBundle
from services.business_resources import BusinessResources
from services.cloud_backup.assets import Asset, inventory, prepare_mod
from services.cloud_backup import cloud_auth
from services.cloud_backup.cloud_auth import CloudCancelled, CloudError, CredentialVault
from services.cloud_backup.controller import Controller
from services.cloud_backup.google_drive import CHUNK, FOLDER, Drive, hashes
from services.cloud_backup.queue import Queue
from services.cloud_backup.recovery import (materialize_mod, read_mod_manifest, restore_mod,
                                            restore_snapshot, snapshot)
from services.cloud_backup.repository import Repository
from services.mutation_context import activate_test_context, reset_mutation_context


class MemoryVault(dict):
    def load(self):
        return self

    def update(self, key, value):
        self[key] = value


class FakeDrive:
    namespace = 'production'

    def __init__(self):
        self.rows = {}
        self.bytes = {}
        self.uploads = 0
        self.cancelled = lambda: False
        self.session = self

    def close(self):
        pass

    def about(self):
        return {'user': {'permissionId': 'test'}, 'storageQuota': {'limit': '1000000000', 'usage': '0'}}

    def root(self):
        return self.folder('root', 'root', 'SMM')

    def folder(self, parent, key, name):
        marker = f'smm:{self.namespace}:{key}'
        identity = f'{parent}/{marker}'
        self.rows.setdefault(identity, {'id': identity, 'mimeType': FOLDER, 'name': name,
                                        'parents': [parent], 'appProperties': {'folder': marker}})
        return identity

    def children(self, parents):
        return [row for row in self.rows.values() if set(row['parents']).intersection(parents)]

    def reserve_id(self):
        return uuid4().hex

    def file(self, file_id):
        return self.rows.get(file_id)

    def rename_file(self, file_id, new_name):
        row = self.rows.get(file_id)
        if not row:
            raise CloudError('file not found')
        row['name'] = new_name
        return dict(row)

    def delete_file(self, file_id):
        self.rows.pop(file_id, None)
        self.bytes.pop(file_id, None)

    def upload(self, path, metadata, file_id, url, persist, progress):
        self.uploads += 1
        self.bytes[file_id] = Path(path).read_bytes()
        size, digest, _ = hashes(path)
        self.rows[file_id] = dict(metadata, id=file_id, size=str(size), sha256Checksum=digest)
        progress(size)
        return self.rows[file_id]

    def download(self, file_id, path, props, progress):
        content = self.bytes[file_id]
        path.write_bytes(content)
        assert hashlib.sha256(content).hexdigest() == props['sha256']
        progress(len(content))


@pytest.fixture
def worlds(tmp_path):
    token = activate_test_context([tmp_path])
    try:
        with closing(DatabaseManager(tmp_path / 'one/data/mod_manager.db')) as source, closing(
                DatabaseManager(tmp_path / 'two/data/mod_manager.db')) as target:
            yield BusinessResources(tmp_path / 'one', source), BusinessResources(tmp_path / 'two', target)
    finally:
        reset_mutation_context(token)


def make_mod(resources, title, platform, files, *, app=480, listed=True, missing=(), data=None):
    db, library = resources.db, resources.path('mod')
    if app:
        db.upsert_game(GameInfo(app, 'Synthetic Game with a long name 测试所属游戏'))
    root = library / 'Synthetic Game' / title
    root.mkdir(parents=True)
    for name, content in files.items():
        path = root / name
        path.parent.mkdir(exist_ok=True, parents=True)
        path.write_bytes(content)
    uid = str(uuid4())
    bundle = ModFilesBundle([
        ModFileEntry(filename=name, path=name, type='optional' if index else 'main', enabled=index == 0,
                     metadata={'description': 'preserve file note', 'token': 'SECRET_FILE_CREDENTIAL'})
        for index, name in enumerate([*files, *missing])
    ]) if listed else ModFilesBundle()
    with db._conn:
        pk = db._conn.execute(
            """INSERT INTO mods (app_id,title,platform,source_type,internal_id,last_known_path,mod_files,
                                 source_url,workspace_id,favorite,user_notes,updated_at)
               VALUES (?,?,?,?,?,?,?,?,?,1,'keep note',datetime('now'))""",
            (app, title, platform, platform, uid, str(root), bundle.to_json(),
             'https://example.com/mod?token=SECRET_DOWNLOAD_TOKEN', title),
        ).lastrowid
        if data:
            db._conn.execute("UPDATE mods SET backup_metadata_json=? WHERE mod_id=?", (data, pk))
    return uid, root, pk


def prepare(resources, uid, directory):
    directory.mkdir(parents=True)
    result, = inventory(resources.db, resources.path('mod'), selected=[uid])
    return prepare_mod(result, directory, resources.db)


def publish_all(repository, assets):
    repository.queue.enroll_all(repository.account, assets)
    for asset in assets:
        repository.publish(asset)


def restore(repository, assets, resources, destination):
    destination.mkdir()
    meta = assets[-1]
    path = destination / 'mod.json'
    props = repository.fetch(repository.objects[meta.key]['id'], path)
    manifest = read_mod_manifest(path, props)
    payload = materialize_mod(manifest, repository, destination, lambda: False)
    return restore_mod(resources, manifest, payload), manifest


def test_sources_multi_file_directory_shared_blob_and_new_db(worlds, tmp_path):
    source, target = worlds
    nexus, _, pk = make_mod(source, 'Nexus multi', 'nexus', {'main.rar': b'A', 'optional.7z': b'B'})
    source.db.add_category_tag(pk, 'saved tag')
    collection = source.db.create_collection(480, '收藏包')
    source.db.add_mod_to_collection(collection.collection_id, pk)
    github, _, _ = make_mod(source, 'GitHub content', 'github', {'release.zip': b'A', 'source.zip': b'C'})
    steam, _, _ = make_mod(source, 'Steam loose', 'steam', {'Binaries/Win64/test.dll': b'D'}, listed=False)
    other, _, _ = make_mod(source, 'Local other', 'other', {'custom/file.pak': b'E'}, app=0, listed=False)
    absent, _, _ = make_mod(source, 'No resource', 'other', {}, missing=('missing.zip',))
    rows = inventory(source.db, source.path('mod'))
    assert {row.row['platform'] for row in rows} == {'steam', 'nexus', 'github', 'other'}
    assert next(row for row in rows if row.id == other).game == '未关联游戏'
    missing = next(row for row in rows if row.id == absent)
    assert len(missing.missing) == 1 and not missing.archives and not missing.loose

    drive, vault, queue = FakeDrive(), MemoryVault(), Queue(tmp_path)
    remote = Repository(drive, vault, queue, 'account')
    remote.discover()
    all_assets = {}
    for uid in (nexus, github, steam, other):
        assets = prepare(source, uid, tmp_path / uid)
        publish_all(remote, assets)
        all_assets[uid] = assets
    assert drive.uploads == 9  # five unique payloads plus four Mod manifests
    assert len({asset.path for asset in all_assets[steam]}) == 2
    assert all_assets[nexus][0].key == all_assets[github][0].key
    reader = Repository(drive, vault, Queue(tmp_path / 'fresh-map'), 'account')
    reader.discover()
    for uid, assets in all_assets.items():
        recovered, manifest = restore(reader, assets, target, tmp_path / ('restore-' + uid))
        assert recovered.is_relative_to(target.path('mod'))
        bundle = target.db.get_mod_files(target.db.find_mod_by_internal_id(uid))
        assert all('token' not in entry.metadata for entry in bundle.files)
        if uid == nexus:
            assert [(entry.type, entry.is_selected) for entry in bundle.files] == [('main', True), ('optional', False)]
            assert bundle.files[0].metadata['description'] == 'preserve file note'
            assert [tag.tag_value for tag in target.db.get_mod_tags(target.db.find_mod_by_internal_id(uid))] == ['saved tag']
            assert target.db.list_collections(480)[0].name == '收藏包'
            assert (recovered / 'main.rar').read_bytes() == b'A'
            assert '?token=' not in manifest['mod']['source_url']
        elif uid == steam:
            assert (recovered / 'Binaries/Win64/test.dll').read_bytes() == b'D'
        elif uid == other:
            assert (recovered / 'custom/file.pak').read_bytes() == b'E'
    assert not target.db.list_deployed_mod_ids()

    source.db._conn.execute("UPDATE mods SET display_name='Renamed mod' WHERE internal_id=?", (nexus,))
    source.db._conn.commit()
    renamed = prepare(source, nexus, tmp_path / 'renamed')
    publish_all(remote, renamed)
    assert drive.uploads == 10
    assert all_assets[nexus][0].key == renamed[0].key
    assert all_assets[nexus][-1].key in remote.objects


def test_partial_same_name_and_restore_collision_preserves_current_data(worlds, tmp_path):
    source, target = worlds
    first, _, _ = make_mod(source, 'A', 'nexus', {'same.zip': b'una'}, missing=('missing.zip',))
    second, _, _ = make_mod(source, 'B', 'other', {'same.zip': b'dos'})
    remote = Repository(FakeDrive(), MemoryVault(), Queue(tmp_path), 'account')
    remote.discover()
    assets = prepare(source, first, tmp_path / 'first')
    for plan in (assets, prepare(source, second, tmp_path / 'second')):
        publish_all(remote, plan)
    assert remote.drive.uploads == 4
    recovered, manifest = restore(remote, assets, target, tmp_path / 'restore-1')
    assert manifest['missing'][0][1] == 'missing.zip'
    (recovered / 'same.zip').write_bytes(b'live-local')
    with target.db._conn:
        target.db._conn.execute("UPDATE mods SET deploy_status='deployed',user_notes='live' WHERE internal_id=?", (first,))
    with pytest.raises(CloudError, match='同名异内容'):
        restore(remote, assets, target, tmp_path / 'restore-2')
    assert (recovered / 'same.zip').read_bytes() == b'live-local'
    row = target.db._conn.execute('SELECT deploy_status,user_notes FROM mods WHERE internal_id=?', (first,)).fetchone()
    assert tuple(row) == ('deployed', 'live')


def test_uncommitted_upload_reconciles_using_reserved_drive_id(worlds, tmp_path, monkeypatch):
    source, _ = worlds
    uid, _, _ = make_mod(source, 'Restart', 'other', {'original.zip': b'test'})
    asset = prepare(source, uid, tmp_path / 'preparation')[0]
    drive, vault, queue = FakeDrive(), MemoryVault(), Queue(tmp_path)
    remote = Repository(drive, vault, queue, 'account')
    remote.discover()
    queue.enroll('account', asset)
    update = queue.status
    def fail_on_commit(*args, **kwargs):
        if kwargs.get('status') == 'done':
            raise OSError('synthetic local commit failure')
        return update(*args, **kwargs)
    monkeypatch.setattr(queue, 'status', fail_on_commit)
    with pytest.raises(OSError):
        remote.publish(asset)
    persisted = update('account', asset.key)['file_id']
    new = Repository(drive, vault, Queue(tmp_path), 'account')
    new.discover()
    new.publish(asset)
    assert drive.uploads == 1
    assert new.queue.status('account', asset.key)['file_id'] == persisted


def test_scoped_discovery_excludes_steamx_and_moved_file(worlds, tmp_path):
    source, _ = worlds
    uid, _, _ = make_mod(source, 'Identical names', 'other', {'same.zip': b'same bytes'})
    asset = prepare(source, uid, tmp_path / 'asset')[0]
    drive = FakeDrive()
    remote = Repository(drive, MemoryVault(), Queue(tmp_path), 'smm-account')
    remote.discover()
    publish_all(remote, [asset])
    foreign = {'id': 'foreign', 'parents': ['root'], 'mimeType': FOLDER, 'name': 'SMM',
               'appProperties': {'folder': 'steamx:production:root'}}
    drive.rows['foreign'] = foreign
    actual = remote.objects[asset.key]
    drive.rows['impostor'] = dict(actual, id='impostor', parents=['foreign'])
    remote.discover()
    assert 'impostor' not in remote.ids
    drive.rows[actual['id']] = dict(actual, parents=['foreign'])
    with pytest.raises(CloudError):
        remote.require_object(actual['id'])


def test_database_snapshot_is_sanitized_and_exported_to_new_directory(worlds, tmp_path):
    source, target = worlds
    uid, folder, pk = make_mod(source, 'DB source', 'github', {'resource.zip': b'original'},
                               data='SECRET_LEGACY_BACKUP')
    catalog = source.path('data/mod_types.json')
    from services.mod_type_catalog import ModTypeCatalog
    types = ModTypeCatalog(catalog)
    types.reload(read_only=True)
    item, _ = types.ensure_named_type(480, '用户类型')
    types.persist()
    with source.db._conn:
        source.db._conn.execute("UPDATE mods SET deploy_status='deployed',type_id=? WHERE mod_id=?", (item.type_id, pk))
    work = tmp_path / 'snapshot'
    work.mkdir()
    asset = snapshot(source, work)
    out = restore_snapshot(asset.path, tmp_path / 'separate-copy', target.db)
    assert (out / 'data/mod_types.json').is_file()
    db_data = (out / 'data/mod_manager.db').read_bytes()
    for secret in (b'SECRET_LEGACY_BACKUP', b'SECRET_DOWNLOAD_TOKEN', b'SECRET_FILE_CREDENTIAL'):
        assert secret not in db_data
    with closing(sqlite3.connect(out / 'data/mod_manager.db')) as verify:
        row, = verify.execute('SELECT internal_id,deploy_status,last_known_path,type_id FROM mods')
    assert row == (uid, 'not_deployed', '', item.type_id)
    assert target.db.find_mod_by_internal_id(uid) is None
    assert (folder / 'resource.zip').read_bytes() == b'original'
    with pytest.raises(CloudError):
        restore_snapshot(asset.path, out, target.db)


class Response:
    def __init__(self, status, headers=None, payload=None):
        self.status_code, self.headers, self.payload = status, headers or {}, payload or {}

    def __enter__(self):
        return self

    def __exit__(self, *_):
        pass

    def json(self):
        return self.payload


def test_resumable_probe_streams_only_remaining_bytes(tmp_path):
    path = tmp_path / 'large.zip'
    with path.open('wb') as output:
        output.truncate(CHUNK * 5 + 173)
    size, sha, _ = hashes(path)
    url = 'https://www.googleapis.com/upload/drive/v3/files?upload_id=fixture'
    ranges = []
    class Session:
        def request(self, method, request_url, *, data, headers, **_):
            assert method == 'PUT' and request_url == url
            content_range = headers['Content-Range']
            ranges.append(content_range)
            if content_range.startswith('bytes */'):
                return Response(308, {'Range': f'bytes=0-{CHUNK * 4 - 1}'})
            assert len(data) <= CHUNK
            if len(ranges) == 2:
                return Response(308, {'Range': f'bytes=0-{CHUNK * 5 - 1}'})
            return Response(200, payload={'id': 'reserved'})
    drive = Drive(Session())
    progress = []
    assert drive.upload(path, {'appProperties': {'size': str(size), 'sha256': sha},
                               'mimeType': 'application/octet-stream'}, 'reserved', url, lambda _: None,
                        progress.append) == {'id': 'reserved'}
    assert progress == [4 * CHUNK, 5 * CHUNK, size]


def test_windows_dpapi_local_disconnect_retains_session_keys(worlds, tmp_path):
    vault = CredentialVault(tmp_path)
    vault.save({'client': {'installed': 'fixture'}, 'authorization': {'refresh_token': 'OPAQUE_TOKEN'},
                'upload:fixture': 'OPAQUE_SESSION'})
    assert b'OPAQUE' not in vault.path.read_bytes()
    vault.disconnect()
    assert 'authorization' not in vault.load()
    assert vault.load()['upload:fixture'] == 'OPAQUE_SESSION'


def test_inventory_thousands_is_paginated_and_uses_real_game_ids(worlds):
    source, _ = worlds
    db = source.db
    db.upsert_game(GameInfo(480, 'Synthetic'))
    with db._conn:
        db._conn.executemany(
            "INSERT INTO mods (app_id,internal_id,platform,title,updated_at) VALUES (480,?,'other',?,datetime('now'))",
            ((str(uuid4()), f'Fixture {index:04}') for index in range(3500)),
        )
    controller = Controller(source)
    start = time.monotonic()
    controller._scan()
    result = controller.state({'page': 10, 'app_id': '480'})
    assert len(result['rows']) == 60 and result['total'] == 3500
    assert result['games'] == [(480, 'Synthetic')]
    print(f'3500 asset inventory + paginated query: {time.monotonic() - start:.3f} s')


@pytest.fixture
def oauth_flow(monkeypatch):
    calls = []
    class Flow:
        @classmethod
        def from_client_config(cls, client, scopes, **kwargs):
            assert scopes == [cloud_auth.SCOPE]
            assert kwargs['autogenerate_code_verifier']
            return cls()

        def authorization_url(self, **kwargs):
            assert kwargs == {'access_type': 'offline', 'prompt': 'consent'}
            return self.redirect_uri, 'valid-state'

        def fetch_token(self, *, code, timeout):
            calls.append(code)
            assert timeout == 15
            self.credentials = SimpleNamespace(refresh_token='fixture-refresh', granted_scopes=[cloud_auth.SCOPE],
                                               to_json=lambda: '{"refresh_token":"fixture-refresh"}')

    module = ModuleType('google_auth_oauthlib.flow')
    module.InstalledAppFlow = Flow
    package = ModuleType('google_auth_oauthlib')
    package.flow = module
    monkeypatch.setitem(sys.modules, 'google_auth_oauthlib', package)
    monkeypatch.setitem(sys.modules, 'google_auth_oauthlib.flow', module)
    return calls


def test_oauth_listens_before_browser_and_checks_state(oauth_flow):
    vault = MemoryVault(client={'installed': {}})
    http = build_opener(ProxyHandler({}))
    responses = []
    def callbacks(url):
        try:
            http.open(url + '?state=wrong&code=wrong', timeout=2)
        except HTTPError as exc:
            responses.append(exc.code)
            exc.close()
        with http.open(url + '?state=valid-state&code=valid-code', timeout=2) as result:
            responses.append(result.status)
    workers = []
    def open_browser(url):
        worker = Thread(target=callbacks, args=(url,))
        workers.append(worker)
        worker.start()
        return True
    cloud_auth.authorize(vault, open_browser, timeout=4)
    workers[0].join(3)
    assert responses == [400, 200]
    assert oauth_flow == ['valid-code']
    assert vault['authorization']['refresh_token'] == 'fixture-refresh'


def test_oauth_cancel_timeout_and_listener_failure(oauth_flow, monkeypatch):
    vault = MemoryVault(client={'installed': {}})
    cancelled = Event()
    def cancel_browser(_):
        cancelled.set()
    with pytest.raises(CloudCancelled):
        cloud_auth.authorize(vault, cancel_browser, cancelled.is_set)
    with pytest.raises(CloudError, match='超时'):
        cloud_auth.authorize(vault, lambda _: True, timeout=0.01)
    def unavailable(*_args, **_kwargs):
        raise OSError('fixture loopback failure')
    monkeypatch.setattr(cloud_auth, 'create_connection', unavailable)
    with pytest.raises(CloudError, match='未打开授权页面'):
        cloud_auth.authorize(vault, lambda _: pytest.fail('Browser must not be opened'))
    assert not oauth_flow and 'authorization' not in vault


def test_diagnostic_uses_a_separate_namespace_and_restores_synthetic_files(worlds, monkeypatch):
    from services.cloud_backup import diagnostic

    source, _ = worlds
    controller = Controller(source)
    drive = FakeDrive()
    def open_diagnostic(_vault, *, cancelled, namespace):
        assert namespace == 'diagnostic'
        drive.namespace = namespace
        drive.cancelled = cancelled
        return drive
    controller.vault = MemoryVault()
    monkeypatch.setattr(diagnostic, 'open_drive', open_diagnostic)
    evidence = diagnostic.run_diagnostic(controller)
    assert evidence['state'] == 'passed' and len(evidence['hashes']) == 2
    assert all('smm:production:' not in key for key in drive.rows)
    assert not controller.library.exists()


def test_python_cloud_recovery_entry_creates_only_an_isolated_db(tmp_path, monkeypatch):
    import main

    calls = []
    monkeypatch.setattr(main, '_configure_logging', lambda **_: None)
    monkeypatch.setattr(main, 'launch_gui', lambda **kwargs: calls.append(kwargs) or 0)
    root = tmp_path / 'empty-cloud-recovery'
    assert main.main(['cloud-recovery', str(root), '--host', 'qt']) == 0
    assert calls == [{'validation_root': str(root)}]
    with closing(DatabaseManager.open_existing(root / 'data/mod_manager.db')) as recovered:
        assert recovered._conn.execute('SELECT COUNT(*) FROM mods').fetchone()[0] == 0
        assert all(game.app_id == 0 for game in recovered.list_games())
    assert main.main(['cloud-recovery', str(root), '--host', 'qt']) == 0


def test_conflicting_download_can_be_recovered_to_separate_workspace(worlds, tmp_path):
    source, target = worlds
    uid, _, _ = make_mod(source, 'Collision test', 'other', {'file.zip': b'cloud-original'})
    assets = prepare(source, uid, tmp_path / 'conflict-prepared')
    controller = Controller(target)
    drive = FakeDrive()
    remote = Repository(drive, MemoryVault(), controller.queue, 'fixture')
    remote.discover()
    publish_all(remote, assets)
    existing, _ = restore(remote, assets, target, tmp_path / 'first-copy')
    (existing / 'file.zip').write_bytes(b'local copy')
    controller.account = 'fixture'
    controller.connection = 'connected'
    file_id = remote.objects[assets[-1].key]['id']
    controller._enqueue_download(remote, file_id)
    assert controller._next(remote)
    task = controller.state({})['tasks'][0]
    assert task['status'] == 'failed' and task['can_isolate']
    controller._enqueue_download(remote, file_id, isolated=True)
    assert controller._next(remote)
    recovered = Path(controller.restore_output)
    assert recovered.is_relative_to(target.root / '_tmp/cloud-recovery')
    assert next((recovered / 'mod').rglob('file.zip')).read_bytes() == b'cloud-original'
    assert (existing / 'file.zip').read_bytes() == b'local copy'


@pytest.mark.skipif(os.name != 'nt', reason='Windows extended-length file path')
def test_restore_sibling_staging_crosses_win32_path_limit(tmp_path):
    from services.cloud_backup.recovery import _install_file

    parent = tmp_path / ('x' * (246 - len(str(tmp_path)) - 1))
    assert len(str(parent)) == 246
    parent.mkdir()
    source = tmp_path / 'source.zip'
    source.write_bytes(b'verified-original')
    target = parent / 'asset.zip'
    assert len(str(target)) < 260 < len(str(parent / ('.smm-cloud-' + '0' * 32)))
    _install_file(source, target, lambda: False)
    assert target.read_bytes() == b'verified-original'
    source.write_bytes(b'changed-source')
    with pytest.raises(FileExistsError):
        _install_file(source, target, lambda: False)
    assert target.read_bytes() == b'verified-original'
    assert list(parent.iterdir()) == [target]


def test_confirm_all_and_first_auto_observation_do_not_enqueue_old_library(worlds):
    source, _ = worlds
    first, _, _ = make_mod(source, 'First Mod', 'other', {'same.zip': b'A'})
    make_mod(source, 'Second Mod', 'github', {'same.zip': b'A'})
    controller = Controller(source)
    drive = FakeDrive()
    remote = Repository(drive, MemoryVault(), controller.queue, 'fixture')
    remote.discover()
    controller.account = 'fixture'
    controller.connection = 'connected'
    assert not controller.queue.prefs()['automatic']
    controller._prepare(remote, {'scope': 'all'})
    assert controller.plan[1]['mods'] == 2 and controller.plan[1]['files'] == 2
    assert sum(asset.size for asset in controller.plan[0] if asset.kind == 'blob') == 1
    assert not controller.queue.rows('fixture')
    controller._operation('discard', {}, remote)
    controller._set_policy({'automatic': True})
    assert first in controller.queue.observe('fixture')
    controller._automatic(remote)
    assert not controller.queue.rows('fixture')
    make_mod(source, 'New Mod', 'other', {'latest.zip': b'C'})
    controller._automatic(remote)
    assert len(controller.queue.rows('fixture')) == 2

