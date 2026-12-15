"""What needs the operator is decided in one place, and every page reads that one answer.

These checks read the console's source and need no database, so a console-only pull request runs them in the
console's own check (the console_source mark). The needs the planner serves, which do need one, are tested in
test_needs_served.py.
"""

import re
from pathlib import Path

import pytest

from meta_harness.events.types import CHANGES
from meta_harness.planner import actions, needs
from meta_harness.supervisor import moves, rules
from meta_harness.supervisor.goals import goal_standing
from meta_harness.supervisor.remedies import raise_limit

pytestmark = pytest.mark.console_source

ROOT = Path(__file__).resolve().parents[2]
PR = "https://github.com/o/r/pull/7"


def test_a_tasks_place_in_the_list_is_the_task_managers_word_not_its_status():
    failed = {"id": "t-1", "status": "failed", "pr_url": None}
    mine = {"owner": "operator", "situation": "failed", "reason": "it failed twice", "since": "2026-11-23T10:00:00Z"}
    its = {"owner": "supervisor", "situation": "retrying", "reason": "it retries", "since": "2026-11-23T10:00:00Z"}

    assert actions.waits_on_operator(failed), "not looked at yet: judged by its status"
    assert actions.waits_on_operator({**failed, "standing": mine})
    assert not actions.waits_on_operator({**failed, "standing": its}), "the Task Manager is about to retry it"
    assert not actions.waits_on_operator({**failed, "standing": {**mine, "situation": "goal_not_active"}})
    assert actions.waits_on_operator({"id": "t-2", "status": "running", "standing": mine}), "stuck, and the operator's"
    assert not actions.waits_on_operator({"id": "t-3", "status": "ready", "pr_url": PR}, auto_merge=True)


def _claimed(late: bool) -> list[dict]:
    """A held task whose limit the Task Manager claims to raise and a failed task it claims to retry, as the Task API
    serves them: during the claim, or once it is 2 minutes late with the step untaken (moves.claim_passed). Each
    record still names the Task Manager, checked after the task last changed."""
    record = {"owner": "supervisor", "ask": None, "moves": [], "since": "2026-11-23T10:00:00Z"}
    record |= {"checked_at": "2026-11-23T10:05:00Z"}
    manager = {"raising": False, "says": raise_limit.NOT_RAISED} if late else {"raising": True, "says": "raising"}
    held = {"id": "t-1", "title": "Export", "status": "running", "waiting_on": "budget", "external_ref": "mh:i-1"}
    held |= {"budget_request": {"for": "task", "add_usd": "2.5", "manager": manager}}
    failed = {"id": "t-2", "title": "Import", "status": "failed", "external_ref": "mh:i-2", "pr_url": None}
    failed |= {"status_reason": "TaskFailed: every candidate failed (3 runs)"}
    failed |= {"status_changed_at": "2026-11-23T09:00:00Z"}
    failed |= {"retry": {"coming": not late, "says": "", "until": None, "reason": rules.NOT_RETRIED if late else ""}}
    return [
        {**held, "standing": moves.served({**record, "situation": "budget_hold_raise", "reason": "raise"}, held)},
        {**failed, "standing": moves.served({**record, "situation": "retry_due", "reason": "retry"}, failed)},
    ]


def test_a_task_whose_raise_or_retry_ran_out_needs_the_operator_in_a_goal_and_with_none():
    """The task's page says it is up to the person now. Needs you says so too, from the same served owner, whether
    the task is in a goal or in none; while the Task Manager still claims the step, it asks nobody."""
    goal = {"id": "g-1", "status": "active", "label": "mh:g-1", "autonomy": "standard"}
    for late in (False, True):
        tasks = _claimed(late)
        links = [{"ref": t["external_ref"], "task_id": t["id"], "state": "open", "title": t["title"]} for t in tasks]
        in_goal = [(n["action"], n["task_id"]) for n in actions.for_goal(goal, links, tasks)]
        alone = [(n["action"], n["task_id"]) for task in tasks for n in actions.for_task(task)]
        expected = [("open_task", "t-1"), ("retry", "t-2")] if late else []
        assert in_goal == alone == expected, f"late: {late}"
        assert goal_standing("active", tasks)["state"] == ("needs_you" if late else "moving")


def test_each_need_says_what_it_asks_and_a_task_of_no_goal_is_listed_too():
    budget = {"id": "t-1", "title": "Export", "status": "running", "waiting_on": "budget", "external_ref": "mh:i-1"}
    asked = {**budget, "budget_request": {"for": "task", "add_usd": "2.5"}}
    review = {"id": "t-2", "title": "Import", "status": "running", "waiting_on": "review", "external_ref": "mh:i-2"}

    [limit] = actions.for_task(budget)
    assert (limit["action"], limit["asks"], limit["title"], limit["goal_id"]) == (
        "open_task",
        "Raise the spend limit",
        "Export",
        "",
    )
    assert actions.for_task(asked)[0]["asks"] == "Grant $2.50 more"
    assert actions.for_task(review)[0]["asks"] == "Decide on the review"
    assert actions.for_task({"id": "t-3", "title": "Done", "status": "closed", "waiting_on": "review"}) == []
    over = {"id": "g-1", "status": "active", "budget_state": "over", "max_usd": "40.00"}
    [past] = actions.for_goal(over, [], [])
    assert (past["action"], past["asks"]) == ("raise_budget", "Over budget")
    assert past["what"] == "The goal is past its budget of $40.00 and keeps running."
    assert set(actions.ASKS) >= {*actions.ACTIONS, *actions.STATE_ACTIONS} - {"open_task"} | {"open_task"}


def test_a_budget_hold_need_names_only_the_one_budget_that_lifts_it():
    held = {"id": "t-1", "title": "Export", "status": "running", "waiting_on": "budget", "external_ref": "mh:i-1"}
    [task_hold] = actions.for_task({**held, "budget_request": {"for": "task", "add_usd": "2.5"}})
    [goal_hold] = actions.for_task({**held, "budget_request": {"for": "goal", "goal_id": "g-1"}})
    assert (task_hold["asks"], task_hold["what"]) == ("Grant $2.50 more", "Export reached its spend limit.")
    assert (goal_hold["asks"], goal_hold["what"]) == (
        "Raise the goal's budget",
        "Export is paused: its goal has too little budget left.",
    )


def test_a_goal_being_planned_is_held_until_its_plan_waits_on_the_operator():
    assert goal_standing("planning", [])["state"] == "held"
    waiting = goal_standing("planning", [], plan_waits=True)
    assert (waiting["state"], waiting["ask"]) == (
        "needs_you",
        "Read the plan on its page, then approve it or ask for a new one.",
    )
    assert goal_standing("active", [], plan_waits=True)["state"] != "needs_you", "only a goal being planned"


def test_a_plan_saved_after_its_goal_was_read_is_asked_about(monkeypatch):
    """The list reads the goal, then its plan. The plan's save clears the goal's planning task in the same commit,
    and it landed between the two reads: the plan waited for approval, and the list left it out as a version the
    planner was still writing."""
    from contextlib import nullcontext

    from meta_harness import db
    from meta_harness.planner import base_fix, check_limits, plan_review, suggestions

    saved = {"version": 2, "task_id": "t-2", "invalid": [], "gaps": [], "drafts": [{"name": "store"}]}
    monkeypatch.setattr(db, "session", lambda *_, **__: nullcontext(None))
    monkeypatch.setattr(needs.store, "links", lambda conn, goal_id: [])
    monkeypatch.setattr(needs.plans, "latest", lambda conn, goal_id: saved)
    monkeypatch.setattr(suggestions, "current", lambda goal_id: None)
    monkeypatch.setattr(plan_review, "marked", lambda goal_id, plan, goal: plan)
    monkeypatch.setattr(base_fix, "needs_asking", lambda goal: [])
    monkeypatch.setattr(check_limits, "for_goal", lambda goal: [])
    read_before = {"id": "g-1", "status": "planning", "autonomy": "standard", "repos": ["o/r"], "plan_task_id": "t-2"}
    read_before |= {"budget_state": None, "label": "mh:g-1"}

    assert [need["action"] for need in needs.of_goal(read_before, [])] == ["approve_plan"]
    # The planner is writing the version after it: the saved one is being replaced, and asks nothing.
    assert needs.of_goal({**read_before, "plan_task_id": "t-3"}, []) == []


def test_every_action_the_planner_serves_is_one_the_console_knows():
    """A watching goal's budget need once fell to the console's default button, Show the goal's issues, under the
    label Raise the budget or stop watching: the console's list of actions lacked it."""
    page = (ROOT / "console" / "src" / "features" / "goals" / "needActions.tsx").read_text()
    named = set(re.findall(r'"(\w+)"', page.split("export type NeedAction =", 1)[1].split(";", 1)[0]))
    missing = sorted(set(actions.ASKS) - named)
    assert not missing, f"the planner serves {missing}, which NeedAction in needActions.tsx does not name"


# A decision made in the browser from a record's raw fields: a status compared, a wait compared, a standing's
# owner or state compared, a status looked up in a list. Each is how a page came to say something the services
# never said: "N issues need you" beside a list that asked for nothing, Retry on a task GitHub's outage held.
RAW_FIELD_RULES = re.compile(
    r"\.(?:status|task_status|goalStatus)\s*[!=]==|\bstatus\s*[!=]==\s*\""
    r"|waiting_on\s*[!=]==|budget_state\s*[!=]==|standing\??\.(?:owner|state)\s*[!=]=="
    r"|\.includes\((?:\w+\??\.)?(?:status|task_status)(?:\s*\?\?\s*\"\")?\)"
    r"|\.has\((?:\w+\??\.)?(?:status|task_status)(?:\s*\?\?\s*\"\")?\)"
    r"|switch\s*\(\s*(?:\w+\.)?status\b"
)

# Why a file that matches is let be. Two reasons only: the decisions themselves are all served (VL-14909).
OTHER = "another thing's status: "  # not a task's or a goal's: an HTTP answer's, a check's, a run's, a user's
DISPLAY = "display only: "  # which words, icon, color or panel a served state draws; it asks nothing of anyone

# Every console file with such a rule, by its path under console/src. A file not here that gains one fails
# test_every_place_that_says_what_needs_the_operator_reads_the_one_list; so does an entry whose file no longer
# has one. There is no third reason: serve the decision (planner/needs.py, the supervisor's standing and moves, a
# goal's moves, the plan's decision, an issue's column) and draw it.
RAW_FIELD_RULES_ALLOWED = {
    "App.tsx": OTHER + "an HTTP answer's (401, 403), for the sign-in screen and the refusal",
    "api.ts": DISPLAY + "goalStatus names a paused goal that never started not_started, for its badge",
    "client.ts": OTHER + "an HTTP answer's, for which requests are tried again",
    "components/NavTree.tsx": DISPLAY + "a finished task's row is dimmed and a canceled one struck through",
    "components/NoSuchRecord.tsx": OTHER + "an HTTP 404",
    "components/Outside.tsx": DISPLAY
    + "the one helper every page asks what an outside system holds; it reads the served standing.owner and no status",
    "components/StatusIcon.tsx": DISPLAY + "which status's icon turns",
    "features/admin/CostUser.tsx": OTHER + "a user's account: the Costs page's picker lists removed users last",
    "features/admin/UserStatsPage.tsx": OTHER + "a user's account",
    "features/admin/UsersPage.tsx": OTHER + "a user's account",
    "features/goals/GoalFailures.tsx": DISPLAY
    + "an ended goal's count of what it left unfinished, which asks nothing; what needs the operator is read from the list",
    "features/goals/GoalHistory.tsx": DISPLAY
    + "folds ended goals and finished tasks, and lists moving tasks before waiting ones; which need you is read from the list",
    "features/goals/GoalStanding.tsx": DISPLAY + "draws the served goal.standing.state; reads no status",
    "features/goals/api.ts": DISPLAY
    + "which list shows a served goal: the status filter its query sends, so the store moves a row as the service lists it",
    "features/goals/RunningTimer.tsx": DISPLAY + "the timer's label by whether the goal ended or paused",
    "features/goals/noTasks.tsx": DISPLAY
    + "the words for a goal with no tasks, by whether it has started; it asks nothing of anyone",
    "features/goals/tabs/SettingsTab.tsx": DISPLAY + "Met or Ended beside the date the goal closed",
    "features/goals/tabs/WorkTab.tsx": DISPLAY
    + "the view a goal opens on and a running row's edge; Remove shows while the goal is open",
    "features/goals/tabs/index.ts": DISPLAY + "the tab a goal opens on",
    "features/performance/GoalCosts.tsx": DISPLAY + "met goals' costs are summed apart",
    "features/tasks/Checks.tsx": OTHER + "a code host check's (queued, completed)",
    "features/tasks/Plan.tsx": OTHER + "a step of the agent's own plan",
    "features/tasks/SpendReport.tsx": OTHER + "how a run ended",
    "features/tasks/api.ts": DISPLAY
    + "which list shows a served task: the status filter its query sends, so the store moves a row as the service lists it",
    "features/tasks/TaskFailure.tsx": DISPLAY
    + "red for a failed task and orange for an unresolved one, and how a run ended; drawn only for a task nothing holds",
    "features/tasks/TaskManagerPanel.tsx": DISPLAY
    + "the Task Manager's opening words by the served standing.owner; the buttons are the served moves",
    "features/tasks/TaskPage.tsx": DISPLAY
    + "which panels a task shows by its status: the spend line, the steering box and the plan while it runs. Cancel and "
    "every other button are the served moves",
    "features/tasks/Timeline.tsx": OTHER + "how a run ended",
    "features/tasks/WaitLine.tsx": DISPLAY + "the line under a queued or blocked task",
    "features/tasks/WaitingToStart.tsx": DISPLAY
    + "the panel for a queued or blocked task; whose move its hold is, and the move, are served (task.held)",
    "features/tasks/path.ts": DISPLAY + "a blocked task's step, and the agent's own plan steps",
    "features/tasks/reviewing.tsx": DISPLAY
    + "the banner that an agent is reviewing a running task, which asks nothing",
    "terminal.ts": OTHER + "how a run ended, and a step of the agent's plan",
}


def test_every_place_that_says_what_needs_the_operator_reads_the_one_list():
    """A new page or control that works it out for itself is how they came to disagree."""
    planner = ROOT / "src" / "meta_harness" / "planner"
    service, overview = (planner / "service.py").read_text(), (planner / "overview.py").read_text()
    # The goal's badge, the goal's panel, the report's facts and buttons, and the answers' buttons.
    assert "needs.plan_waits(needs.of_goal(" in service and "needs.by_id" in service
    assert overview.count("all_needs.") >= 2 and "all_needs.of_goal(goal, tasks, MAX_NEEDS)" in overview
    # needs.py decides through actions.py alone.
    assert "actions.for_goal(" in (planner / "needs.py").read_text()

    console = ROOT / "console" / "src"
    shared = (console / "features" / "overview" / "needsYou.ts").read_text()
    # The read is described in the overview feature's api.ts, and needsYou.ts shows it to every page.
    assert "useData(api.needs())" in shared
    # The console's copy decides nothing: no rule on a task's or a goal's status, standing or wait.
    rules = re.findall(r"\b(?:status|waiting_on|budget_state)\s*===|standing\??\.(?:owner|state)", shared)
    assert rules == [], f"needsYou.ts works something out for itself: {rules}"
    # Each page that lists or counts what needs the operator takes it from that copy.
    for page in ("features/overview/Overview.tsx", "components/Inbox.tsx", "features/overview/WorkReport.tsx"):
        assert "needsYou" in (console / page).read_text(), page
    readers = [p for p in console.rglob("*.ts*") if ".test." not in p.name and '"/v1/needs"' in p.read_text()]
    assert [p.relative_to(console).as_posix() for p in readers] == ["features/overview/api.ts"], (
        "one copy of the list, read in one place"
    )
    # The Board and the Graph put an issue in Needs attention only when the list asks about it: a failed check,
    # a failed task or a wait on an issue's own fields once put it there while Muxxy was fixing it (2026-12-01).
    goals = console / "features" / "goals"
    board = (goals / "GoalBoard.tsx").read_text()
    # The planner serves each issue's column (planner/board.py), and only a need puts one in Needs attention.
    assert (
        'return issue.column ?? "queued";' in board
        and '"attention"' not in re.sub(r"//.*", "", board).split("function column")[-1].split("\n}")[0]
    )
    assert "if asked and not held:" in (planner / "board.py").read_text()
    for name in ("GoalBoard.tsx", "splits.ts"):
        assert (
            'checks?.state === "failed"' not in re.sub(r"//.*", "", (goals / name).read_text()).split("standing(")[0]
        ), name
    assert "decided in one place" in (ROOT / "AGENTS.md").read_text()
    # A need's buttons come from the action it carries: no component switches on a task's status.
    actions_page = re.sub(r"//.*", "", (goals / "needActions.tsx").read_text())
    assert not re.search(r"switch\s*\(\s*\w+\.status\b|\.status\s*===", actions_page), (
        "needActions.tsx reads a task's status"
    )
    # No page decides from a record's raw fields what needs a person, what failed or which button to offer. Every
    # console file is read, so a new page cannot be forgotten: one with such a rule is named here with its reason.
    found = {}
    for path in sorted(console.rglob("*.ts*")):
        if ".test." in path.name:
            continue
        rules = RAW_FIELD_RULES.findall(re.sub(r"//.*", "", path.read_text()))
        if rules:
            found[path.relative_to(console).as_posix()] = sorted(set(rules))
    new = {name: rules for name, rules in found.items() if name not in RAW_FIELD_RULES_ALLOWED}
    assert not new, (
        f"these console files decide from a record's raw fields: {new}. Read the served decision instead (the needs "
        "list through needsYou.ts, a task's standing and moves, a goal's standing, heldBy in components/Outside.tsx)"
    )
    gone = sorted(set(RAW_FIELD_RULES_ALLOWED) - set(found))
    assert not gone, f"these files no longer decide from raw fields: take them off RAW_FIELD_RULES_ALLOWED: {gone}"
    for name, why in RAW_FIELD_RULES_ALLOWED.items():
        assert why.startswith((OTHER, DISPLAY)) and len(why.split(": ", 1)[1]) > 10, f"{name} needs its reason"
    # What an outside system holds is asked of one helper, which reads the served fields.
    outside = (console / "components" / "Outside.tsx").read_text()
    assert "export function heldBy(" in outside and "status_reason" not in outside
    askers = [
        p.relative_to(console).as_posix()
        for p in console.rglob("*.ts*")
        if ".test." not in p.name
        and re.search(r"owner\s*[!=]==\s*\"outside\"|standing\??\.outside\b|\brepo\??\.held_by\b", p.read_text())
    ]
    assert askers == ["components/Outside.tsx"], f"only heldBy reads what an outside system holds: {askers}"


# Each thing the list is built from (needs.gather_both, actions.for_goal, actions.for_health), and the events that
# record a change to it. Every open tab once read the list every 30 seconds, since nobody had checked this.
INPUTS = {
    "a goal's status, plan approval, autonomy, budget and repos": (
        "goal_created",
        "goal_changed",
        "goal_met",
        "goal_budget_reached",
        "plan_approved",
    ),
    "a goal's title, which each of its needs names": ("goal_titled",),
    "whose GitHub connection a goal acts as, which decides a missing permission's need": ("goal_acts_as_changed",),
    "whether a goal watches, which decides Stop watching beside a raise": ("goal_watch_set",),
    "a goal's issues": (
        "issue_added",
        "issue_closed",
        "issue_dropped",
        "issue_joined",
        "issue_not_ready",
        "issue_refused",
        "issue_released",
        "issue_set_aside",
        "issue_sized",
        "issue_split",
        "issue_split_undone",
        "issue_statuses_chosen",
    ),
    "a goal's plan, its review and the planner's fix": (
        "plan_saved",
        "plan_updated",
        "plan_requested",
        "plan_review_started",
        "plan_review_finished",
        "plan_findings_settled",
        "plan_fix_accepted",
        "plan_fix_dismissed",
        "plan_fixes_assessed",
        "plan_gap_dismissed",
        "plan_approval_started",
        "plan_approval_stopped",
    ),
    "a task's status, standing and holds": (
        "task_status_changed",
        "task_standing",
        "task_held",
        "task_retried",
        "task_restarted",
        "task_recovered",
        "task_driven",
        "budget_hold",
        "budget_decision",
        "review_hold",
        "review_proceeded",
        "remedy_applied",
        "run_service_lost",
        "workflow_change_held",
        "workflow_change_approved",
        "operator_review_claimed",
        "operator_review_released",
        "operator_review_submitted",
        "pull_request_merged",
    ),
    "a task's short name, which its need names": ("task_names_written",),
    "a failing base a goal's operator is asked about": ("base_fix_started", "needs_changed"),
    # A task that waits on it changes with its status and standing, above.
    "a repo's time limit that is too low, and the task that raises it": ("check_limit_raise_started", "needs_changed"),
    "the person's GitHub connection, model keys and settings": (
        "github_connected",
        "github_disconnected",
        "user_key_set",
        "user_key_removed",
        "user_settings_changed",
    ),
    "which outside systems are down, which holds work apart as waiting": ("outside_observed",),
    "the settings each service fell back from": ("settings_checked",),
    "System health's problems, and what informs a sysadmin": (
        "service_problem",
        "health_problem_changed",
        "health_issue_filed",
        "health_goal_started",
    ),
    "System health's settings and the task policy's slots and budget": ("config_changed",),
    # The watch tells these (needs.watch).
    "a goal that stood still long enough to be stuck, a split Muxxy promised that is late": ("needs_changed",),
}


def _needs_read_kinds() -> set[str]:
    """The kinds of change the console's one read of the list is `on`."""
    source = (ROOT / "console" / "src" / "features" / "overview" / "api.ts").read_text()
    [described] = re.findall(r'read<NeedsServed>\(\s*"/v1/needs",\s*(\{[^}]*\})', source)
    assert "every" not in described, "the list is read again when a change is told, never on a pace"
    [kinds] = re.findall(r"on:\s*\[([^\]]*)\]", described)
    return set(re.findall(r'"(\w+)"', kinds))


def test_a_change_to_each_input_of_the_list_records_an_event_the_consoles_read_is_on():
    kinds = _needs_read_kinds()
    assert kinds == {"needs", "config"}
    for what, types in INPUTS.items():
        for name in types:
            assert name in CHANGES, f"{what}: no event type is named {name}"
            assert set(CHANGES[name]) & kinds, f"{what}: {name} changes {CHANGES[name]}, which the list is not on"


def test_system_healths_needs_are_kept_until_a_health_or_a_configuration_change():
    """A save of System health's settings, or of the task policy, records config_changed alone."""
    assert set(needs.HEALTH_KINDS) == {"health", "config"}
    assert CHANGES["config_changed"] == ("config",)
    assert "health" in CHANGES["settings_checked"], "the planner's report when the tracker turns System health off"


def test_the_planner_watches_the_list_and_the_outside_systems():
    service = (ROOT / "src" / "meta_harness" / "planner" / "service.py").read_text()
    assert 'passes.every("needs watch", needs.WATCH_SECONDS' in service
    assert 'passes.every("outside watch", outside.WATCH_SECONDS, outside.watch)' in service
    assert needs.CHANGED == "needs_changed" and CHANGES[needs.CHANGED] == ("needs",)


class _Events:
    def __init__(self) -> None:
        self.sent: list[tuple[str, dict, dict | None]] = []

    def emit(self, event_type: str, payload: dict | None = None, **fields: object) -> str:
        self.sent.append((event_type, dict(payload or {}), fields.get("tags")))  # type: ignore[arg-type]
        return "e"


def test_the_watch_tells_each_goal_whose_needs_changed_and_nothing_else(monkeypatch):
    """A goal is stuck once it has stood still for a while, which no event says: only a read of the list found it,
    and every open tab read the list every 30 seconds."""
    served: dict[str, tuple[list[dict], list[dict]]] = {"now": ([], [])}
    health: dict[str, list[dict]] = {"now": []}
    monkeypatch.setattr(needs, "gather_both", lambda tasks, events: served["now"])
    monkeypatch.setattr(needs, "health_part", lambda: health["now"])
    needs.forget_watch()
    events = _Events()
    try:
        assert needs.watch(None, events) == [] and events.sent == [], "the first reading is where it starts"

        stuck = {"key": "stuck_goal:g-1", "action": actions.STUCK, "goal_id": "g-1", "what": "This goal is stuck."}
        served["now"] = ([stuck], [])
        assert needs.watch(None, events) == ["g-1"]
        assert events.sent == [("needs_changed", {"goal_id": "g-1"}, {"goal_id": "g-1"})], "it reaches the owner"
        events.sent.clear()
        assert needs.watch(None, events) == [] and events.sent == [], "nothing changed, so nothing is told"

        # The deployment's own needs name no goal, so the event that tells them names none: it reaches a sysadmin.
        health["now"] = [{"key": "check_health:health:x", "action": "check_health", "goal_id": ""}]
        held = {"key": "waiting:t-2", "action": "open_task", "goal_id": "g-2", "held_by": "github_actions"}
        served["now"] = ([stuck], [held])
        assert needs.watch(None, events) == ["", "g-2"]
        assert events.sent == [("needs_changed", {}, None), ("needs_changed", {"goal_id": "g-2"}, {"goal_id": "g-2"})]
        events.sent.clear()

        served["now"] = ([], [held])
        assert needs.watch(None, events) == ["g-1"], "a need that leaves is told too"
    finally:
        needs.forget_watch()


@pytest.mark.parametrize(
    ("row", "missing"),
    [
        ({"state": "connected", "scopes": "repo"}, ["workflow"]),
        ({"state": "connected", "scopes": "repo,workflow"}, []),
        # A broken connection is another need (Reconnect GitHub), not this one.
        ({"state": "broken", "scopes": "repo"}, []),
        (None, []),
    ],
)
def test_the_scopes_a_goals_connection_lacks_are_read_from_its_row(monkeypatch, row, missing):
    from meta_harness import github_user
    from meta_harness.planner import github_api

    asked: list[str] = []

    def row_of(identity: str) -> dict | None:
        asked.append(identity)
        return row

    monkeypatch.setattr(github_user, "settings", lambda: github_user.Settings("cid", "shh", "key"))
    monkeypatch.setattr(github_api, "row_of", row_of)

    assert needs.missing_scopes({"acts_as": "dave"}) == missing
    assert asked == ["dave"]
    # A goal that acts as the GitHub App has no connection to lack a scope, and no row is read for it.
    assert needs.missing_scopes({"acts_as": None}) == [] and asked == ["dave"]
    monkeypatch.setattr(github_user, "settings", lambda: None)
    assert needs.missing_scopes({"acts_as": "dave"}) == [], "a deployment with no GitHub connections"


def test_a_github_permission_need_is_served_only_to_the_person_whose_connection_lacks_it():
    """Anyone who could read the goal was offered Give the permission. Its button connects the GitHub account of
    the person who presses it, so for anyone else it changed nothing and the need stayed."""
    from meta_harness import work

    goal = {"id": "g-1", "acts_as": "Dave@example.com"}
    grant = {"action": "grant_github", "ref": "", "task_id": "", "signature": "github_scope:dave@example.com:workflow"}
    budget = {"action": "raise_budget", "ref": "", "task_id": ""}

    with work.Work.as_user("dave@example.com").run():
        assert needs.for_reader(goal, [grant, budget]) == [grant, budget]
    for other in (work.Work.as_user("ana@example.com"), work.Work.as_user("root@example.com", admin=True)):
        with other.run():
            assert needs.for_reader(goal, [grant, budget]) == [budget]
    # Work that names nobody, such as the planner's watch, reads every need.
    assert needs.for_reader(goal, [grant, budget]) == [grant, budget]


def _grant(goal_id: str, *issues: str) -> dict:
    """The need for the workflow permission one goal serves (actions.for_scopes), for the connection ana lacks."""
    return {
        "action": "grant_github",
        "ref": "",
        "task_id": "",
        "scope": "workflow",
        "issues": list(issues),
        "signature": "github_scope:ana@example.com:workflow",
        "goal_id": goal_id,
        "what": actions.scope_said("workflow", len(issues)),
    }


def test_a_github_permission_need_two_goals_wait_on_is_one_need_that_names_both_goals():
    """The folded need kept only the first goal's id, and each page picks a goal's needs by goal: the second
    goal's Board put its held issue in Needs attention with no button."""
    first, second = _grant("g-1", "github:o/r#1"), _grant("g-2", "github:o/r#7", "github:o/r#8")

    [need] = needs.one_each([first, second, _grant("g-1", "github:o/r#2")])

    assert need["goal_ids"] == ["g-1", "g-2"] and need["goal_id"] == "g-1"
    assert need["issues"] == ["github:o/r#1", "github:o/r#7", "github:o/r#8", "github:o/r#2"]
    assert need["what"] == actions.scope_said("workflow", 4)
    assert first["issues"] == ["github:o/r#1"] and "goal_ids" not in first, "the goal's own need is left as it was"
    [alone] = needs.one_each([_grant("g-3", "github:o/r#9")])
    assert alone["goal_ids"] == ["g-3"]


def test_the_watch_tells_every_goal_a_shared_github_permission_need_holds(monkeypatch):
    served: dict[str, tuple[list[dict], list[dict]]] = {"now": ([], [])}
    monkeypatch.setattr(needs, "gather_both", lambda tasks, events: served["now"])
    monkeypatch.setattr(needs, "health_part", lambda: [])
    needs.forget_watch()
    events = _Events()
    try:
        needs.watch(None, events)
        served["now"] = (needs.one_each([_grant("g-1", "github:o/r#1"), _grant("g-2", "github:o/r#7")]), [])
        assert needs.watch(None, events) == ["g-1", "g-2"]
    finally:
        needs.forget_watch()


# Where a console file once matched a need to an issue or a goal by the need's fields, each a copy of a rule the
# planner holds. The Board finds a card's need by the key the planner serves (board.place, need_key), and a goal's
# needs are picked by one helper (needsYou.ts aboutGoal), which reads the goals the planner says a need is about.
NEED_MATCHING = re.compile(r"\bneed\.goal_id\s*===|\bn\.ref\s*===|\.action\s*===\s*\"grant_github\"|\bneedOf\b")


def test_no_console_page_matches_a_need_to_an_issue_or_a_goal_by_its_fields():
    console = ROOT / "console" / "src"
    found = sorted(
        p.relative_to(console).as_posix()
        for p in console.rglob("*.ts*")
        if NEED_MATCHING.search(re.sub(r"//.*", "", p.read_text()))
    )
    assert found == [], f"these console files match a need by its fields: {found}. Read need_key or aboutGoal"
    board = (console / "features" / "goals" / "GoalBoard.tsx").read_text()
    assert "issue.need_key" in board
    shared = (console / "features" / "overview" / "needsYou.ts").read_text()
    assert "export function aboutGoal(" in shared and "goal_ids" in shared
    assert '"need_key": all_needs.key_of(' in (ROOT / "src" / "meta_harness" / "planner" / "board.py").read_text()
