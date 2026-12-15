"""Every kind a run ends with is in one of three places (supervisor/failures.py): a cause the table knows, a stop that
records its cause as data (RECORDS_CAUSE), or an ending that is no stop (NOT_STOPS). And the model that reads
failures (diagnose.py) is asked only about a record whose cause the table lacks."""

import ast
from pathlib import Path

import pytest
from source_strings import strings

from meta_harness.run_service import workflows
from meta_harness.supervisor import failures
from meta_harness.supervisor.loop import Supervisor

WORKFLOWS = Path(workflows.__file__)


def _calls(name: str) -> list[ast.Call]:
    """Every call of the run workflow's method or function of this name."""
    tree = ast.parse(WORKFLOWS.read_text())
    return [
        node
        for node in ast.walk(tree)
        if isinstance(node, ast.Call) and (getattr(node.func, "attr", None) or getattr(node.func, "id", None)) == name
    ]


def _because_kinds(call: ast.Call) -> set[str]:
    """The kinds a `_because` call can record: its first argument's strings, or the cause of a check that stopped."""
    first = call.args[0]
    if isinstance(first, ast.Attribute) and first.attr == "cause" and getattr(first.value, "id", "") == "checks":
        return set(failures.CHECK_CAUSES)
    found = strings(first)
    assert found, f"workflows.py:{call.lineno}: a kind this test cannot read"
    return found


def _endings() -> set[str]:
    """Every kind the run workflow ends a task with: what `_because` records, what a status other than running
    names, and what an error it did not decide becomes (_error_kind)."""
    found = set().union(*(_because_kinds(call) for call in _calls("_because")))
    for call in _calls("_task_status"):
        status = call.args[0]
        if isinstance(status, ast.Constant) and status.value == "running":
            continue
        for keyword in call.keywords:
            if keyword.arg == "kind":
                found |= strings(keyword.value)
    return found | set(workflows.ERROR_KINDS.values()) | {workflows.UNKNOWN_ERROR}


PLACES = {
    "CAUSES": set(failures.CAUSES),
    "RECORDS_CAUSE": set(failures.RECORDS_CAUSE),
    "NOT_STOPS": set(failures.NOT_STOPS),
}


def test_the_source_reader_finds_each_way_a_task_ends():
    endings = _endings()
    assert {"run_finished", "run_canceled", "pull_merged_outside", "pull_closed_outside"} <= endings
    assert {"workflow_change_no_verdict", "workflow_change_insecure", *failures.CHECK_CAUSES} <= endings
    assert {"run_error", "run_code_host_error", "run_disk_limit"} <= endings


def test_every_kind_a_run_ends_with_is_in_exactly_one_place():
    for kind in sorted(_endings()):
        places = [name for name, kinds in PLACES.items() if kind in kinds]
        assert len(places) == 1, f"{kind} is in {places or 'none of the three places'}"


def test_every_kind_the_lists_name_is_one_a_run_ends_with():
    endings = _endings()
    for name in ("RECORDS_CAUSE", "NOT_STOPS"):
        assert PLACES[name] - endings == set(), f"{name} names a kind no code records"
        assert len(PLACES[name]) == len(getattr(failures, name)), f"{name} names a kind twice"


def test_a_kind_that_records_its_cause_passes_one_wherever_it_is_recorded():
    for call in _calls("_because"):
        if _because_kinds(call) & PLACES["RECORDS_CAUSE"]:
            assert any(k.arg == "cause" for k in call.keywords), f"workflows.py:{call.lineno}: no cause="


# --- the model is asked only about a cause the table lacks ---

# A reason whose words name no cause: what the record reads as rests on its kind and facts alone.
UNREAD = "something nobody expected"


def _stops() -> list[str]:
    return sorted(_endings() - PLACES["NOT_STOPS"])


async def _asked(task: dict) -> bool:
    """Whether the Task Manager sends the task's failure to the model that reads failures (loop.Supervisor._failure).
    A read the table knows comes back at once, and no model is asked: this calls it to show that. Any other read goes
    on to the ledger and then the model, which no test calls."""

    class Manager:
        async def diagnoser(self, reason: str):
            raise AssertionError("the model was asked")

    if not failures.of(task).known:
        return True
    assert await Supervisor._failure(Manager(), task) == failures.of(task).kind
    return False


@pytest.mark.parametrize("kind", [k for k in _stops() if k in failures.CAUSES])
async def test_a_kind_with_a_row_is_never_sent_to_the_model(kind: str):
    task = {"status": "failed", "status_reason": UNREAD, "reason_kind": kind, "reason_facts": {}}
    assert failures.of(task).known and failures.of(task).cause == kind
    assert not await _asked(task)


@pytest.mark.parametrize("kind", sorted(failures.RECORDS_CAUSE))
async def test_a_kind_that_records_its_cause_is_sent_to_the_model_only_for_a_cause_the_table_lacks(kind: str):
    for cause in ("model_error", "SandboxUnavailable", failures.NO_GRANT, "max_turns"):
        task = {"status": "failed", "status_reason": UNREAD, "reason_kind": kind, "reason_facts": {"cause": cause}}
        assert failures.of(task).cause == cause and not await _asked(task), (kind, cause)
    for facts in ({}, {"cause": "SomethingNew"}):
        task = {"status": "failed", "status_reason": UNREAD, "reason_kind": kind, "reason_facts": facts}
        assert await _asked(task), (kind, facts)


# --- a kind that records its cause reads as that cause's row, and as its words without one the table knows ---

# Each kind whose cause is how its last run stopped (run_service/workflows.py _stopped_by), as its reason words it
# around that run's detail.
STOPPED_SITES = {
    "fix_unfinished": "fix round 2 on harness:pi-lean/claude:sonnet did not finish: {detail}",
    "merge_checks_fix_unfinished": "The review passed. Pull request #12 merged; deploy failed on the merge commit, "
    "and its fix did not finish: {detail}",
    "review_no_verdict": "review round 2 got no verdict: harness:pi-review/openai:sol: {detail}",
    "workflow_change_no_verdict": "it changed .github/workflows/ci.yml, and its security review gave no verdict: "
    "harness:pi-review/openai:sol gave no verdict: {detail}. Nothing was pushed",
    "security_no_verdict": "The review passed. The security review of pull request #12 gave no verdict, so it did "
    "not merge. The Task Manager takes it on.",
    "run_ended_for_good": "run 1 on harness:pi/claude:opus ended for good: {detail}",
}
# How a run can stop, as _stopped_by records it and as the run's detail words it. "completed" is a review run that
# finished with no verdict: no cause the table knows.
STOPPED = {
    "max_turns": "ended ERROR (max_turns): The run passed its 10 turn limit.",
    "max_minutes": "ended EXPIRED (max_minutes): The run passed its 30 minute limit.",
    "spend_limit": "ended ERROR (spend_limit): The run reached its grant's spend limit.",
    "model_error": "ended ERROR (model_error): 529 overloaded",
    "harness_error": "ended ERROR (harness_error): the tool crashed",
    "cut_off": "ended ERROR (cut_off): The model's last 3 replies hit the output limit, so nothing in them was applied.",
    "WorkerShutdown": "run_harness failed (WorkerShutdown): Worker is shutting down",
    "SandboxUnavailable": "run_harness failed (SandboxUnavailable): the sandbox for t-1:run-3 did not start",
    "DiskLimit": "run_harness failed (DiskLimit): Muxxy stopped the run because its files held 11.0 GB",
    "NoModelKey": "run_harness failed (NoModelKey): the goal's owner has set no model key",
    "Boom": "run_harness failed (Boom): something nobody expected",
    failures.NO_GRANT: "the task spent its $5.00 spend limit",
    "completed": "ended FINISHED (completed)",
}


# The kinds a review or security review run's end leads to. Such a run is not the task's own work, so an end that
# speaks of that work records the reviewer's own cause (failures.reviewer_cause).
REVIEWER_SITES = ("review_no_verdict", "workflow_change_no_verdict", "security_no_verdict")
# The ends of a run that speak of the task's own work: it ran out of room, filled its disk, or was cut off before the
# change.
OF_THE_WORK = {"max_turns", "turn_limit", "max_minutes", "time_limit", "DiskLimit", "cut_off"}


def _recorded(kind: str, stopped: str, facts: dict) -> dict:
    """The record of a stop of this kind whose last run stopped so, with these facts."""
    status = "failed" if kind in ("merge_checks_fix_unfinished", "workflow_change_no_verdict") else "review_unresolved"
    reason = STOPPED_SITES[kind].format(detail=STOPPED[stopped])
    return {"status": status, "status_reason": reason, "reason_kind": kind, "reason_facts": facts}


def test_a_reviewer_run_records_its_own_cause_for_an_end_that_speaks_of_the_tasks_own_work():
    for name in failures.CAUSES:
        own = failures.reviewer_cause(name)
        assert (own != name) == (name in OF_THE_WORK), name
        reviewers = name in OF_THE_WORK or name in failures.REVIEWER_STOPS
        assert own in failures.CAUSES and (own in failures.REVIEWER_STOPS) == reviewers, name
    # A run that finished with no verdict has a cause of its own too.
    assert failures.reviewer_cause("completed") == "reviewer_no_verdict"
    for name in ("Boom", failures.NO_GRANT, failures.GOAL_BUDGET_ENDED, ""):
        assert failures.reviewer_cause(name) == name


@pytest.mark.parametrize("kind", sorted(STOPPED_SITES))
@pytest.mark.parametrize("cause", sorted(STOPPED))
def test_a_kind_that_records_how_its_run_stopped_reads_as_that_cause(kind: str, cause: str):
    # What the workflow records: a reviewer's run records no end that speaks of the task's own work.
    recorded = failures.reviewer_cause(cause) if kind in REVIEWER_SITES else cause
    task = _recorded(kind, cause, {"cause": recorded} if recorded else {})
    unrecorded = {**task, "reason_facts": {}}
    if recorded in failures.CAUSES:
        assert failures.of(task) == failures.read(None, recorded), "the cause's own row"
    else:
        assert failures.of(task) == failures.of(unrecorded), "no cause the table knows: read by its words"
    unknown = {**task, "reason_facts": {"cause": "SomethingNew"}}
    assert failures.of(unknown) == failures.of(unrecorded) == failures.read(task["status_reason"], kind, {})


@pytest.mark.parametrize("kind", ["fix_unfinished", "review_no_verdict", "merge_checks_fix_unfinished"])
def test_a_run_with_no_grant_reads_as_the_spend_limit_a_person_raises(kind: str):
    found = failures.of(_recorded(kind, failures.NO_GRANT, {"cause": failures.NO_GRANT}))
    assert (found.kind, found.lift, found.diagnosis) == (failures.PERMANENT, failures.PERSON, "spend_limit")
    assert not found.outside


def test_a_fix_after_the_merge_reads_as_the_cause_its_own_loop_ended_on():
    reason = "the fix for deploy after https://github.com/o/r/pull/12: the review loop used its 3 fix rounds"
    for inner, facts, cause in (
        ("review_no_verdict", {"cause": "model_error"}, "model_error"),
        ("fix_rounds_used", {"rounds": 3}, "fix_rounds_used"),
        ("conflict_unresolved", {"cause": "clean_conflict_no_round"}, "clean_conflict_no_round"),
        ("review_no_verdict", {"cause": "completed"}, "review_no_verdict"),
        # Its reviewer's run ran out of room, which the inner record names no cause for: read by its words.
        ("review_no_verdict", {"round": 1}, "review_no_verdict"),
    ):
        assert failures.wrapped_cause(inner, facts) == cause
        task = {"status": "review_unresolved", "status_reason": reason, "reason_kind": "merge_fix_unresolved"}
        found = failures.of({**task, "reason_facts": {"checks": ["deploy"], "cause": cause}})
        if cause in failures.CAUSES:
            assert found == failures.read(None, cause)
        else:
            assert found == failures.read(reason, "merge_fix_unresolved", {})


@pytest.mark.parametrize("check", failures.CHECK_CAUSES)
def test_a_fix_after_the_merge_whose_check_stopped_is_read_by_its_words(check: str):
    """A check that stopped is decided by the check's own data (failures.check_stop), which this record does not
    carry: it reads as it did before causes were recorded, and holds no task for a check it cannot name."""
    assert failures.wrapped_cause(check, {"check": ["deploy"]}) == ""
    reason = "the fix for deploy after https://github.com/o/r/pull/12: The deploy check stopped before it finished."
    task = {"status": "review_unresolved", "status_reason": reason, "reason_kind": "merge_fix_unresolved"}
    assert failures.check_stop({**task, "reason_facts": {"checks": ["deploy"]}}) == ""
