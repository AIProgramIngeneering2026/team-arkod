"""Координация анализа Job, хранилища предложений и решения оператора."""

from datetime import UTC, datetime
from typing import Protocol
from uuid import UUID, uuid4

from arkod.application.dispatcher import ResultNotReady
from arkod.application.ports import DispatcherError, JobNotFound, JobRecord, JobRepository, StorageError
from arkod.domain.analysis import DecisionRequest, OperatorDecision, Proposal, Recommendation, RecommendationContext
from arkod.domain.job import Job, State


class AnalysisError(DispatcherError):
    status_code: int
    field: str
    message: str


class AnalysisUnavailable(AnalysisError):
    code = "ANALYSIS_UNAVAILABLE"
    status_code = 409
    field = "job_id"
    message = "Анализ доступен для завершённого сравнения команд."


class ProposalNotFound(AnalysisError):
    code = "NOT_FOUND"
    status_code = 404
    field = "proposal_id"
    message = "Предложение не найдено."


class DecisionConflict(AnalysisError):
    code = "DECISION_CONFLICT"
    status_code = 409
    field = "decision"
    message = "Окончательное решение уже записано."


class InvalidRecommendation(AnalysisError):
    code = "INVALID_RECOMMENDATION"
    status_code = 502
    field = "recommendation"
    message = "Ответ агента не прошёл проверку."

    def __init__(self, reason: str = "invalid_schema"):
        super().__init__(self.message)
        # В журнал попадают только известные коды, без текста ответа или исключения.
        allowed = ("invalid_context", "evidence_mismatch", "tool_error")
        self.reason = reason if reason in allowed else "invalid_schema"


class AnalysisTimeout(AnalysisError):
    code = "ANALYSIS_TIMEOUT"
    status_code = 504
    field = "recommendation"
    message = "Истекло время выполнения анализа."


class RecommendationAnalyzer(Protocol):
    def analyze(self, job: Job, *, correlation_id: str) -> Recommendation:
        """Подготовить разрешённый контекст, вызвать Tool и проверить ответ."""
        ...


class ProposalRepository(Protocol):
    def get_for_attempt(self, job_id: int, attempt_id: str) -> Proposal | None: ...

    def save_or_get(self, proposal: Proposal) -> Proposal:
        """Атомарно сохранить предложение либо вернуть победившую запись."""
        ...

    def get_by_id(self, proposal_id: UUID) -> Proposal | None: ...

    def record_decision(self, proposal_id: UUID, decision: OperatorDecision) -> Proposal:
        """Первое решение окончательно. Точный повтор возвращает исходную запись."""
        ...


def recommendation_context(job: Job) -> RecommendationContext:
    match_id = job.params.get("match_id")
    if type(match_id) is not int:
        raise InvalidRecommendation("invalid_context")
    context: RecommendationContext = {
        "operation": "compare_teams", "match_id": match_id, "status": job.state.value,
    }
    if job.state == State.FAILED:
        if isinstance(job.error_code, str) and job.error_code:
            context["error_code"] = job.error_code
    elif job.result is not None:
        data = job.result.data or {}
        for side in ("home", "away"):
            team = data.get(side)
            if isinstance(team, dict) and type(team.get("matches")) is int:
                context[f"{side}_matches"] = team["matches"]
        ids = job.result.meta.get("used_match_ids")
        if isinstance(ids, list):
            context["sample_size"] = len(ids)
    return context


def check_evidence(recommendation: Recommendation, context: RecommendationContext) -> None:
    for fact in recommendation.evidence:
        expected = context.get(fact.field)
        if type(expected) is not type(fact.value) or expected != fact.value:
            raise InvalidRecommendation("evidence_mismatch")


def _attempt_id(record: JobRecord) -> str:
    return record.execution_id or "legacy"


class AnalysisService:
    def __init__(
        self,
        job_repository: JobRepository,
        proposal_repository: ProposalRepository,
        analyzer: RecommendationAnalyzer | None,
    ):
        self._jobs = job_repository
        self._proposals = proposal_repository
        self._analyzer = analyzer

    def _eligible_job(self, job_id: int, owner_id: str) -> JobRecord:
        record = self._jobs.get(job_id)
        if record.owner_id != owner_id:
            raise JobNotFound("Задача не найдена")
        job = record.job
        if job.operation != "compare_teams":
            raise AnalysisUnavailable()
        if job.state in {State.CREATED, State.RUNNING, State.WAITING_QUOTA}:
            raise ResultNotReady("Задача ещё выполняется")
        if job.state not in {State.DONE, State.FAILED}:
            raise AnalysisUnavailable()
        return record

    def analyze(self, job_id: int, *, owner_id: str, correlation_id: str) -> Proposal:
        record = self._eligible_job(job_id, owner_id)
        attempt_id = _attempt_id(record)
        saved = self._proposals.get_for_attempt(job_id, attempt_id)
        if saved is not None:
            return saved

        if self._analyzer is None:
            raise StorageError("Компонент анализа недоступен")
        recommendation = self._analyzer.analyze(record.job, correlation_id=correlation_id)
        proposal = Proposal(
            id=uuid4(),
            job_id=job_id,
            attempt_id=attempt_id,
            created_at=datetime.now(UTC),
            recommendation=recommendation,
        )
        return self._proposals.save_or_get(proposal)

    def get(self, job_id: int, *, owner_id: str) -> Proposal | None:
        record = self._eligible_job(job_id, owner_id)
        return self._proposals.get_for_attempt(job_id, _attempt_id(record))

    def decide(
        self, proposal_id: UUID, decision: DecisionRequest, *, owner_id: str,
    ) -> tuple[UUID, Proposal]:
        proposal = self._proposals.get_by_id(proposal_id)
        if proposal is None:
            raise ProposalNotFound()
        try:
            record = self._eligible_job(proposal.job_id, owner_id)
        except JobNotFound as exc:
            raise ProposalNotFound() from exc
        if proposal.attempt_id != _attempt_id(record):
            raise AnalysisUnavailable()

        if decision.choice == "accept":
            check_evidence(proposal.recommendation, recommendation_context(record.job))

        saved = self._proposals.record_decision(
            proposal_id,
            OperatorDecision(
                choice=decision.choice,
                comment=decision.comment,
                decided_at=datetime.now(UTC),
            ),
        )
        return UUID(record.job.public_id), saved
