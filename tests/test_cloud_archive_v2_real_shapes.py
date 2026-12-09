import hashlib
import os
import struct
from types import SimpleNamespace
from uuid import uuid4
from zipfile import ZipFile
import zlib

import pytest

from core.mod_platform import ModFileEntry, ModFilesBundle
from services import archive_admission
from services.cloud_backup import archive_v2 as engine
from services.cloud_backup import session as cloud_session
from services.cloud_backup.assets import LocalMod
from services.cloud_backup.cloud_auth import CloudError
from services.mutation_context import activate_test_context, reset_mutation_context

GAME = 'steam:480'
REVISION = 'real-shape-v1'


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


def synthetic_rar(path, *, corrupt=False):
    def header(kind, flags, tail=b''):
        body = struct.pack('<BHH', kind, flags, 7 + len(tail)) + tail
        return struct.pack('<H', zlib.crc32(body) & 0xFFFF) + body

    member = b'fixture.bin'
    payload = b'synthetic fixture'
    descriptor = struct.pack(
        '<IIBIIBBHI', len(payload), len(payload), 2,
        zlib.crc32(payload), 0x52210000, 29, 0x30, len(member), 0x20,
    )
    data = (
        b'Rar!\x1a\x07\x00'
        + header(0x73, 0, bytes(6))
        + header(0x74, 0x8020, descriptor + member)
        + ((b'X' + payload[1:]) if corrupt else payload)
        + header(0x7B, 0x4000)
    )
    return write(path, data)


def digest(path):
    with open(engine._native(path), 'rb') as reader:
        return hashlib.file_digest(reader, 'sha256').hexdigest()


def make_mod(source, package_specs, *, platform='nexus'):
    entries = []
    registered = {}
    for idx, (rel, role, enabled) in enumerate(package_specs):
        entry = ModFileEntry(
            id=f'pkg-{idx}', path=rel, type=role, enabled=enabled, source_type=platform,
        )
        entries.append(entry)
        registered[entry.id] = (rel, os.stat(engine._native(source / rel)).st_size)
    return LocalMod(
        {'internal_id': str(uuid4()), 'platform': platform, 'app_id': 480},
        'Fixture', source, ModFilesBundle(entries), registered, [], True, REVISION,
    )


def test_directory_mod_with_disabled_zero_byte_optional_rar_seals_and_restores(root):
    source = root / 'tsar_1448'
    source.mkdir()
    zip_file(source / 'Main.zip', ['data/mod.pack', 'readme.txt'])
    write(source / 'OptionalEmpty.rar', b'')
    mod = make_mod(source, [
        ('Main.zip', 'main', True),
        ('OptionalEmpty.rar', 'optional', False),
    ])
    sealed = engine.build_archive(
        mod, root / 'stage', 'tsar-1448', game_key=GAME, source_revision=REVISION,
    )
    assert sealed.manifest['layout'] == 'bundle'
    assert sealed.member_count == 2
    restored = engine.restore_archive(
        sealed.path, sealed.manifest, root / 'restored-tsar',
        expected_sha256=sealed.archive_sha256,
    )
    assert (restored / 'OptionalEmpty.rar').stat().st_size == 0
    assert digest(restored / 'Main.zip') == digest(source / 'Main.zip')
    assert digest(restored / 'OptionalEmpty.rar') == digest(source / 'OptionalEmpty.rar')


def test_directory_mod_with_encrypted_7z_unregistered_rar_and_zip_patches(root):
    py7zr = pytest.importorskip('py7zr')
    from services.importers.archive import find_7z_executable
    if not find_7z_executable():
        pytest.skip('Supported 7-Zip decoder is unavailable.')

    source = root / 'fearless_tw'
    source.mkdir()
    sample = write(root / 'secret_payload.dat', b'password protected payload')
    with py7zr.SevenZipFile(source / 'MainEncrypted.7z', mode='w', password='user-pass') as archive:
        archive.write(sample, arcname='data/mod.pack')
    # Unregistered auxiliary .rar (even arbitrary bytes/opaque) must not fail 7-Zip admission.
    write(source / 'unregistered_extra.rar', b'opaque auxiliary rar payload')
    zip_file(source / 'Patch_v2.zip', ['data/patch.pack'])

    mod = make_mod(source, [
        ('MainEncrypted.7z', 'main', True),
        ('Patch_v2.zip', 'patch', False),
    ])
    sealed = engine.build_archive(
        mod, root / 'stage', 'fearless-tw', game_key=GAME, source_revision=REVISION,
    )
    assert sealed.manifest['layout'] == 'bundle'
    assert sealed.member_count == 3
    restored = engine.restore_archive(
        sealed.path, sealed.manifest, root / 'restored-fearless',
        expected_sha256=sealed.archive_sha256,
    )
    for name in ('MainEncrypted.7z', 'unregistered_extra.rar', 'Patch_v2.zip'):
        assert digest(restored / name) == digest(source / name)


def test_inspect_archive_listing_limit_scales_above_16_mib(root, monkeypatch):
    archive_path = write(root / 'large_listing.7z', b'dummy')
    seen_limits = []

    def fake_decode(source, arguments, sink, limit, cancel_check):
        seen_limits.append(limit)
        listing = (
            'Type = 7z\n'
            '----------\n'
            'Path = data/file.bin\n'
            'Size = 4\n'
            'Folder = -\n'
        ).encode('utf-8')
        sink(listing)
        return len(listing)

    monkeypatch.setattr(archive_admission, '_decode', fake_decode)
    kind, members = archive_admission.inspect_archive(archive_path, max_files=250_000)
    assert kind == '7z' and len(members) == 1
    assert seen_limits[-1] == 128 * 1024**2
    archive_admission.inspect_archive(archive_path, max_files=65_536)
    assert seen_limits[-1] == 65_536 * 1024 > 16 * 1024**2
    archive_admission.inspect_archive(archive_path, max_files=100)
    assert seen_limits[-1] == 16 * 1024**2


def test_corrupt_registered_rar_fails_with_filename_and_reason(root):
    pytest.importorskip('rarfile')
    from services.importers.archive import find_7z_executable
    if not find_7z_executable():
        pytest.skip('Supported 7-Zip decoder is unavailable.')

    source = root / 'corrupt_rar_mod'
    source.mkdir()
    synthetic_rar(source / 'broken_pkg.rar', corrupt=True)
    mod = make_mod(source, [('broken_pkg.rar', 'main', True)])
    with pytest.raises(engine.ArchiveError) as error:
        engine.build_archive(
            mod, root / 'stage', 'corrupt-rar', game_key=GAME, source_revision=REVISION,
        )
    assert error.value.code == 'ARCHIVE_INVALID'
    message = str(error.value)
    assert 'broken_pkg.rar' in message
    assert ('校验失败' in message or '损坏' in message or 'CRC' in message.upper())


def test_open_drive_distinguishes_proxy_error_from_generic_transport_error(monkeypatch):
    import sys
    from types import ModuleType
    from requests.exceptions import ProxyError

    class FakeRefreshError(Exception):
        pass

    class FakeTransportError(Exception):
        pass

    class FakeRequest:
        def __call__(self, *args, **kwargs):
            return None

    class FakeAuthorizedSession:
        def __init__(self, *args, **kwargs):
            pass

    google_mod = ModuleType('google')
    auth_mod = ModuleType('google.auth')
    exc_mod = ModuleType('google.auth.exceptions')
    exc_mod.RefreshError = FakeRefreshError
    exc_mod.TransportError = FakeTransportError
    transport_mod = ModuleType('google.auth.transport')
    req_mod = ModuleType('google.auth.transport.requests')
    req_mod.AuthorizedSession = FakeAuthorizedSession
    req_mod.Request = FakeRequest
    auth_mod.exceptions = exc_mod
    auth_mod.transport = transport_mod
    transport_mod.requests = req_mod
    google_mod.auth = auth_mod

    for mod_name, mod_obj in (
        ('google', google_mod),
        ('google.auth', auth_mod),
        ('google.auth.exceptions', exc_mod),
        ('google.auth.transport', transport_mod),
        ('google.auth.transport.requests', req_mod),
    ):
        monkeypatch.setitem(sys.modules, mod_name, mod_obj)

    class FakeCreds:
        valid = False
        token = None

        def __init__(self, exc):
            self._exc = exc

        def refresh(self, _request):
            raise self._exc

        def to_json(self):
            return '{}'

    proxy_cause = ProxyError('Unable to connect to proxy 127.0.0.1:7890')
    proxy_transport = FakeTransportError(proxy_cause)
    proxy_transport.__cause__ = proxy_cause

    monkeypatch.setattr(cloud_session, 'credentials_for', lambda _vault: FakeCreds(proxy_transport))
    with pytest.raises(CloudError) as proxy_err:
        cloud_session.open_drive(SimpleNamespace(update=lambda *a, **k: None))
    assert '代理' in str(proxy_err.value)
    assert 'Google 授权服务' not in str(proxy_err.value)

    generic_transport = FakeTransportError('connection reset by peer')
    monkeypatch.setattr(cloud_session, 'credentials_for', lambda _vault: FakeCreds(generic_transport))
    with pytest.raises(CloudError) as generic_err:
        cloud_session.open_drive(SimpleNamespace(update=lambda *a, **k: None))
    assert 'Google 授权服务' in str(generic_err.value)


def test_drive_proxy_kwargs_passes_detected_auto_proxy(monkeypatch):
    from services import proxy_resolver

    monkeypatch.setattr(
        proxy_resolver, 'resolve_proxy',
        lambda: SimpleNamespace(mode=proxy_resolver.MODE_AUTO, url='http://127.0.0.1:7890'),
    )
    assert cloud_session.drive_proxy_kwargs() == {
        'proxies': {
            'http': 'http://127.0.0.1:7890',
            'https': 'http://127.0.0.1:7890',
            'all': 'http://127.0.0.1:7890',
        }
    }

    monkeypatch.setattr(
        proxy_resolver, 'resolve_proxy',
        lambda: SimpleNamespace(mode=proxy_resolver.MODE_AUTO, url=''),
    )
    assert cloud_session.drive_proxy_kwargs() == {}
