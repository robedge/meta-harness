"""A repo's time limit that is too low against Postgres (planner/check_limits.py): worked out from the tasks that wait
on it and the base's repair, listed once under one goal, and raised by one issue however often its button is pressed
or by whichever goal."""

import json
import uuid

import pytest

from meta_harness import db
from meta_harness.planner import base_fix, check_limits, needs

from .test_check_limits import FACTS, LOW
from .test_planner import OPERATOR, migrated, registry  # noqa: F401
from .test_planning import REPO, _feature
from .test_planning import world  # noqa: F401

pytestmark = pytest.mark.db


@pytest.fixture
def repo():
    """A repo no other test's tasks or base repair name."""
    name = f"davecthomas/limit-{uuid.uuid4().hex[:8]}"
    yield name
    with db.connect(autocommit=True) as conn:
        conn.execute("DELETE FROM tasks.task WHERE repo = %s", (name,))
        conn.execute("DELETE FROM planner.base_fix WHERE repo = %s", (name,))
        conn.execute("DELETE FROM planner.filing WHERE repo = %s", (name,))


def _goal_on(client, repo: str, statement: str) -> str:
    """An active goal with an approved plan, on repo."""
    goal = _feature(client, repos=[REPO], autonomy="standard", statement=statement)
    with db.connect(autocommit=True) as conn:
        conn.execute(
            "UPDATE planner.goal SET repos = ARRAY[%s], status = 'active', plan_approved_at = now() WHERE id = %s",
            (repo, goal["id"]),
        )
    return goal["id"]


def _waiting(tasks, repo: str, goal_id: str, minutes_ago: int) -> str:
    """A task of the goal whose check stopped at a time limit that is too low, that many minutes ago."""
    task_id = f"t-{uuid.uuid4().hex[:12]}"
    with db.connect(autocommit=True) as conn:
        conn.execute(
            "INSERT INTO tasks.task (id, caller, external_ref, repo, task_type, goal_id, priority, title, description, "
            "acceptance_checks, status, reason_kind, reason_facts, status_changed_at) VALUES (%s, 'planner', %s, %s, "
            "'bug', %s, 0, 'A task', 'Do it.', '[]', 'review_unresolved', 'check_limit_low', %s, "
            "now() - make_interval(mins => %s))",
            (task_id, f"ref-{task_id}", repo, goal_id, json.dumps(FACTS), minutes_ago),
        )
    # As the Task API lists it to the planner.
    tasks.tasks[task_id] = {
        "id": task_id,
        "goal_id": goal_id,
        "repo": repo,
        "status": "review_unresolved",
        "reason_kind": "check_limit_low",
        "reason_facts": FACTS,
        "status_reason": f"{LOW}.",
        "pr_url": f"https://github.com/{repo}/pull/7",
    }
    return task_id


def _needs(tasks, goal_id: str) -> list[dict]:
    return needs.by_id(goal_id, tasks)[1]


def test_a_repos_limit_is_one_need_under_the_goal_whose_task_waited_longest(world, repo):  # noqa: F811
    client, events, tracker, tasks = world
    first, second = _goal_on(client, repo, "Add exports"), _goal_on(client, repo, "Add imports")
    _waiting(tasks, repo, second, 30)
    _waiting(tasks, repo, first, 20)
    _waiting(tasks, repo, first, 10)

    [need] = _needs(tasks, second)
    assert (need["action"], need["asks"], need["repo"]) == (check_limits.ACTION, "Raise the time limit", repo)
    assert need["what"] == f"In {repo}, {LOW}. 3 tasks wait for it to be raised."
    assert needs.key_of(need) == f"{check_limits.ACTION}:{repo}", "kept by its repo on every page"
    assert _needs(tasks, first) == [], "no task of either goal is asked about"


def test_the_button_files_one_issue_however_often_and_by_whichever_goal_it_is_pressed(world, repo):  # noqa: F811
    client, events, tracker, tasks = world
    first, second = _goal_on(client, repo, "Add exports"), _goal_on(client, repo, "Add imports")
    _waiting(tasks, repo, first, 30)
    _waiting(tasks, repo, second, 20)

    started = client.post(f"/v1/goals/{first}/check-limit", headers=OPERATOR)

    assert started.status_code == 200, started.text
    [ref] = started.json()["started"]
    [issue] = tracker.created
    assert issue.ref == ref and issue.repo == repo and issue.title == f"{LOW[:1].upper()}{LOW[1:]}"
    assert "2 wait now" in issue.body and "## Acceptance checks" in issue.body
    assert [t for t, _ in events.events].count("check_limit_raise_started") == 1
    assert _needs(tasks, first) == [] and _needs(tasks, second) == []
    [entry] = check_limits.of_repos([repo]).values()
    assert entry.raising == {("console web app", 600): ref}, "each waiting task's wait names it"

    for goal_id in (first, second):
        again = client.post(f"/v1/goals/{goal_id}/check-limit", headers=OPERATOR)
        assert again.status_code == 409 and "Reload the page" in again.json()["detail"]
    assert len(tracker.created) == 1

    # Its issue closed and the check still stops there: the need is listed again, and a new press files anew.
    with db.connect(autocommit=True) as conn:
        conn.execute("UPDATE planner.issue_link SET state = 'closed' WHERE ref = %s", (ref,))
    assert [n["action"] for n in _needs(tasks, first)] == [check_limits.ACTION]


def test_a_base_check_whose_limit_is_too_low_with_no_waiting_task_lists_the_need(world, repo, monkeypatch):  # noqa: F811
    client, _, _, tasks = world
    goal_id = _goal_on(client, repo, "Add exports")
    checks = [
        {
            "command": "console web app",
            "host": True,
            "next": "limit_too_low",
            "limit_seconds": 600,
            "usual_seconds": 480,
        }
    ]
    with db.connect(autocommit=True) as conn:
        conn.execute(
            "INSERT INTO planner.base_fix (repo, commit_sha, goal_id, checks) VALUES (%s, 'b0', %s, %s)",
            (repo.lower(), goal_id, json.dumps(checks)),
        )
    monkeypatch.setattr(base_fix, "still_fails", lambda name: True)

    found = _needs(tasks, goal_id)

    assert [n["action"] for n in found] == [check_limits.ACTION], "the base's own need says nothing of the limit"
    assert found[0]["what"] == f"In {repo.lower()}, {LOW}."
