"""Stage 1 uses real SQLite and OS locks, with synthetic worker results."""

from contextlib import closing, contextmanager
from hashlib import sha256
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
import time
import tracemalloc
from uuid import UUID, uuid4

import pytest

from core.db_manager import DatabaseManager
from core.game_info import GameInfo
from services.business_resources import BusinessResources
from services.cloud_backup.batch_store import BatchError
from services.cloud_backup.controller import Controller
from services.mutation_context import activate_test_context, reset_mutation_context


DIGEST = sha256(b"stage1 synthetic worker result").hexdigest()
PROJECT = Path(__file__).resolve().parents[1]


def _controller(root, db):
    return Controller(BusinessResources(root, db))


def _add_mods(db, rows):
    with db._lock, db._conn:
        db._conn.executemany("""
            INSERT INTO mods(mod_id,app_id,title,internal_id,updated_at) VALUES(?,?,'Synthetic',?,'')
        """, ((mid, app, str(uuid4())) for mid, app in rows))


@pytest.fixture
def world(tmp_path):
    root = tmp_path / "w"
    token = activate_test_context([tmp_path])
    try:
        with closing(DatabaseManager(root / "data/mod_manager.db")) as db:
            for app in (11, 22, -1, -2, 44):
                db.upsert_game(GameInfo(app, "Same display name"))
            _add_mods(db, [(101, 11), (102, 11), (103, 11), (201, 22), (301, -1), (401, 0)])
            yield root, db, _controller(root, db)
    finally:
        reset_mutation_context(token)


def _expect(code, call, *args, **kwargs):
    with pytest.raises(BatchError) as error:
        call(*args, **kwargs)
    assert error.value.code == code


def _verified(run, task):
    assert run.record_verified_task(task["task_id"], f"fixture:{task['task_id']}", DIGEST) == "COMPLETED"


def _complete_remaining(run):
    while (task := run.next_task()) is not None:
        _verified(run, task)
    return run.finish("fixture:manifest")


def test_game_identity_and_atomic_admission(world):
    _, db, controller = world
    store = controller.stage1_scheduler().store
    first = store.create("one", 11, "same", [103, 101, 101])
    assert store.create("one", 11, "same", [101, 103]) == first
    _expect("REQUEST_CONFLICT", store.create, "one", 11, "same", [102])
    assert [t["mod_id"] for t in store.tasks(first)] == [101, 103]
    assert store.batch(first)["game_key"] == "steam:11"
    _expect("MOD_GAME_MISMATCH", store.create, "one", 11, "mix", [101, 201])
    _expect("MOD_GAME_MISMATCH", store.create, "one", 11, "mix", [101, 401])
    _expect("MOD_GAME_MISMATCH", store.create, "one", 11, "mix", [101, 999])
    _expect("EMPTY_GAME", store.create, "one", 44, "empty")
    _expect("EMPTY_GAME", store.create, "one", 11, "empty", [])
    for app in (0, 99, "__other__", True):
        _expect("INVALID_GAME", store.create, "one", app, "invalid")
    with store.transaction() as conn:
        assert conn.execute("SELECT count(*) FROM backup_batches").fetchone()[0] == 1
        assert conn.execute("SELECT count(*) FROM backup_tasks").fetchone()[0] == 2

    custom = store.create("one", -1, "custom")
    key = store.batch(custom)["game_key"]
    uuid = key.removeprefix("custom:")
    assert str(UUID(uuid)) == uuid
    db.upsert_game(GameInfo(-1, "Renamed"))
    assert store.batch(store.create("one", -1, "renamed"))["game_key"] == key
    assert db._conn.execute("SELECT cloud_game_uuid FROM games WHERE app_id=-2").fetchone()[0] != uuid
    with pytest.raises(sqlite3.IntegrityError), db._conn:
        db._conn.execute("INSERT INTO games(app_id,updated_at,cloud_game_uuid) VALUES(-3,'',?)", (uuid,))
    with pytest.raises(sqlite3.IntegrityError), db._conn:
        db._conn.execute("UPDATE games SET cloud_game_uuid=? WHERE app_id=-1", (str(uuid4()),))
    with db._conn:
        db._conn.execute("""
            UPDATE mods SET internal_id=upper((SELECT internal_id FROM mods WHERE mod_id=101)) WHERE mod_id=201
        """)
    _expect("MOD_IDENTITY_CONFLICT", store.create, "one", 11, "duplicate")
    with db._conn:
        db._conn.execute("UPDATE mods SET internal_id='bogus' WHERE mod_id=201")
    _expect("MOD_IDENTITY_CONFLICT", store.create, "one", 22, "invalid-mod")


def test_transfer_and_source_change_are_rechecked_at_execution(world):
    _, db, controller = world
    scheduler = controller.stage1_scheduler()
    store = scheduler.store
    batch = store.create("one", 11, "changes")
    with db._conn:
        db._conn.execute("UPDATE mods SET app_id=22 WHERE mod_id=101")
        db._conn.execute("UPDATE mods SET mod_version='different' WHERE mod_id=102")
    with scheduler.claim_next("one") as run:
        task = run.next_task()
        assert task["mod_id"] == 103
        with db._conn:
            db._conn.execute("UPDATE mods SET app_id=22 WHERE mod_id=103")
        assert run.record_verified_task(task["task_id"], "fixture:moved", DIGEST) == "FAILED"
        assert run.next_task() is None
        assert run.finish() == "FAILED"
    assert [row["error_code"] for row in store.tasks(batch)] == [
        "MOD_GAME_MISMATCH", "SOURCE_CHANGED", "MOD_GAME_MISMATCH"
    ]
    assert {row["game_key"] for row in store.tasks(batch)} == {"steam:11"}


def test_independent_failure_retry_manifest_and_verified_skip(world):
    _, _, controller = world
    scheduler = controller.stage1_scheduler()
    store = scheduler.store
    first = store.create("one", 11, "first")
    with scheduler.claim_next("one") as run:
        task = run.next_task()
        assert task["mod_id"] == 101
        _expect("VERSION_REQUIRED", run.skip_verified_task, task["task_id"], "fixture:missing", DIGEST)
        assert run.fail_task(task["task_id"], "MISSING_RESOURCE") == "FAILED"
        _verified(run, run.next_task())
        _verified(run, run.next_task())
        assert run.next_task() is None
        _expect("MANIFEST_REQUIRED", run.finish)
        assert store.batch(first)["state"] == "RUNNING"
        assert run.finish("fixture:first-manifest") == "PARTIAL"
    done = store.tasks(first)[1:]
    store.resume("one", first, retry_failed=True)
    with scheduler.claim_next("one") as run:
        task = run.next_task()
        assert (task["mod_id"], task["attempt_count"]) == (101, 2)
        _verified(run, task)
        assert run.next_task() is None
        assert run.finish("fixture:retried-manifest") == "COMPLETED"
    assert store.tasks(first)[1:] == done
    version = store.tasks(first)[0]["version_ref"]

    second = store.create("one", 11, "skip", [101])
    with scheduler.claim_next("one") as run:
        task = run.next_task()
        _expect("VERSION_REQUIRED", run.skip_verified_task, task["task_id"], version, "0" * 64)
        _expect("VERSION_REQUIRED", run.skip_verified_task, task["task_id"], "fixture:wrong", DIGEST)
        assert run.skip_verified_task(task["task_id"], version, DIGEST) == "SKIPPED"
        assert run.finish("fixture:skip-manifest") == "COMPLETED"
    assert store.summary(second)["counts"] == {"SKIPPED": 1}
    store.create("other-account", 11, "no-cross-account-skip", [101])
    with scheduler.claim_next("other-account") as run:
        _expect("VERSION_REQUIRED", run.skip_verified_task, run.next_task()["task_id"], version, DIGEST)


def test_safe_pause_resume_cancel_block_and_account_switch(world):
    _, _, controller = world
    first = controller.stage1_scheduler()
    second = controller.stage1_scheduler()
    store = first.store
    batch = store.create("one", 11, "pause")
    next_batch = store.create("two", 22, "other")
    with first.claim_next("one") as run:
        task = run.next_task()
        store.request_stop("one", batch)
        assert store.batch(batch)["state"] == "PAUSING"
        assert second.claim_next("two") is None
        assert run.checkpoint("scan:window-21") is False
    assert store.tasks(batch)[0]["checkpoint"] == "scan:window-21"
    assert store.batch(batch)["state"] == "PAUSED"
    assert store.batch(next_batch)["state"] == "QUEUED"
    _expect("ACCOUNT_MISMATCH", store.resume, "two", batch)
    with second.claim_next("two") as current:
        assert _complete_remaining(current) == "COMPLETED"
    assert first.claim_next("one") is None
    store.resume("one", batch)
    with first.claim_next("one") as current:
        assert current.epoch != run.epoch
        resumed = current.next_task()
        assert resumed["task_id"] == task["task_id"] and resumed["checkpoint"] == "scan:window-21"
        _expect("STALE_EPOCH", store._result, run.epoch, task["task_id"], "MOD_FAILED")
        current.block("QUOTA_EXHAUSTED")
    assert store.batch(batch)["state"] == "BLOCKED"
    assert store.summary(batch)["counts"] == {"PAUSED": 1, "PENDING": 2}
    store.resume("one", batch)
    with first.claim_next("one") as current:
        current.next_task()
        store.request_stop("one", batch, cancel=True)
        store.request_stop("one", batch)
        assert current.next_task() is None
    assert store.batch(batch)["state"] == "CANCELLED"
    assert store.summary(batch)["counts"] == {"CANCELLED": 3}


def test_migration_snapshot_foreign_keys_and_v1_isolation(tmp_path):
    token = activate_test_context([tmp_path])
    root = tmp_path / "w"
    library = root / "data/mod_manager.db"
    library.parent.mkdir(parents=True)
    try:
        with closing(sqlite3.connect(library)) as conn, conn:
            conn.execute("""
                CREATE TABLE games (app_id INTEGER PRIMARY KEY,name TEXT,header_url TEXT,description TEXT,updated_at TEXT)
            """)
            conn.execute("INSERT INTO games VALUES(-1,'Old','','','')")
        with closing(DatabaseManager(library)) as db:
            old_uuid = db._conn.execute("SELECT cloud_game_uuid FROM games WHERE app_id=-1").fetchone()[0]
            assert UUID(old_uuid).version == 4
            controller = _controller(root, db)
            v1 = controller.queue
            v1.download("one", "legacy:item", {"id": "legacy-id"})
            v1.status("one", "legacy:item", status="done")
            original = sha256(v1.path.read_bytes()).hexdigest()
            assert not (controller.data / "scheduler-v2.sqlite3").exists()
            store = controller.stage1_scheduler().store
            _add_mods(db, [(301, -1)])
            batch = store.create("one", -1, "new")
            assert store.create("one", -1, "new") == batch
            with store.transaction() as conn:
                assert conn.execute("PRAGMA foreign_keys").fetchone()[0] == 1
                assert conn.execute("PRAGMA user_version").fetchone()[0] == 1
                assert conn.execute("PRAGMA journal_mode").fetchone()[0] == "wal"
                assert conn.execute("PRAGMA foreign_key_check").fetchall() == []
                assert conn.execute("SELECT 1 FROM sqlite_master WHERE name='upload'").fetchone() is None
            with pytest.raises(sqlite3.IntegrityError), store.transaction() as conn:
                conn.execute("UPDATE backup_tasks SET game_key='steam:77' WHERE batch_id=?", (batch,))
            assert store.tasks(batch)[0]["game_key"] == f"custom:{old_uuid}"
            assert v1.rows("one")[0]["status"] == "done"
            assert sha256(v1.path.read_bytes()).hexdigest() == original
            clone = tmp_path / "restored.sqlite3"
            with closing(sqlite3.connect(clone)) as dest:
                db._conn.backup(dest)
        for path in (library, clone):
            with closing(DatabaseManager(path)) as reopened:
                assert reopened._conn.execute(
                    "SELECT cloud_game_uuid FROM games WHERE app_id=-1"
                ).fetchone()[0] == old_uuid
        with closing(DatabaseManager(tmp_path / "independent.sqlite3")) as independent:
            independent.upsert_game(GameInfo(-1, "Old"))
            assert independent._conn.execute(
                "SELECT cloud_game_uuid FROM games WHERE app_id=-1"
            ).fetchone()[0] != old_uuid
    finally:
        reset_mutation_context(token)


def _publish(path, data):
    temporary = path.with_suffix(".new")
    temporary.write_text(json.dumps(data), encoding="utf-8")
    temporary.replace(path)


def _wait(path, timeout=15):
    deadline = time.monotonic() + timeout
    while not path.exists():
        if time.monotonic() >= deadline:
            raise AssertionError(f"worker signal not received: {path.name}")
        time.sleep(0.01)
    return json.loads(path.read_text(encoding="utf-8"))


@contextmanager
def _process(root, signal_dir, name, account, app):
    env = dict(os.environ, PYTHONPATH=str(PROJECT))
    with (signal_dir / f"{name}.stderr").open("w", encoding="utf-8") as errors:
        worker = subprocess.Popen([
            sys.executable, "-B", str(Path(__file__).resolve()), str(root), str(signal_dir),
            name, account, str(app),
        ], cwd=PROJECT, env=env, stderr=errors)
        try:
            yield worker
        finally:
            if worker.poll() is None:
                worker.kill()
            worker.wait(timeout=10)


def _child(root, signals, name, account, app):
    token = activate_test_context([root])
    try:
        with closing(DatabaseManager.open_existing(root / "data/mod_manager.db", read_only=False)) as db:
            scheduler = _controller(root, db).stage1_scheduler(lease_seconds=0.45)
            store = scheduler.store
            _publish(signals / f"{name}.ready", os.getpid())
            _wait(signals / "go")
            batch = store.create(account, app, name)
            begin = time.perf_counter_ns()
            run = scheduler.claim_next(account)
            _publish(signals / f"{name}.claim", {
                "batch": batch, "claimed": run is not None, "elapsed_ns": time.perf_counter_ns() - begin,
                "epoch": run.epoch if run else None,
            })
            if run is None:
                _wait(signals / "second")
                run = scheduler.claim_next(account)
                assert run is not None and run.batch_id == batch
            with run:
                task = run.next_task()
                run.heartbeat()
                run.checkpoint("scan:child-checkpoint")
                _publish(signals / f"{name}.started", task["task_id"])
                _wait(signals / f"{name}.release")
                _verified(run, task)
                assert _complete_remaining(run) == "COMPLETED"
    finally:
        reset_mutation_context(token)


@pytest.mark.parametrize("round_no", range(6))
def test_independent_runtime_processes_compete_for_one_slot(world, tmp_path, round_no):
    root, _, controller = world
    signals = tmp_path / "signals"
    signals.mkdir()
    store = controller.stage1_scheduler().store
    with _process(root, signals, "a", "account-a", 11) as a, _process(
        root, signals, "b", "account-b", 22
    ) as b:
        pids = [_wait(signals / f"{name}.ready") for name in ("a", "b")]
        assert len(set(pids + [os.getpid()])) == 3
        _publish(signals / "go", True)
        results = {name: _wait(signals / f"{name}.claim") for name in ("a", "b")}
        assert sum(item["claimed"] for item in results.values()) == 1
        winner, loser = sorted(results, key=lambda name: not results[name]["claimed"])
        _wait(signals / f"{winner}.started")
        assert not (signals / f"{loser}.started").exists()
        assert store.batch(results[loser]["batch"])["state"] == "QUEUED"
        assert not any(e["new_state"] == "RUNNING" for e in store.events(results[loser]["batch"]))
        _publish(signals / f"{winner}.release", True)
        owner, waiting = (a, b) if winner == "a" else (b, a)
        assert owner.wait(timeout=15) == 0
        _publish(signals / "second", True)
        _wait(signals / f"{loser}.started")
        _publish(signals / f"{loser}.release", True)
        assert waiting.wait(timeout=15) == 0
        winner_events, loser_events = [store.events(results[name]["batch"]) for name in (winner, loser)]
        assert winner_events[-1]["new_state"] == "COMPLETED"
        assert winner_events[-1]["event_id"] < next(e["event_id"] for e in loser_events if e["new_state"] == "RUNNING")
        print("slot-race", json.dumps({"round": round_no, "pids": pids, "winner": winner,
                                      "claim_ns": [r["elapsed_ns"] for r in results.values()]}))


def test_expired_live_worker_cannot_be_taken_over_but_killed_worker_can(world, tmp_path):
    root, db, controller = world
    signals = tmp_path / "signals"
    signals.mkdir()
    scheduler = controller.stage1_scheduler(lease_seconds=0.45)
    store = scheduler.store
    wait_batch = store.create("other", 22, "wait")
    with _process(root, signals, "crash", "one", 11) as child:
        _wait(signals / "crash.ready")
        _publish(signals / "go", True)
        claim = _wait(signals / "crash.claim")
        task_id = _wait(signals / "crash.started")
        with store.transaction() as conn:
            lease = conn.execute("SELECT lease_until FROM backup_execution_slot").fetchone()[0]
        time.sleep(max(0, lease - time.time()) + 0.08)
        assert scheduler.claim_next("other") is None
        assert store.batch(wait_batch)["state"] == "QUEUED"
        child.kill()
        assert child.wait(timeout=15) != 0
    # Fresh controller/SQLite connections after forced process termination.
    new_scheduler = _controller(root, db).stage1_scheduler(lease_seconds=0.45)
    with new_scheduler.claim_next("other") as run:
        assert run.batch_id == wait_batch
        assert store.batch(claim["batch"])["state"] == "PAUSED"
        assert store.batch(claim["batch"])["error_code"] == "WORKER_LOST"
        assert _complete_remaining(run) == "COMPLETED"
    store.resume("one", claim["batch"])
    with new_scheduler.claim_next("one") as run:
        assert run.epoch != claim["epoch"]
        task = run.next_task()
        assert task["task_id"] == task_id and task["checkpoint"] == "scan:child-checkpoint"
        _expect("STALE_EPOCH", store._result, claim["epoch"], task_id, "VERIFY_FAILED")
        _expect("STALE_EPOCH", store._heartbeat, claim["epoch"], 10)
        _expect("STALE_EPOCH", store._finish, claim["epoch"], "fixture:late")
        assert _complete_after_claim(run, task) == "COMPLETED"


def _complete_after_claim(run, task):
    _verified(run, task)
    return _complete_remaining(run)


@pytest.mark.parametrize("mod_count", [3000, 10000])
def test_metadata_scale(world, mod_count, monkeypatch):
    _, db, controller = world
    with db._conn:
        db._conn.executemany("INSERT INTO games(app_id,name,updated_at) VALUES(?,'Synthetic','')",
                             ((app,) for app in range(1000, 1305)))
    _add_mods(db, ((10_000 + n, 1000 if n < 1200 else 1001 + n % 304) for n in range(mod_count - 6)))
    scheduler = controller.stage1_scheduler()
    store = scheduler.store
    tracemalloc.start()
    try:
        measured = {}

        def measure(label, call):
            begin = time.perf_counter_ns()
            result = call()
            measured[label] = (time.perf_counter_ns() - begin) / 1_000_000
            return result

        with closing(store._connect()) as wal_anchor:
            wal_anchor.execute("SELECT count(*) FROM backup_batches").fetchone()
            wal_path = Path(str(store.path) + "-wal")
            measured["scheduler_db_start_bytes"] = store.path.stat().st_size
            measured["scheduler_wal_start_bytes"] = wal_path.stat().st_size
            for n in range(150):
                history = store.create("history", 11, f"history-{n}", [101])
                if n % 3 == 0:
                    store.request_stop("history", history, cancel=True)
                elif n % 3 == 1:
                    store.request_stop("history", history)
                else:
                    with scheduler.claim_next("history") as run:
                        assert _complete_remaining(run) == "COMPLETED"
            with db._lock:
                rows = measure("game_mod_query_ms", lambda: db._conn.execute(
                    "SELECT mod_id,internal_id FROM mods WHERE app_id=1000"
                ).fetchall())
            task_inserts = []
            original_connect = store._connect

            def trace(statement):
                if statement.lstrip().startswith("INSERT INTO backup_tasks("):
                    task_inserts.append(time.perf_counter_ns())
                elif statement == "COMMIT" and task_inserts:
                    measured["first_task_insert_to_commit_ms"] = (time.perf_counter_ns() - task_inserts[0]) / 1_000_000

            def traced_connect():
                conn = original_connect()
                conn.set_trace_callback(trace)
                return conn

            with monkeypatch.context() as patch:
                patch.setattr(store, "_connect", traced_connect)
                batch = measure("create_and_bulk_insert_ms", lambda: store.create("scale", 1000, "bulk"))
            assert len(task_inserts) == 1200
            assert len(rows) == 1200
            assert measure("status_query_ms", lambda: store.summary(batch))["counts"] == {"PENDING": 1200}
            with measure("claim_ms", lambda: scheduler.claim_next("scale")) as run:
                assert run.next_task()["mod_id"] == 10000
                assert measure("page_query_ms", lambda: len(store.tasks(batch, limit=100))) == 100
            assert store.summary(batch)["counts"] == {"PAUSED": 1, "PENDING": 1199}
            measured.update(
                mods=mod_count, games=310, history_batches=150, selected_mods=1200,
                canonical_db_bytes=db.db_path.stat().st_size,
                canonical_wal_bytes=Path(str(db.db_path) + "-wal").stat().st_size,
                scheduler_db_bytes=store.path.stat().st_size,
                scheduler_wal_bytes=wal_path.stat().st_size,
                python_allocations_peak_bytes=tracemalloc.get_traced_memory()[1],
            )
        try:
            import psutil
        except ImportError:
            measured["process_rss_bytes"] = None
        else:
            memory = psutil.Process().memory_info()
            measured["process_rss_bytes"] = memory.rss
            measured["process_lifetime_peak_wset_bytes"] = getattr(memory, "peak_wset", None)
        print("metadata-scale", json.dumps(measured, sort_keys=True))
    finally:
        tracemalloc.stop()


if __name__ == "__main__":
    _child(Path(sys.argv[1]), Path(sys.argv[2]), sys.argv[3], sys.argv[4], int(sys.argv[5]))
