"""Current asset contracts against real SQLite and a Drive transport fixture."""

from hashlib import sha256
from contextlib import closing
import json
import shutil
from zipfile import ZipFile

import pytest

from core.db_manager import DatabaseManager
from frontend.library_adapter import LibraryAdapter
from services.cloud_backup.cloud_auth import CloudError
from services.cloud_backup.current_assets import CurrentAssets
from services.cloud_backup.current_index import entry
from services.content_status_eval import persist_evaluated_content_status
from tests.test_cloud_backup import FakeDrive, MemoryVault, make_mod, worlds


class CurrentDrive(FakeDrive):
    namespace = 'test-current'

    def __init__(self):
        super().__init__()
        self.asset_uploads = 0
        self.fail_after_pointer = False
        self.fail_upload = False

    def upload(self, path, metadata, file_id, url, persist, progress):
        if metadata['appProperties']['type'] == 'archive':
            if self.fail_upload:
                raise CloudError('upload failed')
            self.asset_uploads += 1
        return super().upload(path, metadata, file_id, url, persist, progress)

    def replace_json(self, file_id, contents, properties):
        self.bytes[file_id] = contents
        row = self.rows[file_id]
        row.update(appProperties=properties, size=str(len(contents)),
                   sha256Checksum=sha256(contents).hexdigest())
        if self.fail_after_pointer:
            self.fail_after_pointer = False
            raise CloudError('response lost after pointer update')
        return row


def service(resources, drive):
    assets = CurrentAssets(resources.db, resources.path('mod'), resources.path('_tmp/cloud-assets'),
                           MemoryVault(), lambda expected: (drive, 'test-account'))
    resources.db.cloud_assets = assets
    return assets


def make_zip(path, message):
    with ZipFile(path, 'w') as archive:
        archive.writestr('Mod/data/config.xml', message)
    return path


def test_deleted_source_metadata_workspace_and_failed_replacement(worlds):
    source, _ = worlds
    drive = CurrentDrive()
    assets = service(source, drive)
    identity, root, pk = make_mod(source, 'Anno loose files', 'other',
                                  {'Mod/data/config.xml': b'original'}, app=916440)
    first = assets.publish_managed(identity)
    shutil.rmtree(root)
    assert not root.exists()
    assert persist_evaluated_content_status(pk, None, db=source.db) == 'healthy'
    assert [a.internal_id for a in LibraryAdapter(source.db).assets(916440)] == [identity]
    assert (assets.deployment_source(identity) / 'Mod/data/config.xml').read_bytes() == b'original'
    source.db.update_mod_user_metadata(pk, {'display_name': 'Changed name', 'user_notes': 'Updated'})
    assert entry(source.db, identity)['metadata_pending']
    synced = assets.sync_metadata(identity)
    assert synced['pointer'] == first['pointer']
    assert synced['manifest']['metadata']['display_name'] == 'Changed name'
    assert synced['manifest']['metadata']['user_notes'] == 'Updated'
    assert drive.asset_uploads == 1
    assert not entry(source.db, identity)['metadata_pending']

    workspace = assets.open_workspace(identity)
    (workspace / 'Mod/data/config.xml').unlink()
    (workspace / 'Mod/data/another.xml').write_bytes(b'updated')
    drive.fail_upload = True
    with pytest.raises(CloudError, match='upload failed'):
        assets.sync_workspace(identity)
    assert (workspace / 'Mod/data/another.xml').read_bytes() == b'updated'
    assert entry(source.db, identity)['current_json'] == synced
    drive.fail_upload = False
    updated = assets.sync_workspace(identity)
    assert synced['manifest']['asset']['id'] not in drive.bytes
    assert (assets.deployment_source(identity) / 'Mod/data/another.xml').read_bytes() == b'updated'
    assert not workspace.exists()
    assert updated['manifest']['asset']['sha256'] != first['manifest']['asset']['sha256']


def test_original_zip_replacement_recovers_after_remote_commit_and_restart(worlds, tmp_path, monkeypatch):
    resources, _ = worlds
    drive = CurrentDrive()
    assets = service(resources, drive)
    identity, _, pk = make_mod(resources, 'Archive', 'nexus', {}, app=916440)
    old = make_zip(tmp_path / 'First.zip', b'original')
    new = make_zip(tmp_path / 'New.zip', b'new')
    def reject_zip_read(*args, **kwargs):
        raise AssertionError('ZIP contents must not be inspected during replacement')
    monkeypatch.setattr('zipfile.ZipFile', reject_zip_read)
    first = assets.replace_zip(identity, old)
    drive.fail_after_pointer = True
    with pytest.raises(CloudError, match='response lost'):
        assets.replace_zip(identity, new)
    assert first['manifest']['asset']['id'] in drive.bytes
    assert entry(resources.db, identity)['pending_json']
    assert new.is_file()
    with closing(DatabaseManager(resources.db.db_path)) as reopened:
        resumed = CurrentAssets(reopened, resources.path('mod'), resources.path('_tmp/cloud-assets'),
                                MemoryVault(), lambda expected: (drive, 'test-account'))
        second = resumed.recover(identity)
        archive = second['manifest']['asset']
        assert archive['sha256'] == sha256(new.read_bytes()).hexdigest()
        assert second['pointer'] == first['pointer']
        assert json.loads(drive.bytes[second['pointer']]) == second['manifest']
        assert not entry(reopened, identity)['pending_json']
        assert reopened.get_mod_files(pk).files[0].filename == 'New.zip'
        assert (resumed.deployment_source(identity) / 'New.zip').read_bytes() == new.read_bytes()
    assert first['manifest']['asset']['id'] not in drive.bytes
    assert new.is_file()


def test_anno_deploy_and_undeploy_after_physical_source_removal(worlds):
    from services.deploy import ModDeployer

    resources, _ = worlds
    assets = service(resources, CurrentDrive())
    identity, root, _ = make_mod(resources, 'AnnoCloudHarbour', 'other',
                                 {'data/config.xml': b'<ModOp />'}, app=916440, listed=False)
    install = resources.path('games/Anno1800')
    install.mkdir(parents=True)
    resources.db.update_game_deploy_config(916440, name='Anno 1800', install_path=str(install),
                                           deploy_type='folder_copy')
    assets.publish_managed(identity)
    shutil.rmtree(root)
    assert not root.exists()
    deployer = ModDeployer(library_root=resources.path('mod'), db=resources.db)
    installed = deployer.deploy_mod(identity)
    assert installed['success'], installed
    target = install / 'mods' / 'AnnoCloudHarbour' / 'data' / 'config.xml'
    assert target.read_bytes() == b'<ModOp />'
    # Ownership must remain available even after the entire deploy cache is removed.
    shutil.rmtree(assets.root / 'deploy', ignore_errors=True)
    removed = deployer.undeploy_mod(identity)
    assert removed['success'], removed
    assert not target.exists()


def test_sqlite_commit_failure_keeps_both_remote_generations_until_recovery(worlds, tmp_path):
    resources, _ = worlds
    drive = CurrentDrive()
    assets = service(resources, drive)
    identity, local, _ = make_mod(resources, 'Recovery', 'other', {'readme.txt': b'local'}, app=916440)
    first = assets.publish_managed(identity)
    old_id = first['manifest']['asset']['id']
    replacement = make_zip(tmp_path / 'replacement.zip', b'replacement')
    with resources.db._conn:
        resources.db._conn.execute("""
            CREATE TEMP TRIGGER reject_current_commit BEFORE UPDATE OF current_json ON cloud_current_assets
            BEGIN SELECT RAISE(ABORT, 'test commit failure'); END
        """)
    from sqlite3 import IntegrityError
    with pytest.raises(IntegrityError, match='test commit failure'):
        assets.replace_zip(identity, replacement)
    assert (local / 'readme.txt').read_bytes() == b'local'
    assert replacement.is_file() and old_id in drive.bytes
    assert entry(resources.db, identity)['current_json'] == first
    with resources.db._conn:
        resources.db._conn.execute('DROP TRIGGER reject_current_commit')
    assert assets.recover(identity)['manifest']['asset']['id'] != old_id
    assert old_id not in drive.bytes


def test_migration_reuses_verified_bytes_before_releasing_owned_source(worlds):
    resources, _ = worlds
    drive = CurrentDrive()
    assets = service(resources, drive)
    identity, root, _ = make_mod(resources, 'Managed release', 'other',
                                 {'payload.dat': b'unchanged'}, app=916440)
    (root / '.info').mkdir()
    (root / '.info' / 'metadata.json').write_text(json.dumps({'internal_id': identity}), encoding='utf-8')
    first = assets.publish_managed(identity)
    same = assets.publish_managed(identity)
    assert first == same and drive.asset_uploads == 1
    (root / 'payload.dat').write_bytes(b'changed after publication')
    with pytest.raises(CloudError, match='不一致'):
        assets.release_managed_source(identity)
    assert (root / 'payload.dat').read_bytes() == b'changed after publication'
    (root / 'payload.dat').write_bytes(b'unchanged')
    added = root / 'new.dat'
    added.write_bytes(b'not part of the official copy')
    with pytest.raises(CloudError, match='未入库'):
        assets.release_managed_source(identity)
    assert added.is_file() and (root / 'payload.dat').is_file()
    added.unlink()
    assert assets.release_managed_source(identity) == 1
    assert not (root / 'payload.dat').exists()
    assert (root / '.info' / 'metadata.json').is_file()
    assert (assets.deployment_source(identity) / 'payload.dat').read_bytes() == b'unchanged'


def test_cover_survives_source_removal_and_updates_without_asset_upload(worlds):
    resources, _ = worlds
    drive = CurrentDrive()
    assets = service(resources, drive)
    identity, root, pk = make_mod(resources, 'Cloud cover', 'other', {'payload.dat': b'Mod'}, app=916440)
    cover = root / '.info' / 'cover.png'
    cover.parent.mkdir()
    cover.write_bytes(b'fixture first image')
    with resources.db._conn:
        resources.db._conn.execute('UPDATE mods SET cover_path=? WHERE mod_id=?', (str(cover), pk))
    first = assets.publish_managed(identity)
    shutil.rmtree(root)
    adapter = LibraryAdapter(resources.db)
    asset = adapter.assets(916440)[0]
    assert adapter.cover_file(asset).read_bytes() == b'fixture first image'
    updated = resources.path('data/replacement.png')
    updated.write_bytes(b'fixture new image')
    with resources.db._conn:
        resources.db._conn.execute('UPDATE mods SET cover_path=? WHERE mod_id=?', (str(updated), pk))
    synced = assets.sync_metadata(identity)
    assert synced['manifest']['cover']['id'] != first['manifest']['cover']['id']
    assert synced['manifest']['asset'] == first['manifest']['asset']
    assert drive.asset_uploads == 1


def test_workshop_independent_content_fingerprint(worlds):
    resources, _ = worlds
    drive = CurrentDrive()
    assets = service(resources, drive)
    identity, _, _ = make_mod(resources, '93761', 'steam', {'game.mod': b'revision 1'},
                              app=916440, listed=False)
    first = assets.publish_managed(identity)
    native = resources.path('games/steamapps/workshop/content/916440/93761')
    native.mkdir(parents=True)
    package = native / 'game.mod'
    package.write_bytes(b'revision 1')
    assert not assets.notice_workshop(identity, native)
    assert drive.asset_uploads == 1
    package.write_bytes(b'revision 2')
    assert assets.notice_workshop(identity, native)
    assert entry(resources.db, identity)['status'] == 'UPDATE_PENDING'
    second = assets.sync_workshop(identity, native)
    assert first['manifest']['asset']['id'] != second['manifest']['asset']['id']
    assert package.read_bytes() == b'revision 2'
    assert not assets.notice_workshop(identity, native)
    assert drive.asset_uploads == 2


def test_interrupted_release_resumes_without_republishing(worlds, monkeypatch):
    from services.cloud_backup.google_drive import RetryUpload

    resources, _ = worlds
    drive = CurrentDrive()
    assets = service(resources, drive)
    identity, root, _ = make_mod(resources, 'Resumable release', 'other', {'data.bin': b'keep me'})
    (root / '.info').mkdir()
    (root / '.info/metadata.json').write_text(json.dumps({'internal_id': identity}), encoding='utf8')
    assets.enqueue_import(identity)
    with monkeypatch.context() as patch:
        def interrupted(_identity):
            raise RetryUpload('interrupted after commit')
        patch.setattr(assets, 'release_managed_source', interrupted)
        with pytest.raises(RetryUpload):
            assets.complete_import(identity)
    assert root.joinpath('data.bin').is_file()
    assert entry(resources.db, identity)['release_pending']
    service(resources, drive).sync_backlog()
    assert not root.joinpath('data.bin').exists()
    assert not entry(resources.db, identity)['release_pending']
    assert drive.asset_uploads == 1


def test_metadata_refresh_context_and_deploy_cache_never_rebind_source(worlds):
    from services.mod_refresh import refresh_mod
    from services.path_lifecycle import resolve_managed_folder

    resources, _ = worlds
    assets = service(resources, CurrentDrive())
    identity, root, pk = make_mod(resources, 'Metadata and cache', 'other', {'file.bin': b'expected'})
    assets.publish_managed(identity)
    shutil.rmtree(root)
    before = resources.db.get_mod_backup_row(pk)['last_known_path']
    with resources.bind(), assets.metadata_workspace(identity) as metadata:
        assert resolve_managed_folder(pk, db=resources.db).path == metadata
        assert refresh_mod(pk, metadata, platform='other', db=resources.db).success
    assert resources.db.get_mod_backup_row(pk)['last_known_path'] == before
    assert not root.exists()
    assert resolve_managed_folder(pk, db=resources.db).path is None
    staged = assets.deployment_source(identity)
    (staged / 'file.bin').write_bytes(b'corrupt')
    (staged / 'extra.bin').write_bytes(b'not in manifest')
    assert assets.deployment_source(identity) == staged
    assert (staged / 'file.bin').read_bytes() == b'expected'
    assert not (staged / 'extra.bin').exists()


def test_adopts_matching_remote_current_and_rejects_different_bytes(worlds, tmp_path):
    resources, _ = worlds
    drive = CurrentDrive()
    assets = service(resources, drive)
    identity, _, _ = make_mod(resources, 'Recover known current', 'nexus', {})
    original = make_zip(tmp_path / 'first.zip', b'known')
    changed = make_zip(tmp_path / 'different.zip', b'new')
    initial = assets.replace_zip(identity, original)
    with resources.db._conn:
        resources.db._conn.execute('DELETE FROM cloud_current_assets WHERE internal_id=?', (identity,))
    with pytest.raises(CloudError, match='内容不同'):
        assets.replace_zip(identity, changed)
    recovered = assets.replace_zip(identity, original)
    assert recovered['pointer'] == initial['pointer']
    assert recovered['manifest']['asset']['id'] == initial['manifest']['asset']['id']
    assert drive.asset_uploads == 1


def test_retiring_adopted_archive_preserves_legacy_receipt_reference(worlds, tmp_path):
    from services.cloud_backup.google_drive import hashes
    from services.cloud_backup.repository_v2 import SCHEMA

    resources, _ = worlds
    drive = CurrentDrive()
    assets = service(resources, drive)
    identity, _, _ = make_mod(resources, 'Legacy adoption', 'nexus', {})
    game = 'steam:480'
    original = make_zip(tmp_path / 'prior.zip', b'legacy')
    size, sha, md5 = hashes(original)
    with assets.repository() as remote:
        archives = remote._parent(game, mod_uuid=identity, kind='archive', create=True)
        proof = remote._properties('archive', game, identity, size=size, sha256=sha, md5=md5)
        old = remote._publish(original, 'archive', game, identity, archives, proof, lambda: None, lambda _: None)
        archive = {'id': old, 'sha256': sha, 'size': size, 'md5': md5, 'manifest': {}}
        receipts = remote._parent(game, mod_uuid=identity, kind='receipt', create=True)
        receipt = remote._commit_json('receipt', game, identity, receipts, {
            'schema': SCHEMA, 'kind': 'receipt', 'account': remote.account,
            'game_key': game, 'mod_uuid': identity, 'archive': archive,
        })
        current = {'schema': SCHEMA, 'kind': 'current', 'account': remote.account, 'game_key': game,
                   'mod_uuid': identity, 'metadata': {}, 'cover': None,
                   'asset': dict(archive, storage='legacy', name=original.name, format='original-zip')}
        remote.put_current(game, identity, current, previous=None)
        assert remote.delete_version_if_unreferenced(game, identity, receipt)['code'] == 'CURRENT_ASSET_REFERENCED'

    assets.replace_zip(identity, original)
    next_zip = make_zip(tmp_path / 'next.zip', b'new')
    updated = assets.replace_zip(identity, next_zip)
    assert updated['manifest']['asset']['id'] != old
    assert old in drive.bytes and receipt in drive.bytes
    assert entry(resources.db, identity)['cleanup_json'][old]['referenced']


def test_deleted_source_deploys_from_cloud_without_info_or_temp_residue(worlds, tmp_path):
    import tempfile
    from pathlib import Path
    from zipfile import ZipFile

    from services.cloud_backup.archive_v2 import FORMAT, PAYLOAD_PREFIX, ZIP_MANIFEST
    from services.cloud_backup.assets import json_bytes, stable_key
    from services.cloud_backup.google_drive import hashes
    from services.deploy import ModDeployer

    resources, _ = worlds
    drive = CurrentDrive()
    original_download = drive.download
    drive.downloads = 0

    def counting_download(file_id, path, props, progress):
        if file_id in drive.archive_ids:
            drive.downloads += 1
        return original_download(file_id, path, props, progress)

    drive.download = counting_download
    drive.archive_ids = set()
    assets = service(resources, drive)
    title = 'CloudHarbour'
    identity, root, pk = make_mod(
        resources, title, 'other', {'data/unit.dat': b'local'}, app=916440, listed=False,
    )
    install = resources.path('games/Anno1800')
    install.mkdir(parents=True)
    resources.db.update_game_deploy_config(
        916440, name='Anno 1800', install_path=str(install), deploy_type='folder_copy',
    )
    assets.publish_managed(identity)
    game = b'UNIT-FROM-CLOUD'
    hidden = b'{"secret":"do-not-deploy"}'
    members = [
        {'path': 'data/unit.dat', 'size': len(game), 'sha256': sha256(game).hexdigest()},
        {'path': '.info/metadata.json', 'size': len(hidden), 'sha256': sha256(hidden).hexdigest()},
    ]
    archive_path = tmp_path / 'cloud.zip'
    with ZipFile(archive_path, 'w') as archive:
        archive.writestr(PAYLOAD_PREFIX + 'data/unit.dat', game)
        archive.writestr(PAYLOAD_PREFIX + '.info/metadata.json', hidden)
        archive.writestr(ZIP_MANIFEST, json_bytes(members))
    size, digest, digest_md5 = hashes(archive_path)
    current = entry(resources.db, identity)['current_json']
    asset = current['manifest']['asset']
    file_id = asset['id']
    asset.update(size=size, sha256=digest, md5=digest_md5)
    sealed = asset['archive_manifest']
    sealed.update(
        members=members, member_count=len(members), archive_bytes=size,
        archive_sha256=digest, layout='bundle', archive_format_version=FORMAT,
    )
    with resources.db._conn:
        resources.db._conn.execute(
            'UPDATE cloud_current_assets SET current_json=? WHERE internal_id=?',
            (json.dumps(current, ensure_ascii=False), identity),
        )
    drive.bytes[file_id] = archive_path.read_bytes()
    props = dict(drive.rows[file_id]['appProperties'])
    props.update(sha256=digest, md5=digest_md5, size=str(size), asset=stable_key(
        props['scope'], 'test-account', 'archive', current['manifest']['game_key'], identity, digest,
    ))
    drive.rows[file_id].update(size=str(size), sha256Checksum=digest, md5Checksum=digest_md5, appProperties=props)
    drive.archive_ids.add(file_id)
    shutil.rmtree(root)
    assert not root.exists()
    phases = []
    deployer = ModDeployer(library_root=resources.path('mod'), db=resources.db)
    deployer.progress = phases.append
    second, second_root, _ = make_mod(
        resources, 'CloudHarbourTwo', 'other', {'data/unit.dat': b'other'}, app=916440, listed=False,
    )
    assets.publish_managed(second)
    drive.archive_ids.add(entry(resources.db, second)['current_json']['manifest']['asset']['id'])
    shutil.rmtree(second_root)
    installed = deployer.deploy_mods([identity, second])
    assert [item['success'] for item in installed] == [True, True], installed
    deployed = install / 'mods' / title / 'data' / 'unit.dat'
    assert deployed.read_bytes() == game
    assert not (install / 'mods' / title / '.info').exists()
    assert (install / 'mods' / 'CloudHarbourTwo' / 'data' / 'unit.dat').read_bytes() == b'other'
    assert list(Path(tempfile.gettempdir()).glob(f'smm_deploy_{pk}_*')) == []
    assert drive.downloads == 2
    assert '正在从云端下载归档...' in phases
    assert '正在解压并校验...' in phases
    assert '正在写入游戏目录...' in phases
    assert '已清理临时文件并完成部署' in phases
    for uid in (identity, second):
        folder = Path(resources.db.db_path).parent / 'asset-deployment' / uid
        if folder.exists():
            shutil.rmtree(folder)
    removed = deployer.undeploy_mod(identity)
    assert removed['success'], removed
    assert not deployed.exists()
    assert drive.downloads == 2
    removed_second = deployer.undeploy_mod(second)
    assert removed_second['success'], removed_second
    assert drive.downloads == 2
