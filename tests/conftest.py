"""Общие фикстуры для интеграционных тестов HTTP API."""

from datetime import UTC, datetime

import jwt
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from pydantic import BaseModel

from arkod.api.main import app as production_app
from arkod.api.jobs import router as jobs_router
from arkod.api.matches import router as matches_router
from arkod.api.body_limit import BodyLimitMiddleware
from arkod.application.dispatcher import Dispatcher
from arkod.application.registry import Registry
from arkod.domain.tool.models import MatchParams, ToolResult
from arkod.infrastructure.sqlite_job_repository import SQLiteJobRepository


TEST_SECRET = "integration-test-secret-32-bytes-minimum"


class FakePredictionTool:
    """Детерминированный инструмент: не обращается к внешним источникам."""

    name = "predict_match"
    version = "test"
    params_model: type[BaseModel] = MatchParams

    def run(self, params, snapshot, context):
        return ToolResult(
            status="ok",
            data={
                "probabilities": {
                    "home_win": 0.5,
                    "draw": 0.25,
                    "away_win": 0.25,
                }
            },
            error=None,
            meta={"method": "integration-test", "version": "1"},
        )


class FakeFootballDataService:
    def get_snapshot(self, operation, params, context):
        # FakePredictionTool не анализирует снимок, но Dispatcher требует его.
        return object()


@pytest.fixture

def api_client(tmp_path, monkeypatch):
    """Поднимает настоящий FastAPI API с отдельной временной SQLite-базой."""
    monkeypatch.setenv("ARKOD_JWT_SECRET", TEST_SECRET)

    repository = SQLiteJobRepository(tmp_path / "jobs.sqlite")
    registry = Registry()
    registry.register(FakePredictionTool())
    dispatcher = Dispatcher(repository, registry, FakeFootballDataService())

    # Не запускаем production lifespan: он поднимает фоновый worker и открывает
    # var/jobs.sqlite. Для теста создаём HTTP-приложение с теми же роутами
    # и обработчиками ошибок, но с управляемыми тестовыми зависимостями.
    test_app = FastAPI()
    test_app.add_middleware(BodyLimitMiddleware)
    test_app.include_router(jobs_router)
    test_app.include_router(matches_router)
    for exception_type, handler in production_app.exception_handlers.items():
        test_app.add_exception_handler(exception_type, handler)

    test_app.state.repository = repository
    test_app.state.dispatcher = dispatcher

    with TestClient(test_app) as client:
        yield client

    repository.close()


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
    return {"operation": "predict_outcome", "match_id": 123}