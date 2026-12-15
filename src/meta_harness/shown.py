"""The one status a task shows on every page, its stage, and whether a model works on it now.

A task's stored status says little alone: a running task may be in review, held for budget, or finishing its
step because its goal was paused. Each page once worked the label out by its own rule, so a paused goal's
Board said Paused, its Table said Blocked and the task's page said "Blocked until" an issue that had closed
(2026-12-05). `of_task` decides it once, from the task as the Task API serves it and its goal's status. It is
worked out on each read and never saved, so it cannot go stale. The console draws the name it returns
(`console/src/components/status.ts` holds each name's label) and adds only Needs you, from the list of needs.
"""

import logging
from typing import Any

import psycopg
from psycopg.rows import tuple_row

log = logging.getLogger(__name__)

# The kind a task's status records while it holds because its goal is paused (said.py paused_with_goal).
PAUSED_KIND = "paused_with_goal"
# The kinds recorded for a running task after its pull request merged: it waits for the default branch's checks,
# or a fix runs for ones that failed there.
AFTER_MERGE = ("merge_checks_waiting", "merge_checks_fixing")
# Statuses of a task that is over: nothing moves it on by itself, a cancel has nothing to stop, and a change to its
# issue reaches no run. Nothing else changes how it looks.
OVER = ("closed", "canceled", "failed")
# Statuses of a task that is not over: it has work left, or waits for it, and a person may cancel it. These are the
# Task API's statuses that are not in OVER; tests/test_shown.py keeps the two in step, since this module cannot
# import the Task API's store, which imports it.
NOT_OVER = ("queued", "blocked", "running", "taken_over", "ready", "review_unresolved")
# Statuses of a task whose workflow runs: a cancel flags it, and the scheduler stops the workflow of each one flagged
# (tasks/store.py request_cancel, scheduler/admission.py). A cancel ends any other task that is not over at once.
LIVE = ("running", "taken_over")
# Statuses of a task whose workflow has ended: it is over, or it stopped at its pull request (ready, or its review
# left unresolved), so nothing runs for it until someone acts.
RUN_ENDED = (*OVER, "ready", "review_unresolved")
# What a running task that holds waits for, by its `waiting_on`. A budget hold has two: Muxxy raising it, or a person.
WAITS = {"review": "review_window", "operator_review": "person_reviewing", "workflow_change": "needs_approval"}

# Every name `of_task` can return beyond a task's own statuses, for the test that each has a label.
NAMES = (
    "waits_outside",
    "paused_with_goal",
    "pausing",
    "raising_budget",
    "needs_budget",
    "merged",
    "in_review",
    *WAITS.values(),
)


# A task's stage: where its change stands, which the goal Board's columns, the Tasks page's tabs and every count of
# tasks by stage read. One table, read in order, decides it from the task's status and whether it has a pull
# request (True: it has one, False: it has none, None: either), so `stage` and `stage_sql` cannot disagree. A task
# with a pull request, open or merged, is in review until it closes: a fix round is part of its review, and the
# wait for the merge commit's checks too. The stored status is the workflow's state, which the scheduler, the
# Task Manager and the run service read; nothing that shows a task reads it as a stage.
QUEUED, RUNNING, REVIEW, DONE, STOPPED = "queued", "running", "review", "done", "stopped"
STAGES = (QUEUED, RUNNING, REVIEW, DONE, STOPPED)
_STAGE_RULES: tuple[tuple[str, tuple[str, ...], bool | None], ...] = (
    (QUEUED, ("queued", "blocked"), False),
    (RUNNING, LIVE, False),
    (REVIEW, ("queued", "blocked", *LIVE), True),
    (REVIEW, ("ready",), None),
    (DONE, ("closed",), None),
    (STOPPED, ("failed", "canceled", "review_unresolved"), None),
)
# The kinds a running task records while a model works on it: its run, a review, a fix round, a security review or
# fix, a conflict being resolved, a fix after the merge. The waiting kinds hold for something else: checks, a
# pause, the default branch, a person. A running task with no kind works: a budget hold that lifts writes none. A
# kind in neither list is not work, so a card never says Working for a wait nobody sorted; tests/test_shown.py
# fails a kind the run workflow writes that is in neither list.
WORKING_KINDS = (
    "run_started",
    "resumed_with_goal",
    "reviewing",
    "fixing_checks",
    "fixing_findings",
    "fixing_security",
    "security_checking",
    "security_fixing",
    "resolving_conflict",
    "merge_checks_fixing",
)
WAITING_KINDS = (
    "paused_with_goal",
    "waiting_for_checks",
    "merge_checks_waiting",
    "waiting_for_base",
    "back_to_review",
    "back_to_checks",
    "conflict_resolved",
    "attempts_to_pick",
)


def stage(task: dict[str, Any]) -> str:
    """Where the task's change stands (STAGES), from its status and whether it has a pull request."""
    status, has_pr = str(task.get("status") or ""), bool(task.get("pr_url"))
    for name, statuses, pr in _STAGE_RULES:
        if status in statuses and (pr is None or pr == has_pr):
            return name
    return QUEUED


def stage_sql(stages: list[str], alias: str = "") -> str:
    """A SQL condition true for a task in any of these stages, from the same table as `stage`. alias: the task
    table's name in the query, such as "task"."""
    column = f"{alias}." if alias else ""
    unknown = set(stages) - set(STAGES)
    if unknown:
        raise ValueError(f"no stage named {', '.join(sorted(unknown))}")
    rules = []
    for name, statuses, pr in _STAGE_RULES:
        if name in stages:
            listed = ", ".join(f"'{s}'" for s in statuses)
            has = "" if pr is None else f" AND {column}pr_url IS {'NOT ' if pr else ''}NULL"
            rules.append(f"({column}status IN ({listed}){has})")
    return f"({' OR '.join(rules)})" if rules else "false"


def working(task: dict[str, Any]) -> bool:
    """Whether a model works on the task now: it runs, holds for nothing, and its status records work or no kind."""
    return (
        task.get("status") == "running"
        and not task.get("waiting_on")
        and (not task.get("reason_kind") or task.get("reason_kind") in WORKING_KINDS)
    )


def held_outside(task: dict[str, Any]) -> bool:
    """Whether a system outside Muxxy holds the task: its standing's owner, or a queued task's hold."""
    standing = task.get("standing") or {}
    if standing.get("outside") or standing.get("owner") == "outside":
        return True
    return task.get("status") == "queued" and (task.get("held") or {}).get("kind") == "outside"


def waiting(task: dict[str, Any]) -> str | None:
    """What a running task that holds waits for, and so who acts; None when it holds for nothing."""
    waits = task.get("waiting_on")
    if waits == "budget":
        raising = ((task.get("budget_request") or {}).get("manager") or {}).get("raising")
        return "raising_budget" if raising else "needs_budget"
    return WAITS.get(str(waits or ""))


def of_task(task: dict[str, Any], goal_status: str | None = None) -> str:
    """The status the task shows. goal_status: its goal's, None for a task with no goal or a goal not read.

    In order: work an outside system holds says that; a task that is over says how it ended; one holding for its
    goal's pause is Paused; in a paused goal one that has not started is Paused too; a running task says what it
    waits for, then that its pull request merged, then that it is in review; a coding run in a paused goal is
    Pausing, since it stops after its step; anything else shows its own status."""
    status = str(task.get("status") or "")
    if held_outside(task):
        return "waits_outside"
    if status in OVER:
        return status
    if task.get("reason_kind") == PAUSED_KIND:
        return "paused_with_goal"
    paused = goal_status == "paused"
    if paused and status in ("queued", "blocked"):
        return "paused_with_goal"
    if status != "running":
        return status
    if waits := waiting(task):
        return waits
    if task.get("reason_kind") in AFTER_MERGE:
        return "merged"
    if task.get("pr_url"):
        return "in_review"
    return "pausing" if paused else "running"


def goal_statuses(conn: psycopg.Connection, goal_ids: list[str]) -> dict[str, str]:
    """Each of these goals' status, read from the planner's table at the moment of the read: a pause shows on
    the next read of any of its tasks, with no pass to wait for. An unreadable table answers nothing, so each
    task shows its own status, and the failure is logged for System health."""
    ids = sorted({goal_id for goal_id in goal_ids if goal_id})
    if not ids:
        return {}
    try:
        with conn.transaction(), conn.cursor(row_factory=tuple_row) as cur:
            rows = cur.execute("SELECT id, status FROM planner.goal WHERE id = ANY(%s)", (ids,)).fetchall()
    except psycopg.Error as err:
        log.warning("could not read the goals' statuses for their tasks' status: %s", err, extra={"problem": "work"})
        return {}
    return {row[0]: row[1] for row in rows}


def goal_autonomies(conn: psycopg.Connection, goal_ids: list[str]) -> dict[str, str]:
    """Each of these goals' level of autonomy, for a read to say a task's sentences as its goal's level asks
    (said.served). An unreadable table answers nothing, so each task reads as at Standard."""
    ids = sorted({goal_id for goal_id in goal_ids if goal_id})
    if not ids:
        return {}
    try:
        with conn.transaction(), conn.cursor(row_factory=tuple_row) as cur:
            rows = cur.execute("SELECT id, autonomy FROM planner.goal WHERE id = ANY(%s)", (ids,)).fetchall()
    except psycopg.Error as err:
        log.warning("could not read the goals' levels for their tasks' sentences: %s", err, extra={"problem": "work"})
        return {}
    return {row[0]: str(row[1] or "") for row in rows}


def mark(conn: psycopg.Connection, tasks: list[dict[str, Any]]) -> None:
    """Give each task its `shown`, `stage` and `working`. Call it last: it reads the task's `held`, `standing` and
    `budget_request`."""
    goals = goal_statuses(conn, [str(task.get("goal_id") or "") for task in tasks])
    for task in tasks:
        task["shown"] = of_task(task, goals.get(str(task.get("goal_id") or "")))
        task["stage"] = stage(task)
        task["working"] = working(task)
