"""Trying again what a goal set aside (planner/aside_api.py), and what its owner is told and asked."""

import uuid

import pytest
from fastapi.testclient import TestClient

from meta_harness import db
from meta_harness.planner import actions, aside, store, updates
from meta_harness.planner.updates import UpdateError, Written
from meta_harness.supervisor import standing
from meta_harness.supervisor.rules import SET_ASIDE, Decision

from .test_planner import (  # noqa: F401 - migrated and registry are fixtures
    OPERATOR,
    Events,
    FakeTracker,
    _label,
    _no_title,
    migrated,
    registry,
)
from .test_unstick import Tasks
from supervisor.test_causes import _task as recorded


@pytest.fixture
def world():
    from meta_harness.planner.service import create_app

    tasks, events = Tasks(), Events()
    app = create_app(
        events,
        FakeTracker(),
        tasks,
        operator_keys={"op-key": "dave"},
        service_keys={},
        sweep_seconds=0,
        titler=_no_title,
    )
    with TestClient(app) as client:
        # Not started: starting a goal sweeps it in the background, which would look at these issues too.
        body = {"statement": "Fix bugs", "repos": ["davecthomas/meta-harness"], "label": _label(), "start": False}
        goal = client.post("/v1/goals", json=body, headers=OPERATOR).json()
        with db.connect(autocommit=True) as conn:
            conn.execute("UPDATE planner.goal SET autonomy = 'yolo', auto_merge = true WHERE id = %s", (goal["id"],))
        yield client, tasks, events, goal


def _aside(
    goal: dict, tasks: Tasks, status: str = "failed", held: str = "", record: dict | None = None
) -> tuple[str, str]:
    """An issue the goal set aside: its ref, and its task's id, "" for one held before it had a task. record: what
    the task's stop recorded (its reason, kind and facts)."""
    ref, task_id = f"github:{goal['repos'][0]}#{uuid.uuid4().int % 10**9}", ""
    if not held:
        task = tasks.create(external_ref=ref, goal_id=goal["id"], title="t", name="t")
        task.update(record or {}, status=status)
        task_id = task["id"]
    with db.connect(autocommit=True) as conn:
        store.save_link(conn, ref, goal["id"], goal["repos"][0], "open", [], task_id or None)
        conn.execute(
            # In the goal's approved plan, as an issue becomes a task only when it is.
            "UPDATE planner.issue_link SET set_aside = 'why', held_reason = %s, planned_at = now() WHERE ref = %s",
            (held or None, ref),
        )
        if task_id:
            standing.save(conn, task_id, Decision("planner", SET_ASIDE, "every try failed"))
    return ref, task_id


def _link(ref: str) -> dict:
    with db.connect(autocommit=True) as conn:
        return store.link(conn, ref)


def _status(goal: dict, status: str = "") -> str:
    with db.connect(autocommit=True) as conn:
        if status:
            conn.execute(
                "UPDATE planner.goal SET status = %s, plan_approved_at = now() WHERE id = %s", (status, goal["id"])
            )
        return store.get(conn, goal["id"])["status"]


def _retry(client: TestClient, goal: dict, ref: str):
    return client.post(f"/v1/goals/{goal['id']}/set-aside/retry", headers=OPERATOR, json={"ref": ref})


@pytest.mark.parametrize(
    ("status", "took"),
    [
        ("failed", ("retry", "dave", "high")),
        ("review_unresolved", ("retry", "dave", None)),
        ("ready", ("merge", "dave")),
    ],
)
def test_a_stopped_task_of_a_met_goal_is_started_again_and_its_goal_reopened(world, status, took):
    client, tasks, _, goal = world
    ref, task_id = _aside(goal, tasks, status)
    _status(goal, "met")

    answer = _retry(client, goal, ref)

    assert answer.status_code == 200 and answer.json()["reopened"] is True, answer.text
    assert tasks.took == [(task_id, *took)]
    assert _status(goal) == "active" and _link(ref)["set_aside"] is None


@pytest.mark.parametrize(
    ("cause", "complexity", "did"),
    [
        # Only a person lifts these: a stronger model stops the same way, so the task runs again at its own tier.
        ("spend_limit", None, "retried it"),
        ("goal_budget_ended", None, "retried it"),
        # A system outside the task let it down: a plain retry goes on from the work its last run kept.
        ("TimeoutError", None, "retried it"),
        # The work's own end: a stronger model may get past it.
        ("max_turns", "high", "retried it with a stronger model"),
        ("nothing_changed", "high", "retried it with a stronger model"),
    ],
)
def test_run_again_uses_a_stronger_model_only_for_a_failure_that_is_the_works(world, cause, complexity, did):
    """Run again on a failed task reads its recorded cause by the Task Manager's rule (rules.stronger_for), and says
    which retry it made."""
    client, tasks, _, goal = world
    ref, task_id = _aside(goal, tasks, record=recorded(cause))
    _status(goal, "active")

    answer = _retry(client, goal, ref)

    assert answer.status_code == 200 and answer.json()["did"] == did, answer.text
    assert tasks.took == [(task_id, "retry", "dave", complexity)]


def test_a_held_issue_is_released_to_run(world):
    client, tasks, events, goal = world
    ref, _ = _aside(goal, tasks, held="it is the same work as #4")
    _status(goal, "active")

    assert _retry(client, goal, ref).json()["did"] == "released it to run"

    assert _link(ref)["run_anyway"] and tasks.took == []
    assert "issue_released" in [e[0] for e in events.events]


def test_a_retry_that_is_refused_puts_everything_back_and_says_why(world):
    client, tasks, _, goal = world
    ref, task_id = _aside(goal, tasks)
    _status(goal, "met")
    tasks.refuses = task_id
    refused = _retry(client, goal, ref)
    assert refused.status_code == 409 and "not waiting" in refused.json()["detail"]
    assert _status(goal) == "met" and _link(ref)["set_aside"] == "why"

    behind, _ = _aside(goal, tasks, "blocked")
    assert "Try that issue again first" in _retry(client, goal, behind).json()["detail"]
    assert _status(goal) == "met" and _link(behind)["set_aside"] == "why"

    _status(goal, "paused")
    assert "Resume or reopen it" in _retry(client, goal, ref).json()["detail"]
    with db.connect(autocommit=True) as conn:
        conn.execute("UPDATE planner.issue_link SET set_aside = NULL WHERE ref = %s", (ref,))
    assert "is not set aside" in _retry(client, goal, ref).json()["detail"]


@pytest.mark.parametrize("status", ["queued", "running"])
def test_a_task_started_again_is_not_set_aside_by_what_was_last_said_of_it(status):
    """A retry queues the task at once, and its standing is a pass behind. A sweep in between once took it for
    set aside, met the goal, and so had the retry canceled."""
    task = {"id": "t-1", "status": status, "standing": {"situation": SET_ASIDE, "reason": "every try failed"}}
    assert aside.why({"state": "open", "task_id": "t-1"}, task, {"autonomy": "yolo"}) is None


def test_note_keeps_each_reason_records_it_once_and_takes_it_back(world):
    _, tasks, _, goal = world
    ref, task_id = _aside(goal, tasks)
    with db.connect(autocommit=True) as conn:
        conn.execute("UPDATE planner.issue_link SET set_aside = NULL WHERE ref = %s", (ref,))
    task = {"id": task_id, "status": "failed", "standing": {"situation": SET_ASIDE, "reason": "every try failed"}}
    found = {**goal, "autonomy": "yolo"}
    said = Events()
    for _ in range(2):
        aside.note(found, [_link(ref)], [task], said)
    assert _link(ref)["set_aside"] == "every try failed"
    assert [e[0] for e in said.events] == ["issue_set_aside"]
    aside.note(found, [_link(ref)], [{**task, "status": "queued"}], said)
    assert _link(ref)["set_aside"] is None and len(said.events) == 1


def test_note_never_writes_over_an_issue_taken_back_since_it_was_read(world):
    _, tasks, _, goal = world
    ref, task_id = _aside(goal, tasks)
    read = _link(ref)
    with db.connect(autocommit=True) as conn:
        conn.execute("UPDATE planner.issue_link SET set_aside = NULL WHERE ref = %s", (ref,))
    task = {"id": task_id, "status": "failed", "standing": {"situation": SET_ASIDE, "reason": "another reason"}}
    said = Events()
    aside.note({**goal, "autonomy": "yolo"}, [read], [task], said)
    assert _link(ref)["set_aside"] is None and said.events == []


def test_a_goal_met_while_its_work_was_being_started_is_made_active_again(world, monkeypatch):
    client, tasks, _, goal = world
    ref, _ = _aside(goal, tasks)
    _status(goal, "active")
    real = tasks.retry

    def swept_first(*args, **kwargs):
        _status(goal, "met")
        return real(*args, **kwargs)

    monkeypatch.setattr(tasks, "retry", swept_first)
    assert _retry(client, goal, ref).status_code == 200 and _status(goal) == "active"


def _need(links: list[dict], tasks: list[dict]) -> list[str]:
    goal = {"id": "g-1", "status": "active", "autonomy": "yolo", "auto_merge": True, "label": ""}
    return [need["ref"] for need in actions.for_goal(goal, links, tasks)]


def test_what_is_set_aside_asks_nothing_until_the_goal_has_nothing_to_show():
    stuck = {"ref": "a", "state": "open", "task_id": "t-1", "set_aside": "every try failed"}
    copy = {"ref": "b", "state": "open", "task_id": None, "held_reason": "a copy", "set_aside": "a copy"}
    task = {"id": "t-1", "status": "failed", "standing": {"owner": "planner", "situation": SET_ASIDE}}
    done, going = {"ref": "c", "state": "closed"}, {"ref": "d", "state": "open", "task_id": None}
    assert _need([stuck, copy, done], [task]) == [], "the goal ends, and its report lists them"
    assert _need([stuck, copy, going], [task]) == [], "there is still work to do"
    assert sorted(_need([stuck, copy], [task])) == ["a", "b"], "nothing is done, and nothing is left to try"


def test_the_last_report_may_say_the_goal_finished_and_never_that_all_its_work_did():
    issues = [{"ref": "a", "state": "open", "set_aside": "every try failed"}, {"ref": "b", "state": "closed"}]
    ended = {"goal": {"done": True, "open_issues": 1}, "issues": issues}
    updates.written_true(Written("The goal is finished. One task was set aside.", "Every try failed."), ended)
    for said in ("All the tasks are done.", "All tasks merged.", "All the work is complete."):
        with pytest.raises(UpdateError):
            updates.written_true(Written("The goal is finished.", said), ended)
    still = {"goal": {"done": False, "open_issues": 1}, "issues": issues}
    with pytest.raises(UpdateError):
        updates.written_true(Written("The goal is finished.", ""), still)
