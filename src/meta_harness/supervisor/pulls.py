"""How an open pull request stands for a merge, from what the code host says of it and its head's checks, and how
a pull request's end ends the task that held it."""

from datetime import datetime, timedelta
from typing import Any

from meta_harness import code_hosts, errors

# Why a task ends when its pull request merged, and when it was closed without merging. A task with the second
# reason is not taken up again (planner/sweep.py), and its issue is not counted as having one open.
MERGED_REASON = "its pull request merged"
CLOSED_REASON = "its pull request was closed without merging"
# How old the end of a held pull request must be before the Task Manager acts on it. Muxxy's own merge is known by an
# event that may still be on its way (supervisor/loop.py _merged_it), and a restart of a pull request's checks closes
# it for a moment before it reopens it: the Task Manager's, a person's or the run's wait for its checks
# (run_service/checks_again.py restart). A queued or running task's end is read again before the Task Manager acts on
# it, so a read kept from that moment never stops its run (supervisor/loop.py _facts).
SETTLES = timedelta(minutes=5)
# How the Task Manager's cancel of a task's run starts its reason when the task's pull request merged or closed
# outside Muxxy. The run reads the reason (workflow.cancellation_reason) and ends the task as that end, not as
# canceled (run_service/workflows.py).
ENDED_OUTSIDE = "pull_request_ended_outside"
# How a task sent back to the queue goes on at its open pull request: to merge it, or through its review loop. That
# pull request is its work: the scheduler holds its paths by it (scheduler/admission.py has_open_pull_request), and
# its merge ends the task whenever it came (ended_while_held).
BACK_TO_PULL_REQUEST = ("merge", "review")

# How a parked task's open pull request stands. checks_stopped: no check failed on its head, and one stopped before
# it finished. checks_missing: a check its base branch requires has no run on its head at all. base_failing: every
# check that failed on its head fails on the base too, and the base has not passed them yet. unknown: the code host
# has not worked it out, or was not asked.
MERGEABLE = (
    "clean",
    "conflict",
    "checks_failed",
    "checks_stopped",
    "base_failing",
    "checks_pending",
    "checks_missing",
    "blocked",
    "unknown",
)
# GitHub's mergeable_state values under which a merge is worth asking for. behind is one: the merge step
# brings the base in first.
MERGEABLE_STATES = ("clean", "unstable", "has_hooks", "behind")
# How a head's failed checks stand when every one of them failed on the base too (run_service/base_failures.py):
# the base still fails some of them, or it passes them all now and the head has yet to bring that in.
INHERITED, FIXED_ON_BASE = "inherited", "fixed_on_base"


class UnknownChecks(errors.Fault):
    """mergeable was given a state of a head's checks it does not know. It answers no merge for it: Muxxy's code is
    wrong."""


def mergeable(pull: dict[str, Any], checks: str) -> str:
    """One of MERGEABLE for an open pull request. checks is its head commit's checks against what its base
    requires: one of code_hosts.CHECKS_STATES, or INHERITED or FIXED_ON_BASE when every failure is the base's
    (run_service/base_failures.py state_of). Any other raises UnknownChecks, so no state it does not know reads as
    clean.

    A conflict comes first, since nothing else matters until it is resolved, then the checks. A failure the base
    has too is not the pull request's: while the base fails it, the merge waits for the base, and once the base
    passes it the merge is due, since the merge step brings the base in first and the head's checks run again. A
    check that stopped is no failure of the change: the Task Manager starts it again. A required check that never
    started is no rule a person must meet: GitHub has not run it, which the Task Manager waits out or starts
    again. A pull request GitHub blocks while its checks have not reported is waiting for them, and one it blocks
    with every required check passed needs something a person gives: an approval, or a rule lifted.
    """
    if checks not in (*code_hosts.CHECKS_STATES, INHERITED, FIXED_ON_BASE):
        raise UnknownChecks(
            f"How a pull request stands for a merge cannot be told from a state of its checks Muxxy does not know: "
            f"{checks}.",
            "Report it: this is a bug in Muxxy.",
        )
    state = pull.get("mergeable_state")
    if pull.get("mergeable") is False or state == "dirty":
        return "conflict"
    if checks == "failed":
        return "checks_failed"
    if checks == "stopped":
        return "checks_stopped"
    if checks == INHERITED:
        return "base_failing"
    if checks == "pending":
        return "checks_pending"
    if checks == "missing":
        return "checks_missing"
    if pull.get("draft"):
        return "blocked"
    if checks == FIXED_ON_BASE:
        return "clean"
    if state in MERGEABLE_STATES:
        return "clean"
    if state == "blocked":
        return "checks_pending" if checks == "none" else "blocked"
    return "unknown"


def end_of(state: str) -> tuple[str, str]:
    """The status and reason a task ends with when its pull request ended: closed when it merged, canceled when it
    was closed without merging. Every place that ends a task at its pull request's end uses this one answer: the
    goal sweep, the Task Manager and the run that the Task Manager stops."""
    return ("closed", MERGED_REASON) if state == "merged" else ("canceled", CLOSED_REASON)


def cancel_reason(state: str, pr_url: str) -> str:
    """The reason the Task Manager gives a run's cancel when the task's pull request merged or closed outside Muxxy."""
    return f"{ENDED_OUTSIDE}:{state}:{pr_url}"


def ended_outside(reason: str | None) -> tuple[str, str]:
    """From a run's cancel reason: the state the task's pull request ended in (merged or closed) and its URL, when the
    Task Manager stopped the run for that end; empty strings for any other cancel."""
    kind, _, rest = (reason or "").partition(":")
    state, _, pr_url = rest.partition(":")
    if kind != ENDED_OUTSIDE or state not in ("merged", "closed"):
        return "", ""
    return state, pr_url


def of_pull_request(recorded: list[dict[str, Any]], pr_url: str) -> list[dict[str, Any]]:
    """The recorded events that are this pull request's, such as its merge or its close. A task reopened after its
    pull request merged, or started over after a person closed it, has that end recorded too, and it is not the end
    of the pull request its new work opened."""
    return [event for event in recorded if (event.get("payload") or {}).get("pr_url") == pr_url]


def ended_while_held(pull: Any, task: dict, now: datetime) -> bool:
    """Whether the task's pull request merged or closed while the task held it, at least SETTLES ago. The tasks that
    hold one are those scheduler/admission.py `has_open_pull_request` names.

    An end counts from when the task last changed status. One from before then ended before the task's current
    work: a run that starts fresh opens its own pull request, so an older one's merge is not its end, and a close
    before an operator's Retry is one the Retry starts fresh from. Only the merge of a pull request the task was
    sent back to (BACK_TO_PULL_REQUEST) counts whenever it came: that pull request is the work, and its run ends the
    task merged on taking it up. An end whose time the code host did not give counts, and is taken as settled."""
    if pull is None or pull.state not in ("merged", "closed"):
        return False
    ended = str(getattr(pull, "ended_at", "") or "")
    if not ended:
        return True
    at = datetime.fromisoformat(ended)
    if now - at < SETTLES:
        return False
    changed = task.get("status_changed_at")
    if not changed or at >= datetime.fromisoformat(str(changed)):
        return True
    return pull.state == "merged" and task.get("resume") in BACK_TO_PULL_REQUEST
