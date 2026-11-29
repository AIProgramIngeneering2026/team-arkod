"""Сквозные проверки API, единого формата ошибок и идемпотентности."""

from uuid import uuid4


def assert_error_response(response, status_code: int, code: str):
    assert response.status_code == status_code
    body = response.json()
    assert set(body) == {"error"}
    error = body["error"]
    assert set(error) == {"code", "message", "details", "request_id"}
    assert error["code"] == code
    assert isinstance(error["message"], str) and error["message"]
    assert isinstance(error["details"], list)
    assert error["request_id"]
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
    job_id = created.json()["id"]
    assert created.headers["location"] == f"/api/v1/jobs/{job_id}"

    state_before_execution = api_client.get(
        f"/api/v1/jobs/{job_id}", headers=auth_headers
    )
    assert state_before_execution.status_code == 200
    assert state_before_execution.json()["id"] == job_id
    assert state_before_execution.json()["status"] == "created"

    # Запускаем тот же Dispatcher, который обслуживает HTTP API.
    internal_id = api_client.app.state.repository.resolve_id(
        job_id, "integration-test-user"
    )
    assert api_client.app.state.dispatcher.execute(internal_id) is True

    state_after_execution = api_client.get(
        f"/api/v1/jobs/{job_id}", headers=auth_headers
    )
    assert state_after_execution.status_code == 200
    assert state_after_execution.json()["status"] == "done"

    result = api_client.get(
        f"/api/v1/jobs/{job_id}/result", headers=auth_headers
    )
    assert result.status_code == 200
    payload = result.json()
    assert payload["job_id"] == job_id
    assert payload["operation"] == "predict_outcome"
    assert payload["match_id"] == create_job_body["match_id"]
    assert payload["data"]["home_win"] == 0.5
    assert payload["data"]["draw"] == 0.25
    assert payload["data"]["away_win"] == 0.25


def test_api_errors_have_one_format_and_correct_statuses(
    api_client, auth_headers
):
    # 1. Нет токена: ошибка аутентификации.
    unauthorized = api_client.get("/api/v1/jobs/00000000-0000-4000-8000-000000000001")
    assert_error_response(unauthorized, 401, "UNAUTHORIZED")

    # 2. Некорректное тело: ошибка валидации запроса.
    invalid_body = api_client.post(
        "/api/v1/jobs",
        json={"operation": "predict_outcome", "match_id": 0},
        headers={**auth_headers, "Idempotency-Key": "validation-key-0001"},
    )
    assert_error_response(invalid_body, 422, "VALIDATION_ERROR")

    # 3. Неизвестный публичный ID: задача не найдена.
    missing_job = api_client.get(
        f"/api/v1/jobs/{uuid4()}", headers=auth_headers
    )
    assert_error_response(missing_job, 404, "NOT_FOUND")


def test_repeated_idempotency_key_with_same_body_returns_same_job(
    api_client, auth_headers, create_job_body
):
    headers = {**auth_headers, "Idempotency-Key": "same-key-repeat-0001"}

    first = api_client.post("/api/v1/jobs", json=create_job_body, headers=headers)
    second = api_client.post("/api/v1/jobs", json=create_job_body, headers=headers)

    assert first.status_code == 202
    assert second.status_code == 202
    assert second.json()["id"] == first.json()["id"]

    count = api_client.app.state.repository._connection.execute(
        "SELECT COUNT(*) FROM jobs"
    ).fetchone()[0]
    assert count == 1


def test_reusing_idempotency_key_with_different_body_is_conflict(
    api_client, auth_headers, create_job_body
):
    headers = {**auth_headers, "Idempotency-Key": "conflict-key-repeat-0001"}

    first = api_client.post("/api/v1/jobs", json=create_job_body, headers=headers)
    changed_body = {**create_job_body, "match_id": 456}
    second = api_client.post("/api/v1/jobs", json=changed_body, headers=headers)

    assert first.status_code == 202
    assert_error_response(second, 409, "IDEMPOTENCY_KEY_REUSED")

    count = api_client.app.state.repository._connection.execute(
        "SELECT COUNT(*) FROM jobs"
    ).fetchone()[0]
    assert count == 1
