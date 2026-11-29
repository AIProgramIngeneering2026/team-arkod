"""Проверка применения SQL-миграций к новой пустой SQLite-базе."""

import sqlite3

from arkod.infrastructure.sqlite_job_repository import SQLiteJobRepository


def test_migrations_apply_to_empty_database_and_are_repeatable(tmp_path):
    database = tmp_path / "fresh.sqlite"

    # Файла базы ещё нет: репозиторий должен создать его и применить миграции.
    assert not database.exists()
    repository = SQLiteJobRepository(database)
    try:
        versions = [
            row[0]
            for row in repository._connection.execute(
                "SELECT version FROM schema_migrations ORDER BY version"
            ).fetchall()
        ]
        assert versions == [1, 2]

        tables = {
            row[0]
            for row in repository._connection.execute(
                "SELECT name FROM sqlite_master WHERE type='table'"
            ).fetchall()
        }
        assert {"schema_migrations", "jobs", "idempotency_keys"} <= tables

        job_columns = {
            row[1]
            for row in repository._connection.execute("PRAGMA table_info(jobs)")
        }
        assert {
            "public_id", "created_at", "updated_at", "started_at", "finished_at"
        } <= job_columns
    finally:
        repository.close()

    # Повторное открытие не должно применять те же миграции повторно.
    repository = SQLiteJobRepository(database)
    try:
        versions_after_reopen = [
            row[0]
            for row in repository._connection.execute(
                "SELECT version FROM schema_migrations ORDER BY version"
            ).fetchall()
        ]
        assert versions_after_reopen == [1, 2]
    finally:
        repository.close()

    # База остаётся обычным SQLite-файлом, который открывается независимо.
    connection = sqlite3.connect(database)
    try:
        assert connection.execute("SELECT COUNT(*) FROM jobs").fetchone()[0] == 0
    finally:
        connection.close()
