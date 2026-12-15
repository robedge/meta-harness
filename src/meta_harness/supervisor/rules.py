"""Who has a task, and what the supervisor does about it: one pure decision from the task's facts.

Every other part of the control plane moves a task when something happens to it: a workflow step ends, a
sweep sees an issue close, an operator presses a button. A task whose event never comes sits where it is.
The supervisor works the other way. Each pass it looks at where every open task stands now, and `decide`
answers one question for each: who has it?

    workflow    its RunTask workflow is running and will move it
    scheduler   it is queued, and an admission pass starts it or records why it holds it
    planner     a goal's sweep moves it: releases it when its dependencies close, ends it at its pull request
    supervisor  no one else has it: the supervisor's own action moves it, or it waits on something only
                the supervisor is watching, and looks again each pass (Decision.action)
    operator    it waits on a person, and `ask` says exactly what for
    outside     it waits on a system outside Muxxy that is down (meta_harness/outside.py): GitHub Actions, the
                code host, a model provider, the tracker, or one of Muxxy's own that is not answering. Nobody is
                asked, nothing is spent on it and none of its tries or clocks run until that system is back

There is no seventh answer. `decide` is total: every combination of a task's status, what it waits on, its
workflow's state, its pull request's state and its goal's status gets an owner, and tests/supervisor walks
all of them to prove it. A new status or sub-state with no rule fails that test, which is what keeps a task
from being left with no one again.
"""

from dataclasses import dataclass, field, replace
from datetime import UTC, datetime, timedelta
from typing import Any

from meta_harness import errors, outside, shown
from meta_harness.supervisor import failures, moves, pulls

OWNERS = ("workflow", "scheduler", "planner", "supervisor", "operator", "outside")
# The one situation of a task that waits on an outside system: which system is the decision's `system`.
WAITS_ON_OUTSIDE = "waits_on_outside"
# The supervisor's actions that start a run or reach the code host: none is taken while a system a run needs
# is down, since it would spend into the outage and fail the same way.
SPENDS = ("retry", "retry_stronger", "fix_again", "start_over", "review", "merge", "restart_checks")
# Of those, the ones that only ask the code host for something and run no model.
HOST_ONLY = ("merge", "restart_checks")
# Situations a down system does not explain: the task is over, a person's decision or permission is what it
# waits on, or Muxxy's own housekeeping moves it. Each stays what it is during an outage.
NOT_OUTSIDE = (
    "goal_ended",
    "no_workflow",
    "pull_request_ended",
    "stopped_by_switch",
    "canceled_with_pull_request",
    "canceled",
    "goal_not_active",
    "budget_hold",
    "budget_hold_raise",
    "budget_hold_ceiling",
    "budget_hold_ended",
    "review_hold",
    "operator_review",
    "workflow_change",
    "blocked_on_stuck",
    "blocked_on_unheld",
    "blocked_no_goal",
    "parked_no_pull_request",
    "ready",
    "merge_held",
    "security_refused",
    "merge_unreviewed",
    "merge_blocked",
    "needs_github_connection",
    "needs_model_key",
    "needs_github_app",
    "needs_sandbox_change",
)
# What only a person can give (failures.PERMISSIONS): the situation, why, the ask, and the move whose button
# takes them to the fix. Asked at every level of autonomy, never set aside, never tried on a stronger model.
PERMISSIONS = {
    "github_connection": (
        "needs_github_connection",
        "GitHub no longer accepts the connection this task works through",
        "Reconnect GitHub, then retry the task.",
        "reconnect_github",
    ),
    "model_key": (
        "needs_model_key",
        "the task has no model key to run with",
        "Add a model key, then retry the task.",
        "add_model_key",
    ),
    "github_app": (
        "needs_github_app",
        "Muxxy's GitHub App cannot reach this task's repository",
        "Install Muxxy's GitHub App on the repository, or give it the access it lacks, then retry the task.",
        "install_app",
    ),
    # The agent's blocked tool ended the run: what it needed is in the task's facts (blocked_what, blocked_needs).
    "sandbox": (
        "needs_sandbox_change",
        "the sandbox, the run profile or a missing permission stopped the task's run",
        "Edit the issue to fit what the sandbox allows, or ask a sysadmin to allow what it needs, then retry the task.",
        "open_egress_setting",
    ),
}
# Situations in which nothing is left to do for a task, and nobody has it: it was canceled, or its goal was and
# the task ended or is parked. Their decisions are recorded under the planner, whose sweep closes what is left
# of a goal, and a reader is told the task is over, not that the planner has work on it.
OVER = ("canceled", "failed_goal_ended", "goal_ended")


# A task of a goal that asks nobody, which a person would otherwise be asked about: every step Muxxy takes by
# itself has been tried. The goal goes on without it, and lists it when it ends. It keeps its moves, so its
# owner can act on it at any time.
SET_ASIDE = "set_aside"
# The situation of a review_unresolved task whose review loop stopped on a cause that left no review's findings
# standing (failures.findings_left), once Muxxy has no step of its own left for it (_stopped_review).
REVIEW_ENDED = "review_ended_by_cause"
# What is set aside. Anything else that ends at a person still does, at every level: a budget, the kill
# switch, a goal that is not running, a review a person took, and what only a person can give, such as an
# approval the code host wants or a key for a reviewing model.
SETS_ASIDE = (
    "failed",
    "failed_long_ago",
    "failed_retries_used",
    "failed_retry_off",
    "failed_restarts_used",
    "review_unresolved",
    REVIEW_ENDED,
    failures.CHECKS_STILL_FAIL,
    "review_unresolved_conflict",
    "review_clean_conflict",
    "merge_held",
    "merge_refused",
    "merge_wait_stale",
    "waits_for_work_stale",
    "merge_tries_used",
    "checks_missing_restarted",
    "blocked_on_stuck",
    "blocked_on_unheld",
)
ASKS_NOBODY = ("full", "yolo")
# The kind of a paused goal's task that Muxxy moves itself once the goal resumes (paused_waits).
PAUSED_WAITS = "paused_goal_waits"
# Every wait of the Task Manager's ends (first principle 1). One that no outside system ends goes stale once it has
# lasted loop.WAIT_LONGEST (Facts.stale): it becomes the stop named here, which asks a person and names what it
# waited for (_stale), and stays that stop while nothing else changes.
GOES_STALE = {
    "merge_waiting": "merge_wait_stale",
    # The base's own repair has its tries and asks, and a day on a failing base is still a person's to know of.
    "merge_waits_for_base": "merge_wait_stale",
    "waits_for_work": "waits_for_work_stale",
}
# What a person is asked at each of those stops. {pr}: the task's pull request, as _pr names it.
STALE_ASKS = {
    "merge_wait_stale": "Press Restart checks to start the checks of {pr} again, or press Merge to try the merge now.",
    "waits_for_work_stale": "Retry the task once the change it needs is on the default branch, or edit its issue to "
    "do without it.",
}
# The other waits of the Task Manager's, each with what ends it by itself. An outside system's wait (owner outside)
# ends when that system is back. tests/test_principles.py fails a wait that is in neither list.
ENDS_ITSELF = {
    "retry_waiting": "its wait before the next retry (RETRY_WAITS), the longest of which is 2 hours",
    "checks_missing_waiting": "loop.CHECKS_MISSING_SECONDS: then the checks are restarted once, and after another "
    "such wait a person is asked",
    "failure_unread": "the model that reads failures, asked again each pass; while the model gateway is down the task "
    "waits on it",
}


def over(owner: str, situation: str) -> bool:
    """Whether a task's standing says it is over: nobody has it, and nothing more is done for it."""
    return owner == "planner" and situation in OVER


# The task statuses the supervisor looks at: every one but closed, which is the only end with nothing left.
OPEN_STATUSES = tuple(status for status in (*shown.NOT_OVER, *shown.OVER) if status != "closed")
# What a workflow is, as the supervisor reads it from Temporal. unknown: Temporal could not be asked.
WORKFLOWS = ("running", "ended", "none", "unknown")
# What a pull request is on the code host. none: the task has none. unknown: the code host could not be asked.
PULLS = ("none", "open", "merged", "closed", "unknown")
# A goal's status, or "none" for a task of no goal.
GOALS = ("none", "planning", "active", "paused", "stalled", "budget_exhausted", "met", "canceled")
# The goals whose sweep moves their tasks.
SWEPT = ("active", "budget_exhausted")
WAITING_ON = ("", "budget", "review", "operator_review", "workflow_change")
# What the supervisor does itself. None: nothing, someone else has the task.
ACTIONS = (
    "recover",
    "end_at_pull_request",
    "stop_at_pull_request",
    "cancel_for_goal",
    "merge",
    "review",
    "retry",
    "wait",
    "retry_stronger",
    "fix_again",
    "raise_limit",
    "start_over",
    "end_hold",
    "restart_checks",
)
# Where the issues a blocked task waits on stand. open: each is being worked, or will be. stuck: one's task
# failed, was canceled or ended unresolved, and waits on an operator. unheld: one is in no goal, so nothing
# is working on it.
DEPENDENCIES = ("open", "stuck", "unheld")
# Whether a failure was the system's or the task's (failures.kind).
FAILURES = ("transient", "permanent")
# The goals under which a task the supervisor retries would run: a task of any other goal would only be held.
RUNNABLE = ("none", "active", "budget_exhausted")
# How a parked task's open pull request stands for a merge: pulls.py says each.
MERGEABLE = pulls.MERGEABLE
# The operator's situations whose buttons are on the task's page already, beside its status: a budget hold, a
# review hold, a review a person took, a workflow change to approve. Every other operator's situation offers
# moves (moves.ranked), so each ask has a button that does it.
ON_THE_PAGE = ("budget_hold", "budget_hold_ceiling", "review_hold", "operator_review", "workflow_change")


# The supervisor's actions a goal on `ask` is asked about first: what the action does, in words, and the
# offered action that does it. Housekeeping (recover, a wait, ending a task whose pull request ended) is done
# either way: nothing in it is a decision.
ASKED_FIRST = {
    "merge": ("merge its pull request", "merge"),
    "review": ("send it back through its review", "retry"),
    "retry": ("retry it", "retry"),
    "retry_stronger": ("retry it with a stronger model", "retry_stronger"),
    "fix_again": ("give its review one more set of fix rounds on a stronger model", "retry_stronger"),
    "start_over": ("close its pull request and start it over from the current default branch", "start_over"),
}


@dataclass(frozen=True)
class Facts:
    """Where a task stands, from the task service, Temporal, the code host and the planner."""

    status: str
    workflow: str = "none"
    pull: str = "none"
    goal: str = "none"
    waiting_on: str = ""
    cancel_requested: bool = False
    # Whether the scheduler has started a workflow for the queued task: it holds a place for it.
    admitted: bool = False
    # Whether the task's goal merges clean pull requests itself.
    auto_merge: bool = False
    # Whether the task's merge is held for an operator: its pull request changes a path that runs with the
    # control plane's own authority once merged, and no security review has passed it.
    held_for_operator: bool = False
    # A security review refused the pull request after its one fix run (failures.Read.security_refused).
    security_refused: bool = False
    # Whether no model could review the task's pull request: a task is ready then too, and nothing merges
    # unreviewed but by a person.
    unreviewed: bool = False
    # Whether this task's merge was asked for and ended waiting for the base, as merges once did: it is seen
    # through whatever its goal's auto_merge says, as the ask was.
    merge_asked: bool = False
    # Whether the kill switch stopped this coding task: only a person starts it again.
    stopped_by_switch: bool = False
    # For a parked task with an open pull request: how the pull request stands for a merge.
    mergeable: str = "unknown"
    # Whether the supervisor may still send the task back by itself: it has not used up its tries.
    drives_left: bool = True
    # Whether the task failed because the worker restarted, and how often it was retried after such a failure.
    # Those retries have a count and a cap of their own, apart from drives.
    restarted: bool = False
    restart_retries: int = 0
    # For a parked task with an open pull request: the commit it is at, and whether the supervisor has already
    # asked for the merge at that commit and been refused for something other than a check still running.
    head: str = ""
    merge_refused_at_head: bool = False
    # Whether the task has waited in its situation longer than a wait of the supervisor's may last (GOES_STALE).
    stale: bool = False
    # For a failed or unresolved task: whether what it failed on was the system's or its own. unread: no rule
    # knows the failure and the model that reads such failures could not be asked yet.
    failure: str = "permanent"
    # The outside system this task's stop is caused by, when that system is down now (outside.IDS): the task
    # waits for it. Empty when none is, or the stop is not that system's doing.
    outside: str = ""
    # For a failed task: its run needs a change that has not merged yet (failures.Read.unmerged). A new run would
    # stop the same way and a person has nothing to give, so Muxxy waits for that change.
    unmerged: bool = False
    # For such a task: the default branch has moved since the commit its run started from, so the change may be on
    # it now. Any task, goal or person may have merged it, so the move is the test, not which paths changed.
    base_moved: bool = False
    # That change, in the run's own words (the needs_work tool's), for the sentence a person reads.
    change: str = ""
    # The systems a run needs that are down now (outside.RUN_NEEDS), whatever stopped this task: nothing that
    # spends is started into one.
    needs_down: tuple[str, ...] = ()
    # Whether the system the task's stop was caused by has come back since: it is tried once more, which is
    # none of its tries, and its clocks start from the recovery.
    after_outside: bool = False
    # What only a person can give that the task's failure lacked (failures.PERMISSIONS), or empty.
    permission: str = ""
    # For a run the agent ended with its blocked tool: what stopped it and what it needed, in its words.
    blocked_what: str = ""
    blocked_needs: str = ""
    # Whether the wait before the supervisor's next try of a failed task has passed.
    retry_due: bool = False
    # Whether the task failed longer ago than the supervisor retries by itself: an old failure is a person's.
    failed_long_ago: bool = False
    # When the wait before the supervisor's next try ends, as an ISO time; empty when it is not known.
    retry_at: str = ""
    # What stopped a failed task, as its diagnosis names it (supervisor/explain.py); empty when nothing did.
    diagnosis: str = ""
    # That diagnosis's own cause and fix, as the task's card says them. A stop said.py STOPS has no sentence for,
    # such as a failure no rule writes, is said in these words (said.py `stop`).
    diagnosis_cause: str = ""
    diagnosis_fix: str = ""
    # For a failed or unresolved task: what lifts its cause (failures.Read.lift). The moves a person is offered
    # follow it (moves.ranked), so Retry comes first only when a new run can pass now.
    lift: str = failures.RUN
    # For a blocked task: where the issues it waits on stand, and which of them is in the way.
    dependency: str = "open"
    blocker: str = ""
    # For a blocked task: the outside system holding an issue it waits on (outside.py), so it waits too.
    blocked_by: str = ""
    # Whether a remedy still has tries left for this task (the task policy's remedies, counted in the ledger):
    # a run on the complex tier for a task that failed on its own, and one more set of fix rounds on it for a
    # review the fixes did not settle.
    stronger_left: bool = False
    fix_again_left: bool = False
    # Whether the task policy leaves the retry remedy on (`remedies.retry` above 0, remedies.drive Retry.enabled).
    # Off, the Task Manager makes none of a failed task's own retries, and a person has the task. A try that is none
    # of its tries still runs: after the outside system it waited on is back, or after Muxxy's own service restarted.
    retry_left: bool = True
    # Whether the spend of the next run a move would start fits what the task's goal budget has left.
    fits_budget: bool = True
    # Whether the task may still be started over on the current base by the supervisor: once per task.
    start_over_left: bool = False
    # For an unresolved task: its last review came back clean, and only a conflict with its base kept it from
    # merging (failures.clean_blocked).
    clean_review: bool = False
    # For a task with an open pull request, whatever its status: its last review passed at the pull request's head, so
    # a send-back for its review keeps that verdict and runs only its checks (run_service/workflows.py _resume, by the
    # same rule). The send-back's words say which happens (remedies/drive.py).
    review_stands: bool = False
    # For a task held at its own spend limit: whether the supervisor may raise it once, within twice the limit
    # and what its goal's budget has left.
    raise_left: bool = False
    # For a task held at its own spend limit: its next run needs more than one task may spend, so no raise
    # can lift the hold.
    over_ceiling: bool = False
    # Whether a task held for budget is held for its own spend limit, not its goal's budget: the one budget its
    # decision names (budget_request.held_for).
    own_limit: bool = False
    # For a queued, running or taken-over task that holds its pull request (scheduler/admission.py
    # has_open_pull_request): the pull request merged or closed outside Muxxy while the task held it, long enough ago
    # that a merge of Muxxy's own would show (supervisor/pulls.py ended_while_held). `pull` says which end it was.
    ended_outside: bool = False
    # For a task parked at its pull request: how many reviews it has had, how many of them passed, and how
    # many findings the last one left open (its pull_request_reviewed events).
    reviews: int = 0
    clean_reviews: int = 0
    findings_open: int = 0
    # How much the task's goal lets the supervisor do without asking: ask, standard or full (the planner's
    # store.AUTONOMY). A task of no goal is standard.
    autonomy: str = "standard"
    # For a failed task of a goal: its run stopped at its turn or time limit on the strongest tier, and the
    # planner may still split its issue (the task policy's `remedies.auto_split` tries).
    split_left: bool = False
    # For a task with a pull request: its number, so what a person is told names it.
    number: int = 0
    # For a pull request whose base requires checks that have no run on its head (mergeable checks_missing):
    # which they are, whether GitHub's status page says GitHub Actions is down, whether they have been missing
    # longer than the supervisor waits for them to start (loop.CHECKS_MISSING_SECONDS), and whether the
    # supervisor already restarted them at this head (remedies/restart_checks.py). actions_down is read for a pull
    # request with a check that stopped too (mergeable checks_stopped).
    missing_checks: tuple[str, ...] = ()
    actions_down: bool = False
    missing_long: bool = False
    checks_restarted: bool = False
    # For a failed or review_unresolved task: the cause its record names that the table knows (failures.of; for a
    # review loop, failures.review_stop), read once, which every rule for it decides from. Empty for a record whose
    # cause the table lacks, which is decided as every record was before causes were recorded. A review loop that
    # stopped on a cause outside failures.FINDINGS left no review's findings standing.
    cause: str = ""
    # The data a sentence about that stop names: for a review loop that ended on a pull request check that stopped,
    # where no failure was the work's (failures.CHECK_CAUSES), the checks' data as the run recorded it
    # (loop.CHECK_FACTS), which said.py words. For any other task whose pull request has a check that stopped
    # (mergeable checks_stopped): the data the Task Manager read of those checks: their names, how the first stopped
    # and the code host's words for it.
    cause_facts: tuple[tuple[str, Any], ...] = ()
    # For a task that waits for its repo's time limit (cause check_limit_low): the open issue that raises the
    # limit, as a person names it (planner/check_limits.py); empty while none is open. And the default branch's
    # workflow commits its pull request does not stand on (run_service/checks_again.py workflows_behind) while its
    # checks have not run with them yet (loop._ran_with); empty otherwise. Those commits are the ledger's finding for
    # the send-back, so it is made once for them (loop._limit_facts).
    limit_issue: str = ""
    workflows_behind: str = ""


# How long after a failure on the system's side the supervisor retries the task: by how often it has already
# sent the task back. An outage that outlasts the first wait is met by a longer one.
RETRY_WAITS = (timedelta(minutes=5), timedelta(minutes=30), timedelta(hours=2))
# How long after a failure the supervisor still retries it by itself. An older failure is an operator's: the
# supervisor does not start work again that failed days ago and that no one has asked for since.
RETRY_WINDOW = timedelta(hours=24)
# How long a retry the Task Manager says it is taking may go untaken before the Retry button comes back: the window
# of every step it says it is taking (moves.CLAIMED_FOR).
STARTS_WITHIN = moves.CLAIMED_FOR
RETRYING = "The Task Manager is retrying this task."
NOT_RETRIED = "The Task Manager did not retry this task within 2 minutes, so it is up to you now."


def after_restart(task: dict) -> bool:
    """Whether the task failed because Muxxy's own worker restarted under it, which a deploy does. A retry after
    that is none of the task's tries, so it has a count and a cap of its own (retries)."""
    return task.get("status") == "failed" and failures.of(task).restart


def retries(task: dict) -> tuple[int, int]:
    """How often the Task Manager has retried the task by itself, and the most times it may. After the worker's own
    restart (after_restart) that is its restart retries, up to MAX_RESTART_RETRIES; otherwise its drives, up to
    MAX_DRIVES. The one rule for which count a retry is held to: the tries decide has left (Facts.drives_left), the
    wait before the next retry and the try and of in its ledger row all read it, so none of them shows a count the
    others do not use."""
    from meta_harness.tasks.store import MAX_DRIVES, MAX_RESTART_RETRIES

    if after_restart(task):
        return int(task.get("restart_retries") or 0), MAX_RESTART_RETRIES
    return int(task.get("drives") or 0), MAX_DRIVES


def stronger_for(failure: str, cause: str) -> bool:
    """Whether a stronger model may serve a failed task: its failure is the work's (failure, failures.kind), and its
    cause is one a stronger model may get past (failures.stronger_serves). A failure of a system outside the task gets a
    plain retry, which goes on from the work its last run kept. A cause only a person lifts, such as a spend limit,
    stops a stronger model the same way. The one rule for the Task Manager's stronger model (_failed) and for a
    person's Run again on a set-aside task (planner/aside_api.py)."""
    return failure == failures.PERMANENT and failures.stronger_serves(cause)


def retry_wait(tried: int) -> timedelta:
    """How long after its failure the Task Manager retries a task it has already retried `tried` times (retries)."""
    return RETRY_WAITS[min(tried, len(RETRY_WAITS) - 1)]


def retry_coming(
    task: dict,
    now: datetime,
    *,
    enabled: bool,
    failure: str,
    goal: str = "none",
    autonomy: str = "standard",
    drives_left: bool | None = None,
) -> dict[str, Any]:
    """Whether the Task Manager is about to retry the failed task, as `decide` says: the task has tries left, its
    wait has passed (retry_due) and it failed on the system's side within RETRY_WINDOW. enabled: whether the task
    policy leaves the `Retry` remedy on (Facts.retry_left). failure: failures.kind of its reason. Returns `coming`,
    `says` (the line to show), `until` (when the claim stops: STARTS_WITHIN after the retry came due) and `reason`,
    the sentence for a retry that did not happen within STARTS_WITHIN (moves.claim_holds): the task's served moves
    then offer Retry (moves.claim_passed). Before the wait has passed, and for any other task, nothing is coming and
    the page shows its buttons as it did.
    """
    none: dict[str, Any] = {"coming": False, "says": "", "until": None, "reason": ""}
    changed = task.get("status_changed_at")
    if task.get("status") != "failed":
        return none
    since = now - datetime.fromisoformat(str(changed)) if changed else timedelta.max
    tried, most = retries(task)
    if drives_left is None:
        drives_left = tried < most
    wait = retry_wait(tried)
    facts = Facts(
        status="failed",
        goal=goal,
        autonomy=autonomy,
        failure=failure,
        unmerged=failures.of(task).unmerged,
        drives_left=drives_left,
        restarted=after_restart(task),
        restart_retries=int(task.get("restart_retries") or 0),
        retry_due=since >= wait,
        failed_long_ago=since > RETRY_WINDOW,
        retry_left=enabled,
    )
    decision = decide(facts)
    if decision.action != "retry" or decision.owner != "supervisor" or not changed:
        return none
    due = datetime.fromisoformat(str(changed)) + wait
    if not moves.claim_holds(due, now):
        return {**none, "reason": NOT_RETRIED}
    return {"coming": True, "says": RETRYING, "until": (due + STARTS_WITHIN).isoformat(), "reason": ""}


@dataclass(frozen=True)
class Decision:
    owner: str
    # The rule that decided: stable, for the record and for tests.
    situation: str
    reason: str
    # For an operator: what to do. Empty for every other owner.
    ask: str = ""
    # For the supervisor: what it does. Empty otherwise.
    action: str = ""
    # For an operator: the moves offered, best first (moves.MOVES). Empty where the page holds the control.
    moves: tuple[str, ...] = ()
    # For a task parked at its pull request: what its reviews came to (moves.account).
    saw: str = ""
    # For the owner `outside`: the id of the system the task waits on (outside.IDS). Empty otherwise.
    system: str = ""
    # The sentence a person reads for this decision (said.py KINDS), and the facts it names: a pull request's
    # number, an issue's key, a goal's status. Stable, so the words can change without a rule changing.
    kind: str = ""
    facts: dict[str, Any] = field(default_factory=dict, hash=False)
    # For the supervisor: what its action is for, kept as the ledger row's finding when the remedy names none, so a
    # rule can tell the action was taken for it already. Empty for none.
    finding: str = ""


def _pr(facts: Facts) -> str:
    """The task's pull request by its number, as a person is told of it."""
    return f"pull request #{facts.number}" if facts.number else "its pull request"


def _at(facts: Facts) -> dict[str, Any]:
    """When the Task Manager next acts on a waiting task, as a sentence names it (a clock time in UTC, which the
    console shows in the reader's own) and as the ISO time `said` serves as `until`."""
    if not facts.retry_at:
        return {}
    when = datetime.fromisoformat(facts.retry_at).astimezone(UTC)
    return {"at": f"{when:%H:%M} UTC", "until": when.isoformat()}


def _named(facts: Facts) -> dict[str, Any]:
    """What a person's sentence names of the task: its pull request's number, when it has one."""
    return {"number": facts.number} if facts.number else {}


def _conflict(conflicted: bool) -> dict[str, Any]:
    """What a decision about a review that passed keeps of a conflict with the base, so the task's card speaks of a
    conflict only when there is one (standing.review_conflicts, explain.diagnose)."""
    return {"conflict": True} if conflicted else {}


def _pr_first(facts: Facts) -> str:
    """_pr at the start of a sentence."""
    named = _pr(facts)
    return named[0].upper() + named[1:]


def decide(facts: Facts) -> Decision:
    """Who has the task, what the supervisor does when it is the supervisor, and what an operator is offered
    when it is an operator's."""
    # Before the outage check, so a move Muxxy takes at YOLO waits out a system a run needs, as its own steps do.
    decision = _first_move(_went_stale(_decide(facts), facts), facts)
    waits = _waits_on(decision, facts)
    if waits:
        # A stop a down system caused waits for that system, at every level of autonomy: no person is asked, the
        # task is not set aside, no move is offered and nothing is retried into the outage.
        return waiting_on(waits, saw=moves.account(facts))
    # A running task held for its budget or a person keeps its sandbox, its slot and its repo-area lock while it
    # waits, so it still asks: ending it frees them for other goals' tasks.
    paused = facts.goal == "paused" and not facts.waiting_on
    if decision.owner == "operator" and paused and decision.situation != "goal_not_active":
        # A paused goal's task that Muxxy would move itself once the goal runs asks nothing but the goal's
        # Resume (VL-15209): its own decision was never the person's, only the pause was. Read through all of
        # decide, so a YOLO set-aside counts as Muxxy's and an Ask goal's asked-first step as the person's.
        if decide(replace(facts, goal="active")).owner != "operator":
            return paused_waits(facts)
    asked_already = facts.merge_asked and decision.action == "merge"
    asks = facts.autonomy == "ask" and not asked_already
    if asks and decision.owner == "supervisor" and decision.action in ASKED_FIRST:
        # The goal asks before each of the supervisor's own actions: the action it would take is offered to
        # the operator as the first button, with the others that apply.
        does, first = ASKED_FIRST[decision.action]
        if first == "merge" and facts.mergeable == "conflict":
            first = "resolve_and_merge"
        offered = (first, *(m for m in moves.ranked(decision.situation, facts) if m != first), "cancel")
        ask = f"I would {does}. Its goal asks before I act, so the first button does it."
        return replace(
            decision,
            owner="operator",
            action="",
            ask=ask,
            kind="asked_first",
            facts={"does": does, **_named(facts)},
            moves=tuple(dict.fromkeys(offered)),
            saw=moves.account(facts),
        )
    offered = moves.ranked(decision.situation, facts) if decision.owner == "operator" else ()
    if (
        decision.owner == "operator"
        and decision.situation in SETS_ASIDE
        and facts.autonomy in ASKS_NOBODY
        and facts.goal == "active"
    ):
        decision = replace(
            decision,
            owner="planner",
            situation=SET_ASIDE,
            ask="",
            kind=SET_ASIDE,
            facts=_stopped(decision, facts),
        )
    return replace(decision, moves=offered, saw=moves.account(facts))


def _stopped(decision: Decision, facts: Facts) -> dict[str, Any]:
    """A stop's facts with the situation it stopped in, which its stop is logged with (stops.py), and the findings
    a review left open, which its sentence counts (said.py). A review loop that stopped on a cause that is no
    review's findings (failures.findings_left) records none open, so its sentence says no review left findings."""
    if facts.status == "review_unresolved" and not failures.findings_left(facts.cause):
        found = {"findings_open": 0}
    else:
        found = {"findings_open": facts.findings_open} if facts.findings_open > 0 else {}
    return {**decision.facts, "cause": decision.situation, **found}


def paused_waits(facts: Facts) -> Decision:
    """The decision for a task Muxxy moves itself once its paused goal resumes: nothing is asked of it, and
    Needs you shows only the goal's Resume (goal_not_active stays off it)."""
    return Decision(
        "operator",
        "goal_not_active",
        "its goal is paused, and Muxxy goes on with it when the goal resumes",
        ask="Resume the goal to let Muxxy go on.",
        # Written out, not PAUSED_WAITS: tests/test_principles.py finds each kind a rule records by its literal.
        kind="paused_goal_waits",
        facts={"goal": facts.goal},
        moves=moves.ranked("goal_not_active", facts),
        saw=moves.account(facts),
    )


# The Task Manager's action that makes each move Muxxy takes at YOLO for a task parked at its pull request, as the
# move's button does: the review loop brings the default branch in and resolves a conflict before it reviews.
PARKED_MOVES = {"retry": "review", "retry_stronger": "fix_again", "resolve_and_merge": "review"}


def _first_move(decision: Decision, facts: Facts) -> Decision:
    """At YOLO, a stop Muxxy would set aside takes the first move its buttons offer that Muxxy may take itself
    (moves.taken_at_yolo), as a person pressing that button would. Only a stop with no such move left is set aside.
    A paused goal's task takes its move once the goal resumes: the next pass decides it again."""
    yolo = facts.autonomy == "yolo" and facts.goal == "active"
    if not yolo or decision.owner != "operator" or decision.situation not in SETS_ASIDE:
        return decision
    move = moves.taken_at_yolo(decision.situation, facts)
    if not move:
        return decision
    # A failed task runs again, and one with a pull request goes back through its review loop (tasks.store.drive).
    action = "retry" if facts.status == "failed" else PARKED_MOVES[move]
    return replace(
        decision,
        owner="supervisor",
        action=action,
        ask="",
        kind="yolo_first_move",
        facts={**_stopped(decision, facts), "does": ASKED_FIRST[action][0]},
    )


def _went_stale(decision: Decision, facts: Facts) -> Decision:
    """A wait no outside system ends (GOES_STALE) that has lasted loop.WAIT_LONGEST asks a person: the one rule
    for every such wait."""
    waits = decision.owner == "supervisor" and decision.action == "wait"
    return _stale(decision, facts) if facts.stale and waits and decision.situation in GOES_STALE else decision


def _stale(wait: Decision, facts: Facts, why: str = "that has not changed in a day") -> Decision:
    """The stop a wait in GOES_STALE becomes once nothing the Task Manager does can end it: a person is asked,
    with the wait's own facts, so the stop names what it waited for."""
    situation = GOES_STALE[wait.situation]
    return Decision(
        "operator",
        situation,
        f"{wait.reason}, and {why}",
        ask=STALE_ASKS[situation].format(pr=_pr(facts)),
        kind=situation,
        facts=wait.facts,
    )


def waiting_on(system: str, saw: str = "") -> Decision:
    """The decision for a task that waits on this outside system: nothing is done, and the reason is the one
    sentence a person reads about it (outside.says)."""
    return Decision(
        "outside",
        WAITS_ON_OUTSIDE,
        outside.says(system),
        action="wait",
        saw=saw,
        system=system,
        kind=WAITS_ON_OUTSIDE,
        facts={"system": system},
    )


def _waits_on(decision: Decision, facts: Facts) -> str:
    """The outside system the task waits on, given what the rules decided without looking at outages; empty when
    it waits on none. The system that caused its stop comes first. Otherwise a system a run needs holds any step
    that would spend, and a queued task's start."""
    if decision.owner == "outside":
        return ""
    if decision.owner in ("workflow", "planner") or decision.situation in NOT_OUTSIDE:
        return ""
    if facts.outside:
        return facts.outside
    if not facts.needs_down:
        return ""
    if decision.action in HOST_ONLY and not (decision.action == "merge" and facts.mergeable != "clean"):
        # Asking the code host for a merge it would take, or to start checks again, runs no model.
        return next((s for s in facts.needs_down if s in ("temporal", "database") or s.startswith("github_")), "")
    if decision.action in SPENDS or decision.owner == "scheduler":
        return facts.needs_down[0]
    return ""


def _permission(facts: Facts) -> Decision:
    """A task that lacks what only a person can give: asked of them at every level, with the fix as a move."""
    situation, reason, ask, _ = PERMISSIONS[facts.permission]
    named = {"what": facts.blocked_what, "needs": facts.blocked_needs} if facts.permission == "sandbox" else {}
    return Decision("operator", situation, reason, ask=ask, kind=situation, facts=named)


def _decide(facts: Facts) -> Decision:
    status = facts.status
    if status in shown.LIVE:
        return _running(facts)
    if status == "queued":
        return _queued(facts)
    if status == "blocked":
        return _blocked(facts)
    if status in ("ready", "review_unresolved"):
        return _parked(facts)
    if status == "failed":
        return _failed(facts)
    if status == "canceled":
        if facts.pull == "open" and facts.goal == "canceled":
            # Whoever canceled the goal chose to stop its work. Its pull requests stay open on the code host,
            # and none of them is something the operator is asked to act on.
            return Decision(
                "planner",
                "canceled",
                "the task and its goal were canceled, and its pull request stays open on the code host",
                kind="canceled_pull_open",
                facts=_named(facts),
            )
        if (
            facts.stopped_by_switch
            and facts.goal not in ("canceled", "met")
            and facts.pull in ("none", "open", "unknown")
        ):
            return Decision(
                "operator",
                "stopped_by_switch",
                "the kill switch stopped it",
                ask="Retry it to continue.",
                kind="stopped_by_switch",
            )
        if facts.pull == "open":
            return Decision(
                "operator",
                "canceled_with_pull_request",
                "the task was canceled and its pull request is still open",
                ask=f"{_pr_first(facts)} is still open. Merge it or close it on GitHub: Muxxy does neither for a canceled "
                "task.",
                kind="canceled_with_pull_request",
                facts=_named(facts),
            )
        return Decision("planner", "canceled", "the task was canceled: nothing is left to do for it", kind="canceled")
    raise ValueError(f"no rule for a {status} task")


def _failed(facts: Facts) -> Decision:
    """A task whose workflow ended failed. What only a person gives, a change its run needs and an outside system that
    is back decide first. Then a cause its record names that the table knows decides, before any branch that reads only
    whether the failure was the system's or the work's, as a stopped review loop's does (_parked): a model is sent only
    a failure that is the work's (failures.stronger_serves). A wait for the repo's time limit for a check is the
    planner's (_limit_low). A wait for an outside system is the transient branch: the task waits while that system is
    down (decide, _waits_on) and runs again once it is back. Any other cause that is not the work's gets the one ask at
    once (_failed_ask): a cause only a person lifts, what only a person gives, a full disk, a conflict to resolve. The
    work's own causes, and a record whose cause the table lacks, take the branches below as before: a stronger model
    once, then the planner's split for a task too large for one run, then a person."""
    if facts.goal in ("canceled", "met"):
        ended = "was canceled" if facts.goal == "canceled" else "was completed"
        return Decision(
            "planner",
            "failed_goal_ended",
            f"the task failed, and its goal {ended}: nothing is left to do",
            kind="failed_goal_ended",
            facts={"ended": ended},
        )
    if facts.permission in PERMISSIONS:
        return _permission(facts)
    if facts.unmerged:
        return _waits_for_work(facts)
    if facts.after_outside and facts.goal in RUNNABLE:
        # What stopped it was down and is back: one more try, which is none of the task's own.
        return Decision(
            "supervisor",
            "retry_after_outside",
            "the system this task waited on is back, so the Task Manager runs it again",
            action="retry",
            kind="retry_after_outside",
        )
    if facts.failure == "unread":
        return Decision(
            "supervisor",
            "failure_unread",
            "Muxxy could not yet read why the task failed, and a model reads it at the Task Manager's next check",
            action="wait",
            kind="failure_unread",
        )
    if facts.cause == failures.CHECK_LIMIT_LOW:
        return _limit_low(facts)
    # Whether a stronger model may serve the cause: only a failure that is the work's. A wait's is decided below.
    serves = failures.stronger_serves(facts.cause)
    if not serves and failures.CAUSES[facts.cause].lift != failures.WAIT:
        return _failed_ask(facts)
    if facts.failure == "transient" and facts.goal in RUNNABLE:
        if facts.failed_long_ago:
            return Decision(
                "operator",
                "failed_long_ago",
                "the task failed because of a problem outside it, too long ago for the Task Manager to retry it without asking",
                ask="Retry it if you still want the work, or close its issue.",
                kind="failed_long_ago",
            )
        if not facts.drives_left and facts.restarted:
            return Decision(
                "operator",
                "failed_restarts_used",
                f"the task failed again because the Muxxy service running it restarted, after the Task Manager retried it "
                f"{facts.restart_retries} times for that",
                ask="Retry it once that service stays up, or cancel it if you no longer want the work.",
                kind="failed_restarts_used",
                facts={"retries": facts.restart_retries},
            )
        if not facts.drives_left:
            return Decision(
                "operator",
                "failed_retries_used",
                "the task failed again because of a problem outside it, after the Task Manager retried it as often as it may",
                ask="Retry it, or cancel it if you no longer want the work.",
                kind="failed_retries_used",
            )
        if not facts.retry_left and not facts.restarted:
            # The task policy turns the task's own retries off. One after Muxxy's own restart is none of its tries.
            return Decision(
                "operator",
                "failed_retry_off",
                "the task failed because of a problem outside it, and the task policy turns off the Task Manager's "
                "retries",
                ask="Retry it, or cancel it if you no longer want the work.",
                kind="failed_retry_off",
            )
        if not facts.retry_due:
            return Decision(
                "supervisor",
                "retry_waiting",
                "the task failed because of a problem outside it, and the Task Manager retries it once its wait is over",
                action="wait",
                kind="retry_waiting",
                facts=_at(facts),
            )
        return Decision(
            "supervisor",
            "retry_due",
            "the task failed because of a problem outside it",
            action="retry",
            kind="retry_due",
        )
    if facts.failure == "permanent" and facts.goal in SWEPT and facts.split_left and not facts.stronger_left:
        return Decision(
            "planner",
            "failed_too_large",
            "its run failed on the strongest model. The Goal Planner splits its issue into smaller ones, which run "
            "in its place",
            kind="failed_too_large",
        )
    stronger = facts.stronger_left and stronger_for(facts.failure, facts.cause)
    if facts.goal in RUNNABLE and stronger and not facts.failed_long_ago:
        return Decision(
            "supervisor",
            "failed_try_stronger",
            "the task failed on its own work, and a stronger model has not tried it yet",
            action="retry_stronger",
            kind="failed_try_stronger",
        )
    if facts.failure == "permanent":
        return _failed_ask(facts)
    return _ask_after_stop(
        facts,
        "failed",
        f"the task failed because of a problem outside it, and its goal is {facts.goal}, so a retry would not start",
        kind="failed_goal_held",
        ask="Resume the goal, then retry the task.",
    )


def _failed_ask(facts: Facts) -> Decision:
    """The one ask for a failed task once Muxxy has no step of its own left for it, worded and ranked by its cause
    (_ask_after_stop): the move that lifts the cause comes first (moves.after_stop). At YOLO Muxxy presses that move
    only while it is one of its own with a try left (moves.holds, _first_move), so it presses none for a person's step,
    and at Assertive the task is set aside."""
    return _ask_after_stop(
        facts,
        "failed",
        "the task failed on its own work, and Muxxy has taken every step it takes by itself",
        kind="failed",
    )


# What a person is asked of a task that stopped on a cause Muxxy takes no further step for by itself.
STOP_ASK = "Retry it, or cancel it if you no longer want the work."


def _ask_after_stop(
    facts: Facts, situation: str, reason: str, *, kind: str, ask: str = STOP_ASK, named: dict[str, Any] | None = None
) -> Decision:
    """A person asked about a task that stopped on a cause Muxxy takes no further step for by itself: its sentence is
    the cause's own, with the step that lets it go on (`_stop`, said.py `stop`), as the task's card says them, and
    its moves are ranked by what lifts the cause, the most likely first (moves.ranked, moves.after_stop). The one ask
    of a failed task (`_failed`) and of a review loop that stopped on a cause that is no review's findings
    (`_stopped_review`). named: what else its sentence names, such as the pull request."""
    return Decision(
        "operator",
        situation,
        reason,
        ask=ask,
        kind=kind,
        facts={"goal": facts.goal, **_stop(facts), **(named or {})},
    )


def _stopped_review(facts: Facts) -> Decision:
    """A review_unresolved task whose review loop stopped on a cause that left no review's findings standing, once
    Muxxy has no step of its own left for it (_parked): only a person lifts the cause, a problem outside the task
    stopped it and the Task Manager sends it back no more, or nothing else it does fits the cause. A person is asked
    with the cause's own sentence, and offered first the move that lifts it, Retry when a new review can pass
    (_ask_after_stop): never more fix rounds, which are for a review's findings. At YOLO Muxxy presses that Retry
    itself while the task has tries and its cause no longer holds (_first_move), and at Assertive it is set aside. A
    review that passed at its pull request's current commit is asked for its merge instead (_parked)."""
    if facts.cause in failures.PERSON_LIFTS:
        reason = "its review loop stopped on a cause only a person lifts, so the Task Manager starts no run for it"
    elif facts.failure == "transient":
        reason = (
            "its review loop stopped on a problem outside the task, and the Task Manager does not send it back by "
            "itself"
        )
    else:
        reason = "its review loop stopped before a review passed, and Muxxy has taken every step it takes by itself"
    return _ask_after_stop(facts, REVIEW_ENDED, reason, kind="review_ended_by_cause", named=_named(facts))


def _still_fail(facts: Facts) -> Decision:
    """A review_unresolved task whose checks still fail after a fix round asked only for them changed nothing
    (failures.CHECKS_STILL_FAIL), once a stronger model has tried or may not (_parked). No review found anything. A
    person is asked with the cause's own sentence, as the task's card says it (_ask_after_stop), and where the fix
    run's answer is: a fix run that finds nothing to change has usually found that the check fails for a reason
    outside the change, and its answer says why. The moves offer a stronger model while one has not tried, then the
    pull request, Retry, which as a person's gives the failed checks a fresh re-run (checks_again.earlier), and Merge
    as it is (moves.ranked). Nothing starts the task over (failures.KEEPS_WORK): the work may be right. At Assertive
    and YOLO it is set aside once the stronger model has tried. Muxxy presses no Retry of its own then
    (moves.holds): its send-back runs no check again, so it would spend a fix run to stop the same way."""
    from meta_harness import said

    reason = (
        "its checks still fail after a fix round that changed nothing, and Muxxy has taken every step it takes by "
        "itself"
    )
    ask = f"{said.KINDS[failures.CHECKS_STILL_FAIL].more} {said.RETRY_OR_MERGE}"
    return _ask_after_stop(
        facts, failures.CHECKS_STILL_FAIL, reason, kind="checks_still_fail_ask", ask=ask, named=_named(facts)
    )


def _why_stopped(facts: Facts) -> dict[str, str]:
    """What stopped a review loop after its review passed, for the ask for its merge (said.py why_stopped): the
    stop's facts (_stop) under names of their own. A set-aside of that ask then says the passed review's sentence,
    not the stop's step, such as a higher limit or a split, which would drop work that passed."""
    return {f"why_{key}": text for key, text in _stop(facts).items()}


def _waits_for_work(facts: Facts) -> Decision:
    """A failed task whose run needs a change that is not on the default branch yet. Whoever merges that change,
    the default branch moves: once it has moved past the commit the run started from, the Task Manager runs the
    task again from the new base, as one of its tries. Until then it waits, and that wait goes stale (_went_stale).
    With no tries left, or with the task policy's retry remedy off, the wait has nothing to end it, so a person is
    asked at once."""
    named = {"change": facts.change} if facts.change else {}
    if facts.base_moved and facts.drives_left and facts.retry_left and facts.goal in RUNNABLE:
        return Decision(
            "supervisor",
            "waits_for_work_rerun",
            "the default branch moved, so the change its run needs may be there now",
            action="retry",
            kind="waits_for_work_rerun",
            facts=named,
        )
    wait = Decision(
        "supervisor",
        "waits_for_work",
        "its run needs another change merged first, so the Task Manager waits for it",
        action="wait",
        kind="waits_for_work",
        facts=named,
    )
    if not facts.drives_left:
        return _stale(wait, facts, "it has no tries left")
    if not facts.retry_left:
        return _stale(wait, facts, "the task policy turns off the Task Manager's retries")
    return wait


def _stop(facts: Facts) -> dict[str, str]:
    """What stopped a failed task, for its sentence (said.py `stop`): its diagnosis's kind, and the diagnosis's own
    cause and fix, which say a stop that said.py STOPS has no sentence for. Empty when nothing diagnosed it."""
    if not facts.diagnosis:
        return {}
    words = {"stop_cause": facts.diagnosis_cause, "stop_fix": facts.diagnosis_fix}
    return {"stop": facts.diagnosis, **{key: text for key, text in words.items() if text}}


def _running(facts: Facts) -> Decision:
    gone = facts.workflow in ("ended", "none")
    if gone:
        why = (
            "its run ended without recording how the task ended"
            if facts.workflow == "ended"
            else "the task is marked running and nothing is running it"
        )
        return Decision(
            "supervisor",
            "no_workflow",
            why,
            action="recover",
            kind="no_workflow_ended" if facts.workflow == "ended" else "no_workflow_none",
        )
    if facts.workflow == "unknown":
        # Temporal could not be asked: the task is not known to be moving, and nobody can move it until it
        # answers. It is Muxxy's own system, so nobody is asked.
        return waiting_on("temporal")
    if facts.cancel_requested:
        return Decision("workflow", "stopping", "it was asked to cancel, and its run is stopping", kind="stopping")
    if _ended_outside(facts):
        # A person merged or closed its pull request on the code host while the task held it. Nothing its run does
        # now counts, in any goal and in any wait: a paused goal, a budget hold, a review hold. The Task Manager
        # stops the run, and the run ends the task as merged or as closed (remedies/stop_at_pull_request.py).
        return Decision(
            "supervisor",
            "pull_request_ended",
            f"its pull request {facts.pull} outside Muxxy, so the Task Manager stops its run and ends the task",
            action="stop_at_pull_request",
            kind="pull_request_ended_running",
            facts={"state": facts.pull, **_named(facts)},
        )
    if facts.goal == "canceled":
        # A canceled goal's work stops, whatever its task was doing: mid-run, or waiting on a budget nobody
        # will raise now. Its pull request, if it has one, stays open on the code host.
        return Decision(
            "supervisor",
            "goal_ended",
            "its goal was canceled, so its run is stopped",
            action="cancel_for_goal",
            kind="goal_ended_running",
        )
    if facts.waiting_on == "budget" and facts.raise_left:
        return Decision(
            "supervisor",
            "budget_hold_raise",
            "the task reached its spend limit. The Task Manager can raise it enough for the next run, to at most twice "
            "the limit and within its goal's budget",
            action="raise_limit",
            kind="budget_hold_raise",
        )
    if facts.waiting_on == "budget" and facts.over_ceiling and facts.goal in SWEPT and facts.autonomy != "ask":
        # The ceiling is a hard cap, so nothing lifts this hold. Waiting out its day only holds a running
        # place and every task behind this one.
        return Decision(
            "supervisor",
            "budget_hold_ceiling",
            "its next run needs more than any one task may spend, so raising its limit cannot help",
            action="end_hold",
            kind="budget_hold_ceiling_ended",
        )
    if facts.waiting_on == "budget" and facts.own_limit and facts.goal in SWEPT and facts.autonomy in ASKS_NOBODY:
        # Its own limit, which the Task Manager may not raise further. Waiting a day for a person only holds
        # a running place: it ends where it stands, and its next step is taken from there.
        return Decision(
            "supervisor",
            "budget_hold_ended",
            "it reached its spend limit, and the Task Manager may not raise it further",
            action="end_hold",
            kind="budget_hold_ended",
        )
    if facts.waiting_on == "budget" and facts.over_ceiling:
        return Decision(
            "operator",
            "budget_hold_ceiling",
            "the task is paused at its spend limit. Its next run needs more than any one task may spend, so its limit "
            "cannot be raised",
            ask="End the task: its pull request stays open, and you can retry the task or start it over. Or first "
            "raise the most one task may spend, in the task policy.",
            kind="budget_hold_ceiling",
        )
    if facts.waiting_on == "budget" and facts.own_limit:
        # Only the one budget that lifts the hold is named (budget_request.held_for).
        return Decision(
            "operator",
            "budget_hold",
            "the task is paused at its spend limit",
            ask="Raise its spend limit to carry on, or end the task.",
            kind="budget_hold",
        )
    if facts.waiting_on == "budget":
        # A parallel hold is a goal's hold too: there a raise of the task's limit makes each run's share bigger and
        # asks more of the goal.
        return Decision(
            "operator",
            "budget_hold",
            "the task is paused: its goal has too little budget left for the next run",
            ask="Raise the goal's budget to carry on, or end the task.",
            kind="budget_hold_goal",
        )
    if facts.waiting_on == "review":
        return Decision(
            "operator",
            "review_hold",
            "its review asks for changes, and the fix run waits so you can read the findings first",
            ask="Dismiss findings that are wrong, or let the fix run start now.",
            kind="review_hold",
        )
    if facts.waiting_on == "operator_review":
        return Decision(
            "operator",
            "operator_review",
            "a person took over this review round, and the task waits for their verdict",
            ask="Submit the review's verdict, or give the review back to the agent.",
            kind="operator_review",
        )
    if facts.waiting_on == "workflow_change":
        return Decision(
            "operator",
            "workflow_change",
            "it changed a workflow file, which GitHub runs with the repository's secrets as soon as it is pushed. "
            "Nothing is pushed until you approve the change",
            ask="Approve and push the change on the task's page if it is right, or cancel the task.",
            kind="workflow_change",
        )
    return Decision("workflow", "working", "the task is running", kind="working")


def _ended_outside(facts: Facts) -> bool:
    """Whether the task's pull request merged or closed outside Muxxy while the task held it."""
    return facts.ended_outside and facts.pull in ("merged", "closed")


def _queued(facts: Facts) -> Decision:
    if _ended_outside(facts) and not facts.admitted:
        # Sent back to its pull request, which a person merged or closed since, in any goal: nothing would start it
        # in a paused one, and it would hold its paths meanwhile. One the scheduler started is its run's to end.
        return Decision(
            "supervisor",
            "pull_request_ended",
            f"its pull request {facts.pull} outside Muxxy, so the Task Manager ends the task",
            action="end_at_pull_request",
            kind="pull_request_ended",
            facts={"state": facts.pull, **_named(facts)},
        )
    if facts.goal in ("canceled", "met"):
        ended = "was canceled" if facts.goal == "canceled" else "was completed"
        return Decision(
            "supervisor",
            "goal_ended",
            f"its goal {ended}, so it will never start",
            action="cancel_for_goal",
            kind="goal_ended_not_started",
            facts={"ended": ended},
        )
    if facts.admitted and facts.workflow in ("ended", "none"):
        why = (
            "the scheduler started it, and its run ended before the task was marked running"
            if facts.workflow == "ended"
            else "the scheduler started it, and nothing is running it"
        )
        return Decision("supervisor", "no_workflow", why, action="recover", kind="no_workflow_admitted")
    if facts.admitted and facts.workflow == "unknown":
        return waiting_on("temporal")
    if facts.admitted:
        return Decision("workflow", "starting", "the scheduler started it, and it is about to run", kind="starting")
    if facts.goal in ("paused", "stalled", "planning"):
        return Decision(
            "operator",
            "goal_not_active",
            f"its goal is {facts.goal}, so it does not start",
            ask="Resume the goal to let it start, or cancel the goal to end its tasks."
            if facts.goal != "planning"
            else "Approve the goal's plan to let it start.",
            kind="goal_planning" if facts.goal == "planning" else "goal_not_active",
            facts={"goal": facts.goal},
        )
    return Decision("scheduler", "queued", "it is queued: the scheduler starts it, or says why it waits", kind="queued")


def _blocked(facts: Facts) -> Decision:
    if facts.goal in ("canceled", "met"):
        ended = "was canceled" if facts.goal == "canceled" else "was completed"
        return Decision(
            "supervisor",
            "goal_ended",
            f"its goal {ended}, so it will never start",
            action="cancel_for_goal",
            kind="goal_ended_not_started",
            facts={"ended": ended},
        )
    if facts.goal in SWEPT and facts.dependency == "stuck":
        return Decision(
            "operator",
            "blocked_on_stuck",
            f"it waits on {facts.blocker or 'an issue'}, whose task has stopped",
            ask=f"Retry or fix the task of {facts.blocker or 'that issue'} from the goal's page: this one is queued "
            "once that issue closes.",
            kind="blocked_on_stuck",
            facts={"key": facts.blocker},
        )
    holder = outside.BY_ID.get(facts.blocked_by)
    # An issue an outage holds holds this task too: it waits with it, and nobody is asked.
    if facts.goal in SWEPT and holder is not None:
        return Decision(
            "outside",
            "blocked_on_outside",
            f"it waits on {facts.blocker or 'an issue'}, whose task waits on {holder.name}",
            action="wait",
            system=holder.id,
            kind="blocked_on_outside",
            facts={"key": facts.blocker or "an issue", "system_name": holder.name},
        )
    if facts.goal in SWEPT and facts.dependency == "unheld":
        return Decision(
            "operator",
            "blocked_on_unheld",
            f"it waits on {facts.blocker or 'an issue'}, which is in no goal, so nothing is working on it",
            ask="Add that issue to a goal, or close it if it is done: this one is queued once it closes.",
            kind="blocked_on_unheld",
            facts={"key": facts.blocker},
        )
    if facts.goal in SWEPT:
        return Decision(
            "planner",
            "blocked",
            "it waits on other issues, and the Goal Planner queues it once they close",
            kind="blocked",
        )
    if facts.goal == "none":
        return Decision(
            "operator",
            "blocked_no_goal",
            "it waits on other issues and has no goal, so nothing will queue it when they close",
            ask="Cancel it. Make it again without the dependency once the other issues are done.",
            kind="blocked_no_goal",
        )
    return Decision(
        "operator",
        "goal_not_active",
        f"it waits on other issues, and its goal is {facts.goal}, so nothing will queue it when they close",
        ask="Resume the goal, or cancel it to end its tasks."
        if facts.goal != "planning"
        else "Approve the goal's plan.",
        kind="goal_planning" if facts.goal == "planning" else "goal_not_active",
        facts={"goal": facts.goal},
    )


def _parked(facts: Facts) -> Decision:
    """A task whose workflow ended with its pull request open: ready, or review_unresolved."""
    if facts.goal == "canceled" and facts.pull not in ("merged", "closed"):
        return Decision(
            "planner",
            "goal_ended",
            "its goal was canceled, so nothing more is done for it: its pull request stays open on the code host",
            kind="canceled_pull_open",
            facts=_named(facts),
        )
    if facts.pull in ("merged", "closed"):
        # A swept goal's sweep records the end; for any other task nothing would, so the supervisor does.
        if facts.goal in SWEPT:
            return Decision(
                "planner",
                "pull_request_ended",
                f"its pull request was {facts.pull}, and the Goal Planner ends the task",
                kind="pull_request_ended",
                facts={"state": facts.pull, **_named(facts)},
            )
        return Decision(
            "supervisor",
            "pull_request_ended",
            f"its pull request was {facts.pull}, so the Task Manager ends the task",
            action="end_at_pull_request",
            kind="pull_request_ended",
            facts={"state": facts.pull, **_named(facts)},
        )
    if facts.pull == "none":
        return Decision(
            "operator",
            "parked_no_pull_request",
            "its run ended with changes to merge, and it has no pull request",
            ask="Start it over to open a pull request for its work, or cancel it.",
            kind="parked_no_pull_request",
        )
    if facts.status == "review_unresolved" and facts.permission in PERMISSIONS:
        return _permission(facts)
    if facts.status == "review_unresolved" and facts.after_outside and facts.goal in SWEPT:
        return Decision(
            "supervisor",
            "retry_after_outside",
            "the system its review waited on is back, so the Task Manager sends it back to review",
            action="review",
            kind="retry_after_outside_review",
            facts=_named(facts),
        )
    # Its review loop was stopped by the system, or a review run gave no verdict for a reason of its own, not by its
    # findings: it goes back through the loop, with the retry waits. A cause the table names decides first, whatever
    # step the loop stopped at and however long ago: going back to review is what lifts it, where more fix rounds on
    # a stronger model are for findings. A stop read by its words, a check that stopped (_check_stopped), and a review
    # that passed at its pull request's current commit (the clean review below), go back only within RETRY_WINDOW, as
    # before.
    transient = facts.status == "review_unresolved" and facts.failure == "transient"
    named = bool(facts.cause) and facts.cause not in failures.CHECK_CAUSES
    stopped = transient and (not facts.failed_long_ago or (named and not facts.clean_review))
    if stopped and facts.goal in SWEPT:
        reviewer = facts.cause in failures.REVIEWER_STOPS
        if facts.drives_left and facts.retry_due:
            return Decision(
                "supervisor",
                "review_stopped",
                "a review run ended without a verdict, so the Task Manager sends it back to review"
                if reviewer
                else "its review was stopped by a problem outside the task, not by its findings",
                action="review",
                kind="review_no_verdict_again" if reviewer else "review_stopped",
                facts=_named(facts),
            )
        if facts.drives_left:
            return Decision(
                "supervisor",
                "retry_waiting",
                "a review run ended without a verdict, and the Task Manager sends it back to review once its wait is "
                "over"
                if reviewer
                else "its review was stopped by a problem outside the task, and the Task Manager sends it back to "
                "review once its wait is over",
                action="wait",
                kind="review_no_verdict_waiting" if reviewer else "retry_waiting_review",
                facts={**_named(facts), **_at(facts)},
            )
    if facts.status == "review_unresolved" and facts.cause in failures.CHECK_CAUSES:
        # Its review loop ended on a check that stopped, and no review has findings: decided from that cause, before
        # any rule that speaks of a review. An outage that is over sent it back above, when its goal runs.
        return _check_stopped(facts)
    if facts.status == "review_unresolved" and facts.clean_review:
        # The review passed: what is left is the conflict, which a fresh set of fix rounds resolves first. A
        # goal that merges by itself has it merged once a review is clean again; any other gets it back ready.
        # Merge is the step most likely to finish it, whatever its loop stopped on after the review passed: a start
        # over or a split would drop work that passed.
        passed = (
            "its review passed, and only a conflict with the default branch kept it from merging"
            if facts.mergeable in ("conflict", "unknown")
            else "its last review passed at its pull request's current commit, and it has not merged"
        )
        conflicted = facts.mergeable in ("conflict", "unknown")
        # Only a person lifts its cause: the Task Manager's merge or review would run a model the task cannot pay
        # for, a conflict's fix run or a merge's security review, or fail on the same setting. A person's Merge
        # starts a new count of what the task spends (tasks/service.py requeue).
        person = facts.cause in failures.PERSON_LIFTS
        if facts.goal in SWEPT and facts.drives_left and not person:
            return Decision(
                "supervisor",
                "review_clean_conflict",
                passed,
                action="merge" if facts.auto_merge else "review",
                kind="review_clean_conflict_resolve" if conflicted else "review_clean_unmerged_merge",
                facts={**_named(facts), **_conflict(conflicted)},
            )
        # A loop that stopped after the review passed on a cause of its own says it, as the task's card does.
        why = _why_stopped(facts) if person or (transient and named) else {}
        return Decision(
            "operator",
            "review_clean_conflict",
            passed,
            ask="Resolve the conflict and merge: a fix run resolves it, and it merges once a review passes."
            if conflicted
            else "Merge it: its review passed.",
            kind=("review_clean_conflict_stopped" if conflicted else "review_clean_unmerged_stopped")
            if why
            else ("review_clean_conflict" if conflicted else "review_clean_unmerged"),
            facts={**_named(facts), **why, **_conflict(conflicted)},
        )
    if facts.status == "review_unresolved" and facts.cause in failures.PERSON_LIFTS:
        # Only a person lifts its cause: the task's spend limit or its goal's budget was used and a budget hold for
        # more ended with none, or a setting is wrong. Any step that runs a model would stop the same way, a review, a
        # conflict's fix run and a merge's security review alike, so the Task Manager takes none, at any level.
        return _stopped_review(facts)
    if transient and named:
        # A problem outside the task stopped it, and the Task Manager sends it back no more: its tries are used, or
        # its goal does not run. A person is asked, with Retry first.
        return _stopped_review(facts)
    # Whether its review loop stopped with a review's findings standing. Only then does a rule below speak of findings
    # or offer their steps: more fix rounds on a stronger model, a start over, Merge as it is.
    findings = failures.findings_left(facts.cause)
    # Or with checks that still fail after a fix round asked only for them changed nothing: no review found anything,
    # and a stronger model's fix rounds are the one step of Muxxy's own. Then a person decides, with the fix run's
    # answer, and nothing starts the task over (failures.KEEPS_WORK).
    still_fail = facts.status == "review_unresolved" and facts.cause == failures.CHECKS_STILL_FAIL
    if (
        facts.status == "review_unresolved"
        and findings
        and facts.goal in SWEPT
        and facts.fix_again_left
        and facts.drives_left
    ):
        return Decision(
            "supervisor",
            "review_unresolved_fix_again",
            "its review still has findings that the fixes did not resolve, and a stronger model has not tried them",
            action="fix_again",
            kind="review_unresolved_fix_again",
            facts=_named(facts),
        )
    if still_fail and facts.goal in SWEPT and facts.fix_again_left and facts.drives_left:
        return Decision(
            "supervisor",
            failures.CHECKS_STILL_FAIL,
            "its checks still fail after a fix round that changed nothing, and a stronger model has not tried them",
            action="fix_again",
            kind="checks_still_fail_fix_again",
            facts=_named(facts),
        )
    if facts.status == "review_unresolved" and (facts.mergeable == "conflict" or facts.cause == "conflict_unresolved"):
        # Resolving a conflict needs no person: the review loop brings the base in and resolves it before it
        # reviews. Said apart for an operator, since nothing else on the task's page shows the conflict. A loop that
        # stopped on a conflict its fix runs did not resolve comes here whatever GitHub says now.
        if facts.goal in SWEPT and facts.drives_left:
            return Decision(
                "supervisor",
                "review_unresolved_conflict",
                "its review ended without passing, and its pull request conflicts with the default branch",
                action="review",
                kind="review_unresolved_conflict_fix",
                facts=_named(facts),
            )
        if facts.goal in SWEPT and facts.start_over_left and facts.cause not in failures.KEEPS_WORK:
            return _start_over(
                "review_unresolved_conflict",
                "its pull request conflicts with the default branch, and the fix runs did not resolve the conflict",
                "start_over_conflict",
                facts,
            )
        return Decision(
            "operator",
            "review_unresolved_conflict",
            "its review ended without passing, and its pull request conflicts with the default branch",
            ask="Resolve the conflict and merge: a fix run resolves it, and it merges once a review passes.",
            kind="review_unresolved_conflict",
            facts=_named(facts),
        )
    if still_fail:
        return _still_fail(facts)
    if facts.status == "review_unresolved" and not findings:
        return _stopped_review(facts)
    if facts.status == "review_unresolved" and facts.goal in SWEPT and facts.start_over_left:
        return _start_over(
            "review_unresolved",
            "its review ended without passing, and its fix rounds are used up",
            "start_over_unresolved",
            facts,
        )
    if facts.status == "review_unresolved":
        return Decision(
            "operator",
            "review_unresolved",
            "its review ended without passing, and its pull request is open",
            ask="Retry it, with a stronger model when one has not tried, or merge it as it is.",
            kind="review_unresolved",
            facts=_named(facts),
        )
    merges_itself = facts.auto_merge and facts.goal in SWEPT
    if facts.security_refused:
        # Sent back, it would be refused again: one task was, through 13 runs. A person decides, at every level.
        return Decision(
            "operator",
            "security_refused",
            "a security review still refused its pull request after its one fix run, so a person decides whether it "
            "merges",
            ask=f"If the change in {_pr(facts)} is right, press Merge on the task's page, or cancel the task.",
            kind="security_refused",
            facts=_named(facts),
        )
    if facts.held_for_operator and (not merges_itself or facts.merge_refused_at_head):
        # A goal that merges by itself has another model review it for security, when its merge is asked for:
        # once per commit, and a person's when that merge is held all the same.
        return Decision(
            "operator",
            "merge_held",
            "its review passed, and its pull request changes files that run with Muxxy's own access once merged, "
            "so a person merges it",
            ask=f"If the change in {_pr(facts)} to those files is right, press Merge on the task's page.",
            kind="merge_held",
            facts=_named(facts),
        )
    if facts.unreviewed:
        return Decision(
            "operator",
            "merge_unreviewed",
            "no model could review its pull request, so a person decides whether it merges",
            ask=f"If the change in {_pr(facts)} is what you want, press Merge on the task's page. A sysadmin can add "
            "another model under AI models, Review a pull request.",
            kind="merge_unreviewed",
            facts=_named(facts),
        )
    if (facts.auto_merge and facts.goal in SWEPT) or (facts.merge_asked and facts.goal in RUNNABLE):
        return _to_merge(facts)
    # Whoever merges it reads how its pull request stands now: a Merge pressed on a conflict is a fix run first.
    if facts.mergeable == "conflict":
        return Decision(
            "operator",
            "ready",
            "its review passed, and its pull request conflicts with the default branch now",
            ask=f"Resolve the conflict in {_pr(facts)} and merge: a fix run resolves it, and it merges once a review "
            "passes.",
            kind="ready_conflict",
            facts=_named(facts),
        )
    if facts.mergeable == "checks_stopped":
        return _stopped_check(facts, sends=facts.goal in SWEPT)
    if facts.mergeable == "checks_failed":
        return Decision(
            "operator",
            "ready",
            "its review passed, and its pull request's checks have failed since",
            ask=f"Press Merge to try the merge of {_pr(facts)}. If GitHub refuses it, the task's page says why.",
            kind="ready_checks_failed",
            facts=_named(facts),
        )
    return Decision(
        "operator",
        "ready",
        "its review passed and its pull request is open, and its goal does not merge pull requests itself"
        if facts.goal != "none"
        else "its review passed and its pull request is open, and it has no goal to merge it",
        ask=f"Merge {_pr(facts)}: its review passed.",
        kind="ready",
        facts=_named(facts),
    )


def _check_stopped(facts: Facts) -> Decision:
    """A review loop that ended on a pull request's check that stopped, where no failure was the work's
    (failures.of_check): no model is sent. A time limit that is too low is the repo's, and the task waits for it
    (_limit_low). Any other stop asks a person at every level of autonomy. The decision is the cause's own: its
    situation and kind are the cause, and its ask is the cause's next step (said.py), whose first move sends the task
    back through its review loop as a person's retry, which starts its checks again. A stop during a GitHub Actions
    outage is asked about only when nothing sent the task back once Actions was back: as a check that stopped, with
    the outage as why."""
    from meta_harness import said

    if facts.cause == failures.CHECK_LIMIT_LOW:
        return _limit_low(facts)
    cause = facts.cause if facts.cause in failures.CHECK_ASKS else failures.CHECK_STOPPED
    named = {**dict(facts.cause_facts), **_named(facts)}
    if facts.cause == failures.CHECKS_STOPPED_OUTSIDE:
        named["reason"] = "GitHub Actions was down"
    return Decision("operator", cause, said.happened(cause, named), ask=said.KINDS[cause].next, kind=cause, facts=named)


def _limit_low(facts: Facts) -> Decision:
    """A review loop that ended on a check whose time limit is too low: the limit is the repo's, so the task is the
    planner's to hold and no person is asked about it, at every level of autonomy. What needs the operator lists the
    repo's limit once, however many tasks wait, and its button starts the one task that raises it
    (planner/check_limits.py). The task's wait names that task's issue while it is open, as a merge that waits for the
    default branch names what it waits for. Once the default branch has a workflow change the task's pull request
    does not stand on, raised by Muxxy's task or by hand, the Task Manager sends it back through its review loop,
    whose wait runs the check again on the new file: once for those commits, which the ledger keeps as the
    send-back's finding. If the check stops again at a limit still too low, the task waits again."""
    named = {**dict(facts.cause_facts), **_named(facts)}
    if facts.workflows_behind and facts.goal in RUNNABLE:
        return Decision(
            "supervisor",
            "check_limit_raised",
            "the default branch changed a workflow file since its check stopped, so it goes back to run its checks",
            action="review",
            kind="check_limit_raised",
            facts=named,
            finding=facts.workflows_behind,
        )
    by = f" by {facts.limit_issue}" if facts.limit_issue else ""
    reason = f"its check's time limit is too low, so it waits for the repo's limit to be raised{by}"
    if facts.limit_issue:
        return Decision(
            "planner",
            failures.CHECK_LIMIT_LOW,
            reason,
            kind="check_limit_raising",
            facts={**named, "key": facts.limit_issue},
        )
    return Decision("planner", failures.CHECK_LIMIT_LOW, reason, kind=failures.CHECK_LIMIT_LOW, facts=named)


def _start_over(situation: str, why: str, kind: str, facts: Facts) -> Decision:
    """The last step the supervisor takes by itself for a task parked at a pull request that is going nowhere:
    start it over on the base as it is now, once (remedies/start_over.py)."""
    return Decision("supervisor", situation, why, action="start_over", kind=kind, facts=_named(facts))


def _to_merge(facts: Facts) -> Decision:
    """A ready task of a goal that merges by itself: its workflow ended without merging, so the supervisor
    sees the merge through. It asks for the merge when the code host would take it, sends a conflict or a
    failed check back for a fix, waits on checks that have not reported, and starts again checks that never
    started. A check that fails on the default branch too is not the pull request's to fix (first principle 2):
    the merge waits until the default branch passes it, and is then asked for, since the merge brings the base in
    first. It hands the task to an operator only when the code host wants something only a person gives,
    when its own tries are used up, or when a wait has gone on too long, and offers a button that does the
    next step."""
    how = facts.mergeable
    if how == "checks_missing":
        return _checks_missing(facts)
    if how == "checks_stopped":
        return _stopped_check(facts, sends=True)
    if how == "base_failing":
        # The base's repair is separate work, with its own tries and asks (base_repair.py). Once this wait has
        # lasted a day, it goes stale as every such wait does (_went_stale).
        return Decision(
            "supervisor",
            "merge_waits_for_base",
            f"the checks that fail on {_pr(facts)} also fail on the default branch, so the merge waits until they "
            "pass there",
            action="wait",
            kind="merge_waits_for_base",
            facts={"on": how, **_named(facts)},
        )
    if how == "blocked":
        return Decision(
            "operator",
            "merge_blocked",
            f"every check {_pr(facts)} needs passed, and GitHub still refuses the merge: a rule on its branch is not "
            "met yet",
            ask=f"GitHub wants something only a person gives before {_pr(facts)} merges, such as an approval. Give "
            "it on GitHub, then press Merge on the task's page.",
            kind="merge_blocked",
            facts=_named(facts),
        )
    if how in ("checks_pending", "unknown"):
        waiting = (
            f"some of the checks of {_pr(facts)} have not finished"
            if how == "checks_pending"
            else f"the code host has not said whether {_pr(facts)} can merge"
        )
        # Once it has lasted a day, it goes stale as every such wait does (_went_stale).
        return Decision(
            "supervisor",
            "merge_waiting",
            f"{waiting}, so the merge waits",
            action="wait",
            kind="merge_waiting",
            facts={"on": how, **_named(facts)},
        )
    if how == "clean":
        # Asking for a merge the code host would take spends nothing and is none of the task's tries: its tries
        # are for work that failed, and on a busy base they are soon used up by the base moving under it. So it
        # is asked for whatever the count says, once per commit: refused at this commit already, it is a
        # person's.
        if facts.merge_refused_at_head:
            return Decision(
                "operator",
                "merge_refused",
                f"GitHub says {_pr(facts)} can merge, and refused the merge when the Task Manager asked",
                ask=f"Press Merge to try the merge of {_pr(facts)} again. If GitHub refuses it again, the task's page "
                "says why.",
                kind="merge_refused",
                facts=_named(facts),
            )
        # The commit is in the reason, so the ledger knows the merge was asked for at it (loop._merge_refused_at).
        at = f" at {facts.head[:12]}" if facts.head else ""
        return Decision(
            "supervisor",
            "merge_due",
            f"its pull request can merge now{at}",
            action="merge",
            kind="merge_due",
            facts=_named(facts),
        )
    if how not in ("conflict", "checks_failed"):
        raise UnknownMergeable(
            f"The Task Manager cannot see a merge through from a state of its pull request it does not know: {how}.",
            "Report it: this is a bug in Muxxy.",
        )
    what = {
        "conflict": ("merge_conflict", "its pull request conflicts with the default branch", "merge"),
        "checks_failed": ("merge_checks_failed", "its pull request's checks failed after its review", "review"),
    }[how]
    if not facts.drives_left and how == "conflict" and facts.start_over_left:
        return _start_over(
            "merge_conflict", f"{what[1]}, and the fix runs did not resolve the conflict", "start_over_conflict", facts
        )
    if not facts.drives_left:
        return Decision(
            "operator",
            "merge_tries_used",
            f"{what[1]}, and the Task Manager has already sent it back as often as it may",
            ask=f"Muxxy has sent {_pr(facts)} back for fixes as often as it may. Merge it, retry it or cancel the task.",
            kind="merge_tries_used",
            facts={"on": how, **_named(facts)},
        )
    return Decision(
        "supervisor",
        what[0],
        what[1],
        action=what[2],
        kind="merge_conflict" if how == "conflict" else "merge_checks_failed",
        facts=_named(facts),
    )


def _stopped_check(facts: Facts, sends: bool) -> Decision:
    """A ready task whose pull request has a check that stopped before it finished, after its review passed
    (mergeable checks_stopped). A stop is no failure of the change, so no model fixes anything: at every level of
    autonomy, whoever merges it, the Task Manager sends it back through its review loop (remedies/drive.py Review).
    The loop's wait starts the check again, and the review that passed stands at the same commit, so it merges once
    the check passes when its goal merges by itself, and is ready again when a person does. While GitHub Actions is
    down it waits for Actions. Each send-back is one of the task's drives: once they are used, a person is asked,
    with Retry first. sends: whether the Task Manager may send it back at all; a task whose goal does not run has a
    person asked at once."""
    named = {**dict(facts.cause_facts), **_named(facts)}
    checks = ", ".join(dict(facts.cause_facts).get("check") or ()) or "the check"
    if facts.actions_down:
        return waiting_on("github_actions")
    if sends and facts.drives_left:
        return Decision(
            "supervisor",
            "merge_check_stopped",
            f"{checks} stopped on {_pr(facts)} after its review, so the Task Manager runs it again",
            action="review",
            kind="merge_check_stopped",
            facts=named,
        )
    if sends:
        return Decision(
            "operator",
            "merge_tries_used",
            f"{checks} stopped on {_pr(facts)} after its review, and the Task Manager has sent it back as often as it "
            "may",
            ask=f"Retry the task to run {checks} again, merge {_pr(facts)} as it is, or cancel the task.",
            kind="merge_check_stopped_tries_used",
            facts=named,
        )
    return Decision(
        "operator",
        "ready",
        f"its review passed, and then {checks} stopped on {_pr(facts)} before finishing",
        ask=f"Retry the task to run {checks} again, or merge {_pr(facts)} as it is.",
        kind="ready_check_stopped",
        facts=named,
    )


class UnknownMergeable(errors.Fault):
    """The Task Manager came to a state of a pull request it has no rule for. It merges nothing on it: Muxxy's code
    is wrong."""


def _checks_missing(facts: Facts) -> Decision:
    """A pull request whose base requires checks that never started on its head: GitHub has not run them, which
    no person can fix by approving anything. During a GitHub Actions outage the task waits on it, as any task
    stopped by an outside system does (waiting_on). Once Actions is up and the checks have been missing for a while, it restarts them, once per commit. Only if they still
    have not started after that, and another wait, is a person asked, with the restart as a button."""
    names = ", ".join(facts.missing_checks) or "its required checks"
    if facts.actions_down:
        return waiting_on("github_actions")
    if not facts.missing_long:
        return Decision(
            "supervisor",
            "checks_missing_waiting",
            f"GitHub has not started the checks {_pr(facts)} needs ({names}) yet, so the merge waits for them",
            action="wait",
            kind="checks_missing_waiting",
            facts={"checks": list(facts.missing_checks), **_named(facts)},
        )
    if not facts.checks_restarted:
        return Decision(
            "supervisor",
            "checks_missing",
            f"GitHub never started the checks {_pr(facts)} needs ({names}), so the Task Manager closes and reopens "
            "it to start them",
            action="restart_checks",
            kind="checks_missing",
            facts={"checks": list(facts.missing_checks), **_named(facts)},
        )
    return Decision(
        "operator",
        "checks_missing_restarted",
        f"GitHub has not started the checks {_pr(facts)} needs ({names}), even after the Task Manager closed and "
        "reopened it",
        ask=f"GitHub still has not run {names} on {_pr(facts)}. Press Restart checks to have it start them again, "
        "or start the task over.",
        kind="checks_missing_restarted",
        facts={"checks": list(facts.missing_checks), **_named(facts)},
    )


@dataclass(frozen=True)
class Rule:
    """What a kind of decision is: the situations that record it, who has the task, the obvious step it takes
    without asking (first principle 4: a conflict, a flaky check, a merge that passed, a retry after a system
    failure, a stronger model), and the fact that bounds a step it repeats (principle 5)."""

    situations: tuple[str, ...]
    owners: tuple[str, ...]
    obvious: str = ""
    limit: str = ""


# Each limit's fact, and its value once the limit is used up: a step it bounds is not taken then.
LIMITS = {
    "drives_left": False,
    "after_outside": False,
    "stronger_left": False,
    "fix_again_left": False,
    "start_over_left": False,
    "raise_left": False,
    "merge_refused_at_head": True,
    "checks_restarted": True,
    "workflows_behind": "",
}
# The steps that repeat something already tried: each has a limit.
REPEATS = ("retry", "review", "retry_stronger", "fix_again", "start_over", "restart_checks", "merge", "raise_limit")
# The obvious steps principle 4 names.
OBVIOUS = ("conflict", "flaky_check", "merge", "system_retry", "stronger")

_OP, _SUP, _PLAN, _WF = ("operator",), ("supervisor",), ("planner",), ("workflow",)
# Every kind of decision `decide` makes (said.py KINDS holds its sentence). A rule that records a kind missing
# here, or a kind here that no facts reach, fails tests/test_principles.py.
RULES: dict[str, Rule] = {
    # The goal asks before the supervisor acts: whatever the situation, the step is offered as the first button.
    "asked_first": Rule(("*",), _OP),
    SET_ASIDE: Rule((SET_ASIDE,), _PLAN),
    # At YOLO, a stop that would be set aside takes the first move left on it (_first_move).
    "yolo_first_move": Rule(SETS_ASIDE, _SUP, "", "drives_left"),
    WAITS_ON_OUTSIDE: Rule((WAITS_ON_OUTSIDE,), ("outside",)),
    "needs_github_connection": Rule(("needs_github_connection",), _OP),
    "needs_model_key": Rule(("needs_model_key",), _OP),
    "needs_github_app": Rule(("needs_github_app",), _OP),
    "needs_sandbox_change": Rule(("needs_sandbox_change",), _OP),
    "canceled_pull_open": Rule(("canceled", "goal_ended"), _PLAN),
    "stopped_by_switch": Rule(("stopped_by_switch",), _OP),
    "canceled_with_pull_request": Rule(("canceled_with_pull_request",), _OP),
    "canceled": Rule(("canceled",), _PLAN),
    "failed_goal_ended": Rule(("failed_goal_ended",), _PLAN),
    "waits_for_work": Rule(("waits_for_work",), _SUP),
    "waits_for_work_rerun": Rule(("waits_for_work_rerun",), _SUP, "system_retry", "drives_left"),
    "waits_for_work_stale": Rule(("waits_for_work_stale",), _OP),
    "retry_after_outside": Rule(("retry_after_outside",), _SUP, "system_retry", "after_outside"),
    "failure_unread": Rule(("failure_unread",), _SUP),
    "failed_long_ago": Rule(("failed_long_ago",), _OP),
    "failed_restarts_used": Rule(("failed_restarts_used",), _OP),
    "failed_retries_used": Rule(("failed_retries_used",), _OP),
    "failed_retry_off": Rule(("failed_retry_off",), _OP),
    "retry_waiting": Rule(("retry_waiting",), _SUP),
    "retry_due": Rule(("retry_due",), _SUP, "system_retry", "drives_left"),
    "failed_too_large": Rule(("failed_too_large",), _PLAN),
    "failed_try_stronger": Rule(("failed_try_stronger",), _SUP, "stronger", "stronger_left"),
    "failed": Rule(("failed",), _OP),
    "failed_goal_held": Rule(("failed",), _OP),
    "no_workflow_ended": Rule(("no_workflow",), _SUP),
    "no_workflow_none": Rule(("no_workflow",), _SUP),
    "no_workflow_admitted": Rule(("no_workflow",), _SUP),
    "stopping": Rule(("stopping",), _WF),
    "goal_ended_running": Rule(("goal_ended",), _SUP),
    "goal_ended_not_started": Rule(("goal_ended",), _SUP),
    "budget_hold_raise": Rule(("budget_hold_raise",), _SUP, "", "raise_left"),
    "budget_hold_ceiling_ended": Rule(("budget_hold_ceiling",), _SUP),
    "budget_hold_ended": Rule(("budget_hold_ended",), _SUP),
    "budget_hold_ceiling": Rule(("budget_hold_ceiling",), _OP),
    "budget_hold": Rule(("budget_hold",), _OP),
    "budget_hold_goal": Rule(("budget_hold",), _OP),
    "review_hold": Rule(("review_hold",), _OP),
    "operator_review": Rule(("operator_review",), _OP),
    "workflow_change": Rule(("workflow_change",), _OP),
    "working": Rule(("working",), _WF),
    "starting": Rule(("starting",), _WF),
    "goal_planning": Rule(("goal_not_active",), _OP),
    "goal_not_active": Rule(("goal_not_active",), _OP),
    PAUSED_WAITS: Rule(("goal_not_active",), _OP),
    "queued": Rule(("queued",), ("scheduler",)),
    "blocked_on_stuck": Rule(("blocked_on_stuck",), _OP),
    "blocked_on_outside": Rule(("blocked_on_outside",), ("outside",)),
    "blocked_on_unheld": Rule(("blocked_on_unheld",), _OP),
    "blocked": Rule(("blocked",), _PLAN),
    "blocked_no_goal": Rule(("blocked_no_goal",), _OP),
    "pull_request_ended": Rule(("pull_request_ended",), ("planner", "supervisor")),
    "pull_request_ended_running": Rule(("pull_request_ended",), _SUP),
    "parked_no_pull_request": Rule(("parked_no_pull_request",), _OP),
    "retry_after_outside_review": Rule(("retry_after_outside",), _SUP, "system_retry", "after_outside"),
    "review_stopped": Rule(("review_stopped",), _SUP, "system_retry", "drives_left"),
    "retry_waiting_review": Rule(("retry_waiting",), _SUP),
    # A review run that gave no verdict for a reason of its own goes back to review, with the retry waits.
    "review_no_verdict_again": Rule(("review_stopped",), _SUP, "system_retry", "drives_left"),
    "review_no_verdict_waiting": Rule(("retry_waiting",), _SUP),
    "review_clean_conflict_resolve": Rule(("review_clean_conflict",), _SUP, "conflict", "drives_left"),
    "review_clean_unmerged_merge": Rule(("review_clean_conflict",), _SUP, "merge", "drives_left"),
    "review_clean_conflict": Rule(("review_clean_conflict",), _OP),
    "review_clean_unmerged": Rule(("review_clean_conflict",), _OP),
    "review_clean_conflict_stopped": Rule(("review_clean_conflict",), _OP),
    "review_clean_unmerged_stopped": Rule(("review_clean_conflict",), _OP),
    "review_unresolved_fix_again": Rule(("review_unresolved_fix_again",), _SUP, "stronger", "fix_again_left"),
    # Checks that still fail after a fix round asked only for them changed nothing: a stronger model tries once.
    "checks_still_fail_fix_again": Rule((failures.CHECKS_STILL_FAIL,), _SUP, "stronger", "fix_again_left"),
    "review_unresolved_conflict_fix": Rule(("review_unresolved_conflict",), _SUP, "conflict", "drives_left"),
    "start_over_conflict": Rule(("review_unresolved_conflict", "merge_conflict"), _SUP, "conflict", "start_over_left"),
    "review_unresolved_conflict": Rule(("review_unresolved_conflict",), _OP),
    "start_over_unresolved": Rule(("review_unresolved",), _SUP, "", "start_over_left"),
    "review_unresolved": Rule(("review_unresolved",), _OP),
    # A review loop that stopped on a cause that left no review's findings standing, with no step of Muxxy's left.
    REVIEW_ENDED: Rule((REVIEW_ENDED,), _OP),
    # Checks that still fail after a fix round that changed nothing, with no step of Muxxy's left (_still_fail).
    "checks_still_fail_ask": Rule((failures.CHECKS_STILL_FAIL,), _OP),
    "merge_held": Rule(("merge_held",), _OP),
    "security_refused": Rule(("security_refused",), _OP),
    "merge_unreviewed": Rule(("merge_unreviewed",), _OP),
    "ready": Rule(("ready",), _OP),
    "ready_conflict": Rule(("ready",), _OP),
    "ready_checks_failed": Rule(("ready",), _OP),
    "ready_check_stopped": Rule(("ready",), _OP),
    "merge_blocked": Rule(("merge_blocked",), _OP),
    "merge_wait_stale": Rule(("merge_wait_stale",), _OP),
    "merge_waiting": Rule(("merge_waiting",), _SUP),
    "merge_refused": Rule(("merge_refused",), _OP),
    "merge_due": Rule(("merge_due",), _SUP, "merge", "merge_refused_at_head"),
    "merge_tries_used": Rule(("merge_tries_used",), _OP),
    "merge_check_stopped_tries_used": Rule(("merge_tries_used",), _OP),
    "merge_conflict": Rule(("merge_conflict",), _SUP, "conflict", "drives_left"),
    "merge_checks_failed": Rule(("merge_checks_failed",), _SUP, "flaky_check", "drives_left"),
    "merge_check_stopped": Rule(("merge_check_stopped",), _SUP, "flaky_check", "drives_left"),
    "merge_waits_for_base": Rule(("merge_waits_for_base",), _SUP),
    "checks_missing_waiting": Rule(("checks_missing_waiting",), _SUP),
    "checks_missing": Rule(("checks_missing",), _SUP, "flaky_check", "checks_restarted"),
    "checks_missing_restarted": Rule(("checks_missing_restarted",), _OP),
    # A pull request's check that stopped, where no failure was the work's: a person is asked, and no model is sent.
    **{cause: Rule((cause,), _OP) for cause in failures.CHECK_ASKS},
    # A check whose time limit is too low: the task waits for the repo's limit, and goes back to its checks once the
    # default branch changes a workflow file (_limit_low).
    failures.CHECK_LIMIT_LOW: Rule((failures.CHECK_LIMIT_LOW,), _PLAN),
    "check_limit_raising": Rule((failures.CHECK_LIMIT_LOW,), _PLAN),
    "check_limit_raised": Rule(("check_limit_raised",), _SUP, "", "workflows_behind"),
}
