"""A task whose review loop ended on a pull request's check that stopped (failures.of_check) is worded as what
happened, wherever it is shown: its card, what it needs of a person, its issue's tracker and the plan board. None of
them says a review has findings, since no review ran."""

import pytest

from meta_harness.planner import actions, board, tracker_progress
from meta_harness.supervisor import explain, failures

PR = "https://github.com/o/r/pull/7"
# The check's data as the run records it (workflows._stop_facts): said.py words it.
FACTS = {
    "check": ["console web app"],
    "check_stop": "time_limit",
    "limit_seconds": 600,
    "usual_seconds": 480,
    "started": True,
}
ACTIVE = {"id": "g-1", "label": "mh:x", "status": "active", "auto_merge": False}
LINK = {"ref": "mh:i-4", "state": "open", "task_id": "t-4"}


def _task(cause: str) -> dict:
    return {
        "id": "t-4",
        "name": "Add a cache",
        "repo": "o/r",
        "status": "review_unresolved",
        "pr_url": PR,
        "status_reason": "Console web app stopped.",
        "reason_kind": cause,
        "reason_facts": FACTS,
    }


def _no_findings(*texts: str) -> None:
    for text in texts:
        assert "finding" not in text.lower() and "review still" not in text.lower(), text


@pytest.mark.parametrize("cause", failures.CHECK_CAUSES)
def test_its_card_says_what_stopped_and_how_it_goes_on(cause: str):
    card = explain.diagnose(_task(cause))

    assert card["kind"] == cause and card["summary"] == explain.CHECK_SUMMARIES[cause]
    assert card["cause"].startswith("Console web app stopped")
    _no_findings(card["summary"], card["cause"], card["fix"])


def test_what_it_needs_of_a_person_is_the_step_that_lifts_its_cause():
    def needs(cause: str) -> list[dict]:
        return actions.for_goal(ACTIVE, [LINK], [_task(cause)])

    # The repo's limit is asked about once for the repo (planner/check_limits.py), never for the task.
    assert needs(failures.CHECK_LIMIT_LOW) == []
    assert not actions.waits_on_operator(_task(failures.CHECK_LIMIT_LOW))
    for cause in (failures.CHECK_LIMIT_UNKNOWN, failures.CHECK_STOPPED):
        [retry] = needs(cause)
        assert retry["action"] == "retry" and retry["what"].endswith(
            "Retry starts the check again and goes on to the review."
        )
        assert "failed" not in retry["what"]
        _no_findings(retry["what"])
    assert needs(failures.CHECKS_STOPPED_OUTSIDE) == [], "a stop Muxxy waits out asks nothing"
    assert not actions.waits_on_operator(_task(failures.CHECKS_STOPPED_OUTSIDE))
    assert all(actions.waits_on_operator(_task(cause)) for cause in failures.CHECK_ASKS)


@pytest.mark.parametrize("cause", failures.CHECK_CAUSES)
def test_its_issue_is_told_what_stopped(cause: str):
    told = tracker_progress.told_for(_task(cause))

    assert told is not None and told.comment.startswith("A pull request is open. Console web app stopped")
    _no_findings(told.comment)


def test_the_plan_board_says_a_check_stopped():
    row = {"task_status": "review_unresolved", "task_id": "t-4"}

    assert board.says(row, "stopped", {}, None, None, False, _task("check_stopped"), set()) == "A check stopped"
    assert board.says(row, "stopped", {}, None, None, True, _task("check_stopped"), set()) == (
        "Left with a check stopped"
    )
