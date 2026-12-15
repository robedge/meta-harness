"""A pass of the supervisor against Postgres, with the Task API, Temporal and the code host faked."""

import uuid
from datetime import UTC, datetime, timedelta
from decimal import Decimal

import dataclasses

import pytest

from meta_harness.run_service.shared import NO_REVIEWER, WAITS_FOR_BASE
from meta_harness import db, migrations
from meta_harness.planner import store as goal_store
from meta_harness.check_endings import STOPPED, TIME_LIMIT
from meta_harness.code_hosts import FAILED, PASSED, CheckRun, PullRequest
from meta_harness.supervisor import standing
from meta_harness.supervisor.loop import GRACE, Supervisor, spent_so_far
from meta_harness.tasks.client import TaskApiError

pytestmark = pytest.mark.db
REPO = "davecthomas/meta-harness"


@pytest.fixture(scope="module", autouse=True)
def migrated():
    try:
        with db.connect() as conn:
            migrations.apply(conn)
    except Exception as err:  # noqa: BLE001
        pytest.skip(f"no Postgres at {db.database_url()}: {err}")


@pytest.fixture(autouse=True)
def clean():
    with db.connect(autocommit=True) as conn:
        conn.execute("TRUNCATE supervisor.standing, scheduler.repo_area_lock")
    yield


class Tasks:
    """The Task API as the supervisor uses it."""

    def __init__(self):
        self.tasks: dict[str, dict] = {}
        self.recovered: list[tuple[str, str, str]] = []
        self.canceled: list[tuple[str, str]] = []
        self.driven: list[tuple[str, str, str, str]] = []
        self.uncounted: list[str] = []
        self.refuse: str | None = None

    def add(self, status: str, **fields) -> dict:
        task_id = f"t-{uuid.uuid4().hex[:8]}"
        self.tasks[task_id] = {"id": task_id, "status": status, "repo": REPO, "goal_id": None, **fields}
        return self.tasks[task_id]

    def page(self, statuses=None, goal_id=None, limit=25, offset=0):
        found = [t for t in self.tasks.values() if not statuses or t["status"] in statuses]
        return {"tasks": found[offset : offset + limit], "total": len(found)}

    def get(self, task_id):
        return self.tasks[task_id]

    def recover(self, task_id, why, spent_usd="0"):
        if self.refuse:
            raise TaskApiError(503, self.refuse)
        self.recovered.append((task_id, why, spent_usd))
        task = self.tasks[task_id]
        task["status"] = "canceled" if task.get("cancel_requested") else "queued"
        return task

    def drive(self, task_id, action, why, spent_usd="0", counted=True, complexity=None, after_restart=None):
        self.driven.append((task_id, action, why, spent_usd))
        self.uncounted += [] if counted else [task_id]
        task = self.tasks[task_id]
        # As the Task API counts it (tasks.store.drive): only a retry after the worker's own restart is a restart
        # retry. A drive that does not say counts every uncounted retry as one, as before.
        restarted = (not counted and action == "retry") if after_restart is None else after_restart
        task.update(
            status="queued",
            drives=int(task.get("drives") or 0) + (1 if counted else 0),
            restart_retries=int(task.get("restart_retries") or 0) + (1 if restarted else 0),
        )
        if complexity:
            task["complexity"] = complexity
        return task

    def budget(self, task_id, action, max_usd=None, actor=None):
        self.budgeted = [*getattr(self, "budgeted", []), (task_id, action, max_usd)]
        self.tasks[task_id].update(waiting_on=None, max_usd=max_usd)
        return self.tasks[task_id]

    def cancel(self, task_id, reason="", actor=None):
        self.canceled.append((task_id, reason))
        self.tasks[task_id]["status"] = "canceled"
        return self.tasks[task_id]

    def set_status(self, task_id, status, reason=None, **fields):
        self.tasks[task_id].update(status=status, status_reason=reason)
        return self.tasks[task_id]


class Events:
    def __init__(self):
        self.emitted: list[tuple[str, dict, dict]] = []
        self.stored: list[dict] = []

    def emit(self, event_type, payload=None, **fields):
        self.emitted.append((event_type, payload or {}, fields))
        return "id"

    def read(self, from_position=0, limit=500, **filters):
        wanted = filters.get("event_type", "").split(",")
        found = [e for e in self.stored if e["task_id"] == filters.get("task_id") and e["event_type"] in wanted]
        return {"events": found}


class Workflows:
    def __init__(self):
        self.states: dict[str, str] = {}
        # Each run the Task Manager stopped because its pull request ended outside Muxxy: (task, state, pr_url).
        self.stopped: list[tuple[str, str, str]] = []

    async def state(self, task_id):
        return self.states.get(task_id, "none")

    async def end_at_pull_request(self, task_id, state, pr_url):
        self.stopped.append((task_id, state, pr_url))
        return self.states.get(task_id) == "running"


class Host:
    def __init__(self):
        self.pulls: dict[int, str] = {}
        self.reads = 0
        # For an open pull request: what the code host says of a merge, and its head's checks.
        self.raw: dict[int, dict] = {}
        self.checks: dict[int, list] = {}
        # The checks each base branch requires, and the pull requests whose checks were restarted.
        self.required: dict[str, list[str]] = {}
        self.restarted: list[int] = []
        # When each pull request that ended did, as the code host says it; none given: not said.
        self.ended: dict[int, str] = {}

    async def pull_request(self, repo, number):
        return {"head": {"sha": f"head-{number}"}, **self.raw[number]}

    async def check_runs(self, repo, sha):
        return self.checks.get(int(sha.removeprefix("head-")), [])

    async def required_checks(self, repo, branch):
        return list(self.required.get(branch, []))

    async def restart_checks(self, repo, number):
        self.restarted.append(number)

    async def read_pull_request(self, repo, number):
        self.reads += 1
        state = self.pulls[number]
        url = f"https://github.com/{repo}/pull/{number}"
        return PullRequest(repo, number, url, state, "abc", "def", self.ended.get(number, ""))


@pytest.fixture
def world():
    tasks, events, workflows, host = Tasks(), Events(), Workflows(), Host()
    return Supervisor(tasks, events, workflows, host), tasks, events, workflows, host


def _goal(status: str) -> str:
    with db.connect(autocommit=True) as conn:
        new = goal_store.NewGoal(statement="Fix bugs", repos=[REPO], label=f"mh:test-{uuid.uuid4().hex[:6]}")
        goal = goal_store.create(conn, "dave", new)
        if status != goal["status"]:
            conn.execute(
                "UPDATE planner.goal SET status = %s, plan_approved_at = now() WHERE id = %s", (status, goal["id"])
            )
        return goal["id"]


def _standing(task_id: str) -> dict | None:
    with db.connect(autocommit=True) as conn:
        return standing.get(conn, task_id)


def _admit(task_id: str) -> None:
    with db.connect(autocommit=True) as conn:
        conn.execute(
            "INSERT INTO scheduler.repo_area_lock (task_id, repo, area, expires_at) VALUES (%s, %s, '', now() + interval '1 hour')",
            (task_id, REPO),
        )


async def test_a_running_task_with_no_workflow_is_recovered_once_it_has_stood_so_for_the_grace(world):
    supervisor, tasks, events, workflows, _ = world
    orphan = tasks.add("running", pr_url=None, waiting_on="budget")
    working = tasks.add("running")
    workflows.states = {orphan["id"]: "ended", working["id"]: "running"}
    events.stored = [
        {"task_id": orphan["id"], "event_type": "attempt_finished", "payload": {"spent_usd": "1.25"}},
        {"task_id": orphan["id"], "event_type": "task_retried", "payload": {}},
        {"task_id": orphan["id"], "event_type": "attempt_finished", "payload": {"spent_usd": "2.50"}},
        {"task_id": orphan["id"], "event_type": "attempt_finished", "payload": {"spent_usd": "0.75"}},
    ]
    start = datetime.now(UTC)

    first = await supervisor.pass_once(start)

    assert first.recovered == [] and tasks.recovered == [], "a status write may still be on its way"
    found = _standing(orphan["id"])
    assert (found["owner"], found["situation"]) == ("supervisor", "no_workflow")
    assert _standing(working["id"])["owner"] == "workflow"
    assert first.owners == {"supervisor": 1, "workflow": 1}
    assert [(p["owner"], f["task_id"]) for t, p, f in events.emitted if t == "task_standing"] == [
        ("supervisor", orphan["id"]),
        ("workflow", working["id"]),
    ]

    later = await supervisor.pass_once(start + GRACE + timedelta(seconds=30))

    assert later.recovered == [orphan["id"]]
    assert tasks.recovered == [(orphan["id"], "its run ended without recording how the task ended", "3.25")]
    assert spent_so_far(events, orphan["id"]) == Decimal("3.25"), "what it spent since its last retry is carried"


async def test_a_task_asked_to_cancel_with_no_workflow_is_canceled_not_started_again(world):
    supervisor, tasks, _, workflows, _ = world
    task = tasks.add("running", cancel_requested=True)
    start = datetime.now(UTC)
    await supervisor.pass_once(start)

    result = await supervisor.pass_once(start + GRACE + timedelta(seconds=30))

    assert result.ended == [task["id"]] and task["status"] == "canceled"


async def test_a_queued_task_the_scheduler_started_whose_workflow_is_gone_is_recovered(world):
    supervisor, tasks, _, workflows, _ = world
    lost, waiting = tasks.add("queued"), tasks.add("queued")
    _admit(lost["id"])
    workflows.states = {lost["id"]: "ended"}
    start = datetime.now(UTC)
    await supervisor.pass_once(start)

    result = await supervisor.pass_once(start + GRACE + timedelta(seconds=30))

    assert result.recovered == [lost["id"]]
    assert _standing(waiting["id"])["owner"] == "scheduler"


async def test_an_unreachable_temporal_moves_no_task(world):
    supervisor, tasks, _, workflows, _ = world
    task = tasks.add("running")
    workflows.states = {task["id"]: "unknown"}
    start = datetime.now(UTC)
    await supervisor.pass_once(start)

    result = await supervisor.pass_once(start + GRACE * 4)

    assert result.recovered == [] and tasks.recovered == []
    found = _standing(task["id"])
    assert (found["owner"], found["situation"], found["system"]) == ("outside", "waits_on_outside", "temporal")


async def test_a_recovery_the_task_service_refuses_is_tried_again_after_a_longer_wait_each_time(world):
    supervisor, tasks, _, workflows, _ = world
    task = tasks.add("running")
    tasks.refuse = "the task service is down"
    start = datetime.now(UTC)
    await supervisor.pass_once(start)

    failed = await supervisor.pass_once(start + GRACE + timedelta(seconds=30))

    assert failed.recovered == [] and "the task service is down" in failed.errors[0]
    found = _standing(task["id"])
    assert found["attempts"] == 1 and "the task service is down" in found["last_error"]
    tasks.refuse = None
    assert (await supervisor.pass_once(datetime.now(UTC) + timedelta(seconds=20))).recovered == [], "too soon"
    assert (await supervisor.pass_once(datetime.now(UTC) + GRACE + timedelta(minutes=2))).recovered == [task["id"]]


async def test_a_parked_task_no_sweep_covers_is_ended_when_its_pull_request_ends(world):
    supervisor, tasks, events, _, host = world
    url = f"https://github.com/{REPO}/pull"
    merged = tasks.add("ready", pr_url=f"{url}/11")
    closed = tasks.add("review_unresolved", pr_url=f"{url}/12", goal_id=_goal("paused"))
    open_ = tasks.add("ready", pr_url=f"{url}/13")
    swept = tasks.add("ready", pr_url=f"{url}/14", goal_id=_goal("active"))
    host.pulls = {11: "merged", 12: "closed", 13: "open", 14: "merged"}

    result = await supervisor.pass_once()

    assert sorted(result.ended) == sorted([merged["id"], closed["id"]])
    assert (merged["status"], closed["status"], open_["status"]) == ("closed", "canceled", "ready")
    assert swept["status"] == "ready" and _standing(swept["id"])["owner"] == "planner", "its goal's sweep ends it"
    ask = _standing(open_["id"])
    assert ask["owner"] == "operator" and "Merge pull request #13" in ask["ask"]
    assert {t for t, _, _ in events.emitted} >= {"pull_request_merged", "pull_request_closed"}
    # A pull request is read again only after a while, not on every pass.
    await supervisor.pass_once()
    reads = host.reads
    await supervisor.pass_once()
    assert host.reads == reads


async def test_tasks_of_an_ended_goal_that_have_not_started_are_canceled(world):
    supervisor, tasks, _, _, _ = world
    canceled_goal, met_goal, active_goal = _goal("canceled"), _goal("met"), _goal("active")
    queued = tasks.add("queued", goal_id=canceled_goal)
    blocked = tasks.add("blocked", goal_id=met_goal)
    kept = tasks.add("blocked", goal_id=active_goal)

    result = await supervisor.pass_once()

    assert sorted(result.canceled) == sorted([queued["id"], blocked["id"]])
    assert dict(tasks.canceled) == {
        queued["id"]: "its goal was canceled, so it will never start",
        blocked["id"]: "its goal was completed, so it will never start",
    }
    assert kept["status"] == "blocked" and _standing(kept["id"])["owner"] == "planner"


async def test_a_closed_task_is_forgotten_and_a_failed_one_names_what_an_operator_does(world):
    supervisor, tasks, _, _, _ = world
    failed, done = tasks.add("failed"), tasks.add("running")
    await supervisor.pass_once()
    done["status"] = "closed"

    await supervisor.pass_once()

    assert _standing(done["id"]) is None
    found = _standing(failed["id"])
    assert found["owner"] == "operator" and "Retry it" in found["ask"]


async def test_a_failure_no_rule_writes_is_said_in_its_cards_words(world):
    """A run stopped for its disk use has no sentence in said.py STOPS: the Task Manager says the cause and fix its
    card shows, never that it could not tell why."""
    from meta_harness import said

    supervisor, tasks, _, _, _ = world
    failed = tasks.add(
        "failed",
        status_reason="DiskLimit: Muxxy stopped the run because its files held 11.0 GB",
        reason_kind="run_disk_limit",
        reason_facts={"cause": "DiskLimit"},
    )
    await supervisor.pass_once()

    found = _standing(failed["id"])
    cause, step = said.failure(failed)
    assert cause == "Muxxy stopped the task's run because it wrote more to disk than one run may."
    assert found["said"]["text"] == f"{cause} {step}", found["said"]


def _auto_merge_goal() -> str:
    goal_id = _goal("active")
    with db.connect(autocommit=True) as conn:
        conn.execute("UPDATE planner.goal SET auto_merge = true WHERE id = %s", (goal_id,))
    return goal_id


async def test_ready_tasks_of_an_auto_merge_goal_are_merged_fixed_or_waited_on_by_how_their_pull_request_stands(world):
    supervisor, tasks, events, _, host = world
    goal_id, url = _auto_merge_goal(), f"https://github.com/{REPO}/pull"
    done = CheckRun("ci", "completed", PASSED, "")
    clean = tasks.add("ready", pr_url=f"{url}/21", goal_id=goal_id)
    conflict = tasks.add("ready", pr_url=f"{url}/22", goal_id=goal_id)
    failing = tasks.add("ready", pr_url=f"{url}/23", goal_id=goal_id)
    pending = tasks.add("ready", pr_url=f"{url}/24", goal_id=goal_id)
    tried = tasks.add("ready", pr_url=f"{url}/25", goal_id=goal_id, drives=3)
    by_hand = tasks.add("ready", pr_url=f"{url}/26", goal_id=_goal("active"))
    host.pulls = {n: "open" for n in range(21, 27)}
    host.raw = {
        21: {"mergeable": True, "mergeable_state": "clean"},
        22: {"mergeable": False, "mergeable_state": "dirty"},
        23: {"mergeable": True, "mergeable_state": "unstable"},
        24: {"mergeable": True, "mergeable_state": "blocked"},
        25: {"mergeable": True, "mergeable_state": "clean"},
    }
    host.checks = {21: [done], 22: [done], 23: [CheckRun("ci", "completed", FAILED, "")], 25: [done]}
    events.stored = [{"task_id": clean["id"], "event_type": "attempt_finished", "payload": {"spent_usd": "4.00"}}]

    result = await supervisor.pass_once()

    assert sorted(result.driven) == sorted([clean["id"], conflict["id"], failing["id"], tried["id"]])
    assert {(task_id, action) for task_id, action, _, _ in tasks.driven} == {
        (clean["id"], "merge"),
        (conflict["id"], "merge"),
        (failing["id"], "review"),
        (tried["id"], "merge"),
    }
    # Asking for a merge the code host would take is none of a task's tries, used up or not.
    assert sorted(tasks.uncounted) == sorted([clean["id"], tried["id"]])
    assert (clean["drives"], tried["drives"]) == (0, 3)
    assert [spent for task_id, _, _, spent in tasks.driven if task_id == clean["id"]] == ["4.00"], (
        "its spend is carried"
    )
    waiting = _standing(pending["id"])
    assert (waiting["owner"], waiting["situation"]) == ("supervisor", "merge_waiting")
    assert pending["status"] == "ready" and waiting["attempts"] == 0, "a wait is not an attempt"
    assert _standing(by_hand["id"])["owner"] == "operator", "its goal does not merge by itself"


async def test_a_pull_request_the_code_host_would_take_is_merged_once_per_commit_whatever_the_tries(world):
    """On 2026-11-22 a pull request sat clean for nine hours with its task's tries used up: each try had brought
    the base in and asked for the merge while the new head's required check was still running."""
    supervisor, tasks, _, _, host = world
    goal_id, url = _auto_merge_goal(), f"https://github.com/{REPO}/pull"
    task = tasks.add("ready", pr_url=f"{url}/31", goal_id=goal_id, drives=3)
    host.pulls = {31: "open"}
    host.raw = {31: {"mergeable": True, "mergeable_state": "clean"}}
    host.checks = {31: [CheckRun("ci", "completed", PASSED, "")]}

    await supervisor.pass_once()
    assert [(t, a) for t, a, _, _ in tasks.driven] == [(task["id"], "merge")] and tasks.uncounted == [task["id"]]

    # The code host refused it only because a required check had not finished: it is asked again.
    waiting = 'GitHub would not merge it: 405: {"message":"Required status check \\"e2e\\" is in progress."}'
    task.update(status="ready", status_reason=f"review round 1 came back clean; {waiting}")
    supervisor.forget_reads(task["id"])
    # The same standing is acted on again only after a wait, which is what keeps this from looping.
    await supervisor.pass_once(datetime.now(UTC) + timedelta(hours=2))
    assert len(tasks.driven) == 2 and task["drives"] == 3

    # Refused at the same commit for anything else, it is a person's, and the standing says what happened.
    task.update(status="ready", status_reason="review round 1 came back clean; GitHub would not merge it: 405")
    supervisor.forget_reads(task["id"])
    await supervisor.pass_once(datetime.now(UTC) + timedelta(hours=8))
    assert len(tasks.driven) == 2
    refused = _standing(task["id"])
    assert (refused["owner"], refused["situation"]) == ("planner", "set_aside")
    assert "refused the merge when the Task Manager asked" in refused["reason"]


async def test_a_ready_tasks_check_that_stopped_sends_it_back_to_review_whoever_merges_it(world):
    """A stop is no failure of the change: the review loop's wait starts the check again, and the standing names the
    check and why it stopped."""
    supervisor, tasks, events, _, host = world
    url = f"https://github.com/{REPO}/pull"
    auto = tasks.add("ready", pr_url=f"{url}/61", goal_id=_auto_merge_goal())
    mine = tasks.add("ready", pr_url=f"{url}/62", goal_id=_goal("active"))
    stopped = CheckRun("web", "completed", STOPPED, "", stop=TIME_LIMIT, reason="exceeded 10m0s")
    host.pulls = {61: "open", 62: "open"}
    host.raw = {n: {"mergeable": True, "mergeable_state": "unstable"} for n in (61, 62)}
    host.checks = {n: [CheckRun("ci", "completed", PASSED, ""), stopped] for n in (61, 62)}
    # The review passed at auto's head, so its send-back keeps it and runs only the checks; mine's was at an older head.
    for task, head in ((auto, "abc"), (mine, "older")):
        review = {"round": 1, "verdict": "clean", "head_sha": head}
        events.stored.append({"task_id": task["id"], "event_type": "pull_request_reviewed", "payload": review})

    await supervisor.pass_once()

    assert {(t, a) for t, a, _, _ in tasks.driven} == {(auto["id"], "review"), (mine["id"], "review")}
    said_did = {e[2]["task_id"]: e[1]["did"] for e in events.emitted if e[0] == "remedy_applied"}
    assert said_did[auto["id"]].startswith("sent it back to run its checks again, keeping the review that passed")
    assert said_did[mine["id"]] == "sent it back for another review"
    for task in (auto, mine):
        sent = _standing(task["id"])
        assert (sent["owner"], sent["situation"]) == ("supervisor", "merge_check_stopped")
        assert "web stopped on pull request" in sent["reason"] and "fail" not in sent["reason"]
        assert sent["said"]["kind"] == "merge_check_stopped"
        assert "stopped on pull request" in sent["said"]["text"] and "exceeded 10m0s" in sent["said"]["text"]


async def test_a_task_whose_checks_come_to_a_state_muxxy_does_not_know_leaves_the_other_tasks_turns_alone(
    world, monkeypatch
):
    """pulls.UnknownChecks is a Fault: the pass records it against that task and goes on with the rest."""
    from meta_harness.run_service import base_failures

    supervisor, tasks, _, _, host = world
    goal_id, url = _auto_merge_goal(), f"https://github.com/{REPO}/pull"
    broken = tasks.add("ready", pr_url=f"{url}/63", goal_id=goal_id)
    fine = tasks.add("ready", pr_url=f"{url}/64", goal_id=goal_id)
    host.pulls = {63: "open", 64: "open"}
    host.raw = {n: {"mergeable": True, "mergeable_state": "clean"} for n in (63, 64)}
    host.checks = {n: [CheckRun("ci", "completed", PASSED, "")] for n in (63, 64)}
    real = base_failures.state_of

    async def state_of(repo, base, head, checks, host=None):
        if head == "head-63":
            return "made_up", base_failures.Whose()
        return await real(repo, base, head, checks, host=host)

    monkeypatch.setattr(base_failures, "state_of", state_of)

    result = await supervisor.pass_once()

    assert [error.split(":")[0] for error in result.errors] == [broken["id"]]
    assert [(t, a) for t, a, _, _ in tasks.driven] == [(fine["id"], "merge")]


async def test_a_merge_left_waiting_for_the_base_by_an_earlier_version_is_seen_through_at_once(world):
    """Merges once waited for main's checks. One parked that way merges now, whatever main's checks say."""
    supervisor, tasks, _, _, host = world
    goal_id, url = _auto_merge_goal(), f"https://github.com/{REPO}/pull"
    why = f"review round 1 came back clean; {WAITS_FOR_BASE}: main's checks at b0 (ci) failed"
    auto = tasks.add("ready", pr_url=f"{url}/61", goal_id=goal_id, status_reason=why, resume="merge")
    # Asked for by a person, in a goal that does not merge by itself.
    by_hand = _goal("active")
    asked = tasks.add("ready", pr_url=f"{url}/62", goal_id=by_hand, status_reason=why, resume="merge")
    never = tasks.add("ready", pr_url=f"{url}/63", goal_id=by_hand, status_reason="review round 1 came back clean")
    host.pulls = {61: "open", 62: "open", 63: "open"}
    host.raw = {n: {"mergeable": True, "mergeable_state": "clean"} for n in host.pulls}
    host.checks = {n: [CheckRun("ci", "completed", PASSED, "")] for n in host.pulls}

    await supervisor.pass_once()

    assert {(task_id, action) for task_id, action, _, _ in tasks.driven} == {
        (auto["id"], "merge"),
        (asked["id"], "merge"),
    }
    assert _standing(never["id"])["owner"] == "operator"


async def test_a_mergeable_pull_request_no_model_reviewed_is_never_merged_by_the_task_manager(world):
    supervisor, tasks, _, _, host = world
    goal_id, url = _auto_merge_goal(), f"https://github.com/{REPO}/pull"
    # As the review loop words it: the only reviewer is the model that wrote the change.
    why = f"{NO_REVIEWER}: every reviewer pair is the model that wrote it"
    unreviewed = tasks.add("ready", pr_url=f"{url}/51", goal_id=goal_id, status_reason=why)
    reviewed = tasks.add("ready", pr_url=f"{url}/52", goal_id=goal_id, status_reason="review round 1 came back clean")
    host.pulls = {51: "open", 52: "open"}
    host.raw = {n: {"mergeable": True, "mergeable_state": "clean"} for n in (51, 52)}
    host.checks = {n: [CheckRun("ci", "completed", PASSED, "")] for n in (51, 52)}

    for hours in (0, 2, 30):
        supervisor.forget_reads(unreviewed["id"])
        await supervisor.pass_once(datetime.now(UTC) + timedelta(hours=hours))

    assert {task_id for task_id, _, _, _ in tasks.driven} == {reviewed["id"]}, "the same one, reviewed, merges"
    standing = _standing(unreviewed["id"])
    assert (standing["owner"], standing["situation"]) == ("operator", "merge_unreviewed")
    assert "no model could review" in standing["reason"] and "press Merge" in standing["ask"]


async def test_an_unresolved_task_behind_a_conflict_is_started_over_once_then_set_aside(world):
    supervisor, tasks, _, _, host = world
    task = tasks.add(
        "review_unresolved",
        pr_url=f"https://github.com/{REPO}/pull/41",
        goal_id=_auto_merge_goal(),
        drives=3,
        status_reason="fix round 1 changed nothing",
    )
    host.pulls, host.raw = {41: "open"}, {41: {"mergeable": False, "mergeable_state": "dirty"}}

    await supervisor.pass_once()

    assert [(t, a, spent) for t, a, _, spent in tasks.driven] == [(task["id"], "restart", "0")]
    assert tasks.uncounted == [task["id"]], "a start-over is none of the tries the task had"
    with db.connect(autocommit=True) as conn:
        row = conn.execute(
            "SELECT remedy, did, next FROM supervisor.remedy WHERE task_id = %s", (task["id"],)
        ).fetchone()
    assert (
        row[0] == "start_over"
        and "started it over from the current default branch" in row[1]
        and "the Task Manager takes the next step its goal allows" in row[2]
    )

    # The fresh run did not come clean either, and conflicts again: that was the one start-over.
    task.update(status="review_unresolved", drives=3)
    supervisor.forget_reads(task["id"])
    await supervisor.pass_once(datetime.now(UTC) + timedelta(hours=8))
    assert len(tasks.driven) == 1
    stuck = _standing(task["id"])
    assert (stuck["owner"], stuck["situation"]) == ("planner", "set_aside")


async def test_a_start_over_keeps_what_the_task_spent_and_needs_room_for_one_more_run(world):
    """On 2026-12-05 a task that had spent $3.93 of its $8.00 was started over with nothing counted. Its fresh
    run spent $7.12 more, and the task ended at $11.76."""
    supervisor, tasks, events, _, host = world

    def parked(number: int, runs: list[str]) -> dict:
        task = tasks.add(
            "review_unresolved",
            pr_url=f"https://github.com/{REPO}/pull/{number}",
            goal_id=_auto_merge_goal(),
            drives=3,
            max_usd="8.00",
            status_reason="fix round 1 changed nothing",
        )
        host.pulls[number], host.raw[number] = "open", {"mergeable": False, "mergeable_state": "dirty"}
        events.stored += [
            {"task_id": task["id"], "event_type": "attempt_finished", "payload": {"spent_usd": cost}} for cost in runs
        ]
        return task

    roomy, tight = parked(51, ["1.44", "2.49"]), parked(52, ["1.44", "5.00"])
    # A person's own start over begins a new count: what ran before it is not this try's.
    events.stored.insert(0, {"task_id": roomy["id"], "event_type": "attempt_finished", "payload": {"spent_usd": "6"}})
    events.stored.insert(1, {"task_id": roomy["id"], "event_type": "task_restarted", "payload": {}})

    await supervisor.pass_once()

    # The other has $1.56 left and a last run of $5.00: it is not started over.
    assert [(t, a, spent) for t, a, _, spent in tasks.driven] == [(roomy["id"], "restart", "3.93")]
    assert _standing(tight["id"])["owner"] != "supervisor"


async def test_checks_that_never_report_are_set_aside_after_a_day(world):
    supervisor, tasks, _, _, host = world
    task = tasks.add("ready", pr_url=f"https://github.com/{REPO}/pull/31", goal_id=_auto_merge_goal())
    host.pulls, host.raw = {31: "open"}, {31: {"mergeable": True, "mergeable_state": "blocked"}}
    start = datetime.now(UTC)
    await supervisor.pass_once(start)
    assert _standing(task["id"])["situation"] == "merge_waiting"

    await supervisor.pass_once(start + timedelta(hours=25))

    found = _standing(task["id"])
    assert (found["owner"], found["situation"]) == ("planner", "set_aside")
    await supervisor.pass_once(start + timedelta(hours=26))
    assert _standing(task["id"])["situation"] == "set_aside", "it stays set aside while it still waits"


async def test_a_task_that_failed_in_an_outage_is_retried_after_a_wait_and_one_that_failed_itself_is_not(world):
    supervisor, tasks, events, _, _ = world
    now = datetime.now(UTC)
    outage = "TaskFailed: every candidate failed (3 runs)"
    fresh = tasks.add("failed", status_reason=outage, status_changed_at=(now - timedelta(minutes=1)).isoformat())
    due = tasks.add("failed", status_reason=outage, status_changed_at=(now - timedelta(minutes=10)).isoformat())
    second = tasks.add(
        "failed", status_reason=outage, status_changed_at=(now - timedelta(minutes=10)).isoformat(), drives=1
    )
    old = tasks.add("failed", status_reason=outage, status_changed_at=(now - timedelta(days=3)).isoformat())
    own = tasks.add(
        "failed",
        status_reason="TaskFailed: run 2 finished, but pi changed nothing in o/r",
        status_changed_at=(now - timedelta(minutes=10)).isoformat(),
    )
    events.stored = [
        {"task_id": due["id"], "event_type": "attempt_finished", "payload": {"spent_usd": "1.50"}},
        # It already ran on the complex tier, so no stronger model is left to try it (test_remedies.py).
        {"task_id": own["id"], "event_type": "task_routed", "payload": {"tier": "complex"}},
    ]

    result = await supervisor.pass_once(now)

    assert result.driven == [due["id"]]
    assert tasks.driven == [(due["id"], "retry", "the task failed because of a problem outside it", "1.50")]
    assert _standing(fresh["id"])["situation"] == "retry_waiting"
    assert _standing(second["id"])["situation"] == "retry_waiting", "its second wait is longer"
    assert _standing(old["id"])["situation"] == "failed_long_ago"
    assert _standing(own["id"])["owner"] == "operator" and own["status"] == "failed"


async def test_a_blocked_task_says_which_issue_is_in_its_way(world):
    supervisor, tasks, _, _, _ = world
    goal_id = _goal("active")
    n = uuid.uuid4().int % 10**12
    failed_ref, waiting_ref, lone_ref, moving_ref, behind_moving_ref = (f"github:{REPO}#{n + i}" for i in range(5))
    failed = tasks.add("failed", goal_id=goal_id, external_ref=failed_ref, status_reason="pi changed nothing")
    waiting = tasks.add("blocked", goal_id=goal_id, external_ref=waiting_ref)
    lone = tasks.add("blocked", goal_id=goal_id, external_ref=lone_ref)
    moving = tasks.add("running", goal_id=goal_id, external_ref=moving_ref)
    supervisor.workflows.states = {moving["id"]: "running"}
    behind_moving = tasks.add("blocked", goal_id=goal_id, external_ref=behind_moving_ref)
    with db.connect(autocommit=True) as conn:
        goal_store.save_link(conn, failed_ref, goal_id, REPO, "open", [], failed["id"])
        goal_store.save_link(conn, waiting_ref, goal_id, REPO, "open", [failed_ref], waiting["id"])
        goal_store.save_link(conn, lone_ref, goal_id, REPO, "open", [f"github:{REPO}#{n + 99}"], lone["id"])
        goal_store.save_link(conn, moving_ref, goal_id, REPO, "open", [], moving["id"])
        goal_store.save_link(conn, behind_moving_ref, goal_id, REPO, "open", [moving_ref], behind_moving["id"])
    await supervisor.pass_once()
    assert _standing(waiting["id"])["owner"] == "planner", "the failed task has no standing yet: next pass"

    await supervisor.pass_once()

    stuck = _standing(waiting["id"])
    assert (stuck["owner"], stuck["situation"]) == ("operator", "blocked_on_stuck")
    assert failed_ref.removeprefix("github:") in stuck["reason"]
    unheld = _standing(lone["id"])
    assert unheld["situation"] == "blocked_on_unheld" and str(n + 99) in unheld["reason"]
    assert _standing(behind_moving["id"])["owner"] == "planner", "the issue it waits on is being worked"


async def test_tasks_behind_one_that_is_set_aside_are_set_aside_too_however_long_the_chain(world):
    """Nobody has a set-aside task, so what waits on it would otherwise wait for good, and its goal with it."""
    supervisor, tasks, _, _, _ = world
    goal_id = _auto_merge_goal()
    n = uuid.uuid4().int % 10**12
    refs = [f"github:{REPO}#{n + i}" for i in range(3)]
    made = [tasks.add("failed", goal_id=goal_id, external_ref=refs[0], status_reason="pi changed nothing")]
    made += [tasks.add("blocked", goal_id=goal_id, external_ref=ref) for ref in refs[1:]]
    with db.connect(autocommit=True) as conn:
        for i, (ref, task) in enumerate(zip(refs, made)):
            goal_store.save_link(conn, ref, goal_id, REPO, "open", refs[max(i - 1, 0) : i], task["id"])
    for _ in range(3):
        await supervisor.pass_once()
    for task in made:
        assert _standing(task["id"])["situation"] == "set_aside", task["external_ref"]


async def test_a_retry_after_the_workers_own_restart_is_not_one_of_the_tasks_tries(world):
    supervisor, tasks, _, _, _ = world
    now = datetime.now(UTC)
    restarted = "TaskFailed: run 1 on harness:a/b:c ended for good: run_harness failed (WorkerShutdown): WorkerShutdown: Worker is shutting down"
    ago = (now - timedelta(hours=3)).isoformat()
    used_up = tasks.add("failed", status_reason=restarted, status_changed_at=ago, drives=3, restart_retries=4)
    outage = tasks.add(
        "failed", status_reason="TaskFailed: every candidate failed (3 runs)", status_changed_at=ago, drives=3
    )

    result = await supervisor.pass_once(now)

    assert result.driven == [used_up["id"]] and tasks.uncounted == [used_up["id"]]
    assert used_up["drives"] == 3, "a deploy's restart costs the task none of its tries"
    assert used_up["restart_retries"] == 5
    assert _standing(outage["id"])["situation"] == "failed_retries_used"


async def test_restart_retries_stop_at_five_and_ask_the_operator(world):
    supervisor, tasks, _, _, _ = world
    now = datetime.now(UTC)
    restarted = "TaskFailed: run 1 on harness:a/b:c ended for good: run_harness failed (WorkerShutdown): WorkerShutdown: Worker is shutting down"
    ago = (now - timedelta(hours=3)).isoformat()
    capped = tasks.add("failed", status_reason=restarted, status_changed_at=ago, restart_retries=5)

    result = await supervisor.pass_once(now)

    assert result.driven == [] and capped["restart_retries"] == 5 and capped.get("drives", 0) == 0
    standing = _standing(capped["id"])
    assert standing["situation"] == "failed_restarts_used"


async def test_the_wait_before_a_restart_retry_grows_with_each_one(world):
    supervisor, tasks, _, _, _ = world
    now = datetime.now(UTC)
    restarted = "TaskFailed: run 1 on harness:a/b:c ended for good: run_harness failed (WorkerShutdown): WorkerShutdown: Worker is shutting down"
    since = (now - timedelta(minutes=10)).isoformat()
    first = tasks.add("failed", status_reason=restarted, status_changed_at=since, restart_retries=0)
    third = tasks.add("failed", status_reason=restarted, status_changed_at=since, restart_retries=2)

    result = await supervisor.pass_once(now)

    assert result.driven == [first["id"]]
    assert _standing(third["id"])["situation"] == "retry_waiting"


async def test_with_the_retry_remedy_off_a_failed_task_goes_to_a_person_and_a_restart_is_still_retried(
    world, monkeypatch
):
    """The task policy's `remedies.retry` at 0 turns off the task's own retries. Before, the Task Manager still
    decided to retry, the remedy did nothing, and the task sat failed with nobody asked."""
    from meta_harness.supervisor import loop

    monkeypatch.setattr(loop.routing, "task_policy", lambda: {"remedies": {"retry": 0}})
    supervisor, tasks, _, _, _ = world
    now = datetime.now(UTC)
    since = (now - timedelta(minutes=10)).isoformat()
    outage = tasks.add("failed", status_reason="TaskFailed: every candidate failed (3 runs)", status_changed_at=since)
    restart = "TaskFailed: run 1 on harness:a/b:c ended for good: run_harness failed (WorkerShutdown): WorkerShutdown: Worker is shutting down"
    restarted = tasks.add("failed", status_reason=restart, status_changed_at=since)

    result = await supervisor.pass_once(now)

    asked = _standing(outage["id"])
    assert (asked["owner"], asked["situation"], asked["moves"]) == ("operator", "failed_retry_off", ["retry", "cancel"])
    assert outage["status"] == "failed" and outage.get("drives", 0) == 0
    assert result.driven == [restarted["id"]] and tasks.uncounted == [restarted["id"]], "a deploy's restart asks nobody"


def test_the_moves_and_the_account_are_saved_with_a_tasks_standing_and_served():
    from meta_harness.supervisor import standing
    from meta_harness.supervisor.rules import Facts, decide

    stuck = Facts("review_unresolved", pull="open", goal="active", mergeable="conflict", drives_left=False)
    stuck = dataclasses.replace(stuck, reviews=12, clean_reviews=4, findings_open=2)
    with db.connect(autocommit=True) as conn:
        standing.save(conn, "t-moves", decide(stuck))
        standing.save(conn, "t-working", decide(Facts("running", workflow="running")))
        served = standing.for_tasks(conn, ["t-moves", "t-working"])
        conn.execute("DELETE FROM supervisor.standing WHERE task_id IN ('t-moves', 't-working')")

    assert served["t-moves"]["moves"] == ["resolve_and_merge", "start_over", "cancel"]
    assert served["t-moves"]["saw"].startswith("4 of its 12 reviews passed")
    assert (served["t-working"]["moves"], served["t-working"]["saw"]) == ([], "")


async def test_required_checks_github_never_started_are_waited_out_in_an_outage_then_restarted_then_a_persons(world):
    """PR #903, 2026-12-02: GitHub Actions was down, so only GitGuardian reported on a branch that requires 5
    checks. Muxxy read the checks as passed, GitHub refused the merge, and the owner was asked to approve it."""
    _, tasks, events, workflows, host = world
    down = {"now": True}

    async def actions_down() -> bool:
        return down["now"]

    supervisor = Supervisor(tasks, events, workflows, host, actions_down=actions_down)
    goal_id = _auto_merge_goal()
    with db.connect(autocommit=True) as conn:
        # A goal that asks its owner what Muxxy cannot do itself; one that asks nobody sets the task aside.
        conn.execute("UPDATE planner.goal SET autonomy = 'standard' WHERE id = %s", (goal_id,))
    task = tasks.add("ready", pr_url=f"https://github.com/{REPO}/pull/903", goal_id=goal_id)
    host.pulls = {903: "open"}
    host.raw = {903: {"mergeable": True, "mergeable_state": "blocked", "base": {"ref": "main"}}}
    host.checks = {903: [CheckRun("GitGuardian Security Checks", "completed", PASSED, "")]}
    host.required = {"main": ["console", "control-plane", "e2e", "harness-pi", "image-checks"]}
    start = datetime.now(UTC)

    for minutes in (0, 30, 120):
        await supervisor.pass_once(start + timedelta(minutes=minutes))
        outage = _standing(task["id"])
        assert (outage["owner"], outage["situation"], outage["system"]) == (
            "outside",
            "waits_on_outside",
            "github_actions",
        )
        assert outage["reason"].startswith("GitHub Actions is having an outage") and not outage["ask"]
    assert host.restarted == [] and tasks.driven == []

    down["now"] = False
    await supervisor.pass_once(start + timedelta(minutes=121))
    assert _standing(task["id"])["situation"] == "checks_missing_waiting", "GitHub gets a while to catch up"
    await supervisor.pass_once(start + timedelta(minutes=140))
    assert host.restarted == [903]
    with db.connect(autocommit=True) as conn:
        row = conn.execute(
            "SELECT remedy, finding, did FROM supervisor.remedy WHERE task_id = %s", (task["id"],)
        ).fetchone()
    assert row[0] == "restart_checks" and row[1] == "abc" and "pull request #903" in row[2]

    await supervisor.pass_once(start + timedelta(minutes=141))
    assert _standing(task["id"])["situation"] == "checks_missing_waiting", "another wait after the restart"
    await supervisor.pass_once(start + timedelta(minutes=160))
    assert host.restarted == [903], "once per head commit"
    asked = _standing(task["id"])
    assert (asked["owner"], asked["situation"]) == ("operator", "checks_missing_restarted")
    assert asked["moves"][0] == "restart_checks" and "pull request #903" in asked["ask"]
    assert "console, control-plane, e2e, harness-pi, image-checks" in asked["ask"]
    assert not asked["ask"].startswith("Open") and "approv" not in asked["ask"]


async def test_a_manual_retry_sent_as_the_remedy_runs_leaves_one_retry(world):
    supervisor, tasks, events, _, _ = world
    now = datetime.now(UTC)
    task = tasks.add(
        "failed",
        status_reason="TaskFailed: every candidate failed (3 runs)",
        status_changed_at=(now - timedelta(minutes=10)).isoformat(),
    )
    sent: list[str] = []

    def manual_first(task_id, action, why, spent_usd="0", counted=True, complexity=None, after_restart=None):
        # The operator's retry reaches the Task API between the supervisor's read and its drive.
        sent.append("operator")
        tasks.tasks[task_id].update(status="queued", drives=0, retries=1)
        raise TaskApiError(409, "a queued task has not failed")

    tasks.drive = manual_first

    result = await supervisor.pass_once(now)

    assert sent == ["operator"] and task["status"] == "queued" and task["retries"] == 1
    assert result.driven == [] and result.errors == []
    assert [row for row in events.stored if row.get("event_type") == "remedy_applied"] == []
    assert not [e for e in events.emitted if e[0] == "remedy_applied"], "no second retry is recorded"


async def test_a_held_tasks_run_is_stopped_when_a_person_merged_its_pull_request_and_not_when_muxxy_did(world):
    from meta_harness import budget_request

    supervisor, tasks, events, workflows, host = world
    reason = budget_request.hold_reason("fix run 14", "0.22", budget_request.task_why("0.18", "8"))

    def held(number: int, **fields) -> dict:
        task = tasks.add(
            "running",
            status_reason=reason,
            max_usd="8.00",
            pr_url=f"https://github.com/{REPO}/pull/{number}",
            **fields,
        )
        workflows.states[task["id"]] = "running"
        host.pulls[number] = "merged"
        return task

    theirs, ours = held(61, waiting_on="budget"), held(62, waiting_on="budget")
    # Muxxy's own merge, waiting on the merge commit's checks: its run recorded the merge.
    checking = held(63)
    for task in (ours, checking):
        events.stored.append(
            {
                "task_id": task["id"],
                "event_type": "pull_request_merged",
                "source": "run",
                "payload": {"pr_url": task["pr_url"]},
            }
        )

    result = await supervisor.pass_once()

    assert workflows.stopped == [(theirs["id"], "merged", theirs["pr_url"])], "no raise for a run that is not coming"
    assert theirs["id"] in result.driven and result.errors == []
    by_task = {task_id: (action, limit) for task_id, action, limit in tasks.budgeted}
    assert theirs["id"] not in by_task
    assert by_task[ours["id"]][0] == "raise", "Muxxy's own merge goes on to the merge commit's checks"
    assert _standing(checking["id"])["owner"] == "workflow"
    # The end is recorded as the goal sweep records it.
    ended = [(t, f["task_id"]) for t, _, f in events.emitted if t in ("pull_request_merged", "pull_request_closed")]
    assert ended == [("pull_request_merged", theirs["id"])]


async def test_a_running_task_of_a_paused_goal_whose_pull_request_merged_outside_has_its_run_stopped(world):
    """On 2026-12-10 six pull requests of a goal merged on GitHub. Their tasks stayed running, Merge refused each,
    and each held its paths."""
    supervisor, tasks, events, workflows, host = world
    task = tasks.add("running", goal_id=_goal("paused"), pr_url=f"https://github.com/{REPO}/pull/1331")
    workflows.states[task["id"]] = "running"
    host.pulls[1331] = "merged"

    await supervisor.pass_once()

    assert workflows.stopped == [(task["id"], "merged", task["pr_url"])]
    found = _standing(task["id"])
    assert (found["owner"], found["situation"]) == ("supervisor", "pull_request_ended")
    assert (
        found["said"]["text"]
        == "Pull request #1331 merged outside Muxxy. Muxxy stops the task's run and ends the task."
    )


async def test_a_queued_task_sent_back_to_its_pull_request_is_ended_as_its_pull_request_ended(world):
    from meta_harness.supervisor import pulls

    supervisor, tasks, events, workflows, host = world
    paused = _goal("paused")

    def queued(number: int, state: str, resume: str) -> dict:
        host.pulls[number] = state
        return tasks.add("queued", goal_id=paused, resume=resume, pr_url=f"https://github.com/{REPO}/pull/{number}")

    merged, closed = queued(71, "merged", "merge"), queued(72, "closed", "review")
    # A task started over closes its old pull request itself, and runs fresh.
    restarted = queued(73, "closed", "restart")

    result = await supervisor.pass_once()

    assert sorted(result.ended) == sorted([merged["id"], closed["id"]]) and workflows.stopped == []
    assert (merged["status"], merged["status_reason"]) == ("closed", pulls.MERGED_REASON)
    assert (closed["status"], closed["status_reason"]) == ("canceled", pulls.CLOSED_REASON)
    assert restarted["status"] == "queued"


async def test_a_close_from_before_the_task_was_sent_back_and_a_fresh_merge_end_nothing(world):
    """An operator retried a task whose pull request a person had closed: its run starts fresh, as they asked. And a
    merge a few minutes old may be Muxxy's own, whose event is still on its way."""
    supervisor, tasks, _, workflows, host = world
    now = datetime.now(UTC)
    retried = tasks.add(
        "queued",
        resume="review",
        status_changed_at=(now - timedelta(hours=1)).isoformat(),
        pr_url=f"https://github.com/{REPO}/pull/81",
    )
    host.pulls[81], host.ended[81] = "closed", (now - timedelta(hours=2)).isoformat()
    fresh = tasks.add("running", pr_url=f"https://github.com/{REPO}/pull/82")
    workflows.states[fresh["id"]] = "running"
    host.pulls[82], host.ended[82] = "merged", (now - timedelta(minutes=1)).isoformat()

    result = await supervisor.pass_once(now)

    assert result.ended == [] and workflows.stopped == []
    assert retried["status"] == "queued" and _standing(fresh["id"])["owner"] == "workflow"


async def test_a_task_started_over_ends_as_merged_once_a_person_merges_its_new_pull_request(world):
    """Started over, a task's run closes the old pull request and opens a new one. The Task Manager leaves the task
    alone until its run records the new one, then reads that one as any running task's: a person's merge ends it.
    The task's row comes from the task store, whose update for the new pull request ends the start over."""
    from meta_harness.tasks import store as task_store

    supervisor, tasks, _, workflows, host = world
    old, new = f"https://github.com/{REPO}/pull/91", f"https://github.com/{REPO}/pull/92"
    with db.connect(autocommit=True) as conn:
        made = task_store.NewTask(
            external_ref=f"test:{uuid.uuid4().hex[:8]}",
            repo=REPO,
            task_type="bug",
            priority=0,
            title="Fix the parser",
            description="Fix the parser.",
            acceptance_checks=["the tests pass"],
        )
        task_id = task_store.create(conn, "dave", made)[0]["id"]
        task_store.set_status(conn, task_id, "running", "Muxxy started the task's run")
        task_store.set_status(conn, task_id, "ready", "its review passed", pr_url=old)
        task_store.requeue(conn, task_id, "restart", None, "dave")
        task_store.set_status(conn, task_id, "running", "Muxxy started the task's run", reason_kind="run_started")
        tasks.tasks[task_id] = task_store.get(conn, task_id)
    workflows.states[task_id] = "running"
    # Its run closed the old pull request itself, before it wrote the new change.
    host.pulls[91] = "closed"

    await supervisor.pass_once()

    assert workflows.stopped == [] and _standing(task_id)["owner"] == "workflow"

    with db.connect(autocommit=True) as conn:
        task_store.set_status(conn, task_id, "running", "its pull request is open, waiting for its checks", pr_url=new)
        tasks.tasks[task_id] = task_store.get(conn, task_id)
    host.pulls[92] = "merged"

    result = await supervisor.pass_once()

    assert workflows.stopped == [(task_id, "merged", new)] and task_id in result.driven
    found = _standing(task_id)
    assert (found["owner"], found["situation"]) == ("supervisor", "pull_request_ended")
    assert (
        found["said"]["text"] == "Pull request #92 merged outside Muxxy. Muxxy stops the task's run and ends the task."
    )


async def test_a_running_tasks_pull_request_closed_for_a_restart_of_its_checks_never_stops_its_run(world):
    """The run's wait for its checks closes and reopens the pull request when the base has a workflow change its branch
    lacks (run_service/checks_again.py restart). A pass that reads it in that moment leaves the run alone, and so does
    a pass after pulls.SETTLES that would read the same kept read: the Task Manager reads it again before it acts."""
    from meta_harness.supervisor import pulls

    supervisor, tasks, _, workflows, host = world
    now = datetime.now(UTC)
    task = tasks.add("running", pr_url=f"https://github.com/{REPO}/pull/111", status_changed_at=now.isoformat())
    workflows.states[task["id"]] = "running"
    # Read between the close and the reopen.
    host.pulls[111], host.ended[111] = "closed", now.isoformat()

    await supervisor.pass_once(now + timedelta(seconds=1))

    assert workflows.stopped == [] and _standing(task["id"])["owner"] == "workflow"
    reads = host.reads

    # Reopened a second later. The read kept from the moment would now be older than SETTLES.
    host.pulls[111], host.ended[111] = "open", ""
    result = await supervisor.pass_once(now + pulls.SETTLES + timedelta(seconds=1))

    assert workflows.stopped == [] and task["id"] not in result.driven and task["status"] == "running"
    assert host.reads == reads + 1, "read again before it acted on an end"
    assert _standing(task["id"])["owner"] == "workflow"


async def test_a_pull_request_closed_outside_muxxy_still_stops_the_run_once_the_close_settles(world):
    supervisor, tasks, _, workflows, host = world
    now = datetime.now(UTC)
    task = tasks.add("running", pr_url=f"https://github.com/{REPO}/pull/112", status_changed_at=now.isoformat())
    workflows.states[task["id"]] = "running"
    host.pulls[112], host.ended[112] = "closed", (now + timedelta(seconds=1)).isoformat()

    await supervisor.pass_once(now + timedelta(minutes=6))

    assert workflows.stopped == [(task["id"], "closed", task["pr_url"])]


def _reopened(old: str) -> str:
    """A task whose pull request merged and whose issue was then opened again, from the task store, and its new
    run started. Returns its id."""
    from meta_harness.tasks import store as task_store

    made = task_store.NewTask(
        external_ref=f"test:{uuid.uuid4().hex[:8]}",
        repo=REPO,
        task_type="bug",
        priority=0,
        title="Fix the parser",
        description="Fix the parser.",
        acceptance_checks=["the tests pass"],
    )
    with db.connect(autocommit=True) as conn:
        task_id = task_store.create(conn, "dave", made)[0]["id"]
        task_store.set_status(conn, task_id, "running", "Muxxy started the task's run")
        task_store.set_status(conn, task_id, "ready", "its review passed", pr_url=old, head_sha="old-head")
        task_store.set_status(conn, task_id, "closed", "its pull request merged")
        task_store.reopen(conn, task_id, dataclasses.replace(made, description="It broke again."), "planner")
        task_store.set_status(conn, task_id, "running", "Muxxy started the task's run", reason_kind="run_started")
    return task_id


async def test_a_reopened_task_is_not_ended_by_the_pull_request_that_merged_before_its_issue_opened_again(world):
    """A watched goal's issue opened again after its pull request merged. The task's new run starts fresh, and the
    old pull request's merge is not the new work's end: the Task Manager leaves the run alone. Once the run opens a
    new pull request, a person's merge of that one ends the task."""
    from meta_harness.tasks import store as task_store

    supervisor, tasks, _, workflows, host = world
    old, new = f"https://github.com/{REPO}/pull/101", f"https://github.com/{REPO}/pull/102"
    task_id = _reopened(old)
    with db.connect(autocommit=True) as conn:
        tasks.tasks[task_id] = task_store.get(conn, task_id)
    workflows.states[task_id] = "running"
    # A person merged the old pull request two hours before the issue opened again.
    host.pulls[101], host.ended[101] = "merged", (datetime.now(UTC) - timedelta(hours=2)).isoformat()

    result = await supervisor.pass_once()

    assert workflows.stopped == [] and result.ended == [] and task_id not in result.driven
    assert _standing(task_id)["owner"] == "workflow"

    with db.connect(autocommit=True) as conn:
        task_store.set_status(conn, task_id, "running", "its pull request is open, waiting for its checks", pr_url=new)
        tasks.tasks[task_id] = task_store.get(conn, task_id)
    host.pulls[102] = "merged"

    await supervisor.pass_once()

    assert workflows.stopped == [(task_id, "merged", new)]


async def test_muxxys_merge_of_a_reopened_tasks_old_pull_request_does_not_hide_a_persons_merge_of_its_new_one(world):
    """Muxxy merged the task's first pull request, and its run recorded that merge. A person merged the pull request
    the reopened task's run opened: that merge is not Muxxy's, so the Task Manager stops the run. Muxxy's own merge
    of the new one is still left to its run."""
    from meta_harness.tasks import store as task_store

    supervisor, tasks, events, workflows, host = world
    old = f"https://github.com/{REPO}/pull/111"

    def reopened(number: int) -> dict:
        task_id = _reopened(old)
        with db.connect(autocommit=True) as conn:
            pr_url = f"https://github.com/{REPO}/pull/{number}"
            task_store.set_status(conn, task_id, "running", "its pull request is open", pr_url=pr_url)
            tasks.tasks[task_id] = task_store.get(conn, task_id)
        workflows.states[task_id] = "running"
        host.pulls[number] = "merged"
        events.stored.append(
            {"task_id": task_id, "event_type": "pull_request_merged", "source": "run", "payload": {"pr_url": old}}
        )
        return tasks.tasks[task_id]

    theirs, ours = reopened(112), reopened(113)
    events.stored.append(
        {
            "task_id": ours["id"],
            "event_type": "pull_request_merged",
            "source": "run",
            "payload": {"pr_url": ours["pr_url"]},
        }
    )

    await supervisor.pass_once()

    assert workflows.stopped == [(theirs["id"], "merged", theirs["pr_url"])]
    assert _standing(ours["id"])["owner"] == "workflow"


async def test_a_task_past_its_sizes_turns_is_sent_back_no_more_and_still_merges(world, monkeypatch):
    """On 2026-12-05 a medium task used 282 turns over 13 runs. Each run kept to its own limit of turns, and
    nothing counted the task's."""
    from meta_harness.supervisor import loop

    supervisor, tasks, events, _, host = world
    monkeypatch.setattr(loop, "_size", lambda task: task.get("size"))

    def parked(number: int, turns: list[int | None], **fields) -> dict:
        task = tasks.add(
            "review_unresolved",
            pr_url=f"https://github.com/{REPO}/pull/{number}",
            goal_id=_auto_merge_goal(),
            status_reason="fix round 3 left 2 findings open",
            **fields,
        )
        host.pulls[number], host.raw[number] = "open", {"mergeable": True, "mergeable_state": "clean"}
        for index, used in enumerate(turns):
            run = f"r-{task['id']}-{index}"
            events.stored.append(
                {"task_id": task["id"], "run_id": run, "event_type": "attempt_finished", "payload": {"spent_usd": "1"}}
            )
            if used is not None:
                stored = {
                    "task_id": task["id"],
                    "run_id": run,
                    "event_type": "run_finished",
                    "payload": {"turns": used},
                }
                events.stored.append(stored)
        return task

    within = parked(71, [54, 60], size="medium")
    past = parked(72, [118, 60, None], size="medium")
    unsized = parked(73, [118, 118, 118])

    assert loop.turns_so_far(events, past["id"]) == 118 + 60 + loop.UNREPORTED_TURNS
    # A candidate that failed before it reached a model spent nothing and used no turns.
    never_ran = {"task_id": within["id"], "run_id": "r-none", "event_type": "attempt_finished", "payload": {}}
    events.stored += [never_ran, {**never_ran, "run_id": "r-none-2"}]
    assert loop.turns_so_far(events, within["id"]) == 54 + 60
    await supervisor.pass_once()

    sent_back = {task_id for task_id, *_ in tasks.driven}
    assert within["id"] in sent_back and unsized["id"] in sent_back, "a task with no size has no turn limit"
    assert past["id"] not in sent_back and _standing(past["id"])["owner"] != "supervisor"
