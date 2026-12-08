"""Real Drive acceptance with synthetic Mods and a separate cloud namespace."""
from contextlib import closing
from pathlib import Path
from tempfile import TemporaryDirectory
from uuid import uuid4
from zipfile import ZipFile

from core.db_manager import DatabaseManager
from core.game_info import GameInfo
from core.mod_platform import ModFileEntry, ModFilesBundle
from services.business_resources import BusinessResources
from services.mutation_context import assert_mutation_allowed

from .assets import inventory, prepare_mod, stable_key
from .google_drive import CHUNK, hashes
from .queue import Queue
from .recovery import materialize_mod, read_mod_manifest, restore_mod, restore_snapshot, snapshot
from .repository import Repository
from .session import open_drive


def run_diagnostic(controller):
    assert_mutation_allowed(controller.work)
    controller.work.mkdir(parents=True, exist_ok=True)
    namespace = 'diagnostic'
    with TemporaryDirectory(dir=controller.work) as directory:
        root = Path(directory)
        original, recovered = root / 'original', root / 'recovered'
        game = 480
        uid = str(uuid4())
        mod = original / 'mod' / 'Example Game' / 'Synthetic multi-file Mod'
        mod.mkdir(parents=True)
        filenames = ['Synthetic-A.zip', 'Synthetic-B.zip']
        for name in filenames:
            with ZipFile(mod / name, 'x') as archive:
                archive.writestr('synthetic.txt', name.encode() * (CHUNK // len(name) + 100))
        db_file = original / 'data' / 'mod_manager.db'
        recovery_db = recovered / 'data' / 'mod_manager.db'
        with closing(DatabaseManager(db_file)) as database, closing(DatabaseManager(recovery_db)) as fresh:
            database.upsert_game(GameInfo(game, 'Example Game'))
            entries = ModFilesBundle([ModFileEntry(filename=name, path=name) for name in filenames])
            with database._lock, database._conn:
                database._conn.execute(
                    "INSERT INTO mods (app_id,title,platform,source_type,internal_id,last_known_path,mod_files,updated_at) "
                    "VALUES (?,?, 'other','other',?,?,?,datetime('now'))",
                    (game, mod.name, uid, str(mod), entries.to_json()),
                )
            data = root / 'diagnostic-data'
            queue = Queue(data)
            drive = open_drive(controller.vault, cancelled=controller._cancelled, namespace=namespace)
            resources = BusinessResources(original, database)
            try:
                account = stable_key(namespace, drive.about()['user']['permissionId'])
                publisher = Repository(drive, controller.vault, queue, account)
                publisher.discover()
                local_inventory = inventory(database, original / 'mod', cancelled=controller._cancelled)
                assets = prepare_mod(local_inventory[0], root, database, cancelled=controller._cancelled)
                assets.append(snapshot(resources, root, controller._cancelled))
                queue.enroll_all(account, assets)
                for asset in assets:
                    publisher.publish(asset)
                # Forget all local Drive mappings and rediscover using the same SMM OAuth client.
                reader = Repository(drive, controller.vault, queue, account)
                reader.discover()
                mod_asset = assets[-2]
                manifest_file = root / 'downloaded-mod.json'
                props = reader.fetch(reader.objects[mod_asset.key]['id'], manifest_file)
                manifest = read_mod_manifest(manifest_file, props)
                stage = materialize_mod(manifest, reader, root, controller._cancelled)
                destination = restore_mod(BusinessResources(recovered, fresh), manifest, stage,
                                          controller._cancelled)
                proof = {}
                for name in filenames:
                    source = hashes(mod / name, controller._cancelled)
                    if hashes(destination / name, controller._cancelled) != source:
                        raise RuntimeError('Synthetic restore hash mismatch')
                    proof[name] = source[1]
                snapshot_file = root / 'downloaded-snapshot.zip'
                reader.fetch(reader.objects[assets[-1].key]['id'], snapshot_file)
                restore_snapshot(snapshot_file, root / 'database-preflight', fresh, controller._cancelled)
                if len(fresh.get_mod_files(fresh.find_mod_by_internal_id(uid)).files) != len(filenames):
                    raise RuntimeError('Synthetic restore file mapping mismatch')
                return {'state': 'passed', 'hashes': proof, 'snapshot_sha256': assets[-1].sha}
            finally:
                drive.session.close()

