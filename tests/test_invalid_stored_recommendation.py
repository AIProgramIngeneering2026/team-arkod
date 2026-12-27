"""HTTP responses for valid JSON that does not match the stored recommendation schema."""
import sqlite3
from contextlib import closing
from datetime import UTC, datetime
from uuid import uuid4

import pytest

from tests.test_api_analysis_contract import completed_job
from tests.test_api_integration import assert_error_response


@pytest.mark.parametrize("operation", ["read_analysis", "record_decision"])
def test_invalid_stored_recommendation(api_client, completed_job, auth_headers, operation):
    repo = api_client.app.state.repository
    job_id = repo.resolve_id(completed_job.rsplit("/", 1)[1], "integration-test-user")
    attempt_id = repo.get(job_id).execution_id or "legacy"
    proposal_id = str(uuid4())
    with closing(sqlite3.connect(repo.database_path)) as db:
        with db:
            db.execute(
                """INSERT INTO proposals(id, job_id, attempt_id, created_at, recommendation)
                   VALUES (?, ?, ?, ?, '{}')""",
                (proposal_id, job_id, attempt_id, datetime.now(UTC).isoformat()),
            )

        if operation == "read_analysis":
            response = api_client.get(f"{completed_job}/analysis", headers=auth_headers)
        else:
            response = api_client.post(
                f"/api/v1/proposals/{proposal_id}/decision", headers=auth_headers,
                json={"choice": "accept", "comment": "Review match history"},
            )

        assert_error_response(response, 503, "SERVICE_UNAVAILABLE")
        decision = db.execute(
            "SELECT choice, comment, decided_at FROM proposals WHERE id=?", (proposal_id,)
        ).fetchone()
        assert decision == (None, None, None)
