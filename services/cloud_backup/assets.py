"""Read the committed Mod library and prepare portable cloud assets."""
from __future__ import annotations

import hashlib
import json
import os
import re
import stat
from dataclasses import dataclass
from pathlib import Path, PureWindowsPath
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit
from zipfile import ZIP_STORED, ZipFile, ZipInfo

from core.mod_platform import ModFilesBundle
from services.asset_manifest import validate_manifest_path
from services.business_resources import checked_resource_path
from services.file_ops import read_info_metadata_dict
from services.importers.archive import is_archive_path
from services.importers.source_files import is_directory_content_unit
from services.local_file_index import SKIP_INDEX_PARTS
from services.mutation_context import assert_mutation_allowed

from .cloud_auth import CloudError
from .google_drive import CHUNK, check_cancel, hashes

FORMAT = 1
DIGEST = re.compile(r'[0-9a-f]{64}')
MOD_FIELDS = (
    'internal_id', 'app_id', 'title', 'display_name', 'description', 'custom_description',
    'user_notes', 'favorite', 'platform', 'source_type', 'external_id', 'workspace_id',
    'source_url', 'mod_version', 'game_version', 'category', 'type_id', 'enabled',
)
ENTRY_METADATA = (
    'description', 'user_description', 'notes', 'user_notes', 'archive_name', 'internal_path',
    'content_unit', 'content_hash', 'version', 'file_id', 'nexus_file_id', 'category',
    'category_name', 'release_tag', 'asset_name', 'role',
)
SIDECAR_FIELDS = (
    'internal_id', 'display_name', 'description', 'source_type', 'url', 'workspace_id',
    'published_file_id', 'category', 'dependencies', 'file_roles', 'game_version',
)
SKIP_DIRS = {name.casefold() for name in SKIP_INDEX_PARTS} | {'.git', '__pycache__', 'node_modules', '_tmp'}
KINDS = {'blob', 'metadata', 'database'}


def json_bytes(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(',', ':')).encode('utf-8')


def stable_key(*parts):
    return hashlib.sha256(json_bytes(parts)).hexdigest()


def relative_path(value):
    path = validate_manifest_path(value)
    for part in path.split('/'):
        if (PureWindowsPath(part).is_reserved() or part.endswith(('.', ' '))
                or re.search(r'[<>:"|?*\x00-\x1f]', part)):
            raise CloudError('备份路径含有 Windows 保留名称或字符。')
    return path


def excluded_payload(path):
    return any(part.casefold() in SKIP_DIRS for part in relative_path(path).split('/'))


def public_url(value):
    """Keep page identity. Strip signed queries, embedded userinfo and fragments."""
    try:
        url = urlsplit(str(value or ''))
        if url.scheme not in ('http', 'https') or not url.hostname or url.username or url.password:
            return ''
        host = url.hostname.lower()
        query = {}
        if host in ('steamcommunity.com', 'www.steamcommunity.com'):
            query = {k: v for k, v in parse_qsl(url.query) if k == 'id' and v.isascii() and v.isdigit()}
        return urlunsplit((url.scheme, url.netloc, url.path, urlencode(query), ''))
    except ValueError:
        return ''


def portable_entry(entry, managed):
    row = entry.to_dict()
    row['metadata'] = {key: row['metadata'][key] for key in ENTRY_METADATA if key in row['metadata']}
    for key in ('path', 'filename'):
        value = row[key]
        if not value:
            continue
        path = Path(value)
        if path.is_absolute():
            if managed is None or not path.is_relative_to(managed):
                row[key] = path.name
                continue
            value = path.relative_to(managed).as_posix()
        row[key] = relative_path(value)
    return row


def portable_sidecar(managed):
    if managed is None:
        return {}
    for part in ('.info', 'info'):
        for name in ('metadata.json', 'mod.json'):
            try:
                checked_resource_path(managed, managed / part / name)
            except (OSError, PermissionError, ValueError):
                return {}
    sidecar = read_info_metadata_dict(managed) or {}
    portable = {key: sidecar[key] for key in SIDECAR_FIELDS if key in sidecar}
    if 'url' in portable:
        portable['url'] = public_url(portable['url'])
    return portable


@dataclass(frozen=True)
class Asset:
    kind: str
    path: str
    name: str
    size: int
    sha: str
    md5: str
    owner: str = ''
    app_id: int = 0
    game: str = ''
    title: str = ''
    source: str = ''
    fingerprint: str = ''
    staged: bool = False
    dependencies: tuple[str, ...] = ()
    complete: bool = False

    @property
    def key(self):
        return stable_key(self.kind, self.sha)

    def properties(self, namespace):
        return {
            'scope': 'smm:' + namespace, 'version': str(FORMAT), 'type': self.kind,
            'asset': self.key, 'size': str(self.size), 'sha256': self.sha,
            'owner': self.owner, 'game': str(self.app_id), 'source': self.source,
            'gameName': self.game.encode('utf-8')[:110].decode('utf-8', errors='ignore'),
            'revision': self.fingerprint, 'complete': '1' if self.complete else '0',
        }

    @classmethod
    def from_file(cls, kind, path, **fields):
        cancelled = fields.pop('cancelled', lambda: False)
        size, sha, md5 = hashes(path, cancelled)
        return cls(kind, str(path), fields.pop('name', Path(path).name), size, sha, md5, **fields)


@dataclass
class LocalMod:
    row: dict
    game: str
    managed: Path | None
    bundle: ModFilesBundle
    archives: dict
    missing: list
    loose: bool
    fingerprint: str

    @property
    def id(self):
        return self.row['internal_id']

    def view(self):
        return {
            'id': self.id, 'name': self.row['display_name'] or self.row['title'] or self.id,
            'game': self.game, 'app_id': self.row['app_id'], 'source': self.row['platform'],
            'count': len(self.archives) + len(self.missing) + int(self.loose),
            'bytes': sum(info[1] for info in self.archives.values()),
            'missing': len(self.missing), 'directory': self.loose,
            'files': [{'id': key, 'name': rel, 'size': length} for key, (rel, length) in self.archives.items()]
                     + [{'id': key, 'name': rel, 'missing': True} for key, rel in self.missing],
            'fingerprint': self.fingerprint,
        }


def _plain_files(root, cancelled):
    for folder, names, files in os.walk(root, followlinks=False):
        check_cancel(cancelled)
        names[:] = sorted(name for name in names if name.casefold() not in SKIP_DIRS)
        for name in tuple(names):
            checked_resource_path(root, Path(folder) / name)
        for name in sorted(files):
            source = Path(folder) / name
            parts = source.relative_to(root).parts
            if any(part.casefold() in SKIP_DIRS for part in parts):
                continue
            checked_resource_path(root, source)
            if not stat.S_ISREG(source.stat().st_mode):
                raise CloudError('备份范围包含非普通文件。')
            yield source


def inventory(db, library, *, app_id=None, selected=None, cancelled=lambda: False, for_archive=False):
    """One DAL read plus filesystem observations. Hashes are computed on demand."""
    from services.deploy_identity import is_frozen_internal_uuid

    check_path = checked_resource_path
    io_path = Path
    if for_archive:
        # The v2 builder walks and verifies the full tree. Admission here only
        # resolves declared package identities, including extended Windows paths.
        from .archive_v2 import _guard, _native

        check_path = _guard

        def io_path(path):
            return Path(_native(path, force=True))

    clauses = ["m.internal_id != ''"]
    args = []
    if app_id is not None:
        clauses.append('m.app_id = ?')
        args.append(app_id)
    if selected is not None:
        selected = tuple(selected)
        if not selected:
            return []
        clauses.append('m.internal_id IN (SELECT value FROM json_each(?))')
        args.append(json.dumps(selected))
    with db._lock:
        rows = [dict(row) for row in db._conn.execute(
            'SELECT ' + ','.join('m.' + key for key in MOD_FIELDS)
            + ', m.mod_files,m.last_known_path,g.name AS game_name FROM mods m '
              'LEFT JOIN games g ON g.app_id=m.app_id WHERE ' + ' AND '.join(clauses)
            + ' ORDER BY m.mod_id', args)]
    result = []
    for row in rows:
        check_cancel(cancelled)
        if not is_frozen_internal_uuid(row['internal_id']):
            continue
        game = row.pop('game_name') or (str(row['app_id']) if row['app_id'] else '未关联游戏')
        bundle = ModFilesBundle.from_json(row.pop('mod_files'))
        path = row.pop('last_known_path')
        managed = None
        if path:
            raw = Path(path)
            anchor = raw if for_archive else raw.resolve()
            if raw.is_absolute() and anchor.is_relative_to(library) and anchor != library:
                try:
                    candidate = check_path(library, raw)
                    if io_path(candidate).is_dir():
                        managed = candidate
                except (OSError, PermissionError):
                    pass
        archives, missing, stamps = {}, [], []
        recorded_archive = False
        loose_entry = any(is_directory_content_unit(entry) for entry in bundle.files)
        for entry in bundle.files:
            raw = entry.path or entry.filename
            archive_name = entry.metadata.get('archive_name') or raw
            if not (is_archive_path(raw) or is_archive_path(archive_name)):
                continue
            recorded_archive = True
            portable = portable_entry(entry, managed)
            rel = portable['path'] or portable['filename']
            file = None
            if managed and rel and not excluded_payload(rel):
                for candidate in dict.fromkeys((rel, archive_name, Path(rel).name)):
                    try:
                        item = check_path(managed, managed / relative_path(candidate))
                        if io_path(item).is_file():
                            file = item
                            break
                    except (OSError, ValueError, CloudError):
                        continue
            if file:
                info = io_path(file).stat()
                relative = file.relative_to(managed).as_posix()
                archives[entry.id] = (relative, info.st_size)
                stamps.append((entry.id, relative, info.st_size, info.st_mtime_ns))
            else:
                missing.append((entry.id, rel))
        if managed and not recorded_archive:
            for item in sorted(io_path(managed).iterdir()):
                if not is_archive_path(item.name) or item.name.startswith('.'):
                    continue
                try:
                    file = check_path(managed, managed / item.name)
                    if not io_path(file).is_file():
                        continue
                    info = io_path(file).stat()
                    key = stable_key('legacy-file', item.name)
                    archives[key] = (item.name, info.st_size)
                    stamps.append((key, item.name, info.st_size, info.st_mtime_ns))
                except OSError:
                    continue
        # Packages own their extracted content. Explicit directory content units can coexist.
        loose = bool(not for_archive and managed and (loose_entry or not archives and not recorded_archive)
                     and next(_plain_files(managed, cancelled), None))
        # A deep directory cannot be verified using just its root mtime.
        if loose:
            stamps += [(item.relative_to(managed).as_posix(), info.st_size, info.st_mtime_ns)
                       for item in _plain_files(managed, cancelled) if (info := item.stat())]
        fingerprint = stable_key(stamps, missing)
        result.append(LocalMod(row, game, managed, bundle, archives, missing, loose, fingerprint))
    return result


def _pack_directory(mod, target, cancelled):
    members = []
    excluded = {rel.casefold() for rel, _ in mod.archives.values()}
    with ZipFile(target, 'x', compression=ZIP_STORED, allowZip64=True) as archive:
        for item in _plain_files(mod.managed, cancelled):
            rel = relative_path(item.relative_to(mod.managed).as_posix())
            if rel.casefold() in excluded:
                continue
            digest = hashlib.sha256()
            before = item.stat()
            member = ZipInfo(rel, date_time=(1980, 1, 1, 0, 0, 0))
            member.create_system = 3
            member.external_attr = (stat.S_IFREG | 0o644) << 16
            with item.open('rb') as source, archive.open(member, 'w', force_zip64=True) as stream:
                while block := source.read(CHUNK):
                    check_cancel(cancelled)
                    stream.write(block)
                    digest.update(block)
            after = item.stat()
            if (after.st_size, after.st_mtime_ns) != (before.st_size, before.st_mtime_ns):
                raise CloudError('打包期间散装资产已变化。')
            members.append({'path': rel, 'size': before.st_size, 'sha256': digest.hexdigest()})
    if not members:
        raise CloudError('无可备份的散装资源。')
    return members


def prepare_mod(mod, work, db, *, metadata=True, type_name='', remote_keys=None, cancelled=lambda: False):
    assert_mutation_allowed(work)
    view = mod.view()
    fields = {
        'owner': mod.id, 'app_id': mod.row['app_id'], 'game': mod.game,
        'title': view['name'], 'source': mod.row['platform'],
    }
    objects, mapping = [], []
    for key, (rel, _) in mod.archives.items():
        path = checked_resource_path(mod.managed, mod.managed / rel)
        asset = Asset.from_file('blob', path, cancelled=cancelled, **fields)
        objects.append(asset)
        mapping.append({'id': key, 'path': rel, 'kind': 'original', 'sha256': asset.sha, 'size': asset.size})
    if mod.loose:
        path = work / 'directory.zip'
        members = _pack_directory(mod, path, cancelled)
        asset = Asset.from_file('blob', path, name='散装资源.zip', staged=True, cancelled=cancelled, **fields)
        objects.append(asset)
        mapping.append({'id': stable_key('directory', mod.id), 'kind': 'directory',
                        'sha256': asset.sha, 'size': asset.size, 'members': members})
    row = {key: mod.row[key] for key in MOD_FIELDS} if metadata else {
        key: mod.row[key] for key in ('internal_id', 'app_id', 'title', 'platform', 'source_type', 'external_id',
                                     'workspace_id', 'source_url')}
    row['source_url'] = public_url(row.get('source_url'))
    sidecar = portable_sidecar(mod.managed) if metadata else {}
    entries = [portable_entry(entry, mod.managed) for entry in mod.bundle.files]
    if not metadata:
        for entry in entries:
            entry['metadata'] = {key: val for key, val in entry['metadata'].items()
                                 if key in ('archive_name', 'internal_path', 'content_unit')}
    tags, collections = [], []
    if metadata:
        with db._lock:
            pk = db.find_mod_by_internal_id(mod.id)
            tags = [[tag.tag_type, tag.tag_value] for tag in db.get_mod_tags(pk)] if pk else []
            collections = [item.name for item in db.list_collections(row['app_id'])
                           if str(pk) in db.list_collection_member_ids(item.collection_id)]
    missing = list(mod.missing)
    if remote_keys is not None:
        missing.extend((item['id'], item.get('path', '散装目录')) for item, asset in zip(mapping, objects)
                       if asset.key not in remote_keys)
        mapping = [item for item, asset in zip(mapping, objects) if asset.key in remote_keys]
        objects = []
    revision = mod.fingerprint
    value = {'format': FORMAT, 'mod': row, 'game': mod.game, 'files': entries, 'objects': mapping,
             'missing': missing, 'sidecar': sidecar, 'tags': tags, 'collections': collections,
             'fingerprint': revision, 'type_name': type_name if metadata else ''}
    path = work / 'mod.json'
    path.write_bytes(json_bytes(value))
    objects.append(Asset.from_file('metadata', path, name=view['name'][:120] + '.json',
                                   fingerprint=revision, staged=True, cancelled=cancelled,
                                   dependencies=tuple(dict.fromkeys(asset.key for asset in objects)),
                                   complete=bool(mapping) and not missing, **fields))
    return objects

