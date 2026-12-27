from threading import Event
from unittest.mock import Mock

import pytest

from arkod.application.analysis import AnalysisTimeout, InvalidRecommendation
from arkod.application.recommendation import ToolAnalyzer
from arkod.domain.job import Job
from arkod.domain.tool.models import ToolResult
from arkod.infrastructure.mock_recommendation import MockRecommendationTool


@pytest.fixture
def job():
    job = Job(1, "compare_teams", {"match_id": 123, "token": "secret"})
    job.start()
    job.finish(ToolResult(
        "ok",
        {"home": {"matches": 2, "name": "private"}, "away": {"matches": 3},
         "document": "private"},
        None, {"used_match_ids": [11, 12, 13], "key": "secret"},
    ))
    return job


def test_context_and_mutation(job):
    def tamper(context):
        assert context == {
            "operation": "compare_teams", "match_id": 123, "status": "done",
            "home_matches": 2, "away_matches": 3, "sample_size": 3,
        }
        context["sample_size"] = 99
        return MockRecommendationTool().run(context)

    tool = Mock()
    tool.run.side_effect = tamper
    with pytest.raises(InvalidRecommendation) as error:
        ToolAnalyzer(tool).analyze(job, correlation_id="request")
    assert error.value.reason == "evidence_mismatch"


@pytest.mark.parametrize(("code", "action"), [
    ("NOT_ENOUGH_DATA", "check_match_history"),
    ("SOURCE_BAD_DATA", "check_data_source"),
])
def test_failed_job(code, action):
    job = Job(1, "compare_teams", {"match_id": 42})
    job.start()
    job.fail(code, "private document")
    tool = Mock(wraps=MockRecommendationTool())
    result = ToolAnalyzer(tool).analyze(job, correlation_id="request")
    tool.run.assert_called_once_with({
        "operation": "compare_teams", "match_id": 42, "status": "failed", "error_code": code,
    })
    assert result.action == action


@pytest.mark.parametrize("change", [
    {"action": "restart"}, {"reason": "  "}, {"evidence": []},
    {"confidence": -0.01}, {"confidence": 1.01}, {"confidence": float("nan")},
    {"confidence": float("inf")}, {"confidence": True}, {"confidence": "1"},
    {"status": "done"}, {"decision": "accept"}, {"job": {"status": "failed"}},
    {"operator_comment": "ok"},
    {"evidence": [{"field": "match_id", "value": 123, "decision": "accept"}]},
    {"evidence": [{"field": "match_id", "value": "123"}]},
    {"evidence": [{"field": "error_code", "value": "SOURCE_BAD_DATA"}]},
    {"evidence": [{"field": "match_id", "value": 123}, {"field": "away_matches", "value": 1}]},
])
def test_invalid_response(job, change):
    tool = Mock()
    tool.run.return_value = {
        "action": "review_comparison", "reason": "Проверка", "confidence": 1,
        "evidence": [{"field": "match_id", "value": 123}],
    } | change
    with pytest.raises(InvalidRecommendation):
        ToolAnalyzer(tool).analyze(job, correlation_id="request")


def test_deadline_does_not_wait_for_tool(job):
    release = Event()
    tool = Mock()
    tool.run.side_effect = lambda _: release.wait(5)
    try:
        with pytest.raises(AnalysisTimeout):
            ToolAnalyzer(tool, timeout=0.05).analyze(job, correlation_id="request")
    finally:
        release.set()
