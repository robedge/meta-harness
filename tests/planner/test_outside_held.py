"""What an outside system holds is served apart from what needs a person, and Restart checks is a button that
does the whole step (planner/needs.py, restart_checks_api.py, activity.py, edge/app.py). No Postgres."""

from datetime import UTC, datetime
from types import SimpleNamespace

import pytest
from fastapi import FastAPI, HTTPException
from fastapi.testclient import TestClient

from meta_harness import said as plain_words
from meta_harness import outside
from meta_harness.edge import app as edge
from meta_harness.planner import activity, needs, restart_checks_api
from meta_harness.run_service import base_repair, checks_again
from meta_harness.code_hosts import CodeHostError
from meta_harness.supervisor import ledger
from meta_harness.tasks.store import list_tasks

NOW = datetime.now(UTC).isoformat()


def _waits(system: str) -> dict:
    return {"owner": "outside", "situation": "waits_on_outside", "system": system, "outside": system, "since": NOW}


def test_a_task_is_held_by_the_system_the_task_manager_or_the_scheduler_says_it_waits_on():
    assert needs.held_by({"status": "failed", "standing": _waits("model_provider")}) == "model_provider"
    queued = {"status": "queued", "held": {"kind": "outside", "detail": {"system": "temporal"}}}
    assert needs.held_by(queued) == "temporal"
    assert needs.held_by({"status": "queued", "held": {"kind": "goal_budget", "detail": {}}}) is None
    assert needs.held_by({"status": "failed", "standing": {"owner": "operator", "situation": "failed"}}) is None
    assert needs.held_by({"status": "running"}) is None


def test_a_goals_held_work_is_listed_in_a_needs_shape_with_what_holds_it(monkeypatch):
    monkeypatch.setattr(base_repair, "held_by", lambda repo: "github_actions" if repo == "o/held" else "")
    goal = {"id": "g-1", "title": "Tidy the API", "repos": ["o/held", "o/fine"]}
    tasks = [
        {"id": "t-1", "status": "failed", "title": "Add a route", "standing": _waits("model_provider"), "pr_url": ""},
        {"id": "t-2", "status": "failed", "title": "Mine", "standing": {"owner": "operator", "situation": "failed"}},
        {"id": "t-3", "status": "closed", "title": "Done", "standing": _waits("model_provider")},
    ]
    unread = {
        "held_reason": "it changes .github/workflows/ci.yml, and its access could not be read yet",
        "held_kind": "outside",
        "held_system": "github_api",
    }
    links = [
        {"ref": "github:o/r#4", "state": "open", "task_id": None, "title": "Tidy CI", **unread},
        {"ref": "github:o/r#5", "state": "open", "task_id": None, "title": "Big", "held_reason": "sized large"},
    ]

    found = needs.waiting_of_goal(goal, tasks, links)

    assert [(w["action"], w["held_by"], w["title"]) for w in found] == [
        ("open_task", "model_provider", "Add a route"),
        ("open_issue", "github_api", "Tidy CI"),
        ("open_repo", "github_actions", "o/held"),
    ]
    for item in found:
        assert {"what", "ref", "action", "task_id", "pr_url", "asks", "title", "goal_id", "goal", "key"} <= set(item)
        assert item["what"] == outside.says(item["held_by"]) and item["asks"] == "", "it asks nothing of anyone"
        assert (item["goal_id"], item["goal"]) == ("g-1", "Tidy the API")
    assert len({item["key"] for item in found}) == 3


def test_the_needs_endpoint_serves_held_work_apart_and_never_counts_it(monkeypatch):
    held = [{"action": "open_task", "task_id": "t-1", "held_by": "github_actions", "key": "waiting:t-1"}]
    asked = [{"action": "merge", "task_id": "t-2", "key": "merge:t-2"}]
    monkeypatch.setattr(needs, "gather_both", lambda tasks, events=None: (asked, held))
    app = FastAPI()
    plain_words.install_scrubber(app)  # as every service does, so an error is text a person reads
    needs.register(app, lambda: "dave", object())

    answer = TestClient(app).get("/v1/needs").json()

    assert answer == {"needs": asked, "count": 1, "waiting": held, "informs": []}


def test_the_task_api_lists_the_tasks_an_outside_system_holds():
    import inspect

    from meta_harness.tasks import service

    assert '"outside"' in next(
        line for line in inspect.getsource(service).splitlines() if "has_it: Literal[" in line
    ), "GET /v1/tasks?has_it=outside is accepted"
    assert "owner = %s" in inspect.getsource(list_tasks), "and filters by the standing's owner, whichever it is"


def test_a_pull_request_in_the_activity_names_what_holds_its_task():
    class Reader:
        def read(self, from_position=0, limit=500, **filters):
            return {"events": []}

    def task(name: str, **more) -> dict:
        return {
            "id": name,
            "title": name,
            "repo": "o/r",
            "status": "ready",
            "pr_url": f"https://github.com/o/r/pull/{len(name)}",
            "created_at": NOW,
            "updated_at": NOW,
            **more,
        }

    found = activity.activity([task("held", standing=_waits("github_actions")), task("free-one")], Reader(), 7)
    assert {pr["task_id"]: pr["held_by"] for pr in found["prs"]} == {"held": "github_actions", "free-one": None}


def test_the_edge_sends_restart_checks_to_the_planner_and_every_other_task_call_to_the_task_api(monkeypatch):
    monkeypatch.setenv("MH_PLANNER_URL", "http://planner.test")
    monkeypatch.setenv("MH_TASKS_URL", "http://tasks.test")
    assert edge.target_for("/v1/tasks/t-1/restart-checks") == "http://planner.test"
    assert edge.target_for("/v1/tasks/t-1/retry") == "http://tasks.test"
    assert edge.target_for("/v1/tasks/t-1") == "http://tasks.test"
    assert edge.target_for("/v1/outside") == "http://planner.test"
    assert not edge.service_only("POST", "/v1/tasks/t-1/restart-checks"), "a person presses it"


class Host:
    def __init__(self, state: str = "open") -> None:
        self.state, self.restarted, self.fails = state, [], None

    async def read_pull_request(self, repo: str, number: int):
        return SimpleNamespace(state=self.state, head_sha="a" * 40)

    async def restart_checks(self, repo: str, number: int) -> None:
        if self.fails:
            raise self.fails
        self.restarted.append((repo, number))


@pytest.fixture
def pressed(monkeypatch):
    """The route over a fake code host: (client, host, emitted events, ledger rows, tasks by id)."""
    host, emitted, rows = Host(), [], []
    tasks = {"t-1": {"id": "t-1", "goal_id": "g-1", "pr_url": "https://github.com/o/r/pull/9", "standing": {}}}
    monkeypatch.setattr(ledger, "write", rows.append)

    async def task_pull(task_id: str):
        if task_id not in tasks:
            raise HTTPException(status_code=404, detail="no such task")
        if not tasks[task_id].get("pr_url"):
            raise restart_checks_api.NoPullRequest()
        return tasks[task_id], "o/r", 9

    events = SimpleNamespace(emit=lambda kind, payload, **fields: emitted.append((kind, payload, fields)))
    app = FastAPI()
    plain_words.install_scrubber(app)  # as every service does, so an error is text a person reads
    restart_checks_api.register(app, lambda: "dave@example.com", task_pull, events, host)
    return TestClient(app), host, emitted, rows, tasks


def test_restart_checks_closes_and_reopens_the_pull_request_and_records_who_pressed_it(pressed):
    client, host, emitted, rows, _ = pressed

    answer = client.post("/v1/tasks/t-1/restart-checks")

    assert answer.status_code == 202 and answer.json()["restarted"] is True
    assert host.restarted == [("o/r", 9)]
    [(kind, payload, fields)] = emitted
    assert kind == "pull_request_checks_restarted" and payload == {"repo": "o/r", "number": 9, "head_sha": "a" * 40}
    assert fields == {"task_id": "t-1", "actor": "dave@example.com"}
    # Recorded by the one function every restart goes through (checks_again.restart), in the shape it always had, so
    # the Task Manager and the run's wait for its checks both know the checks were restarted at this commit.
    [row] = rows
    assert (row["remedy"], row["finding"], row["outcome"]) == ("restart_checks", "a" * 40, "started")
    assert (row["goal_id"], row["of"], row["because"]) == ("g-1", None, "dave@example.com pressed Restart checks")
    assert checks_again.restarted_at(row, "a" * 40)


def test_restart_checks_is_refused_with_what_to_do_when_there_is_nothing_to_restart(pressed):
    client, host, emitted, _, tasks = pressed
    assert client.post("/v1/tasks/t-other/restart-checks").status_code == 404, "a task the caller may not see"
    tasks["t-1"]["pr_url"] = ""
    none = client.post("/v1/tasks/t-1/restart-checks")
    assert none.status_code == 409 and "no open pull request" in none.json()["detail"]
    tasks["t-1"]["pr_url"] = "https://github.com/o/r/pull/9"
    host.state = "merged"
    merged = client.post("/v1/tasks/t-1/restart-checks")
    assert merged.status_code == 409 and "is merged" in merged.json()["detail"]
    assert host.restarted == [] and emitted == []


def test_restart_checks_does_nothing_during_an_actions_outage_and_says_so_in_the_one_sentence(pressed, monkeypatch):
    client, host, emitted, _, _ = pressed

    async def page() -> dict[str, str]:
        return {"Actions": "major_outage"}

    monkeypatch.setattr(outside, "_status_page", page)
    waits = client.post("/v1/tasks/t-1/restart-checks")
    assert waits.status_code == 409 and waits.json()["detail"] == outside.says("github_actions")
    assert host.restarted == [] and emitted == []


def test_restart_checks_says_github_is_down_when_it_does_not_answer(pressed):
    client, host, emitted, _, _ = pressed
    host.fails = CodeHostError("GitHub PATCH /repos/o/r/pulls/9 answered 503: unavailable", status=503)
    failed = client.post("/v1/tasks/t-1/restart-checks")
    assert failed.status_code == 502 and failed.json()["detail"] == outside.says("github_pulls")
    assert emitted == []
