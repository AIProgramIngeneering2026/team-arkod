import sqlite3
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from threading import Barrier
from unittest.mock import Mock

import pytest

from arkod.application.ports import IdempotencyConflict, JobNotFound, StorageError
from arkod.domain.job import State
from arkod.infrastructure.sqlite_job_repository import SQLiteJobRepository


@pytest.fixture
def repository(tmp_path):
    migrations = tmp_path / "migrations"
    migrations.mkdir()
    source = (
        __import__("pathlib").Path(__file__).parents[1]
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


def test_job_and_key_survive_reopen(tmp_path):
    migration = __import__("pathlib").Path(__file__).parents[1] / "migrations"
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
    migration = __import__("pathlib").Path(__file__).parents[1] / "migrations"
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
