# Created by the meta-harness in run t-0a58c4559386:run-1 on harness:pi-careful/claude:claude-opus-5-5.

"""A watching goal's intake: its new issues are planned while it stays active (docs/technical-design.md, "The intake";
planner/intake.py)."""

import asyncio
import uuid
from datetime import UTC, datetime, timedelta
from decimal import Decimal

import pytest
from fastapi.testclient import TestClient

from meta_harness import db, errors, work
from meta_harness.config import store as config_store
from meta_harness.planner import (
    actions,
    intake,
    needs,
    plan_pass,
    plan_review,
    planning,
    planning_spend,
    plans,
    watch,
)
from meta_harness.planner.service import create_app

from .test_goal_changes_waiting import OFF, python_clock_off
from .test_label_watch import OTHER, Tasks, Tracker, _goal, _link, _owner_can_push_to, _places, _turn
from .test_planner import OPERATOR, REPO, Events, _label, _no_title, _number, migrated, registry  # noqa: F401
from .test_planner import look_ended, looks

pytestmark = pytest.mark.db
CHECKS = "Do it.\n\n## Acceptance checks\n\n- make test"


@pytest.fixture(autouse=True)
def budgets_stop(monkeypatch):
    monkeypatch.setattr(config_store, "budget_policy", lambda fresh=False: "block")


@pytest.fixture(autouse=True)
def yolo_offered(monkeypatch):
    current = config_store.current_document
    monkeypatch.setattr(
        config_store,
        "current_document",
        lambda kind: (
            {**current(kind), "autonomy_modes": ["standard", "full", "yolo"]}
            if kind == "task_policy"
            else current(kind)
        ),
    )


@pytest.fixture
def parts(real_plans):
    return Events(), Tracker(), Tasks()


@pytest.fixture
def client(parts):
    events, tracker, tasks = parts
    app = create_app(
        events, tracker, tasks, operator_keys={"op-key": "dave"}, service_keys={}, sweep_seconds=0, titler=_no_title
    )
    with TestClient(app) as made:
        yield made
    work.Work.from_request(None).begin()


def _made(client, label, autonomy="standard", repos=(REPO,)):
    body = {
        "statement": watch.statement(label),
        "label": label,
        "max_usd": "20",
        "watch": {"repos": list(repos)},
        "repos": list(repos),
        "autonomy": autonomy,
    }
    before = looks()
    made = client.post("/v1/goals", json=body, headers=OPERATOR)
    assert made.status_code == 201, made.text
    # The look a watching goal starts with has ended, so the test's own turn of the watch looks at the goal.
    look_ended(before)
    return made.json()


def _joins(client, tracker, label, repo=REPO, title="Fix it"):
    """An issue labeled now, which the label watch takes in and sweeps the goal for."""
    ref = tracker.add(repo, _number(), body=CHECKS, labels=[label], title=title)
    _turn(client.app)
    return ref


def _planning(tasks, goal):
    return [t for t in tasks.tasks.values() if t.get("goal_id") == goal["id"] and t["task_type"] == "plan"]


def _plan_issues(goal):
    with db.session(autocommit=True) as conn:
        row = conn.execute("SELECT plan_issues FROM planner.goal WHERE id = %s", (goal["id"],)).fetchone()
    return [i["ref"] for i in row[0] or []]


def _ends(events, task, recorded=()):
    """The planning task ends having recorded these (event type, payload)."""
    for event_type, payload in recorded:
        events.emit(event_type, payload, task_id=task["id"])
    task["status"] = "closed"


def _turn_of_plan(client, goal):
    client.portal.call(client.app.state.plan_turn, _goal(goal["id"]))


def _approve(client, goal):
    approved = client.post(f"/v1/goals/{goal['id']}/approve", headers=OPERATOR)
    assert approved.status_code == 200, approved.text


def _sweep(client, goal):
    swept = client.post(f"/v1/goals/{goal['id']}/sweep", headers=OPERATOR)
    assert swept.status_code == 200, swept.text
    return swept.json()


def _work_tasks(tasks, goal):
    return {
        t["external_ref"] for t in tasks.tasks.values() if t.get("goal_id") == goal["id"] and t["task_type"] != "plan"
    }


def _starts_again(monkeypatch):
    """The planner starts again, and reads when it started from the database, as service.create_app does."""
    monkeypatch.setattr(intake, "SINCE", intake.SINCE)  # Put back after the test.
    intake.begin()


@pytest.mark.parametrize("by", [OFF, -OFF], ids=["ahead", "behind"])
def test_an_intake_plans_only_the_issues_that_joined_before_it_opened_whichever_way_pythons_clock_is_off(
    client, parts, monkeypatch, by
):
    events, tracker, tasks = parts
    python_clock_off(monkeypatch, by, intake)
    label = _label()
    goal = _made(client, label)

    first = _joins(client, tracker, label)
    [run] = _planning(tasks, goal)
    assert _plan_issues(goal) == [first], "the issue that joined before the intake opened is planned"

    second = _joins(client, tracker, label)
    opened = _goal(goal["id"])
    with db.session(autocommit=True) as conn:
        assert intake.refs(conn, opened, intake.most()) == [first], f"{second} joined later, so it waits"
    assert not intake.stranded({**opened, "plan_task_id": None}, None), "this planner opened it"


@pytest.mark.parametrize("autonomy", ["standard", "yolo"])
def test_an_issue_that_joins_starts_an_intake_with_no_press_and_the_goal_stays_active(client, parts, autonomy):
    events, tracker, tasks = parts
    label = _label()
    goal = _made(client, label, autonomy)
    assert _planning(tasks, goal) == [], "a watching goal starts with an empty approved plan"

    ref = _joins(client, tracker, label)

    opened = _goal(goal["id"])
    [run] = _planning(tasks, goal)
    assert opened["status"] == "active" and opened["intake_at"] and opened["plan_task_id"] == run["id"]
    assert _plan_issues(goal) == [ref]
    assert _link(ref)["held_reason"] == intake.HELD and _link(ref)["held_kind"] == "after_plan"
    shown = client.get(f"/v1/goals/{goal['id']}", headers=OPERATOR).json()
    assert shown["status"] == "active" and shown["planning"] is True

    _ends(events, run)
    _turn_of_plan(client, goal)

    if autonomy == "standard":
        asked = [n["action"] for n in needs.of_goal(_goal(goal["id"]), [])]
        assert "approve_plan" in asked, asked
        assert "plan_or_run" not in asked, "the intake's plan asks, not each issue it plans"
        _approve(client, goal)
    else:
        assert "plan_step_taken" in events.types(), "Muxxy approved the plan itself"
    after = _goal(goal["id"])
    assert (after["status"], after["intake_at"]) == ("active", None)

    _sweep(client, goal)
    assert ref in _work_tasks(tasks, goal), "after approval the issue becomes a task"
    assert len(_planning(tasks, goal)) == 1, "no second intake for an issue a plan decided on"


def test_a_plan_turn_while_the_intake_reads_its_issues_offers_no_approval_of_the_plan_before(
    client, parts, monkeypatch
):
    events, tracker, tasks = parts
    label = _label()
    goal = _made(client, label)
    app, seen, read = client.app, {}, tracker.read

    async def slow_read(ref):
        """The intake's read of its issues, with the planner's turn and a press of Approve in the middle."""
        opened = _goal(goal["id"])
        if opened["intake_at"] and not seen:
            seen["waits"] = plan_pass.now(opened)
            await app.state.plan_turn(opened)
            seen["asks"] = app.state.plan_shown(_goal(goal["id"]))["asks"]
            seen["needs"] = [n["action"] for n in needs.of_goal(_goal(goal["id"]), [])]
            with pytest.raises(errors.NotNow):
                await app.state.press_plan(goal["id"], "approve_plan", "dave")
        return await read(ref)

    monkeypatch.setattr(tracker, "read", slow_read)
    _joins(client, tracker, label)

    assert seen["waits"] == plan_pass.STARTING
    assert seen["asks"]["buttons"] == [] and seen["asks"]["review_button"] is None, seen["asks"]
    assert not {"approve_plan", "fix_plan", "answer_plan"} & set(seen["needs"]), seen["needs"]
    [run] = _planning(tasks, goal)
    opened = _goal(goal["id"])
    assert opened["intake_at"] and opened["plan_task_id"] == run["id"], "the planner collects the intake's run"
    assert "plan_approval_started" not in events.types()


def test_an_intake_left_starting_by_a_planner_that_stopped_starts_its_run_on_the_next_sweep(client, parts, monkeypatch):
    events, tracker, tasks = parts
    label = _label()
    goal = _made(client, label)
    opened_at = {}

    async def stops(goal, *args):
        """The planner stops after opening the intake, before reading its issues or recording a task."""
        opened_at["at"] = intake._open(goal["id"])

    with monkeypatch.context() as stopped:
        stopped.setattr(intake, "start", stops)
        ref = _joins(client, tracker, label)
    assert _goal(goal["id"])["intake_at"] and _planning(tasks, goal) == []

    _sweep(client, goal)
    assert _planning(tasks, goal) == [], "a start this planner has in flight is left alone"

    _starts_again(monkeypatch)
    _sweep(client, goal)

    [run] = _planning(tasks, goal)
    resumed = _goal(goal["id"])
    assert resumed["plan_task_id"] == run["id"] and _plan_issues(goal) == [ref]
    assert intake.opened_at(resumed) == opened_at["at"], "the intake keeps the time it opened"
    assert resumed["status"] == "active" and _link(ref)["held_reason"] == intake.HELD

    _sweep(client, goal)
    assert _planning(tasks, goal) == [run], "an intake with its run recorded starts no other"


def _stopped(real, record=True, failure=None):
    """planning.start as it is when the planner stops (a deploy cancels its passes) or fails as the start ends:
    after the run started and, with record, after the goal recorded it."""

    async def start(goal, *args, **kwargs):
        task = await real(goal, *args, **{**kwargs, "record": record})
        if failure is not None:
            raise failure
        # The cancel lands at the next wait, as a deploy's does: the run's thread has recorded it by then.
        asyncio.current_task().cancel()
        await asyncio.sleep(0)
        return task

    return start


def _joins_as_planner_stops(client, tracker, label):
    ref = tracker.add(REPO, _number(), body=CHECKS, labels=[label], title="Fix it")
    with pytest.raises(asyncio.CancelledError):
        _turn(client.app)
    return ref


def test_a_planner_that_stops_once_the_intake_recorded_its_run_leaves_the_intake_open_for_the_plan_turn(
    client, parts, monkeypatch
):
    events, tracker, tasks = parts
    label = _label()
    goal = _made(client, label)

    with monkeypatch.context() as stopping:
        stopping.setattr(planning, "start", _stopped(planning.start))
        ref = _joins_as_planner_stops(client, tracker, label)

    [run] = _planning(tasks, goal)
    kept = _goal(goal["id"])
    assert kept["intake_at"] and kept["plan_task_id"] == run["id"], "the intake stays open with its run"
    assert plan_pass.planning(kept) and plan_pass.now(kept) == plan_pass.DRAFT, "the planner collects it"

    _starts_again(monkeypatch)
    _ends(events, run)
    _turn_of_plan(client, goal)

    assert "approve_plan" in [n["action"] for n in needs.of_goal(_goal(goal["id"]), [])]
    _approve(client, goal)
    _sweep(client, goal)
    assert ref in _work_tasks(tasks, goal) and len(_planning(tasks, goal)) == 1


def test_a_planner_that_stops_before_the_intake_recorded_its_run_starts_it_again_and_finds_the_same_task(
    client, parts, monkeypatch
):
    events, tracker, tasks = parts
    label = _label()
    goal = _made(client, label)

    with monkeypatch.context() as stopping:
        stopping.setattr(planning, "start", _stopped(planning.start, record=False))
        ref = _joins_as_planner_stops(client, tracker, label)

    [run] = _planning(tasks, goal)
    left = _goal(goal["id"])
    assert left["intake_at"] and not left["plan_task_id"], "the intake stays open, as a planner killed leaves it"

    _starts_again(monkeypatch)
    _sweep(client, goal)

    assert _planning(tasks, goal) == [run], "the run started again finds the task the stopped start made"
    resumed = _goal(goal["id"])
    assert resumed["plan_task_id"] == run["id"] and _plan_issues(goal) == [ref]
    assert intake.opened_at(resumed) == intake.opened_at(left), "the intake keeps the time it opened"


def test_a_start_that_fails_ends_the_intake_only_when_the_goal_has_not_recorded_its_run(client, parts, monkeypatch):
    events, tracker, tasks = parts
    label = _label()
    goal = _made(client, label)

    with monkeypatch.context() as failing:
        failing.setattr(planning, "start", _stopped(planning.start, record=False, failure=RuntimeError("lost")))
        ref = _joins(client, tracker, label)
    [run] = _planning(tasks, goal)
    ended = _goal(goal["id"])
    assert ended["intake_at"] is None and not ended["plan_task_id"], "a run the goal never recorded ends its intake"

    _sweep(client, goal)
    restarted = _goal(goal["id"])
    assert restarted["intake_at"] and restarted["plan_task_id"] == run["id"], "the next sweep starts one again"

    _ends(events, run)
    _turn_of_plan(client, goal)
    _approve(client, goal)
    _sweep(client, goal)
    assert ref in _work_tasks(tasks, goal)

    later_ref = tracker.add(REPO, _number(), body=CHECKS, labels=[label], title="Fix that")
    with monkeypatch.context() as failing:
        failing.setattr(planning, "start", _stopped(planning.start, failure=RuntimeError("lost")))
        _turn(client.app)
    [later] = [t for t in _planning(tasks, goal) if t["id"] != run["id"]]
    kept = _goal(goal["id"])
    assert kept["intake_at"] and kept["plan_task_id"] == later["id"], "a run the goal recorded keeps its intake"
    assert _plan_issues(goal) == [later_ref]


def test_an_intake_starting_waits_on_its_run_and_a_drafting_intake_says_the_other_tasks_keep_running():
    opened = datetime(2026, 1, 2, tzinfo=UTC)
    goal = {"id": "g-1", "status": "active", "watch": {"repos": []}, "intake_at": opened.isoformat()}
    before = {"version": 1, "created_at": (opened - timedelta(days=1)).isoformat(), "drafts": [], "invalid": []}
    own = {**before, "version": 2, "created_at": (opened + timedelta(minutes=1)).isoformat()}

    assert plan_pass.waits_on(goal, before, plan_review.NONE, False) == plan_pass.STARTING
    assert plan_pass.waits_on(goal, own, plan_review.NONE, False) == plan_pass.DECISION
    assert plan_pass.waits_on({**goal, "plan_task_id": "t-1"}, before, plan_review.NONE, False) == plan_pass.DRAFT

    for autonomy in ("standard", "yolo"):
        note = actions.plan_decision({**goal, "plan_task_id": "t-1", "autonomy": autonomy}, before)["note"]
        assert "New issues wait for this plan." in note and "The goal's other tasks keep running." in note, note
        assert "No task starts" not in note


def test_two_issues_that_join_during_an_open_intake_go_into_one_later_intake(client, parts):
    events, tracker, tasks = parts
    label = _label()
    goal = _made(client, label)
    first = _joins(client, tracker, label)
    [run] = _planning(tasks, goal)

    second, third = _joins(client, tracker, label), _joins(client, tracker, label)
    _sweep(client, goal)

    assert _planning(tasks, goal) == [run], "no intake starts while one is open"
    assert _plan_issues(goal) == [first]
    assert _link(second)["held_reason"] == _link(third)["held_reason"] == intake.HELD

    _ends(events, run)
    _turn_of_plan(client, goal)
    _approve(client, goal)
    _sweep(client, goal)

    later = [t for t in _planning(tasks, goal) if t["id"] != run["id"]]
    assert len(later) == 1 and _goal(goal["id"])["plan_task_id"] == later[0]["id"]
    assert _plan_issues(goal) == [second, third]
    assert first in _work_tasks(tasks, goal) and not {second, third} & _work_tasks(tasks, goal)


def test_an_issue_held_for_its_repo_stays_held_through_a_close_and_a_reopen_and_no_intake_plans_it(
    client, parts, monkeypatch
):
    """Jira's tracker gives every issue of a goal with one repo that repo (jira.repo_for), which the issue never
    named. The watch's hold stays through a sweep, a close and a reopen, and no intake plans the issue there."""
    _, tracker, tasks = parts
    _owner_can_push_to(monkeypatch, REPO)
    _places(monkeypatch, None)
    tracker.goal_repos = (REPO,)
    label = _label()
    goal = _made(client, label)
    ref = tracker.jira(f"WATCH-{_number()}", label, body=CHECKS)
    _turn(client.app)
    assert _link(ref)["held_kind"] == "no_repo" and _planning(tasks, goal) == []

    tracker.issues[ref].state = "closed"
    _sweep(client, goal)
    assert _link(ref)["state"] == "closed"
    tracker.issues[ref].state = "open"
    _turn(client.app)
    _sweep(client, goal)

    link = _link(ref)
    assert (link["state"], link["held_kind"], link["planned_at"]) == ("open", "no_repo", None), link
    assert _planning(tasks, goal) == [] and _work_tasks(tasks, goal) == set()


def test_an_intake_leaves_out_an_issue_held_for_its_repo(client, parts, monkeypatch):
    """An issue held for its repo has the goal's first repo as a stand-in on its link. An intake that another
    issue starts does not plan it there: it waits for its text to name its repo."""
    _, tracker, tasks = parts
    _owner_can_push_to(monkeypatch, REPO, OTHER)
    _places(monkeypatch, None)
    label = _label()
    goal = _made(client, label, repos=(REPO, OTHER))
    held = tracker.jira(f"WATCH-{_number()}", label, body=CHECKS)
    _turn(client.app)
    assert _link(held)["held_kind"] == "no_repo" and _planning(tasks, goal) == []

    other = _joins(client, tracker, label, OTHER)

    [run] = _planning(tasks, goal)
    assert _plan_issues(goal) == [other] and run["repo"] == OTHER
    assert _link(held)["held_kind"] == "no_repo"
    with db.session(autocommit=True) as conn:
        assert intake.refs(conn, _goal(goal["id"]), intake.most()) == [other]


def test_an_intake_run_is_given_only_the_new_issues_and_their_repos(client, parts):
    events, tracker, tasks = parts
    label = _label()
    goal = _made(client, label, repos=(REPO, OTHER))
    old = _joins(client, tracker, label, REPO, title="Old crash")
    [run] = _planning(tasks, goal)
    _ends(events, run)
    _turn_of_plan(client, goal)
    _approve(client, goal)
    _sweep(client, goal)
    assert old in _work_tasks(tasks, goal)

    new = _joins(client, tracker, label, OTHER, title="New crash")

    [later] = [t for t in _planning(tasks, goal) if t["id"] != run["id"]]
    assert _plan_issues(goal) == [new]
    assert (later["repo"], later["reads"]) == (OTHER, []), "the run works in the new issue's repo alone"
    assert "New crash" in later["description"] and "Old crash" not in later["description"]


def test_an_intake_whose_plan_leaves_out_every_issue_can_be_approved_and_plan_again_moves_nothing(client, parts):
    events, tracker, tasks = parts
    label = _label()
    goal = _made(client, label)
    ref = _joins(client, tracker, label)
    [run] = _planning(tasks, goal)

    # Plan again reruns the intake with the person's note, and the goal stays active.
    again = client.post(f"/v1/goals/{goal['id']}/replan", json={"note": "Look again."}, headers=OPERATOR)
    assert again.status_code == 409, "not while its run drafts"
    _ends(events, run)
    _turn_of_plan(client, goal)
    again = client.post(f"/v1/goals/{goal['id']}/replan", json={"note": "Look again."}, headers=OPERATOR)
    assert again.status_code == 202, again.text
    assert again.json()["status"] == "active"
    assert _goal(goal["id"])["status"] == "active" and _goal(goal["id"])["intake_at"]
    [rerun] = [t for t in _planning(tasks, goal) if t["id"] != run["id"]]
    assert "Look again." in rerun["description"] and _plan_issues(goal) == [ref]

    _ends(events, rerun, [("issue_planned", {"ref": ref, "decision": "leave_out", "reason": "Fixed already."})])
    _turn_of_plan(client, goal)
    shown = client.get(f"/v1/goals/{goal['id']}/plan", headers=OPERATOR).json()
    assert shown["plan"]["invalid"] == [], shown["plan"]["invalid"]

    _approve(client, goal)

    after = _goal(goal["id"])
    assert (after["status"], after["intake_at"]) == ("active", None)
    assert _link(ref)["dropped"] is True
    _sweep(client, goal)
    assert len(_planning(tasks, goal)) == 2, "an issue the plan left out starts no other intake"


def test_an_intake_plan_may_leave_out_every_issue_and_no_other_plan_may():
    issues = [{"ref": "github:o/r#1", "repo": "o/r", "title": "t"}]
    items = [{"ref": "github:o/r#1", "decision": "leave_out", "reason": "Done.", "depends_on": [], "replaced_by": []}]

    assert plans.validate([], ["o/r"], items, issues, intake=True) == []
    assert plans.validate([], ["o/r"], items, issues) == [
        "the plan runs nothing: it has no new task and keeps no issue"
    ]


def test_a_watching_goals_unasked_planning_spend_counts_from_its_open_intake():
    opened = datetime.now(UTC) - timedelta(minutes=5)
    goal_id = f"g-{uuid.uuid4().hex[:8]}"
    tasks, events = Tasks(), Events()
    for ref, at, spent in (
        (f"plan:{goal_id}:2:0:continue", opened - timedelta(hours=1), "12.00"),
        (f"plan:{goal_id}:3:0:continue", opened + timedelta(minutes=1), "1.00"),
    ):
        task = tasks.create(external_ref=ref, task_type="plan", goal_id=goal_id)
        task["created_at"] = at.isoformat()
        events.emit("attempt_finished", {"spent_usd": spent}, task_id=task["id"])
    goal = {"id": goal_id, "max_usd": "20", "spent_usd": "13", "intake_at": opened.isoformat()}

    assert planning_spend.unasked(goal_id, tasks, events) == Decimal("13.00")
    assert planning_spend.unasked(goal_id, tasks, events, opened) == Decimal("1.00")
    assert planning_spend.refusal(goal, {}, tasks, events) is None
    assert planning_spend.refusal({**goal, "intake_at": None}, {}, tasks, events).startswith(
        "planning has spent $13.00"
    )
    assert planning_spend.refusal({**goal, "spent_usd": "20"}, {}, tasks, events).startswith("the goal has spent")


def test_no_intake_starts_for_a_goal_that_spent_its_budget_or_has_one_open():
    goal = {"id": "g-1", "watch": {"repos": []}, "status": "active", "max_usd": "20", "spent_usd": "1"}

    before = intake.SINCE - timedelta(minutes=5)
    approved = {"version": 1, "created_at": (before - timedelta(days=1)).isoformat()}

    assert intake.due(goal, approved)
    assert not intake.due({**goal, "spent_usd": "20"}, approved)
    assert not intake.due({**goal, "intake_at": (intake.SINCE + timedelta(minutes=1)).isoformat()}, approved)
    assert not intake.due({**goal, "plan_task_id": "t-1"}, approved)
    assert not intake.due({**goal, "watch": None}, approved), "a goal that does not watch plans again as before"
    assert not intake.due({**goal, "status": "paused"}, approved)

    # An intake opened before this planner started, with no task and no plan of its own, was left starting.
    stranded = {**goal, "intake_at": before.isoformat()}
    assert intake.due(stranded, approved)
    assert not intake.due({**stranded, "plan_task_id": "t-1"}, approved)
    own = {"version": 2, "created_at": (before + timedelta(minutes=1)).isoformat()}
    assert not intake.due(stranded, own), "an intake whose plan waits for approval is not starting"


def test_an_intakes_run_for_the_repos_its_plan_links_to_keeps_them(client, parts, monkeypatch):
    """The intake's issues name only the goal's repo, and the run that reads the added repos (linked_repos.py)
    keeps them all the same."""
    events, tracker, tasks = parts
    label = _label()
    goal = _made(client, label)
    _joins(client, tracker, label)
    [run] = _planning(tasks, goal)
    _owner_can_push_to(monkeypatch, OTHER)

    _ends(events, run, [("plan_summarized", {"summary": "Fix.", "gaps": [], "needs_repos": [OTHER]})])
    _turn_of_plan(client, goal)

    assert _goal(goal["id"])["repos"] == [REPO, OTHER]
    [again] = [t for t in _planning(tasks, goal) if t["id"] != run["id"]]
    assert again["external_ref"].endswith(":repos")
    assert (again["repo"], again["reads"]) == (REPO, [OTHER])
