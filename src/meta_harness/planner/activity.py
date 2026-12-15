"""Every pull request the meta-harness opened lately, by repo and state, for the Repos page's Activity tab.

A pull request is the one a task opened, with its review and fix runs. Its
facts come from their owners: the task's status, pull request URL and times
from the Task API, and its fix rounds and runs from the events recorded on
it. No query reads another component's tables. What the work cost is the
Performance page's, from GET /v1/costs.
"""

from datetime import datetime, timedelta, timezone
from typing import Any

from meta_harness.planner.needs import held_by
from meta_harness.planner.progress import EventReader
from meta_harness.supervisor import pulls

# Each repo shows at most this many pull requests, its newest, and says how many it leaves out. The limit is
# each repo's own: one limit for them all let a busy repo push a quiet one's pull requests off the page.
REPO_LIMIT = 500
END_TYPES = ("pull_request_merged", "pull_request_closed")
EVENT_TYPES = ("attempt_finished", "pull_request_opened", "pull_request_summary", *END_TYPES)
TASKS_PER_READ = 100
EVENTS_PER_READ = 5000


def _events(reader: EventReader, task_ids: list[str]) -> dict[str, list[dict]]:
    """Each task's attempts and pull request events, in position order."""
    by_task: dict[str, list[dict]] = {}
    for start in range(0, len(task_ids), TASKS_PER_READ):
        chunk = ",".join(task_ids[start : start + TASKS_PER_READ])
        position = 0
        while True:
            page = reader.read(
                from_position=position, limit=EVENTS_PER_READ, task_id=chunk, event_type=",".join(EVENT_TYPES)
            )
            for event in page["events"]:
                by_task.setdefault(event.get("task_id") or "", []).append(event)
            if len(page["events"]) < EVENTS_PER_READ:
                break
            position = page["next_position"]
    for events in by_task.values():
        events.sort(key=lambda e: e["position"])
    return by_task


def pr_state(task: dict, events: list[dict]) -> str:
    """What a task's pull request is waiting on now: in_review, waiting, blocked, left_open, merged or closed.

    Merged or closed is what the end events of the pull request the task holds now say, not the task's status
    alone: an operator can cancel a task and leave its pull request open, to merge or close by hand, and the sweep
    records that end when it comes (sweep.py). A task reopened or started over has an earlier pull request's end
    recorded too, which is not this one's (pulls.of_pull_request).

    Waiting and blocked mean waiting on the operator, so they follow who the Task Manager says has the task
    (the task's `standing`), as the console's Needs you does: the two then count the same pull requests. A
    task the Task Manager or a planner has is in review, whatever its status. One that is over, with nothing left
    to do and its pull request still open, is left open: nobody is asked to act on it. A task the Task Manager
    has not looked at yet is judged by its status."""
    kinds = {e["event_type"] for e in pulls.of_pull_request(events, task.get("pr_url") or "")}
    if "pull_request_merged" in kinds or task["status"] == "closed":
        return "merged"
    if "pull_request_closed" in kinds:
        return "closed"
    by_status = {"ready": "waiting", "canceled": "waiting", "review_unresolved": "blocked", "failed": "blocked"}
    state = by_status.get(task["status"])
    if state is None:
        return "in_review"
    standing = task.get("standing")
    if standing and standing.get("over"):
        return "left_open"
    if standing and standing.get("owner") != "operator":
        return "in_review"
    return state


def contributed_at(opened_at: str, events: list[dict]) -> str:
    """When a task last contributed to its repo: its pull request was opened, a fix was pushed to it, or it was
    merged or closed, whichever came last.

    The task's updated_at would not do: an edit of its budget or a claim of its review changes it too. A fix
    round's pull_request_summary is recorded once its fix is pushed, and for a fix run that changed nothing, which
    says so (v2's changed) and contributed nothing."""
    times = [opened_at]
    for event in events:
        payload = event["payload"]
        summary = event["event_type"] == "pull_request_summary"
        fixed = summary and payload.get("fix_round") and payload.get("changed") is not False
        if (fixed or event["event_type"] in ("pull_request_opened", *END_TYPES)) and event.get("time_utc"):
            times.append(event["time_utc"])
    return max(times, key=datetime.fromisoformat)


def _by_repo(prs: list[dict], contributed: dict[str, str]) -> tuple[list[dict], list[dict]]:
    """The repos, the most recent contribution first and then by name, and the pull requests they show.

    prs is oldest first, and so are the ones shown. A repo's name is the same in any case, so all its pull
    requests take the newest one's spelling, and the console finds them by it."""
    grouped: dict[str, list[dict]] = {}
    for pr in prs:
        grouped.setdefault(pr["repo"].lower(), []).append(pr)
    repos: list[dict] = []
    shown: set[str] = set()
    for mine in grouped.values():
        name = mine[-1]["repo"]
        for pr in mine:
            pr["repo"] = name
        shown.update(pr["task_id"] for pr in mine[-REPO_LIMIT:])
        repos.append(
            {
                "repo": name,
                "contributed_at": max((contributed[pr["task_id"]] for pr in mine), key=datetime.fromisoformat),
                "total": len(mine),
                "left_out": max(0, len(mine) - REPO_LIMIT),
            }
        )
    repos.sort(key=lambda r: r["repo"].lower())
    repos.sort(key=lambda r: datetime.fromisoformat(r["contributed_at"]), reverse=True)
    return repos, [pr for pr in prs if pr["task_id"] in shown]


def activity(tasks: list[dict], reader: EventReader, days: int, now: datetime | None = None) -> dict[str, Any]:
    """The pull requests of the tasks started in the last days, oldest first, each with its state and latest
    run, and their repos, the most recent contribution first."""
    since = (now or datetime.now(timezone.utc)) - timedelta(days=days)
    recent = [t for t in tasks if t.get("pr_url") and datetime.fromisoformat(t["created_at"]) >= since]
    events = _events(reader, [t["id"] for t in recent]) if recent else {}
    prs = []
    contributed: dict[str, str] = {}
    for task in recent:
        mine = events.get(task["id"], [])
        attempts = [e for e in mine if e["event_type"] == "attempt_finished"]
        # The opening and the end of the pull request the task holds now, not of one it had before.
        own = pulls.of_pull_request(mine, task["pr_url"])
        opened = next((e for e in own if e["event_type"] == "pull_request_opened"), None)
        ended = next((e for e in reversed(own) if e["event_type"] in END_TYPES), None)
        opened_at = (opened or {}).get("time_utc") or task["created_at"]
        contributed[task["id"]] = contributed_at(opened_at, mine)
        prs.append(
            {
                "task_id": task["id"],
                "latest_run_id": next((e.get("run_id") for e in reversed(attempts) if e.get("run_id")), None),
                "title": task["title"],
                "repo": task["repo"],
                "pr_url": task["pr_url"],
                "opened_at": opened_at,
                "state": pr_state(task, mine),
                "state_at": (ended or {}).get("time_utc") or task["updated_at"],
                "fix_rounds": sum(1 for e in attempts if e["payload"].get("tier") == "fix"),
                # The outside system the pull request's task waits on (planner/needs.py held_by), or None.
                "held_by": held_by(task),
            }
        )
    prs.sort(key=lambda p: (datetime.fromisoformat(p["opened_at"]), p["task_id"]))
    repos, shown = _by_repo(prs, contributed)
    return {"days": days, "total": len(prs), "left_out": len(prs) - len(shown), "repos": repos, "prs": shown}
