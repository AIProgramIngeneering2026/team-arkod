"""Общие фикстуры для интеграционных тестов HTTP API."""

import json
import logging
from datetime import UTC, datetime

import jwt
import pytest
from fastapi.testclient import TestClient

from arkod.api.main import app


TEST_SECRET = "integration-test-secret-32-bytes-minimum"


@pytest.fixture
def event_log(caplog, monkeypatch):
    logger = logging.getLogger("arkod.events")
    # Журнал приложения пишет в собственный обработчик stderr без propagation.
    monkeypatch.setattr(logger, "handlers", [*logger.handlers, caplog.handler])
    return caplog


@pytest.fixture
def match_cache(tmp_path, create_job_body):
    match = {
        "id": create_job_body["match_id"],
        "utc_date": "2026-12-05T15:00:00Z",
        "status": "TIMED",
        "home_team": {"id": 1, "name": "Home"},
        "away_team": {"id": 2, "name": "Away"},
    }
    played_matches = [
        {
            **match,
            "id": day,
            "status": "FINISHED",
            "utc_date": f"2026-11-{day:02}T15:00:00Z",
            "finished_at": f"2026-11-{day:02}T17:00:00Z",
            "score": {"home": 2, "away": 1},
        }
        for day in range(1, 11)
    ]
    cache = tmp_path / "matches.json"
    cache.write_text(
        json.dumps({
            "last_updated": "2026-11-30T00:00:00Z",
            "items": [match, *played_matches],
        }),
        encoding="utf-8",
    )
    return cache


@pytest.fixture
def api_app(tmp_path, monkeypatch, match_cache):
    # Lifespan приложения создаёт var/jobs.sqlite в рабочем каталоге.
    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv("DATABASE_URL", raising=False)
    monkeypatch.setenv("ARKOD_MATCH_CACHE", str(match_cache))
    monkeypatch.delenv("ARKOD_FOOTBALL_DATA_BASE_URL", raising=False)
    monkeypatch.delenv("ARKOD_FOOTBALL_DATA_TOKEN", raising=False)
    monkeypatch.setenv("ARKOD_JWT_SECRET", TEST_SECRET)
    return app


@pytest.fixture
def api_client(api_app):
    with TestClient(api_app) as client:
        yield client


@pytest.fixture
def auth_headers():
    token = jwt.encode(
        {
            "sub": "integration-test-user",
            "exp": int(datetime.now(UTC).timestamp()) + 3600,
        },
        TEST_SECRET,
        algorithm="HS256",
    )
    return {"Authorization": f"Bearer {token}"}


@pytest.fixture
def create_job_body():
    return {"operation": "compare_teams", "match_id": 123}
