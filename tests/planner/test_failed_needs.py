"""A failed task's need takes its action from what lifts its cause (failures.CAUSES lift), never from its status
alone: Retry only when a new run can pass now, the task's page when a person's step comes first, and no need for
a cause Muxxy waits out."""

import pytest

from meta_harness.planner import actions
from meta_harness.supervisor import failures, moves

# The reason a workflow writes beside a few causes, where the need's sentence reads its words (said.py STOPS).
REASONS = {
    "nothing_changed": "pi changed nothing",
    "max_turns": "run 1 on harness:pi/claude:opus ended for good: ended ERROR (max_turns): None",
    "HarnessConfigError": "HarnessConfigError: the profile names no model",
    "spend_limit_used": "the task spent its $5.00 spend limit after 3 runs",
    "sandbox_blocked": "run 1 ended blocked: the sandbox refused a host; it needs egress to it",
}


def _task(cause: str) -> dict:
    """A task that failed with this cause, recorded as a workflow records it: the cause beside the reason."""
    reason = REASONS.get(cause, f"{cause}: the run stopped")
    return {"status": "failed", "status_reason": reason, "reason_kind": "run_error", "reason_facts": {"cause": cause}}


GOAL = {"id": "g-1", "label": "mh:x", "status": "active", "autonomy": "standard"}
# What the Task Manager records for a failed task it asks a person about, by the kind of lift.
ASKED = {"owner": "operator", "situation": "failed", "reason": "the task failed on its own work", "moves": ["retry"]}


def _need(task: dict) -> list[tuple[str, str]]:
    task = {"id": "t-1", "name": "Settings data", "pr_url": None, **task}
    link = {"ref": "mh:i-1", "state": "open", "task_id": "t-1"}
    return [(need["action"], need["task_id"]) for need in actions.for_goal(GOAL, [link], [task])]


def _expected(lift: str, standing: bool) -> list[tuple[str, str]]:
    if lift == failures.WAIT:
        # Only once what it waited for is back does the Task Manager ask a person, and then a new run can pass.
        return [("retry", "t-1")] if standing else []
    return [("retry" if lift == failures.RUN else "open_task", "t-1")]


@pytest.mark.parametrize("cause", sorted(failures.CAUSES))
def test_a_failed_tasks_need_is_what_lifts_its_cause(cause: str):
    lift = failures.CAUSES[cause].lift
    assert _need(_task(cause)) == _expected(lift, standing=False), f"{cause}: before the Task Manager looks"
    asked = {**_task(cause), "standing": ASKED}
    assert _need(asked) == _expected(lift, standing=True), f"{cause}: asked of a person"


def test_a_failed_tasks_action_is_never_chosen_from_its_status_alone():
    """The same status gives each of the three answers, by its cause."""
    found = {cause: _need(_task(cause)) for cause in ("WorkerShutdown", "sandbox_blocked", "model_error")}
    assert found == {
        "WorkerShutdown": [("retry", "t-1")],
        "sandbox_blocked": [("open_task", "t-1")],
        "model_error": [],
    }


def test_a_task_stopped_for_work_that_is_not_there_yet_offers_no_retry():
    """Two console tasks ran before the work they needed and stopped blocked. Both offered Retry, which would run
    them again into the same wall."""
    blocked = {
        **_task("sandbox_blocked"),
        "standing": {
            "owner": "operator",
            "situation": "needs_sandbox_change",
            "reason": "the sandbox, the run profile or a missing permission stopped the task's run",
            "ask": "Edit the issue to fit what the sandbox allows, or ask a sysadmin to allow what it needs, then "
            "retry the task.",
            "moves": ["edit_issue", "open_egress_setting", "retry", "cancel"],
        },
    }
    [need] = actions.for_goal(GOAL, [{"ref": "mh:i-1", "state": "open", "task_id": "t-1"}], [{"id": "t-1", **blocked}])
    assert (need["action"], need["asks"]) == ("open_task", "Edit the issue")
    assert "Edit the issue" in need["what"] and "Retry runs it again" not in need["what"]


@pytest.mark.parametrize("cause", ["nothing_changed", "max_turns", "HarnessConfigError", "spend_limit_used"])
def test_a_person_step_need_says_what_stopped_it_and_the_step(cause: str):
    task = {"id": "t-1", "name": "Settings data", **_task(cause), "standing": ASKED}
    [need] = actions.for_goal(GOAL, [{"ref": "mh:i-1", "state": "open", "task_id": "t-1"}], [task])
    assert need["action"] == "open_task"
    assert need["asks"] == actions.LIFT_ASKS[failures.CAUSES[cause].lift], "named for the step, not for reading"
    assert need["what"].startswith("Settings data failed. ")
    assert "Retry runs it again" not in need["what"] and "could not tell why" not in need["what"]


def test_a_failed_task_a_new_run_can_pass_still_gets_retry():
    for cause in ("WorkerShutdown", "PlannerUnavailable", "cut_off"):
        [need] = actions.for_goal(
            GOAL,
            [{"ref": "mh:i-1", "state": "open", "task_id": "t-1"}],
            [{"id": "t-1", "name": "Settings data", **_task(cause), "standing": ASKED}],
        )
        assert need["action"] == "retry", cause
        assert need["what"].endswith("Retry runs it again."), cause


def test_every_person_step_a_cause_or_a_permission_names_has_its_label():
    named = {cause.lift for cause in failures.CAUSES.values()} | set(failures.PERMISSION_LIFTS.values())
    named |= set(failures.DIAGNOSIS_LIFTS.values())
    # A move Muxxy takes itself, such as resolving a conflict or a stronger model's fix rounds, is asked on a review
    # the fixes did not settle.
    steps = named - {failures.RUN, failures.WAIT, *moves.TAKEN_AT_YOLO}
    assert steps <= set(actions.LIFT_ASKS), steps - set(actions.LIFT_ASKS)


def test_a_wait_muxxy_watches_is_not_the_operators_until_the_task_manager_says():
    assert not actions.waits_on_operator(_task("model_error"))
    assert actions.waits_on_operator(_task("nothing_changed"))
    assert actions.after_failure(_task("model_error")) == ""
    outside = {**_task("model_error"), "standing": {"owner": "outside", "situation": "waits_on_outside"}}
    assert actions.after_failure(outside) == "" and not actions.waits_on_operator(outside)
