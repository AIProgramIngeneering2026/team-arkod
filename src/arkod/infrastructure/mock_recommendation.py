"""Локальный RecommendationTool без доступа к Job и внешним сервисам."""

from arkod.domain.analysis import RecommendationContext


class MockRecommendationTool:
    name = "mock_recommendation"
    version = "1.0"

    def run(self, context: RecommendationContext) -> dict:
        if context["status"] == "done":
            action = "review_comparison"
            reason = "Проверьте размер выборки и результат сравнения команд."
            field = "sample_size" if "sample_size" in context else "status"
        elif context.get("error_code") == "NOT_ENOUGH_DATA":
            action = "check_match_history"
            reason = "Недостаточно матчей. Проверьте полноту истории команд."
            field = "error_code"
        else:
            action = "check_data_source"
            reason = "Проверьте доступность источника и причину ошибки сравнения."
            field = "error_code" if "error_code" in context else "status"

        return {
            "action": action,
            "reason": reason,
            "evidence": [{"field": field, "value": context[field]}],
            "confidence": 0.9,
        }
