"""Контракт рекомендации для завершённого сравнения команд."""

from datetime import datetime
from typing import Annotated, Literal, NotRequired, Protocol, TypedDict
from uuid import UUID

from pydantic import AfterValidator, BaseModel, ConfigDict, Field, StrictInt, StrictStr


class RecommendationContext(TypedDict):
    operation: Literal["compare_teams"]
    match_id: int
    status: Literal["done", "failed"]
    home_matches: NotRequired[int]
    away_matches: NotRequired[int]
    sample_size: NotRequired[int]
    error_code: NotRequired[str]


class RecommendationTool(Protocol):
    name: str
    version: str

    def run(self, context: RecommendationContext) -> object: ...


def _nonblank(value: str) -> str:
    if not value.strip():
        raise ValueError("Требуется непустой текст")
    return value


NonBlankText = Annotated[StrictStr, Field(min_length=1), AfterValidator(_nonblank)]
Action = Literal["review_comparison", "check_match_history", "check_data_source"]
Choice = Literal["accept", "reject"]
ProposalStatus = Literal["pending", "accepted", "rejected"]
EvidenceField = Literal[
    "operation", "match_id", "status", "home_matches", "away_matches",
    "sample_size", "error_code",
]


class Evidence(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    field: EvidenceField
    value: StrictStr | StrictInt


class Recommendation(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    action: Action
    reason: NonBlankText
    evidence: Annotated[tuple[Evidence, ...], Field(min_length=1)]
    confidence: Annotated[float, Field(strict=True, ge=0, le=1, allow_inf_nan=False)]


class DecisionRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    choice: Choice
    comment: NonBlankText


class OperatorDecision(DecisionRequest):
    decided_at: datetime


class Proposal(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    id: UUID
    job_id: int
    attempt_id: str
    created_at: datetime
    recommendation: Recommendation
    decision: OperatorDecision | None = None

    @property
    def status(self) -> ProposalStatus:
        if self.decision is None:
            return "pending"
        return "accepted" if self.decision.choice == "accept" else "rejected"
