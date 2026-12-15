# Created by the meta-harness in run t-6d6cecd00e04:run-1 on harness:local-lean/cli-claude:opus.

"""A plan that names repos the goal's code links to adds the ones its owner can push to, then plans again."""

import pytest

from meta_harness import github_user
from meta_harness.planner import reach

from .test_planner import OPERATOR, migrated, registry  # noqa: F401
from .test_planning import REPO, _feature, draft, world  # noqa: F401

LINKED = "davecthomas/linked-api"
READ_ONLY = "davecthomas/read-only"


@pytest.fixture
def offered(monkeypatch):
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


def test_a_failed_read_of_the_owners_github_keeps_the_plan_and_adds_nothing(world, monkeypatch):  # noqa: F811
    client, events, _, tasks = world

    async def refused(identity, transport=None):
        raise github_user.GitHubUserError("the token was revoked")

    monkeypatch.setattr(reach, "offered", refused)
    goal = _feature(client)

    after = _ended(client, events, tasks, goal, [LINKED])

    assert after["repos"] == [REPO] and after["plan_task_id"] is None
    assert len(_runs(tasks, goal)) == 1
