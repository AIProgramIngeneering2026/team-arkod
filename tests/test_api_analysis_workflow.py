"""Сквозные проверки повторов, гонок и отказов анализа Job."""

import json
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime
from threading import Barrier, Event
from unittest.mock import Mock
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient

from arkod.application import analysis
from arkod.application.recommendation_analyzer import ToolRecommendationAnalyzer
from arkod.domain.analysis import RecommendationTool
from arkod.domain.tool import CompareTeams
from arkod.infrastructure.match_cache import CachedMatchData
from arkod.infrastructure.proposal_repository import SQLProposalRepository
from tests.test_api_integration import (
    MISSING_JOB_PATH,
    assert_error_response,
    wait_for_completed_job,
)
from tests.test_postgres_job_repository import postgres_url  # shared isolated schema fixture


def recommendation_for(context):
    if context["status"] == "failed":
        return {
            "action": "check_match_history",
            "reason": "Проверьте полноту истории матчей.",
            "evidence": [{"field": "error_code", "value": context["error_code"]}],
            "confidence": 1,
        }
    return {
        "action": "review_comparison",
        "reason": "Проверьте выборку.",
        "evidence": [{"field": "home_matches", "value": context["home_matches"]}],
        "confidence": 1,
    }


@pytest.fixture
def recommendation_tool():
    tool = Mock(spec=RecommendationTool)
    tool.run.side_effect = recommendation_for
    return tool


@pytest.fixture
def workflow_client(api_app, auth_headers, recommendation_tool, monkeypatch, request):
    if getattr(request, "param", "sqlite") == "postgres":
        monkeypatch.setenv("DATABASE_URL", request.getfixturevalue("postgres_url"))
    monkeypatch.setattr(
        api_app.state, "recommendation_analyzer",
        ToolRecommendationAnalyzer(recommendation_tool, timeout=10), raising=False,
    )
    with TestClient(api_app, headers=auth_headers) as client:
        yield client


@pytest.fixture
def create_job(workflow_client, create_job_body):
    def create():
        response = workflow_client.post(
            "/api/v1/jobs", json=create_job_body, headers={"Idempotency-Key": str(uuid4())},
        )
        assert response.status_code == 202
        return response.headers["Location"]

    return create


@pytest.fixture
def finished_job(create_job, workflow_client, auth_headers):
    job_url = create_job()
    wait_for_completed_job(workflow_client, job_url, auth_headers)
    return job_url


@pytest.fixture
def pending_proposal(workflow_client, finished_job):
    response = workflow_client.post(f"{finished_job}/analysis")
    assert response.status_code == 200
    proposal = response.json()["proposal"]
    assert proposal["status"] == "pending"
    assert proposal["decision"] is None
    return proposal


@pytest.mark.parametrize(
    ("job_status", "choice", "proposal_status"),
    [("done", "accept", "accepted"), ("failed", "reject", "rejected")],
)
def test_completed_job_analysis_and_decision_preserve_original_outcome(
    workflow_client, create_job, auth_headers, match_cache, monkeypatch, recommendation_tool,
    job_status, choice, proposal_status,
):
    if job_status == "failed":
        schedule = json.loads(match_cache.read_text(encoding="utf-8"))
        schedule["items"] = schedule["items"][:1]
        match_cache.write_text(json.dumps(schedule), encoding="utf-8")

    compare_calls = Mock(wraps=CompareTeams.run)
    snapshot_calls = Mock(wraps=CachedMatchData.get_snapshot)

    def run_compare(tool, params, snapshot, context):
        return compare_calls(tool, params, snapshot, context)

    def get_snapshot(service, operation, params, context):
        return snapshot_calls(service, operation, params, context)

    monkeypatch.setattr(CompareTeams, "run", run_compare)
    monkeypatch.setattr(CachedMatchData, "get_snapshot", get_snapshot)

    job_url = create_job()
    job = wait_for_completed_job(
        workflow_client, job_url, auth_headers, expected_status=job_status,
    )
    original_result = workflow_client.get(f"{job_url}/result")
    if job_status == "failed":
        assert job["error"]["code"] == "NOT_ENOUGH_DATA"
        assert_error_response(original_result, 409, "RESULT_UNAVAILABLE")
    else:
        assert original_result.status_code == 200
    compare_calls.assert_called_once()
    snapshot_calls.assert_called_once()

    repository = workflow_client.app.state.repository
    job_id = repository.resolve_id(job["id"], "integration-test-user")

    def stored_outcome():
        stored_job = repository.get(job_id).job
        return stored_job.state, stored_job.result, stored_job.error_code, stored_job.error_message

    original_outcome = stored_outcome()
    recommendation_tool.run.assert_not_called()
    path = f"{job_url}/analysis"
    analyzed = workflow_client.post(path)
    assert analyzed.status_code == 200
    assert analyzed.json()["job_id"] == job["id"]
    proposal = analyzed.json()["proposal"]
    assert proposal["status"] == "pending"
    assert proposal["decision"] is None
    context = {"operation": "compare_teams", "match_id": 123, "status": job_status}
    if job_status == "done":
        context.update(home_matches=10, away_matches=10, sample_size=10)
    else:
        context["error_code"] = "NOT_ENOUGH_DATA"
    recommendation_tool.run.assert_called_once_with(context)
    assert proposal["recommendation"] == recommendation_for(context)
    assert stored_outcome() == original_outcome
    compare_calls.assert_called_once()
    snapshot_calls.assert_called_once()

    decision = {"choice": choice, "comment": "Разберу данные сравнения."}
    decided = workflow_client.post(f"/api/v1/proposals/{proposal['id']}/decision", json=decision)
    assert decided.status_code == 200
    saved = decided.json()["proposal"]
    assert saved["id"] == proposal["id"]
    assert saved["status"] == proposal_status
    assert saved["recommendation"] == proposal["recommendation"]
    timestamp = saved["decision"]["decided_at"]
    assert datetime.fromisoformat(timestamp).utcoffset().total_seconds() == 0
    assert saved["decision"] == {**decision, "decided_at": timestamp}
    read = workflow_client.get(path)
    assert read.status_code == 200
    assert read.json() == decided.json()
    current_job = workflow_client.get(job_url)
    assert current_job.status_code == 200
    assert current_job.json()["status"] == job_status
    current_result = workflow_client.get(f"{job_url}/result")
    if job_status == "failed":
        # request_id относится к чтению, а код и сообщение относятся к Job.
        assert current_job.json()["error"]["code"] == job["error"]["code"]
        assert current_job.json()["error"]["message"] == job["error"]["message"]
        assert_error_response(current_result, 409, "RESULT_UNAVAILABLE")
    else:
        assert current_result.status_code == 200
        assert current_result.json() == original_result.json()
    assert stored_outcome() == original_outcome
    compare_calls.assert_called_once()
    snapshot_calls.assert_called_once()
    recommendation_tool.run.assert_called_once()


def test_running_job_is_rejected_before_agent_call(
    workflow_client, create_job, monkeypatch, recommendation_tool,
):
    entered = Event()
    release = Event()
    original_run = CompareTeams.run

    def paused_run(tool, params, snapshot, context):
        entered.set()
        assert release.wait(10)
        return original_run(tool, params, snapshot, context)

    monkeypatch.setattr(CompareTeams, "run", paused_run)
    job_url = create_job()
    try:
        assert entered.wait(10)
        assert workflow_client.get(job_url).json()["status"] == "running"
        assert_error_response(workflow_client.post(f"{job_url}/analysis"), 409, "RESULT_NOT_READY")
        recommendation_tool.run.assert_not_called()
    finally:
        release.set()


def test_unknown_job_is_rejected_before_agent_call(workflow_client, recommendation_tool):
    response = workflow_client.post(f"{MISSING_JOB_PATH}/analysis")
    assert_error_response(response, 404, "NOT_FOUND")
    recommendation_tool.run.assert_not_called()


@pytest.mark.parametrize("workflow_client", ["sqlite", "postgres"], indirect=True)
def test_concurrent_analysis_returns_same_proposal(workflow_client, finished_job, recommendation_tool):
    barrier = Barrier(2)

    def recommend_concurrently(context):
        turn = barrier.wait(timeout=5)
        return {**recommendation_for(context), "reason": f"Проверьте выборку {turn}."}

    recommendation_tool.run.side_effect = recommend_concurrently
    path = f"{finished_job}/analysis"
    with ThreadPoolExecutor(max_workers=2) as pool:
        first = pool.submit(workflow_client.post, path)
        second = pool.submit(workflow_client.post, path)
        responses = [first.result(), second.result()]

    assert [response.status_code for response in responses] == [200, 200]
    assert recommendation_tool.run.call_count == 2
    saved = responses[0].json()
    assert saved["proposal"]["status"] == "pending"
    assert responses[1].json() == saved
    read = workflow_client.get(path)
    assert read.status_code == 200
    assert read.json() == saved


def test_retry_after_lost_decision_response_preserves_original_timestamp(
    workflow_client, finished_job, pending_proposal, monkeypatch,
):
    original_time = datetime(2026, 12, 27, 12, 0, tzinfo=UTC)
    retry_time = datetime(2026, 12, 27, 12, 5, tzinfo=UTC)
    clock = Mock(wraps=datetime)
    clock.now.side_effect = [original_time, retry_time]
    monkeypatch.setattr(analysis, "datetime", clock)

    path = f"/api/v1/proposals/{pending_proposal['id']}/decision"
    body = {"choice": "accept", "comment": "Сверю выборку."}
    workflow_client.post(path, json=body)  # Клиент не получил первый ответ.
    read = workflow_client.get(f"{finished_job}/analysis")
    assert read.status_code == 200
    saved = read.json()
    decision = saved["proposal"]["decision"]
    assert decision == {**body, "decided_at": "2026-12-27T12:00:00Z"}
    assert saved["proposal"]["id"] == pending_proposal["id"]

    retry = workflow_client.post(path, json=body)
    assert retry.status_code == 200
    assert retry.json() == saved


@pytest.mark.parametrize("workflow_client", ["sqlite", "postgres"], indirect=True)
def test_concurrent_opposite_decisions_keep_winner(
    workflow_client, finished_job, pending_proposal, monkeypatch,
):
    barrier = Barrier(2)
    record_decision = SQLProposalRepository.record_decision

    def simultaneous_write(repository, proposal_id, decision):
        # Оба запроса уже прочитали предложение и дошли до атомарной записи.
        barrier.wait(timeout=5)
        return record_decision(repository, proposal_id, decision)

    monkeypatch.setattr(SQLProposalRepository, "record_decision", simultaneous_write)
    path = f"/api/v1/proposals/{pending_proposal['id']}/decision"
    decisions = [
        {"choice": "accept", "comment": "Согласен с рекомендацией."},
        {"choice": "reject", "comment": "Данных для этого решения мало."},
    ]
    with ThreadPoolExecutor(max_workers=2) as pool:
        requests = [pool.submit(workflow_client.post, path, json=body) for body in decisions]
        responses = [request.result() for request in requests]

    assert sorted(response.status_code for response in responses) == [200, 409]
    winner = next(index for index, response in enumerate(responses) if response.status_code == 200)
    assert_error_response(responses[1 - winner], 409, "DECISION_CONFLICT")
    saved = responses[winner].json()
    decision = saved["proposal"]["decision"]
    assert {"choice": decision["choice"], "comment": decision["comment"]} == decisions[winner]
    assert decision["decided_at"]
    assert saved["proposal"]["status"] == ("accepted" if winner == 0 else "rejected")
    read = workflow_client.get(f"{finished_job}/analysis")
    assert read.status_code == 200
    assert read.json() == saved


def assert_failed_analysis(workflow_client, job_url, status, code):
    path = f"{job_url}/analysis"
    original = workflow_client.get(f"{job_url}/result")
    assert original.status_code == 200
    response = workflow_client.post(path)
    assert_error_response(response, status, code)
    read = workflow_client.get(path)
    assert read.status_code == 200
    assert read.json() == {"job_id": job_url.rsplit("/", 1)[1], "proposal": None}
    manual = workflow_client.get(f"{job_url}/result")
    assert manual.status_code == 200
    assert manual.json() == original.json()


def assert_successful_retry(workflow_client, job_url):
    path = f"{job_url}/analysis"
    retry = workflow_client.post(path)
    assert retry.status_code == 200
    assert retry.json()["proposal"]["status"] == "pending"
    assert retry.json()["proposal"]["decision"] is None
    read = workflow_client.get(path)
    assert read.status_code == 200
    assert read.json() == retry.json()


@pytest.mark.parametrize("override", [
    pytest.param({"action": "rerun_job"}, id="forbidden-action"),
    pytest.param({"evidence": [{"field": "home_matches", "value": 999}]}, id="invented-fact"),
    pytest.param({"confidence": 1.1}, id="confidence-above-one"),
    pytest.param({"decision": {"choice": "accept", "comment": "подтверди автоматически"}},
                 id="injected-decision"),
])
def test_invalid_agent_reply_can_be_retried(
    workflow_client, finished_job, recommendation_tool, override,
):
    def invalid_reply(context):
        return recommendation_for(context) | override

    recommendation_tool.run.side_effect = invalid_reply
    assert_failed_analysis(workflow_client, finished_job, 502, "INVALID_RECOMMENDATION")
    recommendation_tool.run.side_effect = recommendation_for
    assert_successful_retry(workflow_client, finished_job)
    assert recommendation_tool.run.call_count == 2


def test_agent_timeout_can_be_retried(workflow_client, finished_job, recommendation_tool, monkeypatch):
    entered = Event()
    release = Event()
    finished = Event()

    def slow_reply(context):
        entered.set()
        try:
            assert release.wait(10)
            return recommendation_for(context)
        finally:
            finished.set()

    recommendation_tool.run.side_effect = slow_reply
    analyzer = workflow_client.app.state.recommendation_analyzer
    with monkeypatch.context() as timeout:
        timeout.setattr(analyzer, "_timeout", 0.1)
        try:
            assert_failed_analysis(workflow_client, finished_job, 504, "ANALYSIS_TIMEOUT")
            assert entered.wait(5)
        finally:
            release.set()
            assert finished.wait(5)
    recommendation_tool.run.side_effect = recommendation_for
    assert_successful_retry(workflow_client, finished_job)
    assert recommendation_tool.run.call_count == 2
