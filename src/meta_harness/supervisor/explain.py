"""What went wrong with a task or an issue, said for a person: what happened, why, and what to do.

A failure is recorded as one line of text (a task's status_reason, an issue's refused_reason). The console
once read that line with its own patterns and decided from it what had failed and which way out to offer, so
two pages could say two things about one failure. This module reads it once, on the server, and the Task API
serves the answer with the task's standing (`moves.served`), the goal's issues with each issue: the console
draws it and decides nothing.

A diagnosis is {kind, summary, cause, fix, detail, remedies}. kind is shared by failures of the same kind, so a
list can say them once. remedies are the links and the retry a message about several tasks offers: `retry`,
`retry_more` (a retry with a higher spend limit, since the last was used up), `task`, `config` and `issue`.
One task's own buttons are its standing's moves, which follow its goal's autonomy; these never stand in for them.
"""

import re
from collections.abc import Callable
from typing import TYPE_CHECKING, Any

from meta_harness import budget_request

if TYPE_CHECKING:
    from meta_harness.supervisor.failures import Read

Diagnosis = dict[str, Any]


def _unwrap(reason: str) -> str:
    """The error that matters, without the wrappers the workflow and Temporal put around it."""
    text = reason.strip()
    text = re.sub(r"^TaskFailed:\s*", "", text)
    text = re.sub(r"^run \d+ on \S+ ended for good:\s*", "", text)
    text = re.sub(r"^run_harness failed \((\w+)\):\s*(?:\1:\s*)?", "", text)
    return text


def _usd(amount: str) -> str:
    return f"${float(amount):,.2f}"


def _said(summary: str, cause: str, fix: str, remedies: list[str]) -> Diagnosis:
    return {"summary": summary, "cause": cause, "fix": fix, "remedies": remedies}


CLEAN_CONFLICT = _said(
    "The review passed, but the pull request conflicts with the branch it merges into",
    "Resolving the conflict takes a fix round, and the task had used all of its fix rounds. The review itself passed.",
    "Press Merge. Muxxy resolves any conflict first, and the pull request merges once its checks and review pass.",
    ["task", "retry"],
)
# The same, for a review that passed at the pull request's head while nothing kept it from merging but its loop
# stopping (supervisor/rules.py _parked, said.py review_clean_unmerged): it does not conflict.
CLEAN_UNMERGED = _said(
    "The review passed, and the pull request has not merged",
    "The review passed at the pull request's current commit, and its review loop ended before the merge.",
    "Press Merge. The pull request merges once its checks pass.",
    ["task", "retry"],
)
# A running task held for budget, for its own spend limit or for its goal's budget (budget_request.held_for).
BUDGET_HOLD = {
    "kind": "budget_hold",
    **_said(
        "Paused: the task reached its spend limit",
        "Muxxy keeps the work so far, and the run goes on as soon as the task has more to spend.",
        "Open the task and raise its spend limit to carry on, or end it there.",
        ["task"],
    ),
}
BUDGET_HOLD_GOAL = {
    "kind": "budget_hold_goal",
    **_said(
        "Paused: the goal has too little budget left",
        "Muxxy keeps the work so far, and the run goes on as soon as the goal has more to spend.",
        "Open the task and raise the goal's budget to carry on, or end it there.",
        ["task"],
    ),
}


class _Found:
    """What a failure's words carried (failures.Read): its groups, read as a match's are (found[1] is the first),
    and what a second model found missing after a run changed nothing."""

    def __init__(self, groups: tuple[str | None, ...] = (), missing: str = ""):
        self.groups, self.missing = groups, missing

    def __getitem__(self, index: int) -> str:
        return str(self.groups[index - 1] or "") if 0 < index <= len(self.groups) else ""


def _no_change(found: _Found, detail: str) -> Diagnosis:
    # A second model read the base branch and found the work missing: what it found is the thing to act on.
    missing = found.missing
    if missing:
        return _said(
            "The task's run changed no files, and the work is still not done",
            "The agent ended its run without changing the repo. A second model then read the branch the task works "
            f"from and found the work missing: {missing}",
            "Say in the issue what to change, with the file when you know it, then retry. If the issue is too large, "
            "split it.",
            ["issue", "task", "retry"],
        )
    return _said(
        "The task's run finished without changing any file",
        "The agent ended its run without changing the repo, so there is no pull request. No second model checked "
        "whether the work is already done.",
        "Read the run's last turn on the task's page. Close the issue if it is done; otherwise say in the issue what "
        "to change, then retry.",
        ["task", "issue", "retry"],
    )


# Each diagnosis, in the order failures.DIAGNOSES checks their words: (kind, what it says). The groups are what
# the words carried (failures.Read.found), such as an amount or a status.
RULES: list[tuple[str, Callable[["_Found", str], Diagnosis]]] = [
    (
        "grant_spend_limit",
        lambda m, _: _said(
            "The task's run could not start: the HTTP Gateway refused its spend limit",
            f"The run asked for a {_usd(m[1])} spend limit, and the HTTP Gateway allows at most $999,999.99. Under "
            "the track budget policy, Muxxy asked for one dollar too many. That bug is fixed. No model was called "
            "and nothing was spent.",
            "Retry the task. If it fails the same way, this Muxxy deployment is older than the fix. Ask an admin to "
            "check the last deploy.",
            ["retry"],
        ),
    ),
    (
        "grant_refused",
        lambda m, _: _said(
            "The task's run could not start: the HTTP Gateway refused it",
            f"The HTTP Gateway answered {m[1]} when the run asked for permission to call a model, so no model was "
            "called. The recorded error says which field it refused.",
            "Check that the HTTP Gateway serves the engine and model set for the tier, then retry the task.",
            ["retry", "config"],
        ),
    ),
    (
        "config",
        lambda _, detail: _said(
            "The task's run could not start: a setting is wrong",
            "Muxxy could not start the run because a setting it needs is wrong. The details name the setting.",
            "Fix the setting the error names (a profile, a tier or the worker's environment), then retry the task.",
            ["config", "retry"],
        ),
    ),
    (
        "spend_limit",
        lambda m, _: _said(
            f"The task used up its {m[1] or 'spend limit'}",
            "Its runs together reached the task's spend limit before the work was finished. What they changed is on "
            "the task's page.",
            "Retry with a higher spend limit, or split the issue into smaller ones if it is too large for one task.",
            ["retry_more", "task"],
        ),
    ),
    (
        "cut_off",
        lambda _m, _d: _said(
            "The task's run was cut off before it made the change",
            "The model's reply hit its output limit before the run changed any file. Muxxy published "
            "nothing from the run.",
            "Retry the task. If it is cut off again, split the issue into smaller ones.",
            ["retry", "task", "issue"],
        ),
    ),
    ("no_change", _no_change),
    (
        "limit",
        lambda _m, _d: _said(
            "The task's run stopped at its turn or time limit before it finished",
            "The profile's turn or time limit ended the run before it finished. Nothing from the run was published.",
            "Retry the task. If it stops again, the issue is too large for one run: split it, or raise the profile's "
            "turn or time limit.",
            ["retry", "config"],
        ),
    ),
    (
        "model",
        lambda _m, _d: _said(
            "Every model tried for the task failed",
            "Each model's run ended on a model or provider error, so there were no models left to try. The usual "
            "cause is a provider outage or a rate limit.",
            "Retry the task once the provider answers again. If it keeps failing, check the HTTP Gateway's health on "
            "the Overview.",
            ["retry", "task"],
        ),
    ),
    (
        "infrastructure",
        lambda _m, _d: _said(
            "A system the task's run needs stopped answering",
            "The run stopped on a fault on Muxxy's side: its sandbox, its harness server, the HTTP Gateway, a worker "
            "restart or a lost heartbeat.",
            "Retry the task. If it fails again, its page links the warnings and errors logged for it.",
            ["retry", "task"],
        ),
    ),
    # The review passed, and the merge found the pull request conflicting with its base, with no fix round left
    # to resolve it: what is left is the conflict, not the review (failures.clean_blocked).
    (
        "clean_conflict",
        lambda _m, _d: CLEAN_CONFLICT,
    ),
    (
        "fix_rounds",
        lambda m, _: _said(
            f"The review still asked for changes after {m[1]} fix rounds",
            "The pull request is open, and the findings from the last review are not fixed. Muxxy stops after that "
            "many fix rounds to limit what the task spends.",
            "Read the last review on the task's page. Then merge the pull request as it is, retry for another set of "
            "rounds, or fix the findings on the branch yourself.",
            ["task", "retry"],
        ),
    ),
    (
        "no_verdict",
        lambda _m, _d: _said(
            "A review run ended without a verdict",
            "The pull request is open, but its review did not finish, so Muxxy does not know whether it can merge.",
            "Retry to review it again, or review the pull request yourself on the task's page.",
            ["retry", "task"],
        ),
    ),
]

# The failures that end a task: what a diagnosis is about, besides a budget hold.
FAILED = ("failed", "review_unresolved")


# The diagnoses whose words need nothing from the reason: a recorded cause that names one gets it whatever the
# reason says. A spend limit's names its amount when the reason has it.
WORDLESS = (
    "config",
    "cut_off",
    "no_change",
    "limit",
    "model",
    "infrastructure",
    "clean_conflict",
    "no_verdict",
    "spend_limit",
)


def of_reason(
    reason: str | None, unresolved: bool = False, kind: str | None = None, facts: dict[str, Any] | None = None
) -> Diagnosis:
    """What a recorded failure says. kind and facts: what was recorded beside the line. When they name a cause
    (failures.CAUSES), the diagnosis that cause names is the one written. Without one, the first rule the line
    matches. With no rule, the record's own sentence and the move that lifts its cause (`_unmatched`).
    unresolved: the line ended a review loop, not a run."""
    from meta_harness.supervisor import failures

    recorded = reason or ""
    detail = _unwrap(recorded)
    words = failures.from_words(recorded)
    read = failures.read(recorded, kind, facts)
    diagnosis = read.diagnosis
    found = _Found(words.found, words.missing)
    if read.cause in failures.CHECK_CAUSES:
        return {"kind": read.cause, "detail": detail, **_check_stop(read, facts)}
    if read.cause == failures.CHECKS_STILL_FAIL:
        return {"kind": read.cause, "detail": detail, **_still_fail(facts)}
    writers = dict(RULES)
    if diagnosis in writers and (words.diagnosis == diagnosis or diagnosis in WORDLESS):
        return {"kind": diagnosis, "detail": detail, **writers[diagnosis](found, detail)}
    if words.diagnosis in writers:
        return {"kind": words.diagnosis, "detail": detail, **writers[words.diagnosis](found, detail)}
    return _unmatched(detail, unresolved, read, kind, facts)


# The summary of a review loop that ended on a pull request's check that stopped, where no failure was the work's
# (failures.of_check), by its cause. No review has findings, so none of these speaks of one.
CHECK_SUMMARIES = {
    "checks_stopped_outside": "A check stopped while GitHub Actions was down",
    "check_limit_low": "A check's time limit is too low",
    "check_limit_unknown": "A check stopped at its time limit",
    "check_stopped": "A check stopped before it finished",
}


def _check_stop(read: "Read", facts: dict[str, Any] | None) -> dict[str, Any]:
    """What a check that stopped says on the task's card: what happened, in its cause's sentence with the check's
    recorded data named, and what lets it go on: wait for GitHub Actions, wait for the repo's time limit
    (supervisor/rules.py _limit_low), or retry, which starts the check again. Every card offers Retry, though nobody
    is asked about the task: a person who raised a limit by hand or updated the branch sends the task through its
    checks with it."""
    from meta_harness import said
    from meta_harness.supervisor import failures

    cause = read.cause
    fix = _lifted(read) if read.lift == failures.WAIT and read.outside else said.KINDS[cause].next
    return _said(CHECK_SUMMARIES[cause], said.happened(cause, facts), fix, ["task", "retry"])


def _still_fail(facts: dict[str, Any] | None) -> dict[str, Any]:
    """What checks that still fail after a fix round that changed nothing say on the task's card
    (failures.CHECKS_STILL_FAIL): the round and the checks, in the cause's sentence, and what a person does. No review
    found anything, so nothing here speaks of findings. The fix run's answer, which usually says why the check fails
    outside the change, is in the pull request's description, where the task's page shows each fix round's."""
    from meta_harness import said
    from meta_harness.supervisor import failures

    return _said(
        "A fix round changed nothing, and the checks it was asked to fix still fail",
        said.happened(failures.CHECKS_STILL_FAIL, facts),
        said.RETRY_OR_MERGE,
        ["task", "retry"],
    )


# What to do about a failure no rule writes when a new run can pass now (failures.RUN).
RETRY = "Retry the task."
# What to do when only a person's step lifts the cause, and neither said.py STOPS has a sentence for its diagnosis nor
# said.py KINDS one for the cause.
PERSONS_STEP = "Fix what stopped it, then retry the task."
# What to do about a review loop whose fix run needs a change that is not on the default branch yet. The Task Manager
# sends it back to review with its retry waits, and asks a person once those are used (rules._parked).
UNMERGED_REVIEW = "Retry the task once the work it needs is on the default branch."


def _unmatched(
    detail: str, unresolved: bool, read: "Read", kind: str | None, facts: dict[str, Any] | None
) -> Diagnosis:
    """A failure no rule writes. Its cause is the sentence said.py has for the record's kind, else the line as
    recorded, in the words a person reads (said.inline): the needs list, the tracker and the Task Manager say this
    cause too (said.stop), so it holds no internals. Its fix is the move that lifts the cause
    (failures.Read.lift), which a failed task's moves offer first (moves.ranked), so the card and the buttons
    agree. A review loop that stopped with a review's findings standing (failures.findings_left) has the review's
    own fix; one that stopped on any other cause has its cause's."""
    from meta_harness import said
    from meta_harness.supervisor import failures

    if kind and kind in said.KINDS:
        cause = said.happened(kind, facts)
    else:
        line = said.inline(detail)
        cause = f"Muxxy recorded: {line}" if line else "No reason was recorded."
    findings = unresolved and failures.findings_left(read.cause)
    if findings:
        fix = "Read the last review on the task's page, then merge, retry or fix it yourself."
    else:
        fix = _lifted(read, unresolved)
    issue = not findings and read.lift == "edit_issue"
    return {
        "kind": f"other:{detail}",
        "summary": "The review loop ended without a clean review" if unresolved else "The task failed",
        "cause": cause,
        "fix": fix,
        "remedies": ["issue", "task", "retry"] if issue else ["task", "retry"],
        "detail": detail,
    }


def _lifted(read: "Read", unresolved: bool = False) -> str:
    """What to do about a failed task, or a review loop that stopped on a cause that left no review's findings
    (unresolved), from what lifts its cause (failures.Read.lift): retry it now; retry it once the outside system it
    waits for answers; nothing, while Muxxy waits for a change a failed task's run needs to merge; take the person's
    step the move names, then retry; or, for a step no button does, the step said.py STOPS gives for its diagnosis."""
    from meta_harness import outside, said
    from meta_harness.supervisor import failures, moves

    if read.lift == failures.WAIT and read.unmerged:
        # The Task Manager's own words for that wait (rules.py waits_for_work), so the card and the standing agree. It
        # waits so for a failed task only: a review loop goes back to review with its retry waits.
        return UNMERGED_REVIEW if unresolved else said.KINDS["waits_for_work"].next
    if read.lift == failures.WAIT:
        system = outside.get(read.outside)
        if system is None:
            return RETRY
        called = re.sub(r"^The ", "the ", system.called)
        return f"Retry the task once {called} answers again."
    if read.lift == failures.PERSON:
        if read.diagnosis and read.diagnosis in said.STOPS:
            return said.STOPS[read.diagnosis][1]
        # A cause with a sentence of its own says the person's step, such as raising the goal's budget.
        return said.KINDS[read.cause].next if read.cause in said.KINDS else PERSONS_STEP
    if read.lift != failures.RUN and read.lift in moves.MOVES:
        return f"{moves.MOVES[read.lift]} Then retry the task."
    return RETRY


def named(reason: str | None) -> str | None:
    """The summary of a recorded failure line when a rule knows it, else None: for one run's line among many."""
    found = of_reason(reason)
    return None if str(found["kind"]).startswith("other:") else str(found["summary"])


def refused(reason: str) -> Diagnosis:
    """Why the planner made no task for an issue, and what to do about it."""
    from meta_harness.supervisor import failures

    no_checks = failures.from_words(reason).no_checks
    if no_checks:
        return {
            "kind": "refused_no_checks",
            **_said(
                "Not started: the issue names no acceptance checks",
                "A task needs commands that prove its work. The issue lists none, and the repo has no default checks "
                "in Configuration.",
                'Add an "## Acceptance checks" section to the issue with one command per line, or give the repo '
                "default checks in Configuration. Muxxy reads the issue again the next time it checks the goal's "
                "issues, and makes a task for it.",
                ["issue", "config"],
            ),
            "detail": reason,
        }
    return {
        "kind": "refused",
        **_said(
            "Not started: the Goal Planner refused the issue",
            f"The Goal Planner did not make a task for it: {reason}.",
            "Edit the issue to fix that. Muxxy reads it again the next time it checks the goal's issues.",
            ["issue"],
        ),
        "detail": reason,
    }


def diagnose(task: dict, situation: str = "", conflict: bool = True) -> Diagnosis | None:
    """What went wrong with the task, or None when nothing did: a task that failed or ended its review
    unresolved, or a running task held for budget. situation: the supervisor's, whose finding that the review
    passed (review_clean_conflict) is said as that, and whose wait for a change that went stale
    (waits_for_work_stale) gives the person's step. conflict: for a review that passed, whether the Task Manager
    found the pull request conflicting with its base (failures.review_conflicts); a card speaks of a conflict only
    then."""
    status = str(task.get("status") or "")
    reason = task.get("status_reason")
    if status == "running" and task.get("waiting_on") == "budget":
        # Only the one budget that lifts the hold, as the supervisor's decision names it.
        held = BUDGET_HOLD_GOAL if budget_request.held_for(reason) == "goal" else BUDGET_HOLD
        return {**held, "detail": reason or ""}
    if status not in FAILED:
        return None
    found = of_reason(
        reason, unresolved=status == "review_unresolved", kind=task.get("reason_kind"), facts=task.get("reason_facts")
    )
    if situation == "review_clean_conflict":
        from meta_harness.supervisor import failures

        clean = {**found, "kind": "clean_conflict", **(CLEAN_CONFLICT if conflict else CLEAN_UNMERGED)}
        if found["kind"] != "clean_conflict" and not failures.left_findings(task):
            # Its loop stopped after the review passed on a cause of its own, such as a spend limit or an outage: the
            # card says that cause where the used fix rounds would be, and still asks for the merge.
            from meta_harness import said

            clean["cause"] = f"{said.stop(found)[0]} The review itself passed."
        return clean
    if situation == "waits_for_work_stale":
        from meta_harness import said

        # The Task Manager no longer waits for the change, and asks a person: the card says the same step.
        return {**found, "fix": said.KINDS[situation].next}
    return found


def stop_title(task: dict) -> str | None:
    """What titles the step a review_unresolved task stopped at, when its loop stopped on a cause that left no
    review's findings (failures.left_findings): its card's summary, such as "A check stopped at its time limit". None
    for any other task, and for one whose review left findings, which its status titles. The task's status event
    carries it (tasks/service.py), so every page titles that step in the same words, for a stop long past too."""
    from meta_harness.supervisor import failures

    if task.get("status") != "review_unresolved" or failures.left_findings(task):
        return None
    found = diagnose(task)
    return str(found["summary"]) if found else None


def for_issue(link: dict, task: dict | None) -> Diagnosis | None:
    """What went wrong with a goal's issue: the planner's refusal when it made no task, else its task's."""
    if link.get("refused_reason"):
        return refused(str(link["refused_reason"]))
    if task:
        held = task.get("standing") or {}
        return diagnose(task, str(held.get("situation") or ""), bool(held.get("review_conflicts")))
    return None
