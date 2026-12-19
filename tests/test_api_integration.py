"""Сквозные проверки API, единого формата ошибок и идемпотентности."""

import json
import sqlite3
from contextlib import closing
from datetime import UTC, datetime
from threading import Event
from time import monotonic, sleep

import pytest
from fastapi.testclient import TestClient

from arkod.application.ports import SnapshotError
from arkod.domain.job import State
from arkod.domain.tool import CompareTeams
from arkod.infrastructure.match_cache import CachedMatchData


MISSING_JOB_PATH = "/api/v1/jobs/00000000-0000-4000-8000-000000000001"


def wait_for_completed_job(client, location, headers, *, expected_status="done"):
    deadline = monotonic() + 10
    while True:
        response = client.get(location, headers=headers)
        assert response.status_code == 200
        job = response.json()
        if job["status"] == expected_status:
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
    assert error["request_id"] == response.headers["X-Correlation-ID"]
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


def test_completed_job_and_result_survive_app_restart(api_app, auth_headers, create_job_body):
    with TestClient(api_app) as client:
        created = client.post(
            "/api/v1/jobs",
            json=create_job_body,
            headers={**auth_headers, "Idempotency-Key": "restart-result-key"},
        )
        assert created.status_code == 202
        location = created.headers["location"]
        completed_job = wait_for_completed_job(client, location, auth_headers)
        result = client.get(f"{location}/result", headers=auth_headers)
        assert result.status_code == 200
        original_result = result.json()

    with TestClient(api_app) as restarted_client:
        job = restarted_client.get(location, headers=auth_headers)
        assert job.status_code == 200
        assert job.json() == completed_job
        result = restarted_client.get(f"{location}/result", headers=auth_headers)
        assert result.status_code == 200
        assert result.json() == original_result


@pytest.mark.parametrize("final_status", ["done", "failed"])
def test_job_correlation_in_event_log(
    api_app, auth_headers, create_job_body, event_log, monkeypatch, final_status,
):
    fake_secret = "fake-secret-that-must-not-be-logged"
    error_code = None
    if final_status == "failed":
        error_code = "SOURCE_UNAVAILABLE"

        def unavailable(*args):
            raise SnapshotError(error_code, fake_secret)

        monkeypatch.setattr(CachedMatchData, "get_snapshot", unavailable)

    with TestClient(api_app) as client:
        created = client.post(
            "/api/v1/jobs",
            json=create_job_body,
            headers={
                **auth_headers,
                "Idempotency-Key": fake_secret,
                "X-Correlation-ID": fake_secret,
            },
        )
        assert created.status_code == 202
        job_id = created.json()["id"]
        create_id = created.headers["X-Correlation-ID"]
        location = created.headers["Location"]
        wait_for_completed_job(client, location, auth_headers, expected_status=final_status)

        status = client.get(location, headers=auth_headers, params={"extra": fake_secret})
        assert status.status_code == 200
        assert status.json()["id"] == job_id
        assert status.json()["status"] == final_status
        if final_status == "failed":
            assert status.json()["error"]["code"] == error_code
            result = client.get(f"{location}/result", headers=auth_headers)
            assert_error_response(result, 409, "RESULT_UNAVAILABLE")
        status_id = status.headers["X-Correlation-ID"]
        assert status_id != create_id
        assert create_id != fake_secret

        invalid = client.post(
            "/api/v1/jobs",
            json={**create_job_body, "match_id": fake_secret},
            headers={**auth_headers, "Idempotency-Key": fake_secret},
        )
        assert_error_response(invalid, 422, "VALIDATION_ERROR")

    assert fake_secret not in event_log.text
    assert auth_headers["Authorization"].removeprefix("Bearer ") not in event_log.text
    events = [
        json.loads(record.getMessage())
        for record in event_log.records
        if record.name == "arkod.events"
    ]

    http_events = {
        event["correlation_id"]: event
        for event in events
        if event["event"] == "http_request"
    }
    for request_id, method, code in ((create_id, "POST", 202), (status_id, "GET", 200)):
        event = http_events[request_id]
        assert event["method"] == method
        assert event["status_code"] == code
        assert event["job_id"] == job_id

    worker = [event for event in events if event["event"].startswith("job_")]
    assert len(worker) == 2
    expected = [
        ("job_started", "running", "INFO", None),
        ("job_finished", final_status, "WARNING" if error_code else "INFO", error_code),
    ]
    for event, (name, state, level, code) in zip(worker, expected, strict=True):
        time = datetime.fromisoformat(event["time"])
        assert time.tzinfo == UTC
        assert event == {
            "time": event["time"],
            "level": level,
            "event": name,
            "job_id": job_id,
            "correlation_id": create_id,
            "operation": create_job_body["operation"],
            "status": state,
            "error_code": code,
        }


@pytest.mark.parametrize(
    "cache_contents,error_code",
    [
        pytest.param(None, "SOURCE_UNAVAILABLE", id="missing-file"),
        pytest.param("{", "SOURCE_BAD_DATA", id="invalid-json"),
    ],
)
def test_match_cache_failure_returns_503_and_fails_job(
    api_client, auth_headers, create_job_body, match_cache, cache_contents, error_code
):
    if cache_contents is None:
        match_cache.unlink()
    else:
        match_cache.write_text(cache_contents, encoding="utf-8")

    matches = api_client.get("/api/v1/matches", headers=auth_headers)
    assert_error_response(matches, 503, "SERVICE_UNAVAILABLE")

    created = api_client.post(
        "/api/v1/jobs",
        json=create_job_body,
        headers={**auth_headers, "Idempotency-Key": "bad-match-cache-key"},
    )
    assert created.status_code == 202
    location = created.headers["location"]
    failed_job = wait_for_completed_job(
        api_client, location, auth_headers, expected_status="failed"
    )
    assert failed_job["error"]["code"] == error_code
    result = api_client.get(f"{location}/result", headers=auth_headers)
    assert_error_response(result, 409, "RESULT_UNAVAILABLE")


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
    api_client, auth_headers, create_job_body, tmp_path, monkeypatch
):
    executed_jobs = []
    run = CompareTeams.run

    def track_execution(tool, params, snapshot, context):
        executed_jobs.append(context.job_id)
        return run(tool, params, snapshot, context)

    monkeypatch.setattr(CompareTeams, "run", track_execution)
    headers = {**auth_headers, "Idempotency-Key": "same-key-repeat-0001"}

    first = api_client.post("/api/v1/jobs", json=create_job_body, headers=headers)
    assert first.status_code == 202
    assert first.json()["status"] == "created"
    location = first.headers["location"]
    completed_job = wait_for_completed_job(api_client, location, auth_headers)
    original_result = api_client.get(f"{location}/result", headers=auth_headers)
    assert original_result.status_code == 200

    second = api_client.post("/api/v1/jobs", json=create_job_body, headers=headers)

    assert second.status_code == 202
    assert second.json() == first.json()
    assert second.headers["location"] == location
    assert count_jobs(tmp_path) == 1

    # Исполнитель проходит очередь после повтора, пока обрабатывает контрольную задачу.
    control = api_client.post(
        "/api/v1/jobs",
        json=create_job_body,
        headers={**auth_headers, "Idempotency-Key": "same-key-control-0001"},
    )
    assert control.status_code == 202
    wait_for_completed_job(api_client, control.headers["location"], auth_headers)
    assert len(executed_jobs) == len(set(executed_jobs)) == 2

    current = api_client.get(location, headers=auth_headers)
    assert current.status_code == 200
    assert current.json() == completed_job
    result = api_client.get(f"{location}/result", headers=auth_headers)
    assert result.status_code == 200
    assert result.json() == original_result.json()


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


@pytest.mark.parametrize(
    "first_state",
    [State.CANCELLED, State.DONE],
    ids=["cancel-first", "publish-first"],
)
def test_cancel_and_result_publication_follow_transaction_order(
    api_client, auth_headers, create_job_body, tmp_path, monkeypatch, first_state
):
    repository = api_client.app.state.repository
    dispatcher = api_client.app.state.dispatcher
    save = repository._save
    publish = dispatcher._save_transition
    resolve_id = repository.resolve_id
    publication_ready = Event()
    publication_finished = Event()
    first_write_started = Event()
    competing_operation_started = Event()

    def save_with_competing_operation(record):
        if record.job.state is first_state and not first_write_started.is_set():
            # Первая транзакция уже открыта. Удерживаем её до входа второй операции.
            first_write_started.set()
            assert competing_operation_started.wait(10)
        save(record)

    def publish_with_cancellation(transition):
        publication_ready.set()
        if first_state is State.CANCELLED:
            assert first_write_started.wait(10)
            competing_operation_started.set()
        publish(transition)
        publication_finished.set()

    def resolve_id_during_publication(public_id, owner_id):
        competing_operation_started.set()
        return resolve_id(public_id, owner_id)

    monkeypatch.setattr(repository, "_save", save_with_competing_operation)
    monkeypatch.setattr(dispatcher, "_save_transition", publish_with_cancellation)
    if first_state is State.DONE:
        monkeypatch.setattr(repository, "resolve_id", resolve_id_during_publication)

    created = api_client.post(
        "/api/v1/jobs",
        json=create_job_body,
        headers={**auth_headers, "Idempotency-Key": "cancel-publication-key"},
    )
    assert created.status_code == 202
    location = created.headers["location"]
    job_id = created.json()["id"]
    assert publication_ready.wait(10)
    if first_state is State.DONE:
        assert first_write_started.wait(10)

    cancel_response = api_client.post(f"{location}/cancel", headers=auth_headers)
    assert publication_finished.wait(10)

    current = api_client.get(location, headers=auth_headers)
    assert current.status_code == 200
    assert current.json()["status"] == first_state.value
    result = api_client.get(f"{location}/result", headers=auth_headers)
    if first_state is State.CANCELLED:
        assert cancel_response.status_code == 200
        assert cancel_response.json()["status"] == "cancelled"
        assert_error_response(result, 409, "RESULT_UNAVAILABLE")
        with closing(sqlite3.connect(tmp_path / "var" / "jobs.sqlite")) as connection:
            stored_result = connection.execute(
                "SELECT result_json FROM jobs WHERE public_id = ?", (job_id,)
            ).fetchone()
        assert stored_result == (None,)
    else:
        assert_error_response(cancel_response, 409, "JOB_NOT_CANCELLABLE")
        assert result.status_code == 200
        assert result.json()["job_id"] == job_id
        assert result.json()["data"]["sample_size"] == 10
