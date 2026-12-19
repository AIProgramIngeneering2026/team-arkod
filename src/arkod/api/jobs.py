from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Depends, Header, Request
from fastapi.responses import JSONResponse

from arkod.api.errors import error_response
from arkod.api.schemas import CreateJobRequest

from arkod.application.ports import IdempotencyConflict, StorageError

from arkod.api.auth import get_owner_id

router = APIRouter(prefix="/api/v1", tags=["Jobs"])

def job_payload(job, request_id: str) -> dict:
    data = {
        "id": job.public_id,
        "operation": "predict_outcome" if job.operation == "predict_match" else job.operation,
        "match_id": job.params["match_id"],
        "status": job.state.value,
        "created_at": job.created_at.isoformat(),
        "updated_at": job.updated_at.isoformat(),
        "started_at": job.started_at.isoformat() if job.started_at else None,
        "finished_at": job.finished_at.isoformat() if job.finished_at else None,
    }
    if job.error_code:
        data["error"] = {
            "code": job.error_code,
            "message": job.error_message,
            "details": [],
            "request_id": request_id,
        }
    return data

@router.post("/jobs", status_code=202)
def create_job(
    body: CreateJobRequest,
    owner_id: Annotated[str, Depends(get_owner_id)],
    request: Request,
    idempotency_key: Annotated[
        str,
        Header(alias="Idempotency-Key", min_length=16, max_length=128),
        
    ],
):
    request_id = request.state.correlation_id
    operation = "predict_match" if body.operation == "predict_outcome" else body.operation

    try:
        job = request.app.state.dispatcher.create(
            operation,
            {"match_id": body.match_id},
            owner_id=owner_id,
            idempotency_key=idempotency_key,
            correlation_id=request_id,
        )
    except IdempotencyConflict:
        return JSONResponse(
            status_code=409,
            content=error_response(
                code="IDEMPOTENCY_KEY_REUSED",
                message="Ключ уже использован с другими параметрами.",
                request_id=request_id,
                details=[{"field": "Idempotency-Key", "message": "Используйте новый ключ."}],
            ),
        )
    except StorageError:
        return JSONResponse(
            status_code=503,
            content=error_response(
                code="SERVICE_UNAVAILABLE",
                message="Хранилище задач временно недоступно.",
                request_id=request_id,
            ),
        )

    request.state.job_id = job.public_id
    return JSONResponse(
        status_code=202,
        headers={"Location": f"/api/v1/jobs/{job.public_id}"},
        content=job_payload(job, request_id),
    )
@router.get("/jobs/{job_id}")
def get_job(
    job_id: UUID,
    request: Request,
    owner_id: Annotated[str, Depends(get_owner_id)],
):
    internal_id = request.app.state.repository.resolve_id(str(job_id), owner_id)
    request.state.job_id = str(job_id)
    job = request.app.state.dispatcher.get(internal_id, owner_id=owner_id)
    return job_payload(job, request.state.correlation_id)


@router.post("/jobs/{job_id}/cancel")
def cancel_job(
    job_id: UUID,
    request: Request,
    owner_id: Annotated[str, Depends(get_owner_id)],
):
    internal_id = request.app.state.repository.resolve_id(str(job_id), owner_id)
    request.state.job_id = str(job_id)
    job = request.app.state.dispatcher.cancel(internal_id, owner_id=owner_id)
    return job_payload(job, request.state.correlation_id)
@router.get("/jobs/{job_id}/result")
def get_job_result(
    job_id: UUID,
    request: Request,
    owner_id: Annotated[str, Depends(get_owner_id)],
):
    internal_id = request.app.state.repository.resolve_id(str(job_id), owner_id)
    request.state.job_id = str(job_id)
    dispatcher = request.app.state.dispatcher

    # Диспетчер проверяет владельца и состояние задачи.
    result = dispatcher.get_result(internal_id, owner_id=owner_id)
    job = dispatcher.get(internal_id, owner_id=owner_id)

    if job.operation == "compare_teams":
        operation = "compare_teams"
        home = result.data["home"]
        away = result.data["away"]
        data = {
            "home_team": home["team"],
            "away_team": away["team"],
            "metrics": [
                {"name": name, "home_value": home[name], "away_value": away[name]}
                for name in ("matches", "wins", "draws", "losses", "goals_for", "goals_against")
            ],
        }
    else:
        operation = "predict_outcome"
        data = {
            **result.data["probabilities"],
            "method": f"{result.meta['method']}-{result.meta['version']}",
        }

    if "used_match_ids" in result.meta:
        data["sample_size"] = len(result.meta["used_match_ids"])

    return {
        "job_id": job.public_id,
        "operation": operation,
        "match_id": job.params["match_id"],
        "generated_at": (job.finished_at or job.updated_at).isoformat(),
        "data": data,
        "disclaimer": "Вероятности являются статистической оценкой и не гарантируют исход матча.",
    }