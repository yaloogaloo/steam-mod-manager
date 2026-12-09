"""Pack and recover SMM assets without invoking deploy or replacing the live DB."""
from __future__ import annotations

from contextlib import closing
import hashlib
import json
import os
from pathlib import Path
import shutil
import sqlite3
from uuid import uuid4
from zipfile import ZIP_STORED, ZipFile

from core.db_manager import _utc_now
from core.mod_platform import ModFilesBundle, SUPPORTED_PLATFORMS
from core.models import ModMetadata
from core.other_game_group import is_custom_app_id, normalize_custom_game_name
from services.business_resources import checked_resource_path
from services.deploy_identity import is_frozen_internal_uuid
from services.file_ops import ModFileManager, persist_unified_metadata_dict
from services.mutation_context import assert_mutation_allowed

from .assets import (Asset, DIGEST, FORMAT, MOD_FIELDS, SIDECAR_FIELDS, excluded_payload,
                     json_bytes, portable_entry, portable_sidecar, public_url, relative_path, stable_key)
from .cloud_auth import CloudError, RestoreConflict
from .google_drive import CHUNK, check_cancel, hashes

TABLES = {'games', 'mods', 'mod_tags', 'mod_relations', 'mod_relationships',
          'game_categories', 'deployment_records', 'deployment_record_items',
          'collections', 'collection_mods', 'sqlite_sequence', 'schema_flags',
          'cloud_current_assets'}
RESET_MOD = {
    'deploy_status': 'not_deployed', 'deploy_time': '', 'deploy_path': '', 'deploy_error': '',
    'custom_deploy_path': '', 'installed_version': '', 'offline_status': 'none',
    'offline_provider': '', 'offline_updated_at': '', 'cover_path': '', 'last_known_path': '',
    'folder_present': 0, 'backup_updated_at': '', 'backup_metadata_json': '',
    'backup_cover_path': '', 'backup_offline_path': '', 'backup_status': '',
    'backup_last_validate_at': '', 'fs_observed_at': '', 'fs_root_mtime': None,
    'local_size_bytes': None, 'local_size_status': 'unknown', 'local_size_observed_at': '',
    'local_size_root_mtime': None, 'user_override_fields': '{}',
}
DB_NAME = 'mod_manager.db'
TYPES_NAME = 'mod_types.json'
SIDECARS_NAME = 'mod-sidecars.jsonl'


def initialize_workspace(value):
    from core.db_manager import DatabaseManager
    from services.business_resources import checked_sandbox_root
    from services.mutation_context import activate_test_context, reset_mutation_context

    workspace = Path(__file__).resolve().parents[2] / '_tmp'
    root = checked_sandbox_root(Path(value).absolute())
    if not root.is_relative_to(workspace):
        raise PermissionError('云端恢复工作区必须在 SMM 的 _tmp 下。')
    marker = root / 'smm-cloud-recovery'
    database = root / 'data' / DB_NAME
    if marker.is_file() and database.is_file():
        checked_resource_path(root, marker)
        checked_resource_path(root, database)
        return root
    if root.exists():
        raise FileExistsError('请选择新的云端恢复目录，现有目录不会被覆盖。')
    token = activate_test_context([root])
    try:
        assert_mutation_allowed(database, marker)
        with closing(DatabaseManager(database)):
            marker.write_text('SMM cloud recovery workspace v1\n', encoding='utf-8')
    finally:
        reset_mutation_context(token)
    return root


def _connect_ro(path):
    return sqlite3.connect(Path(path).absolute().as_uri() + '?mode=ro', uri=True)


def _table_columns(db, table):
    return {row[1] for row in db.execute(f'PRAGMA table_info("{table}")')}


def _copy_stream(source, output, expected_size, digest, cancelled):
    data_hash = hashlib.sha256()
    written = 0
    while block := source.read(CHUNK):
        check_cancel(cancelled)
        written += len(block)
        if written > expected_size:
            raise CloudError('恢复成员超过登记大小。')
        output.write(block)
        data_hash.update(block)
    if written != expected_size or data_hash.hexdigest() != digest:
        raise CloudError('恢复成员大小或 SHA-256 核验失败。')


def snapshot(resources, work, cancelled=lambda: False):
    assert_mutation_allowed(work)
    source = Path(resources.db.db_path)
    target = work / DB_NAME
    with closing(_connect_ro(source)) as original, closing(sqlite3.connect(target)) as copy:
        original.backup(copy, pages=256, sleep=0.05, progress=lambda *_: check_cancel(cancelled))
        copy.execute('PRAGMA secure_delete=ON')
        tables = {row[0] for row in copy.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        if not tables.issubset(TABLES | {'identity_audit_log', 'cloud_current_transfer'}):
            raise CloudError('当前数据库包含未审核的表，停止生成云端快照。')
        if 'identity_audit_log' in tables:
            copy.execute('DELETE FROM identity_audit_log')
        if 'cloud_current_transfer' in tables:
            copy.execute('DROP TABLE cloud_current_transfer')
        if 'cloud_current_assets' in tables:
            copy.execute('DROP TRIGGER IF EXISTS cloud_current_metadata_observed')
            copy.execute('DELETE FROM cloud_current_assets WHERE current_json IS NULL')
            copy.execute("""
                UPDATE cloud_current_assets SET pending_json=NULL,cleanup_json=NULL,
                    metadata_pending=0,metadata_revision=0,workshop_json=NULL,
                    release_pending=0,status='CLOUD_SYNCED',error=''
            """)
        sidecars = work / SIDECARS_NAME
        _snapshot_sidecars(copy, resources.path('mod'), sidecars, cancelled)
        for key in RESET_MOD:
            if key in _table_columns(copy, 'mods'):
                copy.execute(f'UPDATE mods SET "{key}"=?', (RESET_MOD[key],))
        copy.execute("UPDATE games SET install_path='', mod_path='', workshop_path='', header_url=''")
        copy.execute("UPDATE collections SET cover_path=''")
        rows = copy.execute('SELECT mod_id,source_url,mod_files FROM mods')
        while batch := rows.fetchmany(200):
            check_cancel(cancelled)
            for pk, url, files in batch:
                bundle = ModFilesBundle.from_json(files)
                portable = [portable_entry(entry, None) for entry in bundle.files]
                copy.execute("UPDATE mods SET source_url=?,preview_url='',mod_files=? WHERE mod_id=?",
                             (public_url(url), json_bytes({'files': portable}).decode(), pk))
        copy.commit()
        copy.execute('VACUUM')
        if copy.execute('PRAGMA quick_check').fetchone()[0] != 'ok':
            raise CloudError('SQLite 快照完整性校验失败。')
        schema = sorted(_table_columns(copy, 'mods'))
    sources = {DB_NAME: target}
    if sidecars.stat().st_size:
        sources[SIDECARS_NAME] = sidecars
    types = resources.path('data/' + TYPES_NAME)
    if types.is_file():
        # Re-serialize the catalog through its own schema, without copying unrelated JSON keys.
        from services.mod_type_catalog import ModTypeCatalog
        catalog = ModTypeCatalog(types)
        catalog.reload(read_only=True)
        if not catalog.is_valid():
            raise CloudError('Mod 类型目录无法通过校验。')
        sanitized = work / TYPES_NAME
        catalog.path = sanitized
        catalog.persist()
        sources[TYPES_NAME] = sanitized
    members = {}
    archive_path = work / 'smm-database.zip'
    with ZipFile(archive_path, 'x', compression=ZIP_STORED, allowZip64=True) as archive:
        for name, path in sources.items():
            size, digest, _ = hashes(path, cancelled)
            members[name] = {'size': size, 'sha256': digest}
            with path.open('rb') as stream, archive.open(name, 'w', force_zip64=True) as out:
                _copy_stream(stream, out, size, digest, cancelled)
        archive.writestr('manifest.json', json_bytes({
            'format': FORMAT, 'product': 'SMM', 'kind': 'database', 'schema': schema,
            'members': members, 'restore': 'isolated-only',
        }))
    return Asset.from_file('database', archive_path, staged=True, cancelled=cancelled)


def _snapshot_sidecars(db, library, target, cancelled):
    with target.open('xb') as output:
        for uid, raw_path in db.execute("SELECT internal_id,last_known_path FROM mods WHERE last_known_path!=''"):
            check_cancel(cancelled)
            if not is_frozen_internal_uuid(uid):
                continue
            try:
                managed = checked_resource_path(library, Path(raw_path))
            except (PermissionError, ValueError, OSError):
                continue
            if managed == library or not managed.is_dir():
                continue
            sidecar = portable_sidecar(managed)
            if sidecar.get('internal_id') != uid:
                continue
            output.write(json_bytes(sidecar) + b'\n')


def _read_json(archive, member, limit=4 * 1024 * 1024):
    if archive.getinfo(member).file_size > limit:
        raise CloudError('备份元数据超过可处理大小。')
    return json.loads(archive.read(member))


def restore_snapshot(zip_path, destination, live_db, cancelled=lambda: False):
    """Preflight and export an isolated database. The active DB is only read."""
    assert_mutation_allowed(destination)
    if destination.exists():
        raise CloudError('隔离恢复目录已存在。')
    staging = destination.with_name('.restore-' + uuid4().hex)
    assert_mutation_allowed(staging)
    staging.mkdir(parents=True)
    data_directory = staging / 'data'
    data_directory.mkdir()
    try:
        with ZipFile(zip_path) as archive:
            manifest = _read_json(archive, 'manifest.json')
            if (manifest.get('format') != FORMAT or manifest.get('product') != 'SMM'
                    or manifest.get('kind') != 'database' or manifest.get('restore') != 'isolated-only'):
                raise CloudError('无法识别数据库快照版本。')
            members = manifest['members']
            if (DB_NAME not in members or set(members) - {DB_NAME, TYPES_NAME, SIDECARS_NAME}
                    or sorted(archive.namelist()) != sorted([*members, 'manifest.json'])):
                raise CloudError('数据库快照文件清单不符合合同。')
            for name, proof in members.items():
                with archive.open(name) as source, (data_directory / name).open('xb') as output:
                    _copy_stream(source, output, int(proof['size']), proof['sha256'], cancelled)
        with live_db._lock:
            expected = _table_columns(live_db._conn, 'mods')
        with closing(_connect_ro(data_directory / DB_NAME)) as restored:
            restored.execute('PRAGMA trusted_schema=OFF')
            actual = _table_columns(restored, 'mods')
            if actual != expected or sorted(actual) != manifest['schema']:
                raise CloudError('数据库结构与当前版本不兼容。')
            if restored.execute('PRAGMA integrity_check').fetchone()[0] != 'ok':
                raise CloudError('恢复副本未通过 SQLite 完整性校验。')
            if restored.execute("SELECT 1 FROM mods WHERE deploy_status='deployed' LIMIT 1").fetchone():
                raise CloudError('快照包含需人工处理的部署状态。')
        check_cancel(cancelled)
        (staging / 'smm-cloud-recovery').write_text('SMM cloud recovery workspace v1\n', encoding='utf-8')
        staging.rename(destination)
    finally:
        if staging.exists():
            shutil.rmtree(staging)
    return destination


def read_mod_manifest(path, props):
    if path.stat().st_size > 32 * 1024 * 1024:
        raise CloudError('Mod 恢复清单超过可处理大小。')
    value = json.loads(path.read_bytes())
    mod = value['mod']
    if (value.get('format') != FORMAT or not is_frozen_internal_uuid(mod.get('internal_id'))
            or mod['internal_id'] != props.get('owner') or str(mod['app_id']) != props.get('game')
            or mod.get('platform') != props.get('source') or value.get('fingerprint') != props.get('revision')
            or mod['platform'] not in SUPPORTED_PLATFORMS or type(mod['app_id']) is not int
            or not isinstance(value['files'], list) or not isinstance(value['objects'], list)):
        raise CloudError('Mod 恢复清单的来源、游戏或资产身份无效。')
    identities = set()
    paths = {}
    for item in value['objects']:
        if (not DIGEST.fullmatch(item['sha256']) or type(item['size']) is not int or item['size'] <= 0
                or item['id'] in identities or item['kind'] not in ('original', 'directory')):
            raise CloudError('Mod 恢复映射无效或重复。')
        identities.add(item['id'])
        members = [item] if item['kind'] == 'original' else item['members']
        for member in members:
            name = relative_path(member['path'])
            proof = (item['kind'], member['size'], member['sha256'])
            previous = paths.get(name.casefold())
            if excluded_payload(name) or (previous and (item['kind'] != 'original' or previous != proof)):
                raise CloudError('恢复映射包含重复或保留路径。')
            paths[name.casefold()] = proof
    return value


def materialize_mod(manifest, repository, work, cancelled, progress=lambda _: None):
    """Download referenced blobs once and build a verified staging tree."""
    payload = work / 'payload'
    payload.mkdir()
    fetched = {}
    total = 0
    for index, item in enumerate(manifest['objects']):
        key = stable_key('blob', item['sha256'])
        source = fetched.get(key)
        if source is None:
            row = repository.objects.get(key)
            if not row:
                raise CloudError('一个所需的云端资源文件缺失。')
            source = work / f'blob-{index}'
            props = repository.fetch(row['id'], source, lambda n: progress(total + n))
            if (props['sha256'], int(props['size'])) != (item['sha256'], item['size']):
                raise CloudError('云端资源与 Mod 清单不一致。')
            fetched[key] = source
            total += item['size']
        if item['kind'] == 'original':
            target = payload / relative_path(item['path'])
            if target.exists():
                continue
            target.parent.mkdir(parents=True, exist_ok=True)
            with source.open('rb') as stream, target.open('xb') as output:
                _copy_stream(stream, output, item['size'], item['sha256'], cancelled)
        else:
            with ZipFile(source) as archive:
                if sorted(archive.namelist()) != sorted(member['path'] for member in item['members']):
                    raise CloudError('散装资源 ZIP 与成员清单不符。')
                for member in item['members']:
                    target = payload / relative_path(member['path'])
                    target.parent.mkdir(parents=True, exist_ok=True)
                    with archive.open(member['path']) as stream, target.open('xb') as output:
                        _copy_stream(stream, output, member['size'], member['sha256'], cancelled)
    return payload


def _install_io_path(path, *, suffix_length=0):
    """Convert a validated path at the filesystem boundary, keeping stored paths canonical."""
    value = os.fspath(path)
    if os.name != 'nt' or len(value) + suffix_length < 248 or value.startswith(('\\\\?\\', '\\\\.\\')):
        return path
    if value.startswith('\\\\'):
        return Path('\\\\?\\UNC\\' + value[2:])
    return Path('\\\\?\\' + value)


def _install_file(source, target, cancelled):
    # The sibling staging suffix can exceed MAX_PATH even when the final name fits.
    temporary = _install_io_path(target.with_name('.smm-cloud-' + uuid4().hex))
    created = False
    try:
        with _install_io_path(source).open('rb') as inp, temporary.open('xb') as out:
            created = True
            while block := inp.read(CHUNK):
                check_cancel(cancelled)
                out.write(block)
        check_cancel(cancelled)
        if os.name == 'nt':
            temporary.rename(_install_io_path(target))
        else:
            os.link(temporary, target)
    finally:
        if created:
            temporary.unlink(missing_ok=True)


def restore_mod(resources, manifest, payload, cancelled=lambda: False):
    """Merge verified resources and portable metadata within the existing library."""
    db = resources.db
    library = resources.path('mod')
    app = manifest['mod']['app_id']
    uid = manifest['mod']['internal_id']
    identity = manifest['mod']
    assert_mutation_allowed(library, db.db_path)
    written = []
    new_folder = False
    target = None
    try:
        with db._lock, db._conn:
            conn = db._conn
            conn.execute('BEGIN IMMEDIATE')
            existing = conn.execute('SELECT * FROM mods WHERE internal_id=?', (uid,)).fetchone()
            game = conn.execute('SELECT name FROM games WHERE app_id=?', (app,)).fetchone()
            if game and is_custom_app_id(app) and normalize_custom_game_name(game['name']) != normalize_custom_game_name(manifest['game']):
                raise RestoreConflict('所属自定义游戏 ID 在当前库内已有不同身份。')
            external = identity.get('external_id', '')
            if external and conn.execute(
                "SELECT 1 FROM mods WHERE app_id=? AND lower(platform)=lower(?) AND external_id=? AND internal_id<>?",
                (app, identity['platform'], external, uid),
            ).fetchone():
                raise RestoreConflict('来源身份已属于另一条本地 Mod 记录。')
            if existing and (existing['app_id'], existing['platform'].lower(), existing['external_id']) != (
                    app, identity['platform'].lower(), external):
                raise RestoreConflict('当前 Mod 的游戏或来源身份与云端版本冲突。')
            existing_path = existing['last_known_path'] if existing else ''
            if existing_path:
                target = checked_resource_path(library, Path(existing_path))
            else:
                meta = ModMetadata(published_file_id=external, app_id=app, title=identity['title'], internal_id=uid,
                                   game_name=game['name'] if game else str(manifest['game']))
                # Reuse the library's naming and collision rules.
                checked_resource_path(library, library / ModFileManager(library).game_folder_name(meta))
                target = ModFileManager(library).allocate_destination(meta)
                target = checked_resource_path(library, target)
            if target == library or resources.game_target(target):
                raise CloudError('恢复目标不能是库根目录或游戏安装目录。')
            assert_mutation_allowed(target)
            if not existing_path or not target.exists():
                target.mkdir(parents=True, exist_ok=False)
                new_folder = True
            sources = [(source, checked_resource_path(target, target / source.relative_to(payload)))
                       for source in payload.rglob('*') if source.is_file()]
            for source, destination in sources:
                if destination.exists() and (not destination.is_file()
                        or hashes(source, cancelled) != hashes(destination, cancelled)):
                    raise RestoreConflict(f'存在同名异内容，无法恢复：{destination.name}')
            for source, destination in sources:
                check_cancel(cancelled)
                if not destination.exists():
                    destination.parent.mkdir(parents=True, exist_ok=True)
                    _install_file(source, destination, cancelled)
                    written.append(destination)
            by_id = {item['id']: item for item in manifest['objects'] if item['kind'] == 'original'}
            entries = ModFilesBundle.from_dict({'files': manifest['files']})
            for entry in entries.files:
                original = by_id.get(entry.id)
                if original:
                    entry.path = original['path']
            if existing:
                pk = existing['mod_id']
                current = ModFilesBundle.from_json(existing['mod_files'])
                for entry in entries.files:
                    known = current.find(entry.id)
                    if known:
                        if entry.id in by_id and known.path:
                            known_path = Path(known.path)
                            if known_path.is_absolute() and known_path.is_relative_to(target):
                                known_path = known_path.relative_to(target)
                            if known_path.as_posix().casefold() != entry.path.casefold():
                                raise RestoreConflict('现有文件记录与云端文件映射冲突。')
                        continue
                    current.files.append(entry)
                conn.execute('UPDATE mods SET last_known_path=?, folder_present=1, mod_files=? WHERE internal_id=?',
                             (str(target), current.to_json(), uid))
            else:
                if app and not game:
                    conn.execute('INSERT INTO games (app_id,name,updated_at) VALUES (?,?,?)',
                                 (app, manifest['game'], _utc_now()))
                fields = {name: identity[name] for name in MOD_FIELDS if name in identity}
                fields.update(source_url=public_url(identity.get('source_url')),
                              last_known_path=str(target), folder_present=1, mod_files=entries.to_json(),
                              updated_at=_utc_now())
                fields['type_id'] = _local_type(resources, app, manifest.get('type_name'))
                marks = ','.join('?' for _ in fields)
                pk = conn.execute(f"INSERT INTO mods ({','.join(fields)}) VALUES ({marks})",
                                  tuple(fields.values())).lastrowid
                _restore_associations(conn, app, pk, manifest)
            if not existing or new_folder:
                source_fields = existing if existing is not None else fields
                sidecar = {key: val for key, val in manifest['sidecar'].items() if key in SIDECAR_FIELDS}
                sidecar.update(internal_id=uid, url=public_url(source_fields['source_url']),
                               workspace_id=source_fields['workspace_id'], source_type=source_fields['source_type'],
                               display_name=source_fields.get('display_name', '') if not existing else existing['display_name'])
                # The sidecar directory and filename add another path segment.
                metadata_target = _install_io_path(target, suffix_length=len('/.info/metadata.json'))
                persist_unified_metadata_dict(metadata_target, sidecar, sync_backup=False)
            check_cancel(cancelled)
    except Exception:
        if new_folder:
            shutil.rmtree(target)
        else:
            for path in reversed(written):
                path.unlink(missing_ok=True)
        raise
    from services.content_status_eval import persist_evaluated_content_status
    persist_evaluated_content_status(pk, target, db=db, notify_projection=False)
    return target


def restore_mod_isolated(root, manifest, staged, cancelled):
    from core.db_manager import DatabaseManager
    from services.business_resources import BusinessResources

    assert_mutation_allowed(root)
    if root.exists():
        raise CloudError('隔离恢复目录已存在。')
    root.mkdir(parents=True)
    with closing(DatabaseManager(root / 'data' / DB_NAME)) as db:
        restore_mod(BusinessResources(root, db), manifest, staged, cancelled)
    (root / 'smm-cloud-recovery').write_text('SMM cloud recovery workspace v1\n', encoding='utf-8')
    return root


def _local_type(resources, app, type_name):
    if not type_name:
        return None
    from services.mod_type_catalog import ModTypeCatalog
    catalog = ModTypeCatalog(resources.path('data/' + TYPES_NAME))
    catalog.reload(read_only=True)
    if not catalog.is_valid():
        raise CloudError('本地 Mod 类型目录无效，请先修复类型目录。')
    known = catalog.find_type_by_name(app, type_name)
    if known:
        return known.type_id
    match, changed = catalog.ensure_named_type(app, type_name)
    if changed:
        catalog.persist()
    return match.type_id


def _restore_associations(conn, app, pk, manifest):
    now = _utc_now()
    for kind, value in manifest['tags']:
        conn.execute('INSERT INTO mod_tags (mod_id,tag_type,tag_value,created_at,updated_at) VALUES (?,?,?,?,?)',
                     (pk, kind, value, now, now))
    if not app:
        return
    for name in manifest['collections']:
        row = conn.execute('SELECT collection_id FROM collections WHERE app_id=? AND name=? COLLATE NOCASE',
                           (app, name)).fetchone()
        collection = row[0] if row else conn.execute(
            'INSERT INTO collections (app_id,name,created_at,updated_at) VALUES (?,?,?,?)',
            (app, name, now, now)).lastrowid
        conn.execute('INSERT INTO collection_mods (collection_id,mod_id,created_at) VALUES (?,?,?)',
                     (collection, pk, now))

