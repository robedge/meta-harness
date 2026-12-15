"""Each repo's health, for the console's Repos page and the marker beside a repo wherever it is picked.

    GET /v1/repos/health    every repo with an open goal or a registry entry: its base, its checks, the work
                            there, what went live last, and its settings

A repo's own checks and deploy say what its owners count as good and as live (docs/technical-design.md).
This reads what the run service and the planner already record of them, and decides nothing: the base's
standing checks (`base_check_ran`), the fix task for a failing base (`planner.base_fix`), the checks re-run
for failing by chance (`remedy_applied`), and the merges a deploy check said were live (`merge_checks`).
The answer is kept by who may see it and dropped by a change to a repo's base or checks (`kept.py`). The code
host is read by a repeating pass, never while a page waits, once a repo has been read. That one read serves every
caller, so what it says of a repo is shown only to a caller who may read the repo on GitHub (`_shown`). It is
kept in `kept.py` too, as each repo's last good read, so a repo that left every open goal and the registry drops
out once the pass stops reading it.
"""

import asyncio
import logging
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime, timedelta
from typing import Any

from fastapi import Depends, FastAPI

from meta_harness import db, kept, owners, said
from meta_harness.planner import base_fix, reach, repos, store
from meta_harness.run_service import base_repair
from meta_harness.supervisor.goals import goal_standing

log = logging.getLogger("meta_harness.planner")
# The goals whose repos are listed: every one that is not over.
OPEN = ("planning", "active", "stalled", "budget_exhausted")
# A task in one of these has ended: it is no longer work in its repo.
ENDED = ("closed", "canceled")
# How far back a re-run counts, and how many of the newest events of a kind are read for the whole page.
RERUN_DAYS = 7
EVENTS_READ = 300
RERUN = "rerun_checks"
# How a base stands on the Repos page, its marker and the failing count: failing when a check failed, stopped when
# every check that did not pass stopped where the code is not to blame, and passing otherwise. Only failing counts.
PASSING, FAILING, STOPPED = "passing", "failing", "stopped"


def _newest(events: Any, event_type: str) -> list[dict]:
    page = events.read(0, EVENTS_READ, before_position=2**62, event_type=event_type)["events"]
    return sorted(page, key=lambda e: e["position"])


def bases(events: Any) -> dict[str, dict]:
    """Each repo's base as its standing checks last said: the commit, each check with whether it passed and
    where that was said (the sandbox, or the code host's own checks), and the goal whose task ran a failing
    one. The newest result for a check stands."""
    found: dict[str, dict] = {}
    for event in _newest(events, "base_check_ran"):
        payload = event.get("payload") or {}
        repo = str(payload.get("repo") or "").lower()
        command = str(payload.get("command") or "")
        if not repo or not command:
            continue
        base = found.setdefault(repo, {"commit": "", "checks": {}, "goal_id": ""})
        base["commit"] = str(payload.get("commit") or "")
        base["checks"][command] = {
            "command": command,
            "passed": bool(payload.get("passed")),
            "on": "code_host" if payload.get("source") == "code_host" else "sandbox",
        }
        if not payload.get("passed"):
            base["goal_id"] = str(payload.get("goal_id") or "")
    for base in found.values():
        checks = list(base["checks"].values())
        base["checks"] = checks
        base["failing"] = [c["command"] for c in checks if not c["passed"]]
        # A check in the sandbox fails or passes: only the code host's own checks stop (_with_host).
        base["stopped"] = []
        base["state"] = FAILING if base["failing"] else PASSING
        if not base["failing"]:
            base["goal_id"] = ""
    return found


def _with_host(base: dict | None, kept: dict | None) -> dict | None:
    """The base with the code host's own checks that did not pass there after a rerun. Which of them failed and which
    stopped is the needs list's own rule (base_repair.failed_and_stopped), so the Repos page and its marker say what the
    operator is asked about. A failure fails the base. A stop leaves it stopped, which counts as no failure: it is
    listed apart, each with the sentence the Checks tab gives a pull request's stopped check (said.stopped_line_of). A
    row with no checks kept reads as failing, as every row did before stops were told apart."""
    if kept is None or kept["state"] != base_repair.FAILED:
        return base
    checks = kept["checks"] or []
    failed, stopped = base_repair.failed_and_stopped(checks)
    had = base or {"checks": [], "failing": [], "stopped": [], "goal_id": ""}
    failing = [*had["failing"], *(str(check["name"]) for check in failed)]
    return {
        **had,
        "state": FAILING if failing or not stopped else STOPPED,
        "commit": kept["commit_sha"],
        "checks": [*had["checks"], *({"command": str(c["name"]), "passed": False, "on": "code_host"} for c in checks)],
        "failing": failing,
        "stopped": [*had["stopped"], *({"command": str(c["name"]), "said": said.stopped_line_of(c)} for c in stopped)],
        "goal_id": kept["goal_id"] or had["goal_id"],
    }


def reruns(events: Any, repo_of: Callable[[str], str], now: datetime | None = None) -> dict[str, dict[str, int]]:
    """For each repo, how often each check was re-run for failing by chance in the last RERUN_DAYS days."""
    since = (now or datetime.now(UTC)) - timedelta(days=RERUN_DAYS)
    found: dict[str, dict[str, int]] = {}
    for event in _newest(events, "remedy_applied"):
        payload = event.get("payload") or {}
        if payload.get("remedy") != RERUN or not _after(event, since):
            continue
        repo = repo_of(str(event.get("task_id") or ""))
        if not repo:
            continue
        for name in _rerun_names(payload):
            counts = found.setdefault(repo.lower(), {})
            counts[name] = counts.get(name, 0) + 1
    return found


def _rerun_names(payload: dict) -> list[str]:
    """The checks a re-run ran again: the names its event holds as data (remedy_applied v2,
    run_service/checks_again.py record). An event from before them says them only in its words, "tests, lint failed on
    1a2b3c4", which are read the way they were written then."""
    if isinstance(payload.get("checks"), list):
        return [str(name) for name in payload["checks"] if str(name)]
    names = str(payload.get("because") or "").split(" failed on ")[0]
    return [name for name in (n.strip() for n in names.split(",")) if name]


def _after(event: dict, since: datetime) -> bool:
    at = str(event.get("time_utc") or "")
    if not at:
        return True
    try:
        return datetime.fromisoformat(at.replace("Z", "+00:00")) >= since
    except ValueError:
        return True


def last_live(events: Any, task_of: Callable[[str], dict | None]) -> dict[str, dict]:
    """For each repo, the newest merge its deploy check said was live: the task, its title and when."""
    found: dict[str, dict] = {}
    for event in _newest(events, "merge_checks"):
        if (event.get("payload") or {}).get("live") is not True:
            continue
        task = task_of(str(event.get("task_id") or ""))
        if not task or not task.get("repo"):
            continue
        found[str(task["repo"]).lower()] = {
            "task_id": task["id"],
            "title": task.get("name") or task.get("title") or "",
            "at": event.get("time_utc") or "",
            "deploy_check": (event.get("payload") or {}).get("deploy_check") or "",
        }
    return found


def _fix(repo: str) -> dict | None:
    """The repo's fix for a failing base: its issue and task once started, or that its goal's operator is asked."""
    row = base_fix.row_of(repo)
    if row is None:
        return None
    if not row["ref"]:
        return {"asked": True, "goal_id": row["goal_id"], "ref": "", "task_id": "", "open": True}
    if row["why"]:
        # Its fix task did not repair it: its goal's operator is asked what to do next.
        return {"asked": True, "goal_id": row["goal_id"], "ref": row["ref"], "task_id": "", "open": True}
    with db.session(autocommit=True) as conn:
        link = conn.execute("SELECT task_id, state FROM planner.issue_link WHERE ref = %s", (row["ref"],)).fetchone()
    return {
        "asked": False,
        "goal_id": row["goal_id"],
        "ref": row["ref"],
        "task_id": (link[0] if link else "") or "",
        "open": bool(link) and link[1] == "open",
    }


def gather(
    tasks: Any,
    events: Any,
    usual: dict[str, dict[str, int]],
    deploys: dict[str, dict] | None = None,
    names: dict[str, list[str]] | None = None,
) -> list[dict]:
    """Every repo with an open goal or a registry entry, a failing base first, then by name. usual: each
    repo's checks with how long each usually takes, as far as they are known. deploys: each repo's deploy job
    on its default branch's newest commit (last_deploy in the planner service). names: each repo's check
    names on that commit, running ones too, where the deploy job is looked for."""
    with db.session(autocommit=True) as conn:
        goals = store.list_goals(conn, list(OPEN))
    registered = repos.registry()
    by_task: dict[str, dict | None] = {}
    work: dict[str, dict] = {}
    for goal in goals:
        try:
            its_tasks = tasks.list(None, goal["id"], None)
        except Exception as err:  # noqa: BLE001 - one goal's tasks unread: its repos are still listed
            log.warning(
                "repo health: could not list goal %s's tasks: %s", goal["id"], err, extra={"problem": "outside"}
            )
            its_tasks = []
        for task in its_tasks:
            by_task[task["id"]] = task
        for name in goal.get("repos") or []:
            entry = work.setdefault(name.lower(), {"name": name, "goals": [], "tasks": 0, "pulls": 0})
            entry["goals"].append(
                {
                    "id": goal["id"],
                    "title": goal.get("title") or (goal.get("statement") or "")[:80],
                    "status": goal.get("status") or "",
                    # The outside system the goal's work waits on (supervisor/goals.py), or None.
                    "outside": goal_standing(goal.get("status") or "", its_tasks)["outside"],
                }
            )
            running = [t for t in its_tasks if str(t.get("repo") or "").lower() == name.lower()]
            running = [t for t in running if t.get("status") not in ENDED and t.get("task_type") != "plan"]
            entry["tasks"] += len(running)
            entry["pulls"] += sum(1 for t in running if t.get("pr_url"))

    def task_of(task_id: str) -> dict | None:
        if task_id and task_id not in by_task:
            try:
                by_task[task_id] = tasks.get(task_id)
            except Exception:  # noqa: BLE001 - a task that cannot be read names no repo
                by_task[task_id] = None
        return by_task.get(task_id)

    based = bases(events)
    rerun = reruns(events, lambda task_id: str((task_of(task_id) or {}).get("repo") or ""))
    live = last_live(events, task_of)
    titles = {g["id"]: g.get("title") or (g.get("statement") or "")[:80] for g in goals}
    with db.session(autocommit=True) as conn:
        alerts = dict(conn.execute("SELECT repo, count(*) FROM planner.security_alert GROUP BY repo").fetchall())
    found = []
    for key in sorted({*work, *registered}):
        entry = registered.get(key)
        name = entry.name if entry else work[key]["name"]
        base = _with_host(based.get(key), base_repair.current(key))
        times = usual.get(key) or {}
        found_deploy = repos.found_deploy_check((names or {}).get(key) or times)
        found.append(
            {
                "repo": name,
                "registered": entry is not None,
                "default_checks": list(entry.default_checks) if entry else [],
                # The deploy check the settings name, else the one Muxxy found among the default branch's checks.
                "deploy_check": (entry.deploy_check if entry else "") or found_deploy,
                "deploy_check_found": not (entry and entry.deploy_check) and bool(found_deploy),
                "base": {**base, "found_by": titles.get(base["goal_id"], "")} if base else None,
                # The outside system the base's failed checks are held by: they failed during its outage and
                # count for nothing until they have run again (run_service/base_repair.py). None when not held.
                "held_by": base_repair.held_by(key) or None,
                "fix": _fix(name) if base and base["state"] == FAILING else None,
                # The slowest check: they run side by side, so the wait is its.
                "usual_seconds": max(times.values()) if times else None,
                "reruns": [{"check": c, "times": n} for c, n in sorted((rerun.get(key) or {}).items())],
                "goals": (work.get(key) or {}).get("goals", []),
                "tasks": (work.get(key) or {}).get("tasks", 0),
                "pulls": (work.get(key) or {}).get("pulls", 0),
                "live": live.get(key),
                # The deploy job's newest run on the default branch, whoever merged: what last went live.
                "deployed": (deploys or {}).get(key),
                # The security alerts filed as issues for it (planner/security_alerts.py).
                "alerts": alerts.get(key, 0),
            }
        )
    return sorted(found, key=lambda r: (not (r["base"] and r["base"]["state"] == FAILING), r["repo"].lower()))


async def _shown(who: str) -> set[str] | None:
    """The repos, lowercased, whose check names, check times and last deploy the caller is shown; None for every
    repo. The code host is read once for every caller, so a console user held to their own GitHub access sees
    them only for a repo that access reaches (`reach.py`). An admin sees every repo's."""
    if owners.asking_admin() or not reach.own_access():
        return None
    return set(await reach.repos_of(who, write=False))


# How often the checks each repo shows are read again from the code host, off any page's wait.
RENEW_SECONDS = 30.0
# The most a kept answer stands without an event dropping it.
KEPT_SECONDS = 60.0
# How long the code host's last good read of a repo is shown once the pass stops renewing it: a repo that left
# every open goal and the registry drops out after this long.
LAST_READ_SECONDS = 600.0
# Who the code host's reads are kept for: one read serves every caller, and `_shown` holds each answer to the
# repos its caller may read.
EVERY_CALLER = "every caller"


def register(
    app: FastAPI,
    operator: Any,
    tasks: Any,
    events: Any,
    usual_seconds: Callable[[str], Awaitable[dict[str, int]]],
    last_deploy: Callable[[str, str], Awaitable[dict | None]] | None = None,
    check_names: Callable[[str], Awaitable[list[str]]] | None = None,
) -> None:
    """Adds the route and `app.state.renew_repo_health`, the turn of the pass that reads the code host again.

    The answer is kept by who may see it (`kept.py`) and dropped by a change to a repo's base or checks. What
    the code host said of each repo is kept apart, as its last good read, and renewed by the pass, so a page's
    read never waits on the code host once it has been read, and an unreachable host leaves the last read in
    place for LAST_READ_SECONDS. Each answer holds it only for the repos its caller is shown (`_shown`)."""
    answers = kept.Answers()
    # Each repo's usual check times, check names and last deploy as the code host last said them.
    host = kept.Answers()

    def names() -> list[str]:
        with db.session(autocommit=True) as conn:
            goals = store.list_goals(conn, list(OPEN))
        return sorted(
            {name for g in goals for name in g.get("repos") or []} | {r.name for r in repos.registry().values()}
        )

    async def read_host(name: str) -> tuple[tuple[dict[str, int], list[str], dict | None], bool]:
        usual = await usual_seconds(name)
        every = await check_names(name) if check_names is not None else []
        listed = repos.get(name)
        deploy = (listed.deploy_check if listed else "") or repos.found_deploy_check(every or usual)
        ran = await last_deploy(name, deploy) if deploy and last_deploy is not None else None
        # A read that finds no checks leaves the last good one in place.
        return (usual, every, ran or None), bool(usual) or host.last((name.lower(),), EVERY_CALLER) is None

    async def renew_one(name: str) -> tuple[dict[str, int], list[str], dict | None] | None:
        """Read one repo from the code host, and keep the read as its last good one. A read that fails, or finds
        no checks, leaves what was kept. None when it fails."""
        try:
            return await host.answer_async(
                (name.lower(),),
                EVERY_CALLER,
                lambda: read_host(name),
                last_good=LAST_READ_SECONDS,
                renew=True,
            )
        except Exception as err:  # noqa: BLE001 - the code host's failure leaves the last answer in place
            log.warning(
                "repo health: could not read %s from the code host: %s", name, err, extra={"problem": "outside"}
            )
            return None

    async def renew() -> None:
        """One turn of the pass that reads every repo's checks again."""
        for name in await asyncio.to_thread(names):
            if "/" in name and not name.startswith(("/", ".")):
                await renew_one(name)

    app.state.renew_repo_health = renew

    async def build(who: str) -> tuple[dict, bool]:
        usual: dict[str, dict[str, int]] = {}
        deploys: dict[str, dict] = {}
        every: dict[str, list[str]] = {}
        shown = await _shown(who)
        for name in await asyncio.to_thread(names):
            if "/" in name and not name.startswith(("/", ".")):
                key = name.lower()
                if shown is not None and key not in shown:
                    # Its row has Muxxy's own data, and no check names, check times or last deploy.
                    continue
                # The page waits on the code host only for a repo it has no read of yet.
                found = host.last((key,), EVERY_CALLER) or await renew_one(name)
                usual[key], every[key], ran = found or ({}, [], None)
                if ran:
                    deploys[key] = ran
        found = await asyncio.to_thread(gather, tasks, events, usual, deploys, every)
        # A base whose failed checks an outage holds is not counted as failing (run_service/base_repair.py), nor one
        # whose checks only stopped (_with_host).
        failing = sum(1 for r in found if r["base"] and r["base"]["state"] == FAILING and not r["held_by"])
        return {"repos": found, "failing": failing}, True

    @app.get("/v1/repos/health")
    async def repos_health(who: str = Depends(operator)) -> dict:
        """Each repo with an open goal or a registry entry, a failing base first: how its base stands, how long
        its checks usually take and which were re-run for failing by chance, the work there, the last change
        its deploy check said was live, and its settings. A base is passing, failing or stopped (_with_host): a
        stopped one's checks stopped before they finished, each listed in `stopped` with how, and none failed.
        `failing` counts the repos whose base fails, so a stopped one is not counted."""
        return await answers.answer_async(
            ("repos",),
            kept.audience(owners.asking_admin(), who),
            lambda: build(who),
            kinds=("repo",),
            seconds=KEPT_SECONDS,
        )
