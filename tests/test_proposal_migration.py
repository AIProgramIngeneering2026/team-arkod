"""Upgrade a completed v2 Job, record a decision, then restart the API."""
from pathlib import Path
from concurrent.futures import ThreadPoolExecutor
from threading import Barrier
from shutil import copyfile
from unittest.mock import Mock
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient

from arkod.api import main
from arkod.domain.analysis import Recommendation
from tests.test_api_integration import wait_for_completed_job
from tests.test_postgres_job_repository import postgres_url  # shared isolated schema fixture


@pytest.mark.parametrize("backend", ["sqlite", "postgres"])
def test_operator_decision_survives_upgrade_and_restart(
    backend, request, api_app, auth_headers, create_job_body, tmp_path, monkeypatch,
):
    migrations = Path(__file__).resolve().parents[1] / "migrations"
    repository_name = "SQLiteJobRepository"
    if backend == "postgres":
        monkeypatch.setenv("DATABASE_URL", request.getfixturevalue("postgres_url"))
        migrations /= "postgresql"
        repository_name = "PostgresJobRepository"

    old = tmp_path / "v2-migrations"
    old.mkdir()
    for path in sorted(migrations.glob("000[12]_*.sql")):
        copyfile(path, old / path.name)

    repository_type = getattr(main, repository_name)
    with monkeypatch.context() as legacy:
        legacy.setattr(main, repository_name, lambda address: repository_type(address, migrations_dir=old))
        with TestClient(api_app, headers=auth_headers) as client:
            response = client.post("/api/v1/jobs", json=create_job_body,
                                   headers={"Idempotency-Key": "legacy-proposal-test-01"})
            assert response.status_code == 202
            job_url = response.headers["Location"]
            wait_for_completed_job(client, job_url, auth_headers)
            result = client.get(job_url + "/result")
            assert result.status_code == 200
            original = result.json()

    analyzer = Mock()
    analyzer.analyze.return_value = Recommendation.model_validate({
        "action": "review_comparison", "reason": "Check match",
        "evidence": [{"field": "match_id", "value": 123}], "confidence": 1.0,
    })
    monkeypatch.setattr(api_app.state, "recommendation_analyzer", analyzer, raising=False)

    with TestClient(api_app, headers=auth_headers) as client:
        assert client.get(job_url + "/result").json() == original
        assert client.get(job_url + "/analysis").json()["proposal"] is None
        decision = {"choice": "accept", "comment": "Review match history"}
        assert client.post(f"/api/v1/proposals/{uuid4()}/decision", json=decision).status_code == 404
        response = client.post(job_url + "/analysis")
        assert response.status_code == 200
        proposal = response.json()["proposal"]
        assert proposal["status"] == "pending" and proposal["decision"] is None
        decision_url = f"/api/v1/proposals/{proposal['id']}/decision"
        assert client.post(decision_url, json=dict(decision, comment="   ")).status_code == 422
        barrier = Barrier(2)

        def submit(choice):
            barrier.wait(timeout=5)
            return client.post(decision_url, json=dict(decision, choice=choice))

        with ThreadPoolExecutor(max_workers=2) as pool:
            replies = list(pool.map(submit, ("accept", "reject")))
        assert sorted(reply.status_code for reply in replies) == [200, 409]
        response = next(reply for reply in replies if reply.status_code == 200)
        saved = response.json()
        decision["choice"] = saved["proposal"]["decision"]["choice"]
        opposite = "reject" if decision["choice"] == "accept" else "accept"
        assert saved["proposal"]["status"] == {"accept": "accepted", "reject": "rejected"}[decision["choice"]]
        assert saved["proposal"]["decision"]["decided_at"]
        assert saved["proposal"]["recommendation"] == proposal["recommendation"]

    with TestClient(api_app, headers=auth_headers) as client:
        assert client.get(job_url + "/analysis").json() == saved
        assert client.post(decision_url, json=decision).json() == saved
        for change in ({"choice": opposite}, {"comment": "Updated"}):
            response = client.post(decision_url, json=decision | change)
            assert response.status_code == 409
            assert response.json()["error"]["code"] == "DECISION_CONFLICT"
        assert client.get(job_url + "/analysis").json() == saved
        assert client.get(job_url + "/result").json() == original
    analyzer.analyze.assert_called_once()
