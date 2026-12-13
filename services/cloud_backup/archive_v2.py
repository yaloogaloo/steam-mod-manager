"""Immutable, independently verified Stage 2 Mod ZIP64 snapshots."""
from __future__ import annotations

from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timezone
import errno
import hashlib
import json
import os
from pathlib import Path, PurePosixPath
import re
import shutil
import stat
from tempfile import mkdtemp
import unicodedata
import zipfile

from services.importers.archive import is_archive_path
from services.importers.source_files import is_directory_content_unit
from services.mutation_context import assert_mutation_allowed

from .assets import DIGEST, MOD_FIELDS, SKIP_DIRS, json_bytes, portable_entry, portable_sidecar, public_url, relative_path
from .cloud_auth import CloudCancelled, CloudError
from .google_drive import check_cancel


FORMAT = 1
BUFFER = 1024 * 1024
MAX_MEMBERS = 250_000
MAX_CENTRAL_DIRECTORY = 96 * 1024**2
MAX_MANIFEST = 48 * 1024**2
MAX_EXPANDED_BYTES = 128 * 1024**3
DISK_RESERVE = 64 * 1024**2
PAYLOAD_PREFIX = 'payload/'
ZIP_MANIFEST = 'smm-backup/files.json'
# Game payloads stay opaque. Their internal ZIP metadata is not an SMM archive.
OPAQUE_PAYLOAD_SUFFIXES = {'.jar', '.pak', '.zip'}


class ArchiveError(CloudError):
    def __init__(self, code, message):
        self.code = code
        super().__init__(message)


@dataclass(frozen=True)
class SealedArchive:
    path: Path
    manifest_path: Path
    archive_id: str
    game_key: str
    mod_uuid: str
    source_revision: str
    source_bytes: int
    archive_bytes: int
    member_count: int
    archive_sha256: str
    archive_format_version: int
    verified_at: str
    manifest: dict


@dataclass(frozen=True)
class _Source:
    relative: str
    path: Path
    stamp: tuple
    package: bool


def _native(path, *, force=False):
    # Only add the Windows device prefix after lexical containment and component
    # validation. Python/Win32 executables without longPathAware can use it too.
    value = str(path)
    if os.name == 'nt' and (force or len(value) >= 240) and not value.startswith('\\\\?\\'):
        return '\\\\?\\UNC\\' + value[2:] if value.startswith('\\\\') else '\\\\?\\' + value
    return value


def _guard(root, path):
    root, path = Path(root), Path(path)
    if (not root.is_absolute() or '..' in root.parts or '..' in path.parts
            or not path.is_absolute() or not path.is_relative_to(root)):
        raise ArchiveError('ARCHIVE_INVALID', 'Archive path leaves the managed root.')
    for candidate in reversed((path, *path.parents)):
        try:
            info = os.lstat(_native(candidate))
        except FileNotFoundError:
            continue
        if stat.S_ISLNK(info.st_mode) or getattr(info, 'st_file_attributes', 0) & 0x400:
            raise ArchiveError('ARCHIVE_INVALID', 'Archive path contains a symlink, junction or reparse point.')
    return path


def _rel(value):
    if not isinstance(value, str) or not value or len(value) > 4096:
        raise ArchiveError('ARCHIVE_INVALID', 'Invalid archive member path.')
    portable = value.replace('\\', '/')
    if any(part in ('', '.', '..') or part != part.rstrip(' .') for part in portable.split('/')):
        raise ArchiveError('ARCHIVE_INVALID', 'Unsafe archive member path.')
    try:
        return relative_path(portable)
    except (ValueError, CloudError, RuntimeError) as exc:
        raise ArchiveError('ARCHIVE_INVALID', 'Unsafe archive member path.') from exc


def _fold(name):
    return unicodedata.normalize('NFC', name).casefold()


class _Names:
    def __init__(self):
        self.paths = {}
        self.explicit = set()

    def add(self, raw, directory=False):
        name = _rel(raw.rstrip('/\\') if directory else raw)
        parents = tuple(p.as_posix() for p in PurePosixPath(name).parents if p.parts)
        for parent in reversed(parents):
            self._put(parent, True)
        key = self._put(name, directory)
        if key in self.explicit:
            raise ArchiveError('ARCHIVE_INVALID', 'Duplicate or case-colliding archive member.')
        self.explicit.add(key)
        return name

    def _put(self, name, directory):
        key = _fold(name)
        value = (name, directory)
        if self.paths.setdefault(key, value) != value:
            raise ArchiveError('ARCHIVE_INVALID', 'Archive file/directory or case collision.')
        return key


def _stamp(info):
    return info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns


def _stat(path):
    info = os.lstat(_native(path))
    if not stat.S_ISREG(info.st_mode) or getattr(info, 'st_file_attributes', 0) & 0x400:
        raise ArchiveError('ARCHIVE_INVALID', 'Archive sources must be regular files.')
    return info


def _managed_sources(mod, cancelled):
    if mod.managed is None or mod.missing:
        raise ArchiveError('MISSING_RESOURCE', 'One or more registered Mod resources are missing.')
    managed = Path(mod.managed)
    _guard(managed, managed)
    packages = {}
    for relative, size in mod.archives.values():
        relative = _rel(relative)
        if relative in packages and packages[relative] != size:
            raise ArchiveError('SOURCE_CHANGED', 'Archive source size changed during inventory.')
        packages[relative] = size
    names = _Names()
    sources = {}
    path_bytes = 0
    native_root = _native(managed, force=True)
    for folder, directories, files in os.walk(native_root, followlinks=False, onerror=_raise):
        check_cancel(cancelled)
        relative_folder = Path(folder).relative_to(Path(native_root))
        directories[:] = sorted(name for name in directories if name.casefold() not in SKIP_DIRS)
        for name in directories:
            relative = names.add((relative_folder / name).as_posix(), directory=True)
            _guard(managed, managed / relative)
        for name in sorted(files):
            if name.casefold() in SKIP_DIRS or name.casefold() in ('deploy_manifest.json', '.is_missing_content'):
                continue
            relative = names.add((relative_folder / name).as_posix())
            path = managed / relative
            try:
                info = os.lstat(_native(path))
            except OSError:
                continue
            # A broken or special link is not a payload. Skip it instead of
            # failing the whole Mod; regular files are still read by inode.
            if not stat.S_ISREG(info.st_mode) or getattr(info, 'st_file_attributes', 0) & 0x400:
                continue
            path = _guard(managed, path)
            snapshot = _stamp(info)
            if relative in packages and snapshot[2] != packages[relative]:
                raise ArchiveError('SOURCE_CHANGED', 'Archive source changed after inventory.')
            sources[relative] = _Source(relative, path, snapshot, relative in packages)
            path_bytes += len(relative.encode('utf-8'))
            if len(sources) > MAX_MEMBERS or path_bytes > MAX_MANIFEST // 2:
                raise ArchiveError('ARCHIVE_INVALID', 'Archive member limit exceeded.')
    if not sources or set(packages) - sources.keys():
        raise ArchiveError('MISSING_RESOURCE', 'One or more registered Mod resources are missing.')
    for entry in mod.bundle.files:
        check_cancel(cancelled)
        if entry.id in mod.archives or is_directory_content_unit(entry):
            continue
        raw = entry.path or entry.filename
        if not raw:
            raise ArchiveError('MISSING_RESOURCE', 'Registered Mod entry has no resource path.')
        path = Path(raw)
        if path.is_absolute():
            path = _guard(managed, path).relative_to(managed)
        relative = _rel(path.as_posix())
        if relative not in sources:
            candidate = _guard(managed, managed / relative)
            if not os.path.isdir(_native(candidate)) or not any(
                    source.startswith(relative + '/') for source in sources):
                raise ArchiveError('MISSING_RESOURCE', 'A registered Mod entry is not covered by the archive.')
    return list(sources.values())


def _raise(exc):
    raise exc


def _stream(reader, writer, cancelled, *, maximum=None):
    digest = hashlib.sha256()
    total = 0
    while True:
        check_cancel(cancelled)
        block = reader.read(BUFFER)
        if not block:
            return total, digest.hexdigest()
        total += len(block)
        if maximum is not None and total > maximum:
            raise ArchiveError('VERIFY_FAILED', 'Archive member exceeds its declared size.')
        digest.update(block)
        if writer is not None:
            writer.write(block)


def _read_source(source, writer, cancelled):
    _guard(source.path.parent, source.path)
    with open(_native(source.path), 'rb') as reader:
        if _stamp(os.fstat(reader.fileno())) != source.stamp:
            raise ArchiveError('SOURCE_CHANGED', 'Mod source changed before packaging.')
        try:
            read, checksum = _stream(reader, writer, cancelled, maximum=source.stamp[2])
        except ArchiveError as exc:
            if _stamp(os.fstat(reader.fileno())) != source.stamp:
                raise ArchiveError('SOURCE_CHANGED', 'Mod source changed while packaging.') from exc
            raise
        if (_stamp(os.fstat(reader.fileno())) != source.stamp or read != source.stamp[2]
                or _stamp(_stat(source.path)) != source.stamp):
            raise ArchiveError('SOURCE_CHANGED', 'Mod source changed while packaging.')
    return {'path': source.relative, 'size': read, 'sha256': checksum}


@contextmanager
def _zip_reader(path):
    # Preflight the central directory before ZipFile eagerly allocates it.
    with open(_native(path), 'rb') as raw:
        end = zipfile._EndRecData(raw)
        if (not end or end[zipfile._ECD_SIZE] > MAX_CENTRAL_DIRECTORY
                or end[zipfile._ECD_ENTRIES_TOTAL] > MAX_MEMBERS + 1
                or end[zipfile._ECD_DISK_NUMBER] or end[zipfile._ECD_DISK_START]):
            raise ArchiveError('ARCHIVE_INVALID', 'Invalid, oversized or split ZIP directory.')
        raw.seek(0)
        with zipfile.ZipFile(raw, 'r', allowZip64=True) as archive:
            yield archive


def _zip_members(archive):
    seen = _Names()
    files = {}
    total = 0
    for member in archive.infolist():
        mode = stat.S_IFMT(member.external_attr >> 16)
        if (mode not in (0, stat.S_IFREG, stat.S_IFDIR) or member.flag_bits & 1
                or (member.create_system == 0 and member.external_attr & 0x400)
                or member.orig_filename != member.filename
                or (mode == stat.S_IFDIR and not member.is_dir())
                or (mode == stat.S_IFREG and member.is_dir())):
            raise ArchiveError('ARCHIVE_INVALID', 'Archive contains a link, special file or encrypted member.')
        name = seen.add(member.filename, member.is_dir())
        if not member.is_dir():
            files[name] = member
            total += member.file_size
            if total > MAX_EXPANDED_BYTES:
                raise ArchiveError('ARCHIVE_INVALID', 'Archive expanded size exceeds the configured limit.')
    if not files:
        raise ArchiveError('ARCHIVE_INVALID', 'Archive has no regular members.')
    return files


def _opaque_payload(path):
    return Path(path).suffix.casefold() in OPAQUE_PAYLOAD_SUFFIXES


def _payload_names(path, cancelled):
    """List payload names without unpacking or judging ZIP permission bits.

    Java ``.jar`` files often carry DOS ``external_attr`` bits or a Unix mode in
    the high word while ``create_system`` stays 0. That metadata is not a
    symlink. ``.pak`` and unreadable containers stay opaque blobs.
    """
    if Path(path).suffix.casefold() == '.pak' or not zipfile.is_zipfile(_native(path)):
        return ()
    try:
        with _zip_reader(path) as archive:
            names = []
            for member in archive.infolist():
                check_cancel(cancelled)
                if member.is_dir():
                    continue
                try:
                    names.append(_rel(member.filename))
                except ArchiveError:
                    continue
            return tuple(names)
    except ArchiveError:
        return ()


def _check_nested(source, cancelled, *, require_decryption=False):
    if _opaque_payload(source.path):
        return _payload_names(source.path, cancelled)
    if zipfile.is_zipfile(_native(source.path)):
        with _zip_reader(source.path) as archive:
            members = _zip_members(archive)
            for member in members.values():
                with archive.open(member) as reader:
                    size, _ = _stream(reader, None, cancelled, maximum=member.file_size)
                if size != member.file_size:
                    raise ArchiveError('VERIFY_FAILED', 'Nested ZIP member length mismatch.')
        return tuple(members)
    # Reuse SMM's existing bounded 7-Zip decoder. Stream to a discard sink:
    # original archives remain byte-identical and decoder paths are never used
    # as output destinations.
    from services.archive_admission import _decode, inspect_archive

    def stop():
        check_cancel(cancelled)

    try:
        native_path = Path(_native(source.path))
        _, members = inspect_archive(native_path, max_bytes=MAX_EXPANDED_BYTES,
                                     max_files=MAX_MEMBERS, cancel_check=stop,
                                     allow_encrypted=True)
        files = [member for member in members if not member.directory]
        if any(getattr(member, 'encrypted', False) for member in files):
            if require_decryption:
                raise ValueError('加密归档不支持按 internal_path 解密验证')
            return tuple(member.name for member in files)
        check_cancel(cancelled)
        test_limit = max(16 * 1024**2, min(int(MAX_MEMBERS) * 1024, 128 * 1024**2))
        _decode(native_path, ['t', '-p-', '-spd'], lambda _block: None, test_limit, stop)
        return tuple(member.name for member in files)
    except (CloudCancelled, ArchiveError):
        raise
    except (ImportError, OSError, RuntimeError, ValueError) as exc:
        raise ArchiveError('ARCHIVE_INVALID', f'{source.relative}: {exc}') from exc


def _verify_package_coverage(mod, sources, cancelled):
    entries_by_relative = {}
    for entry in mod.bundle.files:
        registered = mod.archives.get(entry.id)
        if registered:
            rel = _rel(registered[0])
            entries_by_relative.setdefault(rel, []).append(entry)

    single_zip_candidate = (
        len(sources) == 1
        and sources[0].stamp[2] > 0
        and (sources[0].path.suffix.casefold() == '.zip' or zipfile.is_zipfile(_native(sources[0].path)))
    )

    names = {}
    for source in sources:
        entries = entries_by_relative.get(source.relative, ())
        has_internal_path = any(bool(entry.metadata.get('internal_path')) for entry in entries)
        any_enabled = any(getattr(entry, 'is_selected', bool(entry.enabled)) for entry in entries)
        if source.package:
            if source.stamp[2] == 0 and not any_enabled and not has_internal_path:
                continue
            names[source.relative] = _check_nested(source, cancelled, require_decryption=has_internal_path)
        elif single_zip_candidate:
            names[source.relative] = _check_nested(source, cancelled, require_decryption=False)

    for entry in mod.bundle.files:
        registered = mod.archives.get(entry.id)
        internal = entry.metadata.get('internal_path')
        if registered and internal:
            rel = _rel(registered[0])
            name = _rel(str(internal).rstrip('/\\'))
            if rel not in names or not any(path == name or path.startswith(name + '/') for path in names[rel]):
                raise ArchiveError('MISSING_RESOURCE', 'Original archive does not cover its registered member.')
    return names


def _paths(stage_dir, archive_id):
    if not isinstance(archive_id, str) or not re.fullmatch(r'[A-Za-z0-9_-]{1,64}', archive_id):
        raise ArchiveError('ARCHIVE_INVALID', 'Invalid archive identity.')
    root = Path(stage_dir)
    _guard(root, root)
    return tuple(_guard(root, root / (archive_id + ext)) for ext in ('.zip', '.json', '.part', '.json.part'))


def _exists(path):
    return os.path.exists(_native(path))


def _remove(path):
    try:
        os.unlink(_native(path))
    except FileNotFoundError:
        pass


def _disk_check(root, bytes_needed):
    if shutil.disk_usage(_native(root)).free < bytes_needed + DISK_RESERVE:
        raise ArchiveError('DISK_BUDGET_EXHAUSTED', 'Insufficient archive staging disk space.')


def _hash(path, cancelled):
    _guard(path.parent, path)
    before = _stamp(_stat(path))
    with open(_native(path), 'rb') as reader:
        size, digest = _stream(reader, None, cancelled, maximum=before[2])
    if size != before[2] or _stamp(_stat(path)) != before:
        raise ArchiveError('VERIFY_FAILED', 'Archive changed while verifying.')
    return size, digest


def _write_bundle(sources, part, nested, cancelled):
    members = []
    with open(_native(part), 'xb') as raw:
        with zipfile.ZipFile(raw, 'w', compression=zipfile.ZIP_STORED, allowZip64=True) as archive:
            for source in sources:
                member = zipfile.ZipInfo(PAYLOAD_PREFIX + source.relative, date_time=(1980, 1, 1, 0, 0, 0))
                member.create_system = 3
                member.external_attr = (stat.S_IFREG | 0o644) << 16
                member.compress_type = (
                    zipfile.ZIP_STORED
                    if source.relative in nested or is_archive_path(source.path)
                    or _opaque_payload(source.path)
                    else zipfile.ZIP_DEFLATED
                )
                with archive.open(member, 'w', force_zip64=True) as writer:
                    members.append(_read_source(source, writer, cancelled))
            manifest_info = zipfile.ZipInfo(ZIP_MANIFEST, date_time=(1980, 1, 1, 0, 0, 0))
            manifest_info.create_system = 3
            manifest_info.external_attr = (stat.S_IFREG | 0o644) << 16
            manifest_info.compress_type = zipfile.ZIP_STORED
            archive.writestr(manifest_info, json_bytes(members))
        raw.flush()
        os.fsync(raw.fileno())
    return members


def _member_specs(manifest):
    if not isinstance(manifest, dict) or manifest.get('archive_format_version') != FORMAT:
        raise ArchiveError('ARCHIVE_INVALID', 'Unknown archive format.')
    members = manifest.get('members')
    if not isinstance(members, list) or not 0 < len(members) <= MAX_MEMBERS:
        raise ArchiveError('ARCHIVE_INVALID', 'Invalid manifest member count.')
    names = _Names()
    result = {}
    total = 0
    for row in members:
        if (not isinstance(row, dict) or type(row.get('size')) is not int or row['size'] < 0
                or not isinstance(row.get('sha256'), str) or not DIGEST.fullmatch(row['sha256'])):
            raise ArchiveError('ARCHIVE_INVALID', 'Invalid archive member descriptor.')
        path = names.add(row.get('path'))
        result[path] = (row['size'], row['sha256'])
        total += row['size']
        if total > MAX_EXPANDED_BYTES:
            raise ArchiveError('ARCHIVE_INVALID', 'Archive member sum exceeds the configured limit.')
    return result


def _metadata_member(name):
    return any(part.casefold() in {'.info', 'info'} for part in Path(name).parts)


def _process(path, manifest, expected_sha256, cancelled, destination=None, *, omit_metadata=False):
    size, actual_sha = _hash(path, cancelled)
    if size != manifest.get('archive_bytes') or actual_sha != expected_sha256:
        raise ArchiveError('VERIFY_FAILED', 'Archive size or SHA-256 did not match its sealed manifest.')
    expected = _member_specs(manifest)
    if manifest.get('layout') == 'original-zip':
        # The sealed bytes are the game payload itself. Hash and size already
        # matched. Do not reinterpret inner external_attr as SMM structure.
        if len(expected) != 1 or next(iter(expected.values())) != (size, actual_sha):
            raise ArchiveError('VERIFY_FAILED', 'Original ZIP coverage does not match the manifest.')
        if destination is not None:
            name = next(iter(expected))
            _materialize(destination, name, lambda: open(_native(path), 'rb'), expected[name], cancelled)
        return
    with _zip_reader(path) as archive:
        files = _zip_members(archive)
        if manifest.get('layout') == 'bundle':
            if (set(files) != {ZIP_MANIFEST, *(PAYLOAD_PREFIX + name for name in expected)}
                    or manifest.get('member_count') != len(expected)):
                raise ArchiveError('VERIFY_FAILED', 'Archive member set does not match the manifest.')
            embedded = files[ZIP_MANIFEST]
            if embedded.file_size > MAX_MANIFEST or archive.read(embedded) != json_bytes(manifest['members']):
                raise ArchiveError('VERIFY_FAILED', 'Embedded manifest does not match the sealed manifest.')
            for name, spec in expected.items():
                member = files[PAYLOAD_PREFIX + name]
                if member.file_size != spec[0]:
                    raise ArchiveError('VERIFY_FAILED', 'Archive member stat check failed.')
                if destination is None or (omit_metadata and _metadata_member(name)):
                    with archive.open(member) as reader:
                        got = _stream(reader, None, cancelled, maximum=spec[0])
                    if got != spec:
                        raise ArchiveError('VERIFY_FAILED', 'Archive member checksum mismatch.')
                else:
                    _materialize(destination, name, lambda member=member: archive.open(member), spec, cancelled)
        else:
            raise ArchiveError('ARCHIVE_INVALID', 'Unknown archive layout.')


def _materialize(destination, path, reader, expected, cancelled):
    target = _guard(destination, destination / path)
    os.makedirs(_native(target.parent), exist_ok=True)
    _guard(destination, target)
    with reader() as source, open(_native(target), 'xb') as writer:
        result = _stream(source, writer, cancelled, maximum=expected[0])
    if result != expected:
        raise ArchiveError('VERIFY_FAILED', 'Restored file size or SHA-256 mismatch.')


def _sealed(path, manifest_path, manifest):
    return SealedArchive(path, manifest_path, *(manifest[key] for key in (
        'archive_id', 'game_key', 'mod_uuid', 'source_revision', 'source_bytes', 'archive_bytes',
        'member_count', 'archive_sha256', 'archive_format_version', 'verified_at')), manifest)


@contextmanager
def _translate_errors():
    try:
        yield
    except (ArchiveError, CloudCancelled):
        raise
    except FileNotFoundError as exc:
        raise ArchiveError('MISSING_RESOURCE', 'An archive input is missing.') from exc
    except (OSError, RuntimeError, ValueError, KeyError, NotImplementedError, zipfile.BadZipFile) as exc:
        code = ('DISK_BUDGET_EXHAUSTED' if getattr(exc, 'errno', None) == errno.ENOSPC
                or getattr(exc, 'winerror', None) in (39, 112) else 'ARCHIVE_INVALID')
        raise ArchiveError(code, 'Archive validation or file access failed.') from exc


def build_archive(mod, stage_dir, archive_id, *, game_key, source_revision, cancelled=lambda: False,
                  on_verify=lambda: None):
    """Build and seal one complete ZIP. The caller owns the Stage 1 execution slot."""
    with _translate_errors():
        path, metadata, part, meta_part = _paths(stage_dir, archive_id)
        assert_mutation_allowed(path.parent)
        os.makedirs(_native(path.parent), exist_ok=True)
        if _exists(path) or _exists(metadata):
            raise ArchiveError('VERIFY_FAILED', 'A sealed archive already exists for this identity.')
        for stale in (part, meta_part):
            _remove(stale)
        sources = _managed_sources(mod, cancelled)
        source_bytes = sum(source.stamp[2] for source in sources)
        if source_bytes > MAX_EXPANDED_BYTES:
            raise ArchiveError('ARCHIVE_INVALID', 'Mod source size exceeds the archive limit.')
        # Deflate expansion and per-file headers have a conservative margin.
        _disk_check(path.parent, source_bytes + source_bytes // 100
                    + 1024 * len(sources) + MAX_MANIFEST)
        nested = _verify_package_coverage(mod, sources, cancelled)
        reuse = (len(sources) == 1 and sources[0].package and sources[0].relative in nested
                 and zipfile.is_zipfile(_native(sources[0].path))
                 and any(entry.id in mod.archives for entry in mod.bundle.files))
        try:
            if reuse:
                with open(_native(part), 'xb') as writer:
                    members = [_read_source(sources[0], writer, cancelled)]
                    writer.flush()
                    os.fsync(writer.fileno())
            else:
                members = _write_bundle(sources, part, nested, cancelled)
            if _managed_sources(mod, cancelled) != sources:
                raise ArchiveError('SOURCE_CHANGED', 'Mod source set changed while packaging.')
            on_verify()
            archive_bytes, digest = _hash(part, cancelled)
            fields = {key: mod.row.get(key) for key in MOD_FIELDS}
            fields['source_url'] = public_url(fields.get('source_url'))
            manifest = {
                'archive_id': archive_id, 'game_key': game_key, 'mod_uuid': mod.id,
                'source_revision': source_revision, 'source_bytes': source_bytes,
                'archive_bytes': archive_bytes, 'member_count': len(nested[sources[0].relative]) if reuse else len(members),
                'archive_sha256': digest, 'archive_format_version': FORMAT,
                'verified_at': datetime.now(timezone.utc).isoformat(timespec='seconds'),
                'layout': 'original-zip' if reuse else 'bundle', 'members': members,
                'mod': fields, 'game': mod.game, 'files': [portable_entry(entry, mod.managed) for entry in mod.bundle.files],
                'sidecar': portable_sidecar(mod.managed),
            }
            _process(part, manifest, digest, cancelled)
            if _managed_sources(mod, cancelled) != sources:
                raise ArchiveError('SOURCE_CHANGED', 'Mod source set changed during independent verification.')
            body = json_bytes(manifest)
            if len(body) > MAX_MANIFEST:
                raise ArchiveError('ARCHIVE_INVALID', 'Archive manifest is too large.')
            with open(_native(meta_part), 'xb') as writer:
                writer.write(body)
                writer.flush()
                os.fsync(writer.fileno())
            check_cancel(cancelled)
            os.replace(_native(part), _native(path))
            os.replace(_native(meta_part), _native(metadata))
            return _sealed(path, metadata, manifest)
        finally:
            _remove(part)
            if not _exists(path):
                _remove(meta_part)


def load_archive(stage_dir, archive_id, *, game_key, mod_uuid, source_revision, cancelled=lambda: False):
    """Check a persisted immutable ZIP and reconcile a completed promotion after a crash."""
    with _translate_errors():
        path, metadata, _, meta_part = _paths(stage_dir, archive_id)
        if not _exists(path):
            if _exists(metadata):
                raise ArchiveError('VERIFY_FAILED', 'Sealed archive data is missing.')
            return None
        recovery = metadata if _exists(metadata) else meta_part
        if not _exists(recovery):
            raise ArchiveError('VERIFY_FAILED', 'Sealed archive manifest is missing.')
        with open(_native(recovery), 'rb') as reader:
            body = reader.read(MAX_MANIFEST + 1)
        if len(body) > MAX_MANIFEST:
            raise ArchiveError('ARCHIVE_INVALID', 'Sealed archive manifest is oversized.')
        manifest = json.loads(body)
        if not isinstance(manifest, dict) or any(manifest.get(key) != value for key, value in dict(
                archive_id=archive_id, game_key=game_key, mod_uuid=mod_uuid, source_revision=source_revision).items()):
            raise ArchiveError('VERIFY_FAILED', 'Sealed archive identity does not match the assigned task.')
        _process(path, manifest, manifest.get('archive_sha256'), cancelled)
        if recovery != metadata:
            assert_mutation_allowed(metadata)
            os.replace(_native(recovery), _native(metadata))
        return _sealed(path, metadata, manifest)


def restore_archive(archive_path, manifest, target, *, expected_sha256, cancelled=lambda: False):
    """Verify and restore original managed paths into a new isolated directory."""
    with _translate_errors():
        archive, target = Path(archive_path), Path(target)
        _guard(target.parent, target)
        assert_mutation_allowed(target)
        if _exists(target):
            raise ArchiveError('ARCHIVE_INVALID', 'Restore target already exists.')
        specs = _member_specs(manifest)
        _disk_check(target.parent, sum(size for size, _ in specs.values()))
        temporary = Path(mkdtemp(prefix='.smm-r-', dir=_native(target.parent)))
        if os.name == 'nt' and str(temporary).startswith('\\\\?\\'):
            temporary = Path(str(temporary)[4:])
        try:
            _process(archive, manifest, expected_sha256, cancelled, destination=temporary)
            check_cancel(cancelled)
            _guard(target.parent, target)
            if _exists(target):
                raise ArchiveError('ARCHIVE_INVALID', 'Restore target already exists.')
            os.rename(_native(temporary), _native(target))
        finally:
            if _exists(temporary):
                shutil.rmtree(_native(temporary))
        return target


def restore_scratch(archive_path, manifest, target, *, expected_sha256, omit_metadata=False):
    """Restore into an ephemeral directory. The caller deletes the tree."""
    with _translate_errors():
        archive, target = Path(archive_path), Path(target)
        _guard(target.parent, target)
        if _exists(target):
            raise ArchiveError('ARCHIVE_INVALID', 'Restore target already exists.')
        specs = _member_specs(manifest)
        _disk_check(target.parent, sum(size for size, _ in specs.values()))
        temporary = Path(mkdtemp(prefix='.smm-r-', dir=_native(target.parent)))
        if os.name == 'nt' and str(temporary).startswith('\\\\?\\'):
            temporary = Path(str(temporary)[4:])
        try:
            _process(
                archive, manifest, expected_sha256, lambda: False,
                destination=temporary, omit_metadata=omit_metadata,
            )
            _guard(target.parent, target)
            if _exists(target):
                raise ArchiveError('ARCHIVE_INVALID', 'Restore target already exists.')
            os.rename(_native(temporary), _native(target))
        finally:
            if _exists(temporary):
                shutil.rmtree(_native(temporary))
        return target
