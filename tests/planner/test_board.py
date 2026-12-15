"""Where each of a goal's issues stands on its Board, and what a person may do about it, decided by the planner."""

import pytest

from meta_harness.planner import board, needs
from meta_harness.planner.store import AUTONOMY
from meta_harness.run_service.shared import ALREADY_DONE_REASON

PR = "https://github.com/o/r/pull/7"


def _row(ref: str = "github:o/r#1", **fields) -> dict:
    return {
        "ref": ref,
        "title": "An issue",
        "state": "open",
        "depends_on": [],
        "refused_reason": None,
        "task_id": None,
        "task_status": None,
        "task_status_reason": None,
        "task_waiting_on": None,
        "pr_url": None,
        "pr_state": None,
        "checks": None,
        "missing": [],
        "doubts": [],
        "held_reason": None,
        "set_aside": None,
        "split_into": [],
        "replaced": False,
        **fields,
    }


def _task(task_id: str, status: str, owner: str = "workflow", **fields) -> dict:
    return {"id": task_id, "status": status, "standing": {"owner": owner, "situation": "x"}, **fields}


def _place(rows, tasks=(), needs=(), status="active", autonomy="standard") -> dict[str, dict]:
    goal = {"id": "g-1", "status": status, "autonomy": autonomy}
    return {row["ref"]: row for row in board.place(goal, list(rows), list(tasks), list(needs))}


@pytest.mark.parametrize("autonomy", AUTONOMY)
def test_an_issue_is_in_needs_attention_only_when_the_list_of_needs_asks_about_it(autonomy):
    failed = _row("github:o/r#1", task_id="t1", task_status="failed")
    asked = _row("github:o/r#2", task_id="t2", task_status="failed")
    need = {"ref": "", "task_id": "t2", "action": "retry", "asks": "Failed", "what": "It failed."}
    found = _place(
        [failed, asked],
        [_task("t1", "failed", "supervisor"), _task("t2", "failed", "operator")],
        [need],
        autonomy=autonomy,
    )
    # The Task Manager retries the first itself: it is stopped, and offers nothing on the Board.
    assert (found["github:o/r#1"]["column"], found["github:o/r#1"]["says"]) == ("stopped", "Failed")
    assert (found["github:o/r#2"]["column"], found["github:o/r#2"]["says"]) == ("attention", "Needs you: Failed")


def test_a_set_aside_issue_the_needs_ask_about_is_on_the_board_and_not_listed_as_set_aside():
    # A goal that got nothing done asks about what it set aside (actions.py). The page then counts the issue as
    # needing its owner, so the Board shows it, and the Set aside list does not show it a second time.
    asked = _row("github:o/r#1", set_aside="it names no repo", held_reason="it names no repo", held_kind="no_repo")
    aside = _row("github:o/r#2", set_aside="it failed twice", task_id="t2", task_status="failed")
    need = {"ref": "github:o/r#1", "task_id": "", "action": "edit_issue", "asks": "Edit the issue", "what": "x"}

    found = _place([asked, aside], [_task("t2", "failed", "supervisor")], [need], autonomy="yolo")

    first, second = found["github:o/r#1"], found["github:o/r#2"]
    assert (first["column"], first["set_aside"], first["set_aside_retry"]) == ("attention", None, False)
    assert second["column"] != "attention" and second["set_aside"] == "it failed twice"


def test_an_open_set_aside_issue_nobody_is_asked_about_is_stopped():
    aside = _row(set_aside="its review found problems", task_id="t1", task_status="review_unresolved")

    found = _place([aside], [_task("t1", "review_unresolved")])

    assert found["github:o/r#1"]["column"] == "stopped"
    assert found["github:o/r#1"]["set_aside"] == "its review found problems"


def test_a_set_aside_issue_with_no_task_is_stopped_and_says_it_is_set_aside():
    aside = _row(set_aside="it has gaps", held_reason="gaps: x")

    row = _place([aside])["github:o/r#1"]

    assert row["column"] == "stopped"
    assert row["says"] == "Set aside"


def test_an_issue_an_outside_system_holds_is_never_asked_about_nor_stopped_and_offers_nothing():
    held = _row(
        task_id="t1",
        task_status="failed",
        set_aside="it failed",
        missing=["paths"],
        pr_url=PR,
        pr_state="open",
    )
    task = _task("t1", "failed", "outside")
    task["standing"]["system"] = "github_actions"
    need = {"ref": held["ref"], "task_id": "t1", "action": "retry", "asks": "Retry"}
    row = _place([held], [task], [need])[held["ref"]]
    assert row["held_by_system"] == "github_actions"
    assert row["column"] == "review" and "GitHub Actions" in row["says"]
    assert not row["fixable"] and not row["set_aside_retry"]
    # An issue with no task, whose hold was marked with an outside system.
    marked = _row("github:o/r#3", held_reason="the code host did not answer (outside_system github_api)")
    assert _place([marked])["github:o/r#3"]["held_by_system"] == "github_api"


def test_a_task_waiting_for_its_repos_time_limit_is_placed_as_held_work_and_says_what_it_waits_for():
    """A check stopped at a time limit too low for it: the limit is the repo's, Muxxy holds the task and sends it back
    itself once the limit is raised (supervisor/rules.py _limit_low). Its card is no stopped one: it sits where its
    pull request is, as work an outside system holds does, and says what it waits for in the Task Manager's words."""
    facts = {"check": ["console web app"], "check_stop": "time_limit", "limit_seconds": 600, "usual_seconds": 480}
    row = _row(task_id="t1", task_status="review_unresolved", pr_url=PR, pr_state="open")
    waits = "Muxxy waits for VL-9, which raises the limit, then runs the check again."
    task = _task(
        "t1",
        "review_unresolved",
        "planner",
        pr_url=PR,
        reason_kind="check_limit_low",
        reason_facts=facts,
        said={"text": "The limit is too low. Muxxy waits for the repo's time limit to be raised."},
    )
    task["standing"]["said"] = {"text": f"The limit is too low. {waits}"}

    found = _place([row], [task])[row["ref"]]

    assert (found["column"], found["held_by_system"]) == ("review", None)
    assert (found["says"], found["says_shown"]) == (f"The limit is too low. {waits}", True)
    # Before the Task Manager has looked since its status changed, the task's own status sentence says it.
    task["status_changed_at"], task["standing"]["checked_at"] = "2026-12-15T10:00:00+00:00", "2026-12-15T09:00:00+00:00"
    assert _place([row], [task])[row["ref"]]["says"] == task["said"]["text"]
    # Once its goal is canceled nothing more is done for it: it stopped, and the card says how.
    ended = {**task, "standing": {"owner": "planner", "situation": "goal_ended", "said": task["standing"]["said"]}}
    assert _place([row], [ended])[row["ref"]]["column"] == "stopped"
    # A check that stopped for another reason waits for a person, and is a stopped card that says so.
    asks = {**task, "reason_kind": "check_stopped", "standing": {"owner": "operator", "situation": "x"}}
    stopped = _place([row], [asks])[row["ref"]]
    assert (stopped["column"], stopped["says"], stopped["says_shown"]) == ("stopped", "A check stopped", True)


def test_a_card_shows_its_line_only_when_the_line_adds_to_its_status():
    """The console drew a card's line only when its words began "Checks failed" or "Waits on ... needs you": the rest
    repeat the status badge. The planner says which, so no page matches words."""
    failing = _row(
        "github:o/r#1",
        task_id="t1",
        task_status="running",
        pr_url=PR,
        pr_state="open",
        checks={"state": "failed", "failed": ["lint"]},
    )
    waiting = _row("github:o/r#2", task_id="t2", task_status="blocked", depends_on=["github:o/r#3"])
    asked = _row("github:o/r#3", task_id="t3", task_status="failed")
    running = _row("github:o/r#4", task_id="t4", task_status="running")
    need = {"ref": "", "task_id": "t3", "action": "retry", "asks": "Retry", "what": "It failed."}
    tasks = [
        _task("t1", "running", pr_url=PR),
        _task("t2", "blocked"),
        _task("t3", "failed", "operator"),
        _task("t4", "running"),
    ]

    found = _place([failing, waiting, asked, running], tasks, [need])

    assert [(found[ref]["says"], found[ref]["says_shown"]) for ref in found] == [
        ("Checks failed", True),
        ("Waits on o/r#3, which needs you", True),
        ("Needs you: Retry", False),
        ("Running now", False),
    ]


def test_an_issue_held_for_the_github_permission_is_in_needs_attention_while_that_need_names_it():
    """The one need for the GitHub permission names the issues it holds, which ask nothing of their own
    (actions.for_scopes). The Board matched a need by its ref or its task only, so they left Needs attention."""
    reason = "it changes .github/workflows/ci.yml, and Muxxy may not change a workflow file"
    held = _row("github:o/r#1", held_reason=reason, held_kind="access")
    other = _row("github:o/r#2", held_reason=reason, held_kind="access")
    grant = {
        "ref": "",
        "task_id": "",
        "action": "grant_github",
        "asks": "Give a GitHub permission",
        "issues": ["github:o/r#1"],
        "signature": "github_scope:ana@example.com:workflow",
    }

    found = _place([held, other], needs=[grant])

    assert (found["github:o/r#1"]["column"], found["github:o/r#1"]["says"]) == (
        "attention",
        "Needs you: Give a GitHub permission",
    )
    assert found["github:o/r#1"]["shown"] == "needs_you"
    assert found["github:o/r#2"]["column"] != "attention", "the need does not name it"
    assert (found["github:o/r#1"]["need_key"], found["github:o/r#2"]["need_key"]) == (needs.key_of(grant), None)


def test_each_card_names_the_need_that_asks_about_it_by_the_key_the_list_serves():
    """The console matched a card to its need by a copy of this rule, and the copies differed: the copy read
    `need_ref` and named the GitHub permission by hand. The card now names the need by its key, which is the key
    the one list serves for it (needs.gather_both), the shared GitHub permission need included."""
    reason = "it changes .github/workflows/ci.yml, and Muxxy may not change a workflow file"
    held = _row("github:o/r#1", held_reason=reason, held_kind="access")
    failed = _row("github:o/r#2", task_id="t2", task_status="failed")
    calm = _row("github:o/r#3", task_id="t3", task_status="running")
    grant = {
        "ref": "",
        "task_id": "",
        "action": "grant_github",
        "asks": "Give a GitHub permission",
        "issues": ["github:o/r#1"],
        "scope": "workflow",
        "signature": "github_scope:ana@example.com:workflow",
        "goal_id": "g-1",
    }
    retry = {"ref": "", "task_id": "t2", "action": "retry", "asks": "Failed", "goal_id": "g-1"}
    tasks = [_task("t2", "failed", "operator"), _task("t3", "running")]

    found = _place([held, failed, calm], tasks, [grant, retry])

    assert {ref: row["need_key"] for ref, row in found.items()} == {
        "github:o/r#1": "grant_github:github_scope:ana@example.com:workflow",
        "github:o/r#2": "retry:t2",
        "github:o/r#3": None,
    }
    # Another goal that acts as the same connection folds its need into this one (needs.one_each): the key stays.
    other = {**grant, "goal_id": "g-2", "issues": ["github:o/r#9"]}
    [served] = needs.one_each([grant, other])
    assert needs.key_of(served) == found["github:o/r#1"]["need_key"]


def test_a_stuck_goals_need_leaves_each_stuck_issue_where_it_stands():
    # The stuck need names its issues too, and its button shows them: each offers its own move where it stands.
    aside = _row("github:o/r#1", set_aside="it failed twice", task_id="t1", task_status="failed")
    stuck = {"ref": "", "task_id": "", "action": "stuck_goal", "asks": "Decide", "issues": ["github:o/r#1"]}

    row = _place([aside], [_task("t1", "failed", "supervisor")], [stuck])["github:o/r#1"]

    assert row["column"] == "stopped" and row["set_aside"] == "it failed twice"


def test_columns_follow_the_work_running_review_done_and_queued():
    rows = [
        _row("github:o/r#1", task_id="t1", task_status="running"),
        _row("github:o/r#2", task_id="t2", task_status="ready", pr_url=PR, pr_state="open"),
        _row("github:o/r#3", task_id="t3", task_status="closed", state="closed"),
        _row("github:o/r#4", depends_on=["github:o/r#1"]),
        _row("github:o/r#5", task_id="t5", task_status="canceled", state="closed"),
    ]
    found = _place(rows, [_task("t1", "running"), _task("t2", "ready", "planner")])
    assert [found[r["ref"]]["column"] for r in rows] == ["running", "review", "done", "queued", "done"]
    assert found["github:o/r#1"]["at_work"] and found["github:o/r#1"]["says"] == "Running now"
    assert found["github:o/r#2"]["says"] == "In review: pull request #7"
    assert found["github:o/r#4"]["says"] == "Waits on 1 issue to its left"


def test_a_split_issue_stands_where_its_parts_do():
    parent = _row("github:o/r#1", split_into=["github:o/r#2", "github:o/r#3"], replaced=True)
    running = _row("github:o/r#2", task_id="t2", task_status="running")
    done = _row("github:o/r#3", task_id="t3", task_status="closed", state="closed")
    found = _place([parent, running, done])
    assert (found["github:o/r#1"]["column"], found["github:o/r#1"]["says"]) == (
        "running",
        "Split into 2 parts: 1 done, 1 at work",
    )
    running.update(task_status="closed", state="closed")
    parent = _row("github:o/r#1", split_into=["github:o/r#2", "github:o/r#3"], replaced=True)
    assert _place([parent, running, done])["github:o/r#1"]["column"] == "done"


def test_an_ended_goal_says_what_each_issue_was_left_as():
    rows = [_row("github:o/r#1", task_id="t1", task_status="failed"), _row("github:o/r#2")]
    found = _place(rows, status="canceled")
    assert found["github:o/r#1"]["says"] == "Left failed" and found["github:o/r#2"]["says"] == "Never started"


@pytest.mark.parametrize("autonomy", AUTONOMY)
def test_fix_with_ai_is_offered_on_an_open_marked_issue_and_says_when_its_task_has_read_it(autonomy):
    plain = _place([_row(missing=["paths"])], autonomy=autonomy)["github:o/r#1"]
    assert (plain["fixable"], plain["fix_note"]) == (True, None)
    running = _place([_row(missing=["paths"], task_id="t1", task_status="running")], autonomy=autonomy)
    assert running["github:o/r#1"]["fixable"] and "Its task is running" in running["github:o/r#1"]["fix_note"]
    assert not _place([_row(missing=["paths"], state="closed")])["github:o/r#1"]["fixable"]
    assert not _place([_row()])["github:o/r#1"]["fixable"]


def test_removing_an_issue_says_what_happens_to_its_task():
    effect = lambda **f: _place([_row(**f)])["github:o/r#1"]["remove_effect"]  # noqa: E731
    assert effect()["text"] == "It has no task yet, so nothing is stopped."
    assert (
        effect(task_id="t", task_status="failed")["text"] == "Its task already ended (failed), so nothing is stopped."
    )
    assert effect(task_id="t", task_status="ready", pr_url=PR)["leaves_pull_request"] is True
    assert effect(task_id="t", task_status="running")["text"].startswith("Its task is running")
    assert effect(task_id="t", task_status="queued")["text"] == "Its task has not started: it is canceled."


@pytest.mark.parametrize("autonomy", AUTONOMY)
def test_a_set_aside_issue_offers_try_again_while_the_goal_is_active_or_met_at_every_autonomy(autonomy):
    aside = _row(set_aside="it failed twice", task_id="t1", task_status="failed")
    for status, offered in (("active", True), ("met", True), ("paused", False), ("canceled", False)):
        assert _place([dict(aside)], status=status, autonomy=autonomy)["github:o/r#1"]["set_aside_retry"] is offered
    assert not _place([_row()])["github:o/r#1"]["set_aside_retry"]


def test_a_task_closed_because_its_work_was_already_there_says_where():
    done = _row(task_id="t1", task_status="closed", task_status_reason=f"{ALREADY_DONE_REASON}src/app.py has it")
    assert _place([done])["github:o/r#1"]["already_done"] == "src/app.py has it"
    assert _place([_row(task_id="t1", task_status="closed")])["github:o/r#1"]["already_done"] is None


# What a merged pull request does to a card (the console's mergedDone tests, now that the planner decides).
def _merged(n: int = 1, **fields) -> dict:
    return _row(
        f"github:o/r#{n}",
        **{"task_id": f"t-{n}", "task_status": "running", "pr_url": PR, "pr_state": "merged", **fields},
    )


def _column(row: dict, *others: dict, needs: tuple = ()) -> str:
    return _place([row, *others], needs=needs)[row["ref"]]["column"]


def test_a_merged_task_is_in_review_until_it_ends_and_then_counts_as_done():
    """2026-12-09 a task whose pull request merged showed under Running while the merge commit's checks ran. A task
    with a pull request, open or merged, is in review until it ends; a fix round for failed checks too."""
    for state in ("open", "closed"):
        assert _column(_merged(state=state)) == "review"
        assert _column(_merged(state=state, task_status="closed")) == "done"
    failed = {"head_sha": "a", "state": "failed", "failed": ["deploy"]}
    assert _column(_merged(checks=failed)) == "review"
    assert _column(_merged(task_status="failed", checks=failed)) == "stopped"
    assert _column(_merged(task_status="taken_over")) == "review"
    assert _place([_merged()])["github:o/r#1"]["says"] == "Merged: waiting for the checks on the default branch"
    assert _column(_merged(task_status="review_unresolved")) == "stopped"


def test_a_merged_issue_is_in_needs_attention_only_when_the_list_of_needs_asks():
    assert _column(_merged(task_waiting_on="budget")) == "review"
    need = {"ref": "", "task_id": "t-1", "action": "raise_budget", "asks": "Raise the budget"}
    assert _column(_merged(task_waiting_on="budget"), needs=(need,)) == "attention"


def test_an_issue_with_no_task_is_done_when_closed_or_merged_and_a_hand_merge_after_a_failure_has_stopped():
    assert _column(_row(state="closed")) == "done"
    assert _column(_row(pr_url=PR, pr_state="merged")) == "done"
    assert _column(_row(pr_url=PR, pr_state="open")) == "review"
    assert _column(_merged(state="closed", task_status="canceled", pr_url=None, pr_state=None)) == "done"
    for status in ("failed", "canceled"):
        assert _column(_merged(task_status=status)) == "stopped"


def test_a_split_issue_is_not_done_while_one_of_its_parts_still_works_after_its_merge():
    split = {"split_into": ["github:o/r#11", "github:o/r#12"], "was_split": True, "replaced": True}
    assert _column(_row(**split), _merged(11), _merged(12, task_status="closed")) == "review"
    assert _column(_row(**split), _merged(11, task_status="closed"), _merged(12, task_status="closed")) == "done"


def _ref(n: int) -> str:
    return f"github:o/r#{n}"


# A split issue whose parts run in its place (splits.view), and its parts (the console's splits tests).
SPLIT = {"was_split": True, "replaced": True}


def _split(n: int, *parts: int, **fields) -> dict:
    return _row(_ref(n), **{**SPLIT, "split_into": [_ref(p) for p in parts], **fields})


def _part(n: int, status: str | None, **fields) -> dict:
    return _row(_ref(n), **{"task_id": f"t-{n}" if status else None, "task_status": status, **fields})


def _closed(n: int) -> dict:
    return _part(n, "closed", state="closed")


def test_an_open_split_issue_stands_where_its_parts_do_and_runs_only_while_a_part_runs():
    """2026-12-05 a paused goal showed split issues under Running whose parts only waited: nothing ran. 2026-12-09
    one whose part was in review showed as Running and Working."""
    assert _column(_split(1, 11, 12), _part(11, None), _part(12, "queued")) == "queued"
    assert _column(_split(1, 11, 12), _part(11, "running"), _part(12, "queued")) == "running"
    opened = _part(11, "queued", pr_url=PR, pr_state="open")
    assert _column(_split(1, 11, 12), opened, _part(12, "queued")) == "review"
    reviewed = _part(11, "running", pr_url=PR, pr_state="open")
    assert _column(_split(1, 11, 12), reviewed, _part(12, "queued")) == "review"
    assert _column(_split(1, 11, 12), reviewed, _part(12, "running")) == "running"
    assert _column(_split(1, 11, 12), _closed(11), _part(12, "queued")) == "queued"
    assert _column(_split(1, 11, 12), _part(11, "failed"), _part(12, "queued")) == "stopped"
    assert _column(_split(1, 11, 12), _part(11, "failed"), _part(12, "running")) == "running"
    assert _column(_part(11, "failed"), _split(1, 11, 12), _part(12, "queued")) == "stopped"
    assert _column(_split(1, 11, 12), _closed(11), _closed(12)) == "done"
    merged = _part(11, "closed", pr_url=PR, pr_state="merged")
    assert _column(_split(1, 11, 12), merged, _part(12, "closed")) == "done"
    assert _column(_split(1, 11, 12, state="closed"), _part(11, None)) == "done"


def test_an_issue_split_again_runs_once_work_starts_at_any_level_and_a_cycle_does_not_loop():
    middle = _split(11, 21)
    assert _column(_split(1, 11, 12), dict(middle), _part(12, "queued"), _part(21, "queued")) == "queued"
    assert _column(_split(1, 11, 12), dict(middle), _part(12, "queued"), _part(21, "running")) == "running"
    assert _column(_split(1, 11, 12), dict(middle), _closed(12), _closed(21)) == "done"
    assert _column(_split(1, 11, 12), _split(11, 1), _part(12, "queued")) == "queued"
    # Both parts split again into one issue: it counts once for each.
    assert _column(_split(1, 10), _split(10, 11, 12), _split(11, 21), _split(12, 21), _closed(21)) == "done"


def test_an_issue_that_waits_on_a_split_one_stays_in_its_own_column():
    waits = _part(20, "blocked", depends_on=[_ref(1)])
    assert _column(dict(waits), _split(1, 11, 12), _part(11, "running"), _part(12, "queued")) == "queued"
    assert _column(dict(waits), _split(1, 11, 12), _part(11, "failed"), _part(12, "queued")) == "queued"


def test_a_split_issues_own_task_does_not_move_it_unless_it_runs_or_was_run_anyway():
    parts = (_part(11, "running"), _part(12, "queued"))
    assert _column(_split(1, 11, 12, task_id="t-1", task_status="closed"), *parts) == "running"
    own = _split(1, 11, 12, task_id="t-1", task_status="running")
    assert _column(own, _part(11, "queued"), _part(12, "queued")) == "running"
    for asks in ({"task_status": "failed"}, {"task_status": "review_unresolved"}, {"task_waiting_on": "budget"}):
        left = _split(1, 11, 12, task_id="t-1", **{"task_status": "running", **asks})
        found = _place([left, *(dict(p) for p in parts)])[_ref(1)]
        said = "Split into 2 parts: 1 at work, 1 waiting to start"
        assert (found["column"], found["says"], found["split_in_place"]) == ("running", said, True)
    anyway = _split(1, 11, 12, replaced=False, task_id="t-1", task_status="failed")
    assert _column(anyway, *(dict(p) for p in parts)) == "stopped"


def test_a_split_issues_line_says_how_many_it_became_and_whether_it_is_open():
    old = _row(_ref(6), **SPLIT, held_reason="split into #61, #62, which run in its place")
    assert (_place([old])[_ref(6)]["column"], _place([dict(old)])[_ref(6)]["says"]) == ("running", "Split")
    running = _place([_split(1, 11, 12), _part(11, "running"), _part(12, "queued")])[_ref(1)]["says"]
    assert running == "Split into 2 parts: 1 at work, 1 waiting to start"
    assert _place([_split(1, 11, 12), _closed(11), _closed(12)])[_ref(1)]["says"] == "Split into 2 parts: 2 done"
    assert _place([_split(1, 11, 12, state="closed")])[_ref(1)]["says"] == "Split into 2: closed"
    own = _split(1, 11, 12, task_id="t-1", task_status="canceled", pr_state="merged")
    assert _place([own])[_ref(1)]["says"] == "Split into 2: open"


def test_fix_with_ai_is_offered_before_the_pull_request_merges_and_not_after():
    assert _place([_row(missing=["paths"], pr_url=PR, pr_state="open")])["github:o/r#1"]["fixable"]
    assert not _place([_row(missing=["paths"], pr_url=PR, pr_state="merged")])["github:o/r#1"]["fixable"]


def test_a_split_issue_whose_part_needs_a_person_is_in_needs_attention_naming_that_part_with_its_button():
    """The goal never waits with nothing asked: the split issue offers its part's own need."""
    need = {"ref": _ref(12), "task_id": "t-12", "action": "retry", "what": "It failed."}
    rows = [_split(1, 11, 12, 13), _closed(11), _part(12, "failed"), _part(13, "running")]
    found = _place(rows, needs=[need])[_ref(1)]
    assert (found["column"], found["need_ref"], found["need_key"]) == ("attention", _ref(12), "retry:t-12")
    assert found["says"] == "Split into 3 parts: 1 done, 1 needs you (o/r#12), 1 at work"
    calm = _place([_split(1, 11, 12), _closed(11), _part(12, "running")])[_ref(1)]
    assert (calm["need_ref"], calm["need_key"]) == (None, None)
    # A part held for the GitHub permission: the split issue offers the one need that names that part.
    grant = {
        "ref": "",
        "task_id": "",
        "action": "grant_github",
        "issues": [_ref(12)],
        "signature": "github_scope:a:workflow",
    }
    held = _place([_split(1, 11, 12), _closed(11), _part(12, None)], needs=[grant])[_ref(1)]
    assert held["need_key"] == "grant_github:github_scope:a:workflow"


@pytest.mark.parametrize("states", [("queued", None), ("closed", "queued"), ("blocked", None)])
def test_a_split_issue_whose_parts_only_wait_is_queued_until_a_part_needs_a_person(states):
    first, second = states
    assert _column(_split(1, 11, 12), _part(11, first), _part(12, second)) == "queued"
    asked = ({"ref": _ref(12 if first == "closed" else 11), "action": "retry"},)
    assert _column(_split(1, 11, 12), _part(11, first), _part(12, second), needs=asked) == "attention"


def test_a_paused_goals_split_issue_is_queued_and_says_its_parts_are_paused():
    """Nothing runs in a paused goal: no card is in Running for a part that has not started."""
    found = _place([_split(1, 11, 12), _closed(11), _part(12, "queued")], status="paused")[_ref(1)]
    assert (found["column"], found["says"]) == ("queued", "Split into 2 parts: 1 done, 1 paused with the goal")
    holds = _part(13, "running", task_reason_kind=board.PAUSED_KIND)
    assert _place([holds], status="paused")[_ref(13)]["column"] == "queued"
    assert _place([dict(holds)])[_ref(13)]["column"] == "running", "only a paused goal's hold is Queued"


def test_a_paused_goals_cards_say_whether_each_task_holds_or_is_pausing():
    """VL-15196: a task holding for its goal's pause says so; one whose run is finishing its turn says that."""

    def said(row: dict, where: str, paused: bool) -> str:
        return board.says(row, where, {}, None, None, False, None, set(), paused)

    holding = {"ref": "o/r#1", "task_status": "running", "task_reason_kind": board.PAUSED_KIND}
    assert said(holding, "running", True) == "Paused with its goal: its work is kept"
    working = {"ref": "o/r#2", "task_status": "running"}
    assert said(working, "running", True) == "Pausing: its run stops after this step and keeps its work"
    assert said(working, "running", False) == "Running now"
    assert said({"ref": "o/r#3"}, "queued", True) == "Paused with its goal"


def test_each_row_serves_the_one_status_its_card_node_and_table_row_show():
    """VL-15248: 2026-12-05 a paused goal's Board said Paused and its Table said Blocked for the same task."""
    blocked = {"id": "t-11", "status": "blocked"}
    working = {"id": "t-12", "status": "running"}
    review = {"id": "t-13", "status": "running", "pr_url": PR}
    rows = [
        _part(11, "blocked", task_id="t-11"),
        _part(12, "running", task_id="t-12"),
        _part(13, "running", task_id="t-13", pr_url=PR, pr_state="open"),
        _split(1, 21, 22),
        _closed(21),
        _part(22, "queued"),
        _row(_ref(30)),
    ]

    def shown(status: str, needs=()) -> list:
        placed = _place([dict(r) for r in rows], tasks=[blocked, working, review], needs=needs, status=status)
        return [placed[_ref(n)]["shown"] for n in (11, 12, 13, 1, 21, 22, 30)]

    assert shown("active") == ["blocked", "running", "in_review", "queued", "closed", "queued", None]
    paused = ["paused_with_goal", "pausing", "in_review", "paused_with_goal", "closed", "paused_with_goal"]
    assert shown("paused") == [*paused, "paused_with_goal"]
    asked = shown("paused", needs=[{"ref": _ref(12), "task_id": "t-12", "action": "retry"}])
    assert asked[1] == "needs_you"


@pytest.mark.parametrize(
    ("fields", "label"),
    [
        ({"task_id": "t1", "task_status": "failed"}, "Run again"),
        ({"held_reason": "it is a copy of #2", "held_kind": "copy"}, "Run it too"),
    ],
)
def test_a_set_aside_issue_s_button_names_what_it_does(fields, label):
    row = _place([_row(set_aside="it was set aside", **fields)])["github:o/r#1"]
    assert row["set_aside_button"] == label


def test_an_issue_the_approved_plan_does_not_cover_offers_no_run_button():
    # No plan, no start (docs/technical-design.md, "Creating a goal"): its card offers Plan again instead.
    row = {"set_aside": "why", "held_reason": "it joined the goal after its plan was approved"}
    assert not board.set_aside_retry(row, "active", None)
    assert board.set_aside_retry({**row, "held_reason": "it is a copy of #2"}, "active", None)
