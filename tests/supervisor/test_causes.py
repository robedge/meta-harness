"""A task's failure is read from the cause recorded beside its reason (supervisor/failures.py CAUSES), and only
a record with no cause the table knows is read by its words."""

import pytest
from temporalio.exceptions import ApplicationError

from meta_harness import outside, said
from meta_harness.run_service import workflows
from meta_harness.supervisor import explain, failures

# Each cause as a workflow records it: its kind, its facts, and the reason written beside them.
RECORDED = {
    "WorkerShutdown": (
        "run_error",
        "WorkerShutdown: Worker is shutting down and this activity did not complete in time",
    ),
    "TimeoutError": (
        "run_system_down",
        "run 1 on harness:pi/claude:opus stopped on Muxxy's side, and Muxxy took it up again 5 times: run_harness "
        "failed (TimeoutError): activity Heartbeat timeout",
    ),
    "SandboxUnavailable": ("run_system_down", "SandboxUnavailable: the sandbox did not start"),
    "HarnessUnavailable": ("run_system_down", "HarnessUnavailable: the harness server did not answer"),
    "ServiceLost": ("run_system_down", "ServiceLost: the run's database stopped under it"),
    "DiskLimit": ("run_disk_limit", "DiskLimit: Muxxy stopped the run because its files held 11.0 GB"),
    "GatewayUnavailable": ("run_system_down", "GatewayUnavailable: the HTTP Gateway did not answer"),
    "PlannerUnavailable": ("run_error", "PlannerUnavailable: the planner could not be asked"),
    "BudgetUnavailable": ("run_error", "BudgetUnavailable: the budget could not be read"),
    "NoModelKey": ("run_no_model_key", "NoModelKey: the goal's owner has set no model key"),
    "HarnessConfigError": ("run_config_error", "HarnessConfigError: the profile names no model"),
    "ImageMissing": (
        "run_config_error",
        "ImageMissing: the image harness-pi:old is not on this machine. Build it, or name an image it has in the "
        "harness profile",
    ),
    "max_turns": (
        "run_ended_for_good",
        "run 1 on harness:pi/claude:opus ended for good: ended ERROR (max_turns): None",
    ),
    "turn_limit": (
        "run_ended_for_good",
        "run 1 on harness:pi/claude:opus ended for good: ended ERROR (turn_limit): None",
    ),
    "max_minutes": (
        "run_ended_for_good",
        "run 1 on harness:pi/claude:opus ended for good: ended ERROR (max_minutes): None",
    ),
    "time_limit": (
        "run_ended_for_good",
        "run 1 on harness:pi/claude:opus ended for good: ended ERROR (time_limit): None",
    ),
    "spend_limit": (
        "run_ended_for_good",
        "run 1 on harness:pi/claude:opus ended for good: ended ERROR (spend_limit): None",
    ),
    "model_error": (
        "run_ended_for_good",
        "run 1 on harness:pi/claude:opus ended for good: ended ERROR (model_error): None",
    ),
    "harness_error": (
        "run_ended_for_good",
        "run 1 on harness:pi/claude:opus ended for good: ended ERROR (harness_error): None",
    ),
    "server_shutdown": (
        "run_ended_for_good",
        "run 1 on harness:pi/claude:opus ended for good: ended ERROR (server_shutdown): None",
    ),
    "cut_off": (
        "run_ended_for_good",
        "run 1 on harness:pi/claude:opus ended for good: ended ERROR (cut_off): None",
    ),
    "every_candidate_failed": ("every_candidate_failed", "every candidate failed (3 runs)"),
    "no_attempt_finished": ("no_attempt_finished", "none of the 3 attempts finished"),
    "run_cleanup_failed": (
        "run_cleanup_failed",
        "run 1 on harness:pi/claude:opus failed and its cleanup failed too, so it counts its whole $5.00 spend "
        "limit: run_harness failed (ServiceLost): its database stopped; cleanup_run failed: docker did not answer",
    ),
    "nothing_changed": ("nothing_changed", "pi changed nothing"),
    "sandbox_blocked": ("sandbox_blocked", "run 1 ended blocked: the sandbox refused a host; it needs egress to it"),
    # The agent's words after the workflow's name what is missing, and may say anything: a sandbox, a time limit.
    "needs_work": (
        "needs_work",
        "run 1 needs work that is not on the base branch yet: the sandbox route that timed out in task t-9 (max_turns)",
    ),
    "spend_limit_used": ("spend_limit_used", "the task spent its $5.00 spend limit after 3 runs"),
    "fix_rounds_used": ("fix_rounds_used", "the review loop used its 3 fix rounds"),
    "clean_conflict_no_round": (
        "clean_conflict_no_round",
        "review round 2 by harness:pi-review/claude:opus came back clean at 0123456789ab, but the pull request "
        "conflicts with its base. No fix round was left to resolve it: the loop used its 3 fix rounds",
    ),
    "checks_stopped_outside": (
        "checks_stopped_outside",
        "Console web app stopped while GitHub Actions was down. (outside_system github_actions)",
    ),
    "check_limit_low": (
        "check_limit_low",
        "Console web app stopped at its 10-minute time limit, and it usually takes 8 minutes, so the limit is too low.",
    ),
    "check_limit_unknown": (
        "check_limit_unknown",
        "Console web app stopped twice at its 10-minute time limit, and Muxxy has no usual time to judge the limit by.",
    ),
    "check_stopped": ("check_stopped", "Console web app stopped twice before it finished: the operation was canceled."),
    "merge_refused_check_stopped": (
        "merge_refused_check_stopped",
        "The review passed. GitHub would not merge pull request #12, because Console web app stopped before "
        "finishing. Muxxy runs Console web app again.",
    ),
    # --- a stop the workflow decided, which means the same for every record: its kind is its cause ---
    "goal_budget_ended": (
        "goal_budget_ended",
        "the goal had no budget left for the parallel runs, and no one raised the budget within 24 hours",
    ),
    "workflow_change_insecure": (
        "workflow_change_insecure",
        "it changed .github/workflows/ci.yml, and a security review did not pass it: It prints a secret. Nothing was "
        "pushed",
    ),
    "workflow_change_not_approved": (
        "workflow_change_not_approved",
        "nobody approved its change to .github/workflows/ci.yml within a day, so nothing was pushed",
    ),
    "merge_checks_pending": (
        "merge_checks_pending",
        "The review passed. Pull request #12 merged; the merge commit's checks did not finish in 120 minutes: deploy",
    ),
    "merge_checks_no_output": (
        "merge_checks_no_output",
        "The review passed. Pull request #12 merged; deploy failed on the merge commit 0123456789ab with no output a "
        "fix run could act on, so no fix run started",
    ),
    "merge_checks_fix_nothing": (
        "merge_checks_fix_nothing",
        "The review passed. Pull request #12 merged; deploy failed on the merge commit, and its fix changed nothing",
    ),
    "merge_checks_rounds_used": (
        "merge_checks_rounds_used",
        "The review passed. Pull request #12 merged; deploy failed on the merge commit, and the 3 fix rounds are used up",
    ),
    "merge_checks_spend_used": (
        "merge_checks_spend_used",
        "The review passed. Pull request #12 merged; deploy failed on the merge commit, and the spend limit is used up",
    ),
    "insecure_no_round": (
        "insecure_no_round",
        "The review passed. A security review did not pass pull request #12: It prints a secret. No fix round was "
        "left for it: the loop used its 3 fix rounds",
    ),
    "conflict_unresolved": (
        "conflict_unresolved",
        "the pull request conflicts with its base, and 3 conflict fix runs did not resolve it",
    ),
    "fix_changed_nothing": ("fix_changed_nothing", "fix round 2 changed nothing"),
    "checks_still_fail": ("checks_still_fail", "fix round 2 changed nothing, and lint still failed at 0123456789ab"),
    "fix_spend_used": ("fix_spend_used", "the task spent its $5.00 spend limit before fix round 3"),
    # --- a review run that gave no verdict for a reason of its own (failures.reviewer_cause) ---
    "reviewer_limit": (
        "review_no_verdict",
        "review round 2 got no verdict: harness:pi-review/openai:sol: ended ERROR (max_turns): The run passed its 10 "
        "turn limit.",
    ),
    "reviewer_disk_limit": (
        "review_no_verdict",
        "review round 2 got no verdict: harness:pi-review/openai:sol: run_harness failed (DiskLimit): Muxxy stopped "
        "the run because its files held 11.0 GB",
    ),
    "reviewer_cut_off": (
        "security_no_verdict",
        "The review passed. The security review of pull request #12 gave no verdict, so it did not merge: "
        "harness:pi-review/openai:sol gave no verdict: ended ERROR (cut_off): None. The Task Manager takes it on.",
    ),
    "reviewer_no_verdict": (
        "review_no_verdict",
        "review round 2 got no verdict: harness:pi-review/openai:sol: ended FINISHED (completed)",
    ),
}
# The rows whose words read another cause: a reviewer's own end reads as a model provider's wait, or as the task's own
# turn limit, which an edited or split issue lifts. Each row says what Muxxy knows it wrote: a new review can pass, so
# Muxxy retries it, with no outside system to wait for and no issue to split.
REVIEWERS = failures.REVIEWER_STOPS
# The kinds the model that reads failures was asked about before each had a row, since their words name no cause. Each
# row says what Muxxy knows it wrote, with the lift here. Only goal_budget_ended's differs from its words': they read
# as a failure a new run may pass, and only a person raising the goal's budget lifts it.
MEANT = {
    "goal_budget_ended": failures.PERSON,
    "workflow_change_insecure": failures.RUN,
    "conflict_unresolved": failures.RUN,
    "merge_checks_fix_nothing": failures.RUN,
    "fix_changed_nothing": failures.RUN,
    # A stronger model's fix rounds lift it first; nothing starts the task over (failures.KEEPS_WORK).
    "checks_still_fail": "retry_stronger",
}
DECIDED = ("kind", "restart", "permission", "outside", "unmerged", "out_of_run", "clean_blocked")


def _task(cause: str) -> dict:
    kind, reason = RECORDED[cause]
    facts = {} if cause == kind else {"cause": cause}
    return {"status": "failed", "status_reason": reason, "reason_kind": kind, "reason_facts": facts}


def test_every_cause_has_a_record_here_and_names_only_what_exists():
    assert set(RECORDED) == set(failures.CAUSES), "a cause with no recorded example, or an example of no cause"
    kinds = {kind for kind, _ in explain.RULES}
    for name, cause in failures.CAUSES.items():
        assert cause.decision in failures.DECISIONS, name
        waits_for = bool(cause.system) + cause.unmerged
        assert waits_for == (cause.decision == "wait"), f"{name}: a wait names one thing it waits for, and only a wait"
        assert (cause.decision == "ask") == bool(cause.permission), f"{name}: an ask names what is asked for"
        assert not cause.system or cause.system in outside.IDS, name
        assert not cause.permission or cause.permission in failures.PERMISSIONS, name
        assert not cause.diagnosis or cause.diagnosis in kinds, name
        assert RECORDED[name][0] in said.KINDS, f"{name}: recorded with a kind that has no sentence"


@pytest.mark.parametrize("cause", sorted(set(failures.CAUSES) - set(REVIEWERS)))
def test_a_cause_decides_what_its_reasons_words_decided(cause: str):
    """Reading the cause changes no decision for a reason the words already read right."""
    task = _task(cause)
    by_cause, by_words = failures.of(task), failures.from_words(task["status_reason"])
    assert by_cause.cause == cause and by_cause.known
    for part in DECIDED:
        assert getattr(by_cause, part) == getattr(by_words, part), (cause, part)


@pytest.mark.parametrize("cause", sorted(MEANT))
def test_a_row_for_a_kind_the_model_read_says_what_muxxy_wrote(cause: str):
    task = _task(cause)
    assert not failures.from_words(task["status_reason"]).known, "the model was asked about it before its row"
    assert failures.of(task).known and failures.of(task).lift == MEANT[cause]


@pytest.mark.parametrize("cause", REVIEWERS)
def test_a_reviewers_own_end_is_retried_and_never_splits_or_edits_an_issue(cause: str):
    task = _task(cause)
    read = failures.of(task)
    assert read.known and read.cause == cause
    assert (read.kind, read.lift, read.outside, read.out_of_run) == (failures.TRANSIENT, failures.RUN, None, False)
    assert not read.restart, "a retry of a reviewer's end is one of the task's tries"
    assert explain.diagnose(task)["kind"] == "no_verdict"


def test_a_conflict_that_kept_a_clean_review_from_merging_reads_as_its_words_did():
    """The row of conflict_unresolved cannot say both: one that kept a clean review from merging records the cause
    whose words its reason has (run_service/workflows.py _conflict_cause)."""
    clean = "review round 2 by harness:pi-review/claude:opus came back clean at 0123456789ab"
    reason = workflows._unresolved_conflict(clean, 3)
    task = {
        "status": "review_unresolved",
        "status_reason": reason,
        "reason_kind": "conflict_unresolved",
        "reason_facts": {"rounds": 3, "cause": workflows._conflict_cause(clean)},
    }
    by_cause, by_words = failures.of(task), failures.from_words(reason)
    assert by_cause.known and by_cause.cause == "clean_conflict_no_round"
    for part in (*DECIDED, "lift", "diagnosis"):
        assert getattr(by_cause, part) == getattr(by_words, part), part
    assert workflows._conflict_cause("") == ""


def test_a_cause_decides_whatever_else_the_reason_says():
    """The words of an error's own text no longer change the decision. A run the harness stopped, whose error
    happens to mention a spend limit, read as the task's own failure by its words. Its cause says the sandbox
    host stopped it."""
    reason = (
        "run 1 on harness:pi/claude:opus ended for good: ended ERROR (harness_error): the container was killed "
        "while it logged 'spend limit reached'"
    )
    task = {"status_reason": reason, "reason_kind": "run_ended_for_good", "reason_facts": {"cause": "harness_error"}}
    by_words = failures.from_words(reason)
    assert (by_words.kind, by_words.outside) == (failures.PERMANENT, None)
    found = failures.of(task)
    assert (found.kind, found.outside) == (failures.TRANSIENT, "sandbox_host")


def test_a_record_with_no_cause_the_table_knows_is_read_by_its_words():
    """A record from before causes, one the earlier code writes during a deploy, and a cause not in the table."""
    reason = "WorkerShutdown: Worker is shutting down and this activity did not complete in time"
    for kind, facts in ((None, None), ("run_error", {}), ("run_error", {"cause": "SomethingNew"})):
        task = {"status_reason": reason, "reason_kind": kind, "reason_facts": facts}
        assert failures.of(task) == failures.from_words(reason)
        assert failures.of(task).restart
    unread = failures.of({"status_reason": "something nobody expected", "reason_kind": "run_error"})
    assert (unread.kind, unread.known) == (failures.PERMANENT, False)


def test_every_error_type_and_end_reason_a_workflow_tells_apart_is_a_cause():
    """What the workflow records as a cause: the error types it gives a kind, and every error type and end reason
    failures.of_run tells apart, Muxxy's own and the provider's. A code host's error is left to its words, which
    say whether the host refused or was down."""
    by_words = {"CodeHostError"}
    named = {*workflows.ERROR_KINDS, *failures.MUXXY_ERROR_TYPES, *failures.NEW_SANDBOX_ERROR_TYPES}
    named |= {*failures.MUXXY_END_REASONS, *failures.PROVIDER_END_REASONS, workflows.WORKER_SHUTDOWN}
    assert named - set(failures.CAUSES) == by_words


def test_a_workflow_records_the_type_of_an_error_it_did_not_decide_as_its_cause():
    assert workflows._error_kind(ApplicationError("the worker stopped", type="WorkerShutdown")) == (
        "run_error",
        {"cause": "WorkerShutdown"},
    )
    assert workflows._error_kind(ApplicationError("no key", type="NoModelKey")) == (
        "run_no_model_key",
        {"cause": "NoModelKey"},
    )
    assert workflows._error_kind(RuntimeError("anything else")) == ("run_error", {})


def test_a_cause_names_its_diagnosis_whatever_the_reason_says():
    """A review a worker restart stopped is said as the system's stop, with its kind and remedies as before."""
    task = {
        "status": "review_unresolved",
        "status_reason": "the review loop stopped: the activity did not finish",
        "reason_kind": "review_loop_stopped",
        "reason_facts": {"cause": "WorkerShutdown"},
    }
    assert explain.diagnose(task)["kind"] == "infrastructure"
    assert explain.diagnose({**task, "reason_facts": {}})["kind"] == "no_verdict"


@pytest.mark.parametrize(
    "cause", sorted(name for name, cause in failures.CAUSES.items() if cause.diagnosis and name not in REVIEWERS)
)
def test_a_causes_diagnosis_is_the_one_its_reasons_words_gave(cause: str):
    """Where the words found a diagnosis, the cause names the same one, with the same remedies. Where they found
    none ("The task failed", with the raw reason), the cause now names one."""
    task = _task(cause)
    by_cause = explain.diagnose(task)
    by_words = explain.diagnose({**task, "reason_kind": None, "reason_facts": None})
    assert by_cause["kind"] == failures.CAUSES[cause].diagnosis
    if not str(by_words["kind"]).startswith("other:"):
        assert (by_cause["kind"], by_cause["remedies"]) == (by_words["kind"], by_words["remedies"])


def test_a_cause_names_a_diagnosis_where_the_words_found_none():
    for cause in ("HarnessUnavailable", "ServiceLost"):
        task = _task(cause)
        assert explain.diagnose({**task, "reason_facts": None})["summary"] == "The task failed"
        assert explain.diagnose(task)["kind"] == "infrastructure"


# --- what holds an issue, and what a task's own kind says ---

HELD = {
    "reread": "octo, who has no write access to o/r, changed it after an operator read it. Read the issue again",
    "no_repo": "it names none of the goal's repos (o/a, o/b): add a line `Repo: <owner/name>` to its description",
    "outsider": "opened by octo, who has no write access to o/r: read the issue, then use Run anyway",
    "access": "it changes .github/workflows/ci.yml, and Muxxy may not change a workflow file: no workflow scope",
    "outside": "it changes .github/workflows/ci.yml, and whether Muxxy may (outside_system github_api)",
    "copy": "it is the same work as o/r#3, which this goal already has",
    "after_plan": "it joined the goal after its plan was approved, so the plan does not cover it",
    "size": "sized large: it touches 14 files. Split it, or run it anyway",
    "gaps": "the goal is strict and the issue is missing acceptance checks. Add them, or run it anyway",
    "split": "split into o/r#8, o/r#9, which run in its place",
    "by_plan": "the plan split it into o/r#8 and o/r#9",
    "person": "Needs a person: grant the GitHub App the code scanning permission.",
}


def test_every_hold_has_a_reason_here_and_its_words_name_it():
    from meta_harness.planner import aside, splits

    assert set(HELD) == set(failures.HOLDS)
    for kind, reason in HELD.items():
        assert failures.hold_of({"held_reason": reason}) == kind, kind
    assert HELD["size"].startswith(aside.LARGE) and aside.ACCESS in HELD["access"]
    assert HELD["split"].startswith(splits.SPLIT) and HELD["by_plan"].startswith(splits.BY_PLAN)


def test_a_recorded_hold_is_read_whatever_its_reason_says():
    link = {"held_reason": "sized large, and it changes a workflow file", "held_kind": "access"}
    assert failures.hold_of(link) == "access"
    assert failures.hold_of({**link, "held_kind": None}) == "size"
    assert failures.hold_of({"held_reason": None, "held_kind": "size"}) == ""


def test_every_hold_the_sweep_writes_names_its_kind():
    """Each call of the sweep's _hold that holds an issue passes a kind: none is left to its words."""
    import ast
    from pathlib import Path

    source = Path(__file__).resolve().parents[2] / "src/meta_harness/planner/sweep.py"
    calls = [
        node
        for node in ast.walk(ast.parse(source.read_text()))
        if isinstance(node, ast.Call) and node.args and getattr(node.args[0], "id", "") == "_hold"
    ]
    assert len(calls) >= 8
    for call in calls:
        if isinstance(call.args[2], ast.Constant) and call.args[2].value is None:
            continue
        assert len(call.args) == 4, f"sweep.py:{call.lineno}: a hold with no kind"


@pytest.mark.parametrize(
    ("kind", "reason", "flag"),
    [
        ("unreviewed", "the pull request has no reviewer: every model failed", "unreviewed"),
        ("held_for_operator", "review passed; held for an operator: it changes deploy/", "held_for_operator"),
        ("already_done", "the work is already on the base branch: in src/cache.py", "already_done"),
    ],
)
def test_a_tasks_kind_says_what_its_reasons_words_said(kind: str, reason: str, flag: str):
    task = {"status": "ready", "status_reason": reason, "reason_kind": kind, "reason_facts": {}}
    assert getattr(failures.of(task), flag)
    assert getattr(failures.from_words(reason), flag)
    other = {**task, "reason_kind": "ready_for_merge"}
    assert not getattr(failures.of(other), flag), "a record with a kind is read by its kind, not its words"


def test_explain_picks_no_diagnosis_by_its_own_words():
    """The one place that matches a failure's words is failures.from_words: explain only writes what it names."""
    import json
    from pathlib import Path

    listed = json.loads((Path(__file__).resolve().parents[1] / "said_rules_cases.json").read_text())
    assert "words" not in listed.get("supervisor/explain.py", {})
    assert {kind for kind, _ in failures.DIAGNOSES} == {kind for kind, _ in explain.RULES}
