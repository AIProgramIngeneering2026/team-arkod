"""Ограниченный вход Tool и проверка рекомендации до записи предложения."""

from concurrent.futures import Future
from threading import BoundedSemaphore, Thread

from pydantic import ValidationError

from arkod.application.analysis import (
    AnalysisTimeout, InvalidRecommendation, check_evidence, recommendation_context,
)
from arkod.domain.analysis import Recommendation, RecommendationContext, RecommendationTool
from arkod.domain.job import Job


class ToolAnalyzer:
    def __init__(self, tool: RecommendationTool, *, timeout: float = 3.0):
        self._tool = tool
        self._timeout = timeout
        self._slots = BoundedSemaphore(8)

    def _invoke(self, context: RecommendationContext) -> object:
        # Зависший Tool удерживает слот, но не блокирует ответ или остановку API.
        if not self._slots.acquire(blocking=False):
            raise AnalysisTimeout()
        future = Future()

        def run():
            try:
                future.set_result(self._tool.run(context))
            except Exception as exc:
                future.set_exception(exc)
            finally:
                self._slots.release()

        try:
            Thread(target=run, daemon=True, name="recommendation-tool").start()
        except RuntimeError:
            self._slots.release()
            raise AnalysisTimeout() from None
        try:
            return future.result(timeout=self._timeout)
        except TimeoutError:
            raise AnalysisTimeout() from None
        except Exception:
            raise InvalidRecommendation("tool_error") from None

    def analyze(self, job: Job, *, correlation_id: str) -> Recommendation:
        context = recommendation_context(job)
        # Все значения скалярные. Изменения копии не влияют на сверку фактов.
        raw = self._invoke(context.copy())
        if not isinstance(raw, dict):
            raise InvalidRecommendation("invalid_schema")
        try:
            recommendation = Recommendation.model_validate(raw)
        except ValidationError:
            raise InvalidRecommendation("invalid_schema") from None
        check_evidence(recommendation, context)
        return recommendation
