"""Where each of a goal's issues stands on its Board, and what a person may do about it, decided once.

The console's Board, Graph and issue cards once worked this out in the browser from each issue's raw fields:
which column a card sits in, the line under it, whether Fix with AI shows, what removing it does, whether a
set-aside issue offers Try again, and which tasks closed because their work was already done. A page that
decides for itself is how pages came to disagree with the list of what needs the operator. So the goal's
issues are served with these answers (`place`), worked out from the same records and the same list
(planner/needs.py), and the console draws them.

Columns:

    attention   the list of needs asks about it (needs.of_goal): the one way into Needs attention
    queued      waiting for its turn, or for the issues it depends on
    running     its task is at work
    review      its pull request is open
    done        its work is finished, or every issue it was split into is
    stopped     its task failed or was canceled, or the goal set it aside, and nobody is asked about it

An issue an outside system holds (`held_by_system`) is never in attention or stopped, and offers nothing: it
goes on once that system is back. Neither is one whose task Muxxy holds for something it watches and sends back
itself (actions.held_by_muxxy): its card says what it waits for.

A card shows its line (`says`) under its status only when the line adds to that status (`says_shown`): what Muxxy
does about failed checks, a check that stopped, what a held task waits for, an issue it waits on that needs you.
Every other line repeats the status, and a graph node shows it in its place.
"""

import re
from dataclasses import dataclass
from typing import Any

from meta_harness import outside, shown
from meta_harness import said as plain_words
from meta_harness.planner import actions as all_actions
from meta_harness.planner import needs as all_needs
from meta_harness.planner import goal_moves, splits
from meta_harness.run_service.shared import ALREADY_DONE_REASON
from meta_harness.supervisor import failures, moves

# The Board's columns: a task's stage (shown.STAGES), and Needs attention for what the list of needs asks about.
COLUMNS = (shown.QUEUED, shown.RUNNING, shown.REVIEW, shown.DONE, "attention", shown.STOPPED)
# How a task's status is named in a sentence (the console's statusLabel, lowercased).
STATUS_WORDS = {"closed": "done", "failed": "failed", "canceled": "canceled"}
# The goal statuses under which a set-aside issue can be tried again: an active goal takes it back, and a met
# one reopens for it.
RETRIES_SET_ASIDE = ("active", "met")
# The kinds a task's status records while Muxxy works on failed checks: a fix run, and the default branch's
# checks being run again (said.py KINDS).
_FIXING_CHECKS = ("fixing_checks", *failures.BASE_KINDS)


def held_by_system(row: dict, task: dict | None) -> str | None:
    """The id of the outside system that holds the issue: its task's, or for an issue with no task, the system
    its hold was marked with. None when none holds it."""
    if task:
        return all_needs.held_by(task)
    system = failures.system_of(row)
    return system if system and row.get("state") == "open" else None


def replaced(row: dict) -> bool:
    """Whether the issue's parts run in its place and it has no work of its own going on. The planner decides the
    first (splits.view). A task of its own still at work, or whose pull request is ready, shows as it is; one
    that waits on its budget, or was refused, does no work of its own."""
    if not row.get("replaced"):
        return False
    if row.get("task_waiting_on") or row.get("refused_reason"):
        return True
    return row_stage(row) not in (shown.RUNNING, shown.REVIEW)


def task_facts(row: dict, task: dict | None = None) -> dict:
    """The issue's task as the stage and the shown status read it: the task the Task API served, or the fields of
    it the issue's row carries."""
    return task or {
        "status": row.get("task_status"),
        "reason_kind": row.get("task_reason_kind"),
        "pr_url": row.get("pr_url"),
        "waiting_on": row.get("task_waiting_on"),
    }


def row_stage(row: dict, task: dict | None = None) -> str:
    """Where the issue's own work stands (shown.STAGES): its task's stage, and for an issue with no task, In review
    while a pull request is open for it, Done once closed or merged, else Queued."""
    if task or row.get("task_id") or row.get("task_status"):
        return shown.stage(task_facts(row, task))
    if row.get("state") == "closed" or row.get("pr_state") == "merged":
        return shown.DONE
    if pull_request_open(row):
        return shown.REVIEW
    return shown.QUEUED


def pull_request_open(row: dict) -> bool:
    """Whether the issue's pull request is open: neither closed nor merged."""
    return bool(row.get("pr_url")) and row.get("pr_state") not in ("closed", "merged")


def finished(row: dict) -> bool:
    """Whether the issue's own work is done. One with a task is done only once the task ended as done (a task
    canceled because its issue closed elsewhere counts); one with no task once it is closed or merged."""
    if row.get("task_id") or row.get("task_status"):
        status = row.get("task_status")
        return status == "closed" or (status == "canceled" and row.get("state") == "closed")
    return row.get("state") == "closed" or row.get("pr_state") == "merged"


def in_place(row: dict) -> list[str] | None:
    """The issues that run in an open issue's place; None when it runs itself or is done."""
    if row.get("state") == "closed" or row.get("pr_state") == "merged" or not replaced(row):
        return None
    return list(row.get("split_into") or []) or None


def _over(ref: str, by_ref: dict[str, dict], path: frozenset[str]) -> bool:
    row = by_ref.get(ref)
    if row is None or ref in path:
        return False
    parts = in_place(row)
    return all(_over(p, by_ref, path | {ref}) for p in parts) if parts else finished(row)


def _leaves(ref: str, by_ref: dict[str, dict], path: frozenset[str]) -> list[dict]:
    """The parts that do an open split issue's work, through any split again, each once. A cycle adds nothing."""
    row = by_ref.get(ref)
    if row is None or ref in path:
        return []
    parts = in_place(row)
    if not parts:
        return [row]
    found: dict[str, dict] = {}
    for part in parts:
        for leaf in _leaves(part, by_ref, path | {ref}):
            found.setdefault(leaf["ref"], leaf)
    return list(found.values())


def parts_of(row: dict, by_ref: dict[str, dict], needed: set[str]) -> dict[str, list[str]]:
    """How an open split issue's parts stand, by the refs in each state: done, needs (the list of needs asks
    about it), at work (Running), in review, stopped and waiting (not started yet). Each part's stage decides,
    as its own card's column does."""
    states: dict[str, list[str]] = {
        "done": [], "needs": [], "at_work": [], "in_review": [], "stopped": [], "waiting": []
    }  # fmt: skip
    by_stage = {shown.RUNNING: "at_work", shown.REVIEW: "in_review", shown.STOPPED: "stopped"}
    for part in row.get("split_into") or []:
        for leaf in _leaves(part, by_ref, frozenset({row["ref"]})):
            ref = leaf["ref"]
            if finished(leaf):
                state = "done"
            elif ref in needed:
                state = "needs"
            elif leaf.get("refused_reason"):
                state = "stopped"
            else:
                state = by_stage.get(row_stage(leaf), "waiting")
            if ref not in states[state]:
                states[state].append(ref)
    return states


def split_column(row: dict, by_ref: dict[str, dict], needed: set[str] | None = None) -> str:
    """Where an open split issue stands, from its parts. Done once every part is done, Needs attention while a
    part needs a person, Stopped when a part stopped and none is running or in review, Running while a part (or
    its own task) runs, In review while one is in review, else Queued: its parts that are left wait their turn,
    and none of them runs. A split issue whose parts only waited used to show as Running, in a paused goal too,
    where nothing could start; one whose parts were in review did too."""
    states = parts_of(row, by_ref, needed or set())
    own = row_stage(row) if row.get("task_id") or row.get("task_status") else None
    if not any(states.values()):
        return "running"
    if not any(states[s] for s in ("needs", "at_work", "in_review", "stopped", "waiting")):
        return "done"
    if states["needs"]:
        return "attention"
    if states["stopped"] and not (states["at_work"] or states["in_review"]):
        return "stopped"
    if states["at_work"] or own == shown.RUNNING:
        return "running"
    if states["in_review"] or own == shown.REVIEW:
        return "review"
    return "queued"


def _set_aside(row: dict) -> bool:
    """Whether the goal set the issue aside and it is still open: it goes on without it, so it is Stopped."""
    return bool(row.get("set_aside")) and row.get("state") != "closed"


def column(
    row: dict,
    by_ref: dict[str, dict],
    asked: bool,
    held: str | None,
    needed: set[str] | None = None,
    paused: bool = False,
    waits: bool = False,
) -> str:
    """The issue's column (COLUMNS). asked: the list of needs asks about it. held: the outside system holding it.
    needed: the refs the list of needs asks about, for a split issue's parts. paused: the goal is, so a task that
    holds for the pause is Queued, never Running. waits: Muxxy holds its task for something it watches
    (actions.held_by_muxxy), which places it as work an outside system holds."""
    if asked and not held:
        return "attention"
    if row.get("state") != "closed" and row.get("pr_state") != "merged" and replaced(row):
        return split_column(row, by_ref, needed)
    if finished(row):
        return "done"
    stage = row_stage(row)
    watched = bool(held) or waits
    if not watched and (stage == shown.STOPPED or row.get("refused_reason") or _set_aside(row)):
        return "stopped"
    # A task an outside system or Muxxy holds may have stopped while its pull request is still open: it is in review.
    if stage == shown.REVIEW or (watched and pull_request_open(row)):
        return "review"
    if stage == shown.RUNNING and not (paused and row.get("task_reason_kind") == PAUSED_KIND):
        return "running"
    return "queued"


def _short(ref: str) -> str:
    """The ref without its tracker's prefix, as a card names it."""
    return re.sub(r"^[a-z]+:", "", ref)


def _fixing_checks(task: dict | None) -> str:
    """What Muxxy is doing about a task's failed checks, in its own words, when its reason says."""
    if (task or {}).get("reason_kind") in _FIXING_CHECKS:
        return plain_words.inline(str((task or {}).get("status_reason") or ""))
    return ""


# The kind a task's status records while it holds because its goal is paused (said.py paused_with_goal).
PAUSED_KIND = "paused_with_goal"
# An issue of a goal that only planned, with no task: it waits for Build this plan (goal_moves.planned_only).
NOT_BUILT = "not_built"


@dataclass(frozen=True)
class Line:
    """A card's and a graph node's line (says), and whether the card shows it under its status (`more`): only a line
    that adds to the status does. The console decides nothing from the words."""

    text: str
    more: bool = False


def waits_said(task: dict) -> str:
    """What a task Muxxy holds waits for (actions.held_by_muxxy), in the words its page says it: the Task Manager's
    sentence for its standing, else the task's own status sentence, while the Task Manager has not looked since the
    task last changed."""
    standing = task.get("standing") or {}
    served = standing.get("said") if standing and not moves.behind(standing, task) else None
    words = (served or task.get("said") or {}).get("text")
    return str(words or plain_words.say(task.get("status_reason")).text)


def says(
    row: dict,
    where: str,
    by_ref: dict[str, dict],
    need: dict | None,
    held: str | None,
    ended: bool,
    task: dict | None,
    needed: set[str],
    paused: bool = False,
    planned: bool = False,
) -> str:
    """A card's and a graph node's line (line), without whether a card shows it."""
    return line(row, where, by_ref, need, held, ended, task, needed, paused, planned).text


def line(
    row: dict,
    where: str,
    by_ref: dict[str, dict],
    need: dict | None,
    held: str | None,
    ended: bool,
    task: dict | None,
    needed: set[str],
    paused: bool = False,
    planned: bool = False,
) -> Line:
    """A card's and a graph node's line: where the issue stands, and what it waits for. needed: the refs the list
    of needs asks about. An issue an outside system holds says that system's one sentence, and one whose task Muxxy
    holds says what it waits for. paused: the goal is, so a task that has not started, or holds for it, says so, and
    one whose coding run is finishing says that."""
    if need and not held:
        return Line(f"Needs you: {need.get('asks') or need.get('what') or ''}")
    if held:
        return Line(outside.says(held))
    if task and all_actions.held_by_muxxy(task):
        return Line(waits_said(task), more=True)
    return Line(*_where(row, where, by_ref, ended, task, needed, paused, planned))


def _where(
    row: dict,
    where: str,
    by_ref: dict[str, dict],
    ended: bool,
    task: dict | None,
    needed: set[str],
    paused: bool,
    planned: bool,
) -> tuple[str, bool]:
    """The line of an issue nobody is asked about and nothing holds, and whether it adds to the card's status."""
    parts = len(row.get("split_into") or [])
    if replaced(row):
        state = (
            "closed"
            if row.get("state") == "closed"
            else "all done"
            if where == "done" and row.get("pr_state") != "merged"
            else "open"
        )
        return f"Split{f' into {parts}' if parts else ''}: {state}", False
    if where == "done":
        return "Done", False
    status = row.get("task_status")
    if where == "stopped" or ended:
        if status == "failed":
            return "Left failed" if ended else "Failed", False
        if status == "canceled":
            return "Canceled", False
        if failures.check_stop(task or {}):
            # Its review loop ended on a check that stopped, before any review: no review is unresolved.
            return "Left with a check stopped" if ended else "A check stopped", True
        if task and failures.review_passed(task):
            # Its review passed at its pull request's current commit, and it waits for its merge.
            return "Left with its review passed" if ended else "Review passed", False
        if status == "review_unresolved" and task and not failures.left_findings(task):
            # Its review loop stopped on another cause that left no review's findings, such as a review that gave no
            # verdict: its card says which.
            return "Left with its review stopped" if ended else "Review stopped", False
        if status == "review_unresolved":
            return "Left with its review unresolved" if ended else "Review unresolved", False
        if row.get("refused_reason"):
            return "Not started, see why above", False
        if ended:
            return "Left unfinished" if row.get("task_id") else "Never started", False
        if row.get("set_aside") and not row.get("task_id"):
            return "Set aside", False
    waits_on = next((d for d in row.get("depends_on") or [] if d in by_ref and d in needed), None)
    if waits_on:
        return f"Waits on {_short(waits_on)}, which needs you", True
    if planned and not row.get("task_id"):
        return "Waits for Build this plan", False
    if row.get("task_reason_kind") == PAUSED_KIND:
        return "Paused with its goal: its work is kept", False
    if paused and where == "running":
        return "Pausing: its run stops after this step and keeps its work", False
    if paused and where == "queued":
        return "Paused with its goal", False
    if (row.get("checks") or {}).get("state") == "failed" and where in ("running", "review"):
        doing = _fixing_checks(task)
        return f"Checks failed. Muxxy is {doing}" if doing else "Checks failed", True
    if where == "running":
        return "Running now", False
    if where == "review" and row.get("pr_state") == "merged":
        return "Merged: waiting for the checks on the default branch", False
    if where == "review":
        url = row.get("pr_url") or ""
        return f"In review: pull request #{url.rstrip('/').split('/')[-1]}" if url else "In review", False
    left = [d for d in row.get("depends_on") or [] if d in by_ref and by_ref[d].get("state") != "closed"]
    if left:
        return f"Waits on {len(left)} {'issue' if len(left) == 1 else 'issues'} to its left", False
    return "Queued: waiting for its turn", False


def split_says(states: dict[str, list[str]], paused: bool = False) -> str:
    """An open split issue's line: how many parts it has and how they stand, naming each that needs a person.
    paused: the goal is, so the parts that have not started are paused with it, not waiting to start."""
    total = sum(len(refs) for refs in states.values())
    said = [f"{len(states['done'])} done"] if states["done"] else []
    if states["needs"]:
        said.append(f"{len(states['needs'])} needs you ({', '.join(_short(r) for r in states['needs'])})")
    for state, words in (
        ("at_work", "at work"),
        ("in_review", "in review"),
        ("stopped", "stopped"),
        ("waiting", "paused with the goal" if paused else "waiting to start"),
    ):
        if states[state]:
            said.append(f"{len(states[state])} {words}")
    return f"Split into {total} {'part' if total == 1 else 'parts'}: {', '.join(said)}" if said else "Split"


# The status an open split issue shows, from the column its parts put it in.
_SPLIT_SHOWN = {
    "done": "closed",
    "attention": "needs_you",
    "stopped": "failed",
    "running": "running",
    "review": "in_review",
    "queued": "queued",
}


def shown_of(
    row: dict,
    where: str,
    task: dict | None,
    asked: bool,
    held: str | None,
    split: bool,
    goal_status: str,
    planned: bool = False,
) -> str | None:
    """The one status the issue's card, node and row show (shown.py), so no page works a label out itself. Its
    task's, as the Task API serves it; Needs you when the list of needs asks about it; for an open split issue,
    its parts'. In a paused goal nothing unfinished reads as working or waiting its turn. planned: the goal only
    planned (goal_moves.planned_only), so an issue with no task waits for Build this plan. None for an issue with
    no task and nothing to say, which its card says in words (a hold for its size)."""
    paused = goal_status == "paused"
    if held:
        return "waits_outside"
    if asked:
        return "needs_you"
    if split:
        if paused and where in ("running", "queued"):
            return "pausing" if where == "running" else "paused_with_goal"
        return _SPLIT_SHOWN.get(where, where)
    if task or row.get("task_status"):
        # Worked out here with the goal's status as the planner has it now, by the rule the Task API uses.
        return shown.of_task(task_facts(row, task), goal_status)
    if finished(row):
        return "closed"
    if row.get("refused_reason"):
        return "refused"
    if planned:
        return NOT_BUILT
    return "paused_with_goal" if paused else None


def fix_offer(row: dict, held: str | None) -> tuple[bool, str | None]:
    """Whether Fix with AI is offered on the issue, and what a person is told first when its task has already
    read the issue. Offered while the issue is open and its sizing marks something to draft; not for work an
    outside system holds."""
    if held or row.get("state") == "closed" or row.get("pr_state") == "merged":
        return False, None
    if not (row.get("missing") or row.get("doubts")):
        return False, None
    status = row.get("task_status")
    if row.get("task_id") and status and status not in shown.OVER:
        words = status.replace("_", " ")
        return True, (
            f"Its task is {words} and has already read the issue. If you accept a draft now, Muxxy saves it for the "
            "task's next run."
        )
    return True, None


def remove_effect(row: dict, task: dict | None) -> dict[str, Any]:
    """What removing the issue from its goal does to its task, as a sentence, and whether its pull request is
    left open (the remove route's `leave_pull_request`)."""
    status = (task or {}).get("status") or row.get("task_status")
    if not row.get("task_id") or not status:
        return {"text": "It has no task yet, so nothing is stopped.", "leaves_pull_request": False}
    if status in shown.OVER:
        ended = STATUS_WORDS.get(status, status.replace("_", " "))
        return {"text": f"Its task already ended ({ended}), so nothing is stopped.", "leaves_pull_request": False}
    if row.get("pr_url") or (task or {}).get("pr_url"):
        return {
            "text": "Its task is canceled. Its pull request is open with work done: it stays open on GitHub, for you "
            "to merge or close there.",
            "leaves_pull_request": True,
        }
    if row_stage(row, task) == shown.RUNNING:
        return {
            "text": "Its task is running: the run is stopped and the task canceled. No pull request was opened.",
            "leaves_pull_request": False,
        }
    return {"text": "Its task has not started: it is canceled.", "leaves_pull_request": False}


def set_aside_retry(row: dict, goal_status: str, held: str | None) -> bool:
    """Whether a set-aside issue offers its button (actions.set_aside_button): the goal goes on without it, and Muxxy never takes it back by
    itself at any autonomy, so trying it again is its owner's. Not while an outside system holds it, and not for an
    issue its goal's approved plan does not cover: Plan again takes that one in (docs/technical-design.md, "Creating a goal")."""
    unplanned = failures.hold_of(row) == "after_plan"
    return bool(row.get("set_aside")) and goal_status in RETRIES_SET_ASIDE and not held and not unplanned


def already_done(row: dict, task: dict | None) -> str | None:
    """Where the issue's work already is, when its task closed because a second model found the work on the base
    branch; None otherwise."""
    status = (task or {}).get("status") or row.get("task_status")
    reason = str((task or {}).get("status_reason") or row.get("task_status_reason") or "")
    recorded = failures.read(reason, (task or {}).get("reason_kind"), (task or {}).get("reason_facts"))
    if status != "closed" or not recorded.already_done:
        return None
    return reason[len(ALREADY_DONE_REASON) :].strip() or None


def place(goal: dict, rows: list[dict], tasks: list[dict], needs: list[dict]) -> list[dict]:
    """Give each of the goal's issue rows (progress.issues_progress) its decisions: column, says, says_shown, need_ref,
    need_key, at_work, split_in_place, held_by_system, fixable, fix_note, remove_effect, set_aside_retry,
    set_aside_button, already_done and undo_split. needs:
    the goal's needs (needs.of_goal), so the Board's Needs attention and the list of needs are the same. A row
    in Needs attention loses its `set_aside`, so no page lists it as set aside too."""
    by_id = {task["id"]: task for task in tasks}
    by_ref = {row["ref"]: row for row in rows}
    ended = goal.get("status") in ("met", "canceled")
    status_now = str(goal.get("status") or "")
    paused = status_now == "paused"
    planned = goal_moves.planned_only(goal)
    held = {row["ref"]: held_by_system(row, by_id.get(row.get("task_id") or "")) for row in rows}
    # The issues whose task Muxxy holds for something it watches, which no outside system holds.
    watched = {
        ref
        for ref, task in ((row["ref"], by_id.get(row.get("task_id") or "")) for row in rows)
        if task and not held[ref] and all_actions.held_by_muxxy(task)
    }

    def need_of(row: dict) -> dict | None:
        """The need that asks about the row, by its ref or its task. A need that lifts the hold of each issue it
        names asks about those too (actions.SHARED_LIFTS): the one for the GitHub permission."""
        task_id = row.get("task_id")
        return next(
            (
                n
                for n in needs
                if n.get("ref") == row["ref"]
                or (task_id and n.get("task_id") == task_id)
                or (n.get("action") in all_actions.SHARED_LIFTS and row["ref"] in (n.get("issues") or []))
            ),
            None,
        )

    asked = {row["ref"]: need_of(row) for row in rows}
    needed = {ref for ref, need in asked.items() if need and not held[ref]}
    for row in rows:
        task = by_id.get(row.get("task_id") or "")
        system = held[row["ref"]]
        where = column(row, by_ref, asked[row["ref"]] is not None, system, needed, paused, row["ref"] in watched)
        if where == "attention":
            # The list of needs asks about it, as it does of what a goal that got nothing done set aside
            # (actions.py). So it is on the Board with its button, and is not listed again under Set aside:
            # the page's count of what needs its owner and the Board's Needs attention are the same issues.
            row["set_aside"] = None
        open_split = row.get("state") != "closed" and row.get("pr_state") != "merged" and replaced(row)
        states = parts_of(row, by_ref, needed) if open_split else None
        fixable, note = fix_offer(row, system)
        # The ref whose need this card offers: a split issue offers its part's.
        need_ref = states["needs"][0] if states and states["needs"] else None
        offered = asked[need_ref or row["ref"]]
        said = (
            Line(split_says(states, paused))
            if states
            else line(row, where, by_ref, asked[row["ref"]], system, ended, task, needed, paused, planned)
        )
        row.update(
            {
                "column": where,
                "says": said.text,
                # Whether its card shows that line under its status: only when it adds to the status.
                "says_shown": said.more,
                "need_ref": need_ref,
                # That need's key, the one the list serves (needs.key_of): a page finds the card's need by it, and
                # keeps no rule of its own for which need asks about which issue.
                "need_key": all_needs.key_of(offered) if offered else None,
                "shown": shown_of(
                    row,
                    where,
                    task,
                    asked[row["ref"]] is not None and not system,
                    system,
                    bool(open_split),
                    status_now,
                    planned,
                )
                # A split issue is Pausing only while a part's run is finishing its step.
                if not (
                    open_split and status_now == "paused" and where == "running" and not (states or {}).get("at_work")
                )
                else "paused_with_goal",
                # A model works on its task now: its run, a review or a fix round (shown.working), in whichever
                # column its stage puts it. Its card shows the live line, and the goal page streams it.
                "at_work": shown.working(task_facts(row, task)) if (task or row.get("task_status")) else False,
                "split_in_place": replaced(row),
                "held_by_system": system,
                "fixable": fixable,
                "fix_note": note,
                "remove_effect": remove_effect(row, task),
                "set_aside_retry": set_aside_retry(row, goal.get("status") or "", system),
                "set_aside_button": all_actions.set_aside_button(row),
                "already_done": already_done(row, task),
                # Whether its card offers Undo split, and what it says (splits.undo_offer).
                "undo_split": splits.undo_offer(row, by_ref) if open_split and not ended else None,
            }
        )
    return rows
