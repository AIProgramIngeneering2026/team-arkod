"""Интеграция HTTP-вызова расписания через управляемый fake."""

import asyncio
import json
from datetime import UTC, datetime
from functools import partial
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from threading import Event, Thread

import jwt
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from arkod.api.matches import router
from arkod.application.ports import SnapshotError
from arkod.infrastructure import football_data
from arkod.infrastructure.football_data import FootballDataClient


PROVIDER_MATCH = {
    "id": 987,
    "utcDate": "2026-11-28T15:00:00Z",
    "status": "FINISHED",
    "matchday": 13,
    "lastUpdated": "2026-11-28T18:00:00Z",
    "homeTeam": {"id": 57, "name": "Arsenal FC", "shortName": "Arsenal"},
    "awayTeam": {"id": 65, "name": "Manchester City FC", "shortName": "Man City"},
    "score": {"fullTime": {"home": 2, "away": 1}},
}
VALID_BODY = json.dumps({"competition": {"code": "PL"}, "matches": [PROVIDER_MATCH]}).encode()
VALID_HEADERS = {"Content-Type": "application/json; charset=utf-8", "X-API-Version": "v4"}


@pytest.fixture
def fake_provider(monkeypatch, tmp_path):
    fake = {"status": 200, "headers": VALID_HEADERS.copy(), "body": VALID_BODY,
            "requests": [], "responses": []}
    stopped = Event()

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            fake["requests"].append((self.path, self.headers.get("Accept"),
                                     self.headers.get("X-Auth-Token")))
            overrides = fake["responses"].pop(0) if fake["responses"] else {}
            response = fake | overrides
            if response.get("disconnect"):
                self.close_connection = True
                return
            if stopped.wait(response.get("headers_delay", 0)):
                return
            self.send_response(response["status"])
            for name, value in response["headers"].items():
                self.send_header(name, value)
            body = response["body"]
            self.send_header("Content-Length", str(len(body)))
            try:
                self.end_headers()
                if not stopped.wait(response.get("body_delay", 0)):
                    self.wfile.write(body)
            except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError):
                # После тайм-аута или ответа с ошибкой клиент может закрыть сокет.
                pass

        def log_message(self, *_):
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = Thread(target=server.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True)
    thread.start()
    fake["url"] = f"http://127.0.0.1:{server.server_port}/v4"
    fake["cache"] = tmp_path / "absent-cache.json"
    monkeypatch.setenv("NO_PROXY", "127.0.0.1,localhost")
    monkeypatch.setenv("no_proxy", "127.0.0.1,localhost")
    monkeypatch.setenv("ARKOD_FOOTBALL_DATA_BASE_URL", fake["url"])
    monkeypatch.delenv("ARKOD_FOOTBALL_DATA_TOKEN", raising=False)
    monkeypatch.setenv("ARKOD_MATCH_CACHE", str(fake["cache"]))
    try:
        yield fake
    finally:
        stopped.set()
        server.shutdown()
        server.server_close()
        thread.join()


@pytest.fixture
def matches_client(monkeypatch):
    # Настоящий маршрутизатор и JWT-проверка; worker и БД Job здесь не нужны.
    secret = "contract-test-secret-32-characters-minimum"
    monkeypatch.setenv("ARKOD_JWT_SECRET", secret)
    token = jwt.encode({"sub": "contract-user", "exp": int(datetime.now(UTC).timestamp()) + 3600},
                       secret, algorithm="HS256")
    app = FastAPI()
    app.include_router(router)
    with TestClient(app, headers={"Authorization": f"Bearer {token}"}) as client:
        yield client


@pytest.fixture
def set_source_timeouts(monkeypatch):
    def configure(*, attempt, total):
        monkeypatch.setattr(football_data, "FootballDataClient", partial(
            FootballDataClient, timeout=attempt, total_timeout=total,
        ))

    return configure


def test_matches_success_uses_external_schedule(fake_provider, matches_client):
    """6.1: проект возвращает данные поставщика, а не локальный кэш."""
    response = matches_client.get("/api/v1/matches", params={"team_id": 57})
    assert response.status_code == 200
    assert response.json() == {
        "items": [{
            "id": 987,
            "utc_date": "2026-11-28T15:00:00Z",
            "status": "FINISHED",
            "home_team": {"id": 57, "name": "Arsenal FC", "short_name": "Arsenal"},
            "away_team": {"id": 65, "name": "Manchester City FC", "short_name": "Man City"},
            "matchday": 13,
            "score": {"home": 2, "away": 1},
            "last_updated": "2026-11-28T18:00:00+00:00",
        }],
        "page": 1, "page_size": 20, "total": 1,
    }
    assert fake_provider["requests"] == [("/v4/competitions/PL/matches", "application/json", None)]
    assert not fake_provider["cache"].exists()


def test_adapter_sends_configured_token(fake_provider, monkeypatch, matches_client):
    monkeypatch.setenv("ARKOD_FOOTBALL_DATA_TOKEN", "fake-token")
    assert matches_client.get("/api/v1/matches").status_code == 200
    assert fake_provider["requests"] == [("/v4/competitions/PL/matches", "application/json", "fake-token")]


@pytest.mark.parametrize("side", ["home", "away"])
def test_matches_rejects_negative_provider_score(fake_provider, matches_client, side):
    full_time = {"home": 0, "away": 0}
    full_time[side] = -1
    match = {**PROVIDER_MATCH, "score": {"fullTime": full_time}}
    fake_provider["body"] = json.dumps({"competition": {"code": "PL"}, "matches": [match]}).encode()

    response = matches_client.get("/api/v1/matches")

    assert fake_provider["requests"] == [("/v4/competitions/PL/matches", "application/json", None)]
    assert response.status_code == 503
    assert response.json()["error"]["code"] == "SERVICE_UNAVAILABLE"


def test_source_failure_can_use_existing_cache(fake_provider, matches_client):
    fake_provider["status"] = 503
    fake_provider["cache"].write_text(json.dumps({
        "last_updated": "2026-11-29T10:00:00Z",
        "items": [{
            "id": 111, "utc_date": "2026-12-01T15:00:00Z", "status": "TIMED",
            "home_team": {"id": 1, "name": "Cached Home"},
            "away_team": {"id": 2, "name": "Cached Away"},
        }],
    }), encoding="utf-8")

    response = matches_client.get("/api/v1/matches")
    assert response.status_code == 200
    assert response.json()["items"][0]["id"] == 111
    assert response.json()["items"][0]["last_updated"] == "2026-11-29T10:00:00+00:00"
    assert len(fake_provider["requests"]) == 2


def test_slow_attempt_times_out_and_next_attempt_succeeds(
    fake_provider, matches_client, set_source_timeouts
):
    set_source_timeouts(attempt=0.3, total=3)
    fake_provider["responses"] = [{"body_delay": 1.4}]

    response = matches_client.get("/api/v1/matches")

    assert response.status_code == 200
    assert response.json()["items"][0]["id"] == 987
    assert len(fake_provider["requests"]) == 2


def test_wrong_api_version_is_rejected_before_reading_slow_body(fake_provider):
    fake_provider["responses"] = [{
        "headers": {**VALID_HEADERS, "X-API-Version": "v3"},
        "body_delay": 1.4,
    }]
    client = FootballDataClient(fake_provider["url"], timeout=0.5, total_timeout=3)

    with pytest.raises(SnapshotError, match="X-API-Version") as error:
        asyncio.run(client.get_schedule())

    assert error.value.code == "SOURCE_BAD_DATA"
    assert len(fake_provider["requests"]) == 1


def test_total_timeout_cancels_body_read_on_second_attempt(
    fake_provider, matches_client, set_source_timeouts
):
    set_source_timeouts(attempt=1.5, total=0.9)
    fake_provider["responses"] = [
        {"status": 503, "headers_delay": 0.4},
        {"body_delay": 0.65},
    ]

    response = matches_client.get("/api/v1/matches")

    assert response.status_code == 503
    assert response.json()["error"]["code"] == "SERVICE_UNAVAILABLE"
    assert len(fake_provider["requests"]) == 2


def test_temporary_provider_failure_is_retried(fake_provider, matches_client):
    fake_provider["responses"] = [{"status": 503}]

    response = matches_client.get("/api/v1/matches")

    assert response.status_code == 200
    assert response.json()["items"][0]["id"] == 987
    assert len(fake_provider["requests"]) == 2


@pytest.mark.parametrize("status", [401, 429])
def test_provider_refusal_is_not_retried(fake_provider, matches_client, status):
    fake_provider["responses"] = [{"status": status}]

    response = matches_client.get("/api/v1/matches")

    assert response.status_code == 503
    assert response.json()["error"]["code"] == "SERVICE_UNAVAILABLE"
    assert len(fake_provider["requests"]) == 1


def test_disconnected_source_is_unavailable(fake_provider, matches_client):
    fake_provider["disconnect"] = True
    with pytest.raises(SnapshotError) as error:
        asyncio.run(FootballDataClient(fake_provider["url"]).get_schedule())
    assert error.value.code == "SOURCE_UNAVAILABLE"
    response = matches_client.get("/api/v1/matches")
    assert response.status_code == 503
    assert response.json()["error"]["code"] == "SERVICE_UNAVAILABLE"


def test_unconfigured_source_keeps_cache_behavior(fake_provider, matches_client, monkeypatch):
    monkeypatch.delenv("ARKOD_FOOTBALL_DATA_BASE_URL")
    fake_provider["cache"].write_text(json.dumps({
        "last_updated": "2026-11-29T10:00:00Z", "items": [],
    }), encoding="utf-8")
    response = matches_client.get("/api/v1/matches")
    assert response.status_code == 200
    assert response.json() == {"items": [], "page": 1, "page_size": 20, "total": 0}
    assert fake_provider["requests"] == []


@pytest.mark.parametrize(
    ("status", "header_overrides", "reason"),
    [
        pytest.param(201, {}, "получен 201", id="unexpected-success-status"),
        pytest.param(200, {"Content-Type": None}, "Content-Type", id="missing-content-type"),
        pytest.param(200, {"Content-Type": "text/plain"}, "Content-Type", id="wrong-content-type"),
        pytest.param(200, {"X-API-Version": None}, "X-API-Version", id="missing-api-version"),
        pytest.param(200, {"X-API-Version": "v3"}, "X-API-Version", id="wrong-api-version"),
    ],
)
def test_adapter_rejects_invalid_http_contract_with_valid_body(
    fake_provider, status, header_overrides, reason
):
    fake_provider["status"] = status
    for name, value in header_overrides.items():
        if value is None:
            del fake_provider["headers"][name]
        else:
            fake_provider["headers"][name] = value

    with pytest.raises(SnapshotError, match=reason) as error:
        asyncio.run(FootballDataClient(fake_provider["url"]).get_schedule())

    assert error.value.code == "SOURCE_BAD_DATA"
    assert len(fake_provider["requests"]) == 1
