import sqlite3
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from pathlib import Path
from threading import Barrier
from unittest.mock import Mock

import pytest
from pydantic import ValidationError

from arkod.application.dispatcher import Dispatcher
from arkod.application.ports import IdempotencyConflict, JobNotFound, StorageError
from arkod.application.registry import Registry
from arkod.domain.job import State
from arkod.domain.tool import CompareTeams, PredictMatch
from arkod.infrastructure.sqlite_job_repository import SQLiteJobRepository


@pytest.fixture
def repository(tmp_path):
    migrations = tmp_path / "migrations"
    migrations.mkdir()
    source = (
        Path(__file__).parents[1]
        / "migrations" / "0001_jobs_and_idempotency.sql"
    )
    (migrations / source.name).write_text(source.read_text(encoding="utf-8"), encoding="utf-8")
    repo = SQLiteJobRepository(tmp_path / "jobs.sqlite", migrations)
    yield repo
    repo.close()


def create(repo, key="key-1234567890abc", params=None):
    return repo.create_or_get(
        owner_id="user-1", idempotency_key=key, operation="predict_outcome",
        params=params or {"match_id": 123}, correlation_id="req-1",
    )


def make_dispatcher(repo):
    registry = Registry()
    registry.register(CompareTeams())
    registry.register(PredictMatch())
    return Dispatcher(repo, registry, Mock())


def create_job(
    dispatcher, *, match_id=123, operation=CompareTeams.name, owner_id="user-1",
    correlation_id="req-1", **extra,
):
    return dispatcher.create(
        operation, {"match_id": match_id, **extra}, owner_id=owner_id,
        idempotency_key="key-1234567890abc", correlation_id=correlation_id,
    )


def test_create_replays_original_response_after_cancellation_and_reopen(tmp_path):
    database = tmp_path / "jobs.sqlite"
    with closing(SQLiteJobRepository(database)) as repo:
        dispatcher = make_dispatcher(repo)
        first = create_job(dispatcher)
        dispatcher.cancel(first.id, owner_id="user-1")

    with closing(SQLiteJobRepository(database)) as repo:
        dispatcher = make_dispatcher(repo)
        replay = create_job(dispatcher, correlation_id="req-retry")
        assert (replay.id, replay.operation, replay.params, replay.state) == (
            first.id, first.operation, first.params, first.state,
        )
        assert replay.result is None
        assert replay.error_code is None
        assert dispatcher.get(first.id, owner_id="user-1").state is State.CANCELLED
        assert repo._connection.execute("SELECT COUNT(*) FROM jobs").fetchone()[0] == 1


def test_parallel_create_uses_one_job_across_database_connections(tmp_path):
    database = tmp_path / "jobs.sqlite"
    both_ready = Barrier(2)

    def submit_create():
        with closing(SQLiteJobRepository(database)) as repo:
            dispatcher = make_dispatcher(repo)
            both_ready.wait(timeout=5)
            return create_job(dispatcher).id

    with ThreadPoolExecutor(max_workers=2) as pool:
        requests = [pool.submit(submit_create) for _ in range(2)]
        job_ids = [request.result() for request in requests]

    with closing(SQLiteJobRepository(database)) as repo:
        assert job_ids[0] == job_ids[1]
        assert repo.pending_ids() == [job_ids[0]]


@pytest.mark.parametrize("change", [{"match_id": 456}, {"operation": PredictMatch.name}])
def test_create_rejects_reused_key_with_changed_body(repository, change):
    dispatcher = make_dispatcher(repository)
    first = create_job(dispatcher)
    with pytest.raises(IdempotencyConflict) as error:
        create_job(dispatcher, **change)
    assert error.value.code == "IDEMPOTENCY_KEY_REUSED"
    assert create_job(dispatcher).id == first.id
    assert repository.pending_ids() == [first.id]


def test_job_access_and_idempotency_keys_are_scoped_to_owner(repository):
    dispatcher = make_dispatcher(repository)
    first = create_job(dispatcher)
    second = create_job(dispatcher, owner_id="user-2")
    assert first.id != second.id
    with pytest.raises(JobNotFound):
        dispatcher.get(first.id, owner_id="user-2")


@pytest.mark.parametrize("extra", [{"status": "done"}, {"price": 0}])
def test_create_rejects_job_state_and_price_in_request(repository, extra):
    dispatcher = make_dispatcher(repository)
    first = create_job(dispatcher)
    with pytest.raises(ValidationError) as error:
        create_job(dispatcher, **extra)
    assert error.value.errors()[0]["type"] == "extra_forbidden"
    assert dispatcher.get(first.id, owner_id="user-1").state is State.CREATED
    assert repository.pending_ids() == [first.id]


def test_job_and_key_survive_reopen(tmp_path):
    migration = Path(__file__).parents[1] / "migrations"
    db = tmp_path / "persistent.sqlite"
    repo = SQLiteJobRepository(db, migration)
    created = create(repo)
    repo.close()

    repo = SQLiteJobRepository(db, migration)
    loaded = repo.get(created.job.id)
    assert loaded.job.state is State.CREATED
    assert loaded.owner_id == "user-1"
    assert create(repo).job.id == created.job.id
    repo.close()


def test_same_key_different_body_conflicts(repository):
    create(repository)
    rollback_lock_states = []

    def trace(statement):
        if statement == "ROLLBACK":
            rollback_lock_states.append(repository._lock.locked())

    repository._connection.set_trace_callback(trace)
    with pytest.raises(IdempotencyConflict):
        create(repository, params={"match_id": 456})
    assert rollback_lock_states == [True]


def test_missing_job_does_not_leave_transaction_open(repository):
    with pytest.raises(JobNotFound):
        with repository.transaction(999):
            pytest.fail("Транзакция выдала отсутствующую Job")

    assert create(repository).job.state is State.CREATED


def test_transaction_rolls_back_on_exception(repository):
    created = create(repository)
    with pytest.raises(RuntimeError):
        with repository.transaction(created.job.id) as record:
            record.job.start()
            raise RuntimeError("rollback")
    assert repository.get(created.job.id).job.state is State.CREATED


def test_migration_is_applied_once(tmp_path):
    migration = Path(__file__).parents[1] / "migrations"
    db = tmp_path / "migration.sqlite"
    repo = SQLiteJobRepository(db, migration)
    repo.migrate()
    versions = repo._connection.execute("SELECT version FROM schema_migrations").fetchall()
    assert [row[0] for row in versions] == [1]
    repo.close()


def test_migration_keeps_write_lock_until_script_runs(repository, monkeypatch):
    migration = repository.migrations_dir / "0002_add_example.sql"
    migration.write_text("CREATE TABLE example (id INTEGER);", encoding="utf-8")

    connection = repository._connection
    with closing(sqlite3.connect(repository.database_path, timeout=0)) as other:
        def execute_script(script):
            with pytest.raises(sqlite3.OperationalError, match="database is locked"):
                other.execute("BEGIN IMMEDIATE")
            return connection.executescript(script)

        wrapped = Mock(wraps=connection)
        wrapped.executescript.side_effect = execute_script
        monkeypatch.setattr(repository, "_connection", wrapped)
        repository.migrate()
        repository.migrate()

        wrapped.executescript.assert_called_once()
        versions = other.execute("SELECT version FROM schema_migrations ORDER BY version")
        assert versions.fetchall() == [(1,), (2,)]


def test_failed_migration_can_be_retried(repository):
    migration = repository.migrations_dir / "0002_add_example.sql"
    migration.write_text(
        "CREATE TABLE example (id INTEGER); INSERT INTO missing VALUES (1);",
        encoding="utf-8",
    )
    with pytest.raises(StorageError):
        repository.migrate()

    migration.write_text("CREATE TABLE example (id INTEGER);", encoding="utf-8")
    repository.migrate()
    versions = repository._connection.execute(
        "SELECT version FROM schema_migrations ORDER BY version"
    ).fetchall()
    assert [row[0] for row in versions] == [1, 2]


def test_two_repositories_can_open_a_new_database(tmp_path):
    database = tmp_path / "jobs.sqlite"
    both_ready = Barrier(2)

    def open_database():
        both_ready.wait(timeout=5)
        with closing(SQLiteJobRepository(database)) as repo:
            return create(repo).job.id

    with ThreadPoolExecutor(max_workers=2) as executor:
        jobs = [executor.submit(open_database) for _ in range(2)]
        assert [job.result() for job in jobs] == [1, 1]
