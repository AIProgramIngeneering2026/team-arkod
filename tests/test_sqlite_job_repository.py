import pytest

from arkod.application.ports import IdempotencyConflict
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
    with pytest.raises(IdempotencyConflict):
        create(repository, params={"match_id": 456})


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
