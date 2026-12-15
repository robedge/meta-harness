"""resume_state: what a task an operator sent back to the queue picks up from.

A task whose workflow ended ready, review_unresolved, failed or canceled and was retried or asked to merge, gets
a new RunTask workflow. Its pull request, when it is still open, already holds the earlier work, so the new
workflow goes back into the review loop on it (or straight to the merge) rather than starting over. This
activity reads what that takes: the pull request's state, branch and head from the code host, the pair that
wrote it and the tier it was routed at, the router's tiers in order, and the task's earlier runs and routes, so the
new workflow's runs and routes are numbered after them. The tiers tell the workflow whether the task's floor is now
above the tier its work was written at, as after the Task Manager asked for a stronger model's fix rounds
(fix_again): its fix runs then go to a pair routed at that floor (workflows.RunTask._fix_author).

A task with no pull request that was sent back after a failure that was not the work's (failures.goes_on) goes on
from its last coding run's work, the way a run paused with its goal does (pause_activities.py). So this activity
also names that run and its pair, which the new workflow goes on from on the same model. The run is one of the task's
current work: a run before its last fresh start (work_began_at) belongs to work that send-back set aside.
"""

import asyncio
from dataclasses import dataclass, field
from decimal import Decimal

from temporalio import activity
from temporalio.exceptions import ApplicationError

from meta_harness import db
from meta_harness.run_service import events, routing
from meta_harness import code_hosts
from meta_harness.run_service.shared import Attempt, Candidate, PublishResult
from meta_harness.run_service.task_activities import _task_api_error, _tasks
from meta_harness.supervisor import failures
from meta_harness.tasks.client import TaskApiError

LOOP_TIERS = ("review", "fix")
# Past any event's position: with it, a read returns the last events, newest last.
LAST = 2**62


@dataclass
class ResumeState:
    # The pull request now: open, merged, closed, or "" when the task has none (or its repo is a local one).
    pr_state: str = ""
    published: PublishResult | None = None
    # The pair that wrote the pull request, which makes its fix runs unless the task's floor is above the tier it was
    # routed at. None when it can no longer be resolved.
    author: Candidate | None = None
    # The tier that pair was routed at: "" for a pinned pair, and in a history from before the field.
    author_tier: str = ""
    # The router's tiers by name, lowest first (routing.tier_names), for a task with an open pull request. Empty in a
    # history from before the field, and when they cannot be read: the pair that wrote it then makes its fix runs.
    tiers: list[str] = field(default_factory=list)
    # The task's earlier runs, oldest first.
    attempts: list[Attempt] = field(default_factory=list)
    # The commit the task's last review passed, and that verdict in words, or "" when its last review asked
    # for changes or it has had none. A pull request still at that commit is not reviewed again.
    clean_head: str = ""
    clean: str = ""
    # The task's last coding run, which a retry after a failure that was not the work's goes on from, and its pair.
    # "" and None when the task has a pull request or its current work has no coding run. None for the pair when it
    # can no longer be resolved: the retry then starts from the base.
    last_run: str = ""
    last_by: Candidate | None = None
    # The task's highest route number so far, which the new workflow's routes are numbered after (0 for none).
    route_no: int = 0


def _earlier_runs(task_id: str, began: str | None = None) -> tuple[list[Attempt], list[Attempt]]:
    """The task's runs, oldest first, and those of its current work: the runs that ended after that work began
    (began, the task's work_began_at), or all of them when it has no such time. Every run numbers the next ones. Only
    a run of the current work is one a retry may go on from: a run before a reopen made the pull request that merged,
    and a run before a retry that started afresh made the work that retry set aside (tasks/store.py _next_work)."""
    with db.session(autocommit=True) as conn:
        rows = conn.execute(
            "SELECT attempt_no, route_tier, candidate, id, decision, detail, spent_usd, pr_review, "
            "ended_at > coalesce(%s::timestamptz, '-infinity') FROM run_service.run "
            "WHERE task_id = %s ORDER BY attempt_no",
            (began, task_id),
        ).fetchall()
    runs = [
        (
            Attempt(
                attempt=row[0],
                tier=row[1],
                candidate=row[2],
                run_id=row[3],
                decision=row[4],
                detail=row[5] or "",
                spent_usd=str(row[6] if row[6] is not None else Decimal(0)),
                pr_review=bool(row[7]),
            ),
            bool(row[8]),
        )
        for row in rows
    ]
    return [attempt for attempt, _ in runs], [attempt for attempt, current in runs if current]


def _last_route(task_id: str) -> int:
    """The task's highest recorded route number, or 0 when it was never routed. Numbered from 1 again, a sent-back
    task's first route took an earlier workflow's number: the store kept the old routing_decision row, the event
    service dropped the new task_routed event, and what reads the task's tier read the old one."""
    with db.session(autocommit=True) as conn:
        row = conn.execute(
            "SELECT coalesce(max(route_no), 0) FROM run_service.routing_decision WHERE task_id = %s", (task_id,)
        ).fetchone()
    return int(row[0]) if row else 0


def last_clean_review(task_id: str) -> tuple[str, str]:
    """The commit the task's last review passed and that verdict in words, or ("", "") when its last review
    asked for changes, it has had none, or the event service could not be read: the pull request is then
    reviewed, which costs a review and loses nothing."""
    try:
        found = events.client().read(task_id=task_id, event_type="pull_request_reviewed", before_position=LAST, limit=1)
    except Exception as err:  # noqa: BLE001 - unread is the same as none: the loop reviews
        activity.logger.warning(
            "resume_state: the last review of %s could not be read: %s", task_id, err, extra={"problem": "outside"}
        )
        return "", ""
    last = (found.get("events") or [None])[-1]
    payload = (last or {}).get("payload") or {}
    head = str(payload.get("head_sha") or "")
    if payload.get("verdict") != "clean" or not head:
        return "", ""
    return head, f"review round {payload.get('round')} by {payload.get('reviewer')} came back clean at {head[:12]}"


def _pair(label: str) -> Candidate | None:
    """A run's pair as a Candidate, or None when it names a profile or an engine that no longer exists."""
    try:
        return routing.pinned(routing.replace_engine(label))
    except routing.CandidateError:
        return None


def _authored(attempts: list[Attempt]) -> Attempt | None:
    """The last run that was not a review or a fix and finished: the one whose work was published."""
    return next((a for a in reversed(attempts) if a.tier not in LOOP_TIERS and a.decision == "finished"), None)


def author_of(attempts: list[Attempt]) -> Candidate | None:
    """The pair of the run whose work was published (_authored)."""
    run = _authored(attempts)
    return _pair(run.candidate) if run is not None else None


def _tiers() -> list[str]:
    """The router's tiers in order, or none when they cannot be read: a sent-back task's fix runs then stay with the
    pair that wrote it, which is what they did before, and the run goes on."""
    try:
        return routing.tier_names()
    except Exception as err:  # noqa: BLE001 - the fixes stay with the pair that wrote it; the log names the setting
        activity.logger.error(
            "resume_state: the router's tiers could not be read, so a sent-back task's fixes stay with the model that "
            "wrote it: %s",
            err,
            extra={"problem": "setup", "fix_at": "config:tiers"},
        )
        return []


def last_coding_run(attempts: list[Attempt]) -> tuple[str, Candidate | None]:
    """The last run of attempts that was not a review or a fix, and its pair: given the runs of the task's current
    work, the run whose work a retry after a failure that was not the work's goes on from. ("", None) when it has
    none."""
    for attempt in reversed(attempts):
        if attempt.tier not in LOOP_TIERS:
            return attempt.run_id, _pair(attempt.candidate)
    return "", None


@activity.defn
async def resume_state(task_id: str) -> ResumeState:
    try:
        task = await asyncio.to_thread(lambda: _tasks().get(task_id))
    except TaskApiError as err:
        raise _task_api_error(err) from err
    attempts, current = await asyncio.to_thread(_earlier_runs, task_id, task.get("work_began_at"))
    route_no = await asyncio.to_thread(_last_route, task_id)
    pr_url = task.get("pr_url") or ""
    if not pr_url or code_hosts.is_local(task["repo"]):
        if task.get("resume") != failures.GOES_ON:
            return ResumeState(attempts=attempts, route_no=route_no)
        last_run, last_by = last_coding_run(current)
        return ResumeState(attempts=attempts, last_run=last_run, last_by=last_by, route_no=route_no)
    try:
        repo, number = code_hosts.pr_number(pr_url)
        pull = await code_hosts.of().pull_request(repo, number)
    except code_hosts.CodeHostError as err:
        raise ApplicationError(str(err), type="CodeHostError", non_retryable=not err.retryable) from err
    state = "merged" if pull.get("merged") else str(pull.get("state") or "")
    published = PublishResult(
        branch=str(pull.get("head", {}).get("ref", "")),
        base=str(pull.get("base", {}).get("ref", "")),
        commit=str(pull.get("head", {}).get("sha", "")),
        files=[],
        pr_url=pr_url,
        created=False,
    )
    clean_head, clean = await asyncio.to_thread(last_clean_review, task_id)
    authored = _authored(attempts)
    return ResumeState(
        pr_state=state,
        published=published,
        author=author_of(attempts),
        author_tier=(authored.tier or "") if authored is not None else "",
        tiers=await asyncio.to_thread(_tiers),
        attempts=attempts,
        clean_head=clean_head,
        clean=clean,
        route_no=route_no,
    )
