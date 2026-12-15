"""The goal loop's intake: turn a goal's labeled issues into tasks, and release tasks whose dependencies closed.

For each active goal, a sweep lists the open issues with the goal's label in
each of its repos. An issue the planner has not seen becomes a task through
the Task API, with `external_ref` `github:<owner>/<repo>#<number>`, the
issue's text, its `## Acceptance checks` (else the repo registry's default
checks), and the open issues it depends on. The task service starts a task
with open dependencies in `blocked`. A sweep also records issues that closed,
and moves a blocked task to `queued` once every issue it depends on is
closed. An issue already in another goal stays there.

Before an issue becomes a task it is sized, once, when the sweep first sees
it (sizing.py): one cheap model call, recorded as `issue_sized`. A large
issue is held instead, its link's held_reason saying why with the suggested
split, until an operator runs it anyway or splits it; so is one missing
acceptance checks, paths or a testable outcome when its goal sets
strict_issues, and otherwise that one runs with the gap on its card: one with
no acceptance checks, its own or the repo's defaults, runs with none, and its
run asks the agent to run the repo's tests. With sizing off, an issue with no
checks is refused, as before sizing, and looked at again on every sweep, so
adding the checks is all it takes. An issue whose first sizing call fails
waits, with no task, for the next sweep to size it again. A held issue
edited since its sizing is sized again, unless an operator split it: a split
issue stays held, saying what it was split into, until it is closed or run
anyway. The size is stored on the task
as its complexity, and the task's spend limit is its issue's own `Spend
limit:` line, else the task policy's limit for its size.

Each sweep refreshes
the title and labels it keeps of every issue it holds that has a task, open
or closed, so costs by label follow a relabel.

An issue closed by someone else's pull request, or by hand, has no work
left: a sweep cancels its task when the task has not opened a pull request
of its own (queued, blocked, or running with none), so the goal never pays
to redo finished work and the task frees its repo area.

A sweep also watches the pull request of each of the goal's tasks that ended
`ready` or `review_unresolved`, which no RunTask workflow watches any more. It
reads the pull request and its head commit's checks from GitHub, records each
change as an event (`pull_request_checks` once a new head commit's checks
settle, and again when a re-run there ends another way, `pull_request_merged`,
`pull_request_closed`) with the event id the
workflow uses for the same fact, so the fact is recorded once whoever sees it,
and reports a merge to the task service as `closed` and a close without
merging as `canceled`. It reads too the pull request of each of the goal's
`canceled` tasks that left one open, which nothing else watches: an operator
can cancel a task and merge or close its pull request by hand later. Its end
is recorded the same way, once for each pull request, and the task stays
canceled, so costs by outcome see it (cost_facts.py). A task reopened or
started over has a second pull request, whose end is its own.

Last, a sweep checks whether the goal is met: it has held at least one issue,
every issue it holds is closed, its label has no open issue it could take in,
and none of its tasks is queued, blocked, running or waiting on an operator.
A met goal moves to `met` and the planner emits `goal_met`. Only an `active`
goal is checked, so a paused goal, and one saved without starting, is left
alone.

A goal with a label watch (watch.py) is swept without reading its label: it
takes in the issues the watch added to it, as issues added by ref are taken
in. It is never met while it watches. Once it stops watching it is met when
its work ends, with no look at its label.

A goal with a budget then has its spend looked at (budget_api.check): the
spend is saved on the goal, `goal_budget_reached` is recorded the first time
it reaches the budget (each month, for a goal that watches a label), and a
`block` goal moves to `budget_exhausted` at its blocking line. A
`budget_exhausted` goal is swept like an active one, so its pull requests are
still watched and it returns to `active` once its line is above what it has
spent.

The planner runs a sweep on every active goal every MH_PLANNER_SWEEP_SECONDS,
and right after a goal first starts: when it is created, or on its first
resume when it was saved without starting. Webhooks make it immediate later.

A watching goal's sweep reads from the tracker only the issues that are open or whose task has not ended. Its
follow-up refreshes the closed issues whose task ended, and does no more. A watching goal that is paused,
stalled or canceled has no sweep, so it gets the full follow-up below.

A goal no sweep covers any more, met, canceled, paused or stalled, is
followed up every FOLLOW_UP_SECONDS instead (follow_up_goal): the title and
labels of each issue it holds that has a task are refreshed, and its canceled
tasks' pull requests watched for their end, so costs by label and by outcome
stay true after the goal ends. It also records each issue the goal holds as
open that has closed (refresh_states), which the planner does too when the
goal's page is read, so the goal's record of its issues does not stop at its
last sweep. It takes in nothing and changes no task. The
canceled tasks of no goal, which no goal's sweep lists, have their pull
requests watched as often (follow_up_goalless).
"""

import asyncio
import logging
from dataclasses import dataclass, field, replace
from typing import Any

from meta_harness import db, errors, goal_repos, outside
from meta_harness.config import store as config_store
from meta_harness.events.client import stable_event_id
from meta_harness.trackers import jira
from meta_harness.trackers.base import TODO, TrackerError
from meta_harness.health import store as health_store
from meta_harness.planner import (
    person_steps,
    aside,
    budget_api,
    copies,
    cost_facts,
    covered,
    epics,
    goal_moves,
    intake,
    issue_repo,
    later_work,
    planning,
    repo_pick,
    repos,
    sizing,
    ready,
    splits,
    store,
    tracker_progress,
    tracker_replies,
    watch,
)
from meta_harness.planner.tracker import Issue, Tracker, outside_author, task_text
from meta_harness import code_hosts
from meta_harness.code_hosts import CodeHostError, PullRequest
from meta_harness.run_service import base_failures
from meta_harness.run_service.events import CHECKS_VERSION, checks_id, checks_payload
from meta_harness.scheduler.admission import AT_PULL_REQUEST
from meta_harness.supervisor import pulls
from meta_harness.tasks.client import TaskApiError, TaskClient
from meta_harness import shown, work
from meta_harness.events.client import Events

TASK_TYPES = {"bug", "feature", "refactor", "dependency", "test", "security", "docs"}
# The goals no sweep covers, which a follow-up looks at instead, and how often.
# A watching goal in one of these has a timed sweep, which leaves out its ended closed issues.
SWEPT_WATCHING_STATUSES = ("active", "budget_exhausted")
FOLLOWED_UP_STATUSES = ["met", "canceled", "paused", "stalled"]
FOLLOW_UP_SECONDS = 3600.0

log = logging.getLogger("meta_harness.planner")


@dataclass
class SweepResult:
    goal_id: str
    joined: list[str] = field(default_factory=list)
    refused: list[str] = field(default_factory=list)
    # Issues held for an operator instead of made tasks: sized large, or missing what a strict goal asks for.
    held: list[str] = field(default_factory=list)
    # Issues left where they are, in another status than their project asks for (ready.py).
    waiting: list[str] = field(default_factory=list)
    # Held issues the planner split itself after the sweep (auto_split.py).
    split: list[str] = field(default_factory=list)
    # Issues the goal's approved plan does not cover: each is planned before it runs (no-plan-no-start.md).
    unplanned: list[str] = field(default_factory=list)
    closed: list[str] = field(default_factory=list)
    unblocked: list[str] = field(default_factory=list)
    # Task ids canceled because their issue was closed with their work not yet published.
    stale: list[str] = field(default_factory=list)
    # Task ids whose pull request the sweep found merged, or closed without merging.
    merged: list[str] = field(default_factory=list)
    canceled: list[str] = field(default_factory=list)
    # Task ids, canceled with their pull request open, whose pull request the sweep found merged or closed.
    ended: list[str] = field(default_factory=list)
    errors: list[str] = field(default_factory=list)
    # The goal's tasks have ended and its plan names later work: that is planned now, and the goal is not met
    # (later_work.py).
    later_due: bool = False
    # Refs whose tracker was told how their task is going (tracker_progress.py).
    told: list[str] = field(default_factory=list)
    # Refs whose tracker was given, in a comment, the reason the issue was not started (tracker_replies.py).
    replied: list[str] = field(default_factory=list)
    # Task ids of open issues whose task was canceled, sent back to the queue.
    retaken: list[str] = field(default_factory=list)
    # Refs of the issues filed for merged pull requests' follow-up findings (follow_ups.py).
    follow_ups: list[str] = field(default_factory=list)
    # Task ids ended because the parts their issue was split into did its work (covered.py).
    covered: list[str] = field(default_factory=list)
    met: bool = False


def task_type_for(issue: Issue) -> str:
    for label in issue.labels:
        kind = label.removeprefix("type:")
        if label.startswith("type:") and kind in TASK_TYPES:
            return kind
    return "bug"


async def sweep_goal(
    goal: dict,
    tracker: Tracker,
    tasks: TaskClient,
    events: Events,
    host: code_hosts.CodeHost | None = None,
    sizer: sizing.Sizer | None = None,
) -> SweepResult:
    """One sweep of a goal, as the module says. sizer sizes each issue before it becomes a task; None: none is
    sized, and every issue runs as it did before sizing."""
    work.current().acting(goal.get("acts_as")).begin()
    # The goal's tracker, for its repos and what it told the tracker (its Jira project): every call below is its.
    tracker = goal_tracker(tracker, goal)
    result = SweepResult(goal["id"])
    seen: set[str] = set()
    for repo in goal["repos"]:
        try:
            # A goal with no label lists none by label: listing with no label would list every open issue in
            # the repo. It takes the issues an operator added by ref, and those assigned to the meta-harness
            # in the tracker when the goal asked for them.
            # A goal with a watch lists none by label either: the watch adds its label's issues to it.
            by_label = goal["label"] and not goal.get("watch")
            issues = await tracker.list_open(repo, goal["label"]) if by_label else []
            issues = await epics.without([*issues, *await tracker.list_assigned(repo)])
        except TrackerError as err:
            result.errors.append(f"{repo}: {err}")
            continue
        for issue in issues:
            if issue.ref in seen:
                continue
            seen.add(issue.ref)
            await _take_in(goal, issue, tracker, tasks, events, result, sizer)
    await _take_in_added(goal, seen, tracker, tasks, events, result, sizer)
    await _watch_pull_requests(goal, tasks, events, host or code_hosts.of(), result)
    await _watch_canceled_pull_requests(goal, tasks, events, host or code_hosts.of(), result)
    await _record_closed(goal, seen, tracker, events, result, tasks)
    await _cancel_for_closed_issues(goal, tasks, result)
    await _release_unblocked(goal, tracker, tasks, events, result)
    # Before the replies: an issue held for a person is told the step there.
    await _hold_for_people(goal, tracker, tasks, result)
    result.replied = await tracker_replies.write(goal, tracker, result.errors)
    # Before the goal is looked at for being met: for a tracker that is told, done is what closes an issue.
    # With the events, a started task's issue with no assignee is assigned too.
    result.told = await tracker_progress.write(goal, goal_tracker(tracker, goal), tasks, result.errors, events)
    # A split issue's own failed task ends when its parts did its work, and the issue is its parts' again.
    result.covered = await covered.end_covered(await asyncio.to_thread(_links, goal["id"]), tasks, result.errors)
    # A split issue whose parts are all done is closed, with a comment: it needs nothing from anyone.
    replaced = await splits.close_done(tracker, await asyncio.to_thread(_links, goal["id"]), goal, events)
    if result.told or replaced:
        # Telling a tracker done is what closed those issues, so their closing is recorded now, not a sweep
        # later: a goal whose last task just merged is met in this sweep.
        await _record_closed(goal, seen - set(result.told) - set(replaced), tracker, events, result, tasks)
    await _note_set_aside(goal, tasks, events, result)
    # A goal with an issue its plan has not decided on yet is not met: the plan decides on it first.
    if not result.errors and not result.unplanned:
        await _complete_if_met(goal, tracker, tasks, events, result)
    try:
        await budget_api.check(goal, tasks, events)
    except Exception as err:  # noqa: BLE001 - an unreadable spend is this sweep's error; the next one looks again
        result.errors.append(f"{goal['id']}: could not check the budget: {err}")
    return result


async def follow_up_goal(
    goal: dict, tracker: Tracker, tasks: TaskClient, events: Events, host: code_hosts.CodeHost | None = None
) -> SweepResult:
    """For a goal no sweep covers any more: refresh the title and labels of each issue it holds that has a
    task, record each open one that has closed, and record the end of each pull request its canceled tasks
    left open. A tracker that is told how tasks go is told what changed. Nothing is taken in, and no task or
    goal changes status."""
    work.current().acting(goal.get("acts_as")).begin()
    tracker = goal_tracker(tracker, goal)
    result = SweepResult(goal["id"])
    if watch.watching(goal) and goal["status"] in SWEPT_WATCHING_STATUSES:
        # Its sweep reads the issues that are open or whose task has not ended: this reads the rest.
        await _follow_up_ended(goal, tracker, tasks, result)
        return result
    for link in await asyncio.to_thread(_links, goal["id"]):
        if not link["task_id"]:
            continue
        try:
            issue = await tracker.read(link["ref"])
        except (TrackerError, ValueError) as err:
            # One that cannot be read keeps the labels it had.
            result.errors.append(f"{link['ref']}: {err}")
            continue
        await _refresh(link, issue)
    # A task that ended after its goal did (a merge, a cancel) is still told to its issue's tracker.
    result.told = await tracker_progress.write(goal, goal_tracker(tracker, goal), tasks, result.errors)
    # A met goal is not swept, so a split issue whose close was refused is retried here; refresh_states
    # records the close once the tracker shows it.
    await splits.close_done(tracker, await asyncio.to_thread(_links, goal["id"]), goal, events)
    result.errors.extend(await refresh_states(goal, tracker, events, result))
    await _watch_canceled_pull_requests(goal, tasks, events, host or code_hosts.of(), result)
    await epics.close(goal, tracker, result.errors)
    return result


async def refresh_states(goal: dict, tracker: Tracker, events: Events, result: SweepResult | None = None) -> list[str]:
    """Record each issue the goal holds as open that has closed on the tracker, as a sweep would, for a goal
    no sweep covers: without it the goal's record keeps the state its last sweep saw, and its page shows a
    closed issue as open. Returns what could not be read; those keep the state they had."""
    tracker = goal_tracker(tracker, goal)
    errors: list[str] = []
    for link in await asyncio.to_thread(_links, goal["id"]):
        if link["state"] != "open":
            continue
        try:
            issue = await tracker.read(link["ref"])
        except (TrackerError, ValueError) as err:
            errors.append(f"{link['ref']}: {err}")
            continue
        if issue.state != "closed":
            continue
        if await _closed(link, events) and result is not None:
            result.closed.append(link["ref"])
    return errors


async def _closed(link: dict, events: Events) -> bool:
    """Records that an issue the goal held as open has closed: its link's state, and an `issue_closed` event.
    Returns False, recording nothing, when another pass recorded the close first. The event's id holds when
    the link closed, so a close after the issue was opened again is a new event and not a copy of the first."""
    closed_at = await asyncio.to_thread(_close_link, link["ref"])
    if not closed_at:
        return False
    events.emit(
        "issue_closed",
        {"ref": link["ref"]},
        task_id=link["task_id"],
        actor="planner",
        event_id=stable_event_id("issue_closed", link["ref"], since=closed_at),
    )
    return True


# Why a task ended when a person closed its pull request: a task with this reason is not taken up again. One
# definition, with how a merge ends a task (supervisor/pulls.py end_of).
PULL_REQUEST_CLOSED_REASON = pulls.CLOSED_REASON
# Why a task ended when its goal was canceled: each task's task_status_changed carries it.
GOAL_CANCELED_REASON = "its goal was canceled"
# A task that ended with its pull request possibly still open: its end is recorded when a person merges or
# closes it. A task parked with one (admission.AT_PULL_REQUEST) is watched by an active goal's sweep, and by the
# follow-up of a goal no sweep covers.
ENDED_WITH_PULL_REQUEST = ["canceled", "failed"]


async def cancel_goal_tasks(goal: dict, tasks: TaskClient, who: str) -> dict[str, list[str]]:
    """End a canceled goal's work by the rule its cancel dialog counts (goal_moves.on_cancel): cancel each task
    that has not started, and ask each running one to stop, as a task cancel does, whether it has a pull request
    or not. A task that holds a pull request and does not run is left as it is: the pull request stays open on
    the code host. Returns the task ids by what was done: canceled, stopping, left (a pull request open), and
    errors for those the task service refused."""
    done: dict[str, list[str]] = {"canceled": [], "stopping": [], "left": [], "errors": []}
    try:
        # Read whatever their status, and picked from after: a task that changed status between two pages of
        # a list by status would move the rest, and one could be missed.
        every = await asyncio.to_thread(tasks.list, None, goal["id"], None)
    except TaskApiError as err:
        done["errors"].append(f"{goal['id']}: {err}")
        return done
    for task in every:
        fate = goal_moves.on_cancel(task)
        if fate is None:
            continue
        if fate == "left":
            done["left"].append(task["id"])
            continue
        if task.get("cancel_requested"):
            done["stopping"].append(task["id"])
            continue
        try:
            ended = await asyncio.to_thread(tasks.cancel, task["id"], GOAL_CANCELED_REASON, who)
        except TaskApiError as err:
            done["errors"].append(f"{task['id']}: {err}")
            continue
        done["canceled" if ended["status"] == "canceled" else "stopping"].append(task["id"])
    return done


def issues_done(links: list[dict], goal: dict | None = None) -> bool:
    """Whether a goal's issues are all closed, a split one counting as closed once its parts are, whatever its
    tracker could do with it. One the goal goes on without is not counted: for its status (ready.set_aside),
    or set aside (aside.py). A goal that never held an issue it works on waits for its first one, and one that
    got nothing done is not done, whatever it set aside."""
    by_ref = {link["ref"]: link for link in links}
    counted = [link for link in links if not ready.set_aside(link, goal or {}) and not link.get("set_aside")]
    return bool(counted) and all(link["state"] == "closed" or splits.replaced_done(link, by_ref) for link in counted)


async def _note_set_aside(goal: dict, tasks: TaskClient, events: Events, result: SweepResult) -> None:
    """Keep what the goal goes on without, as its tasks and its holds stand now (aside.py)."""
    links = await asyncio.to_thread(_links, goal["id"])
    if goal["status"] != "active" or not (aside.asks_nobody(goal) or any(k.get("set_aside") for k in links)):
        return
    try:
        found = await asyncio.to_thread(tasks.list, None, goal["id"], None)
    except TaskApiError as err:
        result.errors.append(f"{goal['id']}: {err}")
        return
    await asyncio.to_thread(aside.note, goal, links, found, events)


async def _complete_if_met(goal: dict, tracker: Tracker, tasks: TaskClient, events: Events, result: SweepResult):
    """Move an active goal to met once every issue it holds is closed and none of its tasks has work left. A
    goal that watches its label is never met while it watches. One that stopped watching before any issue came
    holds none, and is met once none of its tasks has work left: no issue will ever come to it. A goal whose
    plan names later work is not met either: the result says that work is due (later_work.py)."""
    if watch.watching(goal):
        return
    links = await asyncio.to_thread(_links, goal["id"])
    stopped_empty = bool(goal.get("watch")) and not links
    if goal["status"] != "active" or not (stopped_empty or issues_done(links, goal)):
        return
    left = {link["task_id"] for link in links if link.get("set_aside") and link.get("task_id")}
    try:
        unfinished = await asyncio.to_thread(tasks.list, list(shown.NOT_OVER), goal["id"], None if left else 1)
    except TaskApiError as err:
        result.errors.append(f"{goal['id']}: {err}")
        return
    if any(task["id"] not in left or task["status"] not in aside.STOPPED for task in unfinished):
        return
    # The label may have picked up an issue since the sweep listed it: look once more before closing the goal.
    # A goal that stopped watching ends with what it holds.
    by_ref = {link["ref"]: link for link in links}
    for repo in goal["repos"] if goal["label"] and not goal.get("watch") else []:
        try:
            issues = await epics.without(await goal_tracker(tracker, goal).list_open(repo, goal["label"]))
        except TrackerError as err:
            result.errors.append(f"{repo}: {err}")
            return
        for issue in issues:
            existing = await asyncio.to_thread(_link, issue.ref)
            mine = existing is not None and existing["goal_id"] == goal["id"]
            # A split issue whose parts are all closed is done, even if the tracker would not close it.
            if mine and existing is not None and splits.replaced_done(existing, by_ref):
                continue
            if mine and existing is not None and (ready.set_aside(existing, goal) or existing.get("set_aside")):
                continue
            removed = existing is not None and bool(existing.get("dropped"))
            # An open issue this goal holds, or one it could take in, keeps it open. One an operator removed
            # from this goal does not: the goal never takes it again. One another goal removed is free to take.
            if existing is None or (mine and not removed) or (removed and not mine):
                return
    if await asyncio.to_thread(later_work.waits, goal):
        result.later_due = True
        return
    met, changed = await asyncio.to_thread(_complete, goal["id"])
    if not changed:
        return
    goal_moves.record_change(events, met, changed, "planner")
    reason = "every issue it holds is closed and none of its tasks has work left"
    if stopped_empty:
        reason = "it stopped watching its label before any issue came"
    if count := sum(1 for link in links if link.get("set_aside")):
        reason = f"it finished what it could and set {count} issue{'s' if count != 1 else ''} aside"
    events.emit(
        "goal_met",
        {"goal_id": goal["id"], "reason": reason},
        actor="planner",
        tags={"goal_id": goal["id"]},
        event_id=stable_event_id("goal_met", goal["id"], met["closed_at"]),
    )
    goal["status"] = met["status"]
    result.met = True
    await epics.close(goal, goal_tracker(tracker, goal), result.errors)


async def _take_in_added(
    goal: dict,
    seen: set[str],
    tracker: Tracker,
    tasks: TaskClient,
    events: Events,
    result: SweepResult,
    sizer: sizing.Sizer | None = None,
):
    """Take in the issues an operator added to the goal by ref, or its label watch did, which its label did not
    list. One in a repo the goal no longer names makes no task there. One whose tracker cannot tell its repo
    works in the repo Muxxy gave it, as any issue does (_take_in_one). One that has closed is left to `_record_closed`, which records the close, so a reopen later finds it closed
    (store.reopen_link)."""
    names = {name.lower() for name in goal["repos"]}
    for link in await asyncio.to_thread(_links, goal["id"]):
        # A refused issue is read again each sweep: it may have been given its acceptance checks since.
        if link["task_id"] or link["state"] != "open" or link["ref"] in seen:
            continue
        if link["repo"].lower() not in names:
            continue
        try:
            issue = await tracker.read(link["ref"])
        except (TrackerError, ValueError) as err:
            result.errors.append(f"{link['ref']}: {err}")
            continue
        if issue.state == "open":
            seen.add(issue.ref)
            await _take_in(goal, issue, tracker, tasks, events, result, sizer)


async def _take_in(
    goal: dict,
    issue: Issue,
    tracker: Tracker,
    tasks: TaskClient,
    events: Events,
    result: SweepResult,
    sizer: sizing.Sizer | None = None,
):
    """Take one issue into the goal, or hold it saying why. What its work is, is then kept on its link, so a
    copy of it that turns up later, or later in this same sweep, is told from it (copies.py)."""
    try:
        await _take_in_one(goal, issue, tracker, tasks, events, result, sizer)
    finally:
        if content := copies.content_hash(issue.title[:300], issue.body):
            await asyncio.to_thread(_set_content, issue.ref, goal["id"], content)


# Why an issue is in a repo when the model that chose it gave no reason: a link with no reason reads as one Muxxy
# gave no repo (issue_repo.given).
FOUND_BY_MUXXY = "Muxxy chose this repo for the issue."


def _candidates(goal: dict) -> list[str]:
    """The repos an issue of the goal may be placed in: the goal's own first, then the rest of the repo registry."""
    mine = [str(name) for name in goal.get("repos") or []]
    have = {name.lower() for name in mine}
    return mine + [name for name in repos.registry() if name.lower() not in have]


def _finds_repo(goal: dict, issue: Issue) -> bool:
    """Whether the goal has Muxxy choose the repo of this issue when it names none: a Jira goal's setting, with
    more than one repo to choose among."""
    if not issue.ref.startswith(f"{jira.SCHEME}:") or not jira.finds_repo(goal.get("tracker_settings") or {}):
        return False
    return len(_candidates(goal)) > 1


def _asks(goal: dict, issue: Issue, existing: dict | None) -> bool:
    """Whether Muxxy is asked for this issue's repo now: the goal has it find repos, and the issue is not already
    held for its repo. One held so was asked, or named a repo the goal lacks: only its own text lifts that hold."""
    return _finds_repo(goal, issue) and (existing or {}).get("held_kind") != store.NO_REPO


def _join(goal_id: str, repo: str) -> tuple[dict, dict]:
    """Add a repo to the goal's repos, as the label watch does for a repo it places an issue in."""
    with db.session(autocommit=True) as conn, conn.transaction():
        now = store.get(conn, goal_id)
        if repo.lower() in {name.lower() for name in now["repos"]}:
            return now, {}
        return store.update(conn, goal_id, repos=[*now["repos"], repo])


async def find_repo(
    goal: dict,
    issue: Issue,
    existing: dict | None,
    events: Events,
    title: str | None = None,
    labels: list[str] | None = None,
) -> str | None:
    """The repo Muxxy chooses for an issue that names none, kept on the issue's link with why. It chooses among
    the goal's repos, weighed first, and the rest of the repo registry: one outside the goal joins the goal, in
    `goal` too, so the goal starts in the repos its person picked and gains the others its issues need. None when
    the goal does not ask for that, the issue was asked about before, or no repo fits. The sweep and the planner's
    read of a goal's issues both call it, so a plan is written with the repo in place.

    Raises:
        planning.PlanError: The model could not be asked.
    """
    if issue.repo or not _asks(goal, issue, existing):
        return None
    found = await repo_pick.place(goal, issue, [{"name": name} for name in _candidates(goal)])
    if found is None:
        return None
    if found[0].lower() not in {name.lower() for name in goal["repos"]}:
        saved, changed = await asyncio.to_thread(_join, goal["id"], found[0])
        goal_moves.record_change(events, saved, changed, "planner")
        goal["repos"] = list(saved["repos"])
    if not existing:
        await asyncio.to_thread(
            _save,
            issue.ref,
            goal["id"],
            found[0],
            "open",
            issue.depends_on,
            None,
            None,
            title if title is not None else issue.title[:300],
            labels if labels is not None else list(dict.fromkeys(issue.labels)),
        )
    await asyncio.to_thread(_give_repo, issue.ref, found[0], found[1] or FOUND_BY_MUXXY)
    return found[0]


def _hold_for_repo(goal_id: str, ref: str, repo: str, reason: str, not_in: list[str]) -> None:
    with db.session(autocommit=True) as conn:
        store.hold_for_repo(conn, goal_id, ref, repo, reason, not_in)


def _give_repo(ref: str, repo: str, reason: str) -> None:
    """Keep the repo Muxxy chose for an issue on its link, with why (issue_repo.given reads both)."""
    with db.session(autocommit=True) as conn:
        store.give_link_repo(conn, ref, repo, reason)


def _no_repo_reason(repos: list[str], issue: Issue) -> str:
    """Why an issue with none of the goal's repos waits, and what its owner can do. One that names a repo says
    which, so its owner knows to add that repo to the goal or fix the name."""
    listed = ", ".join(repos)
    named = jira.repos_named(issue.body, issue.labels)
    if not named:
        return (
            f"it names none of the goal's repos ({listed}): add a line `Repo: <owner/name>` to its description, or "
            "the label `repo:<name>`"
        )
    if len(jira.repos_matching(named[0], repos)) > 1:
        return f"it names the repo {named[0]}, which fits more than one of the goal's repos ({listed}): write it as owner/name"
    return f"it names the repo {named[0]}, which is not one of the goal's repos ({listed}): add it to the goal, or fix the name"


async def _take_in_one(
    goal: dict,
    issue: Issue,
    tracker: Tracker,
    tasks: TaskClient,
    events: Events,
    result: SweepResult,
    sizer: sizing.Sizer | None = None,
):
    existing = await asyncio.to_thread(_link, issue.ref)
    if existing and existing.get("dropped"):
        # An operator removed the issue from its goal. That goal never takes it in again by its label;
        # another goal takes it as an issue it has not seen.
        if existing["goal_id"] == goal["id"]:
            return
        await asyncio.to_thread(_forget_link, issue.ref)
        existing = None
    title = issue.title[:300]
    labels = list(dict.fromkeys(issue.labels))
    if existing and existing["goal_id"] == goal["id"] and existing.get("title") != title:
        await asyncio.to_thread(_set_title, issue.ref, title)
    if existing and existing["goal_id"] == goal["id"] and existing.get("labels") != labels:
        await asyncio.to_thread(_set_labels, issue.ref, labels)
    if existing and existing["goal_id"] != goal["id"]:
        # An open goal's issue is that goal's. One held by a goal that was canceled or met is free: nothing
        # will move it there, and its label is this goal's now.
        if not await asyncio.to_thread(_release_from_ended_goal, issue.ref):
            return
        existing = None
    if existing and existing.get("held_kind") == person_steps.HOLD and not existing["task_id"]:
        # The plan left it for a person: it stays held with their step until they close it.
        result.held.append(issue.ref)
        return
    # An issue whose tracker cannot tell its repo works in the repo Muxxy gave it, which its link holds with the
    # reason: the label watch placed it (label_watch.py), or a change of the goal's repos did (issue_repo.py).
    # Holding it again for its repo would ask the goal's owner what Muxxy already decided.
    if not issue.repo and (given := issue_repo.given(existing, goal["repos"])):
        issue = replace(issue, repo=given)
    # An outsider's issue an operator let run is run as they read it. Its author can edit it afterwards: then
    # it waits to be read again, and no task is made, made over or split from the new text.
    if existing and not await still_as_read(issue, existing):
        reason = (
            f"{issue.author or 'its author'}, who has no write access to {issue.repo}, changed it after an "
            "operator read it. Read the issue again, including its raw text, then press Run as written"
        )
        if reason != existing.get("held_reason"):
            await asyncio.to_thread(_hold, issue.ref, reason, "reread")
        result.held.append(issue.ref)
        return
    if existing and existing["task_id"]:
        await _retake(existing["task_id"], goal, issue, tasks, result, existing.get("split_undone"))
        return
    if existing and existing.get("split_into") is not None and not existing.get("run_anyway"):
        # Split by an operator: it stays held, saying what it was split into, and is neither sized nor split again.
        result.held.append(issue.ref)
        return
    # An issue held for its repo keeps the goal's first repo on its link as a stand-in. The repo the tracker gives
    # it now may be a default too: Jira gives an issue that names no repo, in a goal with one, that repo
    # (jira.repo_for), and a pick the label watch never used is no repo the issue named. Only its own text lifts
    # the hold here, and its link moves to the repo it names (store.place_link). Muxxy never guesses where work
    # runs.
    if issue.repo and (existing or {}).get("held_kind") == store.NO_REPO:
        named = jira.repo_named(goal["repos"], issue.body, issue.labels)
        if not named or not await asyncio.to_thread(_place, issue.ref, goal["id"], named):
            result.held.append(issue.ref)
            return
        existing, issue = await asyncio.to_thread(_link, issue.ref), replace(issue, repo=named)
    # A goal may have Muxxy choose, among its repos, the repo of an issue that names none (find_repo).
    if not issue.repo and _asks(goal, issue, existing):
        try:
            placed = await find_repo(goal, issue, existing, events, title, labels)
        except planning.PlanError as err:
            # Not held: the next sweep asks again.
            result.errors.append(str(err))
            result.held.append(issue.ref)
            return
        if placed is None:
            # None of the goal's repos fits it. Held as an issue a plan found in none of them is (issue_repo.py):
            # every repo of the goal is ruled out for it, so its reason stands and it is not asked about again.
            reason = (
                "Muxxy found no repository that fits it, among the goal's and the others listed under Repos: add a "
                "line `Repo: <owner/name>` to its description, or the label `repo:<name>`"
            )
            await asyncio.to_thread(
                _hold_for_repo, goal["id"], issue.ref, goal_repos.item_repo(goal["repos"]), reason, _candidates(goal)
            )
            result.held.append(issue.ref)
            return
        else:
            existing, issue = await asyncio.to_thread(_link, issue.ref), replace(issue, repo=placed)
    # Each issue needs a repo its work is done in, where the tracker does not say by itself (a Jira project is not
    # a repo's): one its text names among the goal's, or the goal's one repo when its text names none.
    if not issue.repo:
        reason = _no_repo_reason(goal["repos"], issue)
        # A watching goal's label watch holds an issue for its repo with a reason of its own, which says what the
        # owner can push to (label_watch._place). That reason stays: the sweep's, written over it each turn,
        # would change what the goal's page and the tracker say back and forth.
        kept = watch.watching(goal) and (existing or {}).get("held_kind") == store.NO_REPO
        # So does a plan's finding that its code is in none of the goal's repos (issue_repo.hold): naming one of
        # them in the issue, which the sweep's reason asks for, would not be true.
        kept = kept or issue_repo.elsewhere(existing, goal["repos"])
        if not existing:
            await asyncio.to_thread(
                _save,
                issue.ref,
                goal["id"],
                goal_repos.item_repo(goal["repos"]),
                "open",
                issue.depends_on,
                None,
                None,
                title,
                labels,
            )
        if not kept and reason != (existing or {}).get("held_reason"):
            await asyncio.to_thread(_hold, issue.ref, reason, store.NO_REPO)
        result.held.append(issue.ref)
        return
    # An outsider's issue waits for an operator to read it: anyone may open an issue, and its text becomes an
    # agent's instructions. One an operator picked by ref, or ran anyway, has been read.
    if outside_author(issue) and not (existing or {}).get("run_anyway") and not (existing or {}).get("picked"):
        reason = (
            f"opened by {issue.author or 'someone'}, who has no write access to {issue.repo}: read the issue, "
            "including its raw text, then press Run as written"
        )
        if not existing:
            await asyncio.to_thread(
                _save, issue.ref, goal["id"], issue.repo, "open", issue.depends_on, None, None, title, labels
            )
        if reason != (existing or {}).get("held_reason"):
            await asyncio.to_thread(_hold, issue.ref, reason, "outsider")
        result.held.append(issue.ref)
        return
    # An issue in another status than its project asks for stays where it is, until it is in that status or the
    # goal's owner includes it. After the look at who wrote it: a choice about its status never stands for that.
    part = bool(issue.awaits_status) and await asyncio.to_thread(_split_part, goal["id"], issue.ref)
    if ready.waits(issue, existing, part):
        if not existing:
            await asyncio.to_thread(
                _save, issue.ref, goal["id"], issue.repo, "open", issue.depends_on, None, None, title, labels
            )
        seen = (issue.status, issue.awaits_status)
        if seen != ((existing or {}).get("tracker_status"), (existing or {}).get("awaits_status")):
            await asyncio.to_thread(_set_status, issue.ref, goal["id"], *seen)
        if (existing or {}).get("held_reason"):
            # What held it before is looked at again once its status is settled.
            await asyncio.to_thread(_hold, issue.ref, None)
        result.waiting.append(issue.ref)
        return
    # A part may have been seen before its split was recorded, and kept as one that waits.
    if (part or not issue.awaits_status) and (existing or {}).get("awaits_status"):
        await asyncio.to_thread(_set_status, issue.ref, goal["id"], None, None)
    # An issue that changes a workflow file runs only where the goal's access may push one: without it the task
    # would run to the end and fail at the push. No answer lifts this hold. The access it names does, at the next
    # sweep. A person still approves the change itself before it is pushed (tasks/workflow_changes.py).
    # The push asks the same rule (code_hosts.workflow_files): a local action needs no such permission.
    workflow_files = code_hosts.workflow_files(issue.paths)
    try:
        refused = await code_hosts.of().why_no_workflows(issue.repo) if workflow_files else ""
        unread = None
    except code_hosts.CodeHostError as err:
        # The code host did not answer: nothing says the access is missing, so no person is asked for it. The
        # issue waits on the system that did not answer, and the next sweep asks again (outside.py).
        unread = outside.classify(err) or outside.BY_ID["github_api"]
        outside.gave_up(unread, str(err))
        refused = f"whether Muxxy may change a workflow file here could not be read yet ({err})"
    if refused:
        reason = (
            f"it changes {', '.join(workflow_files[:3])}, and {refused}"
            if unread is not None
            else (
                f"it changes {', '.join(workflow_files[:3])}, and Muxxy may not change a workflow file: {refused}. "
                "Or take the workflow file out of its Paths if the rest stands without it"
            )
        )
        if not existing:
            await asyncio.to_thread(
                _save, issue.ref, goal["id"], issue.repo, "open", issue.depends_on, None, None, title, labels
            )
        if reason != (existing or {}).get("held_reason"):
            if unread is not None:
                await asyncio.to_thread(_hold, issue.ref, reason, "outside", system=unread.id)
            else:
                await asyncio.to_thread(_hold, issue.ref, reason, "access")
        result.held.append(issue.ref)
        return
    # An issue that is the same work as one the goal already took in is a copy: built too, it is the same change
    # made twice, and the second conflicts with the first. Run anyway takes it in, for the rare pair that is
    # meant.
    content = copies.content_hash(title, issue.body)
    original = await asyncio.to_thread(_earlier_copy, goal["id"], issue.ref, content) if content else None
    if original and not (existing or {}).get("run_anyway"):
        if not existing:
            await asyncio.to_thread(
                _save, issue.ref, goal["id"], issue.repo, "open", issue.depends_on, None, None, title, labels
            )
        reason = (
            f"it is the same work as {splits.short(original)}, which this goal already has: the same title, from "
            "the same plan or with the same text. Remove this copy from the goal, or press Run it too if both are meant"
        )
        if reason != (existing or {}).get("held_reason"):
            await asyncio.to_thread(_hold, issue.ref, reason, "copy")
        result.held.append(issue.ref)
        return
    # No plan, no start: a goal runs only what its approved plan decided on, or a part of such an issue
    # (docs/technical-design.md, "Creating a goal"). An issue that joins after the plan was approved (its label put on later,
    # assigned or picked later) is planned before it runs. A watching goal plans it by an intake, at every level
    # (intake.py). Any other goal that asks nobody plans again itself (service.sweep_one); any other asks its owner to.
    if not await asyncio.to_thread(_plan_covers, goal["id"], issue.ref):
        if intake.takes_in(goal):
            reason = intake.HELD
        elif aside.asks_nobody(goal):
            reason = "it joined the goal after its plan was approved. The goal is planned again to take it in"
        else:
            reason = "it joined the goal after its plan was approved, so the plan does not cover it. Press Plan again"
        if not existing:
            await asyncio.to_thread(
                _save, issue.ref, goal["id"], issue.repo, "open", issue.depends_on, None, None, title, labels
            )
        if reason != (existing or {}).get("held_reason"):
            await asyncio.to_thread(_hold, issue.ref, reason, "after_plan")
        result.held.append(issue.ref)
        result.unplanned.append(issue.ref)
        return
    # An issue refused before is looked at again each sweep, so one given its acceptance checks since, or
    # whose repo was given default checks, becomes a task without anyone dropping and adding it.
    # The repo's checks as the goal's owner set them, else the registry's (repos.settings).
    checks = issue.checks or repos.settings(issue.repo).default_checks
    found = await _size(goal, issue, existing, sizer, events, title, labels)
    if found is None:
        return
    size, sized = found
    was_held = (existing or {}).get("held_reason")
    # An issue its goal's approved plan took in is not held for its size or its gaps: the plan was the review. Nor
    # is a part of a split: it was cut to size already.
    if (
        not (existing or {}).get("run_anyway")
        and not (existing or {}).get("planned_at")
        and not splits.is_part(issue.body)
    ):
        held = sizing.hold_reason(size, sized, bool(goal.get("strict_issues")))
        if held and not await asyncio.to_thread(aside.runs_anyway, goal, issue.ref, aside.hold_kind(size)):
            if held != was_held:
                await asyncio.to_thread(_hold, issue.ref, held, aside.hold_kind(size))
            result.held.append(issue.ref)
            return
    if not checks and not size:
        # Unsized, with sizing off or failing, an issue with no checks is refused as it was before sizing. A sized
        # one runs with no checks and the gap on its card: the run asks its agent to run the repo's tests.
        reason = "the issue has no ## Acceptance checks and the repo registry names no default checks"
        if existing and existing.get("refused_reason") == reason:
            result.refused.append(issue.ref)
            return
        await asyncio.to_thread(
            _save, issue.ref, goal["id"], issue.repo, "open", issue.depends_on, None, reason, title, labels
        )
        events.emit(
            "issue_refused",
            {"ref": issue.ref, "reason": reason},
            actor="planner",
            tags={"goal_id": goal["id"]},
            event_id=stable_event_id("issue_refused", issue.ref),
        )
        result.refused.append(issue.ref)
        return
    # The issue's own limit, else the task policy's for its size; neither: the task has none, as before sizing.
    max_usd = sizing.issue_limit(issue.body) or await asyncio.to_thread(config_store.max_usd_for_size, size)
    # What it waits on: what its own text names, and what its goal's plan says.
    waits = list(dict.fromkeys([*issue.depends_on, *((existing or {}).get("plan_depends_on") or [])]))
    open_deps = [ref for ref in waits if await _is_open(ref, tracker)]
    # The link was read before the sizer's call: an operator may have split or removed the issue since, or another
    # goal taken it. Look again under the row's lock, so the original makes no task beside its smaller issues and
    # keeps the reason its split recorded, and a removed issue or another goal's makes none for this goal.
    # A sized issue has a link, as has one held before: if it is gone, the goal's repo was removed with it.
    released = await asyncio.to_thread(_release, issue.ref, goal["id"], bool(size or existing))
    if released == "split":
        result.held.append(issue.ref)
    if released != "released":
        return
    complexity = sizing.COMPLEXITY_FOR_SIZE.get(size or "")
    if await asyncio.to_thread(_strongest, issue.ref):
        # A second fix for a base runs on the strongest tier (base_fix.py).
        complexity = "high"
    optional: dict[str, Any] = {
        name: value for name, value in (("max_usd", max_usd), ("complexity", complexity)) if value
    }
    try:
        task = await new_task(
            tasks,
            goal,
            issue.ref,
            repo=issue.repo,
            task_type=task_type_for(issue),
            title=task_text(issue.title)[:300],
            # An issue whose split a person undid names the parts done already, so its task does not redo them.
            description=splits.with_done_parts(
                task_text(issue.body).strip() or task_text(issue.title), (existing or {}).get("split_undone")
            ),
            acceptance_checks=checks,
            depends_on=open_deps or None,
            paths=issue.paths or None,
            **optional,
        )
    except (TaskApiError, Unplanned) as err:
        result.errors.append(f"{issue.ref}: {err}")
        return
    # An operator may have removed the issue, or its repo from the goal, while the task was being made: the
    # link is saved only if the goal still covers the issue, and otherwise the task just made is canceled.
    if not await asyncio.to_thread(_bind, issue.ref, goal["id"], issue.repo, open_deps, task["id"], title, labels):
        try:
            await asyncio.to_thread(
                tasks.cancel, task["id"], "its goal stopped covering its issue while the task was being made", "planner"
            )
        except TaskApiError as err:
            result.errors.append(
                f"{issue.ref}: its goal no longer covers it, and its task {task['id']} could not be canceled: {err}"
            )
        return
    joined = {"ref": issue.ref, "goal_id": goal["id"], "depends_on": open_deps, "status": task["status"]}
    if size:
        joined |= {"size": size, "max_usd": max_usd}
    events.emit(
        "issue_joined",
        joined,
        task_id=task["id"],
        actor="planner",
        event_id=stable_event_id("issue_joined", issue.ref, goal["id"]),
    )
    result.joined.append(issue.ref)


class Unplanned(errors.Fault):
    """A task was to be made for an issue its goal's approved plan never decided on, or for a goal that is not
    active. No such task is made (docs/technical-design.md, "Creating a goal")."""


async def new_task(tasks: TaskClient, goal: dict, ref: str, ran_before: bool = False, **fields: Any) -> dict:
    """Makes the task for one of the goal's issues: the one way a goal's issue becomes a task. It refuses unless
    the goal is under way (active, or held for its budget) with an approved plan (store.started), and that plan
    decided on the issue or on the issue it is a part of (store.plan_covers). ran_before: the issue had a task,
    canceled since, so it was decided on already; a plan never decides on an issue with a task.
    `tests/planner/test_starting_work.py` fails code that makes a goal's task another way.

    Raises:
        Unplanned: The goal is not under way, or its plan does not cover the issue.
        TaskApiError: The Task API refused the task or did not answer.
    """
    if goal.get("status") not in ("active", "budget_exhausted") or store.started(goal) != "active":
        raise Unplanned(f"{ref}: goal {goal['id']} has no approved plan, so no task starts. Plan it first")
    if not ran_before and not await asyncio.to_thread(_plan_covers, goal["id"], ref):
        raise Unplanned(f"{ref}: goal {goal['id']}'s approved plan does not cover it. Plan the goal again")
    made = await asyncio.to_thread(
        tasks.create, external_ref=ref, goal_id=goal["id"], priority=goal["priority"], **fields
    )
    if goal.get("watch") and made.get("status") == "closed":
        # An issue the goal fixed that was opened again (label_watch.py): the task service answers with the
        # task it has, closed. Make it over from the issue as it is now, so its new pull request closes the issue
        # again and its earlier runs stay in its history.
        return await asyncio.to_thread(
            tasks.reopen,
            made["id"],
            {"external_ref": ref, "goal_id": goal["id"], "priority": goal["priority"], **fields},
        )
    return made


async def _hold_for_people(goal: dict, tracker: Tracker, tasks: TaskClient, result: SweepResult) -> None:
    """Hold for a person each open issue of the goal whose task closed because no change to the repository can do
    its work (run_service/shared.py NEEDS_PERSON), as a plan that left it for one holds it. Read from the goal's own
    links, whatever listed the issue: a System health goal has no label. A tracker told the task's progress moves
    the issue back to to-do, where it waits for the person."""
    links = [
        link
        for link in await asyncio.to_thread(_links, goal["id"])
        if link["task_id"] and link["state"] == "open" and not link.get("dropped")
    ]
    if not links:
        return
    try:
        closed = {task["id"]: task for task in await asyncio.to_thread(tasks.list, ["closed"], goal["id"], None)}
    except TaskApiError as err:
        result.errors.append(f"{goal['id']}: its closed tasks could not be read: {err}")
        return
    told = goal_tracker(tracker, goal)
    for link in links:
        task = closed.get(link["task_id"])
        if task is None or not person_steps.wanted(task.get("status_reason")):
            continue
        step, fix_at = person_steps.step(str(task["status_reason"]))
        if not await asyncio.to_thread(_ran_for_person, goal["id"], link["ref"], task["id"], step, fix_at):
            continue
        result.held.append(link["ref"])
        if not getattr(told, "writes_progress", False):
            continue
        try:
            await told.set_status(link["ref"], TODO)
        # The step is told either way; the status is only where the issue sits.
        except TrackerError as err:
            log.warning(
                "%s waits for a person, but its status could not be set back to to-do: %s",
                link["ref"],
                err,
                extra={"problem": "outside"},
            )


def _ran_for_person(goal_id: str, ref: str, task_id: str, step: str, fix_at: str | None) -> bool:
    """Hold the issue for a person: its task's run found the work is a step no code change takes. The goal's System
    health problem is setup from then on. False when it was held so already, or its link has another task now."""
    with db.session(autocommit=True) as conn:
        held = store.ran_for_person(conn, goal_id, ref, task_id, f"{person_steps.PREFIX} {step}", fix_at)
        if held:
            health_store.left_for_person(conn, ref, goal_id, fix_at)
        return held


async def _retake(
    task_id: str, goal: dict, issue: Issue, tasks: TaskClient, result: SweepResult, done: list[dict] | None = None
) -> None:
    """An open issue the goal still holds whose task was canceled goes back to work, so the goal does not wait
    on an issue nothing works on. Its task is submitted again as the issue is now, which makes the task over
    (the Task API's renew): an issue edited since its task was made runs from what it says today, and for this
    goal. Its size and spend limit stay. An operator who wants it left alone removes it from
    the goal instead (Remove from goal), which this sweep never takes in again. A failed task is not retaken:
    the supervisor retries a failure that was the system's, and any other is an operator's, since running it
    again unasked could fail the same way at the same cost. done: the parts of its undone split that were done
    already, which its brief names."""
    try:
        task = await asyncio.to_thread(tasks.get, task_id)
        if task["status"] != "canceled":
            return
        if task.get("stopped_by_switch"):
            # The kill switch stopped it, and lifting the switch is not a request to run it again. It waits for
            # a person's Retry, which Needs you and Get tasks moving offer.
            return
        if task.get("status_reason") == PULL_REQUEST_CLOSED_REASON:
            # A person closed its pull request without merging: that is a no to this work, not a task to run
            # again with a fresh spend limit. Retry on its page takes it up when they mean it to.
            return
        repo = issue.repo or task["repo"]
        registered = repos.settings(repo)
        await new_task(
            tasks,
            goal,
            issue.ref,
            ran_before=True,
            repo=repo,
            task_type=task_type_for(issue),
            title=task_text(issue.title)[:300],
            description=splits.with_done_parts(task_text(issue.body).strip() or task_text(issue.title), done),
            acceptance_checks=issue.checks or registered.default_checks,
            paths=issue.paths or None,
        )
    except (TaskApiError, Unplanned) as err:
        result.errors.append(f"{issue.ref}: its canceled task {task_id} could not be sent back to work: {err}")
        return
    result.retaken.append(task_id)


async def _size(
    goal: dict,
    issue: Issue,
    existing: dict | None,
    sizer: sizing.Sizer | None,
    events: Events,
    title: str,
    labels: list[str],
) -> tuple[str | None, dict | None] | None:
    """The issue's size and its sizing record: the one its link holds, or a new one from the sizer for an issue
    not sized yet, or held and edited since it was sized. None when another goal, or an operator's removal, took
    the link while the sizer ran; the sizing is recorded as `issue_sized` all the same, since it was paid for. A
    sizer that fails leaves the issue with the size it had, or none: its goal's approved plan already judged
    what one task can do."""
    size = (existing or {}).get("size")
    recorded = (existing or {}).get("sizing")
    edited = bool(
        size
        and (existing or {}).get("held_reason")
        and not (existing or {}).get("run_anyway")
        and _edited_since(recorded or {}, issue)
    )
    if sizer is None or (size and not edited):
        return size, recorded
    try:
        sized = await sizer(issue)
    except Exception as err:  # noqa: BLE001 - one issue the sizer fails on waits; the sweep goes on to the next
        log.warning("could not size %s: %s", issue.ref, err, extra={"problem": "outside"})
        if size:
            return size, recorded
        # Its approved plan already judged what one task can do: the issue runs unsized.
        return None, None
    if sized is None:
        return size, recorded
    record = {
        **sized.record(issue),
        "updated_at": issue.updated_at,
        "text_hash": copies.text_hash(issue.title, issue.body),
    }
    try:
        saved = await asyncio.to_thread(
            _save_sizing, issue.ref, goal["id"], issue.repo, issue.depends_on, sized.size, record, title, labels
        )
    finally:
        # The goal paid for the sizing whether or not it still holds the issue, or the save failed, so its cost
        # is recorded either way. After the save, so a page the event sends to read again finds the new size.
        sizing.emit_sized(events, issue.ref, goal["id"], sized)
    if not saved:
        # Another goal holds the issue now, or an operator removed it or its repo: this goal neither holds nor
        # runs it.
        return None
    return sized.size, record


async def _unended_task_ids(goal: dict, tasks: TaskClient, result: SweepResult) -> set[str] | None:
    """The ids of the goal's tasks that have not ended, or None when they could not be read."""
    try:
        found = await asyncio.to_thread(tasks.list, list(shown.NOT_OVER), goal["id"], None)
    except TaskApiError as err:
        result.errors.append(f"{goal['id']}: {err}")
        return None
    return {task["id"] for task in found}


def _ended_and_closed(link: dict, unended: set[str]) -> bool:
    """Whether a link is a closed issue whose task has ended: nothing in it changes but its labels."""
    return link["state"] != "open" and bool(link["task_id"]) and link["task_id"] not in unended


async def _follow_up_ended(goal: dict, tracker: Tracker, tasks: TaskClient, result: SweepResult) -> None:
    """Refresh the title and labels of each closed issue of a watching goal whose task ended, which its sweep
    leaves unread so that the sweep does not grow with the goal."""
    unended = await _unended_task_ids(goal, tasks, result)
    if unended is None:
        return
    for link in await asyncio.to_thread(_links, goal["id"]):
        if not _ended_and_closed(link, unended):
            continue
        try:
            issue = await tracker.read(link["ref"])
        except (TrackerError, ValueError) as err:
            result.errors.append(f"{link['ref']}: {err}")
            continue
        await _refresh(link, issue)


async def _record_closed(
    goal: dict, seen: set[str], tracker: Tracker, events: Events, result: SweepResult, tasks: TaskClient
) -> None:
    """Record each held issue the label's listing left out that has closed, and refresh the title and labels
    of every one the listing left out: one taken in already, one closed, one an operator added by ref. Costs by
    label read them (cost_facts.py), so a relabel shows even after the issue was taken in or closed. A
    watching goal's sweep leaves out the closed issues whose task ended: the follow-up refreshes those."""
    unended = await _unended_task_ids(goal, tasks, result) if watch.watching(goal) else None
    for link in await asyncio.to_thread(_links, goal["id"]):
        if link["ref"] in seen or (link["state"] != "open" and not link["task_id"]):
            continue
        if unended is not None and _ended_and_closed(link, unended):
            continue
        try:
            issue = await tracker.read(link["ref"])
        except TrackerError as err:
            # A closed issue is read only for its labels: one that cannot be read keeps those it had.
            if link["state"] == "open":
                result.errors.append(f"{link['ref']}: {err}")
            continue
        await _refresh(link, issue)
        if link["state"] == "open" and issue.state == "closed" and await _closed(link, events):
            result.closed.append(link["ref"])


async def _refresh(link: dict, issue: Issue) -> None:
    """Save the issue's title and labels on its link where they changed."""
    title = issue.title[:300]
    labels = list(dict.fromkeys(issue.labels))
    if link.get("title") != title:
        await asyncio.to_thread(_set_title, issue.ref, title)
    if link.get("labels") != labels:
        await asyncio.to_thread(_set_labels, issue.ref, labels)


# A task in one of these has not ended, so an issue closed under it may leave it with nothing to do.
UNSTARTED_OR_RUNNING = ["queued", "blocked", "running"]


async def _cancel_for_closed_issues(goal: dict, tasks: TaskClient, result: SweepResult) -> None:
    """Cancel each of the goal's tasks whose issue is closed and that has no pull request of its own.

    The issue was closed some other way: another pull request, or by hand. A task with a pull request is left
    alone, since its own merge is what closes its issue, and its workflow or the watch above ends it.
    """
    closed = {
        link["task_id"]: link["ref"]
        for link in await asyncio.to_thread(_links, goal["id"])
        if link["state"] == "closed" and link["task_id"]
    }
    if not closed:
        return
    try:
        unfinished = await asyncio.to_thread(tasks.list, UNSTARTED_OR_RUNNING, goal["id"], None)
    except TaskApiError as err:
        result.errors.append(f"{goal['id']}: {err}")
        return
    for task in unfinished:
        if task["id"] not in closed or task.get("pr_url") or task.get("cancel_requested"):
            continue
        try:
            await asyncio.to_thread(
                tasks.cancel,
                task["id"],
                f"its issue {closed[task['id']].removeprefix('github:')} was closed",
                "planner",
            )
        except TaskApiError as err:
            result.errors.append(f"{task['id']}: {err}")
            continue
        result.stale.append(task["id"])


async def _release_unblocked(goal: dict, tracker: Tracker, tasks: TaskClient, events: Events, result: SweepResult):
    for link in await asyncio.to_thread(_links, goal["id"]):
        if not link["task_id"] or not link["depends_on"] or link["state"] != "open":
            continue
        try:
            task = await asyncio.to_thread(tasks.get, link["task_id"])
        except TaskApiError as err:
            result.errors.append(f"{link['task_id']}: {err}")
            continue
        if task["status"] != "blocked":
            continue
        if any([await _is_open(ref, tracker) for ref in link["depends_on"]]):
            continue
        await asyncio.to_thread(tasks.set_status, link["task_id"], "queued", "every issue it depends on is closed")
        events.emit(
            "task_unblocked",
            {"ref": link["ref"]},
            task_id=link["task_id"],
            actor="planner",
            # When its wait began: a task a person retried waits again, and its next release is a new event.
            event_id=stable_event_id("task_unblocked", link["task_id"], since=task.get("status_changed_at")),
        )
        result.unblocked.append(link["ref"])


async def _watch_pull_requests(
    goal: dict, tasks: TaskClient, events: Events, host: code_hosts.CodeHost, result: SweepResult
):
    """Record what became of each open pull request no workflow watches, and report its merge or close."""
    try:
        waiting = await asyncio.to_thread(tasks.list, list(AT_PULL_REQUEST), goal["id"], None)
    except TaskApiError as err:
        result.errors.append(f"{goal['id']}: {err}")
        return
    for task in waiting:
        if not task.get("pr_url"):
            continue
        try:
            repo, number = code_hosts.pr_number(task["pr_url"])
        except CodeHostError:
            # A local repo's pull request is a file, with no code host to read it from.
            continue
        try:
            pull = await host.read_pull_request(repo, number)
            if pull.state in ("open", "draft"):
                await _record_checks(goal, task, pull, host, events)
            else:
                await _record_end(goal, task, pull, tasks, events, result)
        except (CodeHostError, TaskApiError) as err:
            result.errors.append(f"{task['id']}: {err}")


async def follow_up_goalless(tasks: TaskClient, events: Events, host: code_hosts.CodeHost | None = None) -> SweepResult:
    """Record the end of each pull request a canceled task of no goal left open. A task can be made without a
    goal, and no goal's sweep or follow-up lists it, so this watches those, as often as goals are followed up."""
    work.current().acting("").begin()
    result = SweepResult("")
    await _watch_canceled_pull_requests(None, tasks, events, host or code_hosts.of(), result)
    return result


async def _watch_canceled_pull_requests(
    goal: dict | None, tasks: TaskClient, events: Events, host: code_hosts.CodeHost, result: SweepResult
) -> None:
    """Record the end of each pull request an ended task left open, which no workflow and no other watch
    reads: one merged or closed by hand after its task was canceled or failed. That task stays as it ended.
    A goal that is no longer swept (met, canceled, paused, stalled) has no other watch on its parked tasks
    either, so their pull requests are read here too, and one that ended closes or cancels its task as the
    sweep of an active goal does. Each pull request is read until its end is recorded, then never again; a task
    reopened or started over is read again for its new one. Without a goal, the ended tasks of no goal are
    watched."""
    statuses = list(ENDED_WITH_PULL_REQUEST)
    if goal and goal.get("status") in FOLLOWED_UP_STATUSES:
        statuses += AT_PULL_REQUEST
    try:
        if goal:
            ended_tasks = await asyncio.to_thread(cost_facts.every_task, tasks, goal["id"], statuses)
        else:
            every = await asyncio.to_thread(cost_facts.every_task, tasks, None, statuses)
            ended_tasks = [task for task in every if not task.get("goal_id")]
    except TaskApiError as err:
        result.errors.append(f"{goal['id'] if goal else 'tasks of no goal'}: {err}")
        return
    with_pull = [task for task in ended_tasks if task.get("pr_url")]
    if not with_pull:
        return
    ended = await asyncio.to_thread(_ended, {task["id"]: task["pr_url"] for task in with_pull})
    for task in with_pull:
        if task["id"] in ended:
            continue
        try:
            repo, number = code_hosts.pr_number(task["pr_url"])
        except CodeHostError:
            continue
        try:
            pull = await host.read_pull_request(repo, number)
        except CodeHostError as err:
            result.errors.append(f"{task['id']}: {err}")
            continue
        if pull.state in ("open", "draft"):
            continue
        if task["status"] in AT_PULL_REQUEST:
            try:
                await _record_end(goal, task, pull, tasks, events, result)
            except TaskApiError as err:
                result.errors.append(f"{task['id']}: {err}")
            continue
        await record_pull_request_end(goal, task, pull, events)
        result.ended.append(task["id"])


async def _record_checks(goal: dict, task: dict, pull: PullRequest, host: code_hosts.CodeHost, events: Events) -> None:
    """Record the head commit's checks once they settle: pending checks are recorded when they end. Which failed and
    which stopped is code_hosts.checks_state's, and whose each failure is base_failures.state_of's: a failure the base
    has too is recorded beside the change's, as the run's own wait records it. A check that stopped did not fail: it
    is recorded apart, and only a failure is the change's (failures.of_check)."""
    if not pull.head_sha:
        return
    checks = code_hosts.checks_state(await host.check_runs(pull.repo, pull.head_sha))
    if checks.state not in ("passed", "failed", "stopped"):
        return
    # A pull request whose base the code host did not name leaves every failure the change's.
    state, whose = await base_failures.state_of(pull.repo, pull.base, pull.head_sha, checks, host=host)
    # Every failure the base's, and no check stopped beside them: the change's checks passed.
    state = "passed" if state == pulls.INHERITED else state
    failed, inherited = whose.caused, whose.inherited
    stopped = [
        {"name": r.name, "stop": r.stop, "reason": r.reason, "limit_seconds": r.limit_seconds}
        for r in (checks.unpassed if state == "stopped" else [])
        if r.ended != code_hosts.FAILED
    ]
    events.emit(
        "pull_request_checks",
        checks_payload(pull.head_sha, state, failed, inherited, stopped=stopped),
        task_id=task["id"],
        actor="planner",
        tags={"goal_id": goal["id"]},
        schema_version=CHECKS_VERSION,
        # The workflow's event id for the same outcome, so the event service keeps one, whoever saw it first. A
        # re-run at the same head that ends another way is a new outcome, and its event is kept.
        event_id=checks_id(task["id"], pull.head_sha, state, failed + [c["name"] for c in stopped]),
    )


async def _record_end(
    goal: dict, task: dict, pull: PullRequest, tasks: TaskClient, events: Events, result: SweepResult
) -> None:
    """A merged pull request closes its task; one closed without merging cancels it (pulls.end_of)."""
    status, reason = pulls.end_of(pull.state)
    await record_pull_request_end(goal, task, pull, events)
    await asyncio.to_thread(tasks.set_status, task["id"], status, reason)
    (result.merged if status == "closed" else result.canceled).append(task["id"])


async def record_pull_request_end(goal: dict | None, task: dict, pull: PullRequest, events: Events) -> None:
    """Record the end of the pull request the task holds now: its event, as the run workflow records it, and the
    planner's note of it by the pull request, so no watch reads that pull request again. Every place that finds a
    pull request ended records it here: the sweep, its watch of ended tasks and the Task Manager."""
    _emit_end(goal, task, pull, events)
    await asyncio.to_thread(_save_end, task["id"], task["pr_url"], pull.state)


def _emit_end(goal: dict | None, task: dict, pull: PullRequest, events: Events) -> None:
    """Record a pull request's end, merged or closed without merging, as the run workflow does. Its id names the
    pull request too: a task reopened after its pull request merged has a second one, whose end is its own."""
    if pull.state == "merged":
        event_type = "pull_request_merged"
        payload = {"pr_url": task["pr_url"], "head_sha": pull.head_sha, "merge_sha": pull.merge_sha}
    else:
        event_type = "pull_request_closed"
        payload = {"pr_url": task["pr_url"], "head_sha": pull.head_sha}
    events.emit(
        event_type,
        payload,
        task_id=task["id"],
        actor="planner",
        tags={"goal_id": goal["id"]} if goal else {},
        event_id=stable_event_id(task["id"], event_type, task["pr_url"]),
    )


def goal_tracker(tracker: Tracker, goal: dict) -> Tracker:
    """The tracker a goal's issues are in. A goal uses one, and the connected trackers pick it by the goal; a
    single tracker given in their place is every goal's."""
    return tracker.for_goal(goal) if hasattr(tracker, "for_goal") else tracker


async def _is_open(ref: str, tracker: Tracker) -> bool:
    known = await asyncio.to_thread(_link, ref)
    if known and known["state"] == "closed":
        return False
    try:
        return (await tracker.read(ref)).state == "open"
    except (TrackerError, ValueError):
        # An issue the app cannot read still blocks, so a typo never lets work run early.
        return True


def _edited_since(recorded: dict, issue: Issue) -> bool:
    """Whether the issue's own words changed since it was sized. By a hash of its title and body, not by when
    it was last updated: a comment moves that time, and the planner's own comment on a held issue would send
    it back to be sized, again and again. A record from before the hash was kept is judged by the time."""
    if recorded.get("text_hash"):
        return recorded["text_hash"] != copies.text_hash(issue.title, issue.body)
    return recorded.get("updated_at") != issue.updated_at


def _split_part(goal_id: str, ref: str) -> bool:
    with db.session(autocommit=True) as conn:
        return store.split_part(conn, goal_id, ref)


def _plan_covers(goal_id: str, ref: str) -> bool:
    with db.session(autocommit=True) as conn:
        return store.plan_covers(conn, goal_id, ref)


def _strongest(ref: str) -> bool:
    with db.session(autocommit=True) as conn:
        return store.second_base_fix(conn, ref)


def _link(ref: str) -> dict | None:
    with db.session(autocommit=True) as conn:
        return store.link(conn, ref)


def _place(ref: str, goal_id: str, repo: str) -> bool:
    """Give an issue held for its repo the repo its text names, and lift the hold (store.place_link)."""
    with db.session(autocommit=True) as conn:
        return store.place_link(conn, goal_id, ref, repo, None)


def _links(goal_id: str) -> list[dict]:
    with db.session(autocommit=True) as conn:
        return store.links(conn, goal_id)


def _save(ref, goal_id, repo, state, depends_on, task_id, refused_reason, title=None, labels=None) -> None:
    with db.session(autocommit=True) as conn:
        store.save_link(conn, ref, goal_id, repo, state, depends_on, task_id, refused_reason, title, labels)


def _save_sizing(
    ref: str,
    goal_id: str,
    repo: str,
    depends_on: list[str],
    size: str,
    record: dict[str, Any],
    title: str | None,
    labels: list[str] | None,
) -> bool:
    """Saves the issue's sizing on the goal's link. False when nothing was saved: another goal holds the issue,
    or an operator removed it."""
    with db.session(autocommit=True) as conn:
        return store.save_sizing(conn, ref, goal_id, repo, depends_on, size, record, title, labels)


def _set_content(ref: str, goal_id: str, content: str) -> None:
    with db.session(autocommit=True) as conn:
        store.set_link_content(conn, ref, goal_id, content)


async def still_as_read(issue: Issue, link: dict) -> bool:
    """Whether an issue an operator let run still says what it said then. True for an issue by someone with
    write access, and for one no operator has let run: neither was approved by its text. What an approved
    outsider's issue says is recorded the first time it is seen after the approval."""
    if not (link.get("run_anyway") or link.get("picked")) or not outside_author(issue):
        return True
    now = copies.text_hash(issue.title, issue.body)
    if link.get("approved_hash") is None:
        await asyncio.to_thread(_set_approved, issue.ref, now)
        return True
    return link["approved_hash"] == now


def _set_approved(ref: str, approved: str) -> None:
    with db.session(autocommit=True) as conn:
        store.set_link_approved(conn, ref, approved)


def _earlier_copy(goal_id: str, ref: str, content: str) -> str | None:
    with db.session(autocommit=True) as conn:
        return store.earlier_copy(conn, goal_id, ref, content)


def _set_status(ref: str, goal_id: str, status: str | None, awaits: str | None) -> None:
    with db.session(autocommit=True) as conn:
        store.set_link_status(conn, ref, goal_id, status, awaits)


def _hold(ref: str, reason: str | None, kind: str | None = None, system: str | None = None) -> None:
    """Hold the issue, saying why and what holds it (failures.HOLDS), or with None let it go on. system: the
    outside system a hold of kind `outside` waits on."""
    with db.session(autocommit=True) as conn:
        store.set_link_held(conn, ref, reason, kind, system)


def _bind(ref, goal_id, repo, depends_on, task_id, title, labels) -> bool:
    with db.session(autocommit=True) as conn:
        return store.bind_task(conn, ref, goal_id, repo, depends_on, task_id, title, labels)


def _release(ref: str, goal_id: str, linked: bool) -> str:
    with db.session(autocommit=True) as conn:
        return store.release_for_task(conn, ref, goal_id, linked)


def _release_from_ended_goal(ref: str) -> bool:
    with db.session(autocommit=True) as conn:
        return store.release_from_ended_goal(conn, ref)


def _forget_link(ref: str) -> None:
    with db.session(autocommit=True) as conn:
        store.forget_link(conn, ref)


def _set_title(ref: str, title: str) -> None:
    with db.session(autocommit=True) as conn:
        store.set_link_title(conn, ref, title)


def _set_labels(ref: str, labels: list[str]) -> None:
    with db.session(autocommit=True) as conn:
        store.set_link_labels(conn, ref, labels)


def _ended(held: dict[str, str]) -> set[str]:
    """Which of these tasks, each given with the pull request it holds now, have that pull request's end recorded."""
    with db.session(autocommit=True) as conn:
        return store.ended_pull_requests(conn, held)


def _save_end(task_id: str, pr_url: str, state: str) -> None:
    """Record the end of the task's pull request at pr_url, by the pull request: a reopened or restarted task's
    second one has an end of its own."""
    with db.session(autocommit=True) as conn:
        store.save_pull_request_end(conn, task_id, pr_url, "merged" if state == "merged" else "closed")


def _complete(goal_id: str) -> tuple[dict, dict]:
    with db.session(autocommit=True) as conn:
        return store.update(conn, goal_id, only_if="active", status="met")


def _close_link(ref: str) -> str:
    with db.session(autocommit=True) as conn:
        return store.close_link(conn, ref)


def active_goals() -> list[dict]:
    with db.session(autocommit=True) as conn:
        return store.list_goals(conn, ["active"])


def followed_up_goals() -> list[dict]:
    """The goals a follow-up covers: those no timed sweep does, and the watching ones, whose sweep leaves out
    the closed issues whose task ended."""
    with db.session(autocommit=True) as conn:
        watching = [g for g in store.list_goals(conn, ["active", "budget_exhausted"]) if watch.watching(g)]
        return [*store.list_goals(conn, FOLLOWED_UP_STATUSES), *watching]


def swept_goals() -> list[dict]:
    """The goals a timed sweep covers: the active ones, and those stopped by their budget."""
    with db.session(autocommit=True) as conn:
        return store.list_goals(conn, ["active", "budget_exhausted"])


async def sweep_active(
    tracker: Tracker, tasks: TaskClient, events: Events, host: code_hosts.CodeHost | None = None
) -> list[SweepResult]:
    goals = await asyncio.to_thread(active_goals)
    return [await sweep_goal(goal, tracker, tasks, events, host) for goal in goals]
