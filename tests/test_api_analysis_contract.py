"""Проверки HTTP-контракта с подменяемыми портами анализа и хранения."""

import json
from datetime import UTC, datetime
from unittest.mock import Mock
from uuid import uuid4

import jwt
import pytest

from arkod.application.analysis import (
    AnalysisService, AnalysisTimeout, InvalidRecommendation, ProposalRepository,
    RecommendationAnalyzer,
)
from arkod.domain.analysis import Recommendation
from arkod.infrastructure.mock_recommendation import MockRecommendationTool
from tests.conftest import TEST_SECRET
from tests.test_api_integration import assert_error_response, wait_for_completed_job


@pytest.fixture
def analysis_ports(api_client, monkeypatch):
    proposals = Mock(spec=ProposalRepository)
    proposals.get_for_attempt.return_value = None
    proposals.get_by_id.return_value = None
    proposals.save_or_get.side_effect = lambda proposal: proposal
    analyzer = Mock(spec=RecommendationAnalyzer)
    analyzer.analyze.return_value = Recommendation.model_validate({
        "action": "review_comparison",
        "reason": "Проверьте размер выборки.",
        "evidence": [{"field": "home_matches", "value": 10}],
        "confidence": 1,
    })
    service = AnalysisService(api_client.app.state.repository, proposals, analyzer)
    monkeypatch.setattr(api_client.app.state, "analysis_service", service, raising=False)
    return proposals, analyzer


@pytest.fixture
def completed_job(api_client, auth_headers, create_job_body):
    created = api_client.post(
        "/api/v1/jobs",
        json=create_job_body,
        headers={**auth_headers, "Idempotency-Key": "analysis-contract-key"},
    )
    assert created.status_code == 202
    location = created.headers["Location"]
    wait_for_completed_job(api_client, location, auth_headers)
    return location


def test_analysis_http_contract(api_client, completed_job, auth_headers, analysis_ports):
    proposals, analyzer = analysis_ports
    original = api_client.get(f"{completed_job}/result", headers=auth_headers).json()
    path = f"{completed_job}/analysis"

    absent = api_client.get(path, headers=auth_headers)
    assert absent.status_code == 200
    assert absent.json() == {"job_id": original["job_id"], "proposal": None}
    analyzer.analyze.assert_not_called()

    analyzed = api_client.post(path, headers=auth_headers)
    assert analyzed.status_code == 200
    payload = analyzed.json()["proposal"]
    assert set(payload) == {"id", "status", "created_at", "recommendation", "decision"}
    assert payload["status"] == "pending"
    assert payload["decision"] is None
    assert payload["recommendation"]["confidence"] == 1
    assert analyzer.analyze.call_args.kwargs["correlation_id"] == analyzed.headers["X-Correlation-ID"]

    saved = proposals.save_or_get.call_args.args[0]
    proposals.get_for_attempt.return_value = saved
    proposals.get_by_id.return_value = saved
    assert api_client.get(path, headers=auth_headers).json() == analyzed.json()
    assert api_client.post(path, headers=auth_headers).json() == analyzed.json()
    analyzer.analyze.assert_called_once()

    proposals.record_decision.side_effect = lambda _, decision: saved.model_copy(
        update={"decision": decision}
    )
    response = api_client.post(
        f"/api/v1/proposals/{saved.id}/decision",
        headers=auth_headers,
        json={"choice": "accept", "comment": "  Проверю выборку.  "},
    )
    assert response.status_code == 200
    decided = response.json()["proposal"]
    assert decided["status"] == "accepted"
    assert decided["decision"]["comment"] == "  Проверю выборку.  "
    assert datetime.fromisoformat(decided["decision"]["decided_at"]).utcoffset().total_seconds() == 0
    assert api_client.get(f"{completed_job}/result", headers=auth_headers).json() == original


def test_cannot_accept_stored_proposal_with_wrong_fact(
    api_client, completed_job, auth_headers, analysis_ports,
):
    proposals, _ = analysis_ports
    response = api_client.post(completed_job + "/analysis", headers=auth_headers)
    assert response.status_code == 200
    saved = proposals.save_or_get.call_args.args[0]
    invalid = Recommendation.model_validate({
        **saved.recommendation.model_dump(),
        "evidence": [{"field": "match_id", "value": 999}],
    })
    proposals.get_by_id.return_value = saved.model_copy(update={"recommendation": invalid})
    response = api_client.post(
        f"/api/v1/proposals/{saved.id}/decision", headers=auth_headers,
        json={"choice": "accept", "comment": "Проверено"},
    )
    assert_error_response(response, 502, "INVALID_RECOMMENDATION")
    proposals.record_decision.assert_not_called()


def test_analysis_owner_is_checked_before_analyzer_and_decision(
    api_client, completed_job, auth_headers, analysis_ports,
):
    proposals, analyzer = analysis_ports
    token = jwt.encode(
        {"sub": "another-user", "exp": int(datetime.now(UTC).timestamp()) + 3600},
        TEST_SECRET,
        algorithm="HS256",
    )
    other_headers = {"Authorization": f"Bearer {token}"}
    path = f"{completed_job}/analysis"
    assert_error_response(api_client.post(path), 401, "UNAUTHORIZED")
    assert_error_response(api_client.get(path, headers=other_headers), 404, "NOT_FOUND")
    assert_error_response(api_client.post(path, headers=other_headers), 404, "NOT_FOUND")
    analyzer.analyze.assert_not_called()

    assert api_client.post(path, headers=auth_headers).status_code == 200
    saved = proposals.save_or_get.call_args.args[0]
    proposals.get_by_id.return_value = saved
    response = api_client.post(
        f"/api/v1/proposals/{saved.id}/decision",
        headers=other_headers,
        json={"choice": "reject", "comment": "Чужая задача"},
    )
    assert_error_response(response, 404, "NOT_FOUND")
    proposals.record_decision.assert_not_called()


@pytest.mark.parametrize("body", [
    {"choice": "accept", "comment": " \t\n"},
    {"choice": "confirm", "comment": "Готово"},
    {"choice": "reject", "comment": "Готово", "decided_at": "2026-12-24T00:00:00Z"},
])
def test_decision_body_validated_before_storage(api_client, auth_headers, analysis_ports, body):
    proposals, _ = analysis_ports
    response = api_client.post(
        f"/api/v1/proposals/{uuid4()}/decision", headers=auth_headers, json=body,
    )
    assert_error_response(response, 422, "VALIDATION_ERROR")
    proposals.get_by_id.assert_not_called()


@pytest.mark.parametrize(("error", "status"), [(InvalidRecommendation, 502), (AnalysisTimeout, 504)])
def test_analysis_error_contract(api_client, completed_job, auth_headers, analysis_ports, error, status):
    proposals, analyzer = analysis_ports
    analyzer.analyze.side_effect = error("Внутренние детали Tool")
    response = api_client.post(f"{completed_job}/analysis", headers=auth_headers)
    assert_error_response(response, status, error.code)
    assert "Внутренние детали" not in response.text
    proposals.save_or_get.assert_not_called()


@pytest.mark.parametrize(("status", "code", "reason"), [
    (502, "INVALID_RECOMMENDATION", "evidence_mismatch"),
    (504, "ANALYSIS_TIMEOUT", "timeout"),
])
def test_mock_recovery_and_decision(
    api_client, completed_job, auth_headers, event_log, monkeypatch, status, code, reason,
):
    path = completed_job + "/analysis"
    original = api_client.get(completed_job + "/result", headers=auth_headers).json()
    private = "private-document-content"
    fake_id = uuid4()

    def broken_tool(self, context):
        if status == 504:
            raise TimeoutError(private)
        return {
            "action": "review_comparison", "reason": private, "confidence": 0.8,
            "evidence": [{"field": "sample_size", "value": 999}],
        }

    with monkeypatch.context() as patch:
        patch.setattr(MockRecommendationTool, "run", broken_tool)
        failed = api_client.post(path, headers=auth_headers)
    assert_error_response(failed, status, code)
    assert private not in failed.text
    assert api_client.get(path, headers=auth_headers).json()["proposal"] is None
    assert api_client.get(completed_job + "/result", headers=auth_headers).json() == original
    decision = {"choice": "accept", "comment": private}
    missing = api_client.post(
        f"/api/v1/proposals/{fake_id}/decision", headers=auth_headers, json=decision,
    )
    assert_error_response(missing, 404, "NOT_FOUND")

    analyzed = api_client.post(path, headers=auth_headers)
    assert analyzed.status_code == 200
    proposal = analyzed.json()["proposal"]
    assert proposal["status"] == "pending"
    assert proposal["recommendation"]["evidence"] == [{"field": "sample_size", "value": 10}]
    decided = api_client.post(
        f"/api/v1/proposals/{proposal['id']}/decision", headers=auth_headers, json=decision,
    )
    assert decided.json()["proposal"]["status"] == "accepted"
    assert api_client.get(completed_job + "/result", headers=auth_headers).json() == original

    events = [json.loads(r.getMessage()) for r in event_log.records if r.name == "arkod.events"]
    for secret in (private, auth_headers["Authorization"].split()[1], TEST_SECRET,
                   "analysis-contract-key"):
        assert secret not in json.dumps(events)
    audit = {e["event"]: e for e in events}
    assert audit["analysis_failed"]["reason"] == reason
    assert audit["analysis_failed"]["code"] == code
    assert audit["analysis_failed"]["proposal_id"] is None
    assert analyzed.headers["X-Correlation-ID"] != decided.headers["X-Correlation-ID"]
    for name, response in (("analysis_failed", failed), ("analysis_requested", analyzed),
                           ("operator_decision", decided)):
        assert audit[name]["correlation_id"] == response.headers["X-Correlation-ID"]
        assert audit[name]["job_id"] == original["job_id"]
        if response.status_code == 200:
            assert audit[name]["proposal_id"] == proposal["id"]
