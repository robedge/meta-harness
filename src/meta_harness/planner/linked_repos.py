# Created by the meta-harness in run t-6d6cecd00e04:run-1 on harness:local-lean/cli-claude:opus.

"""The repos a plan names as linked to the goal's, added to the goal, and the goal planned again to read them.

A planning run can name, in the `needs_repos` field of its last plan_summarized event, repos the goal's code
links to. When `planning.collect` saves its plan, `take` keeps each name the goal lacks that the goal's owner can
push to (`reach.offered`, `access == "write"`), matched whatever its case, and drops the rest. On a deployment
with no GitHub sign-in, no owner has a connection of their own, so it keeps the registered ones instead. A sysadmin goal
takes none, as its pick takes none (service.plan_one). The kept repos go after the goal's repos through
`change_with`, so goal_changed records them with their reason, and one planning run starts that revises the
saved plan, as Plan again does: the run reads them read-only at /repos/<owner>/<name> (goal_repos.run_repos) and
can write tasks for them. A run that adds nothing starts no run, so the goal's repos only grow and the chain ends.
`take` reads the goal again before it adds anything, so a person's edit made while the plan was collected stands,
and a goal met or canceled meanwhile takes nothing.

A failed read of the owner's GitHub connection, or a change the store refuses, is logged once and leaves the
saved plan as it is.
"""

import asyncio
import logging
from collections.abc import Awaitable, Callable
from typing import Any

from meta_harness import db, github_user, goal_repos, owners
from meta_harness.events.client import Events
from meta_harness.planner import goal_changes, plan_pass, planning, plans, reach, repos, store
from meta_harness.tasks.client import TaskClient

log = logging.getLogger("meta_harness.planner")


def needs_repos(events: Events, task_id: str) -> list[str]:
    """The repos the planning task's last plan_summarized event names in `needs_repos`."""
    return plans.latest_needs_repos(events.read(0, 5000, task_id=task_id, event_type="plan_summarized")["events"])


def reason(goal: dict[str, Any]) -> str:
    """Why the goal holds a repo a plan added: the goal's first repo links to it."""
    return f"A plan found code in {goal_repos.run_repos(goal['repos'])[0]} that links to it."


async def kept(goal: dict[str, Any], named: list[str]) -> list[str]:
    """The named repos the goal lacks that its owner can push to, each once and spelled as the code host lists it.
    On a deployment with no GitHub sign-in, where no owner has a connection of their own, the registered ones.

    Raises:
        github_user.GitHubUserError: The owner's GitHub connection cannot be read.
    """
    has = {str(r).lower() for r in goal.get("repos") or []}
    wanted = [name for name in named if name.lower() not in has]
    if not wanted or not goal.get("repos") or owners.for_sysadmin(goal):
        return []
    if github_user.settings() is None:
        # The deployment's own access works in the registry, as a goal's repos are checked then (reach.own_access).
        return list(dict.fromkeys(listed.name for name in wanted if (listed := repos.get(name))))
    found = await reach.offered(owners.owner_of(goal))
    writable = {str(r["name"]).lower(): str(r["name"]) for r in found.get("repos") or [] if r.get("access") == "write"}
    return list(dict.fromkeys(writable[name.lower()] for name in wanted if name.lower() in writable))


def current(goal_id: str) -> dict[str, Any]:
    """The goal as the store holds it now."""
    with db.session(autocommit=True) as conn:
        return store.get(conn, goal_id)


async def take(
    goal: dict[str, Any],
    plan: dict[str, Any],
    task_id: str,
    tasks: TaskClient,
    events: Events,
    change_with: Callable[..., tuple[dict, dict]],
    issues_of: Callable[[dict], Awaitable[list]],
) -> tuple[bool, dict[str, Any]]:
    """Adds the repos the planning task `task_id`, whose run wrote `plan`, named and the goal may take, then starts
    one planning run that revises `plan` to read them. Returns whether that run started, and the goal as it is now,
    for the steps after it.

    The goal is read again first: sizing and the writing pass ran since the caller read it, and a person may have
    changed its repos or closed it meanwhile. A met or canceled goal takes nothing. A goal whose plan is not being
    made (plan_pass.planning), such as a paused one, takes the repos and gets no run: Plan again reads them."""
    goal = await asyncio.to_thread(current, goal["id"])
    if goal.get("status") in goal_changes.CLOSED:
        return False, goal
    named = await asyncio.to_thread(needs_repos, events, task_id)
    try:
        added = await kept(goal, named)
    except github_user.GitHubUserError as err:
        log.warning(
            "goal %s: the repos its plan links to were not added, since the owner's GitHub connection cannot be read: %s",
            goal["id"],
            err,
            extra={"problem": "outside"},
        )
        return False, goal
    if not added:
        return False, goal
    why = reason(goal)
    try:
        goal, _ = await asyncio.to_thread(
            change_with,
            goal["id"],
            "planner",
            repos=[*goal["repos"], *added],
            repo_reasons={**(goal.get("repo_reasons") or {}), **dict.fromkeys(added, why)},
        )
    except store.GoalError as err:
        log.warning(
            "goal %s: the repos its plan links to were not added: %s", goal["id"], err, extra={"problem": "work"}
        )
        return False, goal
    if not plan_pass.planning(goal):
        return False, goal
    try:
        await planning.start(
            goal,
            tasks,
            events,
            "planner",
            note=(
                f"Muxxy added {plans.listed(added)} to the goal's repos, since the last plan found code that links to "
                "them. Read them, and add or change the plan's tasks for the work they need."
            ),
            issues=await issues_of(goal),
            external_ref=f"plan:{goal['id']}:{plan['version']}:repos",
            unasked=True,
        )
    except Exception as err:  # noqa: BLE001 - the plan stands, and the goal keeps the repos for Plan again
        # Most often planning_spend refused another unasked run on this goal; a task service failure is rarer.
        log.error(
            "goal %s: the planner added the repos its plan links to and could not plan again: %s. Plan again on "
            "the goal's page reads them",
            goal["id"],
            err,
            extra={"problem": "work"},
        )
        return False, goal
    return True, goal
