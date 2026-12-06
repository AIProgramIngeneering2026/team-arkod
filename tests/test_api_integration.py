"""Сквозные проверки API, единого формата ошибок и идемпотентности."""

import sqlite3
from contextlib import closing
from time import monotonic, sleep


MISSING_JOB_PATH = "/api/v1/jobs/00000000-0000-4000-8000-000000000001"


def wait_for_completed_job(client, location, headers):
    deadline = monotonic() + 10
    while True:
        response = client.get(location, headers=headers)
        assert response.status_code == 200
        job = response.json()
        if job["status"] == "done":
            return job
        assert job["status"] in {"created", "running"}, job
        assert monotonic() < deadline, job
        sleep(0.05)


def count_jobs(tmp_path):
    with closing(sqlite3.connect(tmp_path / "var" / "jobs.sqlite")) as connection:
        return connection.execute("SELECT COUNT(*) FROM jobs").fetchone()[0]


def assert_error_response(response, status_code: int, code: str):
    assert response.status_code == status_code
    body = response.json()
    assert set(body) == {"error"}
    error = body["error"]
    assert set(error) == {"code", "message", "details", "request_id"}
    assert error["code"] == code
    assert isinstance(error["message"], str) and error["message"]
    assert isinstance(error["details"], list)
    assert isinstance(error["request_id"], str) and error["request_id"]
    for detail in error["details"]:
        assert set(detail) == {"field", "message"}
        assert isinstance(detail["field"], str) and detail["field"]
        assert isinstance(detail["message"], str) and detail["message"]
    # Внешние детали реализации не должны попадать в HTTP-ответ.
    serialized = str(body).lower()
    assert "traceback" not in serialized
    assert "sqlite" not in serialized
    assert "select " not in serialized


def test_job_full_lifecycle_through_http_api(
    api_client, auth_headers, create_job_body
):
    created = api_client.post(
        "/api/v1/jobs",
        json=create_job_body,
        headers={**auth_headers, "Idempotency-Key": "lifecycle-key-0001"},
    )
    assert created.status_code == 202
    initial_job = created.json()
    job_id = initial_job["id"]
    location = created.headers["location"]
    assert location == f"/api/v1/jobs/{job_id}"
    assert initial_job["status"] == "created"

    completed_job = wait_for_completed_job(api_client, location, auth_headers)
    assert completed_job["id"] == job_id
    assert completed_job["finished_at"]

    result = api_client.get(f"{location}/result", headers=auth_headers)
    assert result.status_code == 200
    payload = result.json()
    assert payload["job_id"] == job_id
    assert payload["operation"] == "compare_teams"
    assert payload["match_id"] == create_job_body["match_id"]
    assert payload["generated_at"] == completed_job["finished_at"]
    assert payload["data"] == {
        "home_team": "Home",
        "away_team": "Away",
        "metrics": [
            {"name": "matches", "home_value": 10, "away_value": 10},
            {"name": "wins", "home_value": 10, "away_value": 0},
            {"name": "draws", "home_value": 0, "away_value": 0},
            {"name": "losses", "home_value": 0, "away_value": 10},
            {"name": "goals_for", "home_value": 20, "away_value": 10},
            {"name": "goals_against", "home_value": 10, "away_value": 20},
        ],
        "sample_size": 10,
    }


def test_get_job_without_token_returns_unauthorized_error(api_client):
    response = api_client.get(MISSING_JOB_PATH)

    assert_error_response(response, 401, "UNAUTHORIZED")
    assert response.headers["www-authenticate"] == "Bearer"


def test_create_job_with_invalid_match_id_returns_validation_error(
    api_client, auth_headers, create_job_body
):
    response = api_client.post(
        "/api/v1/jobs",
        json={**create_job_body, "match_id": 0},
        headers={**auth_headers, "Idempotency-Key": "validation-key-0001"},
    )

    assert_error_response(response, 422, "VALIDATION_ERROR")
    assert [detail["field"] for detail in response.json()["error"]["details"]] == [
        "match_id"
    ]


def test_get_job_with_unknown_id_returns_not_found_error(api_client, auth_headers):
    response = api_client.get(MISSING_JOB_PATH, headers=auth_headers)

    assert_error_response(response, 404, "NOT_FOUND")


def test_repeated_idempotency_key_after_completion_returns_original_response(
    api_client, auth_headers, create_job_body, tmp_path
):
    headers = {**auth_headers, "Idempotency-Key": "same-key-repeat-0001"}

    first = api_client.post("/api/v1/jobs", json=create_job_body, headers=headers)
    assert first.status_code == 202
    assert first.json()["status"] == "created"
    wait_for_completed_job(api_client, first.headers["location"], auth_headers)

    second = api_client.post("/api/v1/jobs", json=create_job_body, headers=headers)

    assert second.status_code == 202
    assert second.json() == first.json()
    assert second.headers["location"] == first.headers["location"]
    assert count_jobs(tmp_path) == 1


def test_reusing_idempotency_key_with_different_body_is_conflict(
    api_client, auth_headers, create_job_body, tmp_path
):
    headers = {**auth_headers, "Idempotency-Key": "conflict-key-repeat-0001"}

    first = api_client.post("/api/v1/jobs", json=create_job_body, headers=headers)
    changed_body = {**create_job_body, "match_id": 456}
    second = api_client.post("/api/v1/jobs", json=changed_body, headers=headers)

    assert first.status_code == 202
    assert_error_response(second, 409, "IDEMPOTENCY_KEY_REUSED")

    assert count_jobs(tmp_path) == 1
