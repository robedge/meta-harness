"""Telling an issue's tracker how its task is going: its status, a comment, and links to the task's branch and pull
request.

Only for a tracker whose adapter asks for it (`writes_progress`). Jira does: nothing there shows a task's
progress otherwise, and an issue is done only when something moves it to Done, which is also what lets a goal
be met. GitHub does not: a pull request's `Closes` line links it to its issue and closes the issue on merge.

A sweep works out, for each of the goal's issues that has a task, what the tracker should now say, and writes
only when that differs from what it last wrote (`issue_link.progress`), so a sweep that finds nothing new
writes nothing, and a write that failed is tried again by the next sweep. The status goes first and the
comment last: the status and the link are safe to repeat, and the comment is what a repeat would double.

An issue closed because main already has its work is the exception. No pull request closes it, and on GitHub
nothing else says why it closed, so the comment that says why goes first, to every tracker, and the close only
once the tracker took it (closing.py).
"""

import asyncio
import logging
from dataclasses import dataclass

from meta_harness import said as plain_words
from meta_harness import outbound
from meta_harness import db, shown
from meta_harness.planner import assignees, closing, store
from meta_harness.run_service import run_provenance
from meta_harness.supervisor import failures
from meta_harness import code_hosts
from meta_harness.run_service.provenance import COMMENT, Provenance
from meta_harness.run_service.shared import ALREADY_DONE, ALREADY_DONE_REASON, NEEDS_PERSON_REASON
from meta_harness.trackers.base import DONE, IN_PROGRESS, IN_REVIEW, Tracker, TrackerError
from meta_harness.trackers.router import WithOwn

log = logging.getLogger("meta_harness.planner.tracker_progress")

# How a tracker's readers are written to: they are not the task's owner, so the owner's own voice is not used.
TRACKER_VOICE = {"tone": "balanced", "detail": "medium"}
# Every status a task may have: the sweep reads all the goal's tasks at once.
TASK_STATUSES = [*shown.NOT_OVER, *shown.OVER]


@dataclass(frozen=True)
class Told:
    """What a tracker is told about an issue: the key kept to know it was told, the status to set (None: leave
    the issue where it is), and the comment."""

    key: str
    status: str | None
    comment: str
    # The comment holds a model's words (what a check of the base branch found), so it gets the writing pass.
    generated: bool = False
    # Told to every tracker, not only one that is told a task's progress: nothing else would close the issue.
    every_tracker: bool = False


def branch_of(task: dict) -> str:
    """The task's branch, once it has pushed one (it has a pull request); "" before. The run service names it for
    the task (run_service/activities.py). A task for a Jira issue has the key in it; `write` puts the name it\n    resolved in task["branch"]."""
    if not task.get("pr_url"):
        return ""
    return str(task.get("branch") or f"mh/{task['id']}")


async def _resolved(task: dict, ref: str) -> dict:
    """The task with the branch it was pushed to. A Jira task's branch starts with its key, unless the task kept
    the name from before that (run_service/activities.py `_task_branch`), which is then the one that exists."""
    old = f"mh/{task['id']}"
    name = run_provenance.branch_name(str(task["id"]), {"issue": ref})
    repo = str(task.get("repo") or "")
    if name != old and repo.count("/") == 1:
        try:
            if await code_hosts.of().branch_head(repo, old):
                name = old
        except code_hosts.CodeHostError as err:
            log.info("could not look for branch %s in %s: %s", old, repo, err)
    return {**task, "branch": name}


def branch_url(task: dict) -> str:
    """Where the task's branch is on the code host; "" before it has one, or for a repo not on GitHub."""
    branch, repo = branch_of(task), str(task.get("repo") or "")
    return f"https://github.com/{repo}/tree/{branch}" if branch and repo.count("/") == 1 else ""


def _where(task: dict) -> str:
    """The branch and the pull request a comment names, once the task has them."""
    if not task.get("pr_url"):
        return ""
    return f" Branch: {branch_of(task)}. Pull request: {task['pr_url']}"


def told_for(task: dict, before: str | None = None) -> Told | None:
    """What the task's state says to its issue's tracker, given what the tracker was last told (before); None
    when there is nothing new to say: a task that has not started, or one at work that the tracker already
    shows right."""
    status, pr_url = task["status"], task.get("pr_url") or ""
    why = (task.get("status_reason") or "").strip()
    # A tracker's readers are not the task's owner: what they are told is plain words in an even voice, with
    # no commit hash, model id or code host's answer (said.py).
    plain = plain_words.inline(why, TRACKER_VOICE)
    if status in shown.LIVE:
        started = Told(
            "in_progress",
            IN_PROGRESS,
            f"Muxxy started work on this issue (task {task['id']}).{_where(task)}",
        )
        if not before or before in ("failed", "canceled"):
            return started
        # At work with a pull request, the issue goes back to in progress only from a review a person was
        # waiting on, and only when the work is more than the merge they asked for: the agents' own review of
        # a new pull request, and a merge under way, leave the issue where it is.
        if pr_url and before.startswith("in_review:") and task.get("resume") != "merge":
            return Told(
                f"in_progress:{pr_url}", IN_PROGRESS, f"Muxxy is working on the pull request again.{_where(task)}"
            )
        # A pull request the issue was not told of opened: its own, or a new one after the task started over.
        if pr_url and pr_url not in before:
            return Told(f"pr_open:{pr_url}", None, f"A pull request is open: {pr_url}. Muxxy is reviewing it.")
        return None
    if pr_url and failures.review_passed(task):
        # Its review passed at its pull request's current commit, whatever its loop stopped on after: the issue is
        # told that, and that the pull request waits for its merge, as the task's card says.
        cause, step = plain_words.failure(task)
        told = f"A pull request is open. {cause} {step}{_where(task)}"
        return Told(f"in_review:review_passed:{pr_url}", IN_REVIEW, told)
    if pr_url and status == "review_unresolved" and not failures.left_findings(task):
        # Its review loop stopped on a cause that left no review's findings, such as a check that stopped or a review
        # that gave no verdict: the issue is told what stopped it and the step that lets it go on, as its card says.
        cause, step = plain_words.failure(task)
        told = f"A pull request is open. {cause} {step}{_where(task)}"
        return Told(f"in_review:{failures.review_stop(task)}:{pr_url}", IN_REVIEW, told)
    if status in ("ready", "review_unresolved") and pr_url:
        waits = "it is ready to merge" if status == "ready" else "its review left findings for a person to settle"
        return Told(f"in_review:{status}:{pr_url}", IN_REVIEW, f"A pull request is open, and {waits}.{_where(task)}")
    if status == "closed" and why.startswith(ALREADY_DONE_REASON):
        # The run changed nothing because the base branch has the work: no pull request will close the issue.
        found = why.removeprefix(ALREADY_DONE_REASON).strip().rstrip(".")
        said = f"Already done: {found}. No change was needed, so the task opened no pull request."
        return Told(ALREADY_DONE, DONE, said, generated=True, every_tracker=True)
    if status == "closed" and why.startswith(NEEDS_PERSON_REASON):
        # No change can do the work: the issue stays open, held for a person, who is told the step (sweep.py).
        return None
    if status == "closed":
        return Told("done", DONE, f"Done: the pull request merged.{_where(task)}")
    if status == "failed":
        cause, step = plain_words.failure(task)
        return Told("failed", None, f"The task failed: {cause} {step}{_where(task)}")
    if status == "canceled":
        return Told("canceled", None, f"The task was canceled: {plain or 'no reason was recorded'}.{_where(task)}")
    return None


async def write(goal: dict, tracker: Tracker, tasks, errors: list[str], events=None) -> list[str]:
    """Tell the goal's tracker what changed for each of its issues since the last sweep. Returns the refs
    written to; a write that fails is added to errors and is tried again next sweep. With events, an issue
    whose task has started and that has no assignee is assigned first, on every tracker (assignees.py)."""
    progress = bool(getattr(tracker, "writes_progress", False))
    links = [link for link in await asyncio.to_thread(_links, goal["id"]) if link["task_id"]]
    # An issue still open whose task may have closed as already done: told on any tracker.
    unsettled = [link for link in links if link.get("state") == "open" and link.get("progress") != ALREADY_DONE]
    if not links or not (progress or unsettled or assignees.pending(links)):
        return []
    by_id = {task["id"]: task for task in await asyncio.to_thread(tasks.list, TASK_STATUSES, goal["id"], None)}
    if events is not None:
        await assignees.assign_started(goal, tracker, links, by_id, events)
    written = []
    for link in links:
        task = by_id.get(link["task_id"])
        told = told_for(task, link.get("progress")) if task else None
        if task is None or told is None or told.key == link.get("progress") or not (progress or told.every_tracker):
            continue
        ref = link["ref"]
        if task.get("pr_url") and run_provenance.jira_key({"issue": ref}):
            task = await _resolved(task, ref)
            told = told_for(task, link.get("progress")) or told
        accepted = False
        # The loop goes on only for a link whose task was read (told is None without one).
        shown: dict = task or {}
        try:
            if told.every_tracker:
                if not await _decide(goal, tracker, link, shown, told):
                    continue
                accepted = True
            elif told.status and _takes(tracker, "tells_status", ref, told.status):
                await tracker.set_status(ref, told.status)
                accepted = True
            if shown.get("pr_url") and _takes(tracker, "tells_progress", ref):
                if branch_url(shown):
                    await tracker.link_branch(ref, branch_url(shown), branch_of(shown))
                await tracker.link_pull_request(ref, shown["pr_url"], _pull_title(shown))
                accepted = True
            if not told.every_tracker and _takes(tracker, "tells_progress", ref):
                await tracker.comment(ref, await _body(goal, shown, ref, told))
                accepted = True
        except TrackerError as err:
            errors.append(f"{link['ref']}: could not tell its tracker {told.key.split(':')[0]}: {err}")
            continue
        if not accepted:
            # The tracker skipped every part: nothing was told, so the issue's progress is not saved as told.
            continue
        await asyncio.to_thread(_save, link["ref"], told.key)
        written.append(link["ref"])
    return written


async def _decide(goal: dict, tracker: Tracker, link: dict, task: dict, told: Told) -> bool:
    """Tells the issue a decision on it: the comment with its reason first, on every tracker, then the status,
    only once the tracker took the comment (closing.py). Returns whether the tracker took both.

    Raises:
        TrackerError: The tracker refused the comment or the status.
    """
    ref = link["ref"]

    async def body() -> str:
        return await _body(goal, task, ref, told)

    async def change() -> None:
        if told.status:
            await tracker.set_status(ref, told.status)

    return await closing.close_with_reason(tracker, link, told.comment, body, change)


async def _body(goal: dict, task: dict, ref: str, told: Told) -> str:
    """The comment as the tracker gets it, signed with the goal and the task."""
    signed = Provenance(COMMENT, goal=goal["id"], task=task["id"])
    source = outbound.GENERATED if told.generated else outbound.FIXED
    return await outbound.for_tracker(told.comment, ref, outbound.COMMENT, source, provenance=signed)


def _pull_title(task: dict) -> str:
    """The pull request's link text: its number and the task's title."""
    number = str(task["pr_url"]).rstrip("/").rsplit("/", 1)[-1]
    title = task.get("title") or ""
    return f"Pull request #{number}: {title}" if number.isdigit() and title else title or task["pr_url"]


def _takes(tracker: Tracker, check: str, *args: str) -> bool:
    """Whether the tracker takes the update; one with no such check takes all of them."""
    known = getattr(tracker, check, None)
    return bool(known(*args)) if callable(known) and isinstance(tracker, WithOwn) else True


def _links(goal_id: str) -> list[dict]:
    with db.session(autocommit=True) as conn:
        return store.links(conn, goal_id)


def _save(ref: str, key: str) -> None:
    with db.session(autocommit=True) as conn:
        store.set_link_progress(conn, ref, key)
