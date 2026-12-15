"""A review loop that stopped is decided and worded from why it stopped (failures.review_stop), and only one that
stopped with a review's findings standing (failures.findings_left) is said to have findings or offered their steps:
the Task Manager's decision and ask, the set-aside sentence, what the needs list asks, the tracker's line and the plan
board's label all read the one function. These run without Postgres."""

import dataclasses
from decimal import Decimal

import pytest

from meta_harness import said
from meta_harness.planner import actions, board, tracker_progress
from meta_harness.run_service import workflows
from meta_harness.supervisor import explain, failures, moves, rules, standing, too_large
from meta_harness.supervisor.rules import Facts, decide

from .test_causes import RECORDED

PR = "https://github.com/o/r/pull/7"
LEVELS = ("ask", "standard", "full", "yolo")
ACTIVE = {"id": "g-1", "label": "mh:x", "status": "active", "auto_merge": False}
LINK = {"ref": "mh:i-4", "state": "open", "task_id": "t-4"}
ENDED = rules.REVIEW_ENDED
# How a fix run can stop on a problem outside the task: Muxxy sends the loop back to review while it has tries.
OUTSIDE_ENDS = (
    "model_error",
    "harness_error",
    "server_shutdown",
    "WorkerShutdown",
    "TimeoutError",
    "SandboxUnavailable",
    "HarnessUnavailable",
    "ServiceLost",
    "GatewayUnavailable",
    "PlannerUnavailable",
    "BudgetUnavailable",
    "needs_work",
)
# Each cause a review loop stops on, one row each: the kind that records it, whether the review left findings
# standing, and what the Task Manager does at Standard with tries left and with none (its step, or the situation a
# person is asked in).
TABLE: dict[str, tuple[str, bool, str, str]] = {
    # A fix round for a review's findings: the findings stand, and their steps are as before.
    "fix_rounds_used": ("fix_rounds_used", True, "fix_again", "start_over"),
    "insecure_no_round": ("insecure_no_round", True, "fix_again", "start_over"),
    "fix_changed_nothing": ("fix_changed_nothing", True, "fix_again", "start_over"),
    # A fix round asked only for failed checks changed nothing, and they failed the same way when run once more: no
    # review found anything. A stronger model tries once, then a person is asked, and nothing starts it over.
    failures.CHECKS_STILL_FAIL: ("checks_still_fail", False, "fix_again", failures.CHECKS_STILL_FAIL),
    # A fix run that ran out of room, filled its disk or had its reply cut off: the findings stand.
    **{end: ("fix_unfinished", True, "fix_again", "start_over") for end in failures.WORK_ENDS},
    # A clean review a conflict kept from merging, and a conflict the fix runs did not resolve.
    "clean_conflict_no_round": ("clean_conflict_no_round", False, "review", "review_clean_conflict"),
    "conflict_unresolved": ("conflict_unresolved", False, "review", "start_over"),
    # A cause only a person lifts: a person is asked, and no run starts.
    "fix_spend_used": ("fix_spend_used", False, ENDED, ENDED),
    "spend_limit": ("fix_unfinished", False, ENDED, ENDED),
    "HarnessConfigError": ("fix_unfinished", False, ENDED, ENDED),
    "ImageMissing": ("fix_unfinished", False, ENDED, ENDED),
    failures.NO_GRANT: ("review_no_verdict", False, ENDED, ENDED),
    failures.GOAL_BUDGET_ENDED: ("review_no_verdict", False, ENDED, ENDED),
    # What only a person gives.
    "NoModelKey": ("fix_unfinished", False, "needs_model_key", "needs_model_key"),
    # A problem outside the task: back to review while tries are left, then a person, with Retry first.
    **{end: ("fix_unfinished", False, "review", ENDED) for end in OUTSIDE_ENDS},
    # A review run that gave no verdict for a reason of its own: Muxxy reviews again, then asks.
    **{own: ("review_no_verdict", False, "review", ENDED) for own in failures.REVIEWER_STOPS},
    # A pull request's check that stopped: decided as before (rules._check_stopped).
    "checks_stopped_outside": ("checks_stopped_outside", False, "review", "check_stopped"),
    "check_limit_low": ("check_limit_low", False, "check_limit_low", "check_limit_low"),
    "check_limit_unknown": ("check_limit_unknown", False, "check_limit_unknown", "check_limit_unknown"),
    "check_stopped": ("check_stopped", False, "check_stopped", "check_stopped"),
}
# The causes only a failed task records: a run's own outcome, a workflow change, or the merge commit's checks.
FAILED_ONLY = {
    "every_candidate_failed",
    "no_attempt_finished",
    "run_cleanup_failed",
    "nothing_changed",
    "sandbox_blocked",
    "workflow_change_insecure",
    "workflow_change_not_approved",
    "merge_checks_pending",
    "merge_checks_no_output",
    "merge_checks_fix_nothing",
    "merge_checks_rounds_used",
    "merge_checks_spend_used",
    "merge_refused_check_stopped",
}
# What says a review left findings, or offers their steps.
CLAIMS = (
    "still has findings",
    "left findings",
    "findings open",
    "finding open",
    "fix rounds are used up",
    "found problems",
    "findings unfixed",
    "review unresolved",
    "to settle",
)
CHECK = {"check": ["console web app"], "check_stop": "time_limit", "limit_seconds": 600, "usual_seconds": 480}


# The reason a record of each kind carries, in the words its workflow writes (tests/supervisor/test_causes.py RECORDED
# has those of a kind that is its own cause).
REASONS = {
    "fix_unfinished": "fix round 2 on harness:pi-lean/claude:sonnet did not finish",
    "review_no_verdict": "review round 2 got no verdict",
}
# The causes whose record says a conflict with the base kept the pull request from merging: the code host still says so.
CONFLICTS = ("clean_conflict_no_round", "conflict_unresolved")


def _task(cause: str) -> dict:
    """The task whose review loop stopped on this cause, as the run workflow records it."""
    kind = TABLE[cause][0]
    facts = {**CHECK, "started": True} if cause in failures.CHECK_CAUSES else {}
    if kind != cause:
        facts = {"cause": cause, "round": 2}
    return {
        "id": "t-4",
        "name": "Add a cache",
        "repo": "o/r",
        "status": "review_unresolved",
        "pr_url": PR,
        "status_reason": REASONS.get(kind) or RECORDED[cause][1],
        "reason_kind": kind,
        "reason_facts": facts,
    }


def _facts(task: dict, **more: object) -> Facts:
    """What the Task Manager reads of the task (supervisor/loop.py), with every try left unless said otherwise."""
    read = failures.of(task)
    card = explain.diagnose(task)
    cause = failures.review_stop(task)
    named = tuple((k, tuple(v) if isinstance(v, list) else v) for k, v in task["reason_facts"].items())
    facts = Facts(
        "review_unresolved",
        workflow="none",
        pull="open",
        goal="active",
        mergeable="conflict" if cause in CONFLICTS else "clean",
        failure=read.kind,
        permission=read.permission or "",
        lift=failures.lift_of(task),
        cause=cause,
        cause_facts=named if cause in failures.CHECK_CAUSES else (),
        drives_left=True,
        retry_due=True,
        fix_again_left=True,
        stronger_left=True,
        start_over_left=True,
        retry_left=True,
        clean_review=read.clean_blocked,
        number=7,
        diagnosis=str(card["kind"]).split(":")[0],
        diagnosis_cause=card["cause"],
        diagnosis_fix=card["fix"],
    )
    return dataclasses.replace(facts, **more)


def _words(decision: rules.Decision) -> str:
    """Every sentence a person can read of a decision: its reason and ask, and the kind's sentence at every voice."""
    served = said.served(decision.reason, decision.kind, decision.facts, None)
    return " ".join([decision.reason, decision.ask, served["text"], *served["wordings"].values()])


def _claims(text: str) -> list[str]:
    return [claim for claim in CLAIMS if claim in text.lower()]


def _step(decision: rules.Decision) -> str:
    """What the Task Manager does: its step when it takes one, else the situation a person is asked in."""
    return decision.action if decision.owner == "supervisor" else decision.situation


def test_the_table_has_a_row_for_every_cause_a_review_loop_records():
    assert set(TABLE) | FAILED_ONLY == set(failures.CAUSES), "a cause with no row, or a row for no cause"
    for cause, (kind, findings, *_) in TABLE.items():
        task = _task(cause)
        assert failures.review_stop(task) == cause, cause
        assert failures.left_findings(task) == findings, cause


@pytest.mark.parametrize("cause", sorted(TABLE))
def test_the_task_manager_decides_a_stopped_review_loop_from_its_cause(cause: str):
    task = _task(cause)
    _, findings, with_tries, with_none = TABLE[cause]
    assert _step(decide(_facts(task))) == with_tries
    assert _step(decide(_facts(task, drives_left=False))) == with_none


@pytest.mark.parametrize("cause", sorted(TABLE))
@pytest.mark.parametrize("autonomy", LEVELS)
@pytest.mark.parametrize("left", [True, False])
def test_at_every_level_a_cause_that_left_no_findings_is_never_said_to(cause: str, autonomy: str, left: bool):
    """With the cause's outside system down, back and up: no sentence claims findings for a cause that left none, no
    run starts for a cause only a person lifts, and a person asked about it reads the cause's own sentence."""
    task = _task(cause)
    read = failures.of(task)
    # A cause that names an outside system waits while it is down, and is back once it answers.
    states = [{}, *([{"outside": read.outside}, {"after_outside": True}] if read.outside else [])]
    for state in states:
        decision = decide(_facts(task, autonomy=autonomy, drives_left=left, **state))
        if not TABLE[cause][1]:
            assert _claims(_words(decision)) == [], (state, decision.kind, _words(decision))
        if cause in failures.PERSON_LIFTS:
            assert decision.owner != "supervisor" or decision.action not in rules.SPENDS, (state, decision)
            assert decision.action not in moves.TAKEN_AT_YOLO, (state, decision)
        if state.get("outside"):
            assert (decision.owner, decision.action) == ("outside", "wait"), "nothing starts into an outage"
        if decision.situation == ENDED:
            stopped, _ = said.stop(explain.diagnose(task))
            assert stopped in _words(decision), "the ask says the cause, as its card says it"
            assert decision.moves[0] == "retry" or decision.moves[0] == read.lift, decision.moves


@pytest.mark.parametrize("cause", sorted(c for c, row in TABLE.items() if not row[1]))
def test_no_channel_says_a_review_left_findings_for_a_cause_that_left_none(cause: str):
    task = _task(cause)
    aside = decide(_facts(task, autonomy="full", drives_left=False))
    if aside.situation == rules.SET_ASIDE:
        assert _claims(_words(aside)) == [], _words(aside)
    needs = actions.for_goal(ACTIVE, [LINK], [task])
    for need in needs:
        assert need["action"] != "settle_review" and _claims(need["what"]) == [], need
    told = tracker_progress.told_for(task)
    assert told is not None and _claims(told.comment) == [], told
    row = {"task_status": "review_unresolved", "task_id": "t-4"}
    for ended in (False, True):
        label = board.says(row, "stopped", {}, None, None, ended, task, set())
        assert _claims(label) == [], label


@pytest.mark.parametrize("cause", sorted(c for c, row in TABLE.items() if row[1]))
def test_a_review_that_left_findings_is_still_said_to(cause: str):
    task = _task(cause)
    asked = decide(_facts(task, drives_left=False, start_over_left=False))
    assert (asked.owner, asked.situation) == ("operator", "review_unresolved")
    [need] = actions.for_goal(ACTIVE, [LINK], [task])
    assert need["action"] == "settle_review"
    told = tracker_progress.told_for(task)
    assert told is not None and "left findings" in told.comment
    row = {"task_status": "review_unresolved", "task_id": "t-4"}
    assert board.says(row, "stopped", {}, None, None, False, task, set()) == "Review unresolved"


def _asked(cause: str) -> tuple[rules.Decision, list[dict]]:
    """The Task Manager's ask of a task with no tries left, and what the needs list asks once it has recorded it."""
    task = _task(cause)
    decision = decide(_facts(task, drives_left=False, start_over_left=False))
    standing = {
        "owner": decision.owner,
        "situation": decision.situation,
        "reason": decision.reason,
        "ask": decision.ask,
        "moves": list(decision.moves),
    }
    return decision, actions.for_goal(ACTIVE, [LINK], [{**task, "standing": standing}])


@pytest.mark.parametrize("cause", sorted(c for c, row in TABLE.items() if not row[1]))
def test_the_task_managers_ask_and_the_needs_lists_name_the_same_cause_and_first_step(cause: str):
    decision, needs = _asked(cause)
    if decision.owner != "operator":
        assert needs == [], "a step Muxxy takes itself asks nothing"
        return
    [need] = needs
    task = _task(cause)
    lift = failures.lift_of(task)
    stopped, _ = said.stop(explain.diagnose(task))
    if decision.situation == ENDED:
        assert stopped in _words(decision) and stopped.rstrip(".") in need["what"], (decision, need)
    # What each step does to a task whose pull request is open: Retry and Resolve and merge both send it back to
    # review, which brings the base in and resolves a conflict first (rules.PARKED_MOVES).
    first = rules.PARKED_MOVES.get(decision.moves[0], decision.moves[0])
    if lift in (failures.RUN, failures.WAIT):
        assert need["action"] == "retry" and first == "review", (need, decision.moves)
    elif lift in moves.MOVES:
        # A person's step a button takes, or a move that resolves a conflict: the need opens the task, whose first
        # move is that step.
        assert need["action"] == "open_task" and first == rules.PARKED_MOVES.get(lift, lift), (need, decision.moves)
    else:
        # A person's step no button takes, such as raising a limit or fixing a setting: the need names it, and the
        # Task Manager offers Retry once it is taken.
        assert (need["action"], need["asks"]) == ("open_task", actions.LIFT_ASKS[failures.PERSON])
        assert decision.moves[0] == "retry"


@pytest.mark.parametrize("cause", [*failures.REVIEWER_STOPS, "model_error", "WorkerShutdown"])
def test_a_review_with_no_verdict_and_no_tries_left_asks_with_its_cause_and_retry_first(cause: str):
    task = {**_task(cause), "reason_kind": "review_no_verdict"}
    decision = decide(_facts(task, drives_left=False))
    assert (decision.owner, decision.situation, decision.moves[0]) == ("operator", ENDED, "retry")
    assert "start_over" in decision.moves and "merge_as_is" not in decision.moves and "merge" not in decision.moves
    if cause in failures.REVIEWER_STOPS:
        assert "A review run ended without a verdict." in _words(decision)


@pytest.mark.parametrize("cause", failures.REVIEWER_STOPS)
def test_a_reviewers_own_end_goes_back_to_review_with_the_retry_waits(cause: str):
    task = _task(cause)
    waits = decide(_facts(task, retry_due=False))
    assert (waits.owner, waits.action, waits.kind) == ("supervisor", "wait", "review_no_verdict_waiting")
    again = decide(_facts(task))
    assert (again.owner, again.action, again.kind) == ("supervisor", "review", "review_no_verdict_again")
    assert "ended without a verdict" in _words(again) and _claims(_words(again)) == []
    # However long ago it stopped: going back to review is what lifts it, never more fix rounds.
    assert decide(_facts(task, failed_long_ago=True)).kind == "review_no_verdict_again"


@pytest.mark.parametrize("cause", failures.REVIEWER_STOPS)
def test_a_task_failed_on_a_reviewers_own_end_is_retried_and_never_split(cause: str):
    """A workflow change whose security review gave no verdict fails the task with no pull request. The reviewer's
    turn limit once read as the work's, so the issue was split."""
    task = {
        "status": "failed",
        "status_reason": "it changed .github/workflows/ci.yml, and its security review gave no verdict: "
        "harness:pi-review/openai:sol gave no verdict: ended ERROR (max_turns): None. Nothing was pushed",
        "reason_kind": "workflow_change_no_verdict",
        "reason_facts": {"cause": cause, "files": [".github/workflows/ci.yml"]},
        "complexity": "high",
    }
    read = failures.of(task)
    assert (read.kind, read.lift, read.out_of_run) == (failures.TRANSIENT, failures.RUN, False)
    assert not too_large.larger_than_a_run(task, [])
    assert too_large.larger_than_a_run({**task, "reason_facts": {}}, []), "its words alone read as the work's limit"
    failed = dataclasses.replace(Facts("failed", goal="active"), failure=read.kind, lift=read.lift, drives_left=True)
    decision = decide(dataclasses.replace(failed, retry_due=True, retry_left=True))
    assert (decision.owner, decision.action) == ("supervisor", "retry")
    assert "issue" not in explain.diagnose(task)["remedies"]


def test_findings_stand_by_where_the_loop_stopped_and_its_cause():
    """The one function reads only the cause: every cause that decides first (one only a person lifts, a permission,
    an outside system's or a transient stop, a check that stopped) leaves no findings standing, and of the rest only
    the causes a fix round for findings records do, which is where the loop stopped."""
    for cause, row in failures.CAUSES.items():
        first = cause in failures.PERSON_LIFTS or row.permission or cause in failures.CHECK_CAUSES
        first = first or row.decision in ("retry_free", "retry", "wait")
        at_a_fix_round = cause in failures.FINDINGS or cause in failures.WORK_ENDS
        assert failures.findings_left(cause) == (at_a_fix_round and not first), cause
    assert failures.findings_left(""), "a record whose cause the table lacks is read as before"


def test_a_record_from_before_causes_is_decided_as_before():
    """No cause the table knows: read by its words, with findings, as every record was."""
    for reason in ("the review loop used its 3 fix rounds", "review round 2 got no verdict: x"):
        task = {"status": "review_unresolved", "status_reason": reason, "reason_kind": None, "reason_facts": None}
        assert failures.review_stop(task) == "" and failures.left_findings(task)


@pytest.mark.parametrize("kind", ["review_no_verdict", "security_no_verdict", "workflow_change_no_verdict"])
def test_a_review_that_never_ran_says_so(kind: str):
    facts = {"round": 2, "number": 7, "files": [".github/workflows/ci.yml"]}
    spent = said.happened(kind, {**facts, "cause": failures.NO_GRANT})
    assert "did not run because the task had used up its spend limit" in spent and "gave no verdict" not in spent
    goal = said.happened(kind, {**facts, "cause": failures.GOAL_BUDGET_ENDED})
    assert "did not run because the goal had no budget left for it" in goal
    for other in ({**facts, "cause": "reviewer_limit"}, facts):
        assert "gave no verdict" in said.happened(kind, other), "a record from before causes reads as before"


def test_a_run_with_no_grant_after_the_goals_hold_ended_names_the_goals_budget():
    run = workflows.RunTask()
    assert run._no_grant(Decimal("5")) == (failures.NO_GRANT, "the task spent its $5.00 spend limit")
    run._ended_hold = (True, "no one raised the budget within 24 hours")
    cause, words = run._no_grant(Decimal("5"))
    assert cause == failures.GOAL_BUDGET_ENDED and words.startswith("the goal had no budget left")
    run._ended_hold = (False, "an operator ended it")
    assert run._no_grant(Decimal("5"))[0] == failures.NO_GRANT


def test_a_spend_limit_used_on_a_merge_commits_fix_is_a_persons_to_raise():
    """Its row once said a new run could pass, so YOLO retried it into the same limit."""
    read = failures.of({"status": "failed", "reason_kind": "merge_checks_spend_used", "reason_facts": {}})
    assert (read.lift, read.diagnosis) == (failures.PERSON, "spend_limit")


# A review that passed at its pull request's current commit, whose loop then stopped on a cause of its own: one only a
# person lifts, and a problem outside the task.
PERSON_STOPS = tuple(cause for cause in failures.PERSON_LIFTS if cause in TABLE)
PASSED_CAUSES = (*PERSON_STOPS, "GatewayUnavailable", "model_error", "reviewer_limit")
# What a passed review's words never offer: a step that drops the work that passed.
DROPS_WORK = ("split the issue", "start the task over", "start it over")


def _passed(cause: str, conflict: bool, autonomy: str, **more: object) -> rules.Decision:
    """The Task Manager's decision for a task whose last review passed at its pull request's current commit."""
    task = _task(cause)
    mergeable = "conflict" if conflict else "clean"
    return decide(_facts(task, clean_review=True, mergeable=mergeable, autonomy=autonomy, **more))


@pytest.mark.parametrize("cause", PERSON_STOPS)
@pytest.mark.parametrize("conflict", [False, True])
@pytest.mark.parametrize("autonomy", LEVELS)
@pytest.mark.parametrize("left", [True, False])
def test_a_passed_review_stopped_on_a_cause_only_a_person_lifts_asks_for_the_merge_and_starts_no_run(
    cause: str, conflict: bool, autonomy: str, left: bool
):
    decision = _passed(cause, conflict, autonomy, drives_left=left)
    assert decision.owner != "supervisor", "a merge or review would run a model the task cannot pay for"
    words = _words(decision)
    assert not any(step in words.lower() for step in DROPS_WORK), words
    if autonomy in ("full", "yolo"):
        # Set aside, as main sets aside every ask for a passed review, and never taken at YOLO while its cause holds.
        assert decision.situation == rules.SET_ASIDE
        assert "The review passed, but " in words and "Merge it" in words, words
        return
    assert (decision.owner, decision.situation) == ("operator", "review_clean_conflict")
    assert decision.kind == ("review_clean_conflict_stopped" if conflict else "review_clean_unmerged_stopped")
    assert decision.moves[0] == ("resolve_and_merge" if conflict else "merge"), decision.moves
    stopped, _ = said.stop(explain.diagnose(_task(cause)))
    assert said._as_clause(stopped) in words, "the ask says why Muxxy did not merge it itself"


@pytest.mark.parametrize("cause", [c for c in PASSED_CAUSES if c not in PERSON_STOPS])
@pytest.mark.parametrize("conflict", [False, True])
def test_a_passed_review_stopped_by_a_problem_outside_the_task_is_decided_as_before(cause: str, conflict: bool):
    """Within a day it goes back to review, as before. A day later, or with no tries left, the clean review's own
    rule decides it: the Task Manager's merge or review while it has tries, else a person asked for the merge."""
    soon = _passed(cause, conflict, "standard")
    assert (soon.owner, soon.action) == ("supervisor", "review")
    late = _passed(cause, conflict, "standard", failed_long_ago=True)
    assert (late.owner, late.situation, late.action) == ("supervisor", "review_clean_conflict", "review")
    used = _passed(cause, conflict, "standard", drives_left=False)
    assert (used.owner, used.situation) == ("operator", "review_clean_conflict")
    assert used.moves[0] == ("resolve_and_merge" if conflict else "merge")
    stopped, _ = said.stop(explain.diagnose(_task(cause)))
    assert said._as_clause(stopped) in _words(used), _words(used)


def test_a_passed_review_with_no_cause_of_its_own_keeps_mains_words():
    task = _task("clean_conflict_no_round")
    decision = decide(_facts(task, mergeable="conflict", drives_left=False))
    assert decision.kind == "review_clean_conflict" and "why_stop" not in str(decision.facts)


def _standing(situation: str, facts: dict | None = None) -> dict:
    """A served standing, as the Task API serves it (supervisor/standing.py for_tasks)."""
    return {"owner": "operator", "situation": situation, "review_passed": standing.review_passed(situation, facts)}


def test_a_standing_says_a_review_passed_in_its_ask_its_step_and_its_set_aside():
    assert standing.review_passed("review_clean_conflict", {})
    assert standing.review_passed("set_aside", {"cause": "review_clean_conflict"})
    assert standing.review_passed("yolo_first_move", {"cause": "review_clean_conflict"})
    assert not standing.review_passed("review_ended_by_cause", {"cause": "review_ended_by_cause"})
    assert not standing.review_passed("set_aside", None)


@pytest.mark.parametrize("cause", PASSED_CAUSES)
def test_every_reader_asks_for_the_merge_of_a_passed_review(cause: str):
    """The needs list, the tracker, the plan board and the task's card agree with the Task Manager: a review that
    passed waits for its merge, and none of them says the review stopped with nothing to merge."""
    task = {**_task(cause), "standing": _standing("review_clean_conflict")}
    assert failures.review_passed(task)
    stopped, _ = said.stop(explain.diagnose(_task(cause)))
    [need] = actions.for_goal(ACTIVE, [LINK], [task])
    assert need["action"] == "merge" and stopped in need["what"] and "Press Merge" in need["what"], need
    told = tracker_progress.told_for(task)
    assert (
        told is not None and told.key == f"in_review:review_passed:{PR}" and "The review itself passed" in told.comment
    )
    row = {"task_status": "review_unresolved", "task_id": "t-4"}
    assert board.says(row, "stopped", {}, None, None, False, task, set()) == "Review passed"
    card = moves.served({**task["standing"], "moves": ["merge", "cancel"]}, task)
    assert card is not None and card["diagnosis"]["cause"] == f"{stopped} The review itself passed."
    for text in (need["what"], told.comment, card["diagnosis"]["fix"]):
        assert not any(step in text.lower() for step in DROPS_WORK) and _claims(text) == [], text
    # Set aside, the board and the card still read it as a passed review.
    aside = {**task, "standing": _standing("set_aside", {"cause": "review_clean_conflict"})}
    assert board.says(row, "stopped", {}, None, None, True, aside, set()) == "Left with its review passed"
    assert tracker_progress.told_for(aside) == told


@pytest.mark.parametrize("conflict", [False, True])
def test_a_passed_reviews_card_speaks_of_a_conflict_only_when_there_is_one(conflict: bool):
    """The decision keeps whether the pull request conflicted (rules._conflict), the standing serves it
    (review_conflicts), and the card's summary, which heads the task's page, names a conflict only then."""
    task = _task("clean_conflict_no_round")
    decision = decide(_facts(task, mergeable="conflict" if conflict else "clean", drives_left=False))
    assert decision.situation == "review_clean_conflict" and bool(decision.facts.get("conflict")) == conflict
    assert standing.review_conflicts(decision.situation, decision.facts) == conflict
    served = {**_standing(decision.situation, decision.facts), "review_conflicts": conflict}
    card = moves.served({**served, "moves": list(decision.moves)}, {**task, "standing": served})
    assert card is not None
    summary = card["diagnosis"]["summary"]
    assert ("conflict" in summary) == conflict, summary
    assert summary == (explain.CLEAN_CONFLICT if conflict else explain.CLEAN_UNMERGED)["summary"]
    assert failures.review_conflicts({**task, "standing": served}) == conflict
    # The words every reader takes from the card (said.failure) say a conflict only then too.
    assert ("conflict" in " ".join(said.failure({**task, "standing": served}))) == conflict
