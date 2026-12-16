"""Transfer jobs and idempotency keys from SQLite to PostgreSQL."""

import argparse
import os
import sqlite3
from contextlib import closing
from pathlib import Path

import psycopg
from psycopg import sql

from arkod.infrastructure.postgres_job_repository import PostgresJobRepository


JOB_COLUMNS = (
    "id", "owner_id", "correlation_id", "operation",
    "params_json", "status", "result_json",
    "error_code", "error_message", "active_tools",
    "retry_at", "quota_started_at", "quota_wait_seconds",
    "execution_id", "public_id", "created_at",
    "updated_at", "started_at", "finished_at",
)

KEY_COLUMNS = (
    "owner_id", "key", "job_id", "operation", "params_json",
)


def migrate(source: Path, database_url: str) -> tuple[int, int]:
    if not source.is_file():
        raise FileNotFoundError(source)

    PostgresJobRepository(database_url).close()

    uri = source.resolve().as_uri() + "?mode=ro"

    with closing(sqlite3.connect(uri, uri=True)) as sqlite:
        sqlite.execute("BEGIN")

        jobs = sqlite.execute(
            "SELECT " + ", ".join(JOB_COLUMNS) + " FROM jobs"
        ).fetchall()

        keys = sqlite.execute(
            "SELECT " + ", ".join(KEY_COLUMNS) + " FROM idempotency_keys"
        ).fetchall()

    with psycopg.connect(database_url) as postgres:
        postgres.execute(
            "LOCK TABLE jobs, idempotency_keys IN ACCESS EXCLUSIVE MODE"
        )

        existing = postgres.execute(
            "SELECT EXISTS(SELECT 1 FROM jobs)"
        ).fetchone()[0]

        if existing:
            raise RuntimeError(
                "Target database is not empty"
            )

        with postgres.cursor() as cursor:
            for table, columns, rows in (
                ("jobs", JOB_COLUMNS, jobs),
                ("idempotency_keys", KEY_COLUMNS, keys),
            ):
                query = sql.SQL(
                    "INSERT INTO {} ({}) VALUES ({})"
                ).format(
                    sql.Identifier(table),
                    sql.SQL(", ").join(map(sql.Identifier, columns)),
                    sql.SQL(", ").join(
                        sql.Placeholder() for _ in columns
                    ),
                )

                if rows:
                    cursor.executemany(query, rows)

        next_id = postgres.execute(
            "SELECT COALESCE(MAX(id), 0) + 1 FROM jobs"
        ).fetchone()[0]

        postgres.execute(
            sql.SQL(
                "ALTER TABLE jobs ALTER COLUMN id RESTART WITH {}"
            ).format(sql.Literal(next_id))
        )

        job_count = postgres.execute(
            "SELECT COUNT(*) FROM jobs"
        ).fetchone()[0]

        key_count = postgres.execute(
            "SELECT COUNT(*) FROM idempotency_keys"
        ).fetchone()[0]

        if job_count != len(jobs) or key_count != len(keys):
            raise RuntimeError("Migration verification failed")

    return job_count, key_count


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("source", type=Path)
    args = parser.parse_args()

    jobs, keys = migrate(
        args.source,
        os.environ["DATABASE_URL"],
    )

    print(f"Migrated jobs: {jobs}")
    print(f"Migrated idempotency keys: {keys}")
    print("MIGRATION COMPLETED")
