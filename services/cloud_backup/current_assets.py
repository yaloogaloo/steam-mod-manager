"""Cloud asset resolution, recoverable publication and isolated working copies."""

from contextlib import contextmanager
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import shutil
from threading import RLock
from uuid import uuid4

from core.cloud_game_identity import canonical_uuid
from core.mod_platform import ModFilesBundle
from services.business_resources import checked_resource_path
from services.mutation_context import assert_mutation_allowed

from .archive_v2 import build_archive, restore_archive
from .assets import DIGEST, MOD_FIELDS, LocalMod, _plain_files, inventory, json_bytes, portable_entry, public_url, stable_key
from .cloud_auth import CloudError
from .current_index import ensure, entry
from .current_repository import CurrentRepository
from .google_drive import hashes
from .repository_v2 import SCHEMA


def _file_stamp(path):
    info = path.stat()
    return info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns


class CurrentAssets:
    def __init__(self, db, library, root, vault, open_account):
        self.db = db
        ensure(db)
        self.library = Path(library)
        self.root = Path(root)
        self.vault = vault
        self.open_account = open_account
        self.lock = RLock()
        self.observed = {}
        self.deploy_observations = {}

    def _write(self, sql, args):
        assert_mutation_allowed(self.db.db_path, self.root)
        with self.db._lock, self.db._conn:
            self.db._conn.execute(sql, args)

    def _journal(self, key, updates=None):
        with self.db._lock:
            row = self.db._conn.execute(
                'SELECT payload FROM cloud_current_transfer WHERE key=?', (key,)
            ).fetchone()
            old = json.loads(row[0]) if row else {}
            if updates is None:
                return old
            self._write('INSERT OR REPLACE INTO cloud_current_transfer VALUES (?,?)',
                        (key, json.dumps(dict(old, **updates))))

    @contextmanager
    def repository(self, expected=None):
        drive, account = self.open_account(expected)
        try:
            if expected is not None and expected != [drive.namespace, account]:
                raise CloudError('当前 Google Drive 帐户与该资产绑定的帐户不同。')
            yield CurrentRepository(drive, self.vault, account, self._journal, self.root)
        finally:
            session = getattr(drive, 'session', None)
            if session is not None:
                session.close()

    def _identity(self, identity):
        if canonical_uuid(identity) != identity:
            raise ValueError('需要已登记的 Mod UUID。')
        with self.db._lock:
            row = self.db._conn.execute(
                'SELECT m.*, g.name AS game_name, g.cloud_game_uuid FROM mods m '
                'JOIN games g ON g.app_id=m.app_id WHERE m.internal_id=?', (identity,)
            ).fetchone()
        if row is None or not row['app_id']:
            raise ValueError('Mod 必须先登记到一个明确的游戏。')
        game = f"steam:{row['app_id']}" if row['app_id'] > 0 else 'custom:' + row['cloud_game_uuid']
        return dict(row), game

    def _metadata(self, row, bundle, path=None):
        value = {key: row.get(key) for key in MOD_FIELDS}
        value['source_url'] = public_url(value.get('source_url'))
        value['files'] = [portable_entry(item, path) for item in bundle.files]
        value['game_name'] = row['game_name']
        return value

    def _cover(self, remote, row, game):
        from types import SimpleNamespace
        from frontend.readonly_metadata import resolve_cover

        cover = resolve_cover(self.db, SimpleNamespace(
            mod_pk=row['mod_id'], managed_path=row['last_known_path'], cover=row['cover_path'],
            internal_id=row['internal_id'],
        ))
        if cover and Path(cover).is_file():
            if Path(cover).stat().st_size > 32 * 1024 * 1024:
                raise ValueError('封面超过 32 MiB，无法同步。')
            ref = remote.publish_blob(game, row['internal_id'], cover, kind='cover')
            directory = Path(self.db.db_path).parent
            cache = checked_resource_path(directory, directory / 'cloud-covers' / ref['sha256'])
            assert_mutation_allowed(cache)
            if not cache.is_file():
                cache.parent.mkdir(parents=True, exist_ok=True)
                temporary = cache.with_name('.' + uuid4().hex + '.part')
                try:
                    shutil.copyfile(cover, temporary)
                    if hashes(temporary)[:2] != (ref['size'], ref['sha256']):
                        raise CloudError('封面在同步期间发生变化，请重试。')
                    temporary.replace(cache)
                finally:
                    temporary.unlink(missing_ok=True)
            return ref
        return None

    def _publish(self, remote, row, game, asset, bundle, *, source_path=None,
                 replace_index=False, initial_observed=None):
        identity = row['internal_id']
        indexed = entry(self.db, identity) or {}
        prior = indexed.get('current_json')
        _, observed = remote.read_current(game, identity)
        if prior and observed != prior['manifest']:
            raise CloudError('云端当前资产与本地索引冲突，请重新核对。')
        if not prior and observed != initial_observed:
            raise CloudError('已有远端当前资产，拒绝覆盖未验证的索引。')
        metadata = self._metadata(row, bundle, source_path)
        body = {'schema': SCHEMA, 'kind': 'current', 'account': remote.account,
                'game_key': game, 'mod_uuid': identity, 'asset': asset,
                'metadata': metadata, 'cover': self._cover(remote, row, game)}
        if observed == body and prior:
            self._write("""
                UPDATE cloud_current_assets SET metadata_pending=0
                WHERE internal_id=? AND metadata_revision=?
            """, (identity, indexed['metadata_revision']))
            return prior
        intent = {'binding': [remote.drive.namespace, remote.account], 'previous': observed,
                  'manifest': body, 'replace_index': replace_index, 'mod_files': bundle.to_json(),
                  'metadata_revision': indexed.get('metadata_revision', 0)}
        self._write("""
            INSERT INTO cloud_current_assets(internal_id,mod_id,pending_json,status)
            VALUES (?,?,?,'UPLOADING') ON CONFLICT(internal_id) DO UPDATE SET
                pending_json=excluded.pending_json, status='UPLOADING', error=''
        """, (identity, row['mod_id'], json.dumps(intent)))
        return self._finish(remote, row, game, intent)

    def _finish(self, remote, row, game, intent):
        identity = row['internal_id']
        body = intent['manifest']
        try:
            pointer = remote.put_current(game, identity, body, previous=intent['previous'])
            current = {'binding': intent['binding'], 'pointer': pointer, 'manifest': body}
            prior = intent['previous'] or {}
            indexed = entry(self.db, identity) or {}
            cleanup = indexed.get('cleanup_json') or {}
            cleanup.update({
                prior[key]['id']: {'kind': kind, 'ref': prior[key]}
                for kind, key in (('archive', 'asset'), ('cover', 'cover'))
                if prior.get(key) and prior[key]['id'] != (body.get(key) or {}).get('id')
            })
            assert_mutation_allowed(self.db.db_path)
            with self.db._lock, self.db._conn:
                revision = self.db._conn.execute(
                    'SELECT metadata_revision FROM cloud_current_assets WHERE internal_id=?', (identity,)
                ).fetchone()[0]
                if intent['replace_index']:
                    self.db._conn.execute('UPDATE mods SET mod_files=? WHERE mod_id=?',
                                          (intent['mod_files'], row['mod_id']))
                latest, _ = self._identity(identity)
                newest = self._metadata(latest, ModFilesBundle.from_json(latest['mod_files']))
                # Existing absolute package paths can be normalized at capture.
                newest['files'] = body['metadata']['files'] if latest['mod_files'] == intent['mod_files'] else newest['files']
                self.db._conn.execute("""
                    UPDATE cloud_current_assets SET current_json=?, pending_json=NULL,
                        cleanup_json=?, synced_at=?, status='CLOUD_SYNCED', error='',
                        metadata_pending=? WHERE internal_id=?
                """, (json.dumps(current), json.dumps(cleanup) if cleanup else None,
                      datetime.now(timezone.utc).isoformat(), newest != body['metadata']
                      or revision != intent.get('metadata_revision', 0), identity))
        except Exception as exc:
            self._write("UPDATE cloud_current_assets SET status='SYNC_FAILED', error=? WHERE internal_id=?",
                        (str(exc), identity))
            raise
        self._cleanup(remote, game, identity, cleanup)
        from services.content_status_eval import persist_evaluated_content_status
        persist_evaluated_content_status(row['mod_id'], None, db=self.db,
                                         sync_sticky_marker=False, notify_projection=False)
        return current

    def _cleanup(self, remote, game, identity, cleanup):
        if not cleanup:
            return
        retained = {}
        for file_id, item in cleanup.items():
            try:
                if not remote.retire_blob(game, identity, item['ref'], kind=item['kind']):
                    retained[file_id] = dict(item, referenced=True)
            except CloudError as exc:
                self._write('UPDATE cloud_current_assets SET error=? WHERE internal_id=?',
                            (str(exc), identity))
                return
        self._write("UPDATE cloud_current_assets SET cleanup_json=?,error='' WHERE internal_id=?",
                    (json.dumps(retained) if retained else None, identity))

    def recover(self, identity):
        with self.lock:
            indexed = entry(self.db, identity)
            if not indexed:
                return None
            row, game = self._identity(identity)
            intent = indexed['pending_json']
            if intent:
                with self.repository(intent['binding']) as remote:
                    return self._finish(remote, row, game, intent)
            current = indexed['current_json']
            if current and indexed['cleanup_json'] and any(
                not item.get('referenced') for item in indexed['cleanup_json'].values()
            ):
                with self.repository(current['binding']) as remote:
                    self._cleanup(remote, game, identity, indexed['cleanup_json'])
            return current

    def replace_zip(self, identity, source):
        """Publish the original bytes. ZIP structure is only inspected at consumption."""
        from services.importers.source_files import build_archive_source_entries

        source = Path(source)
        if source.suffix.casefold() != '.zip' or source.is_symlink() or not source.is_file():
            raise ValueError('请选择原始 ZIP 文件。')
        with self.lock:
            current = self.recover(identity)
            row, game = self._identity(identity)
            stamp = _file_stamp(source)
            with self.repository(current['binding'] if current else None) as remote:
                adopted = None
                if current is None:
                    size, digest, _ = hashes(source, remote.drive.cancelled)
                    adopted = remote.reuse_verified_current(game, identity, sha256=digest, size=size,
                                                            archive_format='original-zip')
                blob = adopted['asset'] if adopted else remote.publish_blob(game, identity, source)
                if _file_stamp(source) != stamp:
                    raise CloudError('ZIP 在上传期间发生修改，保留现有正式资产。')
                files = build_archive_source_entries(
                    [{'archive_name': source.name, 'path': source.name}], source_type=row['platform']
                )
                old_files = ModFilesBundle.from_json(row['mod_files']).files
                if len(old_files) == 1 and len(files) == 1:
                    old = old_files[0]
                    files[0].id = old.id
                    files[0].set_selection(old.is_selected)
                    for key in ('description', 'user_description', 'notes', 'user_notes'):
                        if key in old.metadata:
                            files[0].metadata[key] = old.metadata[key]
                bundle = ModFilesBundle(files=files)
                asset = dict(blob, format='original-zip', name=source.name)
                return self._publish(remote, row, game, asset, bundle, replace_index=True,
                                     initial_observed=adopted)

    def publish_managed(self, identity):
        """Publish a legacy managed source and reuse any exactly matching Drive object."""
        with self.lock:
            current = self.recover(identity)
            row, game = self._identity(identity)
            mods = inventory(self.db, self.library, selected=[identity], for_archive=True)
            if len(mods) != 1 or not mods[0].managed:
                raise CloudError('没有找到该 Mod 的可验证托管本体。')
            from services.file_ops import read_info_metadata_dict
            from services.mod_identity import read_internal_id
            recorded_owner = read_internal_id(read_info_metadata_dict(mods[0].managed) or {})
            if recorded_owner and recorded_owner != identity:
                raise PermissionError('托管目录的身份与当前 Mod 不匹配。')
            return self._publish_folder(row, game, mods[0], current)

    def release_managed_source(self, identity):
        """Remove verified payload files, keeping the independent metadata projection."""
        from services.deploy_lock import deploy_operation_lock

        row, _ = self._identity(identity)
        with deploy_operation_lock(identity, mod_pk=row['mod_id']), self.lock:
            if row['platform'].casefold() == 'steam':
                config = self.db.get_game_deploy_config(row['app_id'])
                if config and getattr(config, 'workshop_path', None):
                    from services.steam_sync_junction import is_junction
                    from services.wh3_activation import workshop_content_root
                    workshop = workshop_content_root(config.workshop_path)
                    member = workshop / row['workspace_id'] if workshop and row['workspace_id'].isdecimal() else None
                    if member and is_junction(member) and member.resolve().is_relative_to(Path(row['last_known_path']).resolve()):
                        raise CloudError('Steam Workshop 仍使用此托管内容的 Junction，源文件已保留。')
            current = self.recover(identity)
            if not current:
                raise CloudError('当前 Mod 没有完成云端提交。')
            asset = current['manifest']['asset']
            if asset.get('format') != 'managed':
                raise CloudError('仅能清理已按原路径完整校验的托管源。')
            root = checked_resource_path(self.library, Path(row['last_known_path']))
            if root == self.library:
                raise ValueError('托管来源无法确认。')
            if not root.exists():
                return 0
            if not root.is_dir():
                raise ValueError('托管来源无法确认。')
            from services.path_lifecycle import _folder_proves_mod_entity
            if not _folder_proves_mod_entity(root, mod_id=str(row['mod_id']), db=self.db):
                raise PermissionError('此目录无法证明属于当前 Mod。')
            with self.repository(current['binding']) as remote:
                game = current['manifest']['game_key']
                if remote.read_current(game, identity) != (current['pointer'], current['manifest']):
                    raise CloudError('云端当前清单已变化，保留本地资产。')
                remote_row, props = remote._check_blob(game, identity, asset, 'archive')
                remote._verify_sha256(remote_row, props)
            self.deployment_manifest_dir(identity, root)
            members = asset['archive_manifest']['members']
            published_paths = {checked_resource_path(root, root / member['path']) for member in members}
            for path in _plain_files(root, lambda: False):
                if path.name.casefold() in ('deploy_manifest.json', '.is_missing_content'):
                    continue
                if path not in published_paths:
                    raise CloudError('本地存在未入库的源文件，已保留本地资产。')
            planned = {}
            for member in members:
                path = checked_resource_path(root, root / member['path'])
                if path.is_file():
                    stamp = _file_stamp(path)
                    if hashes(path)[1] != member['sha256'] or stamp != _file_stamp(path):
                        raise CloudError('源文件与云端资产不一致，保留本地内容。')
                    planned[path] = stamp
            for path, stamp in planned.items():
                assert_mutation_allowed(path)
                if _file_stamp(path) != stamp:
                    raise CloudError('清理中发现源文件发生变化，停止清理。')
                path.unlink()
            return len(planned)

    def _publish_folder(self, row, game, mod, current, *, replace_index=False, source_digest=None):
        identity = row['internal_id']
        assert_mutation_allowed(self.root)
        staging = self.root / 'upload'
        staging.mkdir(parents=True, exist_ok=True)
        sealed = build_archive(mod, staging, uuid4().hex, game_key=game, source_revision=mod.fingerprint)
        try:
            with self.repository(current['binding'] if current else None) as remote:
                adopted = None
                if current is None:
                    adopted = remote.reuse_verified_current(
                        game, identity, sha256=sealed.archive_sha256, size=sealed.archive_bytes,
                        archive_format='managed',
                    )
                blob = adopted['asset'] if adopted else remote.publish_blob(
                    game, identity, sealed.path, existing_backup=True
                )
                previous = current['manifest']['asset'] if current else {}
                if adopted:
                    asset = blob
                elif previous.get('format') == 'managed' and previous['sha256'] == blob['sha256']:
                    asset = previous
                else:
                    asset = dict(blob, format='managed', archive_manifest=sealed.manifest)
                if source_digest:
                    asset = dict(asset, source_digest=source_digest)
                bundle = ModFilesBundle.from_json(mod.bundle.to_json())
                if not bundle.files and mod.archives and row['platform'].casefold() != 'steam':
                    from services.importers.source_files import build_archive_source_entries

                    bundle.files = build_archive_source_entries(
                        [{'archive_name': Path(path).name, 'path': path}
                         for path, _ in sorted(mod.archives.values())],
                        source_type=row['platform'],
                    )
                    for item in bundle.files:
                        item.set_selection(True)
                for item in bundle.files:
                    portable = portable_entry(item, mod.managed)
                    for field in ('path', 'filename'):
                        setattr(item, field, portable[field])
                return self._publish(remote, row, game, asset, bundle, source_path=mod.managed,
                                     replace_index=replace_index or bundle.to_json() != row['mod_files'],
                                     initial_observed=adopted)
        finally:
            sealed.path.unlink(missing_ok=True)
            sealed.manifest_path.unlink(missing_ok=True)

    def sync_metadata(self, identity):
        with self.lock:
            current = self.recover(identity)
            if not current or not entry(self.db, identity)['metadata_pending']:
                return current
            row, game = self._identity(identity)
            bundle = ModFilesBundle.from_json(row['mod_files'])
            with self.repository(current['binding']) as remote:
                return self._publish(remote, row, game, current['manifest']['asset'], bundle)

    def note_cover_changed(self, identity):
        self._write("""
            UPDATE cloud_current_assets SET metadata_pending=1, metadata_revision=metadata_revision+1
            WHERE internal_id=? AND current_json IS NOT NULL
        """, (identity,))

    def _copy(self, identity, current, target):
        ref = current['manifest']['asset']
        if not DIGEST.fullmatch(ref['sha256']):
            raise CloudError('云端资产索引 SHA-256 无效。')
        root = checked_resource_path(self.root, self.root / 'downloads')
        root.mkdir(parents=True, exist_ok=True)
        file = checked_resource_path(self.root, root / (ref['sha256'] + '.zip'))
        if not file.exists() or hashes(file)[:2] != (ref['size'], ref['sha256']):
            partial = checked_resource_path(self.root, file.with_suffix('.part'))
            with self.repository(current['binding']) as remote:
                remote.fetch_current_blob(current['manifest']['game_key'], identity, ref, partial)
            if hashes(partial)[:2] != (ref['size'], ref['sha256']):
                raise CloudError('下载缓存的 SHA-256 校验失败。')
            os.replace(partial, file)
        try:
            os.utime(file, None)
        except OSError:
            pass
        self.prune_download_cache(limit=16 * 1024**3, protect=file)
        if ref['format'] == 'managed':
            target.parent.mkdir(parents=True, exist_ok=True)
            restore_archive(file, ref['archive_manifest'], target, expected_sha256=ref['sha256'])
        elif ref['format'] == 'original-zip':
            target.mkdir(parents=True)
            destination = checked_resource_path(target, target / Path(ref['name']).name)
            try:
                shutil.copyfile(file, destination)
            except Exception:
                destination.unlink(missing_ok=True)
                target.rmdir()
                raise
        else:
            raise CloudError('资产归档格式未知。')

    def prune_download_cache(self, *, limit, protect=None):
        with self.lock:
            root = checked_resource_path(self.root, self.root / 'downloads')
            if not root.is_dir():
                return
            candidates = []
            for path in root.glob('*.zip'):
                if not DIGEST.fullmatch(path.stem) or path.is_symlink():
                    continue
                checked_resource_path(root, path)
                stat = path.stat()
                candidates.append((stat.st_mtime_ns, stat.st_size, path))
            total = sum(size for _, size, _ in candidates)
            for _, size, path in sorted(candidates):
                if total <= limit:
                    break
                if path != protect:
                    assert_mutation_allowed(path)
                    try:
                        path.unlink()
                    except OSError:
                        continue
                    total -= size

    def deployment_source(self, identity):
        with self.lock:
            indexed = entry(self.db, identity)
            if not indexed or not indexed['current_json']:
                return None
            current = indexed['current_json']
            assert_mutation_allowed(self.root)
            digest = current['manifest']['asset']['sha256']
            row, _ = self._identity(identity)
            name = Path(row['last_known_path']).name if row['last_known_path'] else identity
            # Preserve the folder name used by deploy strategies and keep Windows
            # path headroom for archive members with long or nested names.
            slot = stable_key(identity, digest)[:28]
            target = checked_resource_path(self.root, self.root / 'deploy' / slot / name)
            ref = current['manifest']['asset']
            expected = ({item['path']: item['sha256'] for item in ref['archive_manifest']['members']}
                        if ref['format'] == 'managed' else {Path(ref['name']).name: digest})
            if target.exists():
                observed = self._fingerprint(target, self.deploy_observations.get(target))
                if self._digests(observed) == expected:
                    self.deploy_observations[target] = observed
                    return target
                assert_mutation_allowed(target)
                shutil.rmtree(target)
                self.deploy_observations.pop(target, None)
            if not target.exists():
                self._copy(identity, current, target)
            observed = self._fingerprint(target)
            if self._digests(observed) != expected:
                raise CloudError('临时部署文件与正式资产清单不一致。')
            self.deploy_observations[target] = observed
            return target

    def stream_deploy_source(self, identity, mod_id, on_stage=None):
        """Download one cloud archive into a system temp dir and delete it afterwards.

        The yielded folder contains game payload only. ``.info`` members are
        verified and then left out, so a deploy copy cannot write them.
        """
        from tempfile import mkdtemp

        from .archive_v2 import restore_scratch

        note = on_stage or (lambda _text: None)

        @contextmanager
        def _open():
            note("正在从云端下载归档...")
            workspace = Path(mkdtemp(prefix=f"smm_deploy_{mod_id}_"))
            try:
                with self.lock:
                    indexed = entry(self.db, identity)
                    if not indexed or not indexed["current_json"]:
                        raise CloudError("该 Mod 没有可部署的云端归档。")
                    current = indexed["current_json"]
                    ref = current["manifest"]["asset"]
                    if not str(ref.get("id") or "").strip() or not DIGEST.fullmatch(str(ref.get("sha256") or "")):
                        raise CloudError("云端归档缺少有效的文件标识。")
                    partial = workspace / "archive.zip.part"
                    with self.repository(current["binding"]) as remote:
                        remote.fetch_current_blob(
                            current["manifest"]["game_key"], identity, ref, partial,
                        )
                    if hashes(partial)[:2] != (ref["size"], ref["sha256"]):
                        raise CloudError("下载的云端归档 SHA-256 校验失败。")
                    archive = workspace / "archive.zip"
                    partial.replace(archive)
                    note("正在解压并校验...")
                    row, _ = self._identity(identity)
                    name = Path(row["last_known_path"]).name if row["last_known_path"] else identity
                    target = workspace / "payload" / name
                    target.parent.mkdir(parents=True, exist_ok=True)
                    if ref["format"] == "managed":
                        restore_scratch(
                            archive, ref["archive_manifest"], target,
                            expected_sha256=ref["sha256"], omit_metadata=True,
                        )
                    elif ref["format"] == "original-zip":
                        target.mkdir(parents=True)
                        shutil.copyfile(archive, target / Path(ref["name"]).name)
                    else:
                        raise CloudError("资产归档格式未知。")
                note("正在写入游戏目录...")
                yield target
            finally:
                shutil.rmtree(workspace, ignore_errors=True)

        return _open()

    def _workspace(self, identity):
        if canonical_uuid(identity) != identity:
            raise ValueError('无效的 Mod UUID。')
        return checked_resource_path(self.root, self.root / 'workspaces' / identity)

    def _fingerprint(self, path, known=None):
        known = known or {}
        found = {}
        for file in _plain_files(path, lambda: False):
            relative = file.relative_to(path).as_posix()
            stamp = list(_file_stamp(file))
            before = known.get(relative)
            sha256 = before[1] if before and before[0] == stamp else hashes(file)[1]
            if stamp != list(_file_stamp(file)):
                raise CloudError('文件仍在编辑，请保存后重试。')
            found[relative] = [stamp, sha256]
        return found

    @staticmethod
    def _digests(fingerprint):
        return {name: observation[1] for name, observation in fingerprint.items()}

    def open_workspace(self, identity):
        with self.lock:
            current = self.recover(identity)
            if not current:
                raise CloudError('该 Mod 尚未发布云端资产。')
            folder = self._workspace(identity)
            target = folder / 'files'
            assert_mutation_allowed(folder)
            if target.is_dir():
                return target
            self._copy(identity, current, target)
            baseline = self._fingerprint(target)
            (folder / 'base.json').write_bytes(json_bytes({
                'generation': current['manifest']['asset']['id'], 'files': baseline,
            }))
            return target

    def inspect_workspace(self, identity, *, full=False):
        with self.lock:
            folder = self._workspace(identity)
            path = folder / 'files'
            if not path.is_dir():
                self.observed.pop(identity, None)
                return None
            baseline = json.loads((folder / 'base.json').read_bytes())
            known = self.observed.get(identity, baseline['files'])
            observed = self._fingerprint(path, None if full else known)
            self.observed[identity] = observed
            return baseline, observed

    def observe_workspace(self, identity, *, full=False):
        inspected = self.inspect_workspace(identity, full=full)
        if not inspected:
            return ()
        baseline, found = inspected
        status = 'UPDATE_PENDING' if self._digests(baseline['files']) != self._digests(found) else 'WORKSPACE_OPEN'
        self._write("""
            UPDATE cloud_current_assets SET status=?
            WHERE internal_id=? AND current_json IS NOT NULL
                AND pending_json IS NULL AND status NOT IN ('SYNC_FAILED','UPLOADING')
                AND workshop_json IS NULL AND status<>?
        """, (status, identity, status))
        root = self._workspace(identity) / 'files'
        return tuple({str(root)} | {
            str(path) for name in found
            for path in (root / name, (root / name).parent)
        })

    def sync_workspace(self, identity):
        from tempfile import TemporaryDirectory
        from services.importers.source_files import build_archive_source_entries

        with self.lock:
            current = self.recover(identity)
            folder = self._workspace(identity)
            observed = self.inspect_workspace(identity, full=True)
            if not current or not observed:
                raise CloudError('没有打开的云端资产工作区。')
            baseline, files = observed
            if baseline['generation'] != current['manifest']['asset']['id']:
                raise CloudError('工作区基于上一个云端对象；保留编辑文件，请先解决内容冲突。')
            if self._digests(baseline['files']) == self._digests(files):
                return current
            if not files:
                raise CloudError('工作区为空，保留上一次发布的资产。')
            assert_mutation_allowed(folder, self.root)
            row, game = self._identity(identity)
            with TemporaryDirectory(prefix='snapshot-', dir=self.root) as temp:
                stage = Path(temp)
                for relative in files:
                    source = checked_resource_path(folder, folder / 'files' / relative)
                    destination = checked_resource_path(stage, stage / relative)
                    destination.parent.mkdir(parents=True, exist_ok=True)
                    shutil.copyfile(source, destination)
                if self._digests(self._fingerprint(stage)) != self._digests(files):
                    raise CloudError('工作区在建立快照时变化，请重试。')
                bundle = ModFilesBundle.from_json(row['mod_files'])
                from services.importers.archive import is_archive_path

                candidates = {name for name in files if is_archive_path(name)}
                registered = {item.path or item.filename for item in bundle.files}
                bundle.files = [item for item in bundle.files if (item.path or item.filename) not in baseline['files']
                                or (item.path or item.filename) in files]
                bundle.files.extend(build_archive_source_entries([
                    {'archive_name': Path(name).name, 'path': name}
                    for name in sorted(candidates - registered)
                ], source_type=row['platform']))
                archives = {item.id: (item.path, files[item.path][0][2])
                            for item in bundle.files if item.path in candidates}
                revision = hashlib.sha256(json_bytes(self._digests(files))).hexdigest()
                local = LocalMod(row, row['game_name'], stage, bundle, archives, [], not bool(archives), revision)
                published = self._publish_folder(row, game, local, current, replace_index=True)
            _, latest = self.inspect_workspace(identity, full=True)
            if self._digests(latest) == self._digests(files):
                # Explorer can still hold the directory. Retain it when Windows
                # refuses to rename or work continues during the upload.
                completed = folder.with_name('.completed-' + uuid4().hex)
                try:
                    folder.rename(completed)
                except OSError:
                    pass
                else:
                    self._mark_workspace_baseline(completed, published, files)
                    try:
                        if self._digests(self._fingerprint(completed / 'files')) == self._digests(files):
                            shutil.rmtree(completed)
                        else:
                            completed.rename(folder)
                    except OSError:
                        if not folder.exists() and completed.exists():
                            completed.rename(folder)
                    return published
            self._mark_workspace_baseline(folder, published, files)
            return published

    @staticmethod
    def _mark_workspace_baseline(folder, current, files):
        target = folder / 'base.json'
        pending = target.with_suffix('.part')
        pending.write_bytes(json_bytes({'generation': current['manifest']['asset']['id'], 'files': files}))
        pending.replace(target)

    def deployment_manifest_dir(self, identity, legacy=None, *, ensure=True):
        folder = checked_resource_path(
            Path(self.db.db_path).parent,
            Path(self.db.db_path).parent / 'asset-deployment' / identity,
        )
        if not ensure:
            return folder
        assert_mutation_allowed(folder)
        folder.mkdir(parents=True, exist_ok=True)
        if legacy:
            from services.deploy_rules.manifest import load_manifest, manifest_path_for, save_manifest

            if not manifest_path_for(folder).exists():
                row, _ = self._identity(identity)
                prior = load_manifest(Path(legacy), expected_mod_id=str(row['mod_id']))
                if prior:
                    save_manifest(folder, prior)
        return folder

    @contextmanager
    def metadata_workspace(self, identity):
        """Project metadata into a private folder without rebinding the payload path."""
        from services.info_sidecar import write_sidecar_for_mod
        from services.path_lifecycle import _folder_proves_mod_entity
        from .metadata_projection import projection_path, use_projection

        row, _ = self._identity(identity)
        indexed = entry(self.db, identity)
        if not indexed or not indexed['current_json']:
            raise CloudError('没有已提交的云端正式资产。')
        folder = projection_path(self.db, identity)
        assert_mutation_allowed(folder)
        folder.mkdir(parents=True, exist_ok=True)
        if not _folder_proves_mod_entity(folder, mod_id=str(row['mod_id']), db=self.db):
            if any(folder.iterdir()):
                raise PermissionError('元数据目录的身份不匹配。')
            if write_sidecar_for_mod(folder, row['mod_id'], db=self.db, sync_backup=False) is None:
                raise CloudError('无法初始化已发布 Mod 的元数据目录。')
        with use_projection(self.db, row['mod_id'], folder):
            yield folder

    def sync_backlog(self, *, limit=8):
        if not ensure(self.db):
            return
        with self.db._lock:
            pending = self.db._conn.execute("""
                SELECT internal_id, status FROM cloud_current_assets
                WHERE pending_json IS NOT NULL OR EXISTS (
                    SELECT 1 FROM json_each(cleanup_json)
                    WHERE NOT coalesce(json_extract(value,'$.referenced'),0)
                )
                    OR (current_json IS NOT NULL AND metadata_pending=1)
                    OR status='IMPORT_PENDING'
                    OR (current_json IS NOT NULL AND release_pending=1 AND status<>'SOURCE_RETAINED')
                ORDER BY CASE WHEN status='IMPORT_PENDING' THEN 0 ELSE 1 END, synced_at LIMIT ?
            """, (limit,)).fetchall()
        for row in pending:
            try:
                indexed = entry(self.db, row[0])
                if row['status'] == 'IMPORT_PENDING' or indexed['release_pending']:
                    self.complete_import(row[0])
                else:
                    self.sync_metadata(row[0])
            except (CloudError, OSError, ValueError) as exc:
                self.record_failure(row[0], exc)

    def enqueue_import(self, identity):
        row, _ = self._identity(identity)
        self._write("""
            INSERT INTO cloud_current_assets (internal_id, mod_id, status, release_pending)
            VALUES (?,?,'IMPORT_PENDING',1)
            ON CONFLICT(internal_id) DO UPDATE SET status='IMPORT_PENDING', error='',
                release_pending=1 WHERE current_json IS NULL AND pending_json IS NULL
        """, (identity, row['mod_id']))

    def complete_import(self, identity):
        """Resume cleanup independently of the already-committed publication."""
        from .repository_v2 import TransferBlocked
        from .google_drive import RetryUpload
        from .cloud_auth import CloudAuthRequired

        current = self.recover(identity)
        if not current:
            current = self.publish_managed(identity)
        if not entry(self.db, identity)['release_pending']:
            return current
        try:
            self.release_managed_source(identity)
        except (TransferBlocked, RetryUpload, CloudAuthRequired):
            raise
        except (CloudError, OSError, ValueError) as exc:
            self._write("""
                UPDATE cloud_current_assets SET status='SOURCE_RETAINED',error=?,release_pending=0
                WHERE internal_id=?
            """, (str(exc), identity))
            raise
        self._write("""
            UPDATE cloud_current_assets SET release_pending=0,status='CLOUD_SYNCED'
            WHERE internal_id=?
        """, (identity,))
        return current

    def record_failure(self, identity, error):
        row, _ = self._identity(identity)
        self._write("""
            INSERT INTO cloud_current_assets(internal_id,mod_id,status,error)
            VALUES (?,?,'SYNC_FAILED',?) ON CONFLICT(internal_id) DO UPDATE
                SET status=CASE WHEN status='SOURCE_RETAINED' THEN status ELSE 'SYNC_FAILED' END,
                    error=excluded.error
        """, (identity, row['mod_id'], str(error)))

    def restore_current(self, identity, target):
        with self.lock:
            self._identity(identity)
            indexed = entry(self.db, identity)
            if not indexed or not indexed['current_json']:
                raise CloudError('没有已提交的云端正式资产。')
            target = checked_resource_path(self.root, target)
            assert_mutation_allowed(target)
            self._copy(identity, indexed['current_json'], target)
            return target

    def _workshop_files(self, identity, source):
        root = Path(source)
        row, _ = self._identity(identity)
        if row['platform'].casefold() != 'steam' or not str(row['workspace_id']).isdecimal():
            raise ValueError('不是可验证的 Steam 创意工坊身份。')
        expected = ('content', str(row['app_id']), str(row['workspace_id']))
        if tuple(root.parts[-3:]) != expected or not root.is_dir():
            raise ValueError('Steam Workshop 来源与游戏或项目身份不一致。')
        files = self._fingerprint(checked_resource_path(root, root))
        if not files:
            raise ValueError('Steam Workshop 暂无有效文件。')
        return hashlib.sha256(json_bytes(self._digests(files))).hexdigest()

    @staticmethod
    def _workshop_baseline(prior):
        baseline = prior.get('source_digest')
        if baseline is None and prior.get('archive_manifest'):
            baseline = hashlib.sha256(json_bytes({
                item['path']: item['sha256'] for item in prior['archive_manifest']['members']
            })).hexdigest()
        return baseline

    def notice_workshop(self, identity, source):
        indexed = entry(self.db, identity)
        if not indexed or not indexed['current_json']:
            return False
        digest = self._workshop_files(identity, source)
        baseline = self._workshop_baseline(indexed['current_json']['manifest']['asset'])
        changed = digest != baseline
        self._write("""
            UPDATE cloud_current_assets SET status=?, workshop_json=?
            WHERE internal_id=? AND pending_json IS NULL
        """, ('UPDATE_PENDING' if changed else 'CLOUD_SYNCED',
              json.dumps({'path': str(source), 'digest': digest}) if changed else None, identity))
        return changed

    def sync_workshop(self, identity, source):
        with self.lock:
            current = self.recover(identity)
            row, game = self._identity(identity)
            digest = self._workshop_files(identity, source)
            if not current or digest == self._workshop_baseline(current['manifest']['asset']):
                return current
            # Workshop installations remain owned by Steam; the read snapshot
            # is independently checked by the existing full archive builder.
            from services.importers.source_files import build_steam_workshop_bundle
            root = Path(source)
            bundle = build_steam_workshop_bundle(root)
            local = LocalMod(row, row['game_name'], root, bundle, {}, [], True, digest)
            result = self._publish_folder(row, game, local, current, replace_index=True,
                                          source_digest=digest)
            self._write('UPDATE cloud_current_assets SET workshop_json=NULL WHERE internal_id=?', (identity,))
            self.notice_workshop(identity, root)
            return result
