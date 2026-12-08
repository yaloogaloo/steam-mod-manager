import json
import sqlite3
from contextlib import closing
from pathlib import Path

from services.mutation_context import assert_mutation_allowed

DEFAULTS = {'automatic': False, 'metadata': True, 'light_theme': False}


class Queue:
    def __init__(self, data):
        self.path = Path(data) / 'cloud-queue.sqlite3'

    def connect(self):
        assert_mutation_allowed(self.path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        db = sqlite3.connect(self.path, timeout=4)
        db.row_factory = sqlite3.Row
        db.execute('''CREATE TABLE IF NOT EXISTS upload (
            account TEXT NOT NULL, asset_key TEXT NOT NULL, payload TEXT NOT NULL,
            status TEXT NOT NULL, file_id TEXT DEFAULT '', parent TEXT DEFAULT '',
            progress INTEGER DEFAULT 0, error TEXT DEFAULT '', PRIMARY KEY(account,asset_key)
        )''')
        db.execute('CREATE TABLE IF NOT EXISTS preference (name TEXT PRIMARY KEY, enabled INTEGER NOT NULL)')
        db.execute('CREATE TABLE IF NOT EXISTS observed_accounts (account TEXT PRIMARY KEY)')
        db.execute('''CREATE TABLE IF NOT EXISTS folders (
            account TEXT NOT NULL, file_id TEXT NOT NULL, marker TEXT NOT NULL, PRIMARY KEY(account,file_id)
        )''')
        db.execute('''CREATE TABLE IF NOT EXISTS observed (
            account TEXT NOT NULL, owner TEXT NOT NULL, revision TEXT NOT NULL, PRIMARY KEY(account,owner)
        )''')
        db.execute('CREATE INDEX IF NOT EXISTS upload_status ON upload(account,status)')
        return db

    def prefs(self, changes=None):
        with closing(self.connect()) as db, db:
            if changes:
                db.executemany('INSERT OR REPLACE INTO preference VALUES (?,?)',
                               [(key, int(bool(value))) for key, value in changes.items() if key in DEFAULTS])
            return dict(DEFAULTS, **{row['name']: bool(row['enabled']) for row in db.execute('SELECT * FROM preference')})

    def enroll(self, account, asset, *, active=True):
        self.enroll_all(account, [asset], active=active)

    def enroll_all(self, account, assets, *, active=True):
        with closing(self.connect()) as db, db:
            db.executemany('''INSERT INTO upload (account,asset_key,payload,status) VALUES (?,?,?,?)
                ON CONFLICT(account,asset_key) DO UPDATE SET payload=excluded.payload,
                status=CASE WHEN upload.status IN ('paused','uploading') THEN upload.status ELSE excluded.status END''',
                ((account, asset.key, json.dumps(vars(asset)), 'queued' if active else 'new') for asset in assets))

    def download(self, account, asset_key, payload):
        with closing(self.connect()) as db, db:
            db.execute('''INSERT INTO upload (account,asset_key,payload,status) VALUES (?,?,?,'queued')
                ON CONFLICT(account,asset_key) DO UPDATE SET status='queued', payload=excluded.payload, progress=0,error='' ''',
                (account, asset_key, json.dumps(payload)))

    def status(self, account, asset_key, **changes):
        with closing(self.connect()) as db, db:
            if changes:
                assignments = ','.join(f'{key}=?' for key in changes)
                db.execute(f'UPDATE upload SET {assignments} WHERE account=? AND asset_key=?',
                           (*changes.values(), account, asset_key))
            return db.execute('SELECT * FROM upload WHERE account=? AND asset_key=?',
                              (account, asset_key)).fetchone()

    def rows(self, account):
        with closing(self.connect()) as db:
            return list(db.execute('SELECT * FROM upload WHERE account=? ORDER BY rowid', (account,)))

    def next(self, account):
        with closing(self.connect()) as db:
            return db.execute("SELECT * FROM upload WHERE account=? AND status='queued' ORDER BY rowid LIMIT 1",
                              (account,)).fetchone()

    def download_size(self, account, asset_key, size):
        with closing(self.connect()) as db, db:
            db.execute("UPDATE upload SET payload=json_set(payload,'$.size',?) WHERE account=? AND asset_key=?",
                       (size, account, asset_key))

    def observe(self, account, revisions=None):
        with closing(self.connect()) as db, db:
            if revisions is not None:
                db.execute('INSERT OR IGNORE INTO observed_accounts VALUES (?)', (account,))
                db.execute('DELETE FROM observed WHERE account=?', (account,))
                db.executemany('INSERT INTO observed VALUES(?,?,?)',
                               ((account, owner, revision) for owner, revision in revisions.items()))
            if db.execute('SELECT 1 FROM observed_accounts WHERE account=?', (account,)).fetchone():
                return dict(db.execute('SELECT owner,revision FROM observed WHERE account=?', (account,)))
            return None

    def save_folders(self, account, folders):
        with closing(self.connect()) as db, db:
            db.execute('DELETE FROM folders WHERE account=?', (account,))
            db.executemany('INSERT INTO folders VALUES(?,?,?)',
                           ((account, file_id, marker) for file_id, marker in folders.items()))

    def staged_paths(self):
        with closing(self.connect()) as db:
            return {row[0] for row in db.execute("SELECT asset_key FROM upload WHERE status!='done'")}

    def reset(self, account):
        with closing(self.connect()) as db, db:
            db.execute("UPDATE upload SET status='queued' WHERE account=? AND status IN ('uploading','downloading')", (account,))
