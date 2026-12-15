"""A check whose time limit is too low is its repo's, like a failing base (docs/technical-design.md).

A pull request's check that stops twice at a time limit under twice its usual time ends the task's review loop
(supervisor/failures.py of_check, CHECK_LIMIT_LOW), and the default branch's repair keeps the same finding for a check
there (run_service/base_repair.py). No change to the code lifts it: the limit is set in the repo's workflow file. So
each such task waits for the repo (supervisor/rules.py _limit_low), and what needs the operator lists the repo's limit
once, however many tasks wait, under one goal (`needs_of`). Its button starts the one task that raises it: an issue
filed once for the repo, the check and the limit (`start`), as a failing base gets its fix task (planner/base_fix.py).
That task's change to the workflow file is approved as any other is. Once the default branch has a workflow change a
waiting task's pull request does not stand on, the Task Manager sends the task back through its checks
(supervisor/loop.py _limit_facts).

    POST /v1/goals/{id}/check-limit   start the task that raises each limit this goal's need names

Nothing here has a table of its own. `of_repos` works the need out from the tasks that wait, the base's repair rows
(planner.base_fix) and the issues filed to raise a limit (planner.filing, planner.issue_link): the needs list and the
button ask it. It is made of three parts, each the one answer to its question, which the others ask too: whether a
task waits on a repo's limit (`of_task`, which the Task Manager asks of each task), whether a base row's check stopped
at one (`too_low`, through `apart`, which the default branch's own need asks: planner/base_fix.py needs_asking), and
which open issue raises it (`raising`, which the Task Manager asks to name what a task waits for).
"""

import asyncio
import logging
import math
import shlex
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from typing import Any

from fastapi import Depends, FastAPI
from psycopg.rows import dict_row

from meta_harness import code_hosts, db, errors, said, work
from meta_harness.planner import filings, goal_moves, store
from meta_harness.supervisor import failures
from meta_harness.trackers.base import TrackerError

log = logging.getLogger("meta_harness.planner")
# The need's action (planner/actions.py ASKS).
ACTION = "raise_check_limit"


@dataclass(frozen=True)
class Check:
    """A check whose time limit is too low, as its records say: its name as the code host shows it, its limit and its
    usual time in seconds."""

    name: str
    limit_seconds: int
    usual_seconds: int

    @property
    def key(self) -> tuple[str, int]:
        """What makes two records the same finding: the check, by name, at the same limit."""
        return (self.name.lower(), self.limit_seconds)

    @property
    def least_minutes(self) -> int:
        """The lowest limit that leaves room enough, in whole minutes: twice the usual time (failures.ROOM)."""
        return max(1, math.ceil(failures.ROOM * self.usual_seconds / 60))


@dataclass
class TooLow:
    """A repo with time limits that are too low: each check once, the tasks that wait on one of them, longest waiting
    first, the goal its need is listed under, and the open issue that raises each limit, by the check's key."""

    repo: str
    checks: list[Check] = field(default_factory=list)
    # Each waiting task's id, with the key of the check it waits on, longest waiting first.
    tasks: list[tuple[str, tuple[str, int]]] = field(default_factory=list)
    goal_id: str = ""
    raising: dict[tuple[str, int], str] = field(default_factory=dict)

    @property
    def unraised(self) -> list[Check]:
        """The checks no open issue raises yet: what the need names and its button files."""
        return [check for check in self.checks if check.key not in self.raising]

    def waiting(self, checks: Iterable[Check]) -> list[str]:
        """The tasks that wait on any of these checks."""
        keys = {check.key for check in checks}
        return [task_id for task_id, key in self.tasks if key in keys]


def of_task(task: Mapping[str, Any]) -> Check | None:
    """The check a task waits on when its review loop ended on a time limit that is too low (failures.check_stop), as
    its record keeps it (run_service/workflows.py _stop_facts): the first check named, with the limit and usual time
    recorded. None for any other task."""
    if failures.check_stop(dict(task)) != failures.CHECK_LIMIT_LOW:
        return None
    facts = task.get("reason_facts") or {}
    names = facts.get("check")
    name = str((names[0] if names else "") if isinstance(names, list) else names or "")
    return _check(name, facts.get("limit_seconds"), facts.get("usual_seconds"))


def too_low(check: Mapping[str, Any]) -> bool:
    """Whether a check the default branch's repair keeps (run_service/base_repair.py _evidence) stopped at a time limit
    that is too low: what failures.of_check said of it."""
    return check.get("next") == failures.LIMIT_TOO_LOW


def apart(row: dict) -> dict:
    """The default branch's repair row (planner.base_fix) without its checks whose time limit is too low: those are the
    repo's limit, listed apart from the base's other findings (planner/actions.py for_bases)."""
    return {**row, "checks": [check for check in row.get("checks") or [] if not too_low(check)]}


def _check(name: str, limit: Any, usual: Any) -> Check | None:
    """A Check from a record's values; None when it lacks one, which no sentence or issue could name."""
    try:
        limit_seconds, usual_seconds = int(float(limit or 0)), int(float(usual or 0))
    except (TypeError, ValueError):
        return None
    if not name or limit_seconds <= 0 or usual_seconds <= 0:
        return None
    return Check(name, limit_seconds, usual_seconds)


def check_key(repo: str, check: Check) -> str:
    """The filing key of the raise of one check's limit in a repo (filings.hold): a raise of a limit is the repo's, so
    it names no goal."""
    name, limit = check.key
    return f"check-limit:{repo.lower()}:{name}:{limit}"


def filing_key(repo: str, checks: list[Check]) -> str:
    """The filing key of the one issue that raises these checks' limits in a repo (filings.once)."""
    if len(checks) == 1:
        return check_key(repo, checks[0])
    named = ";".join(f"{name}:{limit}" for name, limit in sorted(check.key for check in checks))
    return f"check-limit:{repo.lower()}:{named}"


def of_repos(repos: Iterable[str] | None = None) -> dict[str, TooLow]:
    """Each repo, of these or of all, with a time limit that is too low, by its name in lowercase: from the open tasks of
    goals the reader may see that wait on one, and the default branch's repair rows that still fail on one. The same
    check at the same limit is one line, with the longest usual time any record gives. Its need goes under the goal of
    the task that has waited longest, among goals whose needs are listed, else under the goal that holds the base's
    repair (planner/base_fix.py). Which issue raises each limit is read for every goal (raising), since the limit is
    the repo's."""
    wanted = sorted({repo.lower() for repo in repos}) if repos is not None else None
    if wanted == []:
        return {}
    found: dict[str, TooLow] = {}
    usual: dict[tuple[str, tuple[str, int]], Check] = {}
    first_goal: dict[str, str] = {}

    def add(repo: str, check: Check) -> TooLow:
        entry = found.setdefault(repo.lower(), TooLow(repo))
        held = usual.get((repo.lower(), check.key))
        if held is None or check.usual_seconds > held.usual_seconds:
            usual[(repo.lower(), check.key)] = check
        return entry

    from meta_harness.planner.needs import OPEN  # not at module level: the needs read the actions, which read this

    for task in _waiting(wanted):
        check = of_task(task)
        if check is None:
            continue
        entry = add(str(task["repo"]), check)
        entry.tasks.append((str(task["id"]), check.key))
        if task.get("goal_status") in OPEN and str(task["repo"]).lower() not in first_goal:
            first_goal[str(task["repo"]).lower()] = str(task["goal_id"])
    for row in _bases(wanted):
        for kept in row["checks"]:
            check = _check(str(kept.get("command") or ""), kept.get("limit_seconds"), kept.get("usual_seconds"))
            if check is not None:
                add(str(row["repo"]), check)
        if row.get("goal_status") in OPEN:
            first_goal.setdefault(str(row["repo"]).lower(), str(row["goal_id"]))
    for (repo, _key), check in usual.items():
        found[repo].checks.append(check)
    raised = raising({repo: entry.checks for repo, entry in found.items()})
    for repo, entry in found.items():
        entry.checks.sort(key=lambda c: c.key)
        entry.goal_id = first_goal.get(repo, "")
        entry.raising = raised.get(repo, {})
    return found


def _waiting(repos: list[str] | None) -> list[dict]:
    """The open tasks that waited on a time limit that is too low, longest waiting first, with their goal's status."""
    where = "AND lower(t.repo) = ANY(%(repos)s)" if repos is not None else ""
    with db.session(autocommit=True) as conn, conn.cursor(row_factory=dict_row) as cur:
        cur.execute(
            "SELECT t.id, t.goal_id, t.repo, t.status, t.reason_kind, t.reason_facts, g.status AS goal_status "
            "FROM tasks.task t LEFT JOIN planner.goal g ON g.id = t.goal_id "
            "WHERE t.status = 'review_unresolved' "
            "AND (t.reason_kind = %(cause)s OR t.reason_facts->>'cause' = %(cause)s) "
            f"{where} ORDER BY t.status_changed_at, t.id",
            {"cause": failures.CHECK_LIMIT_LOW, "repos": repos},
        )
        return cur.fetchall()


def _bases(repos: list[str] | None) -> list[dict]:
    """The default branch's repair rows whose base still fails with a check whose time limit is too low, each with only
    those checks and its goal's status."""
    from meta_harness.planner import base_fix

    where = "WHERE lower(b.repo) = ANY(%(repos)s)" if repos is not None else ""
    with db.session(autocommit=True) as conn, conn.cursor(row_factory=dict_row) as cur:
        cur.execute(
            "SELECT b.repo, b.goal_id, b.checks, g.status AS goal_status "
            f"FROM planner.base_fix b LEFT JOIN planner.goal g ON g.id = b.goal_id {where} ORDER BY b.found_at",
            {"repos": repos},
        )
        rows = cur.fetchall()
    found = []
    for row in rows:
        checks = [check for check in row["checks"] or [] if check.get("host") and too_low(check)]
        if checks and base_fix.still_fails(row["repo"]):
            found.append({**row, "checks": checks})
    return found


def raising(checks: Mapping[str, Iterable[Check]]) -> dict[str, dict[tuple[str, int], str]]:
    """For each repo, the open issue that raises each of these checks' limits, by the check's key: one filed for it
    (filings.hold) that a goal that has not ended still holds. Read for every goal, as the deployment, since a limit
    is the repo's whichever goal raises it."""
    keys = {check_key(repo, check): (repo, check.key) for repo, listed in checks.items() for check in listed}
    if not keys:
        return {}
    asking = work.Work.for_deployment("the issues that raise a repo's time limit")
    with db.session(asking, autocommit=True) as conn:
        rows = conn.execute(
            "SELECT f.key, f.ref FROM planner.filing f JOIN planner.issue_link l ON l.ref = f.ref "
            "JOIN planner.goal g ON g.id = l.goal_id "
            "WHERE f.key = ANY(%s) AND l.state = 'open' AND l.set_aside IS NULL AND NOT g.status = ANY(%s)",
            (list(keys), list(goal_moves.ENDED)),
        ).fetchall()
    found: dict[str, dict[tuple[str, int], str]] = {}
    for key, ref in rows:
        repo, check = keys[key]
        found.setdefault(repo, {})[check] = ref
    return found


def needs_of(goal: dict) -> list[TooLow]:
    """The repos whose time limit this goal's operator is asked to have raised: listed under this goal, with a check
    no open issue raises yet. At every level of autonomy, since a repo's time limit is the repo's to raise."""
    from meta_harness.planner.needs import OPEN

    if goal.get("status") not in OPEN:
        return []
    found = of_repos(goal.get("repos") or [])
    return [entry for entry in found.values() if entry.goal_id == goal["id"] and entry.unraised]


def said_of(entry: TooLow) -> str:
    """The need's sentence: the repo, each check whose limit no open issue raises, with its limit and usual time
    (said.limit_too_low), and how many tasks wait for it."""
    checks = entry.unraised
    lines = "; ".join(said.limit_too_low(check.name, check.limit_seconds, check.usual_seconds) for check in checks)
    count = len(entry.waiting(checks))
    them = "it" if len(checks) == 1 else "them"
    waits = f" {count} {'task waits' if count == 1 else 'tasks wait'} for {them} to be raised." if count else ""
    return f"In {entry.repo}, {lines}.{waits}"


def for_goal(goal: dict) -> list[dict]:
    """Each repo whose time limit this goal's operator is asked to have raised, as the need that raises it."""
    return [
        {"what": said_of(entry), "ref": "", "action": ACTION, "task_id": "", "pr_url": "", "repo": entry.repo}
        for entry in needs_of(goal)
    ]


def title(repo: str, checks: list[Check]) -> str:
    """The issue's title: each check whose limit it raises, said as the need says it."""
    lines = "; ".join(said.limit_too_low(check.name, check.limit_seconds, check.usual_seconds) for check in checks)
    return (lines[:1].upper() + lines[1:])[:200]


def body(repo: str, checks: list[Check], waiting: int = 0) -> str:
    """The issue: which checks stop at a time limit that is too low, each with its limit and usual time, how many pull
    requests wait on them now, the limit each needs, where the limit is set, and a command for each that a run can
    prove."""
    now = f" {waiting} {'waits' if waiting == 1 else 'wait'} now." if waiting else ""
    lines = [
        f"These checks of {repo} stop at a time limit that is too low. A pull request whose check stops there waits "
        f"until the limit is raised.{now}",
        "",
    ]
    for check in checks:
        lines.append(
            f"- {said.limit_too_low(check.name, check.limit_seconds, check.usual_seconds)}. Raise its limit to at "
            f"least {said.duration(check.least_minutes * 60)}: twice its usual time."
        )
    lines += [
        "",
        f"Each limit is the `timeout-minutes` of the job that runs the check, in the workflow file under "
        f"{code_hosts.WORKFLOWS_DIR} that defines it. Change only that limit. A limit of twice the usual time leaves "
        f"room for a slow runner, so a check that still stops there is the code's to fix.",
        "",
        f"Paths: {code_hosts.WORKFLOWS_DIR}",
        "",
        "## Acceptance checks",
        "",
        "Each command finds the job that runs one check and passes when its `timeout-minutes` is at least the limit "
        "named above. When it fails, it says which file and job to change.",
        "",
        *(f"- `{acceptance(check)}`" for check in checks),
    ]
    return "\n".join(lines)


# A command a run can prove, with the Python the sandbox has and no package, in statements joined by ";" and with no
# single quote, so the shell takes it as one word. The workflow files' jobs are read as indented blocks under `jobs:`.
# The job is found by its id or its `name:` from the check's name as GitHub shows it: a reusable workflow's check is
# "caller / job", so the part after the last " / ", and a matrix job's name ends in its values in parentheses. Each
# job found must have a `timeout-minutes` of the number or more. A failure names the file and the job, and says to add
# a limit the job lacks.
_STATEMENTS = (
    "import glob,re,sys",
    "n,m=sys.argv[1],int(sys.argv[2])",
    'b=n.split(" / ")[-1].split(" (")[0]',
    'J=[(f,j,c) for f in sorted(glob.glob(".github/workflows/*.y*ml")) for t in [open(f).read()] if "\\njobs:" in t'
    ' for i,j,c in re.findall(r"(?m)^( +)([\\w.-]+):[ \\t]*(?:#.*)?\\n((?:\\1 .*\\n|[ \\t]*\\n)*)",'
    't.split("\\njobs:",1)[1]+"\\n")]',
    'K=[(f,j,c,re.search(r"(?m)^( +)\\S",c).group(1)) for f,j,c in J if c.strip()]',
    'F=[(f,j,re.findall(r"(?m)^"+k+r"timeout-minutes: *[\\"\\x27]?([^\\s#\\"\\x27]+)",c)) for f,j,c,k in K'
    ' if j==b or re.search(r"(?m)^"+k+r"name: *[\\"\\x27]?"+re.escape(b)+r"(?: \\(.*\\))?[\\"\\x27]? *$",c)]',
    'P=(["no job in .github/workflows is named %s"%b] if not F else [])'
    '+["%s: job %s has no timeout-minutes. Add one of %d or more"%(f,j,m) for f,j,t in F if not t]'
    '+["%s: job %s has a timeout-minutes of %s. Raise it to %d or more"%(f,j,t[0],m) for f,j,t in F'
    " if t and not (t[0].isdigit() and int(t[0])>=m)]",
    'print("\\n".join(P) or "ok")',
    "sys.exit(1 if P else 0)",
)
ACCEPTANCE = ";".join(_STATEMENTS)


def acceptance(check: Check) -> str:
    """The command that proves a check's job has a time limit of twice its usual time or more."""
    return f"python3 -c {shlex.quote(ACCEPTANCE)} {shlex.quote(check.name)} {check.least_minutes}"


async def start(goal: dict, entry: TooLow, tracker: Any, events: Any, who: str) -> str:
    """Starts the one task that raises the repo's limits no open issue raises yet, as an issue of the goal that its
    next sweep makes a task (goal_issue.file). Returns the issue's ref.

    Raises:
        TrackerError: The tracker refused the issue. Nothing is started, and the button can be pressed again.
        GoalError: Another open goal holds the issue already.
    """
    from meta_harness.planner import goal_issue  # not at module level: it reads the sweep, which reads the needs

    checks = entry.unraised
    key = filing_key(entry.repo, checks)
    text = body(entry.repo, checks, len(entry.waiting(checks)))
    ref = await goal_issue.file(goal, tracker, entry.repo, key, title(entry.repo, checks), text, who, of_repo=True)
    await filings.hold([check_key(entry.repo, check) for check in checks], entry.repo, ref)
    events.emit(
        "check_limit_raise_started",
        {"goal_id": goal["id"], "repo": entry.repo, "ref": ref, "checks": [check.name for check in checks]},
        actor=who,
        tags={"goal_id": goal["id"]},
    )
    names = ", ".join(check.name for check in checks)
    log.info("goal %s: started %s to raise the time limit of %s in %s", goal["id"], ref, names, entry.repo)
    return ref


def register(app: FastAPI, operator: Any, load: Any, tracker: Any, events: Any) -> None:
    @app.post("/v1/goals/{goal_id}/check-limit")
    async def raise_check_limit(goal_id: str, who: str = Depends(operator)) -> dict:
        """Start the task that raises each repo's time limit this goal's need names (needs_of)."""
        goal = await asyncio.to_thread(load, goal_id)
        found = await asyncio.to_thread(needs_of, goal)
        if not found:
            raise errors.NotNow(
                "no time limit waits to be raised for this goal: the task that raises it was started already, or no "
                "task waits on it now. Reload the page"
            )
        try:
            refs = [await start(goal, entry, tracker, events, who) for entry in found]
        except store.GoalError:
            raise
        except (TrackerError, ValueError) as err:
            raise errors.OutsideError(
                f"the task to raise the time limit could not be started: {err}. Press Raise the limit again"
            ) from err
        return {"goal_id": goal_id, "started": refs}
