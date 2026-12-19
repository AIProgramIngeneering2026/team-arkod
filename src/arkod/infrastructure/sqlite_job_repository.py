"""SQLite implementation of the JobRepository port with versioned migrations."""
from __future__ import annotations

import json
import sqlite3
from contextlib import contextmanager

from datetime import UTC, datetime
from uuid import uuid4

from pathlib import Path
from threading import RLock
from time import monotonic, sleep
from typing import Any, Iterator

from arkod.application.ports import (
    IdempotencyConflict,
    JobNotFound,
    JobRecord,
    StorageError,
)
from arkod.domain.job import Job, State
from arkod.domain.tool.models import ToolError, ToolResult


_BUSY_TIMEOUT_SECONDS = 30


def _json(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def _datetime(value: str | None) -> datetime | None:
    return datetime.fromisoformat(value) if value else None


def _result_to_dict(result: ToolResult | None) -> dict[str, Any] | None:
    if result is None:
        return None
    return {
        "status": result.status,
        "data": result.data,
        "error": ({"code": result.error.code, "message": result.error.message}
                  if result.error else None),
        "meta": result.meta,
    }


def _result_from_dict(value: dict[str, Any] | None) -> ToolResult | None:
    if value is None:
        return None
    error = value.get("error")
    return ToolResult(
        status=value["status"],
        data=value.get("data"),
        error=ToolError(error["code"], error["message"]) if error else None,
        meta=value.get("meta", {}),
    )


class SQLiteJobRepository:
    """Thread-safe repository. Each mutation uses an SQLite transaction.

    The database connection is shared behind an RLock. The migration directory
    defaults to ``migrations/`` in the repository root; pass it explicitly when
    running from a different working/package layout.
    """

    def __init__(self, database_path: str | Path,
                 migrations_dir: str | Path | None = None):
        self.database_path = str(database_path)
        self.migrations_dir = Path(migrations_dir) if migrations_dir else (
            Path(__file__).resolve().parents[3] / "migrations"
        )
        if self.database_path != ":memory:":
            Path(self.database_path).parent.mkdir(parents=True, exist_ok=True)
        self._lock = RLock()
        connection = None
        try:
            connection = sqlite3.connect(
                self.database_path, timeout=_BUSY_TIMEOUT_SECONDS, autocommit=True,
                check_same_thread=False,
            )
            self._connection = connection
            connection.row_factory = sqlite3.Row
            connection.execute("PRAGMA foreign_keys = ON")
            if self.database_path != ":memory:":
                self._enable_wal()
            self.migrate()
        except sqlite3.Error as exc:
            if connection is not None:
                connection.close()
            raise StorageError("Не удалось открыть SQLite-хранилище") from exc
        except StorageError:
            self._connection.close()
            raise

    def _enable_wal(self) -> None:
        deadline = monotonic() + _BUSY_TIMEOUT_SECONDS
        while True:
            try:
                self._connection.execute("PRAGMA journal_mode = WAL").fetchone()
                return
            except sqlite3.OperationalError as exc:
                # Changing journal mode can return SQLITE_BUSY without waiting.
                remaining = deadline - monotonic()
                if exc.sqlite_errorcode != sqlite3.SQLITE_BUSY or remaining <= 0:
                    raise
                sleep(min(0.05, remaining))

    def close(self) -> None:
        with self._lock:
            self._connection.close()

    def ping(self) -> bool:
        try:
            with self._lock:
                self._connection.execute("SELECT 1 FROM jobs LIMIT 1").fetchone()
            return True
        except sqlite3.Error:
            return False

    @contextmanager
    def _write_transaction(self) -> Iterator[None]:
        with self._lock:
            self._connection.execute("BEGIN IMMEDIATE")
            try:
                yield
                self._connection.execute("COMMIT")
            except BaseException:
                if self._connection.in_transaction:
                    self._connection.execute("ROLLBACK")
                raise

    def migrate(self) -> None:
        """Apply each numbered SQL migration exactly once."""
        try:
            with self._write_transaction():
                self._connection.execute(
                    "CREATE TABLE IF NOT EXISTS schema_migrations "
                    "(version INTEGER PRIMARY KEY, applied_at TEXT NOT NULL "
                    "DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ','now')))"
                )
            files = sorted(self.migrations_dir.glob("[0-9][0-9][0-9][0-9]_*.sql"))
            for path in files:
                version = int(path.name.split("_", 1)[0])
                with self._write_transaction():
                    applied = self._connection.execute(
                        "SELECT 1 FROM schema_migrations WHERE version = ?", (version,)
                    ).fetchone()
                    if applied is not None:
                        continue
                    # With autocommit=True, executescript keeps the explicit transaction open.
                    self._connection.executescript(path.read_text(encoding="utf-8"))
                    self._connection.execute(
                        "INSERT INTO schema_migrations(version) VALUES (?)", (version,)
                    )
        except (sqlite3.Error, OSError, ValueError) as exc:
            raise StorageError("Не удалось применить миграции SQLite") from exc

    def _record(self, row: sqlite3.Row) -> JobRecord:
        job = Job(row["id"], row["operation"], json.loads(row["params_json"]))
        job.public_id = row["public_id"]
        job.created_at = _datetime(row["created_at"])
        job.updated_at = _datetime(row["updated_at"])
        job.started_at = _datetime(row["started_at"])
        job.finished_at = _datetime(row["finished_at"])
        job.state = State(row["status"])
        job.result = _result_from_dict(json.loads(row["result_json"]) if row["result_json"] else None)
        job.error_code = row["error_code"]
        job.error_message = row["error_message"]
        job.active_tools = row["active_tools"]
        return JobRecord(
            job=job,
            owner_id=row["owner_id"],
            correlation_id=row["correlation_id"],
            retry_at=_datetime(row["retry_at"]),
            quota_started_at=_datetime(row["quota_started_at"]),
            quota_wait_seconds=row["quota_wait_seconds"],
            execution_id=row["execution_id"],
        )

    def _select(self, job_id: int) -> JobRecord:
        row = self._connection.execute(
            "SELECT * FROM jobs WHERE id = ?", (job_id,)
        ).fetchone()
        if row is None:
            raise JobNotFound("Задача не найдена")
        return self._record(row)

    def create_or_get(self, *, owner_id: str, idempotency_key: str,
                      operation: str, params: dict[str, Any],
                      correlation_id: str) -> JobRecord:
        params_json = _json(params)
        try:
            with self._write_transaction():
                existing = self._connection.execute(
                    "SELECT k.job_id, k.operation, k.params_json, j.correlation_id, "
                    "j.public_id, j.created_at "
                    "FROM idempotency_keys k "
                    "JOIN jobs j ON j.id=k.job_id "
                    "WHERE k.owner_id=? AND k.key=?",
                    (owner_id, idempotency_key),
                ).fetchone()
                if existing:
                    if (existing["operation"], existing["params_json"]) != (
                        operation, params_json,
                    ):
                        raise IdempotencyConflict("Ключ уже использован с другими параметрами")
                    job = Job(
                        existing["job_id"],
                        existing["operation"],
                        json.loads(existing["params_json"]),
                    )
                    job.public_id = existing["public_id"]
                    job.created_at = _datetime(existing["created_at"])
                    job.updated_at = job.created_at

                    return JobRecord(
                        job=job,
                        owner_id=owner_id,
                        correlation_id=existing["correlation_id"],
                    )
                public_id = str(uuid4())
                now = datetime.now(UTC).isoformat()

                cursor = self._connection.execute(
                    "INSERT INTO jobs("
                    "owner_id, correlation_id, operation, params_json, status, "
                    "public_id, created_at, updated_at"
                    ") VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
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
                )
                job_id = cursor.lastrowid
                self._connection.execute(
                    "INSERT INTO idempotency_keys(owner_id,key,job_id,operation,params_json) "
                    "VALUES(?,?,?,?,?)",
                    (owner_id, idempotency_key, job_id, operation, params_json),
                )
                return self._select(job_id)
        except sqlite3.Error as exc:
            raise StorageError("Не удалось создать Job в SQLite") from exc

    def resolve_id(self, public_id: str, owner_id: str) -> int:
        try:
            with self._lock:
                row = self._connection.execute(
                    "SELECT id FROM jobs WHERE public_id = ? AND owner_id = ?",
                    (public_id, owner_id),
                ).fetchone()
        except sqlite3.Error as exc:
            raise StorageError("Не удалось прочитать задачу") from exc

        if row is None:
            raise JobNotFound("Задача не найдена")
        return row["id"]

    def get(self, job_id: int) -> JobRecord:
        try:
            with self._lock:
                return self._select(job_id)
        except JobNotFound:
            raise
        except (sqlite3.Error, ValueError, KeyError, TypeError) as exc:
            raise StorageError("Не удалось прочитать Job из SQLite") from exc

    def _save(self, record: JobRecord) -> None:
        job = record.job
        self._connection.execute(
            "UPDATE jobs SET status=?, params_json=?, result_json=?, error_code=?, "
            "error_message=?, active_tools=?, retry_at=?, quota_started_at=?, "
            "quota_wait_seconds=?, execution_id=?, updated_at=?, started_at=?, "
            "finished_at=? WHERE id=?",
            (
                job.state.value, _json(job.params),
                _json(_result_to_dict(job.result)) if job.result is not None else None,
                job.error_code, job.error_message, job.active_tools,
                record.retry_at.isoformat() if record.retry_at else None,
                record.quota_started_at.isoformat() if record.quota_started_at else None,
                record.quota_wait_seconds, record.execution_id,
                job.updated_at.isoformat(),
                job.started_at.isoformat() if job.started_at else None,
                job.finished_at.isoformat() if job.finished_at else None,
                job.id,
            ),
        )
        if self._connection.execute("SELECT changes()").fetchone()[0] != 1:
            raise JobNotFound("Задача не найдена")

    @contextmanager
    def transaction(self, job_id: int) -> Iterator[JobRecord]:
        try:
            with self._write_transaction():
                record = self._select(job_id)
                yield record
                self._save(record)
        except sqlite3.Error as exc:
            raise StorageError("Не удалось сохранить изменения Job") from exc

    def pending_ids(self) -> list[int]:
        try:
            with self._lock:
                rows = self._connection.execute(
                    "SELECT id FROM jobs WHERE status IN (?,?) ORDER BY id",
                    (State.CREATED.value, State.WAITING_QUOTA.value),
                ).fetchall()
                return [row[0] for row in rows]
        except sqlite3.Error as exc:
            raise StorageError("Не удалось получить ожидающие Job") from exc

    def running_ids(self) -> list[int]:
        try:
            with self._lock:
                rows = self._connection.execute(
                    "SELECT id FROM jobs WHERE status=? ORDER BY id",
                    (State.RUNNING.value,),
                ).fetchall()
                return [row[0] for row in rows]
        except sqlite3.Error as exc:
            raise StorageError("Не удалось получить выполняющиеся Job") from exc
