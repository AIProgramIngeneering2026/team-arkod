"""Durable proposals. Both backends use the same conditional writes."""
import sqlite3
from contextlib import closing, contextmanager
from uuid import UUID

import psycopg
from psycopg.rows import dict_row
from pydantic import ValidationError

from arkod.application.analysis import DecisionConflict, ProposalNotFound
from arkod.application.ports import StorageError
from arkod.domain.analysis import OperatorDecision, Proposal, Recommendation


class SQLProposalRepository:
    def __init__(self, *, database_url=None, sqlite_path=None):
        self.database_url = database_url
        self.sqlite_path = sqlite_path
        if bool(database_url) == bool(sqlite_path):
            raise ValueError("Specify exactly one database")

    @contextmanager
    def _connection(self):
        try:
            if self.database_url:
                with psycopg.connect(self.database_url, row_factory=dict_row, connect_timeout=3) as db:
                    yield db
            else:
                with closing(sqlite3.connect(self.sqlite_path, timeout=30)) as db:
                    db.row_factory = sqlite3.Row
                    db.execute("PRAGMA foreign_keys=ON")
                    with db:
                        yield db
        except (sqlite3.Error, psycopg.Error) as exc:
            raise StorageError("Proposal storage unavailable") from exc

    def _execute(self, db, query, params):
        return db.execute(query.replace("?", "%s") if self.database_url else query, params)

    @staticmethod
    def _proposal(row):
        if row is None:
            return None
        try:
            return Proposal(
                id=row["id"], job_id=row["job_id"], attempt_id=row["attempt_id"],
                created_at=row["created_at"],
                recommendation=Recommendation.model_validate_json(row["recommendation"]),
                decision=OperatorDecision(choice=row["choice"], comment=row["comment"],
                                          decided_at=row["decided_at"]) if row["choice"] else None,
            )
        except ValidationError as exc:
            raise StorageError("Invalid stored proposal") from exc

    def get_for_attempt(self, job_id: int, attempt_id: str) -> Proposal | None:
        with self._connection() as db:
            return self._proposal(self._execute(db,
                "SELECT * FROM proposals WHERE job_id=? AND attempt_id=?",
                (job_id, attempt_id)).fetchone())

    def get_by_id(self, proposal_id: UUID) -> Proposal | None:
        with self._connection() as db:
            return self._proposal(self._execute(db, "SELECT * FROM proposals WHERE id=?",
                                                (str(proposal_id),)).fetchone())

    def save_or_get(self, proposal: Proposal) -> Proposal:
        with self._connection() as db:
            self._execute(db, """
                INSERT INTO proposals(id, job_id, attempt_id, created_at, recommendation)
                VALUES (?, ?, ?, ?, ?) ON CONFLICT(job_id, attempt_id) DO NOTHING
            """, (str(proposal.id), proposal.job_id, proposal.attempt_id,
                  proposal.created_at.isoformat(), proposal.recommendation.model_dump_json()))
            return self._proposal(self._execute(db,
                "SELECT * FROM proposals WHERE job_id=? AND attempt_id=?",
                (proposal.job_id, proposal.attempt_id)).fetchone())

    def record_decision(self, proposal_id: UUID, decision: OperatorDecision) -> Proposal:
        with self._connection() as db:
            self._execute(db, """
                UPDATE proposals SET choice=?, comment=?, decided_at=?
                WHERE id=? AND choice IS NULL
            """, (decision.choice, decision.comment, decision.decided_at.isoformat(), str(proposal_id)))
            saved = self._proposal(self._execute(db, "SELECT * FROM proposals WHERE id=?",
                                                 (str(proposal_id),)).fetchone())
            if saved is None:
                raise ProposalNotFound()
            if (saved.decision.choice, saved.decision.comment) != (decision.choice, decision.comment):
                raise DecisionConflict()
            return saved
