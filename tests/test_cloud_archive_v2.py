import hashlib
import io
import json
import os
from pathlib import Path
import stat
import struct
from types import SimpleNamespace
from uuid import uuid4
from zipfile import ZIP_STORED, ZipFile, ZipInfo
import zlib

import pytest

from core.mod_platform import ModFileEntry, ModFilesBundle
from services.cloud_backup import archive_v2 as engine
from services.cloud_backup.assets import LocalMod
from services.cloud_backup.cloud_auth import CloudCancelled
from services.mutation_context import activate_test_context, reset_mutation_context


GAME = 'steam:480'
REVISION = 'fixture-v1'


@pytest.fixture
def root(tmp_path):
    value = tmp_path / 'f'
    value.mkdir()
    token = activate_test_context([value])
    try:
        yield value
    finally:
        reset_mutation_context(token)


def write(path, value):
    os.makedirs(engine._native(path.parent), exist_ok=True)
    with open(engine._native(path), 'wb') as stream:
        stream.write(value)
    return path


def zip_file(path, names):
    with ZipFile(path, 'w', allowZip64=True) as archive:
        for name in names:
            archive.writestr(name, name.encode())
    return path


def modem(source, packages=(), files=(), *, platform='steam'):
    entries = [
        ModFileEntry(id=f'package-{i}', path=name, type='optional' if i else 'main',
                     enabled=(i == 0), source_type=platform)
        for i, name in enumerate(packages)
    ]
    registered = {entry.id: (entry.path, os.stat(engine._native(source / entry.path)).st_size)
                  for entry in entries}
    entries.extend(ModFileEntry(path=name, enabled=False, source_type=platform) for name in files)
    return LocalMod({'internal_id': str(uuid4()), 'platform': platform, 'app_id': 480}, 'Fixture',
                    source, ModFilesBundle(entries), registered, [], True, REVISION)


def build(root, mod, *, identity='test', **options):
    return engine.build_archive(mod, root / 'stage', identity, game_key=GAME,
                                source_revision=REVISION, **options)


def resume(root, mod, *, identity='test'):
    return engine.load_archive(root / 'stage', identity, game_key=GAME, mod_uuid=mod.id,
                               source_revision=REVISION)


def restore(root, sealed, name='restored'):
    return engine.restore_archive(sealed.path, sealed.manifest, root / name,
                                  expected_sha256=sealed.archive_sha256)


def digest(path):
    with open(engine._native(path), 'rb') as reader:
        return hashlib.file_digest(reader, 'sha256').hexdigest()


def test_mixed_nexus_preserves_all_registered_packages_and_loose_content(root):
    source = root / 'source'
    source.mkdir()
    zip_file(source / 'Main.zip', ['shared.txt', 'data/main.txt'])
    zip_file(source / 'Optional.zip', ['shared.txt', 'data/optional.txt'])
    zip_file(source / 'Other.zip', ['another.txt'])
    write(source / 'loose' / 'registered.txt', b'registered disabled')
    write(source / 'loose' / 'extra.txt', b'loose sibling file')
    write(source / '.cache' / 'skip.bin', b'not a source')
    mod = modem(source, ['Main.zip', 'Optional.zip', 'Other.zip'], ['loose/registered.txt'], platform='nexus')
    sealed = build(root, mod)
    assert sealed.manifest['layout'] == 'bundle' and sealed.member_count == 5
    assert [entry['selected_for_deploy'] for entry in sealed.manifest['files']] == [True, False, False, False]
    with ZipFile(sealed.path) as archive:
        assert archive.getinfo('payload/Optional.zip').compress_type == ZIP_STORED
        assert archive.getinfo('payload/Other.zip').extract_version >= 45
    output = restore(root, sealed)
    members = sorted(p.relative_to(output).as_posix() for p in output.rglob('*') if p.is_file())
    assert members == ['Main.zip', 'Optional.zip', 'Other.zip', 'loose/extra.txt', 'loose/registered.txt']
    assert all(digest(output / member) == digest(source / member) for member in members)


def test_verified_single_github_zip_reuses_bytes_and_checks_coverage(root):
    source = root / 'source'
    source.mkdir()
    zip_file(source / 'release.zip', ['bin/tool.exe', 'shared.txt'])
    mod = modem(source, ['release.zip'], platform='github')
    mod.bundle.files[0].metadata['internal_path'] = 'bin'
    sealed = build(root, mod)
    assert sealed.member_count == 2 and sealed.manifest['layout'] == 'original-zip'
    assert digest(source / 'release.zip') == digest(sealed.path)
    assert digest(restore(root, sealed) / 'release.zip') == digest(source / 'release.zip')
    mod.bundle.files[0].metadata['internal_path'] = 'missing'
    with pytest.raises(engine.ArchiveError) as error:
        build(root, mod, identity='uncovered')
    assert error.value.code == 'MISSING_RESOURCE'


@pytest.mark.parametrize('names', [
    ['../outside.txt'],
    ['/absolute.txt'],
    ['C:/drive.txt'],
    ['data:ads'],
    ['FOLDER/file.txt', 'folder/other.txt'],
    ['leaf', 'leaf/child.txt'],
    ['same', 'SAME'],
])
def test_bad_zip_paths_stay_inside_the_payload_blob(root, names):
    source = root / 'source'
    source.mkdir()
    zip_file(source / 'bad.zip', names)
    sealed = build(root, modem(source, ['bad.zip']))
    assert sealed.manifest['layout'] == 'original-zip'
    restored = restore(root, sealed)
    assert (restored / 'bad.zip').is_file()
    assert digest(restored / 'bad.zip') == digest(source / 'bad.zip')
    assert not (root / 'outside.txt').exists()
    assert not any(path.name == 'outside.txt' for path in restored.rglob('*'))


def test_invalid_zip_contents_do_not_get_direct_reuse(root):
    source = root / 'source'
    source.mkdir()
    write(source / 'broken.zip', b'not a zip')
    sealed = build(root, modem(source, ['broken.zip']))
    assert sealed.manifest['layout'] == 'bundle'
    assert digest(restore(root, sealed) / 'broken.zip') == digest(source / 'broken.zip')


def test_symlink_zip_record_is_stored_as_opaque_payload(root):
    source = root / 'source'
    source.mkdir()
    with ZipFile(source / 'symlink.zip', 'w') as archive:
        entry = ZipInfo('link')
        entry.create_system = 3
        entry.external_attr = 0o120777 << 16
        archive.writestr(entry, 'target')
    sealed = build(root, modem(source, ['symlink.zip']))
    assert sealed.manifest['layout'] == 'original-zip'
    assert digest(sealed.path) == digest(source / 'symlink.zip')


def _sts_jar():
    buffer = io.BytesIO()
    with ZipFile(buffer, 'w') as archive:
        code = ZipInfo('com/megacrit/cardcrawl/mod.class')
        code.create_system = 0
        code.external_attr = (0o120777 << 16) | 0x400
        code.compress_type = ZIP_STORED
        archive.writestr(code, b'cafebabe')
        manifest = ZipInfo('META-INF/MANIFEST.MF')
        manifest.create_system = 0
        manifest.external_attr = 0x81B40400
        archive.writestr(manifest, b'Manifest-Version: 1.0\n')
    return buffer.getvalue()


def test_sts_jar_odd_external_attr_packs_as_a_regular_member(root):
    source = root / 'source'
    source.mkdir()
    payload = _sts_jar()
    write(source / 'BaseMod.jar', payload)
    sealed = build(root, modem(source))
    assert sealed.manifest['layout'] == 'bundle'
    with ZipFile(sealed.path) as archive:
        infos = archive.infolist()
        assert any(info.filename == 'payload/BaseMod.jar' for info in infos)
        for info in infos:
            assert info.create_system == 3
            assert stat.S_IFMT(info.external_attr >> 16) == stat.S_IFREG
            assert (info.external_attr & 0x400) == 0
            assert not info.flag_bits & 1
    assert (restore(root, sealed) / 'BaseMod.jar').read_bytes() == payload


def test_archive_reuse_and_local_corruption_detection(root):
    source = root / 'source'
    write(source / 'contents.bin', b'stable')
    mod = modem(source)
    sealed = build(root, mod)
    # Crash between atomic ZIP and metadata renames.
    os.rename(sealed.manifest_path, sealed.manifest_path.with_name('test.json.part'))
    assert resume(root, mod) == sealed and sealed.manifest_path.is_file()
    with sealed.path.open('ab') as stream:
        stream.write(b'corrupt')
    with pytest.raises(engine.ArchiveError) as error:
        resume(root, mod)
    assert error.value.code == 'VERIFY_FAILED'


def test_disk_preflight_and_modified_source_never_seal(root, monkeypatch):
    source = root / 'source'
    file = write(source / 'contents.bin', b'stable')
    mod = modem(source)
    with monkeypatch.context() as patch:
        patch.setattr(engine.shutil, 'disk_usage', lambda _: SimpleNamespace(free=1))
        with pytest.raises(engine.ArchiveError) as disk:
            build(root, mod)
    assert disk.value.code == 'DISK_BUDGET_EXHAUSTED'
    with pytest.raises(engine.ArchiveError) as changed:
        build(root, mod, on_verify=lambda: write(file, b'changed during verify'))
    assert changed.value.code == 'SOURCE_CHANGED'
    assert not list((root / 'stage').iterdir())


def test_cancel_discards_part_and_restart_reuses_the_same_archive_id(root):
    source = root / 'source'
    write(source / 'contents.bin', b'mod data')
    mod = modem(source)
    cancelled = False

    def stop():
        nonlocal cancelled
        cancelled = True

    with pytest.raises(CloudCancelled):
        build(root, mod, cancelled=lambda: cancelled, on_verify=stop)
    assert resume(root, mod) is None
    assert not list((root / 'stage').iterdir())
    (root / 'stage' / 'test.part').write_bytes(b'old interrupted run')
    assert resume(root, mod) is None
    sealed = build(root, mod)
    assert resume(root, mod) == sealed


def test_long_path_round_trip_and_no_overwrite(root):
    source = root / 'source'
    name = Path('one-' + 'a' * 70) / ('two-' + 'b' * 70) / ('file-' + 'c' * 70)
    expected = digest(write(source / name, b'long path data'))
    assert len(str(source / name)) > 260
    sealed = build(root, modem(source, files=[name.as_posix()]))
    destination = restore(root, sealed)
    assert digest(destination / name) == expected
    with pytest.raises(engine.ArchiveError, match='already exists'):
        restore(root, sealed)


def test_zip64_large_member_count_uses_real_end_record(root):
    source = root / 'source'
    source.mkdir()
    original = source / 'many.zip'
    with ZipFile(original, 'w', allowZip64=True) as archive:
        for index in range(65_536):
            archive.writestr(f'data/{index}.bin', b'x')
    sealed = build(root, modem(source, ['many.zip']))
    assert sealed.member_count == 65_536 and digest(sealed.path) == digest(original)
    with sealed.path.open('rb') as stream:
        stream.seek(-128, os.SEEK_END)
        assert b'PK\x06\x06' in stream.read()


def test_7z_bounded_decoder_keeps_original_package_as_one_member(root):
    py7zr = pytest.importorskip('py7zr')
    from services.importers.archive import find_7z_executable
    if not find_7z_executable():
        pytest.skip('Supported 7-Zip decoder is unavailable.')
    source = root / 'source'
    source.mkdir()
    sample = write(root / 'fixture.dat', b'7z sample')
    original = source / 'asset.7z'
    with py7zr.SevenZipFile(original, mode='w') as archive:
        archive.write(sample, arcname='assets/fixture.dat')
    sealed = build(root, modem(source, ['asset.7z'], platform='github'))
    assert sealed.manifest['layout'] == 'bundle'
    assert digest(restore(root, sealed) / 'asset.7z') == digest(original)


@pytest.mark.parametrize('corrupt', [False, True])
def test_rar_bounded_decoder_and_member_crc(root, corrupt):
    pytest.importorskip('rarfile')
    from services.importers.archive import find_7z_executable
    if not find_7z_executable():
        pytest.skip('Supported 7-Zip decoder is unavailable.')

    def header(kind, flags, tail=b''):
        body = struct.pack('<BHH', kind, flags, 7 + len(tail)) + tail
        return struct.pack('<H', zlib.crc32(body) & 0xFFFF) + body

    # A synthetic stored RAR4 member with independent header and data CRCs.
    member = b'fixture.bin'
    payload = b'synthetic fixture'
    descriptor = struct.pack('<IIBIIBBHI', len(payload), len(payload), 2,
                             zlib.crc32(payload), 0x52210000, 29, 0x30, len(member), 0x20)
    original = write(root / 'source' / 'asset.rar', b'Rar!\x1a\x07\x00'
                     + header(0x73, 0, bytes(6)) + header(0x74, 0x8020, descriptor + member)
                     + ((b'X' + payload[1:]) if corrupt else payload) + header(0x7B, 0x4000))
    mod = modem(original.parent, ['asset.rar'])
    if corrupt:
        with pytest.raises(engine.ArchiveError) as error:
            build(root, mod)
        assert error.value.code == 'ARCHIVE_INVALID'
    else:
        sealed = build(root, mod)
        assert sealed.manifest['layout'] == 'bundle'
        assert digest(restore(root, sealed) / 'asset.rar') == digest(original)


@pytest.mark.skipif(os.environ.get('SMM_STAGE23_LARGE_ZIP64') != '1', reason='Opt-in 4+ GiB physical archive test')
def test_physical_zip64_payload_beyond_4_gib(root):
    source = root / 'source'
    source.mkdir()
    original = source / 'large.zip'
    with ZipFile(original, 'w', compression=ZIP_STORED, allowZip64=True) as archive:
        with archive.open('payload.bin', 'w', force_zip64=True) as writer:
            block = bytes(range(256)) * 4096
            for _ in range(4096 + 1):
                writer.write(block)
    sealed = build(root, modem(source, ['large.zip']))
    try:
        assert sealed.archive_bytes > 4 * 1024**3
        assert sealed.archive_bytes == original.stat().st_size and sealed.archive_sha256 == digest(original)
        with ZipFile(sealed.path) as archive:
            assert archive.getinfo('payload.bin').file_size > 4 * 1024**3
        print(json.dumps({'archive_bytes': sealed.archive_bytes, 'archive_sha256': sealed.archive_sha256,
                          'member_count': sealed.member_count}))
    finally:
        original.unlink(missing_ok=True)
        sealed.path.unlink(missing_ok=True)
