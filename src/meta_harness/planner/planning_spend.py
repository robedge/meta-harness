"""What planning has spent on a goal without being asked, against the most it may.

One planning run has its own spend limit (the planning configuration's `max_usd`). But the planner starts
runs of its own after the one an operator asked for: one that continues a plan stopped at a limit, each resize
round, a fix for the plan's gaps. Each is the obvious next step and is taken without asking, and together
they had no limit. So they share one, `max_unasked_usd`: what planning may spend on a goal by itself.

The count starts again with each planning run an operator asks for (a new goal's first plan, Plan again), since
that is a person choosing to spend, and a replan can be as large as the plan before it. For a watching goal it
starts again with each intake too (intake.py): a goal that runs for months plans its new issues by itself, and
what one intake may spend unasked is what one plan may. For a goal with a budget
it starts again with each run that plans the goal's later work too (later_work.py): the plan a person approved
named that work, the budget bounds it, and each such run plans a few tasks, as a first plan does. A goal with
no budget has no such bound, so its count runs on. Reaching the limit
starts nothing more: the plan stays as it is, and its page asks the operator, whose asking starts the count
again.

Beside what a run costs, how many start is limited too (runaway): a goal that starts more planning runs in an
hour than any goal should has met a defect in Muxxy, and starts no more, whoever each run is recorded as. A
goal once planned itself again every minute, each run recorded as its owner's, so the limit above counted
none of them (VL-15333).

A run is the planner's own when its external ref says so: `...:continue`, `...:resizeN`, `...:reviewN`,
`...:later`, `...:repos` (linked_repos.py), `plan-fix:...`, `plan-review:...`. A review an operator asks for is `plan-review-asked:...`, and is theirs.
"""

import re
from datetime import UTC, datetime, timedelta
from decimal import Decimal, InvalidOperation
from typing import Any

from meta_harness.events import pages

# What planning may spend on a goal without asking, when the planning configuration does not say.
DEFAULT_MAX_UNASKED_USD = Decimal("12.00")
# The task types that are planning.
PLANNING_TYPES = ("plan",)
# The most planning runs one goal may start in an hour. Its plan, its resize rounds, its reviews and their
# revisions come to under ten, and a person asks for a few more.
MAX_RUNS_AN_HOUR = 20
_UNASKED = re.compile(r"(:continue|:resize\d+|:review\d+|:later|:repos)$|^plan-fix:|^plan-review:")
# The run that plans a goal's later work (later_work.ref).
_LATER = re.compile(r":later$")


def is_unasked(task: dict, events: Any = None) -> bool:
    """Whether Muxxy started this planning task itself, using its recorded requester when available."""
    if events is not None:
        event_type = (
            "plan_review_started" if str(task.get("external_ref") or "").startswith("plan-review") else "plan_requested"
        )
        try:
            found = [
                event
                for event in pages.every(events.read, event_type=event_type)
                if str((event.get("payload") or {}).get("task_id") or "") == str(task.get("id") or "")
            ]
        except AssertionError:
            # Older event test doubles only know about attempt events. Keep the external ref fallback for them.
            found = []
        if found:
            return str(found[-1].get("actor") or "") == "planner"
    return bool(_UNASKED.search(str(task.get("external_ref") or "")))


def limit(config: dict[str, Any]) -> Decimal:
    """The most planning may spend on a goal without asking. A configuration from before the setting has none,
    and gets the default: a limit is never left off."""
    try:
        found = Decimal(str(config.get("max_unasked_usd", DEFAULT_MAX_UNASKED_USD)))
    except InvalidOperation:
        return DEFAULT_MAX_UNASKED_USD
    return found if found > 0 else DEFAULT_MAX_UNASKED_USD


def check(config: dict[str, Any]) -> list[str]:
    """What is wrong with the setting, for the planning configuration's check; empty when it is fine or absent."""
    if "max_unasked_usd" not in config:
        return []
    try:
        if Decimal(str(config["max_unasked_usd"])) > 0:
            return []
    except InvalidOperation:
        pass
    return ["max_unasked_usd must be an amount above 0: the most planning may spend on a goal without asking"]


def _started(task: dict) -> datetime | None:
    try:
        at = datetime.fromisoformat(str(task.get("created_at") or "").replace("Z", "+00:00"))
    except ValueError:
        return None
    return at if at.tzinfo else at.replace(tzinfo=UTC)


def runaway(goal_id: str, tasks: Any, now: datetime | None = None) -> str | None:
    """Why no planning run may start for the goal now, whoever asks; None when one may. A goal that started
    more planning runs in the last hour than any goal should is planning itself over and over."""
    since = (now or datetime.now(UTC)) - timedelta(hours=1)
    planning = [t for t in tasks.list(None, goal_id, None) if t.get("task_type") in PLANNING_TYPES]
    recent = sum(1 for t in planning if (at := _started(t)) is not None and at >= since)
    if recent < MAX_RUNS_AN_HOUR:
        return None
    return (
        f"this goal started {recent} planning runs in the last hour, and {MAX_RUNS_AN_HOUR} is the most any "
        "goal may. No more start until some of them are an hour old. That many means Muxxy is planning the "
        "goal over and over, which is a defect: cancel the goal if it goes on, and report it"
    )


def unasked(goal_id: str, tasks: Any, events: Any, since: datetime | None = None, from_later: bool = False) -> Decimal:
    """What the planner's own runs have spent on the goal since the last planning run an operator asked for.
    since: when the goal's open intake started, before which no run is counted (intake.py). from_later: the
    count also starts again at the newest run that planned the goal's later work, that run included."""
    planning = [t for t in tasks.list(None, goal_id, None) if t.get("task_type") in PLANNING_TYPES]
    if since is not None:
        # A run whose start is unknown is counted: a limit errs toward stopping.
        planning = [t for t in planning if (at := _started(t)) is None or at >= since]
    planning.sort(key=lambda t: str(t.get("created_at") or ""))
    last_asked = max((i for i, t in enumerate(planning) if not is_unasked(t, events)), default=-1)
    first = last_asked + 1
    if from_later:
        first = max(
            first,
            max((i for i, t in enumerate(planning) if _LATER.search(str(t.get("external_ref") or ""))), default=0),
        )
    spent = Decimal(0)
    for task in planning[first:]:
        ended = pages.every(events.read, task_id=task["id"], event_type="attempt_finished")
        spent += sum((Decimal(str((e.get("payload") or {}).get("spent_usd") or 0)) for e in ended), Decimal(0))
    return spent


def refusal(goal: dict, config: dict[str, Any], tasks: Any, events: Any, later: bool = False) -> str | None:
    """Why the planner may not start another run of its own on the goal now; None when it may. The goal has
    started more planning runs than any goal should (runaway), planning has spent what it may without asking,
    or the goal's budget is used up. later: the run asked about plans the goal's later work, which starts the
    count again for a goal with a budget, so only the first and the last can refuse it."""
    if why := runaway(goal["id"], tasks):
        return why
    budgeted = goal.get("max_usd") is not None
    if later and budgeted:
        return over_budget(goal)
    most = limit(config)
    spent = unasked(goal["id"], tasks, events, _intake_start(goal), from_later=budgeted)
    if spent >= most:
        return (
            f"planning has spent ${spent.quantize(Decimal('0.01'))} of the ${most} it may spend on this goal "
            "without asking. Plan again on the plan's page starts the count again"
        )
    return over_budget(goal)


def over_budget(goal: dict) -> str | None:
    """Why the goal's budget allows no more planning; None when it does. Also asked before an intake starts."""
    budget, used = goal.get("max_usd"), goal.get("spent_usd")
    if budget is not None and used is not None and Decimal(str(used)) >= Decimal(str(budget)):
        return f"the goal has spent its ${budget} budget. Raise the budget on the goal's page to plan further"
    return None


def _intake_start(goal: dict) -> datetime | None:
    """When the goal's open intake started (intake.py); None when it has none."""
    return _started({"created_at": goal["intake_at"]}) if goal.get("intake_at") else None
