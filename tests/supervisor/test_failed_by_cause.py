"""A failed task is decided from its cause (rules._failed), as a stopped review loop is (rules._parked): a model is sent
only a failure that is the work's (failures.stronger_serves). A cause only a person lifts, a wait, what only a person
gives, a full disk and a conflict never run on a stronger model, by the Task Manager or by a person's Run again on a
set-aside task (planner/aside_api.py). These run without Postgres."""

import dataclasses
import itertools

import pytest

from meta_harness import said
from meta_harness.planner import aside_api
from meta_harness.supervisor import explain, failures, moves, rules
from meta_harness.supervisor.rules import Facts, decide

from .test_causes import _task

LEVELS = ("ask", "standard", "full", "yolo")
# The causes that are not the work's: a stronger model stops the same way, or what lifts them is no run.
NOT_THE_WORKS = sorted(name for name in failures.CAUSES if not failures.stronger_serves(name))
# The work's own ends a stronger model may get past: it ran out of turns or time, or changed nothing.
OWN_ENDS = sorted(name for name, cause in failures.CAUSES.items() if cause.stronger_helps)
# The causes a new run lifts that are the task's own work: a stronger model tries first, as before.
OWN_WORK = sorted(
    name for name, cause in failures.CAUSES.items() if cause.lift == failures.RUN and cause.decision == "none"
)


def _facts(task: dict, **more: object) -> Facts:
    """What the Task Manager reads of a failed task (supervisor/loop.py _facts), with every try left unless said
    otherwise."""
    read = failures.of(task)
    card = explain.diagnose(task) or {}
    facts = Facts(
        "failed",
        workflow="none",
        goal="active",
        failure=read.kind,
        permission=read.permission or "",
        unmerged=read.unmerged,
        lift=failures.lift_of(task, read.permission),
        cause=read.cause,
        drives_left=True,
        retry_due=True,
        retry_left=True,
        stronger_left=True,
        fix_again_left=True,
        diagnosis=str(card.get("kind") or "").split(":")[0],
        diagnosis_cause=str(card.get("cause") or ""),
        diagnosis_fix=str(card.get("fix") or ""),
    )
    return dataclasses.replace(facts, **more)


def test_a_stronger_model_serves_only_a_failure_that_is_the_works():
    served = {name for name in failures.CAUSES if failures.stronger_serves(name)}
    assert served == {
        *(name for name, cause in failures.CAUSES.items() if cause.lift in (failures.RUN, "retry_stronger")),
        *(name for name, cause in failures.CAUSES.items() if cause.out_of_run),
        "nothing_changed",
    }
    for name in served:
        cause = failures.CAUSES[name]
        assert cause.lift not in (failures.PERSON, failures.WAIT) and not cause.permission, name
    assert "DiskLimit" not in served, "a stronger model writes as much"
    assert failures.stronger_serves(""), "a cause the table lacks is decided as before"


@pytest.mark.parametrize("cause", NOT_THE_WORKS)
def test_a_cause_that_is_not_the_works_never_runs_on_a_stronger_model(cause: str):
    """At every level, with tries left and used, in a goal and in none, and with the cause's outside system down, back
    and up: no stronger model, and no run while the cause holds (moves.holds), which for a person's step is always."""
    task = _task(cause)
    read = failures.of(task)
    states = [{}, *([{"outside": read.outside}, {"after_outside": True}] if read.outside else [])]
    for autonomy, goal, left, state in itertools.product(LEVELS, ("active", "none"), (True, False), states):
        facts = _facts(task, autonomy=autonomy, goal=goal, drives_left=left, **state)
        decision = decide(facts)
        assert decision.action != "retry_stronger" and "retry_stronger" not in decision.moves, (state, decision)
        if moves.holds(facts):
            assert decision.action not in rules.SPENDS, (autonomy, goal, left, state, decision)
        if read.lift not in (failures.WAIT, *moves.TAKEN_AT_YOLO):
            assert decision.owner != "supervisor", (autonomy, goal, left, state, decision)


@pytest.mark.parametrize("cause", failures.PERSON_LIFTS)
def test_a_cause_only_a_person_lifts_gets_the_ask_a_stopped_review_gets(cause: str):
    task = _task(cause)
    facts = _facts(task)
    asked = decide(facts)

    assert (asked.owner, asked.situation, asked.kind) == ("operator", "failed", "failed")
    assert asked.ask == rules.STOP_ASK and asked.moves == moves.after_stop(facts) == ("retry", "cancel")
    stopped, _ = said.stop(explain.diagnose(task))
    assert stopped in said.served(asked.reason, asked.kind, asked.facts, None)["text"], "the cause's own sentence"
    # A review loop that stopped on the same cause gets the same ask, ranked the same (rules._stopped_review).
    review = decide(dataclasses.replace(facts, status="review_unresolved", pull="open", mergeable="clean"))
    assert (review.owner, review.situation) == ("operator", rules.REVIEW_ENDED)
    assert review.ask == asked.ask and review.moves == moves.after_stop(facts, "start_over")
    for autonomy in ("full", "yolo"):
        aside = decide(dataclasses.replace(facts, autonomy=autonomy))
        assert (aside.owner, aside.situation) == ("planner", rules.SET_ASIDE), autonomy


def test_a_full_disk_asks_for_the_issue_to_be_edited_with_no_stronger_model():
    """A stronger model or a retry writes as much (failures.CAUSES DiskLimit)."""
    asked = decide(_facts(_task("DiskLimit")))
    assert (asked.owner, asked.situation) == ("operator", "failed")
    assert asked.moves == ("edit_issue", "retry", "cancel")


@pytest.mark.parametrize("cause", OWN_ENDS)
def test_the_works_own_end_tries_a_stronger_model_then_the_split_then_a_person(cause: str):
    """A run that ran out of turns or time, or changed nothing, is the work's own end: a stronger model may get past
    it, so it tries once first. A task too large for one run is then the planner's to split, and then a person edits
    the issue."""
    facts = _facts(_task(cause), split_left=failures.CAUSES[cause].out_of_run)
    tried = decide(facts)
    assert (tried.owner, tried.situation, tried.action) == ("supervisor", "failed_try_stronger", "retry_stronger")
    used = decide(dataclasses.replace(facts, stronger_left=False))
    if failures.CAUSES[cause].out_of_run:
        assert (used.owner, used.situation) == ("planner", "failed_too_large")
        used = decide(dataclasses.replace(facts, stronger_left=False, split_left=False))
    assert (used.owner, used.situation) == ("operator", "failed")
    assert used.moves == ("edit_issue", "retry", "cancel")


@pytest.mark.parametrize("cause", [*OWN_WORK, "checks_still_fail"])
def test_a_cause_a_new_run_or_a_stronger_model_lifts_still_tries_a_stronger_model(cause: str):
    facts = _facts(_task(cause))
    assert facts.failure == failures.PERMANENT
    tried = decide(facts)
    assert (tried.owner, tried.situation, tried.action) == ("supervisor", "failed_try_stronger", "retry_stronger")
    used = decide(dataclasses.replace(facts, stronger_left=False))
    assert (used.owner, used.situation) == ("operator", "failed")


@pytest.mark.parametrize(
    "reason",
    [
        "pi changed nothing",
        "run 1 on harness:pi/claude:opus ended for good: ended ERROR (max_turns): x",
        "something nobody expected",
    ],
)
def test_a_failure_read_from_its_words_is_decided_as_before(reason: str):
    """A record whose cause the table lacks is read from its words or by the model that reads failures: the cause
    decides nothing, so a stronger model still tries first."""
    task = {"status": "failed", "status_reason": reason, "reason_kind": None, "reason_facts": {}}
    facts = _facts(task, failure=failures.PERMANENT)
    assert facts.cause == ""
    assert decide(facts).action == "retry_stronger"
    assert decide(dataclasses.replace(facts, split_left=True, stronger_left=False)).situation == "failed_too_large"


def test_a_failed_task_whose_checks_time_limit_is_too_low_waits_for_the_repos_limit():
    """No failed task records this cause today: a check's stop ends a review loop. It waits as one would."""
    facts = _facts(_task(failures.CHECK_LIMIT_LOW))
    for autonomy, left in itertools.product(LEVELS, (True, False)):
        decision = decide(dataclasses.replace(facts, autonomy=autonomy, drives_left=left))
        assert (decision.owner, decision.situation) == ("planner", failures.CHECK_LIMIT_LOW), autonomy


def test_a_cause_a_move_of_muxxys_own_lifts_gets_that_move_and_no_stronger_model():
    """A clean review a conflict kept from merging: resolving the conflict lifts it, which a stronger model does not.
    A person is offered Resolve and merge first. At YOLO Muxxy presses it while it has tries, as a person would
    (moves.holds), and a failed task's press runs it again."""
    facts = _facts(_task("clean_conflict_no_round"))
    asked = decide(facts)
    assert (asked.owner, asked.situation) == ("operator", "failed")
    assert asked.moves == ("resolve_and_merge", "retry", "cancel")
    assert decide(dataclasses.replace(facts, autonomy="yolo")).action == "retry"
    spent = decide(dataclasses.replace(facts, autonomy="yolo", drives_left=False))
    assert (spent.owner, spent.situation) == ("planner", rules.SET_ASIDE)


class _Retries:
    """The Task API's retry, recorded: the complexity each retry asked for."""

    def __init__(self) -> None:
        self.asked: list[str | None] = []

    def retry(self, task_id: str, actor: str | None = None, complexity: str | None = None) -> dict:
        self.asked.append(complexity)
        return {}


@pytest.mark.parametrize(
    "task",
    [
        *(_task(cause) for cause in sorted(failures.CAUSES)),
        {"status": "failed", "status_reason": "something nobody expected", "reason_kind": None, "reason_facts": {}},
    ],
    ids=[*sorted(failures.CAUSES), "read_from_words"],
)
def test_run_again_on_a_set_aside_task_uses_a_stronger_model_only_where_the_task_manager_would(task: dict):
    """A person's Run again on a failed task the goal set aside (aside_api.restart) reads the rule the Task Manager
    decides with (rules.stronger_for). A failure that is the work's runs on a stronger model, as the Task Manager's
    retry_stronger would. Any other runs again at the task's own tier, as a person's Retry does: a spend limit would
    stop a stronger model the same way."""
    retries = _Retries()
    did = aside_api.restart(retries, {"id": "t-1", **task}, "dave")
    manager = decide(_facts(task)).action == "retry_stronger"
    assert retries.asked == ["high" if manager else None]
    assert did == ("retried it with a stronger model" if manager else "retried it")
