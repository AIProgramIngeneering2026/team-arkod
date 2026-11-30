
import itertools

import pytest

from arkod.domain.job import TERMINAL, TRANSITIONS, InvalidTransition, Job, State


ALL_COMMANDS = [
    "start",
    "wait_quota",
    "resume",
    "finish",
    "fail",
    "expire_quota",
    "cancel",
    "recover",
]


def call(job, cmd):
    if cmd == "finish":
        return job.finish({"ok": 1})
    if cmd == "fail":
        return job.fail("INTERNAL_ERROR", "err")
    return getattr(job, cmd)()


def make(*cmds):
    job = Job(1, "compare")
    for command in cmds:
        call(job, command)
    return job


# --- Обычный жизненный цикл ---

def test_job_start_and_finish_successfully():
    job = make("start", "finish")

    assert job.state == State.DONE
    assert job.result == {"ok": 1}
    assert job.active_tools == 0


def test_job_resume_after_quota_wait_successfully():
    job = make("start", "wait_quota")

    assert job.state == State.WAITING_QUOTA
    assert job.active_tools == 0

    job.resume()
    job.finish("r")

    assert job.state == State.DONE


def test_job_fail_from_running_sets_failed_state():
    job = make("start")
    job.fail("INTERNAL_ERROR", "boom")

    assert job.state == State.FAILED
    assert (job.error_code, job.error_message) == ("INTERNAL_ERROR", "boom")


def test_job_quota_expiration_sets_failed_state():
    job = make("start", "wait_quota", "expire_quota")

    assert job.state == State.FAILED
    assert "лимит" in job.error_message


# --- Проверка таблицы переходов ---

EXPECTED = {
    ("start", State.CREATED): State.RUNNING,
    ("wait_quota", State.RUNNING): State.WAITING_QUOTA,
    ("resume", State.WAITING_QUOTA): State.RUNNING,
    ("finish", State.RUNNING): State.DONE,
    ("fail", State.RUNNING): State.FAILED,
    ("expire_quota", State.WAITING_QUOTA): State.FAILED,
    ("cancel", State.CREATED): State.CANCELLED,
    ("cancel", State.RUNNING): State.CANCELLED,
    ("cancel", State.WAITING_QUOTA): State.CANCELLED,
    ("recover", State.RUNNING): State.CREATED,
}

INVALID = [
    (command, state)
    for command in ALL_COMMANDS
    for state in State
    if (command, state) not in EXPECTED and command != "recover"
]

PATH_TO = {
    State.CREATED: [],
    State.RUNNING: ["start"],
    State.WAITING_QUOTA: ["start", "wait_quota"],
    State.DONE: ["start", "finish"],
    State.FAILED: ["start", "fail"],
    State.CANCELLED: ["cancel"],
}


@pytest.mark.parametrize(
    "cmd,state",
    sorted(EXPECTED, key=lambda item: (item[0], item[1].value)),
)
def test_job_allowed_transition_changes_state(cmd, state):
    job = make(*PATH_TO[state])

    call(job, cmd)

    assert job.state == EXPECTED[(cmd, state)]


def test_job_transition_table_matches_requirements_diagram():
    assert dict(TRANSITIONS) == EXPECTED


@pytest.mark.parametrize("cmd,state", INVALID)
def test_job_invalid_transition_preserves_state(cmd, state):
    job = make(*PATH_TO[state])
    before = (job.state, job.result, job.error_code, job.active_tools)

    with pytest.raises(InvalidTransition):
        call(job, cmd)

    assert (job.state, job.result, job.error_code, job.active_tools) == before


# --- Проверка повторного запуска и количества активных Tool ---

@pytest.mark.parametrize(
    "chain",
    [
        ["start", "start"],
        ["start", "resume"],
        ["start", "wait_quota", "resume", "resume"],
    ],
)
def test_job_rejects_repeated_start_or_resume_commands(chain):
    job = Job(1, "x")

    for command in chain[:-1]:
        call(job, command)

    with pytest.raises(InvalidTransition):
        call(job, chain[-1])

    assert job.active_tools <= 1


def test_job_cancelled_running_task_rejects_new_tool_start():
    job = make("start", "cancel")

    with pytest.raises(InvalidTransition):
        job.start()

    with pytest.raises(InvalidTransition):
        job.resume()

    assert job.active_tools == 1


# --- Проверка восстановления Job ---

def test_job_recovery_allows_task_to_restart():
    job = make("start")

    job.recover()

    assert job.state == State.CREATED
    assert job.active_tools == 0

    with pytest.raises(InvalidTransition):
        job.finish("late")

    job.start()

    assert job.state == State.RUNNING
    assert job.active_tools == 1


def test_job_start_recover_start_restores_running_state():
    job = Job(1, "x")

    job.start()
    assert job.state == State.RUNNING

    job.recover()
    assert job.state == State.CREATED
    assert job.active_tools == 0

    job.start()

    assert job.state == State.RUNNING
    assert job.active_tools == 1


def test_job_recover_outside_running_state_does_not_change_state():
    for chain in (
        [],
        ["start", "wait_quota"],
        ["start", "finish"],
        ["start", "fail"],
        ["cancel"],
    ):
        job = make(*chain)
        before = job.state

        job.recover()

        assert job.state == before


# --- Проверка отмены ---

def test_job_cancel_sets_is_cancelled_flag():
    job = make("start")

    assert not job.is_cancelled

    job.cancel()

    assert job.is_cancelled


@pytest.mark.parametrize(
    "chain",
    [
        ["start", "cancel"],
        ["cancel"],
        ["start", "wait_quota", "cancel"],
    ],
)
@pytest.mark.parametrize(
    "late",
    ["finish", "fail", "resume", "start", "expire_quota"],
)
def test_job_cancelled_state_rejects_late_commands(chain, late):
    job = make(*chain)

    with pytest.raises(InvalidTransition):
        call(job, late)

    assert job.state == State.CANCELLED
    assert job.result is None


# --- Проверка конечных состояний ---

def test_job_failed_state_rejects_finish_command():
    job = make("start", "fail")

    with pytest.raises(InvalidTransition):
        job.finish("x")

    assert job.state == State.FAILED
    assert job.result is None


@pytest.mark.parametrize("cmd", ["finish", "fail"])
def test_job_created_state_rejects_completion_commands(cmd):
    job = Job(1, "x")

    with pytest.raises(InvalidTransition):
        call(job, cmd)

    assert job.state == State.CREATED


def test_job_waiting_quota_state_rejects_finish_command():
    job = make("start", "wait_quota")

    with pytest.raises(InvalidTransition):
        job.finish("x")


@pytest.mark.parametrize(
    "cmd",
    ["start", "resume", "wait_quota", "cancel"],
)
def test_job_done_state_rejects_further_commands(cmd):
    job = make("start", "finish")

    with pytest.raises(InvalidTransition):
        call(job, cmd)

    assert job.state == State.DONE


# --- Перебор последовательностей команд и проверка инвариантов ---

def test_job_all_command_sequences_preserve_lifecycle_invariants():
    for chain in itertools.product(ALL_COMMANDS, repeat=6):
        job = Job(1, "x")
        was_running = False
        final = None

        for command in chain:
            try:
                call(job, command)
            except InvalidTransition:
                pass

            was_running |= job.state == State.RUNNING

            # З1: одновременно активен не более чем один Tool
            assert job.active_tools <= 1

            # З3, З4, З6: конечное состояние нельзя изменить
            if final is not None:
                assert job.state == final

            if job.state in TERMINAL:
                final = job.state

            # З5: Job не может завершиться без запуска
            if job.state == State.DONE:
                assert was_running

            # З2: состояние RUNNING предполагает активный Tool
            if job.state == State.RUNNING:
                assert job.active_tools == 1

        if final == State.DONE:
            assert job.result is not None


# --- Проверка временных меток жизненного цикла ---

@pytest.mark.parametrize(
    ("commands", "expected_state", "is_terminal"),
    [
        ([], State.CREATED, False),
        (["start"], State.RUNNING, False),
        (["start", "wait_quota"], State.WAITING_QUOTA, False),
        (["start", "finish"], State.DONE, True),
        (["start", "fail"], State.FAILED, True),
        (["cancel"], State.CANCELLED, True),
    ],
    ids=[
        "created",
        "running",
        "waiting-quota",
        "done",
        "failed",
        "cancelled-before-start",
    ],
)
def test_job_lifecycle_timestamps_match_state(
    commands,
    expected_state,
    is_terminal,
):
    # Arrange
    job = Job(1, "compare_teams")

    # Act
    for command in commands:
        if command == "finish":
            job.finish({"matches": 10})
        elif command == "fail":
            job.fail("INTERNAL_ERROR", "Unexpected error")
        else:
            getattr(job, command)()

    # Assert
    assert job.state == expected_state

    if commands:
        assert job.updated_at is not None
        assert job.updated_at.tzinfo is not None
    else:
        assert job.updated_at is None

    if "start" in commands:
        assert job.started_at is not None
        assert job.started_at.tzinfo is not None
    else:
        assert job.started_at is None

    if is_terminal:
        assert job.finished_at is not None
        assert job.finished_at.tzinfo is not None

        # updated_at и finished_at устанавливаются одновременно
        assert job.updated_at == job.finished_at
    else:
        assert job.finished_at is None

    # Job не может завершиться раньше, чем началась работа
    if job.started_at is not None and job.finished_at is not None:
        assert job.started_at <= job.finished_at