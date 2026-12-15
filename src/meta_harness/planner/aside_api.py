"""One action on what a goal set aside (aside.py): try it again.

    POST /v1/goals/{id}/set-aside/retry   {ref}: work on the issue again, reopening the goal when it was met

The goal is made active and the issue taken back before its work restarts, and both are looked at again
after. A task is set aside, and left out of whether its goal is met, only while it is stopped. So no sweep in
between leaves the goal met and ends what was just started.

Registered by the planner service's create_app.
"""

from meta_harness import errors
import asyncio
from typing import Any, Callable

from fastapi import Depends, FastAPI
from pydantic import BaseModel

from meta_harness import passes
from meta_harness import db
from meta_harness.planner import store
from meta_harness.supervisor import failures, rules
from meta_harness.tasks.client import TaskApiError


class RetryIn(BaseModel):
    ref: str


def _set(ref: str, goal_id: str, reason: str | None) -> None:
    with db.session(autocommit=True) as conn:
        conn.execute(
            "UPDATE planner.issue_link SET set_aside = %s WHERE ref = %s AND goal_id = %s", (reason, ref, goal_id)
        )


def restart(tasks: Any, task: dict[str, Any], who: str) -> str:
    """Start the stopped task's work again through the Task API, as a person pressing its button would.
    Returns what was done. A failed task runs on a stronger model only when its failure is the work's, by the rule the
    Task Manager decides with (rules.stronger_for). A task stopped on a spend limit or another cause only a person
    lifts would stop a stronger model the same way, so it runs again at its own tier, as a person's Retry does.

    Raises:
        errors.NotNow: For a task with nothing of its own to try.
    """
    status = task["status"]
    if status == "failed":
        found = failures.of(task)
        if rules.stronger_for(found.kind, found.cause):
            tasks.retry(task["id"], actor=who, complexity="high")
            return "retried it with a stronger model"
    if status in ("failed", "review_unresolved", "canceled"):
        tasks.retry(task["id"], actor=who)
        return "sent it back through its review" if status == "review_unresolved" else "retried it"
    if status == "ready":
        tasks.merge(task["id"], actor=who)
        return "asked for its merge"
    if status == "blocked":
        raise errors.NotNow("It waits on another issue. Try that issue again first, and this one follows")
    raise errors.NotNow(f"Its task is {status} already. Reload the page")


def register(
    app: FastAPI,
    operator: Callable[..., Any],
    load: Callable[[str], dict],
    move: Callable[[str, str, str, set[str]], dict],
    tasks: Any,
    events: Any,
    swept: Callable[[dict], Any],
) -> None:
    """Adds the route. move changes a goal's status, as its own buttons do. swept(goal) sweeps it at once."""

    @app.post("/v1/goals/{goal_id}/set-aside/retry")
    async def retry(goal_id: str, body: RetryIn, who: str = Depends(operator)) -> dict:
        """Work on an issue the goal set aside, as the module says. 409 when it is not set aside, when the goal
        is not running or met, and when there is nothing of its own to try."""
        goal = await asyncio.to_thread(load, goal_id)

        def link_of() -> dict | None:
            with db.session(autocommit=True) as conn:
                return store.link(conn, body.ref)

        link = await asyncio.to_thread(link_of)
        if link is None or link["goal_id"] != goal_id or link.get("dropped") or not link.get("set_aside"):
            raise errors.NotNow(f"{body.ref} is not set aside in this goal. Reload the page to see its issues")
        if goal["status"] not in ("active", "met"):
            raise errors.NotNow(f"The goal is {goal['status']}. Resume or reopen it, then try this again")
        if store.started(goal) != "active":
            # No plan, no start (docs/technical-design.md, "Creating a goal"): its work waits for an approved plan.
            raise errors.NotNow("The goal has no approved plan. Reopen it to plan it, then try this again")
        if link["state"] != "open":
            raise errors.NotNow(f"{body.ref} is {link['state']}. Reopen it in its tracker first")
        was_met = goal["status"] == "met"
        if was_met:
            goal = await asyncio.to_thread(move, goal_id, who, "active", {"met"})
        await asyncio.to_thread(_set, body.ref, goal_id, None)
        try:
            if link["task_id"]:
                task = await asyncio.to_thread(tasks.get, link["task_id"])
                did = await asyncio.to_thread(restart, tasks, task, who)
            elif link["held_reason"]:

                def release() -> dict:
                    with db.session(autocommit=True) as conn:
                        return store.run_anyway(conn, goal_id, body.ref)

                was = await asyncio.to_thread(release)
                events.emit(
                    "issue_released",
                    {"ref": body.ref, "goal_id": goal_id, "held_reason": was["held_reason"]},
                    actor=who,
                    tags={"goal_id": goal_id},
                )
                did = "released it to run"
            else:
                did = "looks at it again now"
        except (TaskApiError, errors.MuxxyError) as err:
            # Nothing was started, so everything is put back as it was.
            await asyncio.to_thread(_set, body.ref, goal_id, link["set_aside"])
            if was_met:
                await asyncio.to_thread(move, goal_id, who, "met", {"active"})
            # The person's own refusal answers as itself; another system's failure is said as nothing started.
            if isinstance(err, errors.YoursToFix):
                raise
            raise errors.NotNow(str(getattr(err, "detail", "") or err)) from err
        # A sweep that looked just before the work started may have set it aside again, and met the goal.
        await asyncio.to_thread(_set, body.ref, goal_id, None)
        if (await asyncio.to_thread(load, goal_id))["status"] == "met":
            goal = await asyncio.to_thread(move, goal_id, who, "active", {"met"})
        passes.once("sweep of one goal", swept(goal))
        return {"goal_id": goal_id, "ref": body.ref, "did": did, "reopened": was_met}
