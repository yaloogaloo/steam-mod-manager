from hashlib import sha256
from types import SimpleNamespace
from uuid import uuid4
from zipfile import ZipFile

import pytest
from requests import ConnectionError as RequestConnectionError

from services.cloud_backup.cloud_auth import CloudAuthRequired
from services.cloud_backup.google_drive import CHUNK, Drive, DriveQuota, FOLDER, RetryUpload
from services.cloud_backup.repository_v2 import GameRepository, TransferBlocked, TransferError, safe_drive_label
from services.mutation_context import activate_test_context, reset_mutation_context
from tests.test_cloud_backup import FakeDrive, MemoryVault, Response


@pytest.fixture
def isolation(tmp_path):
    token = activate_test_context([tmp_path])
    try:
        yield tmp_path
    finally:
        reset_mutation_context(token)


class FaultDrive(FakeDrive):
    """Transport double, deliberately independent of the durable journal."""

    def __init__(self):
        super().__init__()
        self.uploaded_types = []
        self.fault = None
        self.sessions = []
        self.reads = []

    def upload(self, path, metadata, file_id, url, persist, progress):
        kind = metadata['appProperties']['type']
        self.sessions.append((kind, url))
        if self.fault == ('offline', kind):
            persist('https://www.googleapis.com/upload/drive/v3/files?upload_id=fixture')
            progress(1)
            raise RetryUpload('offline')
        if self.fault == ('rate', kind):
            raise RetryUpload('rate limit', code='RATE_LIMITED', retry_after=90)
        row = super().upload(path, metadata, file_id, url, persist, progress)
        self.uploaded_types.append(kind)
        if self.fault == ('crash', kind):
            self.fault = None
            raise RuntimeError('simulated local loss after a successful upload')
        return row

    def download(self, file_id, path, props, progress):
        self.reads.append(file_id)
        super().download(file_id, path, props, progress)


def journal():
    ledger = {}

    def write(key, updates=None):
        row = ledger.setdefault(key, {})
        if updates is not None:
            row.update(updates)
        return dict(row)

    return ledger, write


def example(root, *, game='steam:111', name=None, mod_uuid=None):
    path = root / (name or uuid4().hex)
    with ZipFile(path, 'w') as archive:
        archive.writestr('nested/asset.txt', b'isolation payload')
    uid = mod_uuid or str(uuid4())
    revision = sha256(b'source files').hexdigest()
    digest = sha256(path.read_bytes()).hexdigest()
    sealed = SimpleNamespace(path=path, archive_id='archive-id', game_key=game, mod_uuid=uid,
                             source_revision=revision, source_bytes=17, archive_bytes=path.stat().st_size,
                             member_count=1, archive_sha256=digest, archive_format_version=2,
                             manifest={'members': ['nested/asset.txt']})
    task = {'task_id': 1, 'game_key': game, 'mod_uuid': uid, 'source_revision': revision}
    return task, sealed


def completed(task, sealed, result):
    return dict(task, task_state='COMPLETED', version_ref=result['receipt_id'],
                content_sha256=sealed.archive_sha256)


def test_remote_publication_restarts_after_lost_response_and_lost_journal(isolation):
    drive = FaultDrive()
    vault = MemoryVault()
    _, write = journal()
    task, seal = example(isolation)
    integration = GameRepository(drive, vault, 'account', write, isolation / 'd')
    drive.fault = ('crash', 'archive')
    with pytest.raises(RuntimeError, match='successful upload'):
        integration.publish_mod(task, seal)
    assert drive.uploaded_types == ['archive']
    _, fresh = journal()
    restarted = GameRepository(drive, vault, 'account', fresh, isolation / 'd')
    phases = []
    published = restarted.publish_mod(task, seal, on_remote_verify=lambda: phases.append('verify'),
                                      on_commit=lambda: phases.append('receipt'))
    assert phases == ['verify', 'receipt']
    assert drive.uploaded_types == ['archive', 'receipt']
    rows = [completed(task, seal, published)]
    batch = {'batch_id': 'batch-one', 'game_key': task['game_key'], 'account_key': 'account'}
    drive.fault = ('crash', 'manifest')
    with pytest.raises(RuntimeError, match='successful upload'):
        restarted.publish_manifest(batch, rows)
    manifest_id = restarted.publish_manifest(batch, rows)
    assert drive.uploaded_types == ['archive', 'receipt', 'manifest']
    assert restarted.read_manifest(task['game_key'], manifest_id)['tasks'][0]['version_ref'] == published['receipt_id']
    assert [row['id'] for row in restarted.list_manifests(task['game_key'])] == [manifest_id]
    target = isolation / 'restore' / 'download.zip'
    read = restarted.download_version(task['game_key'], task['mod_uuid'], published['receipt_id'], target)
    assert read['archive']['manifest'] == seal.manifest
    assert target.read_bytes() == seal.path.read_bytes()


def test_missing_or_damaged_archive_blocks_manifest_and_identifies_task(isolation):
    drive = FaultDrive()
    _, write = journal()
    task, seal = example(isolation)
    integration = GameRepository(drive, MemoryVault(), 'account', write, isolation / 'd')
    published = integration.publish_mod(task, seal)
    archive_id = published['archive_id']
    row = drive.rows[archive_id]
    original = row['sha256Checksum']
    row['sha256Checksum'] = '0' * 64
    batch = {'batch_id': 'batch-bad', 'game_key': task['game_key']}
    items = [completed(task, seal, published)]
    with pytest.raises(TransferError) as damaged:
        integration.publish_manifest(batch, items)
    assert damaged.value.task_id == task['task_id'] and damaged.value.code == 'REMOTE_VERIFY_FAILED'
    row['sha256Checksum'] = original
    manifest_id = integration.publish_manifest(batch, items)
    drive.rows.pop(archive_id)
    with pytest.raises(TransferError) as missing:
        integration.read_manifest(task['game_key'], manifest_id)
    assert missing.value.task_id == task['task_id'] and missing.value.code == 'REMOTE_OBJECT_MISSING'


def test_session_intent_survives_network_and_scopes_duplicate_content(isolation):
    drive = FaultDrive()
    vault = MemoryVault()
    ledger, write = journal()
    task, seal = example(isolation)
    integration = GameRepository(drive, vault, 'account', write, isolation / 'd')
    drive.fault = ('offline', 'archive')
    with pytest.raises(TransferBlocked, match='offline') as blocked:
        integration.publish_mod(task, seal)
    assert blocked.value.code == 'NETWORK_UNAVAILABLE'
    assert drive.sessions[0][1] is None and drive.sessions[1][1].startswith('https://')
    assert not any('https://' in str(row) for row in ledger.values())
    drive.fault = None
    published = integration.publish_mod(task, seal)
    assert all(value is None for value in vault.values())
    assert integration.publish_mod(task, seal)['archive_id'] == published['archive_id']
    other_task, other_seal = example(isolation, game='steam:222', mod_uuid=task['mod_uuid'])
    other_seal.path.write_bytes(seal.path.read_bytes())
    other_seal.archive_sha256 = seal.archive_sha256
    other = integration.publish_mod(other_task, other_seal)
    assert other['archive_id'] != published['archive_id']
    with pytest.raises(TransferError):
        integration.download_version(other_task['game_key'], task['mod_uuid'],
                                     published['receipt_id'], isolation / 'wrong.zip')
    assert not (isolation / 'wrong.zip').exists()


def test_readback_when_drive_has_no_checksum_and_rate_limit_is_bounded(isolation):
    class NoChecksum(FaultDrive):
        def upload(self, *args, **kwargs):
            result = super().upload(*args, **kwargs)
            result.pop('sha256Checksum', None)
            return result

    drive = NoChecksum()
    _, write = journal()
    task, seal = example(isolation)
    integration = GameRepository(drive, MemoryVault(), 'account', write, isolation / 'd')
    drive.fault = ('rate', 'archive')
    with pytest.raises(TransferBlocked) as error:
        integration.publish_mod(task, seal)
    assert error.value.code == 'RATE_LIMITED' and error.value.retry_after == 90
    assert len(drive.sessions) == 1
    drive.fault = None
    published = integration.publish_mod(task, seal)
    assert published['archive_id'] in drive.reads


class HttpResponse(Response):
    def close(self):
        pass


@pytest.mark.parametrize(('status', 'reason', 'error', 'expected_code'), (
    (401, '', CloudAuthRequired, None),
    (403, 'storageQuotaExceeded', DriveQuota, None),
    (429, 'rateLimitExceeded', RetryUpload, 'RATE_LIMITED'),
    (503, '', RetryUpload, 'NETWORK_UNAVAILABLE'),
))
def test_real_drive_classifies_http_with_server_retry_after(status, reason, error, expected_code):
    class Session:
        def request(self, *args, **kwargs):
            return HttpResponse(status, {'Retry-After': '60'}, {'error': {'errors': [{'reason': reason}]}})

    drive = Drive(Session())
    drive.respect_retry_after = True
    with pytest.raises(error) as failure:
        drive.request('GET', 'https://www.googleapis.com/drive/v3/files')
    if expected_code:
        assert failure.value.code == expected_code and failure.value.retry_after == 60


def test_real_drive_resumes_308_and_replaces_expired_session_with_same_id(tmp_path):
    path = tmp_path / 'archive.zip'
    size = CHUNK + 1
    with path.open('wb') as stream:
        stream.truncate(size)
    first = 'https://www.googleapis.com/upload/drive/v3/files?upload_id=old'
    second = 'https://www.googleapis.com/upload/drive/v3/files?upload_id=new'
    checks = []

    class Session:
        def request(self, method, url, **kwargs):
            if method == 'POST':
                assert kwargs['json']['id'] == 'reserved'
                return HttpResponse(200, {'Location': second})
            content = kwargs['headers']['Content-Range']
            checks.append((url, content))
            if url == first:
                return HttpResponse(410)
            if content.startswith('bytes 0-'):
                return HttpResponse(308, {'Range': f'bytes=0-{CHUNK - 1}'})
            return HttpResponse(200, payload={'id': 'reserved'})

    offsets, saved = [], []
    drive = Drive(Session())
    metadata = {'appProperties': {'size': str(size)}, 'mimeType': 'application/zip'}
    assert drive.upload(path, metadata, 'reserved', first, saved.append, offsets.append)['id'] == 'reserved'
    assert saved == [None, second] and offsets == [0, CHUNK, size]
    assert checks[-1] == (second, f'bytes {CHUNK}-{CHUNK}/{size}')


def test_real_drive_reports_send_failure_without_implicit_replay():
    class Session:
        def request(self, *args, **kwargs):
            raise RequestConnectionError('network fixture')

    with pytest.raises(RetryUpload) as error:
        Drive(Session()).request('PUT', 'https://www.googleapis.com/drive/v3/files', retry=False)
    assert error.value.code == 'NETWORK_UNAVAILABLE'


def test_drive_rename_and_delete_file_http():
    calls = []

    class Session:
        def request(self, method, url, **kwargs):
            calls.append((method, url, kwargs.get('params'), kwargs.get('json')))
            if method == 'PATCH':
                return HttpResponse(200, payload={'id': 'f-1', 'name': kwargs['json']['name'], 'parents': ['p'], 'appProperties': {}})
            if method == 'DELETE' and url.endswith('/f-missing'):
                return HttpResponse(404)
            return HttpResponse(204)

    drive = Drive(Session())
    renamed = drive.rename_file('f-1', 'Batches')
    assert renamed['name'] == 'Batches'
    drive.delete_file('f-1')
    drive.delete_file('f-missing')
    assert calls[0][0] == 'PATCH' and calls[0][2] == {'fields': 'id,name,parents,appProperties'} and calls[0][3] == {'name': 'Batches'}
    assert calls[1][0] == 'DELETE' and calls[1][1].endswith('/f-1')
    assert calls[2][0] == 'DELETE' and calls[2][1].endswith('/f-missing')


def test_safe_drive_label_and_readable_naming(isolation):
    assert safe_drive_label('  星际: 模组/测试*?"<>|  \x00\x1f  ') == '星际 模组 测试'
    assert safe_drive_label('...hello   world...') == 'hello world'
    assert len(safe_drive_label('a' * 100, max_len=36)) == 36
    assert safe_drive_label('') == ''

    drive = FaultDrive()
    _, write = journal()
    repo = GameRepository(drive, MemoryVault(), 'acct1234567890', write, isolation / 'd')
    task, seal = example(isolation, game='steam:4348910')
    published = repo.publish_mod(task, seal, game_name='Stellaris: 群星', mod_name='UI Overhaul / 4K')
    manifest_id = repo.publish_manifest(
        {'batch_id': 'batch99990000', 'game_key': 'steam:4348910', 'account_key': 'acct1234567890'},
        [completed(task, seal, published)],
        game_name='Stellaris: 群星',
    )
    folder_names = {r['name'] for r in drive.rows.values() if r.get('mimeType') == FOLDER}
    assert 'Account--acct1234' in folder_names
    assert 'steam-4348910--Stellaris 群星' in folder_names
    assert 'Batches' in folder_names
    assert f"UI Overhaul 4K--{task['mod_uuid'][:8]}" in folder_names

    archive_row = drive.rows[published['archive_id']]
    receipt_row = drive.rows[published['receipt_id']]
    manifest_row = drive.rows[manifest_id]
    assert archive_row['name'] == f"UI Overhaul 4K--{seal.archive_sha256[:12]}.zip"
    assert receipt_row['name'].startswith('v-') and receipt_row['name'].endswith(f"--{task['source_revision'][:8]}.json")
    assert manifest_row['name'].startswith('batch-') and manifest_row['name'].endswith('--batch999.json')

    # Idempotent sidecars
    g1 = repo.upsert_game_metadata('steam:4348910', game_name='Stellaris: 群星', app_id=4348910)
    g2 = repo.upsert_game_metadata('steam:4348910', game_name='Stellaris: 群星', app_id=4348910)
    assert g1['created'] is True and g2['created'] is False and g2['updated'] is False and g1['file_id'] == g2['file_id']
    m1 = repo.upsert_mod_metadata('steam:4348910', task['mod_uuid'], mod_name='UI Overhaul / 4K', game_name='Stellaris: 群星', app_id=4348910)
    m2 = repo.upsert_mod_metadata('steam:4348910', task['mod_uuid'], mod_name='UI Overhaul / 4K', game_name='Stellaris: 群星', app_id=4348910)
    assert m1['created'] is True and m2['created'] is False and m1['file_id'] == m2['file_id']


def test_legacy_layout_zero_reupload_migration_idempotency_and_rollback(isolation):
    from services.cloud_backup.assets import stable_key

    drive = FaultDrive()
    _, write = journal()
    account = 'acctlegacy999'
    game_key = 'steam:4348910'
    task, seal = example(isolation, game=game_key)
    uid = task['mod_uuid']

    # Pre-seed legacy folder names using identical appProperties.folder markers
    root_id = drive.folder('root', 'root', 'SMM')
    v2_id = drive.folder(root_id, 'v2', 'Game Backups')
    acct_id = drive.folder(v2_id, 'a:' + stable_key(account), 'Account')
    game_id = drive.folder(acct_id, 'g:' + stable_key(game_key), game_key)
    manifests_id = drive.folder(game_id, 'manifests', 'Manifests')
    mods_id = drive.folder(game_id, 'mods', 'Mods')
    mod_id = drive.folder(mods_id, 'm:' + stable_key(uid), uid)
    drive.folder(mod_id, 'archive', 'Archives')
    drive.folder(mod_id, 'receipt', 'Versions')

    repo = GameRepository(drive, MemoryVault(), account, write, isolation / 'd')
    first = repo.publish_mod(task, seal, game_name='Stellaris', mod_name='Legacy Mod')
    uploads_after_first = drive.uploads
    # Zero re-upload on repeated publish
    second = repo.publish_mod(task, seal, game_name='Stellaris', mod_name='Legacy Mod')
    assert second['archive_id'] == first['archive_id']
    assert drive.uploads == uploads_after_first

    # Dry-run migration changes nothing
    dry = repo.migrate_game_layout(game_key, app_id=4348910, game_name='Stellaris', mod_names={uid: 'Legacy Mod'}, dry_run=True)
    assert dry['dry_run'] is True and dry['renamed_count'] == 4 and dry['created_sidecars'] == []
    assert drive.rows[acct_id]['name'] == 'Account'
    assert drive.rows[game_id]['name'] == game_key
    assert drive.rows[manifests_id]['name'] == 'Manifests'
    assert drive.rows[mod_id]['name'] == uid

    # Real in-place migration
    migrated = repo.migrate_game_layout(game_key, app_id=4348910, game_name='Stellaris', mod_names={uid: 'Legacy Mod'}, dry_run=False)
    assert migrated['dry_run'] is False and migrated['renamed_count'] == 4 and len(migrated['created_sidecars']) == 2
    assert drive.rows[acct_id]['name'] == 'Account--acctlega'
    assert drive.rows[game_id]['name'] == 'steam-4348910--Stellaris'
    assert drive.rows[manifests_id]['name'] == 'Batches'
    assert drive.rows[mod_id]['name'] == f'Legacy Mod--{uid[:8]}'

    # Strictly idempotent on second run
    again = repo.migrate_game_layout(game_key, app_id=4348910, game_name='Stellaris', mod_names={uid: 'Legacy Mod'}, dry_run=False)
    assert again['renamed_count'] == 0 and again['skipped_count'] == 4 and again['created_sidecars'] == []

    # Rollback restores legacy names and removes created sidecars
    rolled = repo.rollback_layout(migrated['rollback_plan'])
    assert rolled['restored_count'] == 4 and rolled['deleted_sidecars'] == 2
    assert drive.rows[acct_id]['name'] == 'Account'
    assert drive.rows[game_id]['name'] == game_key
    assert drive.rows[manifests_id]['name'] == 'Manifests'
    assert drive.rows[mod_id]['name'] == uid
    for sid in migrated['created_sidecars']:
        assert sid not in drive.rows

    # Existing archive remains 100% downloadable after migration + rollback
    out = isolation / 'after_rollback.zip'
    repo.download_version(game_key, uid, first['receipt_id'], out)
    assert out.read_bytes() == seal.path.read_bytes()


def test_delete_version_if_unreferenced_and_shared_zip_safety(isolation):
    drive = FaultDrive()
    _, write = journal()
    repo = GameRepository(drive, MemoryVault(), 'account', write, isolation / 'd')
    task1, seal1 = example(isolation, game='steam:111')
    pub1 = repo.publish_mod(task1, seal1)
    manifest_id = repo.publish_manifest(
        {'batch_id': 'batch-keep', 'game_key': 'steam:111', 'account_key': 'account'},
        [completed(task1, seal1, pub1)],
    )
    assert repo.get_batch_manifest(manifest_id)['batch_id'] == 'batch-keep'

    # Referenced by manifest -> must refuse without deleting
    blocked = repo.delete_version_if_unreferenced('steam:111', task1['mod_uuid'], pub1['receipt_id'])
    assert blocked['deleted'] is False and blocked['code'] == 'VERSION_REFERENCED'
    assert 'batch-keep' in blocked['referenced_by']
    assert pub1['receipt_id'] in drive.rows and pub1['archive_id'] in drive.rows

    # Unreferenced shared ZIP across two receipts of another mod
    task2, seal2 = example(isolation, game='steam:111')
    pub2 = repo.publish_mod(task2, seal2)
    task2b = dict(task2, source_revision=sha256(b'other revision').hexdigest())
    seal2b = SimpleNamespace(**{**seal2.__dict__, 'source_revision': task2b['source_revision']})
    pub2b = repo.publish_mod(task2b, seal2b)
    assert pub2['archive_id'] == pub2b['archive_id'] and pub2['receipt_id'] != pub2b['receipt_id']

    # Delete first unreferenced receipt -> archive MUST be kept because pub2b still references it
    res1 = repo.delete_version_if_unreferenced('steam:111', task2['mod_uuid'], pub2['receipt_id'])
    assert res1['deleted'] is True and res1['archive_deleted'] is False
    assert pub2['receipt_id'] not in drive.rows and pub2['archive_id'] in drive.rows

    # Delete second unreferenced receipt -> archive is now unreferenced and deleted
    res2 = repo.delete_version_if_unreferenced('steam:111', task2['mod_uuid'], pub2b['receipt_id'])
    assert res2['deleted'] is True and res2['archive_deleted'] is True
    assert pub2b['receipt_id'] not in drive.rows and pub2['archive_id'] not in drive.rows
