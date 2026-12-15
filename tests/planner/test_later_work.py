"""A goal is built a few tasks at a time: a plan names the work it leaves for later, and Muxxy plans that
work when the plan's tasks have ended (planner/later_work.py).

The planner's API runs against Postgres with fakes for the tracker, the Task API and the event service. No
model is called: a planning run's tasks and summary are events the test records.
"""

import asyncio
from decimal import Decimal

from meta_harness.config import kinds
from meta_harness.planner import later_work, plan_review, planning, planning_spend, plans

from .test_planner import OPERATOR, migrated, registry  # noqa: F401
from .test_planning import REPO, _feature, _plan, draft, untracked  # noqa: F401


def _summary(text: str, *gaps: str) -> tuple[str, dict]:
    return ("plan_summarized", {"summary": text, "gaps": list(gaps)})


def _goal(client, goal: dict) -> dict:
    return client.get(f"/v1/goals/{goal['id']}", headers=OPERATOR).json()


def _work_tasks(tasks, goal: dict) -> list[dict]:
    return [t for t in tasks.tasks.values() if t.get("goal_id") == goal["id"] and t["task_type"] != "plan"]


def _build(client, tasks, goal: dict) -> None:
    """The goal's plan is approved, and each task it made merges."""
    approved = client.post(f"/v1/goals/{goal['id']}/approve", headers=OPERATOR)
    assert approved.status_code == 200, approved.text
    client.post(f"/v1/goals/{goal['id']}/sweep", headers=OPERATOR)
    for _ in range(6):
        open_tasks = [t for t in _work_tasks(tasks, goal) if t["status"] != "closed"]
        if not open_tasks:
            break
        for task in open_tasks:
            task.update(status="closed", pr_url="https://github.com/davecthomas/meta-harness/pull/9")
        client.post(f"/v1/goals/{goal['id']}/sweep", headers=OPERATOR)


def _turn(client, goal: dict) -> None:
    """The goal's turn in the planner's pass, as its sweep runs it."""
    state = client.app.state
    mine = [g for g in state.planning_goals() if g["id"] == goal["id"]]
    asyncio.run(state.each(mine, state.plan_turn, "turn of its plan"))


def _later_runs(tasks, goal: dict) -> list[dict]:
    return [t for t in tasks.tasks.values() if t.get("goal_id") == goal["id"] and later_work.is_run(t)]


def test_the_lines_a_run_names_as_later_work_come_out_of_its_gaps_each_once():
    later, rest = later_work.lines(
        ["Later: the export API", "Which format does export use?", "later:  the console page ", "Later: the export API"]
    )

    assert later == ["the export API", "the console page"]
    assert rest == ["Which format does export use?"], "a question for the person stays a gap"
    assert later_work.lines(["Later:"]) == ([], []), "a line that names nothing is no later work"


def test_the_lines_before_a_run_stand_unless_it_names_some_or_is_the_run_that_plans_them():
    before = ["the export API"]

    assert later_work.kept(["the console page"], before, finished=False) == ["the console page"]
    # A resize, a review's fix or Plan again that says nothing of later work leaves the goal's as it was.
    assert later_work.kept([], before, finished=False) == before
    # The run whose work is to plan them names none: nothing is left for later.
    assert later_work.kept([], before, finished=True) == []


def test_a_plan_over_the_limit_keeps_its_first_tasks_and_names_the_others_as_later_work():
    drafts = [draft("d"), draft("a"), draft("b", ("a",)), draft("c", ("b",)), draft("e", ("d",))]

    within, left = later_work.cut(drafts, [], 3)

    # The first three in dependency order stay. One that waits on a task that left leaves with it.
    assert [d["draft_id"] for d in within] == ["d", "a", "b"]
    assert left == ["Build c", "Build e"]
    assert all(dep in {"d", "a", "b"} for d in within for dep in d["depends_on"])
    assert later_work.cut(drafts, [], 5) == (drafts, []), "a plan within the limit is left as it is"


def test_a_task_that_replaces_a_split_issue_always_stays_and_is_not_counted():
    drafts = [draft("part1"), draft("part2"), draft("new1"), draft("new2")]
    items = [{"ref": "github:o/r#1", "decision": plans.SPLIT, "replaced_by": ["part1", "part2"]}]

    within, left = later_work.cut(drafts, items, 1)

    assert [d["draft_id"] for d in within] == ["part1", "part2", "new1"] and left == ["Build new2"]


def test_the_most_tasks_a_plan_holds_is_a_setting_checked_at_startup():
    assert later_work.most({}) == later_work.DEFAULT_MOST == 5
    assert later_work.most({"max_new_tasks": 3}) == 3
    assert later_work.check({}) == [] and later_work.check({"max_new_tasks": 8}) == []
    for bad in (0, -1, "5", True, 2.5):
        assert later_work.check({"max_new_tasks": bad}), bad
        assert later_work.most({"max_new_tasks": bad}) == 5
    refused = kinds.check_planning({**planning.settings(), "max_new_tasks": 0})
    assert [r for r in refused if r.startswith("max_new_tasks must be a whole number above 0")]
    assert not kinds.check_planning(planning.settings()), "the shipped configuration passes"


def test_a_goal_that_only_plans_and_a_watching_goal_are_planned_whole():
    assert later_work.applies({"id": "g"})
    assert not later_work.applies({"id": "g", "plan_only": True})
    assert not later_work.applies({"id": "g", "watch": {"label": "bug"}})
    assert later_work.told({"id": "g", "plan_only": True}, {}, None) is None


def test_a_later_runs_task_waits_on_no_task_of_the_plan_before_it():
    drafts = [draft("api", ("store", "github:o/r#7")), draft("page", ("api",))]

    after = later_work.after_ended(drafts, {"store", "schema"})

    assert [d["depends_on"] for d in after] == [["github:o/r#7"], ["api"]]


def test_the_planning_run_is_told_the_limit_and_how_to_name_the_rest(untracked):  # noqa: F811
    client, events, github, tasks, _ = untracked
    goal = _feature(client, tracker="mh")

    first = next(t for t in tasks.tasks.values() if t.get("goal_id") == goal["id"])

    assert "The plan holds at most 5 new tasks" in first["description"]
    assert "which starts 'Later:'" in first["description"]
    assert "The plan so far leaves this work for later" not in first["description"]
    whole = _feature(client, tracker="mh", plan_only=True)
    only = next(t for t in tasks.tasks.values() if t.get("goal_id") == whole["id"])
    # The limit's own sentence, not any "new tasks": another block of the prompt may say those words, such as the one
    # that lists the repo's stuck tasks, which reads what an earlier test in this database left held.
    assert "The plan holds at most" not in only["description"], "a goal that only plans is asked for every task"


def test_a_plans_later_work_is_kept_apart_from_its_gaps_and_a_revision_that_says_nothing_keeps_it(
    untracked,  # noqa: F811
):
    client, events, github, tasks, _ = untracked
    goal = _feature(client, tracker="mh")

    shown = _plan(
        client,
        events,
        tasks,
        goal,
        [
            ("issue_drafted", draft("store")),
            _summary("The store first.", "Later: The export API", "Which format does export use?", "Later: The page"),
        ],
    )

    plan = shown["plan"]
    assert plan["later"] == ["The export API", "The page"] and plan["invalid"] == []
    assert plan["gaps"] == ["Which format does export use?"]
    # The reviewer reads the later work, so a requirement it covers is no missing step.
    asked = plan_review.prompt(_goal(client, goal), plan, None, [])
    assert "leaves this work for a later plan" in asked and "- The export API" in asked

    # Plan again revises the plan nobody approved: its run is told the later work, and one that names none keeps it.
    again = client.post(f"/v1/goals/{goal['id']}/replan", json={"note": "Name the store's table."}, headers=OPERATOR)
    assert again.status_code == 202, again.text
    run = tasks.tasks[again.json()["planning_task_id"]]
    assert "The plan so far leaves this work for later:\n- The export API\n- The page" in run["description"]
    revised = _plan(client, events, tasks, goal, [("issue_drafted", draft("store", title="Build the store table"))])
    assert revised["plan"]["later"] == ["The export API", "The page"]
    # An edit keeps it too.
    edited = client.put(
        f"/v1/goals/{goal['id']}/plan", json={"drafts": [draft("store", title="Store")]}, headers=OPERATOR
    )
    assert edited.status_code == 200, edited.text
    assert edited.json()["plan"]["later"] == ["The export API", "The page"]


def test_a_run_that_writes_more_tasks_than_a_plan_holds_has_the_rest_named_as_later_work(untracked):  # noqa: F811
    client, events, github, tasks, _ = untracked
    goal = _feature(client, tracker="mh")
    names = ["a", "b", "c", "d", "e", "f", "g"]

    shown = _plan(
        client,
        events,
        tasks,
        goal,
        [*(("issue_drafted", draft(name)) for name in names), _summary("All of it.", "Later: The docs")],
    )

    plan = shown["plan"]
    assert [d["draft_id"] for d in plan["drafts"]] == names[:5] and plan["invalid"] == []
    assert plan["later"] == ["The docs", "Build f", "Build g"]


def test_a_goal_whose_plan_names_later_work_is_planned_again_when_its_tasks_end_and_met_when_none_is_left(
    untracked,  # noqa: F811
):
    client, events, github, tasks, _ = untracked
    goal = _feature(client, tracker="mh")
    _plan(
        client,
        events,
        tasks,
        goal,
        [("issue_drafted", draft("store")), _summary("The store.", "Later: The export API")],
    )

    _build(client, tasks, goal)

    # Its tasks have ended, and it is not met: the later work is planned, by a run Muxxy starts itself.
    assert _goal(client, goal)["status"] == "planning"
    [run] = _later_runs(tasks, goal)
    assert run["external_ref"] == later_work.ref(goal["id"], 1) and planning_spend.is_unasked(run)
    assert "This goal's planned tasks have ended. Plan its later work now" in run["description"]
    assert "leaves this work for later:\n- The export API" in run["description"]
    assert "- Build store [done]" in run["description"], "the run is told what the goal built"
    assert "You are revising a plan" not in run["description"], "the built plan's tasks are not the run's to revise"

    # The run writes the next task, waiting on one that ended, and names nothing more for later.
    second = _plan(
        client, events, tasks, goal, [("issue_drafted", draft("api", ("store",))), _summary("The export API.")]
    )
    assert second["plan"]["later"] == [] and second["plan"]["invalid"] == []
    assert second["plan"]["drafts"][0]["depends_on"] == [], "it waits on no task of the plan before it"
    assert second["changes"] is None, "the built plan's tasks are not shown as removed by this one"

    _build(client, tasks, goal)

    after = _goal(client, goal)
    assert after["status"] == "met" and len(_later_runs(tasks, goal)) == 1
    assert {i["state"] for i in after["issues"]} == {"closed"} and len(after["issues"]) == 2


def test_a_later_run_that_finds_nothing_left_writes_no_task_and_the_goal_is_met_with_nobody_asked(
    untracked,  # noqa: F811
):
    client, events, github, tasks, _ = untracked
    goal = _feature(client, tracker="mh")
    _plan(client, events, tasks, goal, [("issue_drafted", draft("store")), _summary("The store.", "Later: The docs")])
    _build(client, tasks, goal)
    assert _goal(client, goal)["status"] == "planning"

    # The run reads the repo, finds the docs written, and still names a line it wrote no task for.
    shown = _plan(
        client, events, tasks, goal, [_summary("Nothing is left to build.", "Later: A page nobody asked for")]
    )

    plan = shown["plan"]
    assert plan["drafts"] == [] and plan["invalid"] == [] and plan["later"] == []
    assert plan["gaps"] == ["Not planned: A page nobody asked for"], "what it named is said, and no run plans it"
    # Nobody is asked to approve a plan with no task: the planner sends the goal back to work, and its sweep ends it.
    _turn(client, goal)
    client.post(f"/v1/goals/{goal['id']}/sweep", headers=OPERATOR)
    assert _goal(client, goal)["status"] == "met"
    assert len(_later_runs(tasks, goal)) == 1, "the chain ends: no second run is started"


def test_a_later_run_that_records_nothing_leaves_a_plan_that_cannot_be_approved_and_keeps_the_later_work(
    untracked,  # noqa: F811
):
    client, events, github, tasks, _ = untracked
    goal = _feature(client, tracker="mh")
    _plan(client, events, tasks, goal, [("issue_drafted", draft("store")), _summary("The store.", "Later: The docs")])
    _build(client, tasks, goal)

    shown = _plan(client, events, tasks, goal, [])

    plan = shown["plan"]
    assert plan["invalid"], "a run that said nothing did not find the goal built"
    assert plan["later"] == ["The docs"] and _goal(client, goal)["status"] == "planning"


def test_a_later_run_starts_the_unasked_count_again_for_a_goal_with_a_budget(untracked):  # noqa: F811
    client, events, github, tasks, _ = untracked
    goal = _feature(client, tracker="mh", max_usd="100.00")
    first = next(t for t in tasks.tasks.values() if t.get("goal_id") == goal["id"])
    _plan(client, events, tasks, goal, [("issue_drafted", draft("store")), _summary("The store.", "Later: The docs")])
    # The planner's own runs spent all they may on the first plan.
    resize = tasks.create(external_ref=f"plan:{goal['id']}:1:resize1", task_type="plan", goal_id=goal["id"])
    resize["status"] = "closed"
    events.emit("attempt_finished", {"spent_usd": "12.00"}, task_id=resize["id"])
    fresh = _goal(client, goal)
    assert first["id"] != resize["id"]
    assert planning_spend.refusal(fresh, {}, tasks, events).startswith("planning has spent $12.00 of the $12.00")

    # A run that plans later work starts all the same: the goal's budget bounds it.
    assert planning_spend.refusal(fresh, {}, tasks, events, later=True) is None
    spent = {**fresh, "spent_usd": "100.00"}
    assert planning_spend.refusal(spent, {}, tasks, events, later=True).startswith("the goal has spent its $100.00")
    # A goal with no budget has no such bound, so its count runs on.
    assert planning_spend.refusal({**fresh, "max_usd": None}, {}, tasks, events, later=True) is not None

    _build(client, tasks, goal)
    [run] = _later_runs(tasks, goal)
    # What the later run and the runs after it spend is counted from that run.
    events.emit("attempt_finished", {"spent_usd": "3.00"}, task_id=run["id"])
    assert planning_spend.unasked(goal["id"], tasks, events, from_later=True) == Decimal("3.00")
    assert planning_spend.unasked(goal["id"], tasks, events) == Decimal("15.00")
