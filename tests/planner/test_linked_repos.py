# Created by the meta-harness in run t-6d6cecd00e04:run-1 on harness:local-lean/cli-claude:opus.

"""A plan that names repos the goal's code links to adds the ones its owner can push to, then plans again. On a
deployment with no GitHub sign-in it adds the registered ones."""

import asyncio

import pytest

from meta_harness import db, github_user
from meta_harness.planner import linked_repos, planning, reach, store, watch

from .test_planner import OPERATOR, migrated, registry  # noqa: F401
from .test_planning import REPO, _feature, draft, world  # noqa: F401

LINKED = "davecthomas/linked-api"
REGISTERED = "davecthomas/ai-api-unified"
READ_ONLY = "davecthomas/read-only"
EDITED = "davecthomas/edited"


@pytest.fixture
def meanwhile(monkeypatch):
    """Runs the SQL a test sets on the goal while its plan is collected, after sizing and before the writing pass
    ends, as a person's change made in the console would land."""
    change: list[tuple[str, tuple]] = []
    plain = planning.plain_plan

    async def changed_first(goal_id, *args, **kwargs):
        for sql, params in change:
            with db.connect(autocommit=True) as conn:
                conn.execute(sql, (*params, goal_id))
        return await plain(goal_id, *args, **kwargs)

    monkeypatch.setattr(planning, "plain_plan", changed_first)
    return change


@pytest.fixture
def signed_in(monkeypatch):
    """A deployment where each person signs in to GitHub, so a goal's owner has a connection of their own."""
    for name in github_user.ENV:
        monkeypatch.setenv(name, "set")


@pytest.fixture
def offered(monkeypatch, signed_in):
    """The owner's repos as GitHub lists them; each call records whose were read."""
    asked: list[str] = []

    async def fake(identity, transport=None):
        asked.append(identity)
        return {"repos": [{"name": LINKED, "access": "write"}, {"name": READ_ONLY, "access": "read"}]}

    monkeypatch.setattr(reach, "offered", fake)
    return asked


def _ended(client, events, tasks, goal: dict, needs_repos: list[str]) -> dict:
    """The goal's planning task ends with one task drafted and these repos named. Returns the goal after."""
    task = next(t for t in tasks.tasks.values() if t.get("goal_id") == goal["id"] and t["status"] == "queued")
    events.emit("issue_drafted", draft("store"), task_id=task["id"])
    events.emit("plan_summarized", {"summary": "Store.", "gaps": [], "needs_repos": needs_repos}, task_id=task["id"])
    task["status"] = "closed"
    assert client.get(f"/v1/goals/{goal['id']}/plan", headers=OPERATOR).json()["plan"]["version"] == 1
    return client.get(f"/v1/goals/{goal['id']}", headers=OPERATOR).json()


def _runs(tasks, goal: dict) -> list[dict]:
    return [t for t in tasks.tasks.values() if t.get("goal_id") == goal["id"] and t["task_type"] == "plan"]


def test_only_a_named_repo_the_owner_can_push_to_is_added_and_one_planning_run_reads_it(world, offered):  # noqa: F811
    client, events, _, tasks = world
    goal = _feature(client)

    after = _ended(client, events, tasks, goal, ["DaveCThomas/Linked-API", READ_ONLY, REPO.upper()])

    assert after["repos"] == [REPO, LINKED]
    assert after["repo_reasons"][LINKED] == f"A plan found code in {REPO} that links to it."
    assert offered == ["dave"]
    first, again = _runs(tasks, goal)
    assert again["external_ref"] == f"plan:{goal['id']}:1:repos" and again["reads"] == [LINKED]
    assert LINKED in again["description"]
    assert after["plan_task_id"] == again["id"]


def test_a_run_that_names_nothing_new_starts_no_planning_run(world, offered):  # noqa: F811
    client, events, _, tasks = world
    goal = _feature(client)

    after = _ended(client, events, tasks, goal, [REPO])

    assert after["repos"] == [REPO] and after["plan_task_id"] is None
    assert len(_runs(tasks, goal)) == 1
    assert offered == [], "nothing new to check, so GitHub is not read"


def test_a_failed_read_of_the_owners_github_keeps_the_plan_and_adds_nothing(world, monkeypatch, signed_in):  # noqa: F811
    client, events, _, tasks = world

    async def refused(identity, transport=None):
        raise github_user.GitHubUserError("the token was revoked")

    monkeypatch.setattr(reach, "offered", refused)
    goal = _feature(client)

    after = _ended(client, events, tasks, goal, [LINKED])

    assert after["repos"] == [REPO] and after["plan_task_id"] is None
    assert len(_runs(tasks, goal)) == 1


def test_with_no_github_sign_in_a_named_registered_repo_is_added_without_reading_github(world, monkeypatch, registry):  # noqa: F811
    client, events, _, tasks = world
    for name in github_user.ENV:
        monkeypatch.delenv(name, raising=False)

    async def unread(identity, transport=None):
        raise AssertionError("no one has a GitHub connection to read")

    monkeypatch.setattr(reach, "offered", unread)
    goal = _feature(client)

    after = _ended(client, events, tasks, goal, [REGISTERED.upper(), LINKED])

    assert after["repos"] == [REPO, REGISTERED], "only the registered one: the deployment works in no other"
    _, again = _runs(tasks, goal)
    assert again["external_ref"].endswith(":repos") and again["reads"] == [REGISTERED]


def test_a_sysadmin_goal_takes_no_repos(world, offered):  # noqa: F811
    client, events, _, tasks = world
    goal = _feature(client)
    with db.connect(autocommit=True) as conn:
        conn.execute("UPDATE planner.goal SET audience = 'sysadmin' WHERE id = %s", (goal["id"],))
    [task] = _runs(tasks, goal)
    events.emit("plan_summarized", {"summary": "Store.", "gaps": [], "needs_repos": [LINKED]}, task_id=task["id"])

    def change_with(*args, **fields):
        raise AssertionError("a sysadmin goal's repos are not changed")

    async def no_issues(goal):
        return []

    started, after = asyncio.run(
        linked_repos.take(goal, {"version": 1}, task["id"], tasks, events, change_with, no_issues)
    )

    assert not started and after["repos"] == [REPO] and after["audience"] == "sysadmin"
    assert offered == [] and len(_runs(tasks, goal)) == 1


def test_a_change_the_store_refuses_keeps_the_saved_plan_and_starts_no_run(world, offered, monkeypatch):  # noqa: F811
    client, events, _, tasks = world
    refuse = watch.refuse_change

    def refused(conn, goal_id, fields, who):
        if "repo_reasons" in fields:
            raise store.GoalError("the goal changed under the planner")
        return refuse(conn, goal_id, fields, who)

    monkeypatch.setattr(watch, "refuse_change", refused)
    goal = _feature(client)

    after = _ended(client, events, tasks, goal, [LINKED])

    assert after["repos"] == [REPO] and after["plan_task_id"] is None
    assert len(_runs(tasks, goal)) == 1
    plan = client.get(f"/v1/goals/{goal['id']}/plan", headers=OPERATOR).json()["plan"]
    assert plan["version"] == 1 and [d["draft_id"] for d in plan["drafts"]] == ["store"]


def test_a_goal_paused_while_its_plan_is_collected_keeps_the_repos_and_starts_no_run(world, offered, meanwhile):  # noqa: F811
    client, events, _, tasks = world
    goal = _feature(client)
    meanwhile.append(("UPDATE planner.goal SET status = 'paused' WHERE id = %s", ()))

    after = _ended(client, events, tasks, goal, [LINKED])

    assert after["status"] == "paused" and after["repos"] == [REPO, LINKED]
    assert after["plan_task_id"] is None and len(_runs(tasks, goal)) == 1


def test_a_goal_canceled_while_its_plan_is_collected_takes_no_repos_and_starts_no_run(world, offered, meanwhile):  # noqa: F811
    client, events, _, tasks = world
    goal = _feature(client)
    meanwhile.append(("UPDATE planner.goal SET status = 'canceled' WHERE id = %s", ()))

    after = _ended(client, events, tasks, goal, [LINKED])

    assert after["status"] == "canceled" and after["repos"] == [REPO]
    assert offered == [] and len(_runs(tasks, goal)) == 1


def test_a_repo_edit_made_while_the_plan_is_collected_stands(world, offered, meanwhile):  # noqa: F811
    client, events, _, tasks = world
    goal = _feature(client)
    meanwhile.append(("UPDATE planner.goal SET repos = %s WHERE id = %s", ([REPO, EDITED],)))

    after = _ended(client, events, tasks, goal, [LINKED])

    assert after["repos"] == [REPO, EDITED, LINKED]
    _, again = _runs(tasks, goal)
    assert again["external_ref"].endswith(":repos") and again["reads"] == [EDITED, LINKED]
