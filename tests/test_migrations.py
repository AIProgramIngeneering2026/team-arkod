"""Проверка применения SQL-миграций к новой пустой SQLite-базе."""

import sqlite3
from contextlib import closing

from arkod.infrastructure.sqlite_job_repository import SQLiteJobRepository


def test_migrations_apply_to_empty_database_and_are_repeatable(tmp_path):
    database = tmp_path / "fresh.sqlite"

    with closing(sqlite3.connect(database)) as connection:
        assert connection.execute("SELECT name FROM sqlite_master").fetchall() == []

    SQLiteJobRepository(database).close()

    with closing(sqlite3.connect(database)) as connection:
        versions = [
            row[0]
            for row in connection.execute(
                "SELECT version FROM schema_migrations ORDER BY version"
            ).fetchall()
        ]
        assert versions == [1, 2, 3]

        tables = {
            row[0]
            for row in connection.execute(
                "SELECT name FROM sqlite_master WHERE type='table'"
            ).fetchall()
        }
        assert {"schema_migrations", "jobs", "idempotency_keys"} <= tables

        job_columns = {
            row[1]
            for row in connection.execute("PRAGMA table_info(jobs)")
        }
        assert {
            "public_id", "created_at", "updated_at", "started_at", "finished_at"
        } <= job_columns
        assert connection.execute("SELECT COUNT(*) FROM jobs").fetchone()[0] == 0

    # Повторное открытие не должно применять те же миграции повторно.
    SQLiteJobRepository(database).close()

    with closing(sqlite3.connect(database)) as connection:
        versions_after_reopen = [
            row[0]
            for row in connection.execute(
                "SELECT version FROM schema_migrations ORDER BY version"
            ).fetchall()
        ]
        assert versions_after_reopen == versions
