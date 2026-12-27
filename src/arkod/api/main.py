from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse

from arkod.api.errors import error_response

from arkod.api.analysis import router as analysis_router
from arkod.api.jobs import router as jobs_router
from arkod.api.matches import router as matches_router

from arkod.api.auth import Unauthorized

from contextlib import asynccontextmanager

from arkod.application.dispatcher import Dispatcher, ResultNotReady, ResultUnavailable
from arkod.application.analysis import AnalysisError, AnalysisService
from arkod.application.recommendation import ToolAnalyzer
from arkod.infrastructure.mock_recommendation import MockRecommendationTool
from arkod.infrastructure.proposal_repository import SQLProposalRepository
from arkod.application.ports import SnapshotError
from arkod.application.registry import Registry
from arkod.domain.tool import CompareTeams, PredictMatch
import os

from arkod.infrastructure.sqlite_job_repository import SQLiteJobRepository
from arkod.infrastructure.postgres_job_repository import PostgresJobRepository


from arkod.application.dispatcher import JobNotCancellable
from arkod.application.ports import DispatcherError, JobNotFound, StorageError


from threading import Event, Thread

from arkod.infrastructure.match_cache import CachedMatchData

from arkod.api.body_limit import BodyLimitMiddleware
from arkod.api.correlation import CorrelationMiddleware

@asynccontextmanager
async def lifespan(app: FastAPI):
    database_url = os.getenv("DATABASE_URL")

    if database_url:
        repository = PostgresJobRepository(database_url)
    else:
        repository = SQLiteJobRepository("var/jobs.sqlite")
    try:
        registry = Registry()
        registry.register(CompareTeams())
        registry.register(PredictMatch())

        dispatcher = Dispatcher(repository, registry, CachedMatchData())
        dispatcher.recover()
        app.state.dispatcher = dispatcher
        app.state.repository = repository
        proposals = (SQLProposalRepository(database_url=database_url) if database_url
                     else SQLProposalRepository(sqlite_path=repository.database_path))
        app.state.analysis_service = AnalysisService(
            repository, proposals,
            getattr(app.state, "recommendation_analyzer", ToolAnalyzer(MockRecommendationTool())),
        )

        stop = Event()
        worker = Thread(target=dispatcher.run, args=(stop,), name="arkod-worker")
        worker.start()
        try:
            yield
        finally:
            stop.set()
            worker.join()
    finally:
        repository.close()


app = FastAPI(title="ARKOD API", lifespan=lifespan)
app.add_middleware(BodyLimitMiddleware)
app.add_middleware(CorrelationMiddleware)
app.include_router(jobs_router)
app.include_router(matches_router)
app.include_router(analysis_router)


@app.get("/health/live", tags=["Health"])
async def liveness():
    return {"status": "alive"}


@app.get("/health/ready", tags=["Health"], responses={503: {"description": "Storage unavailable"}})
def readiness(request: Request):
    if request.app.state.repository.ping():
        return {"status": "ready"}
    return JSONResponse(status_code=503, content={"status": "not_ready"})


@app.exception_handler(RequestValidationError)
async def handle_validation_error(request: Request, exc: RequestValidationError):
    errors = exc.errors()
    request_id = request.state.correlation_id

    if any(item["type"] == "json_invalid" for item in errors):
        body = error_response(
            code="BAD_REQUEST",
            message="Некорректный JSON.",
            request_id=request_id,
            details=[{"field": "request.body", "message": "Проверьте синтаксис JSON."}],
        )
        return JSONResponse(status_code=400, content=body)

    details = []
    for item in errors:
        # FastAPI передаёт путь вида ("body", "match_id").
        field = ".".join(str(part) for part in item["loc"][1:]) or "request"
        details.append({"field": field, "message": item["msg"]})

    body = error_response(
        code="VALIDATION_ERROR",
        message="Некорректные параметры запроса.",
        request_id=request_id,
        details=details,
    )
    return JSONResponse(status_code=422, content=body)

@app.exception_handler(Unauthorized)
async def handle_unauthorized(request: Request, exc: Unauthorized):
    body = error_response(
        code="UNAUTHORIZED",
        message="Требуется аутентификация.",
        request_id=request.state.correlation_id,
        details=[{
            "field": "Authorization",
            "message": "Передайте действительный Bearer-токен.",
        }],
    )
    return JSONResponse(
        status_code=401,
        content=body,
        headers={"WWW-Authenticate": "Bearer"},
    )
@app.exception_handler(DispatcherError)
async def handle_dispatcher_error(request: Request, exc: DispatcherError):
    if isinstance(exc, JobNotFound):
        status, field, message = 404, "job_id", "Задача не найдена."
    elif isinstance(exc, ResultNotReady):
        status, field, message = 409, "status", "Задача ещё выполняется."
    elif isinstance(exc, ResultUnavailable):
        status, field, message = 409, "status", "Для этой задачи результат недоступен."
    elif isinstance(exc, JobNotCancellable):
        status, field, message = 409, "status", "Нельзя отменить завершённую задачу."
    elif isinstance(exc, StorageError):
        status, field, message = 503, "storage", "Хранилище задач временно недоступно."
    elif isinstance(exc, AnalysisError):
        status, field, message = exc.status_code, exc.field, exc.message
    else:
        status, field, message = 500, "request", "Внутренняя ошибка сервера."

    return JSONResponse(
        status_code=status,
        content=error_response(
            code=exc.code if status != 500 else "INTERNAL_ERROR",
            message=message,
            request_id=request.state.correlation_id,
            details=[{"field": field, "message": message}],
        ),
    )
