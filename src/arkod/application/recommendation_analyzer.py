"""Подготовка контекста и проверка ответа RecommendationTool."""

from concurrent.futures import Future
from threading import BoundedSemaphore, Thread

from pydantic import ValidationError

from arkod.application.analysis import AnalysisTimeout, InvalidRecommendation
from arkod.application.ports import StorageError
from arkod.domain.analysis import Recommendation, RecommendationContext, RecommendationTool
from arkod.domain.job import Job, State


class ToolRecommendationAnalyzer:
    def __init__(self, tool: RecommendationTool, *, timeout: float = 2.0):
        self._tool = tool
        self._timeout = timeout
        self._slots = BoundedSemaphore(8)

    def analyze(self, job: Job, *, correlation_id: str) -> Recommendation:
        context = self._context(job)
        raw = self._run_tool(context.copy())
        if not isinstance(raw, dict):
            raise InvalidRecommendation("Ответ Tool должен быть объектом")
        try:
            recommendation = Recommendation.model_validate(raw)
        except ValidationError as exc:
            raise InvalidRecommendation("Ответ Tool не соответствует схеме") from exc

        for fact in recommendation.evidence:
            value = context.get(fact.field)
            if type(fact.value) is not type(value) or fact.value != value:
                raise InvalidRecommendation("Факт не совпадает с контекстом")
        return recommendation

    def _run_tool(self, context: RecommendationContext) -> object:
        if not self._slots.acquire(blocking=False):
            raise StorageError("Все исполнители анализа заняты")

        result = Future()

        def run():
            try:
                result.set_result(self._tool.run(context))
            except Exception as exc:
                result.set_exception(exc)
            finally:
                self._slots.release()

        # Зависший Tool не блокирует HTTP-запрос и завершение приложения.
        try:
            Thread(target=run, name="arkod-recommendation", daemon=True).start()
        except RuntimeError as exc:
            self._slots.release()
            raise StorageError("Не удалось запустить анализ") from exc
        try:
            return result.result(timeout=self._timeout)
        except TimeoutError as exc:
            raise AnalysisTimeout() from exc
        except Exception as exc:
            raise StorageError("Сбой RecommendationTool") from exc

    @staticmethod
    def _context(job: Job) -> RecommendationContext:
        status = "done" if job.state is State.DONE else "failed"
        context = RecommendationContext(
            operation="compare_teams", match_id=job.params["match_id"], status=status,
        )
        if job.state is State.DONE and job.result is not None:
            data = job.result.data or {}
            for team, field in (("home", "home_matches"), ("away", "away_matches")):
                matches = (data.get(team) or {}).get("matches")
                if type(matches) is int:
                    context[field] = matches
            used_match_ids = job.result.meta.get("used_match_ids")
            if isinstance(used_match_ids, list):
                context["sample_size"] = len(used_match_ids)
        if job.state is State.FAILED and job.error_code is not None:
            context["error_code"] = job.error_code
        return context
