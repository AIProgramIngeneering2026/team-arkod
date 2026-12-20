"""PostgreSQL implementation of the JobRepository port."""

from __future__ import annotations

import json
from contextlib import contextmanager
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Iterator
from uuid import uuid4

import psycopg
from psycopg.rows import dict_row

from arkod.application.ports import (
    IdempotencyConflict,
    JobNotFound,
    JobRecord,
    StorageError,
)
from arkod.domain.job import Job, State
from arkod.domain.tool.models import ToolError, ToolResult


def _json(value: Any) -> str:
    return json.dumps(
        value,
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
    )


def _result_to_dict(
    result: ToolResult | None,
) -> dict[str, Any] | None:
    if result is None:
        return None

    return {
        "status": result.status,
        "data": result.data,
        "error": (
            {
                "code": result.error.code,
                "message": result.error.message,
            }
            if result.error
            else None
        ),
        "meta": result.meta,
    }


def _result_from_dict(
    value: dict[str, Any] | None,
) -> ToolResult | None:
    if value is None:
        return None

    error = value.get("error")

    return ToolResult(
        status=value["status"],
        data=value.get("data"),
        error=(
            ToolError(error["code"], error["message"])
            if error
            else None
        ),
        meta=value.get("meta", {}),
    )


class PostgresJobRepository:
    """PostgreSQL repository with versioned migrations."""

    def __init__(
        self,
        database_url: str,
        migrations_dir: str | Path | None = None,
    ):
        self._database_url = database_url

        self.migrations_dir = (
            Path(migrations_dir)
            if migrations_dir
            else Path(__file__).resolve().parents[3]
            / "migrations"
            / "postgresql"
        )

        self.migrate()

    @contextmanager
    def _connect(self) -> Iterator[psycopg.Connection]:
        try:
            with psycopg.connect(
                self._database_url,
                row_factory=dict_row,
                connect_timeout=3,
            ) as connection:
                yield connection

        except psycopg.Error as exc:
            raise StorageError(
                "Ошибка хранилища PostgreSQL"
            ) from exc

    def close(self) -> None:
        """Connections are closed after each operation."""

    def migrate(self) -> None:
        try:
            files = sorted(
                self.migrations_dir.glob(
                    "[0-9][0-9][0-9][0-9]_*.sql"
                )
            )

            if not files:
                raise StorageError(
                    "Миграции PostgreSQL не найдены"
                )

            with self._connect() as connection:
                connection.execute(
                    "SELECT pg_advisory_xact_lock(74001)"
                )

                connection.execute(
                    """
                    CREATE TABLE IF NOT EXISTS schema_migrations (
                        version INTEGER PRIMARY KEY,
                        applied_at TIMESTAMPTZ NOT NULL
                            DEFAULT CURRENT_TIMESTAMP
                    )
                    """
                )

                for path in files:
                    version = int(
                        path.name.split("_", 1)[0]
                    )

                    applied = connection.execute(
                        """
                        SELECT 1
                        FROM schema_migrations
                        WHERE version = %s
                        """,
                        (version,),
                    ).fetchone()

                    if applied is not None:
                        continue

                    connection.execute(
                        path.read_text(encoding="utf-8")
                    )

                    connection.execute(
                        """
                        INSERT INTO schema_migrations(version)
                        VALUES (%s)
                        """,
                        (version,),
                    )

        except (OSError, ValueError) as exc:
            raise StorageError(
                "Не удалось применить миграции PostgreSQL"
            ) from exc

    def ping(self) -> bool:
        try:
            with self._connect() as connection:
                connection.execute("SELECT 1 FROM jobs LIMIT 1").fetchone()
            return True

        except StorageError:
            return False
    def _record(self, row: dict[str, Any]) -> JobRecord:
        job = Job(
            row["id"],
            row["operation"],
            json.loads(row["params_json"]),
        )

        job.public_id = row["public_id"]
        job.created_at = row["created_at"]
        job.updated_at = row["updated_at"]
        job.started_at = row["started_at"]
        job.finished_at = row["finished_at"]
        job.state = State(row["status"])

        job.result = _result_from_dict(
            json.loads(row["result_json"])
            if row["result_json"]
            else None
        )

        job.error_code = row["error_code"]
        job.error_message = row["error_message"]
        job.active_tools = row["active_tools"]

        return JobRecord(
            job=job,
            owner_id=row["owner_id"],
            correlation_id=row["correlation_id"],
            retry_at=row["retry_at"],
            quota_started_at=row["quota_started_at"],
            quota_wait_seconds=row["quota_wait_seconds"],
            execution_id=row["execution_id"],
        )

    def _select(
        self,
        connection: psycopg.Connection,
        job_id: int,
        *,
        for_update: bool = False,
    ) -> JobRecord:
        query = "SELECT * FROM jobs WHERE id = %s"

        if for_update:
            query += " FOR UPDATE"

        row = connection.execute(
            query,
            (job_id,),
        ).fetchone()

        if row is None:
            raise JobNotFound("Задача не найдена")

        return self._record(row)

    def get(self, job_id: int) -> JobRecord:
        try:
            with self._connect() as connection:
                return self._select(connection, job_id)

        except (ValueError, KeyError, TypeError) as exc:
            raise StorageError(
                "Не удалось прочитать Job из PostgreSQL"
            ) from exc

    def resolve_id(self, public_id: str, owner_id: str) -> int:
        with self._connect() as connection:
            row = connection.execute(
                """
                SELECT id FROM jobs
                WHERE public_id = %s AND owner_id = %s
                """,
                (public_id, owner_id),
            ).fetchone()

        if row is None:
            raise JobNotFound("Задача не найдена")

        return row["id"]

    def create_or_get(
        self,
        *,
        owner_id: str,
        idempotency_key: str,
        operation: str,
        params: dict[str, Any],
        correlation_id: str,
    ) -> JobRecord:
        params_json = _json(params)

        with self._connect() as connection:
            connection.execute(
                "SELECT pg_advisory_xact_lock(hashtext(%s), hashtext(%s))",
                (owner_id, idempotency_key),
            )

            existing = connection.execute(
                """
                SELECT k.job_id, k.operation, k.params_json,
                       j.correlation_id, j.public_id, j.created_at
                FROM idempotency_keys k
                JOIN jobs j ON j.id = k.job_id
                WHERE k.owner_id = %s AND k.key = %s
                """,
                (owner_id, idempotency_key),
            ).fetchone()

            if existing is not None:
                if (
                    existing["operation"] != operation
                    or existing["params_json"] != params_json
                ):
                    raise IdempotencyConflict(
                        "Ключ уже использован с другими параметрами"
                    )

                job = Job(
                    existing["job_id"],
                    existing["operation"],
                    json.loads(existing["params_json"]),
                )

                job.public_id = existing["public_id"]
                job.created_at = existing["created_at"]
                job.updated_at = job.created_at

                return JobRecord(
                    job=job,
                    owner_id=owner_id,
                    correlation_id=existing["correlation_id"],
                )

            public_id = str(uuid4())
            now = datetime.now(UTC)

            row = connection.execute(
                """
                INSERT INTO jobs (
                    owner_id, correlation_id, operation,
                    params_json, status, public_id,
                    created_at, updated_at
                )
                VALUES (%s, %s, %s, %s, %s, %s, %s, %s)
                RETURNING id
                """,
                (
                    owner_id,
                    correlation_id,
                    operation,
                    params_json,
                    State.CREATED.value,
                    public_id,
                    now,
                    now,
                ),
            ).fetchone()

            job_id = row["id"]

            connection.execute(
                """
                INSERT INTO idempotency_keys (
                    owner_id, key, job_id, operation, params_json
                )
                VALUES (%s, %s, %s, %s, %s)
                """,
                (
                    owner_id,
                    idempotency_key,
                    job_id,
                    operation,
                    params_json,
                ),
            )

            return self._select(connection, job_id)

    def _save(
        self,
        connection: psycopg.Connection,
        record: JobRecord,
    ) -> None:
        job = record.job

        cursor = connection.execute(
            """
            UPDATE jobs
            SET status = %s,
                params_json = %s,
                result_json = %s,
                error_code = %s,
                error_message = %s,
                active_tools = %s,
                retry_at = %s,
                quota_started_at = %s,
                quota_wait_seconds = %s,
                execution_id = %s,
                updated_at = %s,
                started_at = %s,
                finished_at = %s
            WHERE id = %s
            """,
            (
                job.state.value,
                _json(job.params),
                _json(_result_to_dict(job.result))
                if job.result is not None else None,
                job.error_code,
                job.error_message,
                job.active_tools,
                record.retry_at,
                record.quota_started_at,
                record.quota_wait_seconds,
                record.execution_id,
                job.updated_at,
                job.started_at,
                job.finished_at,
                job.id,
            ),
        )

        if cursor.rowcount != 1:
            raise JobNotFound("Задача не найдена")

    @contextmanager
    def transaction(
        self,
        job_id: int,
    ) -> Iterator[JobRecord]:
        with self._connect() as connection:
            record = self._select(
                connection,
                job_id,
                for_update=True,
            )

            yield record

            self._save(connection, record)

    def pending_ids(self) -> list[int]:
        with self._connect() as connection:
            rows = connection.execute(
                """
                SELECT id
                FROM jobs
                WHERE status IN (%s, %s)
                ORDER BY id
                """,
                (
                    State.CREATED.value,
                    State.WAITING_QUOTA.value,
                ),
            ).fetchall()

            return [row["id"] for row in rows]

    def running_ids(self) -> list[int]:
        with self._connect() as connection:
            rows = connection.execute(
                """
                SELECT id
                FROM jobs
                WHERE status = %s
                ORDER BY id
                """,
                (State.RUNNING.value,),
            ).fetchall()

            return [row["id"] for row in rows]
