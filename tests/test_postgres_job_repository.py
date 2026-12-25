"""Integration tests for PostgreSQL JobRepository."""

import os
from concurrent.futures import ThreadPoolExecutor
from uuid import uuid4

import psycopg
import pytest
from psycopg import sql
from psycopg.conninfo import make_conninfo

from arkod.application.ports import (
    IdempotencyConflict,
    JobNotFound,
)
from arkod.domain.job import State
from arkod.infrastructure.postgres_job_repository import PostgresJobRepository


@pytest.fixture
def postgres_url():
    url = os.getenv("TEST_DATABASE_URL")

    if not url:
        pytest.skip("TEST_DATABASE_URL is not configured")

    schema = "test_" + uuid4().hex

    with psycopg.connect(url) as connection:
        connection.execute(
            sql.SQL("CREATE SCHEMA {}").format(
                sql.Identifier(schema)
            )
        )

    try:
        yield make_conninfo(
            url,
            options=f"-csearch_path={schema}",
        )
    finally:
        with psycopg.connect(url) as connection:
            connection.execute(
                sql.SQL("DROP SCHEMA {} CASCADE").format(
                    sql.Identifier(schema)
                )
            )


@pytest.fixture
def repo(postgres_url):
    repository = PostgresJobRepository(postgres_url)
    yield repository
    repository.close()


def create_job(repo, key="test-key-00000001"):
    return repo.create_or_get(
        owner_id="test-user",
        idempotency_key=key,
        operation="compare_teams",
        params={"match_id": 123},
        correlation_id="test-correlation",
    )


def test_connection(repo):
    assert repo.ping() is True


def test_readiness_recovers_after_connection_failure(postgres_url, api_app, monkeypatch):
    from fastapi.testclient import TestClient

    monkeypatch.setenv("DATABASE_URL", postgres_url)
    with TestClient(api_app) as client:
        ready = client.get("/health/ready")
        assert ready.status_code == 200
        assert ready.json() == {"status": "ready"}

        def disconnected(*args, **kwargs):
            raise psycopg.OperationalError("connection unavailable")

        with monkeypatch.context() as outage:
            outage.setattr(psycopg, "connect", disconnected)
            ready = client.get("/health/ready")
            assert ready.status_code == 503
            assert ready.json() == {"status": "not_ready"}
            assert client.get("/health/live").status_code == 200

        ready = client.get("/health/ready")
        assert ready.status_code == 200
        assert ready.json() == {"status": "ready"}


def test_readiness_recovers_when_jobs_table_restored(postgres_url, api_app, monkeypatch):
    from fastapi.testclient import TestClient

    monkeypatch.setenv("DATABASE_URL", postgres_url)
    with TestClient(api_app) as client:
        assert client.get("/health/ready").status_code == 200

        with psycopg.connect(postgres_url) as connection:
            connection.execute("ALTER TABLE jobs RENAME TO jobs_unavailable")

        try:
            ready = client.get("/health/ready")
            assert ready.status_code == 503
            assert ready.json() == {"status": "not_ready"}
            assert client.get("/health/live").status_code == 200
        finally:
            with psycopg.connect(postgres_url) as connection:
                connection.execute("ALTER TABLE jobs_unavailable RENAME TO jobs")

        ready = client.get("/health/ready")
        assert ready.status_code == 200
        assert ready.json() == {"status": "ready"}


def test_migrations_repeatable(repo, postgres_url):
    repo.migrate()
    repo.migrate()

    with psycopg.connect(postgres_url) as connection:
        versions = connection.execute(
            "SELECT version FROM schema_migrations ORDER BY version"
        ).fetchall()

    assert versions == [(1,), (2,), (3,)]


def test_create_and_get(repo):
    record = create_job(repo)
    saved = repo.get(record.job.id)

    assert saved.job.id == record.job.id
    assert saved.job.public_id == record.job.public_id
    assert saved.job.state == State.CREATED
    assert saved.job.operation == "compare_teams"
    assert saved.job.params == {"match_id": 123}
    assert saved.owner_id == "test-user"
    assert saved.correlation_id == "test-correlation"


def test_resolve_id(repo):
    record = create_job(repo)

    assert repo.resolve_id(
        record.job.public_id,
        "test-user",
    ) == record.job.id


def test_foreign_owner(repo):
    record = create_job(repo)

    with pytest.raises(JobNotFound):
        repo.resolve_id(record.job.public_id, "another-user")


def test_missing_job(repo):
    with pytest.raises(JobNotFound):
        repo.get(999999)


def test_idempotency(repo):
    first = create_job(repo)
    second = create_job(repo)

    assert first.job.id == second.job.id
    assert first.job.public_id == second.job.public_id
    assert len(repo.pending_ids()) == 1


def test_idempotency_conflict(repo):
    create_job(repo)

    with pytest.raises(IdempotencyConflict):
        repo.create_or_get(
            owner_id="test-user",
            idempotency_key="test-key-00000001",
            operation="compare_teams",
            params={"match_id": 999},
            correlation_id="another-correlation",
        )


def test_concurrent_idempotency(repo):
    with ThreadPoolExecutor(max_workers=4) as executor:
        records = list(
            executor.map(
                lambda _: create_job(repo),
                range(8),
            )
        )

    assert len({record.job.id for record in records}) == 1
    assert len(repo.pending_ids()) == 1


def test_pending_and_running(repo):
    record = create_job(repo)
    job_id = record.job.id

    assert repo.pending_ids() == [job_id]
    assert repo.running_ids() == []

    with repo.transaction(job_id) as current:
        current.job.start()
        current.execution_id = "execution-001"

    assert repo.pending_ids() == []
    assert repo.running_ids() == [job_id]
    assert repo.get(job_id).execution_id == "execution-001"


def test_save_failure(repo):
    record = create_job(repo)

    with repo.transaction(record.job.id) as current:
        current.job.start()
        current.job.fail(
            "SOURCE_UNAVAILABLE",
            "Source unavailable",
        )

    saved = repo.get(record.job.id)

    assert saved.job.state == State.FAILED
    assert saved.job.error_code == "SOURCE_UNAVAILABLE"
    assert saved.job.error_message == "Source unavailable"
    assert saved.job.finished_at is not None


def test_cancel(repo):
    record = create_job(repo)

    with repo.transaction(record.job.id) as current:
        current.job.cancel()

    saved = repo.get(record.job.id)

    assert saved.job.state == State.CANCELLED
    assert saved.job.finished_at is not None


def test_transaction_rollback(repo):
    record = create_job(repo)

    with pytest.raises(RuntimeError):
        with repo.transaction(record.job.id) as current:
            current.job.start()
            raise RuntimeError("Rollback test")

    saved = repo.get(record.job.id)

    assert saved.job.state == State.CREATED


def test_persistence_after_restart(repo, postgres_url):
    record = create_job(repo)
    repo.close()

    reopened = PostgresJobRepository(postgres_url)

    try:
        saved = reopened.get(record.job.id)

        assert saved.job.public_id == record.job.public_id
        assert saved.owner_id == "test-user"
    finally:
        reopened.close()


def test_sqlite_to_postgres_migration(
    postgres_url,
    tmp_path,
    monkeypatch,
    api_app,
    auth_headers,
):
    from fastapi.testclient import TestClient

    from arkod.infrastructure.sqlite_job_repository import SQLiteJobRepository
    from scripts.migrate_sqlite_to_postgres import migrate

    source = tmp_path / "migration.sqlite"

    sqlite_repo = SQLiteJobRepository(source)

    try:
        record = sqlite_repo.create_or_get(
            owner_id="integration-test-user",
            idempotency_key="migration-key-0001",
            operation="compare_teams",
            params={"match_id": 123},
            correlation_id="migration-correlation-001",
        )

        with sqlite_repo.transaction(record.job.id) as current:
            current.job.cancel()

        original = sqlite_repo.get(record.job.id)

    finally:
        sqlite_repo.close()

    jobs_count, keys_count = migrate(
        source,
        postgres_url,
    )

    assert jobs_count == 1
    assert keys_count == 1

    monkeypatch.setenv("DATABASE_URL", postgres_url)

    with TestClient(api_app) as client:
        repository = api_app.state.repository

        assert isinstance(repository, PostgresJobRepository)

        saved = repository.get(original.job.id)

        assert saved.job.public_id == original.job.public_id
        assert saved.job.state == State.CANCELLED
        assert saved.job.params == original.job.params
        assert saved.owner_id == original.owner_id
        assert saved.correlation_id == original.correlation_id
        assert saved.job.created_at == original.job.created_at
        assert saved.job.finished_at == original.job.finished_at

        response = client.get(
            f"/api/v1/jobs/{original.job.public_id}",
            headers=auth_headers,
        )

        assert response.status_code == 200

        data = response.json()

        assert data["id"] == original.job.public_id
        assert data["operation"] == "compare_teams"
        assert data["match_id"] == 123
        assert data["status"] == "cancelled"

        repeated = repository.create_or_get(
            owner_id="integration-test-user",
            idempotency_key="migration-key-0001",
            operation="compare_teams",
            params={"match_id": 123},
            correlation_id="new-correlation",
        )

        assert repeated.job.id == original.job.id
        assert repeated.job.public_id == original.job.public_id
