"""What resolves something the planner asks or suggests: the action a page offers as a button.

The planner says what needs the operator in several places: a goal's update, the Overview's report, an answer
to a question. Each of those comes with the button that does it, and a button must match its sentence and
must work. So every place resolves its actions here, against the goal's records: the model may pick an action
from `ACTIONS`, and `actionable` checks the pick and turns one the records do not support into the nearest one
they do. A task's or an issue's own state overrides the pick (`STATE_ACTIONS`).

This module reads only what it is given: it calls nothing outside it. It keeps one record of its own: when it
first found each goal standing still, and which of that goal's stuck issues it has logged (`StandingStill`).
"""

import logging
import re
import threading
from collections.abc import Collection
from datetime import UTC, datetime, timedelta

from meta_harness import fallback, github_user, outside, shown
from meta_harness import said as plain_words
from meta_harness.health import destination
from meta_harness.planner import (
    aside,
    check_limits,
    goal_moves,
    intake,
    issue_repo,
    person_steps,
    plan_pass,
    plans,
    ready,
    splits,
    watch,
    yolo,
)
from meta_harness import code_hosts
from meta_harness.supervisor import failures, moves, rules
from meta_harness.tasks import spend
from meta_harness.supervisor.goals import COUNTS_AS, FINISHED

log = logging.getLogger("meta_harness.planner")

# What resolves a need, so the page can offer it as a button: each need an update names comes with one.
ACTIONS = ("approve_plan", "accept_fix", "merge", "review", "open_task", "raise_budget", "open_issue")
# A watching goal's budget is per month: its owner raises it, or stops watching so no more issues join. Only a raise
# or the month's first check lifts the hold, so a goal that stopped watching is asked only to raise it.
WATCH_BUDGET = "raise_or_stop_watching"
# The actions a task's or an issue's own state decides, whatever the model wrote: a review no fix settled is
# settled on the spot (merge as is, try another fix), a failed task gets what lifts its cause (after_failure), an
# issue held for its size is split or run as one, and a plan that cannot be approved is planned again, never
# offered for approval.
STATE_ACTIONS = (
    "settle_review",
    "retry",
    "split_or_run",
    "fix_plan",
    "answer_plan",
    "edit_issue",
    "read_then_run",
    "remove_or_run",
    "plan_or_run",
    "do_step",
    "choose_repo",
)
# What lifts each kind of hold (failures.HOLDS): the action a need about an issue it holds offers. Empty for a hold
# no person's answer lifts, which asks nothing: one that waits on a system outside Muxxy, and one whose parts do
# its work. A hold for workflow access is lifted by the one need for the GitHub permission (for_scopes), which
# names every issue it holds: the issue offers nothing of its own while that need names it (SHARED_LIFTS).
# tests/planner/test_lifts.py fails a hold missing here.
LIFTS = {
    # Split it, or run it as one. At Assertive and YOLO Muxxy splits it itself first (auto_split.py).
    "size": "split_or_run",
    "gaps": "edit_issue",
    "access": "grant_github",
    "outside": "",
    # Read the issue, then Run as written.
    "reread": "read_then_run",
    "outsider": "read_then_run",
    # Edit the issue to name its repo. One a plan found in another repo asks for the goal's repos instead
    # (lifted_by), since only that hold is lifted by a change of them.
    "no_repo": "edit_issue",
    "copy": "remove_or_run",
    # Add to plan, or plan again.
    "after_plan": "plan_or_run",
    "split": "",
    "by_plan": "",
    # Work only a person can do: the place it is done in, else the issue.
    "person": "do_step",
}
# The lifts one need answers for every issue the hold holds, asked once and naming them (for_scopes), and what
# an issue asks of its own when no such need names it: a refusal the connection's scopes do not explain is lifted by
# taking the workflow file out of the issue's Paths. Neither is Split or Run anyway, which the hold refuses.
SHARED_LIFTS = {"grant_github": "edit_issue"}
# What a held issue whose hold has no recorded kind offers: its page, where a person reads why.
UNKNOWN_LIFT = "open_issue"
# The buttons each lift draws, so no page offers an action the hold would refuse.
LIFT_BUTTONS = {
    "split_or_run": ("split", "run_anyway"),
    "edit_issue": ("open_issue",),
    "read_then_run": ("open_issue", "run_anyway"),
    "remove_or_run": ("remove_issue", "run_anyway"),
    # No plan, no start: an issue the approved plan does not cover runs only once a plan takes it in.
    "plan_or_run": ("replan",),
    # The place the step is done in first, when the plan named one: one click does it (person_steps.py).
    "do_step": ("open_fix", "step_done", "open_issue"),
    # The goal's Repos field first: a change there places the issue and plans the goal again (issue_repo.py).
    "choose_repo": ("goal_repos", "remove_issue", "open_issue"),
    "grant_github": (),
    "open_issue": ("open_issue",),
    "": (),
}
# What an issue's card offers when its failed task stopped larger than one run and Muxxy no longer splits it itself
# (auto_split.offers_split): a person's Split, whose parts run in the task's place.
OUTGROWN_BUTTONS = ("split",)
# The holds Muxxy lifts itself at Assertive and YOLO (aside.runs_anyway): an issue with gaps runs as it is, so its
# hold is not the person's there and is offered as no need. A large one is split first, and auto_split.py offers
# its Split and Run anyway again when that split is late, so its hold stays here.
LIFTED_WHEN_ASKING_NOBODY = ("gaps",)


def lifted_by(link: dict) -> str:
    """What lifts the issue's hold (LIFTS): empty when nothing holds it, or when no person's answer lifts it. An
    issue a plan found in another repo is lifted by a change of the goal's repos (issue_repo.ruled_out)."""
    if not link.get("held_reason"):
        return ""
    if splits.was_split(link):
        return ""
    if issue_repo.ruled_out(link):
        return "choose_repo"
    kind = failures.hold_of(link)
    return LIFTS[kind] if kind in LIFTS else UNKNOWN_LIFT


def own_lift(link: dict, shared: Collection[str] | None = None) -> str:
    """What the issue's own need offers to lift its hold: empty when no person's answer lifts it, or when a shared
    need answers it. shared: the refs a shared need names (for_scopes); None when unknown, and then a shared lift
    is taken as asked there."""
    lift = lifted_by(link)
    if lift in SHARED_LIFTS:
        return "" if shared is None or link.get("ref") in shared else SHARED_LIFTS[lift]
    return lift


# What a set-aside issue's button says, by what set it aside: what pressing it does, never "Try again", since most
# of them never ran. A task that ran and stopped runs again; any other hold runs the issue on its text as it is.
# What the button that runs a held issue as it is says, by why it is held: one name wherever it is drawn (the
# Board's card, the Set aside box, the hold's sentence in said.HELD). An issue its goal's approved plan does not
# cover has no such button: Plan again takes it in.
RUN_LABELS = {"size": "Run as one task", "copy": "Run it too"}
RUN_AS_WRITTEN = "Run as written"
SET_ASIDE_RAN = "Run again"


def run_label(kind: str | None) -> str:
    """The label of the button that runs a held issue as it is, from its hold's kind (RUN_LABELS)."""
    return RUN_LABELS.get(str(kind or ""), RUN_AS_WRITTEN)


def set_aside_button(row: dict) -> str:
    """The label of a set-aside issue's button: Run again for a task that stopped, else its hold's run_label."""
    if row.get("task_id"):
        return SET_ASIDE_RAN
    return run_label(row.get("held_kind"))


def held_view(link: dict, outgrown: bool = False) -> dict:
    """What an issue's card draws for its hold: its kind (failures.HOLDS), what lifts it (LIFTS) with the buttons
    that does (LIFT_BUTTONS), and the hold in one served sentence, the recorded reason whole under `raw`. outgrown:
    its failed task stopped larger than one run and Muxxy no longer splits it (auto_split.offers_split), so with
    no hold of its own the card offers Split (OUTGROWN_BUTTONS)."""
    held = bool(link.get("held_reason"))
    kind = failures.hold_of(link) if held else ""
    lift = lifted_by(link)
    buttons = LIFT_BUTTONS.get(lift, ()) if lift else (OUTGROWN_BUTTONS if outgrown else ())
    return {
        "held_kind": kind or None,
        "lifted_by": lift or None,
        "held_buttons": list(buttons),
        # What its run_anyway button says (RUN_LABELS).
        "run_label": run_label(kind) if held else None,
        "held_said": plain_words.held_served(link.get("held_reason"), kind) if held else None,
        # Where a person's step is done, as System health's setup card draws it (health/destination.py).
        "held_fix": destination.button(link.get("held_fix_at")) if kind == person_steps.HOLD else None,
    }


def lifts_itself(goal: dict, link: dict | None) -> bool:
    """Whether Muxxy lifts what holds this issue by itself at the goal's autonomy, so no button offers it. A
    watching goal's issue that waits for a plan is planned by an intake at every level (intake.py): the
    intake's plan is what asks its owner."""
    hold = failures.hold_of(link or {})
    if link and hold == "after_plan" and intake.takes_in(goal):
        return True
    return bool(link) and aside.asks_nobody(goal) and hold in LIFTED_WHEN_ASKING_NOBODY


def actionable(
    needs: list[dict],
    goal: dict,
    links: list[dict],
    tasks: list[dict],
    suggestion: dict | None = None,
    plan: dict | None = None,
    *,
    shared: Collection[str] | None = None,
) -> list[dict]:
    """Each need with what resolves it, checked against the goal's records: the action the page offers, and
    the task it acts on. Every need gets one. An action the records do not support (a merge of a task with no
    pull request ready, a plan approval on a goal not planning) becomes the nearest one they do, so the page
    never offers a button that cannot work, and never a need with no way to act on it.

    A plan is offered for approval only when it can be approved. One that cannot (plan: the goal's latest, with
    why in `invalid`) is offered to be planned again, so an Approve button never sits under a sentence asking
    for something else. While a planning task is writing a new version, a need about the plan is dropped: the
    version it speaks of is being replaced, and nothing about it is the operator's.

    A held issue gets the one action that lifts its hold (LIFTS), or no need when nothing a person does lifts it.
    shared: the refs of the issues a need of their own kind answers once, such as the GitHub permission."""
    by_ref = {link["ref"]: link for link in links}
    by_id = {task["id"]: task for task in tasks}
    planning = plan_pass.planning(goal)
    # An intake whose run is starting has no plan of its own yet: the newest is the one approved before it.
    replanning = planning and (bool(goal.get("plan_task_id")) or intake.starting(goal, plan))
    of_plan = (
        "fix_plan"
        if planning and (plan or {}).get("invalid")
        else ("answer_plan" if planning and plans.guard_gaps(plan) else "approve_plan")
    )
    out = []
    for need in needs:
        link = by_ref.get(need.get("ref") or "")
        # A split issue's parts run in its place and it closes itself: nothing about it is the operator's.
        if link and splits.is_replaced(link) and not need.get("action") == "accept_fix":
            continue
        task = by_id.get((link or {}).get("task_id") or "")
        wanted = need.get("action") if need.get("action") in ACTIONS else ""
        pr = (task or {}).get("pr_url") or ""
        status = (task or {}).get("status")
        if wanted == "accept_fix" and suggestion:
            action = "accept_fix"
        elif task and pr and failures.review_passed(task):
            # Its review passed at its pull request's current commit, whatever its loop stopped on after: the need is
            # the merge the Task Manager asks for. A Merge resolves a conflict first.
            action = "merge"
        elif task and pr and status == "review_unresolved" and not failures.left_findings(task):
            # Its review loop stopped on a cause that left no review's findings, such as a check that stopped or a
            # review that gave no verdict: the action is the one that lifts its cause, as a failed task's is. A stop
            # Muxxy waits out asks nothing.
            action = after_failure(task)
            if not action:
                continue
        elif task and pr and status == "review_unresolved":
            action = "settle_review"
        elif task and pr and status == "ready":
            action = "merge"
        elif task and status == "failed":
            # From what lifts its cause, never from its status alone: a cause Muxxy waits out asks nothing.
            action = after_failure(task)
            if not action:
                continue
        elif not task and link and failures.system_of(link):
            # It waits on a system outside Muxxy, which no answer of a person's lifts.
            continue
        elif not task and lifts_itself(goal, link):
            # Muxxy runs it as it is at this autonomy: deciding that is not the person's.
            continue
        elif not task and link and link.get("held_reason") and not splits.was_split(link):
            # The one action that lifts what holds it. A hold no answer of a person's lifts asks nothing, and
            # one a shared need lifts is asked there, once (for_scopes).
            action = own_lift(link, shared)
            if not action:
                continue
        elif wanted == "approve_plan" and planning:
            action = of_plan
        elif wanted == "merge" and task and pr and task.get("status") in ("ready", "review_unresolved"):
            action = "merge"
        elif wanted in ("merge", "review") and task and pr:
            action = "review"
        elif wanted == "raise_budget":
            action = "raise_budget"
        elif task:
            action = "open_task"
        elif link:
            action = "open_issue"
        elif planning:
            action = of_plan
        else:
            action = "raise_budget" if goal["status"] == "budget_exhausted" else "open_issue"
        # Stop watching is offered only while the goal watches: once it stopped, raising is the one step left.
        if action == "raise_budget" and goal["status"] == "budget_exhausted" and watch.watching(goal):
            action = WATCH_BUDGET
        # Nor while a second model is checking this version: its findings may change the plan. Nor while an
        # approval is creating the plan's tasks: it was asked for already.
        busy = (plan or {}).get("reviewing") or (plan or {}).get("approving")
        if (replanning or busy) and action in ("approve_plan", "fix_plan", "answer_plan"):
            continue
        out.append(
            {
                "what": need.get("what") or "",
                "ref": (link or {}).get("ref") or "",
                "action": action,
                "task_id": (task or {}).get("id") or "",
                "pr_url": pr,
                **(_fix_facts(suggestion) if action == "accept_fix" and suggestion else {}),
            }
        )
    # A fix waiting to be accepted is always asked about, whatever the model wrote.
    if suggestion and not any(n["action"] == "accept_fix" for n in out):
        out.insert(
            0,
            {
                "what": "I drafted a fix for the plan. Accept it?",
                "ref": "",
                "action": "accept_fix",
                "task_id": "",
                "pr_url": "",
                **_fix_facts(suggestion),
            },
        )
    return out


def _usd(amount: object) -> str:
    """Dollars as a person says them: $62, $3.50."""
    text = f"{float(amount):.2f}"
    return "$" + (text[:-3] if text.endswith(".00") else text)


def _older(version: object, current: object) -> bool:
    """Whether a version is older than the current one."""
    try:
        return int(version) < int(current)  # type: ignore[call-overload]
    except (TypeError, ValueError):
        return False


def _count(n: int, word: str) -> str:
    return f"{n} {word}{'' if n == 1 else 's'}"


def _collecting(step: dict | None, written: str) -> str | None:
    """What Muxxy does with an ended planning run before the plan is saved (planning.step), for the Plan tab;
    None when nothing is under way. written: the sentence for a run that finished its plan. A run that failed,
    was canceled or stopped at a limit has ended without finishing it."""
    if not step:
        return None
    if not step.get("wrote", True):
        written = "The planner task has ended."
    if step.get("step") == "sizing":
        of = _count(int(step.get("of") or 0), "task")
        return f"{written} Muxxy has checked the size of {step.get('sized', 0)} of its {of}."
    if step.get("step") == "writing":
        return f"{written} Muxxy is rewriting it in plain words."
    return f"{written} Muxxy is reading its tasks."


def plan_decision(
    goal: dict,
    plan: dict | None,
    glance: dict | None = None,
    suggestion: dict | None = None,
    planning_usd: object = None,
    review: dict | None = None,
    review_usd: object = None,
    choosing: bool = False,
    yolo_stop: str | None = None,
    step: dict | None = None,
) -> dict:
    """The plan's decision (_decision), with what a page draws around it, so no page works any of it out from
    the goal's status, its autonomy or the review's findings:

        planning       whether the plan is still being decided: the goal is planning
        findings       the review's finding ids as a page groups them: blocking (open and serious), advice (open,
                       only advice) and fixed (fixed or revised)
        review_first   whether the review still asks something (it runs, or left a problem open), so a page
                       shows it before the tasks
        review_button  the review section's own button, {action, label}, or None: offered while the goal plans
                       and no review of this version is running or has finished
        review_again   {says, action, label} when the review of this version did not finish and the plan can
                       be approved, said in the decision's box with the button that runs it again; else None
        note           while the planner drafts, what happens next at the goal's autonomy, in a sentence
        starts         when the plan's first stage starts, as its list of stages says it

    An approved plan of a goal at work under it, or of a goal that only planned, offers Plan again
    (goal_moves.replannable, the rule its route checks): Muxxy plans again by itself only while a goal is planning
    (yolo.py), so that step is always the owner's."""
    decision = _decision(goal, plan, glance, suggestion, planning_usd, review, review_usd, choosing, yolo_stop, step)
    return {**decision, **_around(goal, plan, review, review_usd, planning_usd, decision)}


def _drafting_note(goal: dict, plan: dict | None) -> str:
    """While the planner drafts: what stays on the page, and what happens once the plan is ready at the goal's
    autonomy (a YOLO goal approves its own plan, and plans again by itself when a version had problems). A
    watching goal's intake (intake.py) holds only its new issues: the goal's other tasks keep starting."""
    yolo = goal.get("autonomy") == "yolo"
    if plan is None:
        shown = ""
    elif yolo and plan.get("invalid"):
        shown = f"Version {plan.get('version')} had problems, so Muxxy is planning again. "
    else:
        shown = f"Version {plan.get('version')} stays below until the new one is ready. The new one then shows here by itself. "
    if intake.takes_in(goal) and goal.get("intake_at"):
        then = "Muxxy approves this plan itself." if yolo else "They start once you approve it."
        return shown + f"New issues wait for this plan. {then} The goal's other tasks keep running."
    if yolo:
        return shown + (
            "Muxxy approves the plan itself and starts its tasks. It stops only at the budget, or at a serious "
            "problem it cannot fix."
        )
    return shown + (
        "No task starts until you approve a plan." if plan is not None else "No task starts until you approve its plan."
    )


def _first_stage_starts(goal: dict) -> str:
    """When the tasks of a plan's first stage start, for the line beside that stage: a YOLO goal's plan is
    approved by Muxxy, so nothing there waits on the person. Empty once the goal is no longer planning."""
    if not plan_pass.planning(goal):
        # The plan is decided, or never will be: no stage waits on an approval.
        return ""
    if goal.get("autonomy") == "yolo" and yolo.allowed():
        return "starts once Muxxy has approved the plan"
    return "can start as soon as you approve"


def _around(
    goal: dict, plan: dict | None, review: dict | None, review_usd: object, planning_usd: object, decision: dict
) -> dict:
    """What a page draws beside the decision's sentence and buttons (plan_decision)."""
    planning = plan_pass.planning(goal)
    findings = (review or {}).get("findings") or []
    grouped = {
        "blocking": [f.get("id") for f in findings if f.get("status") == "open" and f.get("severity") == "blocking"],
        "advice": [f.get("id") for f in findings if f.get("status") == "open" and f.get("severity") == "advice"],
        "fixed": [f.get("id") for f in findings if f.get("status") in ("fixed", "revised")],
    }
    state = (review or {}).get("state")
    this_version = review is not None and plan is not None and review.get("version") == plan.get("version")
    up_to = f" (up to {_usd(review_usd)})" if review_usd is not None else ""
    review_button = None
    if (
        planning
        and plan is not None
        and not intake.starting(goal, plan)
        and state != "running"
        and (not this_version or state in ("failed", "canceled"))
    ):
        review_button = {
            "action": "review_plan",
            "label": f"{'Review again' if this_version else 'Review this plan'}{up_to}",
        }
    approves = any(b["action"] == "approve_plan" for b in decision.get("buttons") or [])
    if any(b["action"] == "review_plan" for b in decision.get("buttons") or []):
        # The decision offers the review itself: it is drawn once.
        review_button = None
    review_again = None
    if planning and approves and review_button and this_version and state in ("failed", "canceled"):
        review_again = {
            "says": "The plan review did not finish, so this plan has not been reviewed.",
            "action": "review_plan",
            "label": f"Review again{up_to}",
        }
    around: dict = {
        "planning": planning,
        "findings": grouped,
        "review_first": state == "running" or bool(((review or {}).get("counts") or {}).get("open")),
        "review_button": review_button,
        "review_again": review_again,
        "note": _drafting_note(goal, plan) if planning and goal.get("plan_task_id") else "",
        "starts": _first_stage_starts(goal),
    }
    # A goal at work under its approved plan, or one that only planned, offers Plan again. One with an open intake
    # (intake.py) is at work too, and its intake's plan asks as any plan in the making does.
    if goal_moves.replannable(goal) and plan is not None and not planning:
        again = f" (up to {_usd(planning_usd)})" if planning_usd is not None else ""
        around["buttons"] = [{"action": "replan", "label": f"Plan again{again}"}]
    return around


def _decision(
    goal: dict,
    plan: dict | None,
    glance: dict | None = None,
    suggestion: dict | None = None,
    planning_usd: object = None,
    review: dict | None = None,
    review_usd: object = None,
    choosing: bool = False,
    yolo_stop: str | None = None,
    step: dict | None = None,
) -> dict:
    """The plan's state and the one thing it asks of the operator now, from the goal's records: what the Plan
    page's decision bar says, in two sentences at most, and its buttons, the recommended one first.

    Each button is an action the page performs and a label that names it; one that spends says the most it
    may spend. A state that asks nothing has no buttons. The page draws this and decides nothing itself, so
    it cannot disagree with what `for_goal` lists as needing the operator.

    glance: the plan's figures (plan_view.glance). planning_usd: the spend limit of one planning run. review:
    the plan's adversarial review (plan_review.current), when it has one. review_usd: the spend limit of one
    review, named on the button that runs another after a canceled one.

    choosing: planning waits for the goal's owner to choose issues (ready.py).

    step: what Muxxy is doing with the planning run once it ended, before the plan is saved (planning.step).

    yolo_stop: why the planner may start no planning run of its own on a yolo goal now (planning_spend.refusal).
    A plan that needs one is `stopped`: it waits for its owner, and nothing is at work on it. `waiting` is only a
    planner task that has not started yet, which Muxxy is at work on.

    While a review runs the decision has a link (Approve now): a way through that is not the recommended
    course. The console draws it as a plain button beside the others, never the filled one."""
    if plan is not None and plan.get("approving") and plan_pass.planning(goal):
        # An approval is running: it writes each new task, which takes minutes. Nothing is asked meanwhile, so
        # no button is offered that would be refused.
        made, drafts = len(plan.get("created") or {}), len(plan.get("drafts") or [])
        progress = f" Creating its tasks: {made} of {drafts} so far." if drafts else ""
        return {"state": "approving", "says": f"Starting the goal.{progress}", "buttons": []}
    again = f" (up to {_usd(planning_usd)})" if planning_usd is not None else ""
    replan = {"action": "replan", "label": f"Plan again{again}"}
    drafting = bool(goal.get("plan_task_id"))
    if plan is None:
        if drafting:
            says = _collecting(step, "The plan is written.") or "The planner task is writing the plan."
            return {"state": "drafting", "says": says, "buttons": []}
        if choosing:
            # The Plan page draws the goal's own button for this (choose_issues) beside the sentence.
            return {
                "state": "choosing",
                "says": "Some issues aren't ready. Planning starts after you choose which of them to include.",
                "buttons": [],
            }
        if plan_pass.planning(goal) and not goal.get("plan_task_id"):
            # Its planning task could not start; the planner starts it on its next pass (plan_pass.py).
            return {
                "state": "waiting",
                "says": "Muxxy is starting the planner task. The plan appears here once it is written.",
                "buttons": [],
            }
        if plan_pass.planning(goal):
            # Planning was asked for, and its task has not started yet: it waits its turn, for a sandbox say.
            return {
                "state": "waiting",
                "says": "The planner task is waiting its turn to run. The plan appears here once it is written.",
                "buttons": [],
            }
        return {"state": "none", "says": "This goal has no plan.", "buttons": []}
    if intake.starting(goal, plan):
        # The newest plan is the one approved before the intake opened: nothing about it is asked again.
        return {
            "state": "waiting",
            "says": "Muxxy is starting the planner task for the new issues. Their plan shows here once the planner writes it.",
            "buttons": [],
        }
    tasks = len(plan.get("drafts") or [])
    if not plan_pass.planning(goal):
        # A goal canceled or paused while it was planning never had its plan approved, and the page said it had.
        if goal["status"] in ("canceled", "paused") and not goal.get("plan_approved_at"):
            ended = "was canceled" if goal["status"] == "canceled" else "has not started"
            return {"state": "not_approved", "says": f"This plan was not approved: the goal {ended}.", "buttons": []}
        added = f" Its {_count(tasks, 'task')} {'is' if tasks == 1 else 'are'} now part of the goal." if tasks else ""
        return {"state": "approved", "says": f"This plan is approved.{added}", "buttons": []}
    if drafting:
        says = _collecting(step, "The new version is written.")
        return {
            "state": "improving",
            "says": says or f"The planner is revising the plan. It has {_count(tasks, 'task')} so far.",
            "buttons": [],
        }
    if plan_pass.planning(goal) and not plan.get("invalid") and not plan.get("stopped_at") and plans.guard_gaps(plan):
        # Asked at every autonomy, YOLO too: Muxxy takes no step on the plan until a person answers.
        return {
            "state": "asks",
            "says": "A planned task would remove or loosen a check, a limit or a review. Answer its question "
            "below: no task starts until you do.",
            "buttons": [],
        }
    if review and review.get("state") == "running" and review.get("version") == plan.get("version"):
        # Waiting is the recommended course, so no button is offered while the reviewer reads.
        return {
            "state": "improving",
            "says": "A second model is checking the plan for problems.",
            "buttons": [],
            "link": {"action": "approve_plan", "label": "Approve now"},
        }
    if plan.get("review_due"):
        # The version was just saved and its review starts at the next sweep: nothing is asked in between.
        return {
            "state": "improving",
            "says": "A second model is about to check this version of the plan for problems.",
            "buttons": [],
            "link": {"action": "approve_plan", "label": "Approve now"},
        }
    if suggestion:
        gaps = len(suggestion.get("fixes") or [])
        return {
            "state": "fix_waiting",
            "says": f"The planner drafted a fix for {_count(gaps, 'gap')} in this plan.",
            "buttons": [
                {"action": "accept_fix", "label": "Accept the fix"},
                {"action": "dismiss_fix", "label": "Keep the plan as it is"},
            ],
        }
    if yolo_stop and goal.get("autonomy") == "yolo" and (plan.get("invalid") or plan.get("stopped_at")):
        # The plan needs another planning run, and YOLO may start none: it waits for its owner.
        stop = yolo.spend_stop(yolo_stop)
        return {"state": "stopped", "says": stop, "buttons": [replan], "yolo_stop": stop}
    if plan.get("stopped_at"):
        return {
            "state": "incomplete",
            "says": f"Planning stopped at its {plan['stopped_at']} limit with {_count(tasks, 'task')} drafted.",
            "buttons": [{"action": "replan", "label": f"Carry on planning{again}"}],
        }
    if plan.get("invalid"):
        # Two sentences at most: how many problems when there are several, and the first in a person's words.
        reasons = invalid_said(goal, plan)
        many = f": it has {_count(len(reasons), 'problem')}" if len(reasons) > 1 else ""
        return {
            "state": "cannot_approve",
            "says": f"This plan can't be approved yet{many}. {reasons[0]}",
            "buttons": [replan],
        }
    # A review canceled on an older version leaves the current one unchecked: offer another.
    rereview = []
    if review and review.get("state") == "canceled" and _older(review.get("version"), plan.get("version")):
        label = f"Review again (up to {_usd(review_usd)})" if review_usd is not None else "Review again"
        rereview = [{"action": "review_plan", "label": label}]
    figures = glance or {}
    repos = len(figures.get("repos") or [])
    spend = figures.get("may_spend_usd")
    still = [
        f for f in (review or {}).get("findings") or [] if f.get("status") == "open" and f.get("severity") == "blocking"
    ]
    if still:
        n = len(still)
        # The sentence says what the plan may spend; an amount on the button read as the goal's limit.
        approve_open = {"action": "approve_plan", "label": f"Approve with {n} open"}
        if yolo_stop and goal.get("autonomy") == "yolo":
            # YOLO may start no planning run, so it takes no step: Plan again leads, and it is bounded
            # (yolo.stopped). Approving with the problems open stays the owner's to choose, as at every autonomy.
            stop = yolo.spend_stop(yolo_stop)
            return {"state": "stopped", "says": stop, "buttons": [replan, approve_open], "yolo_stop": stop}
        # The review left problems the planner did not settle: the decision is about those, said in full only
        # when there is one. Having the planner fix them is the recommended step, and approving stays open.
        found = (review.get("counts") or {}).get("found") or len(still)
        says = (
            f"The review found {_count(found, 'problem')}. {n} serious {'one is' if n == 1 else 'ones are'} still open."
        )
        first = str(still[0].get("says") or "").strip()
        if n == 1 and first and len(says) + len(first) < 270:
            says += f" {first}"
        return {
            "state": "ready",
            "says": says,
            "buttons": [
                {"action": "fix_findings", "label": f"{'Fix it' if n == 1 else f'Fix all {n}'}{again}"},
                approve_open,
                *rereview,
            ],
        }
    says = f"{_count(tasks, 'task')} in {_count(repos, 'repo')}." if repos else f"{_count(tasks, 'task')}."
    if plan.get("review_unfinished") and plan_pass.planning(goal):
        # The goal has its plans reviewed and this version was not: its review did not start, failed or was
        # canceled. Reviewing it is the recommended step, and approving it unreviewed stays open.
        this = review if review and review.get("version") == plan.get("version") else None
        how = "start" if this is None or not this.get("started", True) else "finish"
        label = f"Review the plan (up to {_usd(review_usd)})" if review_usd is not None else "Review the plan"
        return {
            "state": "ready",
            "says": f"{says} Its review did not {how}, so no second model has checked this plan.",
            "buttons": [
                {"action": "review_plan", "label": label},
                {"action": "approve_plan", "label": "Approve without a review"},
                replan,
            ],
            "unreviewed": True,
        }
    approve = "Approve and start"
    buttons = [replan]
    if spend is not None and float(spend) > 0:
        budget = figures.get("budget_usd")
        if budget is not None and float(spend) > float(budget):
            # A budget is a hard cap: the plan may need more than the goal can spend. The operator should know
            # before approving that work stops there, and the button names what approving can spend, the budget.
            says += f" Running all of them may spend up to {_usd(spend)}, more than your {_usd(budget)} budget."
            buttons = [{"action": "raise_budget", "label": "Raise the budget"}, replan]
        else:
            of_budget = f" of your {_usd(budget)} budget" if budget is not None else ""
            says += f" Running them may spend up to {_usd(spend)}{of_budget}."
    return {
        "state": "ready",
        "says": says,
        "buttons": [{"action": "approve_plan", "label": approve}, *rereview, *buttons],
    }


# The most actions one goal is given at once, for a page that lists many goals.
MAX_FOR_GOAL = 3


def for_goal(
    goal: dict,
    links: list[dict],
    tasks: list[dict],
    plan: dict | None = None,
    suggestion: dict | None = None,
    most: int = MAX_FOR_GOAL,
    bases: list[dict] | None = None,
    missing: list[str] | None = None,
    awaited: list[dict] | None = None,
    startable: bool = True,
    *,
    now: datetime | None = None,
    limits: list[dict] | None = None,
) -> list[dict]:
    """What the goal needs from the operator now, from its records alone, each as the action a page offers:
    most urgent first, `MAX_FOR_GOAL` at most. No model has a say, so a page that lists goals (the Overview)
    shows buttons that are true at the moment it is read, whenever its words were written.

    missing: the scopes in `github_user.SCOPE` that the connection the goal acts as lacks. Each is one need,
    asked at every autonomy level, and the goal's issues held for access it would give point to it.

    awaited: the goals this one waits for, each with its `title`, `status` and `holds` (start_after.standing).

    startable: whether Start on this waiting goal would find something to plan (start_after.startable). Start now
    is offered only then: a start that finds nothing is refused.

    now: the time of the read, which decides how long the goal has stood still (stuck_issues).

    limits: the repos whose time limit this goal's operator is asked to have raised (check_limits.for_goal), each as
    its need.

    Each is what `actionable` answers, with the goal it is about (`goal_id`) and that goal's label, which
    splitting a held issue needs."""
    wanted: list[dict] = []
    # Stopped by its budget, or past it and still running: either way the budget is the operator's to raise.
    if goal["status"] == "budget_exhausted" or goal.get("budget_state") in ("blocked", "over"):
        wanted.append({"what": "", "ref": "", "action": "raise_budget"})
    if plan_pass.planning(goal) and plan is not None:
        # `actionable` turns this into the plan's fix when it cannot be approved, and drops it while the
        # planner writes a new version.
        wanted.append({"what": "", "ref": "", "action": "approve_plan"})
    by_id = {task["id"]: task for task in tasks}
    held = []
    # The issues held for the workflow permission, which the connection lacks: the one need for it answers them.
    for_scope = [
        link["ref"]
        for link in links
        if github_user.WORKFLOW_SCOPE in (missing or [])
        and link.get("state") == "open"
        and not link.get("task_id")
        and link.get("held_kind") == "access"
    ]
    # What the goal set aside is asked about only when it got nothing done (aside.py).
    asks_all = goal["status"] == "active" and aside.nothing_done(links)
    for link in links:
        if link.get("state") != "open" or splits.is_replaced(link):
            continue
        task = by_id.get(link.get("task_id") or "")
        if link.get("set_aside"):
            if asks_all and task is not None:
                wanted.append({"what": "", "ref": link["ref"], "action": "open_task"})
            elif asks_all:
                held.append({"what": "", "ref": link["ref"], "action": "open_issue"})
            continue
        if task is None:
            if failures.system_of(link):
                # Held for a system outside Muxxy that did not answer (sweep.py): nobody's to decide.
                continue
            if link["ref"] in for_scope or lifts_itself(goal, link):
                continue
            if link.get("held_reason") and not splits.was_split(link) and not own_lift(link, for_scope):
                # Nothing the issue itself offers lifts its hold: it waits on a system, or on the one need for
                # the GitHub permission.
                continue
            if (link.get("held_reason") or link.get("refused_reason")) and not splits.was_split(link):
                held.append({"what": "", "ref": link["ref"], "action": "open_issue"})
            continue
        if waits_on_operator(task, bool(goal.get("auto_merge"))):
            wanted.append({"what": "", "ref": link["ref"], "action": "open_task"})
    found = actionable([*wanted, *held], goal, links, tasks, suggestion, plan, shared=for_scope)
    # The person asked for a plan only: its tasks are written, and nothing is built until they press Build this
    # plan. A YOLO goal waits for it too, since building is what its owner chose not to do yet.
    if goal_moves.planned_only(goal):
        found.insert(0, {"what": "", "ref": "", "action": "build_plan", "task_id": "", "pr_url": ""})
    # A waiting goal whose awaited goal stopped: it would wait on a goal that is not moving. It may start now when
    # its start finds something to plan. Otherwise the step is the stopped goal's, and the need opens that goal.
    if stuck := stuck_awaited(goal, awaited or []):
        start = {"what": waits_said(goal, stuck, startable), "ref": "", "task_id": "", "pr_url": ""}
        found.insert(
            0, {**start, "action": "resume"} if startable else {**start, "action": AWAITED, "awaited_id": stuck["id"]}
        )
    # Muxxy asked a model for the goal's repos and none of the owner's listed repos fit (repo_pick.py).
    if (
        not goal.get("repos")
        and goal.get("repo_reasons") == {}
        and (plan_pass.planning(goal) or goal["status"] in ("active", "paused"))
    ):
        found.insert(0, {"what": "", "ref": "", "action": "no_repo_found", "task_id": "", "pr_url": ""})
    # One decision on a plan at a time: while the planner's fix waits, approving would approve the plan
    # without it. The fix is decided first, and the approval is offered on the version that follows.
    if any(need["action"] == "accept_fix" for need in found):
        found = [need for need in found if need["action"] != "approve_plan"]
    # Issues in another status than their project asks for: one question for them all (ready.py). A yolo goal
    # goes on without them and asks nobody.
    undecided = ready.undecided(links) if goal.get("autonomy") != yolo.YOLO else []
    if undecided:
        choose = {"what": statuses_said(undecided, goal, plan), "ref": "", "action": "choose_issues"}
        found.insert(0, {**choose, "task_id": "", "pr_url": ""})
    # A connection lacking a scope Muxxy asks for: one need for each, whatever the goal's autonomy.
    found = for_scopes(missing or [], for_scope, goal) + found
    # A base branch that fails its checks, which this goal's operator is asked to have fixed (base_fix.py).
    found += for_bases(bases or [])
    # A repo's time limit that is too low for a check, listed once for the repo (check_limits.py).
    found += limits or []
    # Open issues that nothing moves on, in a goal that asks nothing: Muxxy has no next step for them.
    if stuck := stuck_issues(goal, links, tasks, found, plan, now or datetime.now(UTC)):
        found.append(stuck_need(stuck, tasks))
    by_ref = {link["ref"]: link for link in links}
    return [
        {
            **need,
            # What the button beside it is for, said from the records: a button is never shown bare.
            "what": said(need, goal, by_ref.get(need["ref"]), by_id.get(need["task_id"]), plan),
            "asks": asks(need, goal, by_id.get(need["task_id"])),
            "title": _title(by_ref.get(need["ref"]), by_id.get(need["task_id"]))
            or ("GitHub permission" if need["action"] == "grant_github" else ""),
            "since": ((by_id.get(need["task_id"]) or {}).get("standing") or {}).get("since") or "",
            "goal_id": goal["id"],
            "label": goal.get("label") or "",
        }
        for need in found[:most]
    ]


# The states of an awaited goal that hold a waiting goal up with no end in sight, and how each is said.
STUCK_AWAITED = {"stalled": "stalled", "paused": "paused", "budget_exhausted": "out of budget"}
# The need of a waiting goal whose awaited goal stopped, when its Start would find nothing to plan: its button opens
# the goal that stopped (`awaited_id`), whose page offers that goal's own step.
AWAITED = "awaited_stopped"


def stuck_awaited(goal: dict, awaited: list[dict]) -> dict | None:
    """The goal a waiting goal waits for that is stalled, paused or out of budget, or None. One that holds an issue
    the waiting goal waits to take comes first: its step is the one that lets that issue go."""
    if goal.get("status") != "paused" or not goal.get("start_after"):
        return None
    stuck = [other for other in awaited if other.get("status") in STUCK_AWAITED]
    return next((other for other in stuck if other.get("holds")), next(iter(stuck), None))


def waits_said(goal: dict, other: dict, startable: bool = True) -> str:
    """The sentence of a waiting goal's need when a goal it waits for stopped. startable: its Start would find
    something to plan, so the need is to start it now. Otherwise the sentence says why it has nothing to plan."""
    name = goal.get("title") or (goal.get("statement") or "")[:120] or goal["id"]
    their = other.get("title") or other["id"]
    state = STUCK_AWAITED[other["status"]]
    if startable:
        return f"{name} waits for {their}, which is {state}."
    if other.get("holds"):
        return (
            f"{name} waits to take issues that {their} holds, and {their} is {state}. "
            "Starting this goal now would find nothing to plan."
        )
    return (
        f"{name} waits for {their}, which is {state}. Other goals hold the issues this goal waits to take, so "
        "starting it now would find nothing to plan."
    )


# The need of an active goal that stands still: it has open issues, and none of its tasks runs or waits its turn,
# nothing in it is asked of a person, and nothing in it waits on a system or a cause Muxxy watches. Muxxy has no
# next step for those issues, which is its own fault, so each is logged as a defect and System health lists it.
STUCK = "stuck_goal"
# How long a goal stands still before its issues are stuck: longer than a sweep (sweep.py) or a Task Manager pass
# takes to give an issue its next step, so work between two steps is never called stuck.
STUCK_AFTER = timedelta(minutes=15)


def _moving(task: dict) -> bool:
    """Whether something moves the task on without a person: it runs or waits its turn, Muxxy waits out an outside
    system that caused its stop (failures.Read.lift), the Task Manager has its next step or has yet to look, or it
    waits on a system outside Muxxy. A wait for a change the run needs moves while the Task Manager still waits:
    once that wait went stale (rules.GOES_STALE), a person is asked or the task is set aside. A finished or set-aside
    task moves nothing, and one a person is asked about is in the goal's needs."""
    status = task.get("status")
    if status in FINISHED:
        return False
    if status in ("queued", *shown.LIVE):
        return True
    read = failures.of(task) if status == "failed" else None
    if read is not None and read.lift == failures.WAIT and not read.unmerged:
        return True
    standing = task.get("standing")
    if not standing or moves.behind(standing, task):
        return True
    owner, situation = str(standing.get("owner") or ""), str(standing.get("situation") or "")
    if situation == rules.SET_ASIDE or rules.over(owner, situation):
        return False
    return COUNTS_AS.get(owner) in ("moving", "outside")


def standing_still(
    goal: dict, links: list[dict], tasks: list[dict], found: list[dict], plan: dict | None
) -> list[dict]:
    """The goal's open issues when nothing in it moves, from its records alone; empty while anything does. found:
    the goal's needs, any of which is a person's step. An issue the goal goes on without (aside.py, ready.py) or
    whose parts do its work (splits.py) is not open work, and one a system outside Muxxy holds is waited on."""
    if not goal.get("id") or goal.get("status") != "active" or found:
        return []
    if goal.get("plan_task_id") or intake.starting(goal, plan) or any(_moving(task) for task in tasks):
        return []
    by_id = {task["id"]: task for task in tasks}
    still = []
    for link in links:
        if link.get("state") != "open" or link.get("set_aside") or ready.set_aside(link, goal):
            continue
        if splits.is_replaced(link):
            continue
        if not by_id.get(link.get("task_id") or ""):
            if failures.system_of(link):
                return []
            if splits.was_split(link):
                continue
        still.append(link)
    return still


def _at(value: object) -> datetime | None:
    """A recorded time, or None when there is none."""
    try:
        found = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except ValueError:
        return None
    return found if found.tzinfo else found.replace(tzinfo=UTC)


def last_change(goal: dict, links: list[dict], tasks: list[dict]) -> datetime | None:
    """When the goal's records last changed: the goal, a task's status, or an issue joining. None with no times."""
    times = [_at(goal.get("updated_at")), *(_at(link.get("first_seen_at")) for link in links)]
    times += [_at(task.get("status_changed_at") or task.get("updated_at")) for task in tasks]
    known = [at for at in times if at is not None]
    return max(known) if known else None


class StandingStill:
    """When this process first found each goal standing still, and which of its stuck issues it logged. A change
    such as Run anyway lifts an issue's hold with no time recorded, and the next sweep gives it its task: the
    first sight counts as a change, so that wait is never called stuck."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._since: dict[str, datetime] = {}
        self._logged: dict[str, set[str]] = {}

    def stuck(self, goal_id: str, still: list[dict], changed: datetime | None, now: datetime) -> list[dict]:
        """The issues stuck now, once the goal has stood still STUCK_AFTER since it was first found so and since its
        records last changed, and empty before. A goal with no recorded time is never stuck. Each stuck issue is
        logged once while its goal stands still, and again if it stands still again after moving."""
        with self._lock:
            if not still:
                self._since.pop(goal_id, None)
                self._logged.pop(goal_id, None)
                return []
            since = self._since.setdefault(goal_id, now)
            if changed is None or now - max(since, changed) < STUCK_AFTER:
                return []
            logged = self._logged.setdefault(goal_id, set())
            new = [link["ref"] for link in still if link["ref"] not in logged]
            logged.update(new)
        for ref in new:
            log.error(
                "issue %s of goal %s is stuck: nothing in the goal is running, queued, asked of a person or waited on",
                ref,
                goal_id,
                extra={"problem": "defect"},
            )
        return still


_still = StandingStill()


def stuck_issues(
    goal: dict, links: list[dict], tasks: list[dict], found: list[dict], plan: dict | None, now: datetime
) -> list[dict]:
    """The goal's stuck issues (standing_still), once it has stood still STUCK_AFTER; each is logged once."""
    still = standing_still(goal, links, tasks, found, plan)
    return _still.stuck(str(goal.get("id") or ""), still, last_change(goal, links, tasks), now)


def stuck_need(stuck: list[dict], tasks: list[dict]) -> dict:
    """The need that names each stuck issue, with every one's ref under `issues`. Its button shows the goal's
    issues, where each offers what moves it."""
    by_id = {task["id"]: task for task in tasks}
    names = [_title(link, by_id.get(link.get("task_id") or "")) or link["ref"] for link in stuck]
    return {
        "what": stuck_said(names),
        "ref": "",
        "action": STUCK,
        "task_id": "",
        "pr_url": "",
        "issues": [link["ref"] for link in stuck],
    }


def stuck_said(names: list[str]) -> str:
    """The stuck goal's sentence, naming each stuck issue."""
    which = " and ".join([", ".join(names[:-1]), names[-1]] if len(names) > 1 else names) or "its open issues"
    return f"This goal is stuck: Muxxy has no next step for {which}. Muxxy logged this as its own error."


def for_scopes(missing: list[str], held: list[str], goal: dict) -> list[dict]:
    """One need for each scope the connection lacks, from the scopes (`github_user.missing_scopes`) and the refs
    of the goal's issues held for the permission. Its button opens GitHub's approval page. `signature` names
    the connection and the scope, so the same need of a person's several goals is one (needs.gather_both)."""
    who = goal.get("acts_as") or ""
    found = []
    for scope in missing:
        issues = list(held) if scope == github_user.WORKFLOW_SCOPE else []
        found.append(
            {
                "what": scope_said(scope, len(issues)),
                "ref": "",
                "action": "grant_github",
                "task_id": "",
                "pr_url": "",
                "scope": scope,
                "issues": issues,
                "signature": f"github_scope:{who}:{scope}",
            }
        )
    return found


def for_new_goal(paths: dict[str, list[str]], missing: list[str], who: str) -> list[dict]:
    """The needs of a goal not yet saved, from the Paths of its issues (ref to paths) and the scopes its owner's
    connection lacks. An issue whose Paths name a workflow file asks for the workflow permission before the goal
    starts, as `for_scopes` does for a saved goal: one need, naming those issues. None when the scope is there."""
    if github_user.WORKFLOW_SCOPE not in missing:
        return []
    held = [ref for ref, found in paths.items() if code_hosts.workflow_files(found)]
    if not held:
        return []
    [need] = for_scopes([github_user.WORKFLOW_SCOPE], held, {"acts_as": who})
    return [
        {
            **need,
            "asks": ASKS["grant_github"],
            "title": "GitHub permission",
            "since": "",
            "goal_id": "",
            "label": "",
        }
    ]


def scope_said(scope: str, held: int = 0) -> str:
    """The sentence of the need for a GitHub permission, counting the issues held until it is given (held). A
    saved goal, a goal not yet saved and a person's several goals merged into one need say it the same way."""
    said = f"Muxxy needs one more GitHub permission: {github_user.SCOPE_SAYS.get(scope, scope)}"
    if not held:
        return said
    one = held == 1
    return f"{said}. {_count(held, 'issue')} change{'s' if one else ''} a workflow file and wait{'s' if one else ''} for it"


def statuses_said(links: list[dict], goal: dict, plan: dict | None) -> str:
    """One sentence or two on the issues that wait for a status, from their links (ready.undecided)."""
    needs = sorted({str(link["awaits_status"]) for link in links})
    one = len(links) == 1
    found = f"{_count(len(links), 'issue')} {'is' if one else 'are'}n't in {' or '.join(needs)}."
    ask = "Choose whether to include it anyway" if one else "Choose which of them to include anyway"
    if plan_pass.planning(goal) and plan is None and not goal.get("plan_task_id"):
        return f"{found} {ask}. Planning starts after you choose."
    return f"{found} {ask}."


def _host_facts(base: dict) -> dict:
    """For a base that fails the code host's checks: that they can be rerun, the first one's page, and whether a fix
    task can help (fixable): false when every check that fails there stopped where the code is not to blame, so its
    button is not offered (base_fix.for_a_task, which the route that starts one asks too)."""
    from meta_harness.planner import base_fix

    host = [check for check in base.get("checks") or [] if check.get("host")]
    urls = [check["url"] for check in host if check.get("url")]
    fixable = bool(base_fix.for_a_task(base))
    return {"rerun": bool(urls), "link": urls[0] if urls else "", "fixable": fixable} if host else {}


def base_said(base: dict) -> str:
    """What the operator is told of a failing base they are asked about (planner.base_fix's row). A failure of the
    code was rerun first, and a task can fix it. A check that stopped where the code is not to blame is said as the
    pull request's own stop is (said.py KINDS, by the cause the repair row keeps): which check, how often and why, in
    the host's words when it gave some. Which checks failed and which stopped is the one rule Repo health reads too
    (base_repair.failed_and_stopped). A task to fix it is offered only when some check is the code's to fix. A time
    limit that is too low is not among the row's checks here: it is the repo's limit, listed apart
    (planner/base_fix.py needs_asking, planner/check_limits.py)."""
    from meta_harness.planner import base_fix
    from meta_harness.run_service import base_repair

    count = len(base.get("checks") or [])
    name = str(base.get("repo") or "The repo").rsplit("/", 1)[-1]
    host = [check for check in base.get("checks") or [] if check.get("host")]
    if host:
        task = base_fix.for_a_task(base)
        failed, stops = base_repair.failed_and_stopped(host)
        fixes = [str(check["command"]) for check in failed]
        said_ = []
        if fixes:
            said_.append(
                f"{name}'s default branch fails {_count(len(fixes), 'GitHub check')} ({', '.join(fixes)}), and "
                "rerunning did not help."
            )
        if stops:
            # The default branch is named once: by the failure before them, else before the first stop.
            lead = "" if fixes else f"On {name}'s default branch,"
            said_ += [_stop_said(check, lead if at == 0 else "") for at, check in enumerate(stops)]
        if base.get("why"):
            said_.append(f"Muxxy could not repair it: {base['why']}.")
        them = "them" if len(host) > 1 else "it"
        if task:
            said_.append(f"Rerun {them}, or start a task to fix {them}.")
        else:
            said_.append(f"Run {them} again.")
        return " ".join(said_)
    return (
        f"{name}'s default branch fails {count} check{'' if count == 1 else 's'} in the sandbox, before any "
        "task changes it. Muxxy tells each task which checks fail, and you can start one task to fix them."
    )


def _stop_said(check: dict, lead: str = "") -> str:
    """One sentence on a check of the default branch that stopped, from what its repair row keeps. lead: a clause
    before it, after which the check's name keeps its own case."""
    cause = str(check.get("cause") or "")
    facts = {
        "check": check.get("command"),
        "check_stop": check.get("stop"),
        "reason": check.get("reason"),
        "limit_seconds": check.get("limit_seconds"),
        "usual_seconds": check.get("usual_seconds"),
        "step": check.get("step"),
        "started": check.get("started"),
    }
    text = plain_words.happened(cause if cause in failures.CHECK_ASKS else failures.CHECK_STOPPED, facts)
    if not lead:
        return text
    # The sentence starts with the check's name, capitalized as a sentence starts.
    command = str(check.get("command") or "")
    if command and text[: len(command)].lower() == command.lower():
        text = command + text[len(command) :]
    return f"{lead} {text}"


def for_bases(bases: list[dict]) -> list[dict]:
    """Each failing base as the action that repairs it."""
    return [
        {"what": base_said(base), "ref": "", "action": "fix_base", "task_id": "", "pr_url": "", **_host_facts(base)}
        for base in bases
    ]


# Whether a task is a person's to move, by who has it (the Task Manager's rules.OWNERS). Only the operator's
# is: a task that waits on an outside system is nobody's, and is never in what needs anyone. Every owner is
# here: tests/supervisor fails one that is not.
# Read from the Task Manager's one owner table (supervisor/goals.py COUNTS_AS), so the two never disagree.
ASKED_OF = {owner: counts == "yours" for owner, counts in COUNTS_AS.items()}
# The Task Manager's situations of a failed task that stopped on its own work (rules._failed), and none for one it
# has not looked at yet: its need says what stopped it and the step that lets it go on (said.py STOPS).
STOPPED_OWN = ("", "failed", "set_aside")


def waits_on_operator(task: dict, auto_merge: bool = False) -> bool:
    """Whether the task is the operator's to move. The Task Manager looks at every open task and records who
    has it (`standing`): its word decides, so a failed task it is about to retry, or one of a goal that is
    not running, is not the operator's whatever its status says. Only a task it has not looked at yet is
    judged by its status and its cause: a failed task whose cause Muxxy waits out is the Task Manager's."""
    standing = task.get("standing")
    if standing:
        if moves.behind(standing, task):
            # The task changed after the Task Manager last looked: it asks nothing until the next pass says.
            return False
        asked = ASKED_OF.get(str(standing.get("owner") or ""), False)
        return asked and standing.get("situation") != "goal_not_active"
    status = task.get("status")
    ready = status == "ready" and bool(task.get("pr_url")) and not auto_merge
    # A failed task, and a review loop that stopped on a cause that left no review's findings, are the operator's by
    # what lifts the cause: one Muxxy waits out is not, such as a check that stopped during a GitHub Actions outage
    # or at a time limit that is too low (failures.Read.lift). A review that left findings always is.
    stopped = _by_cause(task) and failures.of(task).lift != failures.WAIT
    unresolved = failures.left_findings(task)
    return bool(task.get("waiting_on")) or stopped or unresolved or ready


def held_by_muxxy(task: dict) -> bool:
    """Whether Muxxy holds a task whose review loop stopped, for something it watches, and sends it back itself with
    nobody asked: its cause is one Muxxy waits out (failures.Read.lift WAIT) and names no outside system, and no
    outside system holds it (needs.held_by, which says which one does). Its pull request stays open meanwhile. That is
    a check whose time limit is too low, held until the repo's limit is raised (supervisor/rules.py _limit_low). The
    Board places it as it places work an outside system holds, and says what it waits for (planner/board.py).

    The Task Manager's word decides once it has looked since the task last changed, as for waits_on_operator: Muxxy
    holds the task only while one of its owners has it (COUNTS_AS moving) and the task is not over, as it is once its
    goal is canceled (rules.over)."""
    from meta_harness.planner import needs

    if task.get("status") != "review_unresolved" or needs.held_by(task):
        return False
    read = failures.of(task)
    if read.lift != failures.WAIT or read.outside:
        return False
    standing = task.get("standing")
    if not standing or moves.behind(standing, task):
        return True
    owner, situation = str(standing.get("owner") or ""), str(standing.get("situation") or "")
    return COUNTS_AS.get(owner) == "moving" and not rules.over(owner, situation)


def _by_cause(task: dict) -> bool:
    """Whether the task's need is decided and worded by the cause it stopped on: it failed, or its review loop stopped
    on a cause that left no review's findings (failures.left_findings) before a review passed at its pull request's
    current commit (failures.review_passed), whose need is the merge."""
    status = task.get("status")
    stopped = status == "review_unresolved" and not failures.left_findings(task) and not failures.review_passed(task)
    return status == "failed" or stopped


def after_failure(task: dict) -> str:
    """The action a failed task's need offers, from what lifts its cause (failures.Read.lift). Retry only when a
    new run can pass now. The task's page when a person's step comes first: its moves offer that step, and Retry
    after it. Empty for a cause Muxxy still waits out, which asks nothing. Once what it waits for is back, the Task
    Manager runs the task again, and asks a person to retry it only when its own tries are used."""
    lift = failures.of(task).lift
    if lift == failures.WAIT:
        return "retry" if task.get("standing") and waits_on_operator(task) else ""
    return "retry" if lift == failures.RUN else "open_task"


def for_task(task: dict) -> list[dict]:
    """What a task of no goal needs from the operator now: one action, or none. A goal's tasks are in
    `for_goal`, which this follows."""
    ended = task.get("status") == "closed" or (task.get("status") == "canceled" and not task.get("stopped_by_switch"))
    if ended or not waits_on_operator(task):
        return []
    ref = task.get("external_ref") or f"task:{task['id']}"
    alone = {"id": "", "status": "active", "label": ""}
    link = {"ref": ref, "task_id": task["id"], "state": "open", "title": task.get("title")}
    return for_goal(alone, [link], [task])


# What a setting that turns System health off reports as its default (health/settings.py _turned_off).
OFF_DEFAULT = "System health off"


def for_settings(reports: list[dict]) -> list[dict]:
    """What a service's bad settings need: one action for each setting that fell back to its default
    (fallback.py), from each service's newest `settings_checked` report. An empty report clears its service's."""
    found = []
    for report in reports:
        service = str(report.get("service") or "a service")
        for item in report.get("defaulted") or []:
            setting = str(item.get("setting") or "a setting")
            fix = str(item.get("fix") or "").rstrip(".")
            value = str(item.get("value") or "")
            if item.get("default") == OFF_DEFAULT:
                # A setting that turns a feature off says that, then its fix: its value and a default read as noise.
                what = f"System health is off: {fix}."
            elif item.get("default") == fallback.NOT_SET:
                # An empty setting with nothing to stand in for it says what that leaves undone and where to set it.
                what = f"{fix}."
            else:
                shown = "empty" if value in ("", '""', "null") else f"set to {value!r}"
                what = (
                    f"{setting} is {shown}, which the {service} cannot use, so it uses the default, "
                    f"{item.get('default')}. {fix}."
                )
            found.append(
                {
                    "what": what,
                    "ref": "",
                    "action": "fix_setting",
                    "task_id": "",
                    "pr_url": "",
                    "asks": ASKS["fix_setting"],
                    "title": setting,
                    "goal_id": "",
                }
            )
    return found


def said_of(need: dict) -> dict:
    """A need's sentence in `served`'s shape (said.stated), so a page draws it once and keeps under Details only
    what it leaves out: an outside system's error that the sentence names (a tracker that refused a filing), shown
    as written. Every other need's text is Muxxy's own, and the page hides the raw."""
    what = str(need.get("what") or "")
    error = str(need.get("outside_error") or "")
    if error and f" Muxxy could not file it: {error}." in what:
        return plain_words.stated(what.replace(f": {error}.", ".", 1), error, "outside")
    return plain_words.stated(what)


def waits_out(problem: dict, health: "outside.Health | None") -> bool:
    """Whether a reported problem is an outside system's outage, which no sysadmin can fix by reading a log:
    its message names a system that is not Muxxy's own, and that system is down now, has gone quiet since, or
    came back after the problem last happened. A problem with one of Muxxy's own systems stays the sysadmin's."""
    system = outside.classify(str(problem.get("message") or ""))
    if system is None or system.ours or health is None:
        return False
    state = health.of(system)
    if state.down or state.unsettled:
        return True
    if state.recovered_at is None:
        return False
    try:
        last = datetime.fromisoformat(str(problem.get("last_at") or "").replace("Z", "+00:00")).timestamp()
    except ValueError:
        return False
    return last <= state.recovered_at


def for_health(
    found: list[dict], filing: str = "off", slots: str = "", auto_start: str = "off", fix_most: str = ""
) -> list[dict]:
    """What System health asks of the sysadmin. found: the Health page's rows (health/store.listed). filing: how
    suggested defects are filed now (health/filing.mode): ask, automatic or off. slots: why the task policy keeps
    no task slot for System health's goals (health/fixing.slots_refusal), empty when it keeps some. auto_start: the
    System health setting, off or high.

    With filing by the File issue button, each high suggested defect is a `file_health_issue` action, whose button
    files it. With automatic filing the sweep files them, and only one it failed to file, or left unfiled after a
    pass, is asked, with why. With filing off (suggestions or
    System health off), one `check_health` action names the high defects nobody dismissed or filed, and its button
    opens the Health page, which says why filing is off. Each of Muxxy's own systems (its database, its task
    runner, its event record) with a problem in the last day is a `check_health` action whatever the setting,
    since no outside status page will report it. A problem that no longer applies (health/rules.applies) asks
    nothing.

    A high defect filed as an issue, whose row offers Fix it, is a `start_health_goal` action while filing is on (the
    same settings start goals), and its button starts a sysadmin goal on the issue. So is a problem filed again after
    a merged fix, at any priority: it came back after the deploy, and never starts a goal on its own, or the deploy
    never passed. With auto_start high, a high defect is asked only when its row's
    auto_start says it is held (health/store.auto_start: a limit of the last pass, or the problem itself, such as a
    dismissal before), and the action says why; the rest start on their own at the next pass. While the
    task policy keeps no
    slot for those goals, one `fix_task_policy` action says so instead, and its button opens the task policy."""
    own, high, to_file, to_fix = [], 0, [], []
    for problem in found:
        if problem.get("state") == "dismissed" or problem.get("kind") == "deploy" or _said_by_another(problem, found):
            # A deploy's restarts caused it, and it ended with them (health/deploys.py).
            continue
        if problem.get("applies") is False:
            # It no longer applies, as the last sweep decided it (health/rules.applies): it asks nothing.
            continue
        system = outside.classify(str(problem.get("message") or ""))
        if system is not None and system.ours and int((problem.get("counts") or {}).get("day") or 0):
            own.append((problem, system))
        elif _regressed(problem) and filing != "off" and "fix_it" in (problem.get("buttons") or []):
            # Filed again after a merged fix (it came back, or its deploy never passed): the sysadmin decides,
            # whatever its priority.
            to_fix.append(problem)
        elif problem.get("kind") == "defect" and problem.get("priority") == "high":
            waits = problem.get("state") == "suggested"
            if waits and filing == "ask" and fix_most and not slots and _fixable(problem):
                # The move most likely to end it (health/moves.py): one press files it and starts its fix.
                to_fix.append({**problem, "fix_most": fix_most})
            elif waits and (filing == "ask" or (filing == "automatic" and _left_unfiled(problem))):
                to_file.append(problem)
            elif filing != "off" and "fix_it" in (problem.get("buttons") or []):
                state = problem.get("auto_start") or {}
                if auto_start == "high" and not slots and state.get("state") == "starts":
                    # It starts on its own at the next pass: nothing to ask.
                    continue
                held = str(state.get("why") or "") if auto_start == "high" and not slots else ""
                to_fix.append({**problem, "held": held})
            elif filing == "off" and problem.get("state") in ("seen", "suggested"):
                high += 1
    out = []
    if high:
        many = "problem" if high == 1 else "problems"
        out.append(
            {
                "what": f"System health has {high} high-priority {many}. Dismiss each, change its kind, or leave it for a fix.",
                "title": f"{high} high-priority {many} in System health",
                "signature": "health:high",
            }
        )
    # One ask for each of Muxxy's own systems, however many lines logged it: the system is the cause
    # (health/causes.py), and three lines about the event record once made three asks.
    by_system: dict[str, tuple[outside.System, list[dict]]] = {}
    for problem, system in own:
        by_system.setdefault(system.id, (system, []))[1].append(problem)
    for system, about in by_system.values():
        problem = about[0]
        day = sum(int(p["counts"]["day"]) for p in about)
        times = "once" if day == 1 else f"{day} times"
        message = str(problem.get("message") or "").strip().rstrip(".")
        services = sorted({str(p.get("service") or "a service") for p in about})
        said_by = services[0] if len(services) == 1 else f"{', '.join(services[:-1])} and {services[-1]}"
        out.append(
            {
                "what": f"The {said_by} logged a problem with {system.name} {times} in the last day: {message}.",
                "title": f"{system.name}: {_problem_title(problem)}",
                # The same name whichever of its lines was seen last, so the ask is one ask all day.
                "signature": f"health:{min(str(p.get('signature')) for p in about)}",
            }
        )
    if to_fix and slots:
        return [health_need(**need) for need in out] + [file_need(p) for p in to_file] + [slots_need(slots)]
    return (
        [health_need(**need) for need in out]
        + [file_need(problem) for problem in to_file]
        + [fix_need(problem) for problem in to_fix]
    )


# How far apart two services' log lines of one failure may be last seen.
_SAME_FAILURE = timedelta(minutes=5)


def _said_by_another(problem: dict, found: list[dict]) -> bool:
    """Whether another problem on the list is the same failure, logged by another service: it names every task
    this one names, was last seen within minutes of it, and was logged more often (or as often, and sorts first).
    One task's failure is logged by the task service, the run service and the Task Manager, each under its own
    signature, and asked three times (2026-12-04). The one asked about stands for the rest, whatever its state:
    the Health page still lists each."""
    tasks = set(problem.get("tasks") or [])
    if not tasks or problem.get("kind") != "defect":
        return False

    def weight(row: dict) -> tuple[int, str]:
        return int((row.get("counts") or {}).get("week") or 0), str(row.get("signature") or "")

    def seen(row: dict) -> datetime | None:
        try:
            return datetime.fromisoformat(str(row.get("last_seen") or "").replace("Z", "+00:00"))
        except ValueError:
            return None

    at = seen(problem)
    for other in found:
        if other is problem or other.get("kind") != "defect" or other.get("state") == "dismissed":
            continue
        # Only one at the same priority stands for it: a normal one is asked about nowhere.
        if other.get("priority") != problem.get("priority"):
            continue
        then = seen(other)
        if at is None or then is None or abs(at - then) > _SAME_FAILURE:
            continue
        if tasks <= set(other.get("tasks") or []) and weight(other) > weight(problem):
            return True
    return False


def _problem_title(problem: dict) -> str:
    """A need's title for a System health problem: the first sentence of its plain summary (health/summary.py),
    else which service logged it. Its log line names addresses and exception classes, and a cut of it ends
    mid-word: the need's sentence holds the line, which the page cleans and keeps whole under Details."""
    summary = str(problem.get("summary") or "").strip()
    if summary:
        return plain_words.capped((plain_words.sentences(summary) or [summary])[0], 120).rstrip(".")
    return f"A problem the {problem.get('service') or 'a service'} logged"


def slots_need(why: str) -> dict:
    """The task policy keeps no task slot for System health's goals, so no high defect's Fix it could start one: one
    action, whose button opens the task policy."""
    return {
        "what": f"A high-priority problem waits for a fix, and no goal can start on it: {why.rstrip('.')}.",
        "ref": "",
        "action": "fix_task_policy",
        "task_id": "",
        "pr_url": "",
        "asks": ASKS["fix_task_policy"],
        "title": "No task slots for System health",
        "goal_id": "",
        "signature": "health:slots",
    }


def _left_unfiled(problem: dict) -> bool:
    """Whether automatic filing failed for the problem, or a pass left it unfiled."""
    return bool(problem.get("filing_error") or problem.get("filing_waits"))


def _summary(problem: dict) -> str:
    """The problem's plain summary as sentences (health/summary.py); empty when none is written."""
    summary = str(problem.get("summary") or "").strip()
    return summary if not summary or summary[-1] in ".?!" else f"{summary}."


def _what_broke(problem: dict) -> str:
    """What a System health need says broke: the problem's plain summary, else which service logged it, how often
    and its log line, which the page keeps whole under Details. A problem quiet for a day is counted by the week:
    a high defect stays high for a day after it goes quiet (health/rules.py), and "0 times in the last day" beside
    an ask to act said nothing."""
    if summary := _summary(problem):
        # The need's title is the summary's first sentence (_problem_title): the sentence goes on from there, so
        # no row says the same thing twice.
        return " ".join(plain_words.sentences(summary)[1:])
    counts = problem.get("counts") or {}
    day, week = int(counts.get("day") or 0), int(counts.get("week") or 0)
    n, span = (day, "day") if day or not week else (week, "week")
    times = "once" if n == 1 else f"{n} times"
    message = str(problem.get("message") or "").strip().rstrip(".")
    return f"The {problem.get('service') or 'a service'} logged this {times} in the last {span}: {message}."


def _fixable(problem: dict) -> bool:
    """Whether Fix it may start a goal for a suggested problem: a defect that is no pattern across tasks and was
    not logged by the health code itself (health/store.py)."""
    from meta_harness.health import store as health_store

    return problem.get("kind") == "defect" and not health_store.own(problem) and not health_store.pattern(problem)


def file_need(problem: dict) -> dict:
    """A high suggested defect as an action whose button files it as an issue. Its signature is the problem's,
    which the button files. One automatic filing failed for says why."""
    error = str(problem.get("filing_error") or "").strip().rstrip(".")
    failed = f" Muxxy could not file it: {error}." if error else ""
    return {
        # The tracker's own error, kept apart so the need's sentence (`said_of`) can leave it under Details.
        "outside_error": error,
        "what": f"{_what_broke(problem)}{failed} File it as an issue so it can be fixed.".strip(),
        "ref": "",
        "action": "file_health_issue",
        "task_id": "",
        "pr_url": "",
        "asks": ASKS["file_health_issue"],
        "title": _problem_title(problem),
        "goal_id": "",
        "signature": str(problem.get("signature") or ""),
    }


def _regressed(problem: dict) -> bool:
    """Whether a problem was filed again after a merged fix (health/verifying.py): it came back after the deploy, or
    the deploy never passed."""
    return problem.get("state") == "filed" and bool(problem.get("refiled"))


def fix_need(problem: dict) -> dict:
    """A high defect filed as an issue, or one that came back after its fix was deployed, as an action whose button
    starts a sysadmin goal on that issue. Its signature is the problem's, which the button starts the goal for."""
    message = str(problem.get("message") or "").strip().rstrip(".")
    service = problem.get("service") or "a service"
    summary = _summary(problem)
    if problem.get("refiled") == "regressed":
        seen = int((problem.get("regressed") or {}).get("seen") or 0)
        again = "once" if seen == 1 else f"{seen} times"
        came_back = (
            f"{summary} The {service} logged it {again} after its fix was deployed."
            if summary
            else f"The {service} logged this {again} after its fix was deployed: {message}."
        )
        what = f"{came_back} Its issue is open again. Start a goal to fix it."
    elif problem.get("refiled") == "stale":
        unshipped = (
            f"{summary} Its fix merged, and its deploy did not pass within 7 days."
            if summary
            else f"The fix for this problem merged, and its deploy did not pass within 7 days: {message}."
        )
        what = f"{unshipped} Its issue is open again. Start a goal to fix it, or dismiss it."
    elif problem.get("fix_most"):
        what = f"{_what_broke(problem)} File and fix it files its issue and starts a goal to fix it."
    elif held := str(problem.get("held") or "").strip().rstrip("."):
        what = f"{_what_broke(problem)} Its issue is filed, and its fix did not start on its own: {held}."
    else:
        what = f"{_what_broke(problem)} Its issue is filed. Start a goal to fix it."
    return {
        "what": what.strip(),
        "ref": "",
        "action": "start_health_goal",
        "task_id": "",
        "pr_url": "",
        "asks": ASKS["start_health_goal"],
        # What its button says: File and fix it while the problem has no issue (health/store.py, fix_label).
        "label": _fix_label(problem),
        "title": _problem_title(problem),
        "goal_id": "",
        "signature": str(problem.get("signature") or ""),
    }


def _fix_label(problem: dict) -> str:
    """The start_health_goal button's label, as the Health page's card says it."""
    from meta_harness.health import store as health_store

    return health_store.fix_label(problem)


def health_need(what: str, title: str, signature: str) -> dict:
    """One System health action in a need's shape: its button opens the Health page."""
    return {
        "what": what,
        "ref": "",
        "action": "check_health",
        "task_id": "",
        "pr_url": "",
        "asks": ASKS["check_health"],
        "title": title,
        "goal_id": "",
        "signature": signature,
    }


def _title(link: dict | None, task: dict | None) -> str:
    """What an action is about, by name: the task's short name or title, else its issue's."""
    return str((task or {}).get("name") or (task or {}).get("title") or (link or {}).get("title") or "")


def _fix_facts(suggestion: dict) -> dict:
    """What a need to accept a fix says of it: why (each gap with its fix), and its changes as counts."""
    return {"changes": suggestion["changes"], "fixes": list(suggestion.get("fixes") or [])}


# What each action asks of the operator, in a word or three: the label a list of needs leads each with.
ASKS = {
    "approve_plan": "Approve the plan",
    "fix_plan": "Fix the plan",
    "answer_plan": "Answer the plan's question",
    "accept_fix": "Update the plan",
    # A goal that only planned: its plan is approved, its tasks are written, and nothing is built yet.
    "build_plan": "Build this plan",
    "merge": "Merge",
    "settle_review": "Decide on the review",
    "retry": "Retry or fix",
    "split_or_run": "Split the issue or run it whole",
    "edit_issue": "Edit the issue",
    "read_then_run": "Read the issue, then run it",
    "remove_or_run": "Remove the copy or run it",
    "plan_or_run": "Plan the goal again to take it in",
    "do_step": "Do a step only a person can do",
    "choose_repo": "Choose the issue's repo",
    "raise_budget": "Raise the budget",
    WATCH_BUDGET: "Raise the budget or stop watching",
    "review": "Review the changes",
    "open_issue": "Open the issue",
    # Issues in another status than their project asks for: the goal's owner includes them or leaves them out.
    "choose_issues": "Decide on issues that aren't ready",
    "open_task": "Open the task",
    # A setting with a safe default that was set badly, so its service runs on the default (fallback.py).
    "fix_setting": "Fix a setting",
    # System health's high problems, and problems with Muxxy's own systems, on the Health page (for_health).
    "check_health": "Decide on system problems",
    # A high defect System health suggests, filed by its button when file_issues is ask (for_health).
    "file_health_issue": "File an issue",
    # A high defect filed as an issue, fixed by a sysadmin goal its button starts (for_health).
    "start_health_goal": "Fix it",
    # The task policy keeps no slot for System health's goals (system_parallel), so none can start (for_health).
    "fix_task_policy": "Fix the task policy",
    # The event service could not be read, so what the services reported is not known (needs.py).
    "check_events": "Check the event service",
    # A repo's base branch fails its standing checks, and a goal that asks before it acts found it.
    "fix_base": "Fix the default branch",
    # A check's time limit in a repo is too low, and tasks wait on it (check_limits.py): one task raises it.
    check_limits.ACTION: "Raise the time limit",
    # The operator's GitHub connection lacks a scope Muxxy asks for (github_user.SCOPE).
    "grant_github": "Give a GitHub permission",
    # Muxxy found no repo for a goal that had none (repo_pick.py): its owner chooses them.
    "no_repo_found": "Choose the goal's repos",
    # A goal waits for a goal that is stalled, paused or out of budget (for_goal): its Start ends the wait.
    "resume": "Start now",
    # The same, when its Start would find nothing to plan: the step is the stopped goal's, and its button opens it.
    AWAITED: "Decide on the goal it waits for",
    # Open issues in a goal where nothing moves (stuck_issues): its button shows the goal's issues.
    STUCK: "Decide on stuck issues",
}


# What a failed task's need asks when a person's step lifts its cause (failures.Read.lift), named for the step. A
# step no button does, such as a setting to fix or a spend limit to raise, is asked as a fix before the retry.
LIFT_ASKS = {
    "edit_issue": ASKS["edit_issue"],
    "add_model_key": "Add a model key",
    "reconnect_github": "Reconnect GitHub",
    "install_app": "Install the GitHub App",
    failures.PERSON: "Fix it, then retry",
}


def asks(need: dict, goal: dict, task: dict | None) -> str:
    """The need in a word or three, named for what is asked, since "needs you" alone says nothing."""
    if need["action"] == "open_task" and _by_cause(task or {}):
        return LIFT_ASKS.get(failures.lift_of(task or {}), ASKS["open_task"])
    waiting = (task or {}).get("waiting_on")
    if need["action"] == "open_task" and waiting == "budget":
        request = (task or {}).get("budget_request") or {}
        if request.get("for") == "task" and request.get("add_usd"):
            return f"Grant ${float(request['add_usd']):.2f} more"
        return "Raise the goal's budget" if request.get("for") == "goal" else "Raise the spend limit"
    if need["action"] == "open_task" and waiting == "operator_review":
        return "Finish the review"
    if need["action"] == "open_task" and waiting == "review":
        return "Decide on the review"
    if need["action"] == "open_task" and waiting == "workflow_change":
        return "Approve a workflow change"
    if need["action"] == "raise_budget" and goal.get("status") != "budget_exhausted":
        return "Over budget" if goal.get("budget_state") == "over" else ASKS["raise_budget"]
    if need["action"] == "fix_base" and need.get("fixable") is False:
        # Every check that fails there stopped where the code is not to blame: running them again comes first.
        return "Rerun the default branch's checks"
    return ASKS.get(need["action"], ASKS["open_task"])


def _short(text: object, most: int = 140) -> str:
    """One line of a reason, cut at a word, without its last full stop."""
    line = " ".join(str(text or "").split()).rstrip(".")
    return line if len(line) <= most else line[:most].rsplit(" ", 1)[0] + "…"


def invalid_said(goal: dict, plan: dict | None) -> list[str]:
    """Why the plan cannot be approved, in plain words for a person (plans.said): the plan's own `invalid_said`
    when it was served with one, else worked out from the plan and the goal's repos."""
    if not (plan or {}).get("invalid"):
        return []
    return list((plan or {}).get("invalid_said") or plans.said(plan, list(goal.get("repos") or [])))


def _plain(text: object) -> str:
    """A reason written for the log, as a person reads it (said.py): no commit id, API path, JSON or model id."""
    return plain_words.inline(str(text or ""))


def _pr(task: dict | None) -> str:
    """The task's pull request as a person names it, "PR #12"; "" when it has none."""
    found = re.search(r"/pull/(\d+)", str((task or {}).get("pr_url") or ""))
    return f"PR #{found[1]}" if found else ""


# Why an issue is held, from the start of the reason the sweep recorded (sweep.py, sizing.hold_reason), in a
# person's words. The recorded reason names paths, authors and errors; these name what happened.
_HELD = (
    ("sized large", "Muxxy judged it too large for one pull request"),
    ("the goal is strict", "it's missing parts this goal asks every issue to have"),
    ("opened by", "someone without write access opened it, so read it before it runs"),
    ("it names none of the goal's repos", "it doesn't say which of the goal's repos it's for"),
    (issue_repo.FOUND, "its code isn't in any of the goal's repos"),
    ("it names the repo", "it names a repo Muxxy can't use for it"),
    ("it names no repo", "Muxxy found no repo for it"),
    ("it is the same work as", "it's a copy of work this goal already has"),
    ("it joined the goal after", "it joined after the plan was approved, so the plan doesn't cover it"),
    ("the issue has no ## acceptance checks", "it doesn't say how to check it's done"),
)


def _held_said(reason: object) -> str:
    """Why an issue has not started, said from what the recorded reason is about; "" when it has none."""
    text = " ".join(str(reason or "").split())
    if not text:
        return ""
    lowered = text.lower()
    if "workflow file" in lowered:
        return "it changes a workflow file, which Muxxy may not change in this repo"
    if "changed it after an operator read it" in lowered:
        return "its author changed it after it was read, so read it again"
    return next((plain for start, plain in _HELD if lowered.startswith(start)), "it waits for you to decide")


def _budget_said(goal: dict, watching: bool) -> str:
    """The sentence of a goal's budget need. A goal that has or had a watch keeps a monthly budget (spend.watching),
    so its work starts again next month. Stop watching takes no more issues and leaves that hold in place, so it
    is named only while the goal watches (watching: the need is WATCH_BUDGET)."""
    budget = f"${goal.get('max_usd')}"
    monthly = spend.watching(goal)
    month = " for this month" if monthly else ""
    if goal.get("status") != "budget_exhausted" and goal.get("budget_state") == "over":
        return f"The goal is past its budget of {budget}{month} and keeps running."
    if not monthly:
        return f"The goal has spent its budget of {budget}, so its work has stopped."
    held = (
        f"The goal has spent its budget of {budget} for this month. Its work starts again next month, or when you "
        "raise the budget."
    )
    return held + (" Until then, new issues join and wait unless you stop watching." if watching else "")


def said(need: dict, goal: dict, link: dict | None, task: dict | None, plan: dict | None) -> str:
    """One sentence on what an action is about, from the goal's records, to read beside its button. The page
    that lists goals shows it, so "the fix" or "the plan" is never a button with nothing to say which."""
    name = (task or {}).get("name") or (task or {}).get("title") or (link or {}).get("title") or "A task"
    action = need["action"]
    if action == "grant_github":
        return need.get("what") or scope_said(need.get("scope") or github_user.WORKFLOW_SCOPE)
    if action == "resume":
        return need.get("what") or "This goal waits for a goal that has stopped. Start now ends the wait."
    if action == AWAITED:
        return need.get("what") or (
            "This goal waits for a goal that has stopped. Starting this goal now would find nothing to plan."
        )
    if action == STUCK:
        return need.get("what") or stuck_said([])
    if action == "no_repo_found":
        return (
            need.get("what") or "Muxxy found no repo for this goal among the repos you can push to. Choose its repos."
        )
    if action == "choose_issues":
        return (
            need.get("what")
            or "Some issues aren't in the status their project needs. Choose which of them to include anyway."
        )
    if action == "check_health":
        return need.get("what") or "System health has problems that wait on a sysadmin."
    if action == "file_health_issue":
        return need.get("what") or "System health has a high-priority problem to file as an issue."
    if action == "fix_task_policy":
        return need.get("what") or "The task policy keeps no task slot for System health's goals."
    if action == "start_health_goal":
        return need.get("what") or "System health has a high-priority problem filed as an issue, waiting for a fix."
    if action == "fix_base":
        return need.get("what") or "The repo's default branch fails its checks in the sandbox."
    if action == check_limits.ACTION:
        # Worked out with the need (check_limits.said_of), from the same records every page reads.
        return need.get("what") or "A check's time limit is too low in one of this goal's repos."
    if action == "accept_fix":
        return "The planner drafted a fix for gaps in this goal's plan. Accepting it makes a new plan version."
    if action == "build_plan":
        count = len((plan or {}).get("drafts") or [])
        written = (
            f"its {_count(count, 'task')} {'is' if count == 1 else 'are'} written" if count else "its plan is approved"
        )
        return f"You asked for a plan only, and {written}. Build this plan starts the work."
    if action == "approve_plan":
        count = len((plan or {}).get("drafts") or [])
        tasks_said = f", with {count} new task{'s' if count != 1 else ''}" if count else ""
        return f"The plan is ready{tasks_said}. None of its tasks start until you approve it."
    if action == "answer_plan":
        return (
            "A planned task would remove or loosen a check, a limit or a review. No task starts until you answer "
            "the plan's question about it."
        )
    if action == "fix_plan":
        reasons = invalid_said(goal, plan)
        more = f" And {_count(len(reasons) - 1, 'more problem')}." if len(reasons) > 1 else ""
        first = f" {reasons[0]}" if reasons else ""
        return f"The plan can't be approved yet.{first}{more} Plan again to fix it."
    if action in ("raise_budget", WATCH_BUDGET):
        return _budget_said(goal, action == WATCH_BUDGET)
    pr = _pr(task)
    if action == "merge" and failures.review_passed(task or {}):
        # Its review passed, and its loop stopped on what its card says: the card's words, which ask for the merge.
        stopped, goes_on = plain_words.failure(task or {})
        return f"{name}: {stopped} {goes_on}"
    if action == "merge":
        if failures.of(task or {}).unreviewed:
            return f"{name}: no model could review {pr or 'its pull request'}. Review the change, then merge it."
        return f"{name}: {pr or 'its pull request'} passed checks and review."
    if action == "settle_review":
        return f"{name}: the review found problems that the fixes did not resolve."
    if action == "retry" and failures.check_stop(task or {}):
        # A check of its pull request stopped, as its card says it. Retry sends it back through its review loop.
        stopped, _ = plain_words.failure(task or {})
        return f"{name}: {stopped} Retry starts the check again and goes on to the review."
    if action == "retry" and (task or {}).get("status") == "review_unresolved":
        # Its review loop stopped on a cause that left no review's findings, as its card says it.
        stopped, _ = plain_words.failure(task or {})
        return f"{name}: {stopped} Retry sends it back to review."
    if action == "retry":
        # What stopped it, by its diagnosis, as its card and the Task Manager say it. The button is the step.
        stopped, _ = plain_words.failure(task or {})
        return f"{name} failed{' after opening ' + pr if pr else ''}. {stopped} Retry runs it again."
    if action == "do_step":
        step = str((link or {}).get("held_reason") or "").removeprefix(person_steps.PREFIX).strip()
        return f"{name} needs a step only a person can take{': ' + step if step else '.'}"
    held_open = action == UNKNOWN_LIFT and not (link or {}).get("refused_reason") and (link or {}).get("held_reason")
    if (
        action in ("split_or_run", "edit_issue", "read_then_run", "remove_or_run", "plan_or_run", "choose_repo")
        or held_open
    ):
        why = _held_said((link or {}).get("held_reason"))
        return f"{name} has not started{': ' + why if why else ''}."
    waiting = (task or {}).get("waiting_on")
    if action == "open_task" and waiting == "budget":
        # The one budget the hold names, from the same request its button reads (asks).
        if ((task or {}).get("budget_request") or {}).get("for") == "goal":
            return f"{name} is paused: its goal has too little budget left."
        return f"{name} reached its spend limit."
    if action == "open_task" and waiting == "operator_review":
        return f"{name} waits for the review {task.get('review_claimed_by') or 'an operator'} took over."
    if action == "open_task" and waiting == "review":
        return f"{name}: its review asks for changes and waits for you."
    if action == "open_task" and waiting == "workflow_change":
        return f"{name} changed a workflow file. Nothing is pushed until you read the change and approve it."
    if action == "open_task" and waiting:
        return f"{name} waits on your answer."
    standing = (task or {}).get("standing") or {}
    situation = str(standing.get("situation") or "")
    if action == "open_task" and (task or {}).get("status") == "review_unresolved" and _by_cause(task or {}):
        # Its review loop stopped on a cause that left no review's findings, such as a check that stopped, and a
        # person's step lets it go on, as its card says them.
        stopped, goes_on = plain_words.failure(task or {})
        return f"{name}: {stopped} {goes_on}"
    if action == "open_task" and (task or {}).get("status") == "failed" and situation in STOPPED_OWN:
        # What stopped it and the step that lets it go on, by its diagnosis: a person's step comes before a retry.
        stopped, goes_on = plain_words.failure(task or {})
        return f"{name} failed{' after opening ' + pr if pr else ''}. {stopped} {goes_on}"
    if action == "open_task" and (reason := _plain(standing.get("reason"))):
        ask_said = plain_words.say(str(standing.get("ask") or "")).text
        ask = f" {ask_said}" if ask_said else ""
        return f"{name}: {reason}.{ask}"
    if action == "open_issue":
        why = _held_said((link or {}).get("refused_reason") or (link or {}).get("held_reason"))
        return f"{name} is not running{': ' + why if why else ''}."
    return f"{name} needs a look."


# What an answer may say it suggests, besides `ACTIONS`: looking at a goal's plan, at a goal, or at what a
# finished goal could lead to. None of these changes anything: each opens the goal's page.
LOOKS = ("open_plan", "open_goal", "next_steps")
SUGGESTABLE = (*ACTIONS, *LOOKS)
# The actions a goal's records may answer each suggested one with. A suggestion to approve becomes the plan's
# fix when the plan cannot be approved; one to merge becomes the review's settling when the review is unsettled.
_ANSWERS = {
    "approve_plan": ("approve_plan", "fix_plan", "accept_fix", "answer_plan"),
    "accept_fix": ("accept_fix",),
    "merge": ("merge", "settle_review"),
    "review": ("merge", "settle_review", "review"),
    "open_task": ("retry", "settle_review", "merge", "open_task"),
    # A watching goal's budget need offers Stop watching beside the raise (WATCH_BUDGET).
    "raise_budget": ("raise_budget", WATCH_BUDGET),
    "open_issue": (
        "split_or_run",
        "edit_issue",
        "read_then_run",
        "remove_or_run",
        "plan_or_run",
        "do_step",
        "choose_repo",
        "open_issue",
    ),  # fmt: skip
}
MAX_SUGGESTED = 2


def suggested(wanted: str, goal: dict, needs: list[dict]) -> list[dict]:
    """The buttons for one step an answer suggests about a goal. wanted: the action the model named for its
    own words. needs: what the goal's records say it needs now (for_goal, uncut).

    A step that changes something is offered only as the records support it: the goal's needs of that kind,
    `MAX_SUGGESTED` at most. When the records hold none, the suggestion is not dropped, since the answer still
    said it: the button opens the goal, where the operator sees why. A step that only looks opens the goal's
    page, named for what the answer said to look at."""
    look = {"action": "open_goal", "says": "goal", "what": "", "ref": "", "task_id": "", "pr_url": ""}
    look |= {"goal_id": goal["id"], "label": goal.get("label") or ""}
    if wanted == "open_plan" and plan_pass.planning(goal):
        return [{**look, "says": "plan"}]
    if wanted == "next_steps" and goal["status"] in ("met", "canceled"):
        return [{**look, "says": "next_steps"}]
    matched = [need for need in needs if need["action"] in _ANSWERS.get(wanted, ())]
    return matched[:MAX_SUGGESTED] or [look]
