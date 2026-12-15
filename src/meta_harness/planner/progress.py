"""Each of a goal's issues with its task's progress: status, pull request, its state and its checks.

A task's facts come from their owners, not from another component's tables:
its status and pull request URL from the Task API, and what became of the
pull request from the events the RunTask workflow and the planner's sweep
recorded on the task (`pull_request_opened`, `pull_request_checks`,
`pull_request_merged`, `pull_request_closed`), and whose words its description's
summary is from `pull_request_summary`.
"""

from collections.abc import Collection
from typing import Any, Protocol

from meta_harness.planner import actions, ready, splits
from meta_harness.supervisor import explain, pulls

PR_EVENT_TYPES = (
    "pull_request_opened",
    "pull_request_checks",
    "pull_request_merged",
    "pull_request_closed",
    "pull_request_summary",
)
# Task ids per event read, so a goal with many tasks never makes one long URL.
TASKS_PER_READ = 100
EVENTS_PER_READ = 5000


class EventReader(Protocol):
    def read(
        self, from_position: int = 0, limit: int = 500, before_position: int | None = None, **filters: str
    ) -> dict[str, Any]: ...


def pull_request_events(reader: EventReader, task_ids: list[str]) -> list[dict]:
    """Every pull request event recorded on these tasks, in position order."""
    found: list[dict] = []
    for start in range(0, len(task_ids), TASKS_PER_READ):
        chunk = ",".join(task_ids[start : start + TASKS_PER_READ])
        position = 0
        while True:
            page = reader.read(
                from_position=position, limit=EVENTS_PER_READ, task_id=chunk, event_type=",".join(PR_EVENT_TYPES)
            )
            found += page["events"]
            if len(page["events"]) < EVENTS_PER_READ:
                break
            position = page["next_position"]
    return sorted(found, key=lambda event: event["position"])


def pull_request_view(task: dict | None, events: list[dict]) -> dict[str, Any]:
    """A task's pull request URL, its state (open, merged or closed), its newest recorded checks and where
    its description's summary came from.

    checks is the newest recorded checks of the pull request: passed, failed, none, stopped or replaced (a newer commit
    holds them, `head`), with the names of those that failed, of those that fail on the base too and of those that
    stopped before they finished, or pending while an open pull request has none recorded yet. A record from before
    stops were told apart (version 1) has no stopped names and no head. summary_source is the opening summary's:
    `run` for the run's own words, `recorded` or `files` for a fallback the meta-harness wrote, null when
    none was recorded (a pull request from before it was). fix_summaries_written counts the fix rounds whose
    summary the meta-harness wrote. events are the task's, in position order.

    The state is the end of the pull request the task holds now, or with none the first one its events name. A task
    reopened or started over has an earlier pull request's end recorded too, which is not this one's.
    """
    named = (str((e.get("payload") or {}).get("pr_url") or "") for e in events)
    pr_url = (task or {}).get("pr_url") or next((url for url in named if url), None)
    state, checks = None, None
    summary_source, fix_summaries_written = None, 0
    for event in events:
        payload = event.get("payload") or {}
        kind = event["event_type"]
        if kind == "pull_request_opened":
            state = state or "open"
        elif kind == "pull_request_checks":
            checks = {
                "head_sha": payload.get("head_sha"),
                "state": payload.get("state"),
                "failed": list(payload.get("failed") or []),
                # The failed checks the base fails too, recorded beside the change's (run_service/base_failures.py).
                "inherited": list(payload.get("inherited") or []),
                # The checks that stopped where no failure was the change's, which went to their owner (v2's stopped).
                "stopped": [str(c.get("name") or "") for c in payload.get("stopped") or [] if isinstance(c, dict)],
                # For "replaced": the newer commit that holds the checks, whose own record comes once they end.
                "head": payload.get("head") or None,
            }
        elif kind == "pull_request_summary":
            if not payload.get("fix_round"):
                summary_source = payload.get("source")
            elif payload.get("source") != "run":
                fix_summaries_written += 1
    ended = {e["event_type"] for e in pulls.of_pull_request(events, pr_url or "")}
    if "pull_request_merged" in ended:
        state = "merged"
    elif "pull_request_closed" in ended:
        state = "closed"
    if pr_url and state is None:
        state = "open"
    if state == "open" and checks is None:
        checks = {
            "head_sha": (task or {}).get("head_sha"),
            "state": "pending",
            "failed": [],
            "inherited": [],
            "stopped": [],
            "head": None,
        }
    return {
        "pr_url": pr_url,
        "pr_state": state,
        "checks": checks,
        "summary_source": summary_source,
        "fix_summaries_written": fix_summaries_written,
    }


def issues_progress(
    links: list[dict], tasks: list[dict], events: list[dict], outgrown: Collection[str] = ()
) -> list[dict]:
    """Each issue link with its task's status, pull request URL, pull request state and checks. outgrown: the
    refs whose card offers Split for a failed task that stopped larger than one run (auto_split.offers_split)."""
    by_id = {task["id"]: task for task in tasks}
    by_task: dict[str, list[dict]] = {}
    for event in events:
        by_task.setdefault(event.get("task_id") or "", []).append(event)
    shown = []
    for link in links:
        task_id = link.get("task_id")
        task = by_id.get(task_id) if task_id else None
        view = pull_request_view(task, by_task.get(task_id, [])) if task_id else _no_pull_request()
        shown.append(
            {
                "ref": link["ref"],
                # The issue's title, for a card with no task yet. None until a sweep has read the issue.
                "title": link.get("title"),
                "repo": link["repo"],
                "state": link["state"],
                "depends_on": link.get("depends_on") or [],
                "refused_reason": link.get("refused_reason"),
                **_sizing_view(link, link["ref"] in outgrown),
                "task_id": task_id,
                "task_status": task["status"] if task else None,
                "task_status_reason": task.get("status_reason") if task else None,
                # The kind of the task's last status change (said.py): paused_with_goal while it holds for a pause.
                "task_reason_kind": task.get("reason_kind") if task else None,
                # "budget" while the running task is held for budget, waiting on an operator.
                "task_waiting_on": task.get("waiting_on") if task else None,
                # What went wrong with it, said for a person (supervisor/explain.py); None when nothing did.
                "diagnosis": explain.for_issue(link, task),
                **view,
            }
        )
    return shown


def _sizing_view(link: dict, outgrown: bool = False) -> dict[str, Any]:
    """The issue's size and what its sizing found, for its card: null and empty for an issue not sized."""
    sizing = link.get("sizing") or {}
    return {
        "size": link.get("size"),
        "size_reasons": list(sizing.get("reasons") or []),
        # What the issue lacks: acceptance_checks, paths, testable_outcome.
        "missing": list(sizing.get("missing") or []),
        # The model's doubts about checks or paths the issue has, each {part, reason}: shown, never held on.
        # Empty for a sizing stored before doubts were recorded.
        "doubts": list(sizing.get("doubts") or []),
        # The titles of the smaller issues a large one splits into, and the issue's paths and checks for them.
        "split": list(sizing.get("split") or []),
        "paths": list(sizing.get("paths") or []),
        "checks_named": list(sizing.get("checks") or []),
        # Why the issue waits for an operator instead of becoming a task, as recorded for the log.
        "held_reason": link.get("held_reason"),
        # The outside system the hold waits on, when it waits on one (failures.system_of reads it).
        "held_system": link.get("held_system"),
        # What holds it, what lifts that and with which buttons, and the hold in one sentence (actions.held_view).
        **actions.held_view(link, outgrown),
        # The status it is in and the one it needs, and what the goal's owner chose for it (ready.py).
        "tracker_status": link.get("tracker_status"),
        "awaits_status": link.get("awaits_status"),
        "status_choice": link.get("status_choice"),
        # Why the goal goes on without it (aside.py), while it is still open.
        "set_aside": link.get("set_aside") if link.get("state") == "open" else None,
        # Whether it stays where it is for its status, as the last look at it found.
        "waits_for_status": ready.waiting(link),
        # The issues an operator split it into; empty until it is split, and a split issue is not split again.
        "split_into": list(link.get("split_into") or []),
        **splits.view(link),
    }


def _no_pull_request() -> dict[str, Any]:
    return {"pr_url": None, "pr_state": None, "checks": None, "summary_source": None, "fix_summaries_written": 0}
