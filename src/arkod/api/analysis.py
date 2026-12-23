"""HTTP API предложений для завершённых Job."""

from datetime import datetime
from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Depends, Request
from pydantic import BaseModel

from arkod.api.auth import get_owner_id
from arkod.application.analysis import AnalysisService
from arkod.application.ports import StorageError
from arkod.domain.analysis import (
    DecisionRequest, OperatorDecision, Proposal, ProposalStatus, Recommendation,
)


router = APIRouter(prefix="/api/v1", tags=["Jobs"])


class ProposalResponse(BaseModel):
    id: UUID
    status: ProposalStatus
    created_at: datetime
    recommendation: Recommendation
    decision: OperatorDecision | None


class AnalysisResponse(BaseModel):
    job_id: UUID
    proposal: ProposalResponse | None


def _response(job_id: UUID, proposal: Proposal | None) -> AnalysisResponse:
    if proposal is None:
        return AnalysisResponse(job_id=job_id, proposal=None)
    return AnalysisResponse(
        job_id=job_id,
        proposal=ProposalResponse(
            id=proposal.id,
            status=proposal.status,
            created_at=proposal.created_at,
            recommendation=proposal.recommendation,
            decision=proposal.decision,
        ),
    )


def _service(request: Request) -> AnalysisService:
    service = getattr(request.app.state, "analysis_service", None)
    if service is None:
        raise StorageError("Компонент анализа недоступен")
    return service


@router.post("/jobs/{job_id}/analysis", response_model=AnalysisResponse)
def analyze_job(
    job_id: UUID,
    request: Request,
    owner_id: Annotated[str, Depends(get_owner_id)],
):
    internal_id = request.app.state.repository.resolve_id(str(job_id), owner_id)
    request.state.job_id = str(job_id)
    proposal = _service(request).analyze(
        internal_id, owner_id=owner_id, correlation_id=request.state.correlation_id,
    )
    return _response(job_id, proposal)


@router.get("/jobs/{job_id}/analysis", response_model=AnalysisResponse)
def get_analysis(
    job_id: UUID,
    request: Request,
    owner_id: Annotated[str, Depends(get_owner_id)],
):
    internal_id = request.app.state.repository.resolve_id(str(job_id), owner_id)
    request.state.job_id = str(job_id)
    proposal = _service(request).get(internal_id, owner_id=owner_id)
    return _response(job_id, proposal)


@router.post("/proposals/{proposal_id}/decision", response_model=AnalysisResponse)
def decide_proposal(
    proposal_id: UUID,
    body: DecisionRequest,
    request: Request,
    owner_id: Annotated[str, Depends(get_owner_id)],
):
    job_id, proposal = _service(request).decide(proposal_id, body, owner_id=owner_id)
    request.state.job_id = str(job_id)
    return _response(job_id, proposal)
