"""Each cause says what lifts it (supervisor/failures.py CAUSES lift): a new run, a wait Muxxy watches, or a
person's step. The moves a person is offered follow it, and Muxxy never runs a task again while its cause holds."""

import dataclasses

import pytest

from meta_harness.supervisor import failures, moves, rules
from meta_harness.supervisor.rules import Facts, decide

from .test_causes import MEANT, RECORDED, REVIEWERS, _task

# The person's moves a cause may name: each is a button that does a step only a person can do.
PERSONS = {"edit_issue", "add_model_key", "reconnect_github", "install_app"}
# A cause whose words name no diagnosis, so a record of it with no cause is read as a failure a new run may pass.
WORDLESS = {"DiskLimit", "run_cleanup_failed", "check_limit_low"}


def _failed(cause: str, **more) -> Facts:
    """The facts the Task Manager reads for a task that failed with this cause, with every try left."""
    read = failures.of(_task(cause))
    facts = Facts(
        "failed",
        goal="active",
        failure=read.kind,
        permission=read.permission or "",
        lift=read.lift,
        unmerged=read.unmerged,
        stronger_left=False,
        # A stronger model's fix rounds, the move that lifts checks still failing after a fix that changed nothing.
        fix_again_left=True,
        drives_left=True,
        retry_due=True,
    )
    return dataclasses.replace(facts, **more)


def test_every_cause_says_what_lifts_it_by_what_it_comes_to():
    for name, cause in failures.CAUSES.items():
        if cause.decision in ("retry_free", "retry"):
            assert cause.lift == failures.RUN, f"{name}: the system let it down, so a new run can pass"
        elif cause.decision == "wait":
            assert cause.lift == failures.WAIT, f"{name}: Muxxy waits for {cause.system}"
        elif cause.decision == "ask":
            assert cause.lift == failures.PERMISSION_LIFTS[cause.permission], name
        elif _planners(name):
            assert cause.lift == failures.WAIT, f"{name}: the planner holds the task, and Muxxy asks nobody about it"
        else:
            assert cause.lift != failures.WAIT, f"{name}: the task's own stop names no system to wait for"
        assert cause.lift in (failures.RUN, failures.WAIT, failures.PERSON) or cause.lift in moves.MOVES, name


def _planners(name: str) -> bool:
    """Whether the Task Manager hands a task stopped by this cause to the planner (rules.RULES), as a check whose time
    limit is too low is: the planner lists the repo's limit once, and the task waits for it (planner/check_limits.py)."""
    rule = rules.RULES.get(name)
    return rule is not None and rule.owners == ("planner",)


# The rows that say another lift than their words read, since what the words read was wrong: a merge commit's fix
# that found the task's spend limit used stops at it again on a new run, so a person raises it.
RELIFTED = {"merge_checks_spend_used": failures.PERSON}


def test_a_cause_and_its_reasons_words_say_the_same_lift():
    """A record from before causes is lifted the same way, unless its words name no diagnosis, or name no cause at all
    and its row says what Muxxy wrote (MEANT), or its words read the wrong lift (RELIFTED, and a reviewer's own end,
    test_causes.REVIEWERS)."""
    for name, lift in RELIFTED.items():
        assert failures.of(_task(name)).lift == lift != failures.from_words(_task(name)["status_reason"]).lift
    for name in failures.CAUSES:
        if name in WORDLESS or name in MEANT or name in RELIFTED or name in REVIEWERS:
            continue
        task = _task(name)
        assert failures.from_words(task["status_reason"]).lift == failures.of(task).lift, name


def test_each_permission_is_lifted_by_the_first_move_its_situation_offers():
    for permission, (situation, *_) in rules.PERMISSIONS.items():
        facts = Facts("failed", goal="active", permission=permission)
        assert moves.ranked(situation, facts)[0] == failures.PERMISSION_LIFTS[permission], permission
    assert set(failures.PERMISSION_LIFTS) == set(failures.PERMISSIONS)


@pytest.mark.parametrize("cause", sorted(failures.CAUSES))
def test_a_failed_tasks_first_move_is_what_lifts_its_cause(cause: str):
    decision = decide(_failed(cause))
    lift = failures.CAUSES[cause].lift
    if decision.owner != "operator":
        return
    if lift in PERSONS:
        assert decision.moves[0] == lift, (cause, decision.moves)
        assert decision.moves.index("retry") > 0, "Retry comes after the person's step"
    elif lift == failures.RUN:
        assert decision.moves[0] == "retry", (cause, decision.moves)


def test_muxxy_never_runs_a_task_again_while_its_cause_holds():
    for name, cause in failures.CAUSES.items():
        facts = _failed(name, outside=cause.system)
        # The situation in which a person would be asked: the system's failure once Muxxy has stopped retrying it.
        situation = "failed_long_ago" if facts.failure == failures.TRANSIENT else "failed"
        taken = moves.taken_at_yolo(situation, facts)
        if _planners(name):
            # Only a review loop records it, and the Task Manager hands that task to the planner, with no move.
            parked = Facts("review_unresolved", pull="open", goal="active", autonomy="yolo", cause=name)
            assert decide(parked).owner == "planner" and not decide(parked).action, name
        elif cause.lift == failures.RUN:
            assert taken == "retry", name
        elif cause.lift in moves.TAKEN_AT_YOLO:
            assert taken == cause.lift, f"{name}: Muxxy takes the move that lifts it"
        else:
            assert taken is None, f"{name}: a new run would stop the same way"


def test_a_wait_holds_only_while_its_system_is_down():
    waiting = _failed("model_error")
    down = dataclasses.replace(waiting, outside="model_provider")
    assert moves.holds(down) and moves.taken_at_yolo("failed_long_ago", down) is None
    back = dataclasses.replace(waiting, outside="")
    assert not moves.holds(back), "the system is back: a new run can pass now"
    assert moves.taken_at_yolo("failed_long_ago", back) == "retry"


def test_a_wait_for_an_unmerged_change_holds_and_asks_nobody_at_any_level():
    """Nothing says when the change merges, so the wait holds: a new run would stop the same way."""
    for autonomy in ("ask", "standard", "full", "yolo"):
        facts = _failed("needs_work", autonomy=autonomy, failed_long_ago=True)
        assert facts.lift == failures.WAIT and facts.unmerged and not facts.outside
        assert moves.holds(facts) and moves.taken_at_yolo("failed_long_ago", facts) is None
        decision = decide(facts)
        assert (decision.owner, decision.action, decision.moves) == ("supervisor", "wait", ()), autonomy


def test_a_person_step_with_no_button_offers_retry_after_it_and_muxxy_takes_none():
    facts = _failed("HarnessConfigError")
    assert facts.lift == failures.PERSON
    assert decide(facts).moves == ("retry", "cancel")
    assert moves.taken_at_yolo("failed", facts) is None


def test_a_move_muxxy_takes_itself_does_not_hold_the_task():
    """A review that passed with only a conflict in the way is resolved and merged by Muxxy at YOLO."""
    facts = Facts(
        "review_unresolved",
        pull="open",
        goal="active",
        mergeable="conflict",
        lift=failures.CAUSES["clean_conflict_no_round"].lift,
        drives_left=True,
        clean_review=True,
    )
    assert not moves.holds(facts)
    assert moves.taken_at_yolo("review_clean_conflict", facts) == "resolve_and_merge"


def test_the_task_manager_reads_the_lift_of_a_permission_a_model_found():
    task = {"status": "failed", "status_reason": "something nobody expected", "reason_kind": "run_error"}
    assert failures.lift_of(task, "model_key") == "add_model_key"
    assert failures.lift_of(task) == failures.RUN, "nothing says a new run cannot pass"
    assert failures.lift_of(_task("nothing_changed")) == "edit_issue"


@pytest.mark.parametrize(
    ("reason", "lift"),
    [
        ("run 1 ended blocked: the sandbox refused a host; it needs egress to it", "edit_issue"),
        ("run 1 needs work that is not on the base branch yet: a route; ended blocked: no", failures.WAIT),
        ("NoModelKey: the goal's owner has set no model key", "add_model_key"),
        ("run 1 finished, but pi changed nothing in o/r", "edit_issue"),
        ("run 1 on harness:pi/claude:opus ended for good: ended ERROR (max_turns): None", "edit_issue"),
        ("HarnessConfigError: the profile names no model", failures.PERSON),
        ("WorkerShutdown: Worker is shutting down", failures.RUN),
        ("something nobody expected", failures.RUN),
    ],
)
def test_a_record_with_no_cause_is_lifted_by_what_its_words_name(reason: str, lift: str):
    assert failures.from_words(reason).lift == lift


def test_every_recorded_example_is_read_with_its_causes_lift():
    for name in RECORDED:
        assert failures.of(_task(name)).lift == failures.CAUSES[name].lift, name
