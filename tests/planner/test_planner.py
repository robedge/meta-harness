import asyncio
import copy
import dataclasses
import time
import uuid
from decimal import Decimal

import pytest
from fastapi.testclient import TestClient

from meta_harness import db, kept, migrations, passes
from meta_harness.events.types import CHANGES
from meta_harness.planner import label_watch
from meta_harness.planner import service as planner_service
from meta_harness.planner import tracker as tracker_module
from meta_harness.planner.service import create_app
from meta_harness.planner.tracker import Issue, depends_on
from meta_harness.tasks.client import TaskApiError
import checks_said

pytestmark = pytest.mark.db
OPERATOR = {"Authorization": "Bearer op-key"}


@pytest.fixture(autouse=True)
def registry(monkeypatch):
    """The example repo registry, whatever the machine has: CI has no config/repos.local.json."""
    from meta_harness.planner import repos
    from meta_harness.run_service.paths import REPO_ROOT

    monkeypatch.setenv("MH_REPOS_CONFIG", str(REPO_ROOT / "config" / "repos.example.json"))
    monkeypatch.delenv("MH_CONFIG_SOURCE", raising=False)
    repos._file_registry.cache_clear()
    yield
    repos._file_registry.cache_clear()


@pytest.fixture(scope="module", autouse=True)
def migrated():
    try:
        with db.connect() as conn:
            migrations.apply(conn)
    except Exception as err:  # noqa: BLE001
        pytest.skip(f"no Postgres at {db.database_url()}: {err}")


class Events:
    def __init__(self):
        self.events = []
        self.stored: dict[str, dict] = {}

    def emit(self, event_type, payload=None, **fields):
        self.events.append((event_type, payload or {}))
        event_id = fields.get("event_id") or uuid.uuid4().hex
        if event_id not in self.stored:
            position = len(self.stored) + 1
            event = {"position": position, "event_type": event_type, "payload": payload or {}, **fields}
            self.stored[event_id] = event
            # What the planner's pass that follows the stream does once it reads the event (kept.follow).
            kept.drop(*CHANGES.get(event_type, ()))
        return event_id

    def read(self, from_position=0, limit=500, before_position=None, **filters):
        since = filters.pop("since", None)

        def wanted(event):
            tags = event.get("tags") or {}
            if since is not None and str(event.get("time_utc") or "") < since:
                return False
            return all(str(event.get(k, tags.get(k))) in v.split(",") for k, v in filters.items())

        found = [
            e for e in self.stored.values() if from_position < e["position"] < (before_position or 2**62) and wanted(e)
        ][-limit if before_position else None :][:limit]
        return {"events": found, "next_position": found[-1]["position"] if found else from_position}

    def types(self):
        return [t for t, _ in self.events]


def looks() -> int:
    """How many looks at one goal's label a request has started behind it (label_watch.look): one when a
    watching goal is made, when its watch is turned on again and when it resumes."""
    return passes.status(label_watch.ONE_GOAL).runs


def look_ended(before: int) -> None:
    """Wait for the look a request started behind it, after `before` of them, to end: a test then reads what
    the look did, and its own next look of the goal is not turned away as a second one."""
    status = passes.status(label_watch.ONE_GOAL)
    deadline = time.monotonic() + 10
    while time.monotonic() < deadline:
        if status.runs > before and status.last_ended is not None and status.last_ended >= status.last_started:
            return
        time.sleep(0.01)
    raise AssertionError("the look the request started did not end")


class FakeTracker:
    def __init__(self):
        self.issues: dict[str, Issue] = {}

    def add(self, repo, number, body="", labels=("mh:test",), state="open", title="Fix it"):
        ref = tracker_module.ref_for(repo, number)
        self.issues[ref] = Issue(
            ref=ref,
            repo=repo,
            number=number,
            title=title,
            body=body,
            labels=list(labels),
            state=state,
            depends_on=depends_on(repo, body),
            checks=tracker_module.acceptance_checks(body),
            paths=tracker_module.issue_paths(body),
        )
        return ref

    async def list_open(self, repo, label):
        return [
            i
            for i in self.issues.values()
            if i.repo == repo and i.state == "open" and (label is None or label in i.labels)
        ]

    async def list_assigned(self, repo):
        return []

    async def list_labeled(self, label, repos):
        """The open issues with the label, for a watching goal's look: in the repos given, or in every repo."""
        limit = {r.lower() for r in repos}
        return [
            i
            for i in self.issues.values()
            if i.state == "open" and label in i.labels and (not limit or not i.repo or i.repo.lower() in limit)
        ]

    async def read(self, ref):
        return self.issues[ref]

    async def comment(self, ref, body):
        self.comments = [*getattr(self, "comments", []), (ref, body)]
        return ""

    async def link_branch(self, ref, url, branch):
        self.branches = [*getattr(self, "branches", []), (ref, url)]


class FakeTasks:
    def __init__(self):
        self.tasks: dict[str, dict] = {}
        # The operator messages sent to tasks: (task id, when), such as a goal's pause.
        self.messages: list[tuple[str, str]] = []

    def message(self, task_id, when, text="", actor=None):
        self.messages.append((task_id, when))
        return {"id": len(self.messages)}

    def create(self, **task):
        for existing in self.tasks.values():
            if existing["external_ref"] == task["external_ref"]:
                # As the Task API does: a canceled task is made over from what is submitted, and queued.
                if existing["status"] == "canceled":
                    existing.update({k: v for k, v in task.items() if v is not None}, status="queued")
                    self.renewed = [*getattr(self, "renewed", []), existing["id"]]
                return existing
        # As long as a real id, and never one already given: two tasks with one id were one task.
        task_id = f"t-{uuid.uuid4().hex[:12]}"
        while task_id in self.tasks:
            task_id = f"t-{uuid.uuid4().hex[:12]}"
        self.tasks[task_id] = {**task, "id": task_id, "status": "blocked" if task.get("depends_on") else "queued"}
        return self.tasks[task_id]

    def get(self, task_id):
        if task_id not in self.tasks:
            raise TaskApiError(404, "no such task")
        return self.tasks[task_id]

    def set_status(self, task_id, status, reason=None, **fields):
        self.tasks[task_id]["status"] = status
        return self.tasks[task_id]

    def cancel(self, task_id, reason="", actor=None):
        self.tasks[task_id]["status"] = "canceled"
        return self.tasks[task_id]

    def retry(self, task_id, max_usd=None, actor=None):
        self.retried = [*getattr(self, "retried", []), (task_id, actor)]
        self.tasks[task_id]["status"] = "queued"
        return self.tasks[task_id]

    def list(self, statuses=None, goal_id=None, limit=100):
        found = [
            t
            for t in self.tasks.values()
            if (not statuses or t["status"] in statuses) and (not goal_id or t.get("goal_id") == goal_id)
        ]
        return found[:limit]

    def held_by(self, owner, limit=200):
        return [t for t in self.tasks.values() if (t.get("standing") or {}).get("owner") == owner][:limit]

    def page(self, statuses=None, goal_id=None, limit=25, offset=0):
        found = self.list(statuses, goal_id, len(self.tasks))
        return {"tasks": found[offset : offset + limit], "total": len(found), "offset": offset, "limit": limit}


@pytest.fixture
def parts():
    return Events(), FakeTracker(), FakeTasks()


async def _no_title(statement: str):
    """A titler that fails, as with no HTTP Gateway: a test never calls a model."""
    from meta_harness.planner.drafting import DraftError

    raise DraftError("no model in tests")


@pytest.fixture
def api(parts):
    events, tracker, tasks = parts
    app = create_app(
        events, tracker, tasks, operator_keys={"op-key": "dave"}, service_keys={}, sweep_seconds=0, titler=_no_title
    )
    with TestClient(app) as client:
        yield client


def _label() -> str:
    return f"mh:test-{uuid.uuid4().hex[:6]}"


def test_depends_on_reads_same_repo_and_other_repo_refs():
    body = "Fix it.\n\nDepends on: #12, davecthomas/ai-api-unified#7\n"
    assert depends_on("davecthomas/meta-harness", body) == [
        "github:davecthomas/meta-harness#12",
        "github:davecthomas/ai-api-unified#7",
    ]


def test_paths_lines_name_the_areas_an_issue_changes():
    body = "Fix it.\n\nPaths: `console/src/features/goals/`, ./src/meta_harness/planner\npaths: docs, console/src/features/goals\n"
    assert tracker_module.issue_paths(body) == ["console/src/features/goals", "src/meta_harness/planner", "docs"]
    assert tracker_module.issue_paths("No paths here.") == []


def test_a_goals_spend_lists_its_tasks_dearest_first_and_totals_by_kind_of_run(api, parts):
    events, tracker, tasks = parts
    label = _label()
    goal = api.post(
        "/v1/goals",
        json={"statement": "Fix bugs", "repos": ["davecthomas/meta-harness"], "label": label, "max_usd": "10"},
        headers=OPERATOR,
    ).json()
    for title in ("Cheap", "Dear"):
        tracker.add("davecthomas/meta-harness", _number(), body="Broken.", labels=[label], title=title)
    _sweep(api, goal)
    by_title = {t["title"]: t["id"] for t in tasks.tasks.values() if t.get("goal_id") == goal["id"]}

    def ran(task_id: str, attempt: int, tier: str, usd: str) -> None:
        payload = {
            "attempt": attempt,
            "tier": tier,
            "candidate": "harness:a/b:c",
            "spent_usd": usd,
            "status": "FINISHED",
        }
        events.emit("attempt_finished", payload, task_id=task_id, run_id=f"{task_id}:run-{attempt}")

    ran(by_title["Cheap"], 1, "standard", "0.50")
    ran(by_title["Dear"], 1, "complex", "4.00")
    ran(by_title["Dear"], 2, "review", "0.25")
    ran(by_title["Dear"], 3, "fix", "1.00")

    shown = api.get(f"/v1/goals/{goal['id']}/spend", headers=OPERATOR).json()

    assert Decimal(shown["usd"]) == Decimal("5.75") and Decimal(shown["max_usd"]) == Decimal("10")
    assert [(t["title"], Decimal(t["usd"]), t["runs"]) for t in shown["tasks"]] == [
        ("Dear", Decimal("5.25"), 3),
        ("Cheap", Decimal("0.50"), 1),
    ]
    assert {k: Decimal(v) for k, v in shown["by_kind"].items()} == {
        "task": Decimal("4.50"),
        "review": Decimal("0.25"),
        "fix": Decimal("1.00"),
    }


def test_a_goals_issues_carry_their_titles_which_each_sweep_refreshes(api, parts):
    events, tracker, tasks = parts
    label = _label()
    goal = api.post(
        "/v1/goals",
        json={"statement": "Fix bugs", "repos": ["davecthomas/meta-harness"], "label": label},
        headers=OPERATOR,
    ).json()
    ref = tracker.add("davecthomas/meta-harness", _number(), body="Broken.", labels=[label], title="Crash on save")
    _sweep(api, goal)

    shown = api.get(f"/v1/goals/{goal['id']}/issues", headers=OPERATOR).json()["issues"]
    assert [(i["ref"], i["title"]) for i in shown] == [(ref, "Crash on save")]

    tracker.issues[ref].title = "Crash on save, with a retry"
    _sweep(api, goal)
    shown = api.get(f"/v1/goals/{goal['id']}/issues", headers=OPERATOR).json()["issues"]
    assert shown[0]["title"] == "Crash on save, with a retry"


def test_a_goal_is_served_with_its_moves_and_its_issues_with_where_each_stands(api, parts):
    """The console draws these and decides none of them (planner/goal_moves.py, planner/board.py)."""
    events, tracker, tasks = parts
    label = _label()
    goal = api.post(
        "/v1/goals",
        json={"statement": "Fix bugs", "repos": ["davecthomas/meta-harness"], "label": label},
        headers=OPERATOR,
    ).json()
    tracker.add("davecthomas/meta-harness", _number(), body="Broken.", labels=[label], title="Crash on save")
    _sweep(api, goal)

    read = api.get(f"/v1/goals/{goal['id']}", headers=OPERATOR).json()
    assert read["moves"][-1] == "cancel" and read["budget_alert"]["state"] == "ok" and read["ended"] is False
    listed = api.get("/v1/goals", headers=OPERATOR).json()["goals"]
    assert all("moves" in g and "budget_alert" in g for g in listed)

    shown = api.get(f"/v1/goals/{goal['id']}/issues", headers=OPERATOR).json()["issues"]
    assert {"column", "says", "held_by_system", "fixable", "remove_effect", "set_aside_retry"} <= set(shown[0])
    assert shown[0]["column"] in ("queued", "running") and shown[0]["held_by_system"] is None

    effect = api.get(f"/v1/goals/{goal['id']}/cancel-effects", headers=OPERATOR).json()
    assert set(effect) == {"goal_id", "canceled", "stopped", "left"}


async def test_a_task_gets_its_issues_paths(api, parts):
    events, tracker, tasks = parts
    label = _label()
    goal = api.post(
        "/v1/goals",
        json={"statement": "Fix bugs", "repos": ["davecthomas/meta-harness"], "label": label},
        headers=OPERATOR,
    ).json()
    named = tracker.add("davecthomas/meta-harness", _number(), body="Broken.\n\nPaths: docs\n", labels=[label])
    unnamed = tracker.add("davecthomas/meta-harness", _number(), body="Broken.", labels=[label])
    _sweep(api, goal)
    by_ref = {t["external_ref"]: t for t in tasks.tasks.values()}
    assert by_ref[named]["paths"] == ["docs"]
    assert by_ref[unnamed]["paths"] is None


def test_a_goal_needs_registered_repos_and_a_built_modality(api):
    base = {"statement": "Fix bugs", "label": _label()}
    assert api.post("/v1/goals", json={**base, "repos": ["someone/else"]}, headers=OPERATOR).status_code == 422
    unbuilt = {**base, "repos": ["davecthomas/meta-harness"], "modality": "new-system"}
    refused = api.post("/v1/goals", json=unbuilt, headers=OPERATOR)
    assert refused.status_code == 422 and "needs phases" in refused.json()["detail"]
    assert api.post("/v1/goals", json={**base, "repos": ["davecthomas/meta-harness"]}).status_code == 401


async def test_a_sweep_turns_labeled_issues_into_tasks_once(api, parts):
    events, tracker, tasks = parts
    label = _label()
    goal = api.post(
        "/v1/goals",
        json={"statement": "Fix bugs", "repos": ["davecthomas/meta-harness"], "label": label},
        headers=OPERATOR,
    ).json()
    with_checks = tracker.add(
        "davecthomas/meta-harness",
        _number(),
        body="Broken.\n\n## Acceptance checks\n- `make test`\n",
        labels=[label],
    )
    defaults = tracker.add("davecthomas/meta-harness", _number(), body="Also broken.", labels=[label])
    _sweep(api, goal)
    again = _sweep(api, goal)
    assert again["joined"] == []
    assert len(tasks.tasks) == 2
    by_ref = {t["external_ref"]: t for t in tasks.tasks.values()}
    assert by_ref[with_checks]["acceptance_checks"] == ["make test"]
    assert by_ref[defaults]["acceptance_checks"] == ["uv sync", "uv run ruff check .", "uv run pytest -q"]
    assert by_ref[with_checks]["goal_id"] == goal["id"]
    shown = api.get(f"/v1/goals/{goal['id']}", headers=OPERATOR).json()
    assert {i["ref"] for i in shown["issues"]} == {with_checks, defaults}


async def test_a_task_waits_on_an_open_dependency_and_is_released_when_it_closes(api, parts):
    events, tracker, tasks = parts
    label = _label()
    goal = api.post(
        "/v1/goals",
        json={"statement": "Fix bugs", "repos": ["davecthomas/meta-harness"], "label": label},
        headers=OPERATOR,
    ).json()
    # A fresh number: issue links persist across runs, so a reused one may belong to an older goal.
    n = _number()
    first = tracker.add("davecthomas/meta-harness", n, labels=[label])
    second = tracker.add("davecthomas/meta-harness", n + 1, body=f"Depends on: #{n}", labels=[label])
    _sweep(api, goal)
    by_ref = {t["external_ref"]: t for t in tasks.tasks.values()}
    assert by_ref[second]["status"] == "blocked"
    tracker.issues[first].state = "closed"
    _sweep(api, goal)
    assert by_ref[second]["status"] == "queued"
    issues = {i["ref"]: i for i in api.get(f"/v1/goals/{goal['id']}", headers=OPERATOR).json()["issues"]}
    assert issues[first]["state"] == "closed"
    assert events.types().count("task_unblocked") == 1


def _stored(events, event_type: str) -> list[dict]:
    """The events of a type the event service stored: one sent twice with the same id is stored once."""
    return [e for e in events.stored.values() if e["event_type"] == event_type]


async def test_a_task_blocked_again_records_its_next_unblock_and_a_pass_over_the_same_unblock_does_not(api, parts):
    events, tracker, tasks = parts
    label = _label()
    goal = _goal(api, label)
    n = _number()
    first = tracker.add(REPO, n, labels=[label])
    second = tracker.add(REPO, n + 1, body=f"Depends on: #{n}", labels=[label])
    _sweep(api, goal)
    task = next(t for t in tasks.tasks.values() if t["external_ref"] == second)
    tracker.issues[first].state = "closed"
    _sweep(api, goal)
    assert task["status"] == "queued" and len(_stored(events, "task_unblocked")) == 1

    # A second pass that saw the same wait, as one that raced the first does, records nothing more.
    task["status"] = "blocked"
    _sweep(api, goal)
    assert len(_stored(events, "task_unblocked")) == 1, "the same unblock is one event"

    # A person retries the task, which waits on its dependencies again, and the next pass releases it again.
    task.update(status="blocked", status_changed_at="2026-12-11T10:00:00+00:00")
    _sweep(api, goal)
    assert task["status"] == "queued" and len(_stored(events, "task_unblocked")) == 2, "a new unblock is recorded"


async def test_an_issue_closed_again_after_a_reopen_records_its_close_again_and_one_close_is_one_event(api, parts):
    from meta_harness.planner import store

    events, tracker, tasks = parts
    label = _label()
    goal = _goal(api, label)
    ref = tracker.add(REPO, _number(), labels=[label])
    # A second issue stays open, so the goal is not met when the first closes.
    tracker.add(REPO, _number(), labels=[label])
    _sweep(api, goal)

    def closes() -> int:
        return len([e for e in _stored(events, "issue_closed") if e["payload"]["ref"] == ref])

    tracker.issues[ref].state = "closed"
    _sweep(api, goal)
    _sweep(api, goal)
    assert closes() == 1, "a close is recorded once, however many passes see it"

    # The issue is opened again, the goal takes it up again, and it closes a second time.
    tracker.issues[ref].state = "open"
    with db.connect(autocommit=True) as conn:
        assert store.reopen_link(conn, goal["id"], ref)
    _sweep(api, goal)
    assert next(t for t in tasks.tasks.values() if t["external_ref"] == ref)["status"] == "queued"
    tracker.issues[ref].state = "closed"
    _sweep(api, goal)

    assert closes() == 2, "the second close is a new event"
    assert {i["ref"]: i["state"] for i in api.get(f"/v1/goals/{goal['id']}", headers=OPERATOR).json()["issues"]}[
        ref
    ] == "closed"


def _sweep(api, goal) -> dict:
    response = api.post(f"/v1/goals/{goal['id']}/sweep", headers=OPERATOR)
    assert response.status_code == 200, response.text
    return response.json()


async def test_a_paused_goal_is_not_swept_now(api):
    goal = api.post(
        "/v1/goals",
        json={"statement": "Fix bugs", "repos": ["davecthomas/meta-harness"], "label": _label()},
        headers=OPERATOR,
    ).json()
    assert api.post(f"/v1/goals/{goal['id']}/pause", headers=OPERATOR).json()["status"] == "paused"
    assert api.post(f"/v1/goals/{goal['id']}/sweep", headers=OPERATOR).status_code == 409
    assert api.post(f"/v1/goals/{goal['id']}/resume", headers=OPERATOR).json()["status"] == "active"


async def test_pausing_a_goal_tells_its_running_tasks_and_resuming_tells_them_again(api, parts):
    """A coding run stops after its turn and holds while the goal is paused (VL-15196): each running task of the
    goal is told, and no other task is."""
    _, _, tasks = parts
    goal = api.post(
        "/v1/goals",
        json={"statement": "Fix bugs", "repos": ["davecthomas/meta-harness"], "label": _label()},
        headers=OPERATOR,
    ).json()
    running = tasks.create(title="Running", goal_id=goal["id"], external_ref="x-1")
    tasks.set_status(running["id"], "running")
    tasks.create(title="Queued", goal_id=goal["id"], external_ref="x-2")
    other = tasks.create(title="Another goal's", goal_id="g-other", external_ref="x-3")
    tasks.set_status(other["id"], "running")

    assert api.post(f"/v1/goals/{goal['id']}/pause", headers=OPERATOR).json()["status"] == "paused"
    assert tasks.messages == [(running["id"], "pause")]
    assert api.post(f"/v1/goals/{goal['id']}/resume", headers=OPERATOR).json()["status"] == "active"
    assert tasks.messages == [(running["id"], "pause"), (running["id"], "resume")]


async def test_a_pause_the_task_service_cannot_pass_on_still_pauses_the_goal_and_says_why(api, parts, caplog):
    from meta_harness.tasks.client import TaskApiError

    _, _, tasks = parts
    goal = api.post(
        "/v1/goals",
        json={"statement": "Fix bugs", "repos": ["davecthomas/meta-harness"], "label": _label()},
        headers=OPERATOR,
    ).json()
    first = tasks.create(title="One", goal_id=goal["id"], external_ref="y-1")
    second = tasks.create(title="Two", goal_id=goal["id"], external_ref="y-2")
    for task in (first, second):
        tasks.set_status(task["id"], "running")
    sent = tasks.message

    def refuse_first(task_id, when, text="", actor=None):
        if task_id == first["id"]:
            raise TaskApiError(409, "it is no longer running")
        return sent(task_id, when, text, actor)

    tasks.message = refuse_first
    with caplog.at_level("ERROR"):
        assert api.post(f"/v1/goals/{goal['id']}/pause", headers=OPERATOR).json()["status"] == "paused"
    assert tasks.messages == [(second["id"], "pause")]
    assert any(f"task {first['id']} was not told the goal's pause" in r.getMessage() for r in caplog.records)

    def unreadable(*args, **kwargs):
        raise TaskApiError(502, "the task service is down")

    tasks.list = unreadable
    with caplog.at_level("ERROR"):
        assert api.post(f"/v1/goals/{goal['id']}/resume", headers=OPERATOR).json()["status"] == "active"
    assert any("could not read its running tasks to say it was resumed" in r.getMessage() for r in caplog.records)


async def test_a_created_goal_starts_at_once_by_default(api, parts):
    events, _, _ = parts
    goal = api.post(
        "/v1/goals",
        json={"statement": "Fix bugs", "repos": ["davecthomas/meta-harness"], "label": _label()},
        headers=OPERATOR,
    ).json()
    assert goal["status"] == "active"
    assert goal["started_at"] is not None
    [created] = [p for t, p in events.events if t == "goal_created"]
    assert created["start"] is True


async def test_a_goal_saved_without_starting_takes_in_nothing_until_it_starts(api, parts):
    events, tracker, tasks = parts
    label = _label()
    goal = api.post(
        "/v1/goals",
        json={"statement": "Fix bugs", "repos": ["davecthomas/meta-harness"], "label": label, "start": False},
        headers=OPERATOR,
    ).json()
    assert goal["status"] == "paused"
    assert goal["started_at"] is None
    [created] = [p for t, p in events.events if t == "goal_created"]
    assert created["start"] is False
    tracker.add("davecthomas/meta-harness", _number(), body="Broken.", labels=[label])
    assert api.post(f"/v1/goals/{goal['id']}/sweep", headers=OPERATOR).status_code == 409
    shown = api.get(f"/v1/goals/{goal['id']}", headers=OPERATOR).json()
    assert shown["started_at"] is None
    assert shown["issues"] == []
    assert tasks.tasks == {}

    started = api.post(f"/v1/goals/{goal['id']}/resume", headers=OPERATOR).json()
    assert started["status"] == "active"
    assert started["started_at"] is not None
    # Planned first, as every goal is: here its plan is approved as it is (conftest.plans_approved_as_is).
    [changed] = [p for t, p in events.events if t == "goal_changed"]
    assert changed["changes"]["status"] == {"from": "paused", "to": "planning"}
    # Approving its plan sweeps it (activate); here the plan was approved as it is, so the test sweeps.
    assert api.post(f"/v1/goals/{goal['id']}/sweep", headers=OPERATOR).status_code == 200
    assert len(tasks.tasks) == 1

    api.post(f"/v1/goals/{goal['id']}/pause", headers=OPERATOR)
    again = api.post(f"/v1/goals/{goal['id']}/resume", headers=OPERATOR).json()
    assert again["started_at"] == started["started_at"]


# --- A goal's end: met on its own, completed by hand, reopened ---------------------------------------


def _goal(api, label) -> dict:
    response = api.post(
        "/v1/goals",
        json={"statement": "Fix bugs", "repos": ["davecthomas/meta-harness"], "label": label},
        headers=OPERATOR,
    )
    assert response.status_code == 201, response.text
    return response.json()


async def test_a_goal_is_met_when_its_last_issue_closes_and_its_tasks_are_done(api, parts):
    events, tracker, tasks = parts
    label = _label()
    goal = _goal(api, label)
    assert _sweep(api, goal)["met"] is False, "a goal that never held an issue waits for its first one"
    ref = tracker.add("davecthomas/meta-harness", _number(), labels=[label])
    _sweep(api, goal)
    [task] = [t for t in tasks.tasks.values() if t["external_ref"] == ref]
    # Its own pull request merged and closed the issue; its workflow still waits on the merge commit's checks.
    tracker.issues[ref].state = "closed"
    task["status"] = "running"
    task["pr_url"] = "local-pull-request"
    assert _sweep(api, goal)["met"] is False, "a running task keeps the goal open"
    assert api.get(f"/v1/goals/{goal['id']}", headers=OPERATOR).json()["status"] == "active"
    task["status"] = "closed"

    assert _sweep(api, goal)["met"] is True

    shown = api.get(f"/v1/goals/{goal['id']}", headers=OPERATOR).json()
    assert shown["status"] == "met" and shown["closed_at"]
    met = [p for t, p in events.events if t == "goal_met"]
    assert met[-1]["goal_id"] == goal["id"]
    changed = [p for t, p in events.events if t == "goal_changed" and p["goal_id"] == goal["id"]]
    assert changed[-1]["changes"] == {"status": {"from": "active", "to": "met"}}


async def test_a_goal_whose_label_picks_up_a_new_issue_stays_active(api, parts):
    _, tracker, tasks = parts
    label = _label()
    goal = _goal(api, label)
    first = tracker.add("davecthomas/meta-harness", _number(), labels=[label])
    _sweep(api, goal)
    tracker.issues[first].state = "closed"
    for t in tasks.tasks.values():
        t["status"] = "closed"
    second = tracker.add("davecthomas/meta-harness", _number(), labels=[label])

    result = _sweep(api, goal)

    assert result["met"] is False and second in result["joined"]
    assert api.get(f"/v1/goals/{goal['id']}", headers=OPERATOR).json()["status"] == "active"


async def test_a_reopened_goal_takes_in_its_newly_opened_issue(api, parts):
    events, tracker, tasks = parts
    label = _label()
    goal = _goal(api, label)
    first = tracker.add("davecthomas/meta-harness", _number(), labels=[label])
    _sweep(api, goal)
    tracker.issues[first].state = "closed"
    for t in tasks.tasks.values():
        t["status"] = "closed"
    assert _sweep(api, goal)["met"] is True
    assert api.post(f"/v1/goals/{goal['id']}/sweep", headers=OPERATOR).status_code == 409, "a met goal takes nothing"
    second = tracker.add("davecthomas/meta-harness", _number(), labels=[label])
    assert api.post(f"/v1/goals/{goal['id']}/resume", headers=OPERATOR).status_code == 409, "resume is not reopen"

    reopened = api.post(f"/v1/goals/{goal['id']}/reopen", headers=OPERATOR)
    assert reopened.status_code == 200, reopened.text
    assert reopened.json()["status"] == "active" and reopened.json()["closed_at"] is None
    _sweep(api, goal)

    assert any(t["external_ref"] == second and t["goal_id"] == goal["id"] for t in tasks.tasks.values())
    shown = api.get(f"/v1/goals/{goal['id']}", headers=OPERATOR).json()
    assert shown["status"] == "active" and second in {i["ref"] for i in shown["issues"]}
    moves = [p["changes"]["status"] for t, p in events.events if t == "goal_changed" and p["goal_id"] == goal["id"]]
    assert moves == [{"from": "active", "to": "met"}, {"from": "met", "to": "active"}]


def test_an_operator_completes_a_goal_and_reopens_a_canceled_one(api, parts):
    events, _, _ = parts
    goal = _goal(api, _label())
    assert api.post(f"/v1/goals/{goal['id']}/pause", headers=OPERATOR).json()["status"] == "paused"

    completed = api.post(f"/v1/goals/{goal['id']}/complete", headers=OPERATOR).json()

    assert completed["status"] == "met" and completed["closed_at"]
    assert [p for t, p in events.events if t == "goal_met"][-1] == {
        "goal_id": goal["id"],
        "reason": "completed by dave",
    }
    assert api.post(f"/v1/goals/{goal['id']}/reopen", headers=OPERATOR).json()["status"] == "active"
    assert api.post(f"/v1/goals/{goal['id']}/cancel", headers=OPERATOR).json()["status"] == "canceled"
    assert api.post(f"/v1/goals/{goal['id']}/complete", headers=OPERATOR).status_code == 409
    assert api.post(f"/v1/goals/{goal['id']}/reopen", headers=OPERATOR).json()["status"] == "active"


def test_a_goal_saved_without_starting_is_not_checked(api, parts, conn):
    from meta_harness.planner import store

    goal = _goal(api, _label())
    store.update(conn, goal["id"], status="paused")
    assert store.update(conn, goal["id"], only_if="active", status="met")[1] == {}
    assert store.get(conn, goal["id"])["status"] == "paused"


# --- Goals from labels --------------------------------------------------------------------------------

REPO = "davecthomas/meta-harness"


def _number() -> int:
    """An issue number no other test uses, in this run or an earlier one: the other tests take numbers under
    11000, and links persist in a database that is kept between runs. The range is wide enough that thousands
    of kept links do not collide with a new one; a narrower one made tests fail now and then."""
    return 1_000_000 + uuid.uuid4().int % 10**15


def test_labels_are_listed_with_their_open_issue_counts(api, parts):
    _, tracker, _ = parts
    label = _label()
    tracker.add(REPO, _number(), labels=[label, "bug"])
    tracker.add(REPO, _number(), labels=[label])
    tracker.add(REPO, _number(), labels=[label], state="closed")

    found = api.get("/v1/labels", params={"repo": REPO}, headers=OPERATOR).json()

    row = next(r for r in found["labels"] if r["label"] == label)
    assert row == {"label": label, "total": 2, "repos": {REPO: 2}, "held": 0, "held_by": []}
    assert api.get("/v1/labels", params={"repo": "someone/else"}, headers=OPERATOR).status_code == 404
    assert api.get("/v1/labels").status_code == 401


def test_a_tracker_that_keeps_its_projects_labels_is_asked_for_them_and_for_no_issue(api, parts, monkeypatch):
    """Jira: reading every issue in full to count labels took 22 seconds a lookup."""
    _, tracker, _ = parts
    label = _label()
    epic, held = f"jira:P-{_number()}", f"jira:P-{_number()}"

    async def open_labels():
        return [(held, [label, "bug"]), (f"jira:P-{_number()}", [label]), (epic, [label])]

    async def list_open(repo, wanted):
        raise AssertionError("no issue is read for the labels")

    monkeypatch.setattr(tracker, "open_labels", open_labels, raising=False)
    monkeypatch.setattr(tracker, "list_open", list_open)
    monkeypatch.setattr("meta_harness.planner.epics.among", lambda refs: {epic} & set(refs))
    monkeypatch.setattr("meta_harness.planner.store.holders", lambda conn, refs: {held: "g-1"} if held in refs else {})

    found = api.get("/v1/labels", headers=OPERATOR).json()

    row = next(r for r in found["labels"] if r["label"] == label)
    assert row == {"label": label, "total": 2, "repos": {}, "held": 1, "held_by": ["g-1"], "everywhere": True}


async def test_a_labels_issues_show_which_open_goal_holds_each(api, parts):
    _, tracker, _ = parts
    label = _label()
    held = tracker.add(REPO, _number(), labels=[label])
    goal = api.post("/v1/goals", json={"statement": "Fix", "repos": [REPO], "label": label}, headers=OPERATOR).json()
    _sweep(api, goal)
    free = tracker.add(REPO, _number(), labels=[label], title="Not held yet")

    listed = api.get(f"/v1/repos/{REPO}/issues", params={"label": label}, headers=OPERATOR).json()

    by_ref = {i["ref"]: i for i in listed["issues"]}
    assert by_ref[held]["held_by"] == goal["id"]
    assert by_ref[free]["held_by"] is None and by_ref[free]["title"] == "Not held yet"
    api.post(f"/v1/goals/{goal['id']}/cancel", headers=OPERATOR)
    again = api.get(f"/v1/repos/{REPO}/issues", params={"label": label}, headers=OPERATOR).json()
    assert {i["ref"]: i["held_by"] for i in again["issues"]}[held] is None, "a canceled goal holds nothing"


class MergedHost:
    """GitHub, where every pull request has merged."""

    async def read_pull_request(self, repo, number):
        from meta_harness.code_hosts import PullRequest

        return PullRequest(repo, number, f"https://github.com/{repo}/pull/{number}", "merged", "h1", "m1")

    async def check_runs(self, repo, sha):
        return []


async def test_a_ready_tasks_merged_pull_request_closes_it_and_shows_on_the_goals_issues(parts):
    events, tracker, tasks = parts
    app = create_app(
        events, tracker, tasks, operator_keys={"op-key": "dave"}, service_keys={}, sweep_seconds=0, host=MergedHost()
    )
    with TestClient(app) as client:
        label = _label()
        goal = _goal(client, label)
        ref = tracker.add(REPO, _number(), labels=[label])
        _sweep(client, goal)
        [task] = [t for t in tasks.tasks.values() if t["external_ref"] == ref]
        task.update(status="ready", pr_url=f"https://github.com/{REPO}/pull/7", head_sha="h1")

        assert _sweep(client, goal)["merged"] == [task["id"]]
        shown = client.get(f"/v1/goals/{goal['id']}/issues", headers=OPERATOR)

    assert task["status"] == "closed"
    assert shown.status_code == 200, shown.text
    [issue] = shown.json()["issues"]
    assert issue["ref"] == ref and issue["task_status"] == "closed"
    assert issue["pr_url"] == f"https://github.com/{REPO}/pull/7" and issue["pr_state"] == "merged"


def _drafting_api(parts, drafter):
    events, tracker, tasks = parts
    app = create_app(
        events,
        tracker,
        tasks,
        operator_keys={"op-key": "dave"},
        service_keys={},
        sweep_seconds=0,
        drafter=drafter,
        titler=_no_title,
    )
    return TestClient(app)


def test_a_goal_is_drafted_from_the_chosen_issues_and_nothing_is_saved(parts):
    from meta_harness.planner.drafting import Draft

    events, tracker, _ = parts
    label = _label()
    first = tracker.add(REPO, _number(), labels=[label], title="First")
    tracker.add(REPO, _number(), labels=[label], title="Left out")
    seen = []

    async def drafter(label_asked, issues):
        seen.append((label_asked, [i.ref for i in issues]))
        return Draft(title="T", statement="S", theme="Th", modality="feature", model="claude:m", usd_cost="0.001")

    with _drafting_api(parts, drafter) as client:
        drafted = client.post(
            "/v1/goals/draft", json={"label": label, "repos": [REPO], "refs": [first]}, headers=OPERATOR
        )
        goals_after = client.get("/v1/goals", headers=OPERATOR).json()["goals"]

    assert drafted.status_code == 200
    body = drafted.json()
    assert (body["title"], body["statement"], body["modality"], body["theme"]) == ("T", "S", "feature", "Th")
    assert body["refs"] == [first] and body["label"] == label and body["repos"] == [REPO]
    assert seen == [(label, [first])]
    assert not any(g["label"] == label for g in goals_after), "a draft creates no goal"
    drafted_events = [p for t, p in events.events if t == "goal_drafted"]
    assert drafted_events[-1] == {
        "label": label,
        "repos": [REPO],
        "issues": 1,
        "model": "claude:m",
        "usd_cost": "0.001",
    }


def test_a_goal_is_drafted_from_several_labels_issues_each_read_once(parts):
    from meta_harness.planner.drafting import Draft

    _, tracker, _ = parts
    bugs, ux = _label(), _label()
    first = tracker.add(REPO, _number(), labels=[bugs], title="A bug")
    both = tracker.add(REPO, _number(), labels=[bugs, ux], title="Both")
    third = tracker.add(REPO, _number(), labels=[ux], title="A rough edge")
    seen = []

    async def drafter(label_asked, issues):
        seen.append((label_asked, sorted(i.ref for i in issues)))
        return Draft(title="T", statement="S", theme="Th", modality="fix", model="claude:m", usd_cost="0.001")

    with _drafting_api(parts, drafter) as client:
        drafted = client.post("/v1/goals/draft", json={"labels": [bugs, ux, bugs], "repos": [REPO]}, headers=OPERATOR)
        nothing = client.post("/v1/goals/draft", json={"repos": [REPO]}, headers=OPERATOR)

    body = drafted.json()
    assert drafted.status_code == 200 and seen == [(f"{bugs}, {ux}", sorted([first, both, third]))]
    # A goal takes one label: with several, the goal holds the issues read, as picked issues.
    assert (body["label"], body["labels"]) == (None, [bugs, ux]) and sorted(body["refs"]) == sorted(
        [first, both, third]
    )
    assert nothing.status_code == 422 and "name the label to draft from" in nothing.json()["detail"]


def test_a_goal_is_drafted_from_issues_picked_by_hand_with_no_label(parts):
    """The New goal page drafts the description from the goal's issues however they were chosen: by hand too."""
    from meta_harness.planner.drafting import Draft

    _, tracker, _ = parts
    first = tracker.add(REPO, _number(), labels=[], title="First")
    second = tracker.add(REPO, _number(), labels=[], title="Second")
    seen = []

    async def drafter(label_asked, issues):
        seen.append((label_asked, sorted(i.ref for i in issues)))
        return Draft(title="T", statement="S", theme="Th", modality="fix", model="claude:m", usd_cost="0.001")

    with _drafting_api(parts, drafter) as client:
        drafted = client.post("/v1/goals/draft", json={"repos": [REPO], "refs": [first, second]}, headers=OPERATOR)

    assert drafted.status_code == 200, drafted.text
    assert seen == [("the issues picked by hand", sorted([first, second]))]
    assert drafted.json()["label"] is None and sorted(drafted.json()["refs"]) == sorted([first, second])


def spied(tracker) -> list[str]:
    """What the tracker is asked from here on, each read and each list, so a test sees what a route read before
    it answered."""
    asked: list[str] = []
    read, list_open = tracker.read, tracker.list_open

    async def reading(ref):
        asked.append(f"read {ref}")
        return await read(ref)

    async def listing(repo, label):
        asked.append(f"list {repo} {label}")
        return await list_open(repo, label)

    tracker.read, tracker.list_open = reading, listing
    return asked


def test_a_draft_refuses_a_picked_ref_outside_the_goals_repos_before_any_tracker_read(parts):
    """The deployment's tracker access reads no issue a person could not pick: each ref is checked first."""
    from meta_harness.planner.drafting import Draft

    _, tracker, _ = parts
    inside = tracker.add(REPO, _number(), labels=[], title="Inside")
    asked = spied(tracker)
    drafted = []

    async def drafter(label_asked, issues):
        drafted.append(label_asked)
        return Draft(title="T", statement="S", theme="Th", modality="fix", model="claude:m", usd_cost="0.001")

    refs = [inside, "github:o/elsewhere#1"]
    with _drafting_api(parts, drafter) as client:
        by_hand = client.post("/v1/goals/draft", json={"repos": [REPO], "refs": refs}, headers=OPERATOR)
        labeled = client.post(
            "/v1/goals/draft", json={"label": _label(), "repos": [REPO], "refs": refs}, headers=OPERATOR
        )

    for refused in (by_hand, labeled):
        assert refused.status_code == 422, refused.text
        assert "is in o/elsewhere, which is not one of the goal's repos" in refused.json()["detail"]
    assert asked == [] and drafted == []


def test_a_draft_keeps_a_picked_ref_typed_in_other_casing(parts):
    """A ref is checked once, and the draft holds the issue that check named, whatever case was typed."""
    from meta_harness.planner.drafting import Draft

    _, tracker, _ = parts
    label = _label()
    picked = tracker.add(REPO, _number(), labels=[], title="Picked")
    labeled = tracker.add(REPO, _number(), labels=[label], title="Labeled")
    seen = []

    def typed(ref: str) -> str:
        return ref.replace(REPO, REPO.upper())

    async def drafter(label_asked, issues):
        seen.append((label_asked, [i.ref for i in issues]))
        return Draft(title="T", statement="S", theme="Th", modality="fix", model="claude:m", usd_cost="0.001")

    with _drafting_api(parts, drafter) as client:
        by_hand = client.post("/v1/goals/draft", json={"repos": [REPO], "refs": [typed(picked)]}, headers=OPERATOR)
        with_label = client.post(
            "/v1/goals/draft", json={"label": label, "repos": [REPO], "refs": [typed(labeled)]}, headers=OPERATOR
        )

    assert by_hand.status_code == 200 and with_label.status_code == 200
    assert by_hand.json()["refs"] == [picked] and with_label.json()["refs"] == [labeled]
    assert seen == [("the issues picked by hand", [picked]), (label, [labeled])]


def test_a_title_is_written_for_a_description_before_the_goal_is_saved(parts):
    from meta_harness.planner.drafting import Draft

    events, tracker, tasks = parts

    async def titler(statement):
        return Draft(title=f"Title of: {statement[:5]}", statement="", theme="", modality="", model="m", usd_cost="0")

    app = create_app(
        events, tracker, tasks, operator_keys={"op-key": "dave"}, service_keys={}, sweep_seconds=0, titler=titler
    )
    with TestClient(app) as client:
        titled = client.post("/v1/goals/title", json={"statement": "Speed up the slow check."}, headers=OPERATOR)
        empty = client.post("/v1/goals/title", json={"statement": ""}, headers=OPERATOR)
    with _drafting_api(parts, None) as client:
        failed = client.post("/v1/goals/title", json={"statement": "Anything."}, headers=OPERATOR)

    assert titled.status_code == 200 and titled.json() == {"title": "Title of: Speed"}
    # Its cost is recorded, though no goal is saved yet.
    assert [p["title"] for t, p in events.events if t == "goal_titled" and p["goal_id"] == ""] == ["Title of: Speed"]
    assert empty.status_code == 422
    assert failed.status_code == 502 and "Type one with the pencil" in failed.json()["detail"]


def test_a_draft_the_gateway_could_not_make_is_a_502_with_the_reason(parts):
    from meta_harness.planner.drafting import DraftError

    async def drafter(label, issues):
        raise DraftError("the model did not finish its draft (max_tokens)")

    with _drafting_api(parts, drafter) as client:
        refused = client.post("/v1/goals/draft", json={"label": _label(), "repos": [REPO]}, headers=OPERATOR)

    assert refused.status_code == 502 and "did not finish" in refused.json()["detail"]


# --- A goal's title -----------------------------------------------------------------------------------


def _titled_api(parts, titles: list[str]):
    """The planner with a titler that names each goal from titles, in order, and records what it read."""
    from meta_harness.planner.drafting import Title

    read: list[str] = []

    async def titler(statement: str) -> Title:
        read.append(statement)
        return Title(title=titles.pop(0), model="claude:claude-haiku-4-5", usd_cost="0.0001")

    events, tracker, tasks = parts
    app = create_app(
        events, tracker, tasks, operator_keys={"op-key": "dave"}, service_keys={}, sweep_seconds=0, titler=titler
    )
    return app, read


async def _until(check, tries: int = 50):
    for _ in range(tries):
        if check():
            return
        await asyncio.sleep(0.02)
    raise AssertionError("timed out")


async def test_a_goal_created_with_a_title_keeps_it_and_no_model_names_it(parts):
    events, _, _ = parts
    app, read = _titled_api(parts, ["Unused"])
    with TestClient(app) as client:
        goal = client.post(
            "/v1/goals",
            json={"title": "Save bugs", "statement": "Fix the save bugs.", "repos": [REPO], "label": _label()},
            headers=OPERATOR,
        ).json()
        await asyncio.sleep(0.05)

    assert goal["title"] == "Save bugs"
    assert [p["title"] for t, p in events.events if t == "goal_created"] == ["Save bugs"]
    assert read == [] and not [p for t, p in events.events if t == "goal_titled"]


async def test_a_goal_created_without_a_title_gets_one_from_the_model(parts):
    events, _, _ = parts
    app, read = _titled_api(parts, ["Fix the save bugs"])
    with TestClient(app) as client:
        goal = client.post(
            "/v1/goals",
            json={"statement": "Every save loses the last edit. Fix it.", "repos": [REPO], "label": _label()},
            headers=OPERATOR,
        ).json()
        assert goal["title"] is None, "creating the goal never waits on the model"
        await _until(lambda: [p for t, p in events.events if t == "goal_titled"])
        shown = client.get(f"/v1/goals/{goal['id']}", headers=OPERATOR).json()

    assert read == ["Every save loses the last edit. Fix it."]
    assert shown["title"] == "Fix the save bugs"
    [titled] = [p for t, p in events.events if t == "goal_titled"]
    assert titled == {
        "goal_id": goal["id"],
        "title": "Fix the save bugs",
        "model": "claude:claude-haiku-4-5",
        "usd_cost": "0.0001",
    }


async def test_a_model_that_fails_leaves_the_goal_untitled(api, parts):
    events, _, _ = parts
    goal = api.post(
        "/v1/goals", json={"statement": "Fix it.", "repos": [REPO], "label": _label()}, headers=OPERATOR
    ).json()
    await asyncio.sleep(0.05)

    assert api.get(f"/v1/goals/{goal['id']}", headers=OPERATOR).json()["title"] is None
    assert not [p for t, p in events.events if t == "goal_titled"]


def test_an_operator_changes_a_goals_title(api, parts):
    events, _, _ = parts
    goal = api.post(
        "/v1/goals",
        json={"title": "Old", "statement": "Fix it.", "repos": [REPO], "label": _label()},
        headers=OPERATOR,
    ).json()

    changed = api.patch(f"/v1/goals/{goal['id']}", json={"title": "New name"}, headers=OPERATOR).json()

    assert changed["title"] == "New name" and changed["statement"] == "Fix it."
    moves = [p["changes"] for t, p in events.events if t == "goal_changed" and p["goal_id"] == goal["id"]]
    assert moves == [{"title": {"from": "Old", "to": "New name"}}]
    too_long = api.patch(f"/v1/goals/{goal['id']}", json={"title": "x" * 81}, headers=OPERATOR)
    assert too_long.status_code == 422


async def test_at_startup_the_planner_titles_every_goal_that_has_none(parts, conn):
    from meta_harness.planner import store

    first = store.create(conn, "dave", store.NewGoal(statement="First goal.", repos=[REPO], label=_label()))
    second = store.create(conn, "dave", store.NewGoal(statement="Second goal.", repos=[REPO], label=_label()))
    untitled = [g["id"] for g in store.untitled(conn)]
    app, read = _titled_api(parts, [f"Title {n}" for n in range(len(untitled))])
    with TestClient(app):
        await app.state.title_untitled()

    assert store.get(conn, first["id"])["title"] and store.get(conn, second["id"])["title"]
    assert store.untitled(conn) == []
    assert read[untitled.index(first["id"])] == "First goal."


# --- Issues picked by ref -------------------------------------------------------------------------------


def test_a_goal_made_from_picked_issues_with_no_label_takes_in_only_those(api, parts):
    events, tracker, tasks = parts
    picked = tracker.add(REPO, _number(), title="Picked one")
    other = tracker.add(REPO, _number(), labels=[], title="Not picked")
    created = api.post(
        "/v1/goals",
        json={"statement": "Fix the picked issue.", "repos": [REPO], "refs": [picked], "start": False},
        headers=OPERATOR,
    )
    assert created.status_code == 201, created.text
    goal = created.json()
    assert goal["label"] is None
    assert [p for t, p in events.events if t == "issue_added"] == [{"ref": picked, "goal_id": goal["id"]}]

    api.post(f"/v1/goals/{goal['id']}/resume", headers=OPERATOR)
    _sweep(api, goal)

    assert [p["ref"] for t, p in events.events if t == "issue_joined" and p["goal_id"] == goal["id"]] == [picked]
    assert {t["external_ref"] for t in tasks.tasks.values() if t["goal_id"] == goal["id"]} == {picked}
    assert other not in {t["external_ref"] for t in tasks.tasks.values()}


def test_a_goal_needs_a_label_or_picked_issues(api):
    refused = api.post("/v1/goals", json={"statement": "Nothing.", "repos": [REPO]}, headers=OPERATOR)
    assert refused.status_code == 422 and "label" in refused.text


def test_issues_are_added_by_ref_and_one_another_open_goal_holds_is_left_out_naming_it(api, parts):
    _, tracker, _ = parts
    first = api.post(
        "/v1/goals", json={"statement": "A.", "repos": [REPO], "label": _label(), "start": False}, headers=OPERATOR
    ).json()
    second = api.post(
        "/v1/goals", json={"statement": "B.", "repos": [REPO], "label": _label(), "start": False}, headers=OPERATOR
    ).json()
    ref = tracker.add(REPO, _number())

    added = api.post(f"/v1/goals/{first['id']}/issues", json={"refs": [ref, ref]}, headers=OPERATOR)
    assert added.json()["added"] == [ref]
    assert api.post(f"/v1/goals/{first['id']}/issues", json={"refs": [ref]}, headers=OPERATOR).json()["added"] == []

    taken = api.post(f"/v1/goals/{second['id']}/issues", json={"refs": [ref]}, headers=OPERATOR)
    assert taken.status_code == 200 and taken.json()["added"] == []
    assert taken.json()["said"] == [f"{ref} was left out: goal {first['id']}, which is paused, has it."]
    outside = api.post(f"/v1/goals/{second['id']}/issues", json={"refs": ["github:o/elsewhere#1"]}, headers=OPERATOR)
    assert outside.status_code == 422 and "not one of the goal's repos" in outside.json()["detail"]
    malformed = api.post(f"/v1/goals/{second['id']}/issues", json={"refs": ["#12"]}, headers=OPERATOR)
    assert malformed.status_code == 422


def test_an_issue_a_met_goal_held_moves_to_a_new_goal_and_the_answer_says_so(api, parts):
    from meta_harness.planner import store

    _, tracker, _ = parts
    ref = tracker.add(REPO, _number())
    old = api.post(
        "/v1/goals", json={"statement": "A.", "repos": [REPO], "refs": [ref], "start": False}, headers=OPERATOR
    ).json()
    with db.connect(autocommit=True) as conn:
        store.update(conn, old["id"], status="met")

    new = api.post(
        "/v1/goals", json={"statement": "B.", "repos": [REPO], "refs": [ref], "start": False}, headers=OPERATOR
    )

    assert new.status_code == 201, new.text
    assert new.json()["said"] == [f"{ref} moved here from goal {old['id']}, which is met."]
    with db.connect(autocommit=True) as conn:
        assert store.link(conn, ref)["goal_id"] == new.json()["id"]


def test_a_new_goal_saves_without_an_issue_an_open_goal_holds_and_says_which_goal_has_it(api, parts):
    _, tracker, _ = parts
    ref, other = tracker.add(REPO, _number()), tracker.add(REPO, _number())
    first = api.post(
        "/v1/goals", json={"statement": "A.", "repos": [REPO], "refs": [ref], "start": False}, headers=OPERATOR
    ).json()

    second = api.post(
        "/v1/goals", json={"statement": "B.", "repos": [REPO], "refs": [ref, other], "start": False}, headers=OPERATOR
    )

    assert second.status_code == 201, second.text
    assert second.json()["said"] == [f"{ref} was left out: goal {first['id']}, which is paused, has it."]
    issues = api.get(f"/v1/goals/{second.json()['id']}/issues", headers=OPERATOR).json()["issues"]
    assert [i["ref"] for i in issues] == [other]


def test_a_refused_save_leaves_no_goal(api, parts, monkeypatch):
    from meta_harness.planner import store

    _, tracker, _ = parts
    ref = tracker.add(REPO, _number())
    before = {g["id"] for g in api.get("/v1/goals", headers=OPERATOR).json()["goals"]}

    def refuse(*_args, **_kwargs):
        raise store.GoalError("the issue was refused")

    monkeypatch.setattr(store, "add_refs", refuse)
    refused = api.post(
        "/v1/goals", json={"statement": "C.", "repos": [REPO], "refs": [ref], "autonomy": "ask"}, headers=OPERATOR
    )

    assert refused.status_code == 409, refused.text
    assert {g["id"] for g in api.get("/v1/goals", headers=OPERATOR).json()["goals"]} == before


def test_an_issue_is_removed_from_its_goal_with_or_without_a_task_and_stays_removed(api, parts):
    _, tracker, _ = parts
    goal = api.post(
        "/v1/goals", json={"statement": "A.", "repos": [REPO], "label": _label(), "start": False}, headers=OPERATOR
    ).json()
    waiting = tracker.add(REPO, _number(), labels=[])
    api.post(f"/v1/goals/{goal['id']}/issues", json={"refs": [waiting]}, headers=OPERATOR)

    dropped = api.delete(f"/v1/goals/{goal['id']}/issues/{waiting.replace('#', '%23')}", headers=OPERATOR)
    assert dropped.status_code == 200, dropped.text
    assert waiting not in {i["ref"] for i in api.get(f"/v1/goals/{goal['id']}", headers=OPERATOR).json()["issues"]}

    started = tracker.add(REPO, _number(), labels=[])
    api.post(f"/v1/goals/{goal['id']}/issues", json={"refs": [started]}, headers=OPERATOR)
    api.post(f"/v1/goals/{goal['id']}/resume", headers=OPERATOR)
    _sweep(api, goal)
    _, _, tasks = parts
    [task] = [t for t in tasks.tasks.values() if t["external_ref"] == started]

    removed = api.delete(f"/v1/goals/{goal['id']}/issues/{started.replace('#', '%23')}", headers=OPERATOR)

    assert removed.status_code == 200 and removed.json()["task_canceled"] == task["id"]
    assert task["status"] == "canceled"
    assert api.get(f"/v1/goals/{goal['id']}", headers=OPERATOR).json()["issues"] == []
    assert (
        api.delete(f"/v1/goals/{goal['id']}/issues/{started.replace('#', '%23')}", headers=OPERATOR).status_code == 404
    )
    # Added back by ref, it is the goal's again, with a new start.
    again = api.post(f"/v1/goals/{goal['id']}/issues", json={"refs": [started]}, headers=OPERATOR)
    assert again.json()["added"] == [started]


def test_a_removed_issue_is_not_swept_back_in_by_its_label_and_another_goal_may_take_it(api, parts):
    events, tracker, tasks = parts
    label, other_label = _label(), _label()
    goal = _goal(api, label)
    ref = tracker.add(REPO, _number(), labels=[label, other_label])
    done = tracker.add(REPO, _number(), labels=[label])
    _sweep(api, goal)
    by_ref = {t["external_ref"]: t for t in tasks.tasks.values()}
    by_ref[done]["status"] = "closed"
    tracker.issues[done].state = "closed"
    # Its task has a pull request open: the work is done and waiting, so removing it asks first.
    by_ref[ref].update(status="ready", pr_url="local-pull-request")
    path = f"/v1/goals/{goal['id']}/issues/{ref.replace('#', '%23')}"
    refused = api.delete(path, headers=OPERATOR)
    assert refused.status_code == 409 and "pull request" in refused.json()["detail"]

    assert api.delete(f"{path}?force=true", headers=OPERATOR).status_code == 200

    assert by_ref[ref]["status"] == "canceled"
    swept = _sweep(api, goal)
    assert swept["joined"] == [] and swept["met"] is True, "it no longer counts toward the goal being met"
    assert ("issue_dropped", {"ref": ref, "goal_id": goal["id"]}) in events.events
    labels = api.get(f"/v1/labels?repo={REPO}", headers=OPERATOR).json()
    assert labels is not None
    other = _goal(api, other_label)
    assert _sweep(api, other)["joined"] in ([ref], []), "another goal may take the issue"


def test_a_repos_open_issues_are_browsed_by_label_text_and_page(api, parts):
    _, tracker, _ = parts
    label = _label()
    numbers = sorted(_number() for _ in range(3))
    for n in numbers:
        tracker.add(REPO, n, labels=[label], title=f"Crash number {n}")
    tracker.add(REPO, _number(), labels=[label], title="Something else")

    first = api.get(
        f"/v1/repos/{REPO}/issues", params={"label": label, "q": "crash", "limit": 2}, headers=OPERATOR
    ).json()
    assert first["total"] == 3 and first["next_cursor"] == 2
    assert [i["number"] for i in first["issues"]] == [numbers[2], numbers[1]]
    rest = api.get(
        f"/v1/repos/{REPO}/issues", params={"label": label, "q": "crash", "limit": 2, "cursor": 2}, headers=OPERATOR
    ).json()
    assert [i["number"] for i in rest["issues"]] == [numbers[0]] and rest["next_cursor"] is None
    unlabeled = api.get(f"/v1/repos/{REPO}/issues", params={"q": "something else"}, headers=OPERATOR).json()
    assert unlabeled["total"] >= 1
    assert api.get("/v1/repos/o/unknown/issues", headers=OPERATOR).status_code == 404


# --- The Repos page's Activity tab -----------------------------------------------------------------------


def test_activity_lists_each_tasks_pull_request_with_its_state_and_latest_run(api, parts):
    from datetime import datetime, timezone

    events, _, tasks = parts
    goal = api.post(
        "/v1/goals",
        json={"title": "Saves", "statement": "Fix saves.", "repos": [REPO], "label": _label(), "start": False},
        headers=OPERATOR,
    ).json()
    now = datetime.now(timezone.utc).isoformat()
    base = {"repo": REPO, "goal_id": goal["id"], "created_at": now, "updated_at": now}
    tasks.tasks["t-a"] = {
        **base,
        "id": "t-a",
        "title": "Merged one",
        "status": "closed",
        "pr_url": "https://github.com/o/r/pull/1",
    }
    tasks.tasks["t-b"] = {
        **base,
        "id": "t-b",
        "title": "Waiting one",
        "status": "ready",
        "pr_url": "https://github.com/o/r/pull/2",
    }
    tasks.tasks["t-c"] = {**base, "id": "t-c", "title": "Failed one", "status": "failed", "pr_url": None}
    # Two canceled tasks: one left its pull request open, the other's was closed without merging.
    tasks.tasks["t-d"] = {
        **base,
        "id": "t-d",
        "title": "Canceled, PR open",
        "status": "canceled",
        "pr_url": "https://github.com/o/r/pull/4",
    }
    tasks.tasks["t-e"] = {
        **base,
        "id": "t-e",
        "title": "Canceled, PR closed",
        "status": "canceled",
        "pr_url": "https://github.com/o/r/pull/5",
    }
    events.emit("pull_request_closed", {"pr_url": "https://github.com/o/r/pull/5"}, task_id="t-e")
    for task_id, run, tier, usd in (
        ("t-a", "r1", "standard", "1.00"),
        ("t-a", "r2", "fix", "0.50"),
        ("t-b", "r3", "standard", "2.00"),
        ("t-c", "r4", "standard", "0.25"),
    ):
        events.emit("attempt_finished", {"tier": tier, "spent_usd": usd}, task_id=task_id, run_id=run)
    events.emit("pull_request_merged", {"pr_url": "https://github.com/o/r/pull/1"}, task_id="t-a")

    # A pull request in a repo that is not in Muxxy's registry is not shown.
    tasks.tasks["t-out"] = {
        **base, "id": "t-out", "repo": "someone/unlisted", "title": "Elsewhere", "status": "ready",
        "pr_url": "https://github.com/someone/unlisted/pull/1",
    }  # fmt: skip

    shown = api.get("/v1/activity", headers=OPERATOR).json()

    by_task = {p["task_id"]: p for p in shown["prs"]}
    assert "t-out" not in by_task
    assert {"t-a", "t-b"} <= set(by_task) and "t-c" not in by_task, "a task with no pull request is not a cell"
    assert (by_task["t-a"]["state"], by_task["t-a"]["fix_rounds"], by_task["t-a"]["latest_run_id"]) == (
        "merged",
        1,
        "r2",
    )
    assert by_task["t-b"]["state"] == "waiting"
    assert by_task["t-d"]["state"] == "waiting", "canceled, but its pull request is still open"
    assert by_task["t-e"]["state"] == "closed", "its pull request's end event says closed"
    assert "usd" not in by_task["t-a"], "what the work cost is the Performance page's"
    assert set(shown) == {"days", "total", "left_out", "repos", "prs"}
    assert [(r["repo"], r["total"], r["left_out"]) for r in shown["repos"]] == [(REPO, 4, 0)]
    assert api.get("/v1/activity", params={"days": 0}, headers=OPERATOR).status_code == 422


def test_a_tasks_cost_facts_are_its_issues_labels_as_each_sweep_sees_them_and_its_pull_requests_outcome(api, parts):
    from meta_harness.planner import cost_facts

    _, tracker, tasks = parts
    label = _label()
    goal = api.post("/v1/goals", json={"statement": "Fix saves.", "repos": [REPO], "label": label}, headers=OPERATOR)
    ref = tracker.add(REPO, _number(), body="Broken.", labels=[label, "type:bug"])
    _sweep(api, goal.json())
    [task] = [t for t in tasks.tasks.values() if t["external_ref"] == ref]
    with db.connect(autocommit=True) as conn:
        facts = cost_facts.task_facts(conn, [task], {})
        assert facts[task["id"]] == {"labels": [label, "type:bug"], "outcome": "none", "title": task.get("title")}

    tracker.issues[ref].labels = [label, "area:saves"]
    _sweep(api, goal.json())
    task.update(pr_url="https://github.com/o/r/pull/9", status="canceled")
    with db.connect(autocommit=True) as conn:
        facts = cost_facts.task_facts(conn, [task], {})
        assert facts[task["id"]] == {"labels": [label, "area:saves"], "outcome": "open", "title": task.get("title")}, (
            "canceled, its PR open"
        )
        ended = cost_facts.task_facts(conn, [task], {(task["id"], task["pr_url"]): "closed"})
        assert ended[task["id"]]["outcome"] == "closed"
    assert [cost_facts.outcome({"pr_url": "u", "status": s}) for s in ("closed", "ready")] == ["merged", "open"]
    assert cost_facts.outcome({"pr_url": "u", "status": "closed"}, "closed") == "closed", "its events decide"


def test_a_pull_requests_outcome_is_read_from_its_end_events_not_its_tasks_status(parts):
    from meta_harness.planner import cost_facts

    events, _, _ = parts
    events.emit("pull_request_closed", {"pr_url": "u/1"}, task_id="t-closed")
    events.emit("pull_request_merged", {"pr_url": "u/2"}, task_id="t-merged")
    events.emit("pull_request_opened", {"pr_url": "u/3"}, task_id="t-open")
    ends = cost_facts.pull_request_ends(events)
    assert ends == {("t-closed", "u/1"): "closed", ("t-merged", "u/2"): "merged"}
    # Reopened after the merge, the task opened a second pull request, still open: the first one's merge is not its
    # outcome.
    reopened = {"id": "t-merged", "pr_url": "u/4", "status": "running"}
    assert cost_facts.outcome(reopened, cost_facts.ended(ends, reopened)) == "open"


def test_every_task_pages_through_the_task_api_past_its_first_page(parts, monkeypatch):
    from meta_harness.planner import cost_facts

    _, _, tasks = parts
    for n in range(7):
        tasks.tasks[f"t-{n}"] = {"id": f"t-{n}", "status": "queued"}
    monkeypatch.setattr(cost_facts, "TASKS_PER_PAGE", 3)
    assert sorted(t["id"] for t in cost_facts.every_task(tasks)) == [f"t-{n}" for n in range(7)]


def test_a_sweep_refreshes_the_labels_of_issues_already_taken_in_and_of_closed_ones(api, parts):
    from meta_harness.planner import store

    _, tracker, tasks = parts
    label = _label()
    goal = api.post("/v1/goals", json={"statement": "Fix saves.", "repos": [REPO], "label": label}, headers=OPERATOR)
    taken = tracker.add(REPO, _number(), body="Broken.", labels=[label])
    closing = tracker.add(REPO, _number(), body="Broken.", labels=[label])
    _sweep(api, goal.json())
    by_ref = {t["external_ref"]: t["id"] for t in tasks.tasks.values()}

    # One leaves the goal's label but stays held; the other closes, and is relabeled after.
    tracker.issues[taken].labels = ["area:saves"]
    tracker.issues[closing].state = "closed"
    _sweep(api, goal.json())
    tracker.issues[closing].labels = [label, "area:exports"]
    _sweep(api, goal.json())

    with db.connect(autocommit=True) as conn:
        labels = store.task_labels(conn)
    assert labels[by_ref[taken]] == ["area:saves"]
    assert labels[by_ref[closing]] == [label, "area:exports"]


class StateHost:
    """GitHub, where each pull request is in the state the test sets, by number."""

    def __init__(self):
        self.states: dict[int, str] = {}

    async def read_pull_request(self, repo, number):
        from meta_harness.code_hosts import PullRequest

        state = self.states.get(number, "open")
        url = f"https://github.com/{repo}/pull/{number}"
        return PullRequest(repo, number, url, state, "h1", "m1" if state == "merged" else "")

    async def check_runs(self, repo, sha):
        return []


async def test_a_met_goals_relabeled_issues_and_its_canceled_tasks_later_pull_request_ends_are_followed_up(parts):
    from meta_harness.planner import cost_facts, store, sweep

    events, tracker, tasks = parts
    host = StateHost()
    app = create_app(
        events, tracker, tasks, operator_keys={"op-key": "dave"}, service_keys={}, sweep_seconds=0, host=host
    )
    with TestClient(app) as client:
        label = _label()
        goal = _goal(client, label)
        done = tracker.add(REPO, _number(), labels=[label])
        dropped = tracker.add(REPO, _number(), labels=[label])
        _sweep(client, goal)
        by_ref = {t["external_ref"]: t for t in tasks.tasks.values()}
        merged_number, dropped_number = _number() % 10**6, _number() % 10**6
        by_ref[done].update(status="closed", pr_url=f"https://github.com/{REPO}/pull/{merged_number}")
        # Canceled by an operator with its pull request left open, its issue closed by hand.
        by_ref[dropped].update(status="canceled", pr_url=f"https://github.com/{REPO}/pull/{dropped_number}")
        tracker.issues[done].state = tracker.issues[dropped].state = "closed"
        assert _sweep(client, goal)["met"] is True
        met = client.get(f"/v1/goals/{goal['id']}", headers=OPERATOR).json()

    assert met["status"] == "met"
    assert goal["id"] not in {g["id"] for g in sweep.swept_goals()}, "no timed sweep covers a met goal"
    assert goal["id"] in {g["id"] for g in sweep.followed_up_goals()}

    # After the goal is met, the issue is relabeled and the canceled task's pull request merges by hand.
    tracker.issues[done].labels = [label, "area:exports"]
    host.states[dropped_number] = "merged"
    result = await sweep.follow_up_goal(met, tracker, tasks, events, host)

    assert result.ended == [by_ref[dropped]["id"]] and not result.errors
    with db.connect(autocommit=True) as conn:
        facts = cost_facts.task_facts(conn, list(tasks.tasks.values()), cost_facts.pull_request_ends(events))
        shown = store.get(conn, goal["id"])
    assert facts[by_ref[done]["id"]]["labels"] == [label, "area:exports"]
    assert facts[by_ref[dropped]["id"]]["outcome"] == "merged"
    assert by_ref[dropped]["status"] == "canceled" and shown["status"] == "met", "a follow-up changes no status"
    again = await sweep.follow_up_goal(met, tracker, tasks, events, host)
    assert again.ended == [], "its end is recorded once"


# --- The repo registry from the console -----------------------------------------------------------------


class FakeApps:
    async def installed(self):
        return [
            {"name": REPO, "private": False, "install_url": "https://github.com/apps/mh/installations/new"},
            {
                "name": "davecthomas/new-thing",
                "private": True,
                "install_url": "https://github.com/apps/mh/installations/new",
            },
        ]


def test_available_repos_are_the_installed_ones_the_registry_lacks(parts):
    events, tracker, tasks = parts
    app = create_app(
        events,
        tracker,
        tasks,
        operator_keys={"op-key": "dave"},
        service_keys={},
        sweep_seconds=0,
        titler=_no_title,
        apps=FakeApps(),
    )
    with TestClient(app) as client:
        shown = client.get("/v1/repos/available", headers=OPERATOR).json()
    assert shown == {
        "repos": [{"name": "davecthomas/new-thing", "private": True}],
        "install_urls": ["https://github.com/apps/mh/installations/new"],
        "as_person": False,
    }


def test_a_repo_an_open_goal_names_cannot_leave_the_registry(api, monkeypatch):
    from meta_harness.config import kinds

    registry = {"repos": {REPO: {"tracker": "github", "default_checks": ["true"]}, "o/spare": {"tracker": "github"}}}
    monkeypatch.setitem(
        kinds.KINDS, "repos", dataclasses.replace(kinds.KINDS["repos"], seed=lambda: copy.deepcopy(registry))
    )
    goal = api.post(
        "/v1/goals",
        json={"title": "Busy", "statement": "A.", "repos": [REPO], "label": _label(), "start": False},
        headers=OPERATOR,
    ).json()

    refused = api.put(
        "/v1/config/repos", json={"document": {"repos": {"o/spare": {"tracker": "github"}}}}, headers=OPERATOR
    )

    assert refused.status_code == 422
    assert any(goal["id"] in reason and REPO in reason for reason in refused.json()["detail"]["reasons"])
    api.post(f"/v1/goals/{goal['id']}/cancel", headers=OPERATOR)


# --- Each user's settings -------------------------------------------------------------------------------


def test_a_user_reads_defaults_then_saves_and_reads_back_their_own_settings(parts):
    events, tracker, tasks = parts
    app = create_app(
        events, tracker, tasks, operator_keys={}, service_keys={"svc": "console"}, sweep_seconds=0, titler=_no_title
    )
    me = f"user-{uuid.uuid4().hex[:6]}@example.com"
    as_me = {"Authorization": "Bearer svc", "X-MH-Actor": me}
    as_other = {"Authorization": "Bearer svc", "X-MH-Actor": f"other-{uuid.uuid4().hex[:6]}@example.com"}
    with TestClient(app) as client:
        assert client.get("/v1/me/settings", headers=as_me).json()["appearance"] == "system"
        wanted = {
            "planner": {"repos": [REPO], "modality": "fix", "latitude": None, "max_usd": "25", "auto_merge": True},
            "appearance": "dark",
            "notifications": True,
        }
        assert client.put("/v1/me/settings", json=wanted, headers=as_me).status_code == 200
        shown = client.get("/v1/me/settings", headers=as_me).json()
        assert (
            shown["appearance"] == "dark"
            and shown["planner"]["auto_merge"] is True
            and shown["planner"]["repos"] == [REPO]
        )
        assert client.get("/v1/me/settings", headers=as_other).json()["appearance"] == "system"
        bad = client.put(
            "/v1/me/settings", json={**wanted, "planner": {**wanted["planner"], "repos": ["o/unknown"]}}, headers=as_me
        )
        assert bad.status_code == 422
        assert client.put("/v1/me/settings", json={**wanted, "colour": "red"}, headers=as_me).status_code == 422


def test_an_operator_edits_a_goals_description_and_budget(api, parts):
    events, _, _ = parts
    goal = api.post(
        "/v1/goals",
        json={"statement": "Old words.", "repos": [REPO], "label": _label(), "start": False},
        headers=OPERATOR,
    ).json()

    changed = api.patch(
        f"/v1/goals/{goal['id']}", json={"statement": "New words.", "max_usd": "40"}, headers=OPERATOR
    ).json()

    assert changed["statement"] == "New words." and changed["max_usd"] == "40.0000"
    moves = [p["changes"] for t, p in events.events if t == "goal_changed" and p["goal_id"] == goal["id"]]
    assert moves[-1]["statement"] == {"from": "Old words.", "to": "New words."}


def test_a_budget_sent_as_null_is_cleared_and_other_fields_are_kept(api, parts):
    events, _, _ = parts
    goal = api.post(
        "/v1/goals",
        json={"statement": "Some.", "repos": [REPO], "label": _label(), "max_usd": "12", "start": False},
        headers=OPERATOR,
    ).json()

    cleared = api.patch(f"/v1/goals/{goal['id']}", json={"max_usd": None}, headers=OPERATOR).json()

    # Cleared, the goal has no budget: nothing stops it for what it spends in all, and each task keeps its limit.
    assert cleared["max_usd"] is None and cleared["label"] == goal["label"] and cleared["repos"] == [REPO]
    moves = [p["changes"] for t, p in events.events if t == "goal_changed" and p["goal_id"] == goal["id"]]
    assert moves == [{"max_usd": {"from": "12.0000", "to": None}}]
    kept = api.patch(f"/v1/goals/{goal['id']}", json={"priority": 2}, headers=OPERATOR).json()
    assert kept["max_usd"] is None and kept["priority"] == 2


def test_a_goals_label_and_repos_change_and_its_next_sweep_takes_in_by_them(api, parts):
    events, tracker, tasks = parts
    old, new = _label(), _label()
    goal = _goal(api, old)
    before = tracker.add(REPO, _number(), labels=[old])
    _sweep(api, goal)
    other = "davecthomas/ai-api-unified"
    after = tracker.add(other, _number(), labels=[new])
    ignored = tracker.add(REPO, _number(), labels=[old])

    changed = api.patch(f"/v1/goals/{goal['id']}", json={"label": new, "repos": [REPO, other]}, headers=OPERATOR).json()
    _sweep(api, goal)

    assert changed["label"] == new and changed["repos"] == [REPO, other]
    made = {t["external_ref"] for t in tasks.tasks.values() if t["goal_id"] == goal["id"]}
    assert made == {before, after} and ignored not in made
    moves = [p["changes"] for t, p in events.events if t == "goal_changed" and p["goal_id"] == goal["id"]]
    assert set(moves[-1]) == {"label", "repos"} and moves[-1]["label"] == {"from": old, "to": new}


def test_a_goals_repos_must_be_registered_and_not_empty(api):
    goal = _goal(api, _label())
    unknown = api.patch(f"/v1/goals/{goal['id']}", json={"repos": [REPO, "o/unknown"]}, headers=OPERATOR)
    assert unknown.status_code == 422 and "o/unknown" in unknown.json()["detail"]
    assert api.patch(f"/v1/goals/{goal['id']}", json={"repos": []}, headers=OPERATOR).status_code == 422
    assert api.get(f"/v1/goals/{goal['id']}", headers=OPERATOR).json()["repos"] == [REPO]


def test_a_goals_label_is_cleared_only_when_it_has_picked_issues(api, parts):
    _, tracker, _ = parts
    goal = api.post(
        "/v1/goals", json={"statement": "A.", "repos": [REPO], "label": _label(), "start": False}, headers=OPERATOR
    ).json()

    refused = api.patch(f"/v1/goals/{goal['id']}", json={"label": None}, headers=OPERATOR)
    assert refused.status_code == 409 and "picked issues" in refused.json()["detail"]
    assert api.patch(f"/v1/goals/{goal['id']}", json={"label": ""}, headers=OPERATOR).status_code == 422

    api.post(f"/v1/goals/{goal['id']}/issues", json={"refs": [tracker.add(REPO, _number())]}, headers=OPERATOR)
    cleared = api.patch(f"/v1/goals/{goal['id']}", json={"label": None}, headers=OPERATOR)
    assert cleared.status_code == 200, cleared.text
    assert cleared.json()["label"] is None


def test_a_goal_whose_issues_its_label_swept_in_keeps_its_label(api, parts):
    _, tracker, _ = parts
    label = _label()
    goal = _goal(api, label)
    swept = tracker.add(REPO, _number(), labels=[label])
    _sweep(api, goal)
    held = api.get(f"/v1/goals/{goal['id']}", headers=OPERATOR).json()["issues"]
    assert [(i["ref"], i["picked"]) for i in held] == [(swept, False)]

    refused = api.patch(f"/v1/goals/{goal['id']}", json={"label": None}, headers=OPERATOR)
    assert refused.status_code == 409 and "picked issues" in refused.json()["detail"]
    assert api.get(f"/v1/goals/{goal['id']}", headers=OPERATOR).json()["label"] == label

    # Picking the issue its label swept in makes it a picked one.
    api.post(f"/v1/goals/{goal['id']}/issues", json={"refs": [swept]}, headers=OPERATOR)
    assert api.patch(f"/v1/goals/{goal['id']}", json={"label": None}, headers=OPERATOR).status_code == 200


def test_a_picked_issue_in_a_repo_the_goal_no_longer_names_becomes_no_task(api, parts):
    events, tracker, tasks = parts
    other = "davecthomas/ai-api-unified"
    goal = api.post(
        "/v1/goals",
        json={"statement": "A.", "repos": [REPO, other], "label": _label(), "start": False},
        headers=OPERATOR,
    ).json()
    gone, kept = tracker.add(other, _number()), tracker.add(REPO, _number())
    api.post(f"/v1/goals/{goal['id']}/issues", json={"refs": [gone, kept]}, headers=OPERATOR)

    changed = api.patch(f"/v1/goals/{goal['id']}", json={"repos": [REPO]}, headers=OPERATOR)
    assert changed.status_code == 200, changed.text
    api.post(f"/v1/goals/{goal['id']}/resume", headers=OPERATOR)
    _sweep(api, goal)

    made = {t["external_ref"] for t in tasks.tasks.values() if t["goal_id"] == goal["id"]}
    assert made == {kept}
    held = [i["ref"] for i in api.get(f"/v1/goals/{goal['id']}", headers=OPERATOR).json()["issues"]]
    assert held == [kept]
    assert ("issue_dropped", {"ref": gone, "goal_id": goal["id"]}) in events.events


def test_a_labelless_goal_keeps_a_repo_that_holds_its_only_picked_issues(api, parts):
    _, tracker, _ = parts
    other = "davecthomas/ai-api-unified"
    picked = tracker.add(other, _number())
    goal = api.post(
        "/v1/goals",
        json={"statement": "A.", "repos": [REPO, other], "label": None, "refs": [picked], "start": False},
        headers=OPERATOR,
    ).json()

    refused = api.patch(f"/v1/goals/{goal['id']}", json={"repos": [REPO]}, headers=OPERATOR)

    assert refused.status_code == 409 and "picked issues" in refused.json()["detail"]
    held = api.get(f"/v1/goals/{goal['id']}", headers=OPERATOR).json()
    assert held["repos"] == [REPO, other] and [i["ref"] for i in held["issues"]] == [picked]


# --- A task's pull request: its diff and line comments -------------------------------------------------


def test_a_tasks_checks_are_listed_with_how_they_stand_and_how_long_they_usually_take(api, parts, monkeypatch):
    from meta_harness import code_hosts
    from meta_harness.code_hosts import CodeHostError, PullRequest

    _, _, tasks = parts
    tasks.tasks["t-pr"] = {
        "id": "t-pr",
        "status": "running",
        "pr_url": "https://github.com/o/r/pull/7",
        "goal_id": None,
    }
    tasks.tasks["t-none"] = {"id": "t-none", "status": "running", "pr_url": None, "goal_id": None}
    pull = {"merge_sha": ""}
    asked = []

    def check(name, status, conclusion=None, seconds=None):
        times = {"started_at": "2026-11-18T23:35:00Z", "completed_at": None, "seconds": seconds}
        return {
            "name": name,
            **checks_said.of(status, conclusion),
            **times,
            "url": f"https://github.com/o/r/runs/{name}",
        }

    async def read_pull_request(repo, number):
        state = "merged" if pull["merge_sha"] else "open"
        return PullRequest(repo=repo, number=number, url="", state=state, head_sha="abc", merge_sha=pull["merge_sha"])

    async def check_details(repo, ref):
        asked.append(ref)
        if ref == "HEAD":
            # The default branch also deploys, which no pull request does.
            # It skipped the sandbox check, which its pull request had passed.
            usual = [check("tests", "completed", "success", 100), check("sandbox", "completed", "skipped", 0)]
            return [*usual, check("deploy", "completed", "success", 460)]
        if ref == "m1":
            return [check("tests", "completed", "failure", 90)]
        return [
            check("sandbox", "in_progress"),
            check("tests", "completed", "success", 95),
            check("scan", "completed", "skipped", 1),
        ]

    async def ran_before_merging(repo, names, passed=False):
        assert names == {"sandbox"} and passed, "a usual time comes from a run that passed"
        return [check("sandbox", "completed", "success", 240)]

    async def newest_containing(repo, base, sha):
        return newest["sha"] or sha

    newest = {"sha": ""}
    monkeypatch.setattr(code_hosts.GitHub, "ran_before_merging", staticmethod(ran_before_merging))
    # The planner's pass that follows the event stream is off in a test: say it has just read it.
    monkeypatch.setattr(kept, "_heard", time.monotonic())
    monkeypatch.setattr(code_hosts.GitHub, "read_pull_request", staticmethod(read_pull_request))
    monkeypatch.setattr(code_hosts.GitHub, "check_details", staticmethod(check_details))
    monkeypatch.setattr(code_hosts.GitHub, "newest_containing", staticmethod(newest_containing))

    found = api.get("/v1/pulls/t-pr/checks", headers=OPERATOR).json()
    assert (found["of"], found["sha"], found["state"]) == ("pull_request", "abc", "pending")
    assert (found["passed"], found["total"], found["failed"], found["usual_seconds"]) == (2, 3, [], 240)
    assert [(c["name"], c["usual_seconds"]) for c in found["checks"]] == [
        ("sandbox", 240),
        ("tests", 100),
        ("scan", None),
    ]

    # Once merged, the checks the task waits on are the merge commit's. The usual times are read once.
    pull["merge_sha"] = "m1"
    merged = api.get("/v1/pulls/t-pr/checks", headers=OPERATOR).json()
    assert (merged["of"], merged["sha"], merged["state"], merged["failed"]) == ("merge", "m1", "failed", ["tests"])
    assert asked.count("HEAD") == 1
    # What a setting that names one of a repo's checks is picked from: those on its default branch's newest commit.
    listed = api.get(f"/v1/repos/{REPO}/checks", headers=OPERATOR).json()
    assert listed == {"repo": REPO, "checks": ["deploy", "sandbox", "tests"]}
    # Only for a repo the caller may read: one in no registry and reached by no connection is not answered for.
    assert api.get("/v1/repos/o/r/checks", headers=OPERATOR).status_code == 404

    assert api.get("/v1/pulls/t-none/checks", headers=OPERATOR).status_code == 404

    # Every check listed has passed, and GitHub has a workflow it has not started: more checks are coming.
    pull["merge_sha"] = ""
    queued = {"suites": 1}

    async def passed(repo, ref):
        return [check("tests", "completed", "success", 95)]

    async def pending_suites(repo, sha):
        if queued["suites"] is None:
            raise CodeHostError("GitHub did not answer")
        return queued["suites"]

    monkeypatch.setattr(code_hosts.GitHub, "check_details", staticmethod(passed))
    monkeypatch.setattr(code_hosts.GitHub, "pending_suites", staticmethod(pending_suites))
    waiting = api.get("/v1/pulls/t-pr/checks", headers=OPERATOR).json()
    assert (waiting["state"], waiting["waiting_to_start"], waiting["passed"]) == ("pending", True, 1)
    queued["suites"] = 0
    assert api.get("/v1/pulls/t-pr/checks", headers=OPERATOR).json()["state"] == "passed"
    queued["suites"] = None
    unknown = api.get("/v1/pulls/t-pr/checks", headers=OPERATOR).json()
    assert (unknown["state"], unknown["waiting_to_start"]) == ("passed", False), "the checks it has still say"

    async def down(repo, ref):
        raise CodeHostError("GitHub did not answer")

    monkeypatch.setattr(code_hosts.GitHub, "check_details", staticmethod(down))
    assert api.get("/v1/pulls/t-pr/checks", headers=OPERATOR).status_code == 502


def test_the_default_branchs_checks_stand_while_the_stream_is_unread_and_a_failed_read_serves_the_last_good_one(
    api, parts, monkeypatch
):
    """Each task page read GitHub again while the planner had not read the event stream, and a blip at the code
    host emptied the usual check times on every page that asked."""
    from meta_harness import code_hosts
    from meta_harness.code_hosts import CodeHostError, PullRequest

    _, _, tasks = parts
    tasks.tasks["t-pr"] = {
        "id": "t-pr",
        "status": "running",
        "pr_url": "https://github.com/o/r/pull/7",
        "goal_id": None,
    }
    head = {"down": False}
    asked = []

    def check(name, status, conclusion=None, seconds=None):
        return {"name": name, **checks_said.of(status, conclusion), "seconds": seconds, "url": ""}

    async def read_pull_request(repo, number):
        return PullRequest(repo=repo, number=number, url="", state="open", head_sha="abc", merge_sha="")

    async def check_details(repo, ref):
        asked.append(ref)
        if ref != "HEAD":
            return [check("tests", "in_progress")]
        if head["down"]:
            raise CodeHostError("GitHub did not answer")
        return [check("tests", "completed", "success", 100)]

    async def head_commit(repo):
        return {"sha": "8eab9b4", "title": "a change"}

    # The planner's pass that follows the event stream last read it 31 seconds ago.
    monkeypatch.setattr(kept, "_heard", time.monotonic() - 31)
    monkeypatch.setattr(code_hosts.GitHub, "read_pull_request", staticmethod(read_pull_request))
    monkeypatch.setattr(code_hosts.GitHub, "check_details", staticmethod(check_details))
    monkeypatch.setattr(code_hosts.GitHub, "head_commit", staticmethod(head_commit))

    def usual() -> int | None:
        return api.get("/v1/pulls/t-pr/checks", headers=OPERATOR).json()["checks"][0]["usual_seconds"]

    assert usual() == 100
    assert usual() == 100 and asked.count("HEAD") == 1, "the read stands for its own time limit"
    kept.drop("repo")  # what an event that changes a repo's checks does
    head["down"] = True
    assert usual() == 100 and asked.count("HEAD") == 2, "the last good read stands in for the failed one"


def test_a_check_that_fails_on_the_base_too_is_served_apart_from_the_changes_own(api, parts, monkeypatch):
    from meta_harness import code_hosts
    from meta_harness.code_hosts import FAILED, PASSED, CheckRun, PullRequest

    _, _, tasks = parts
    tasks.tasks["t-pr"] = {
        "id": "t-pr",
        "status": "running",
        "pr_url": "https://github.com/o/r/pull/7",
        "goal_id": None,
    }
    pull = {"merge_sha": ""}
    on_head = {"tests": "failure", "e2e": "failure", "lint": "success"}
    base_reads = []

    def check(name, conclusion):
        times = {"started_at": "2026-11-18T23:35:00Z", "completed_at": "2026-11-18T23:36:40Z", "seconds": 100}
        return {"name": name, **checks_said.of("completed", conclusion), **times, "url": ""}

    async def read_pull_request(repo, number):
        state = "merged" if pull["merge_sha"] else "open"
        return PullRequest(repo, number, "", state, "abc", pull["merge_sha"], base="main")

    async def check_details(repo, ref):
        return [] if ref == "HEAD" else [check(name, conclusion) for name, conclusion in on_head.items()]

    async def branch_head(repo, branch):
        assert branch == "main"
        return "b1"

    async def check_runs(repo, sha):
        # The base's newest commit fails tests too: that failure is main's, not the change's.
        base_reads.append(sha)
        return [CheckRun("tests", "completed", FAILED, ""), CheckRun("e2e", "completed", PASSED, "")]

    async def merge_base(repo, base, head):
        return "b1"

    async def pending_suites(repo, sha):
        return 0

    async def newest_containing(repo, base, sha):
        return sha

    monkeypatch.setattr(kept, "_heard", time.monotonic())
    for name, fake in [
        ("read_pull_request", read_pull_request),
        ("check_details", check_details),
        ("branch_head", branch_head),
        ("check_runs", check_runs),
        ("merge_base", merge_base),
        ("pending_suites", pending_suites),
        ("newest_containing", newest_containing),
    ]:
        monkeypatch.setattr(code_hosts.GitHub, name, staticmethod(fake))

    # One failure is the change's and one is main's: the checks failed, for the change's one alone.
    both = api.get("/v1/pulls/t-pr/checks", headers=OPERATOR).json()
    assert (both["state"], both["failed"], both["inherited"]) == ("failed", ["e2e"], ["tests"])
    assert (both["passed"], both["total"]) == (1, 3)

    # The only failure is main's: the checks passed, as the run's own wait says, and the failure is named apart.
    on_head["e2e"] = "success"
    only = api.get("/v1/pulls/t-pr/checks", headers=OPERATOR).json()
    assert (only["state"], only["failed"], only["inherited"]) == ("passed", [], ["tests"])
    assert (only["passed"], only["total"]) == (2, 3)
    # The base is read once for each head and set of failures while that answer is kept, not on every read.
    reads = len(base_reads)
    assert api.get("/v1/pulls/t-pr/checks", headers=OPERATOR).json()["inherited"] == ["tests"]
    assert len(base_reads) == reads

    # Every failure is main's, and a check stopped beside it: the head stands as the run's wait judges it, stopped.
    on_head["lint"] = "cancelled"
    stopped = api.get("/v1/pulls/t-pr/checks", headers=OPERATOR).json()
    assert (stopped["state"], stopped["failed"], stopped["stopped"], stopped["inherited"]) == (
        "stopped",
        [],
        ["lint"],
        ["tests"],
    )
    on_head["lint"] = "success"

    # A merge commit's checks stay as the code host reports them.
    pull["merge_sha"] = "m1"
    merged = api.get("/v1/pulls/t-pr/checks", headers=OPERATOR).json()
    assert (merged["of"], merged["state"], merged["failed"], merged["inherited"]) == ("merge", "failed", ["tests"], [])


def test_a_check_that_stopped_is_listed_apart_from_a_failed_one_with_how_it_stopped(api, parts, monkeypatch):
    """On 2026-12-14 GitHub stopped the console check of pull request #1675 at its 10-minute time limit, and the
    Checks tab said "Failed (cancelled)". A stop is no failure of the change: the answer lists it apart, sums the
    checks as every other reader does (code_hosts.checks_state), and says how each stopped in the server's words."""
    from meta_harness import code_hosts
    from meta_harness.code_hosts import PullRequest

    _, _, tasks = parts
    tasks.tasks["t-pr"] = {
        "id": "t-pr",
        "status": "running",
        "pr_url": "https://github.com/o/r/pull/7",
        "goal_id": None,
    }
    limit = "The job has exceeded the maximum execution time of 10m0s"
    lost = "The self-hosted runner: r-1 lost communication with the server."
    on_head: dict[str, tuple] = {}

    def check(name, status, conclusion=None, notes=()):
        times = {"started_at": "2026-12-14T23:35:00Z", "completed_at": None, "seconds": 600}
        return {"name": name, **checks_said.of(status, conclusion, notes), **times, "url": ""}

    async def read_pull_request(repo, number):
        return PullRequest(repo, number, "", "open", "abc", "", base="main")

    async def check_details(repo, ref):
        return [] if ref == "HEAD" else [check(name, *how) for name, how in on_head.items()]

    async def pending_suites(repo, sha):
        return 0

    async def branch_head(repo, branch):
        return "b1"

    async def check_runs(repo, sha):
        return []

    async def merge_base(repo, base, head):
        return "b1"

    monkeypatch.setattr(kept, "_heard", time.monotonic())
    for name, fake in [
        ("read_pull_request", read_pull_request),
        ("check_details", check_details),
        ("pending_suites", pending_suites),
        ("branch_head", branch_head),
        ("check_runs", check_runs),
        ("merge_base", merge_base),
    ]:
        monkeypatch.setattr(code_hosts.GitHub, name, staticmethod(fake))

    def read() -> dict:
        return api.get("/v1/pulls/t-pr/checks", headers=OPERATOR).json()

    def said(found: dict) -> dict[str, str]:
        return {c["name"]: c["said"] for c in found["checks"]}

    # A stop alone: the checks stopped, and nothing failed.
    on_head.update(console=("completed", "cancelled", [limit]), tests=("completed", "success"))
    alone = read()
    assert (alone["state"], alone["failed"], alone["stopped"], alone["passed"]) == ("stopped", [], ["console"], 1)
    assert said(alone) == {"console": "Stopped at its 10-minute time limit.", "tests": ""}
    assert [c["ended"] for c in alone["checks"]] == ["stopped", "passed"]

    # A failure of the change beside it decides, and the stop is still named apart.
    on_head["tests"] = ("completed", "failure")
    both = read()
    assert (both["state"], both["failed"], both["stopped"], both["passed"]) == ("failed", ["tests"], ["console"], 0)
    assert said(both)["tests"] == "", "a failure has no stop to say"

    # Each way a check stops has its own words: canceled, and a runner that stopped answering.
    on_head.update(console=("completed", "cancelled"), tests=("completed", "failure", [lost]))
    other = read()
    assert (other["state"], other["stopped"]) == ("stopped", ["console", "tests"])
    assert said(other) == {
        "console": "Stopped before finishing: it was canceled.",
        "tests": "Stopped before finishing: the self-hosted runner: r-1 lost communication with the server.",
    }

    # A failure shows while another check still runs, as before stops were told apart. A stop waits for the rest.
    on_head.clear()
    on_head.update(tests=("completed", "failure"), e2e=("in_progress",))
    assert (read()["state"], read()["failed"]) == ("failed", ["tests"])
    on_head.update(tests=("completed", "cancelled"))
    early = read()
    assert (early["state"], early["failed"], early["stopped"]) == ("pending", [], ["tests"])


def test_a_tasks_diff_and_a_line_comment_that_names_the_operator(api, parts, monkeypatch):
    from meta_harness import code_hosts
    from meta_harness.code_hosts import PullRequest

    events, _, tasks = parts
    tasks.tasks["t-pr"] = {"id": "t-pr", "status": "ready", "pr_url": "https://github.com/o/r/pull/7", "goal_id": None}
    tasks.tasks["t-none"] = {"id": "t-none", "status": "running", "pr_url": None, "goal_id": None}
    posted, signed = [], []

    async def read_pull_request(repo, number):
        return PullRequest(repo=repo, number=number, url="", state="open", head_sha="abc", merge_sha="")

    async def pull_request_files(repo, number):
        return [
            {"path": "a.py", "status": "modified", "additions": 2, "deletions": 1, "patch": "@@ -1 +1,2 @@\n-x\n+y\n+z"}
        ]

    async def comment_on_lines(repo, number, head_sha, path, line, body, start_line=None, provenance=None):
        posted.append((repo, number, head_sha, path, line, start_line, body))
        signed.append(provenance)
        return "https://github.com/o/r/pull/7#c1"

    monkeypatch.setattr(code_hosts.GitHub, "read_pull_request", staticmethod(read_pull_request))
    monkeypatch.setattr(code_hosts.GitHub, "pull_request_files", staticmethod(pull_request_files))
    monkeypatch.setattr(code_hosts.GitHub, "comment_on_lines", staticmethod(comment_on_lines))

    diff = api.get("/v1/pulls/t-pr/diff", headers=OPERATOR).json()
    assert (diff["repo"], diff["number"], diff["head_sha"]) == ("o/r", 7, "abc")
    assert diff["files"][0]["additions"] == 2

    made = api.post(
        "/v1/pulls/t-pr/comments",
        json={"path": "a.py", "line": 2, "start_line": 1, "body": "Name it."},
        headers=OPERATOR,
    )
    assert made.status_code == 201 and made.json()["url"].endswith("#c1")
    assert posted == [("o/r", 7, "abc", "a.py", 2, 1, "**dave** wrote:\n\nName it.")]
    assert [(p.kind, p.task, p.by) for p in signed] == [("comment", "t-pr", "dave")], "it says who and which task"
    [commented] = [p for t, p in events.events if t == "pull_request_commented"]
    assert commented["path"] == "a.py"
    assert (commented["provenance"]["kind"], commented["provenance"]["by"]) == ("comment", "dave")
    assert api.get("/v1/pulls/t-none/diff", headers=OPERATOR).status_code == 404


def test_search_finds_goals_by_text_and_asks_the_task_api_for_tasks(api, parts):
    _, _, tasks = parts
    word = f"zebra{uuid.uuid4().hex[:6]}"
    api.post(
        "/v1/goals",
        json={"title": f"Fix {word} saves", "statement": "S.", "repos": [REPO], "label": _label(), "start": False},
        headers=OPERATOR,
    )
    tasks.search = lambda q, limit=10: [
        {"id": "t-9", "title": f"Crash in {q}", "status": "queued", "external_ref": "r"}
    ]

    found = api.get("/v1/search", params={"q": word}, headers=OPERATOR).json()

    assert [g["title"] for g in found["goals"]] == [f"Fix {word} saves"]
    assert found["tasks"][0]["id"] == "t-9"


def test_attempts_compare_each_finished_attempts_changes_and_say_when_a_pick_is_awaited(api, parts, monkeypatch):
    from meta_harness import code_hosts

    events, _, tasks = parts
    tasks.tasks["t-par"] = {
        "id": "t-par",
        "status": "running",
        "pr_url": None,
        "goal_id": None,
        "status_reason": "2 attempts finished: waiting for an operator to compare them and pick one",
        "reason_kind": "attempts_to_pick",
    }
    events.emit(
        "attempt_finished",
        {"attempt": 1, "candidate": "a", "decision": "finished", "spent_usd": "1"},
        task_id="t-par",
        run_id="t-par:run-1",
    )
    events.emit(
        "attempt_finished",
        {"attempt": 2, "candidate": "b", "decision": "final", "spent_usd": "2"},
        task_id="t-par",
        run_id="t-par:run-2",
    )

    async def workspace_diff(ref, run_id):
        return {
            "files": [{"path": "a.py", "additions": 3, "deletions": 1}],
            "patch": "diff --git a/a.py",
            "missing": False,
        }

    monkeypatch.setattr(code_hosts.github, "workspace_diff", workspace_diff)

    shown = api.get("/v1/pulls/t-par/attempts", headers=OPERATOR).json()

    assert shown["waiting"] is True
    assert [(a["attempt"], a["candidate"], len(a["files"])) for a in shown["attempts"]] == [(1, "a", 1), (2, "b", 0)]
    assert [a["pickable"] for a in shown["attempts"]] == [True, False], "a task naming no attempts: every finished one"

    # Sent back, the task waits on its new attempts 3 and 4: its earlier finished attempt 1 is listed, not offered.
    tasks.tasks["t-par"]["reason_facts"] = {"count": 2, "attempts": [3, 4]}
    for number in (3, 4):
        events.emit(
            "attempt_finished",
            {"attempt": number, "candidate": "a", "decision": "finished", "spent_usd": "1"},
            task_id="t-par",
            run_id=f"t-par:run-{number}",
        )
    again = api.get("/v1/pulls/t-par/attempts", headers=OPERATOR).json()
    assert [(a["attempt"], a["pickable"]) for a in again["attempts"]] == [(1, False), (2, False), (3, True), (4, True)]


def test_a_goal_may_lower_the_systems_parallel_limit_but_not_raise_it(api, monkeypatch):
    monkeypatch.setattr(planner_service, "system_max_parallel", lambda: 4)
    assert api.get("/v1/limits", headers=OPERATOR).json()["max_parallel"] == 4
    body = {"statement": "Some.", "repos": [REPO], "label": _label(), "start": False}

    refused = api.post("/v1/goals", json={**body, "max_parallel": 5}, headers=OPERATOR)
    assert refused.status_code == 422 and "more than the system's 4" in refused.json()["detail"]

    goal = api.post("/v1/goals", json={**body, "max_parallel": 2}, headers=OPERATOR).json()
    assert goal["max_parallel"] == 2
    assert api.patch(f"/v1/goals/{goal['id']}", json={"max_parallel": 9}, headers=OPERATOR).status_code == 422
    inherited = api.patch(f"/v1/goals/{goal['id']}", json={"max_parallel": None}, headers=OPERATOR).json()
    assert inherited["max_parallel"] is None
    assert api.patch(f"/v1/goals/{goal['id']}", json={"priority": 3}, headers=OPERATOR).json()["max_parallel"] is None


def test_a_merged_tasks_checks_a_newer_merge_canceled_show_the_run_that_replaced_them(api, parts, monkeypatch):
    from meta_harness import code_hosts
    from meta_harness.code_hosts import PullRequest

    _, _, tasks = parts
    tasks.tasks["t-m"] = {"id": "t-m", "status": "running", "pr_url": "https://github.com/o/r/pull/9", "goal_id": None}

    def check(name, status, conclusion=None):
        return {
            "name": name,
            **checks_said.of(status, conclusion),
            "started_at": None,
            "completed_at": None,
            "seconds": None,
            "url": f"https://github.com/o/r/runs/{name}",
        }

    runs = {
        "m1": [
            check("tests", "completed", "cancelled"),
            check("deploy", "completed", "failure"),
            check("e2e", "completed", "cancelled"),
            check("lint", "completed", "success"),
        ],
        # The newer merge re-ran tests and deploy; its e2e has not appeared yet.
        "m2": [check("tests", "completed", "success"), check("deploy", "in_progress")],
        "HEAD": [],
    }

    async def read_pull_request(repo, number):
        return PullRequest(repo=repo, number=number, url="", state="merged", head_sha="h", merge_sha="m1")

    async def check_details(repo, ref):
        return runs[ref]

    async def newest_containing(repo, base, sha):
        return "m2"

    monkeypatch.setattr(code_hosts.GitHub, "read_pull_request", staticmethod(read_pull_request))
    monkeypatch.setattr(code_hosts.GitHub, "check_details", staticmethod(check_details))
    monkeypatch.setattr(code_hosts.GitHub, "newest_containing", staticmethod(newest_containing))

    found = api.get("/v1/pulls/t-m/checks", headers=OPERATOR).json()

    by_name = {c["name"]: c for c in found["checks"]}
    assert found["state"] == "pending" and found["failed"] == []
    # Each replaced run says how it ended in Muxxy's terms, with the sentence for a stop: the console reads no
    # conclusion. GitHub's own word stays for a page loaded before the console read these.
    assert (by_name["tests"]["ended"], by_name["tests"]["said"], by_name["tests"]["replaced"]) == (
        "passed",
        "",
        {
            "sha": "m1",
            "conclusion": "cancelled",
            "ended": "stopped",
            "stop": "canceled",
            "reason": "",
            "limit_seconds": None,
            "said": "Stopped before finishing: it was canceled.",
        },
    )
    assert by_name["deploy"]["status"] == "in_progress" and by_name["deploy"]["replaced"]["ended"] == "failed"
    assert by_name["deploy"]["replaced"]["said"] == "", "a failure has no stop to say"
    assert by_name["e2e"]["status"] == "queued" and by_name["e2e"]["replaced"]["ended"] == "stopped"
    assert by_name["e2e"]["ended"] is None, "a check shown as queued has not ended"
    assert by_name["e2e"]["said"] == "", "nor stopped"
    assert "replaced" not in by_name["lint"]
