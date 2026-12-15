"""The Task Manager's decision for checks that still fail after a fix round asked only for them changed nothing
(failures.CHECKS_STILL_FAIL): a stronger model tries once (fix_again), then a person is asked with the cause, the checks
and where the fix run's answer is, and nothing starts the task over at any level. These run without Postgres."""

import itertools

import pytest

from meta_harness import said
from meta_harness.supervisor import failures, moves, rules
from meta_harness.supervisor.rules import decide

from .test_stopped_review_by_cause import LEVELS, _facts, _words

TASK = {
    "id": "t-4",
    "name": "Add a cache",
    "repo": "o/r",
    "status": "review_unresolved",
    "pr_url": "https://github.com/o/r/pull/7",
    "status_reason": "fix round 2 changed nothing, and lint, tests still failed at 0123456789ab",
    "reason_kind": failures.CHECKS_STILL_FAIL,
    "reason_facts": {"round": 2, "checks": ["lint", "tests"], "asked": "checks", "number": 7},
}
# The tries a stronger model's fix rounds use: left, or used.
TRIED = {"left": {}, "used": {"fix_again_left": False, "stronger_left": False}}


@pytest.mark.parametrize("autonomy", ["standard", "full", "yolo"])
def test_a_stronger_model_tries_once_where_muxxy_takes_its_own_steps(autonomy: str):
    decision = decide(_facts(TASK, autonomy=autonomy))

    assert (decision.owner, decision.action, decision.kind) == (
        "supervisor",
        "fix_again",
        "checks_still_fail_fix_again",
    )
    assert "still has findings" not in _words(decision)


def test_at_ask_the_stronger_model_is_asked_first():
    decision = decide(_facts(TASK, autonomy="ask"))

    assert (decision.owner, decision.situation, decision.moves[0]) == (
        "operator",
        failures.CHECKS_STILL_FAIL,
        "retry_stronger",
    )


@pytest.mark.parametrize("autonomy", ["ask", "standard"])
def test_once_a_stronger_model_tried_a_person_is_asked_with_the_checks_and_the_fix_runs_answer(autonomy: str):
    decision = decide(_facts(TASK, autonomy=autonomy, **TRIED["used"]))

    assert (decision.owner, decision.situation, decision.kind) == (
        "operator",
        failures.CHECKS_STILL_FAIL,
        "checks_still_fail_ask",
    )
    assert decision.moves == ("open_pull_request", "retry", "merge_as_is", "cancel")
    assert decision.ask.startswith("The fix run's answer is in the pull request's description.")
    low = said.say(decision.reason, {"detail": "low"}, decision.kind, decision.facts).text
    assert low.startswith(
        "Fix round 2 of pull request #7 changed nothing, and the checks it was asked to fix still fail"
    )
    assert "lint, tests" in low
    high = said.say(decision.reason, {"detail": "high"}, decision.kind, decision.facts).text
    assert "The fix run's answer is in the pull request's description." in high


def test_with_no_drives_left_a_stronger_model_is_offered_first():
    decision = decide(_facts(TASK, drives_left=False))

    assert decision.owner == "operator" and decision.moves[0] == "retry_stronger"


@pytest.mark.parametrize("autonomy", ["full", "yolo"])
def test_once_a_stronger_model_tried_it_is_set_aside_and_muxxy_presses_no_retry_of_its_own(autonomy: str):
    """Muxxy's own send-back to review runs no check again (only a person's retry does), so it would spend a fix run
    to stop the same way: the cause holds once the move that lifts it has used its tries (moves.holds)."""
    for drives in (True, False):
        facts = _facts(TASK, autonomy=autonomy, drives_left=drives, **TRIED["used"])
        assert moves.holds(facts) and moves.taken_at_yolo(failures.CHECKS_STILL_FAIL, facts) is None
        decision = decide(facts)
        assert decision.situation == rules.SET_ASIDE and not decision.action, (drives, decision)
        assert decision.moves == ("open_pull_request", "retry", "merge_as_is", "cancel")


def test_the_cause_does_not_hold_while_a_stronger_model_has_not_tried():
    facts = _facts(TASK, autonomy="yolo")
    assert not moves.holds(facts)
    assert moves.taken_at_yolo(failures.CHECKS_STILL_FAIL, facts) == "retry_stronger"


@pytest.mark.parametrize("autonomy", LEVELS)
def test_nothing_starts_it_over_at_any_level(autonomy: str):
    for tried, drives, over, conflict in itertools.product(TRIED, (True, False), (True, False), (False, True)):
        facts = _facts(
            TASK,
            autonomy=autonomy,
            drives_left=drives,
            start_over_left=over,
            mergeable="conflict" if conflict else "clean",
            **TRIED[tried],
        )
        decision = decide(facts)
        state = (tried, drives, over, conflict, decision)
        assert decision.action != "start_over" and "start_over" not in decision.moves, state
        assert "start_over" not in moves.ranked(decision.situation, facts), state
