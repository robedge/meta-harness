"""What needs the operator, across every goal and task: the one list every page reads.

    GET /v1/needs    everything that waits on the operator now, most urgent first, and apart from it
                     (`waiting`) the work a system outside Muxxy holds, which waits on nobody, and
                     (`informs`) for a sysadmin what Muxxy did on its own, which asks nothing (informs.py)
    POST /v1/sysadmin/informs/read    marks informing items read, so they leave the sysadmin's Inbox

The console once worked this out in seven places, each by its own rules: the browser for the Overview's list
and the header's inbox, the Task Manager for a goal's badge, two prompts' facts for the planner's words, and
more for the buttons. They disagreed on one page: the Overview's report said a plan waited for approval while
the list under it said nothing needed anyone. So one module decides, from the records, and every page that
says or counts what needs the operator reads its answer. A model may write the words around it. It does not
decide whether something needs the operator, or what the button is.

What decides: `actions.for_goal` for a goal (its plan, the planner's fix, its budget, its tasks and its held
issues) and `actions.for_task` for a task of no goal. For a task, the Task Manager's record of who has it
is the word (`actions.waits_on_operator`). Each item has what it asks (`asks`), what it is about (`title`),
one sentence on why (`what`), the action a page offers for it, and the goal and task it concerns.

A page reads the list again when the stream of changes names the needs (`CHANGES` in events/types.py), so it
reads nothing on a pace. Some changes have no event of their own, such as a goal that stood still long enough to
be stuck. The planner's `watch` pass reads the whole list on a pace and tells each change with a
`needs_changed` event.
"""

from meta_harness import inbound
import asyncio
import json
import logging
import threading
from collections.abc import Callable
from typing import Any

from fastapi import Depends, FastAPI
from pydantic import BaseModel, Field

from meta_harness import auth, db, github_user, kept, outside, owners
from meta_harness import said as plain_words
from meta_harness.planner import actions, budget, goal_moves, informs, plan_pass, planning, plans, start_after, store
from meta_harness.supervisor import failures

log = logging.getLogger("meta_harness.planner")

# The goals that can need the operator: every one that is not over. A paused goal's work waits on its resume,
# except a goal that only planned, which waits for Build this plan (goal_moves.planned_only), and a goal that
# waits for others, whose need may be Start now (start_after.py).
OPEN = ("planning", "active", "stalled", "budget_exhausted")
# Every need of a goal, not the few a row on a page shows.
ALL = 50


def missing_scopes(goal: dict) -> list[str]:
    """The scopes in `github_user.SCOPE` that the GitHub connection the goal acts as lacks. None for a goal that
    acts as the GitHub App, for one whose operator has no working connection (that is another need), and for a
    deployment with no connection feature."""
    who = goal.get("acts_as") or ""
    if not who or github_user.settings() is None:
        return []
    from meta_harness.planner import github_api

    row = github_api.row_of(who)
    if row is None or row["state"] != "connected":
        return []
    return github_user.missing_scopes(row["scopes"] or "")


def for_reader(goal: dict, found: list[dict]) -> list[dict]:
    """The goal's needs that the person reading them can answer. A need for a GitHub permission is theirs only
    when the goal acts as their connection (`acts_as`). Its button connects the GitHub account of whoever presses
    it. For anyone else that changes nothing, and the need stays (First principles 6). Work that names nobody,
    such as the planner's watch, reads every need."""
    reader = owners.asking()
    if reader is None or str(goal.get("acts_as") or "").strip().lower() == reader.strip().lower():
        return found
    return [need for need in found if need["action"] != "grant_github"]


def of_goal(goal: dict, tasks: list[dict], most: int = ALL) -> list[dict]:
    """What the goal needs now from the person reading it, from its records and these tasks of its
    (actions.for_goal). Every page that shows a goal's needs reads them here: its list, its Board and the
    Overview.

    The goal is most often read well before its plan (gather_both reads every goal, then each goal's tasks), so
    the plan read decides whether the planner is still writing it (planning.as_read)."""
    from meta_harness.planner import suggestions

    with db.session(autocommit=True) as conn:
        links, plan = store.links(conn, goal["id"]), plans.latest(conn, goal["id"])
        waits = bool(goal.get("start_after"))
        awaited = start_after.standing(conn, goal) if waits else []
        # Whether its Start would find something to plan, which decides whether Start now is its need.
        startable = start_after.startable(conn, goal) if waits else True
    goal, _ = planning.as_read(goal, plan, None)
    suggestion = suggestions.current(goal["id"]) if plan_pass.planning(goal) else None
    if plan_pass.planning(goal):
        from meta_harness.planner import plan_review

        plan = plan_review.marked(goal["id"], plan, goal)
    if "budget_state" not in goal:
        goal = budget.view(dict(goal), goal.get("budget_policy") or "block")
    from meta_harness.planner import base_fix, check_limits

    found = for_reader(
        goal,
        without_steps_muxxy_takes(
            goal,
            actions.for_goal(
                goal,
                links,
                tasks,
                plan,
                suggestion,
                most,
                base_fix.needs_asking(goal),
                missing_scopes(goal),
                awaited,
                startable,
                limits=check_limits.for_goal(goal),
            ),
        ),
    )
    # Muxxy splits a held issue itself while it has tries left (auto_split.py).
    if any(need["action"] == "split_or_run" for need in found):
        from meta_harness.planner import auto_split

        splitting = auto_split.will_split(goal)
        found = [need for need in found if not (need["action"] == "split_or_run" and need.get("ref") in splitting)]
    return found


def without_steps_muxxy_takes(goal: dict, found: list[dict]) -> list[dict]:
    """The needs, less the plan's step when Muxxy takes it itself at YOLO (yolo.for_page): no page asks the
    owner for a step Muxxy is taking. Every list of a goal's needs passes through this, whoever wrote it."""
    from meta_harness.planner import yolo

    if yolo.acting(goal):
        return [need for need in found if need.get("action") not in yolo.PLAN_NEEDS]
    return found


def by_id(goal_id: str, tasks: Any, most: int = ALL) -> tuple[dict, list[dict]]:
    """The goal, and what it needs now. tasks: the Task API client."""
    with db.session(autocommit=True) as conn:
        goal = store.get(conn, goal_id)
    return goal, of_goal(goal, tasks.list(None, goal_id, None), most)


def plan_waits(found: list[dict]) -> bool:
    """Whether a goal's plan is what waits on the operator: its approval, its fix, or the planner's fix to it."""
    return any(need["action"] in ("approve_plan", "fix_plan", "accept_fix", "answer_plan") for need in found)


# How many of the newest settings reports are read: each service starts often enough that its newest is among them.
SETTINGS_REPORTS = 100


def settings_reports(events: Any) -> list[dict]:
    """Each service's newest `settings_checked` report: which of its settings fell back to their default."""
    page = events.read(0, SETTINGS_REPORTS, before_position=2**62, event_type="settings_checked")["events"]
    newest: dict[str, dict] = {}
    for event in sorted(page, key=lambda e: e["position"]):
        payload = event.get("payload") or {}
        newest[str(payload.get("service") or "")] = payload
    return list(newest.values())


def held_by(task: dict) -> str | None:
    """The id of the outside system that holds the task (outside.IDS), or None: the Task Manager found it to
    wait on one, or the scheduler holds its start for one."""
    standing = task.get("standing") or {}
    if standing.get("owner") == "outside":
        return str(standing.get("system") or standing.get("outside") or "") or None
    held = task.get("held") or {}
    if task.get("status") == "queued" and held.get("kind") == "outside":
        return str((held.get("detail") or {}).get("system") or "") or None
    return None


def _waits(system: str, action: str, title: str, goal: dict | None, **about: str) -> dict:
    """One piece of held work in a need's shape, with the system that holds it. It asks nothing."""
    item = {
        "what": outside.says(system),
        "ref": about.get("ref", ""),
        "action": action,
        "task_id": about.get("task_id", ""),
        "pr_url": about.get("pr_url", ""),
        "asks": "",
        "title": title,
        "goal_id": (goal or {}).get("id") or "",
        "goal": ((goal or {}).get("title") or ((goal or {}).get("statement") or "")[:120]) if goal else "",
        "held_by": system,
    }
    if about.get("repo"):
        item["repo"] = about["repo"]
    return {**item, "key": f"waiting:{about.get('task_id') or about.get('ref') or about.get('repo') or title}"}


def waiting_of_goal(goal: dict, tasks: list[dict], links: list[dict] | None = None) -> list[dict]:
    """The goal's work that an outside system holds: its tasks that wait on one, its issues held because the
    code host did not answer, and its repos whose default-branch checks an outage holds. None of it is a need."""
    from meta_harness.run_service import base_repair

    found = []
    if links is None:
        with db.session(autocommit=True) as conn:
            links = store.links(conn, goal["id"])
    for task in tasks:
        if task.get("status") in ("closed", "canceled"):
            continue
        if system := held_by(task):
            name = task.get("name") or task.get("title") or task["id"]
            found.append(
                _waits(system, "open_task", name, goal, task_id=task["id"], ref=task.get("external_ref") or "",
                       pr_url=task.get("pr_url") or "")
            )  # fmt: skip
    for link in links:
        system = failures.system_of(link)
        if system and link.get("state") == "open" and not link.get("task_id"):
            found.append(_waits(system, "open_issue", link.get("title") or link["ref"], goal, ref=link["ref"]))
    for repo in goal.get("repos") or []:
        if system := base_repair.held_by(repo):
            found.append(_waits(system, "open_repo", repo, goal, repo=repo))
    return found


# System health's needs, kept for admins alone. They read its rows, which a health event changes, and its settings
# and the task policy, which a save changes (config_changed). A problem with one of Muxxy's own systems leaves
# them a day after it last happened, which no event says, so a kept answer also stands for this long at most.
_health_answers = kept.Answers()
HEALTH_KINDS = ("health", "config")
HEALTH_KEPT_SECONDS = 60.0


def _health_needs() -> list[dict]:
    """System health's needs, read from its rows and settings. The caller keeps them."""
    from meta_harness.health import filing as health_filing
    from meta_harness.health import settings as health_settings
    from meta_harness.health import store as health_store

    with db.session(autocommit=True) as conn:
        rows = health_store.listed(conn)
    health_now = None
    try:
        health_now = health_settings.current()
        how, auto = health_filing.mode(health_now), health_now.auto_start
    except Exception as err:  # noqa: BLE001 - the problems' needs still show, as with filing off
        log.warning(
            "could not read System health's settings: %s",
            err,
            extra={"problem": "setup", "fix_at": "config:system_health"},
        )
        how, auto = health_filing.OFF, "off"
    from meta_harness.health import fixing as health_fixing

    slots = health_fixing.slots_refusal() or ""
    # What a fix may spend, said in the ask whose button starts one; none while the settings stop a start.
    most = ""
    if health_now is not None and how != health_filing.OFF and not health_fixing.refusal(health_now):
        from meta_harness.health import starting as health_starting

        most = f"up to ${health_starting.ceiling():,.0f}"
    return actions.for_health(rows, how, slots, auto, most)


def health_part() -> list[dict]:
    """System health's high problems and problems with Muxxy's own systems: the deployment's, so a sysadmin's
    alone. Kept until a change of a kind in HEALTH_KINDS. One need says when they cannot be read, so an empty
    list is not taken for a clean one."""
    try:
        return [
            {**need, "goal": ""}
            for need in _health_answers.answer(
                ("health",),
                kept.audience(True, ""),
                lambda: (_health_needs(), True),
                kinds=HEALTH_KINDS,
                seconds=HEALTH_KEPT_SECONDS,
            )
        ]
    except Exception as err:  # noqa: BLE001 - the goals' and tasks' needs are still the answer
        log.warning("could not read System health's problems: %s", err, extra={"problem": "defect"})
        # An empty list must not read as a clean one: the Health page itself says what it cannot read.
        what = "The planner could not read System health's problems. The Muxxy Health page says why."
        return [{**actions.health_need(what, "Cannot read System health", "health:unread"), "goal": ""}]


def gather(tasks: Any, events: Any = None) -> list[dict]:
    """Everything that needs the operator now (gather_both, without what waits on nobody)."""
    return gather_both(tasks, events)[0]


def gather_both(tasks: Any, events: Any = None) -> tuple[list[dict], list[dict]]:
    """Everything that needs the operator now, and apart from it the work an outside system holds.

    The needs: each open goal's, then each task of no goal that waits on the operator, then each setting a
    service runs on the default for. A problem a service logged is no need: it is a fact about the deployment,
    listed on the sysadmin's Health page (planner/health_api.py), and reaches this list only as a decision. A
    goal that cannot be read is logged and left out; the rest are still listed. The held work is in no need: it
    is listed by itself, each item with the system that holds it (`held_by`), so a page can show it without
    deciding anything."""
    found: list[dict] = []
    held: list[dict] = []
    with db.session(autocommit=True) as conn:
        goals = [
            goal
            for goal in store.list_goals(conn, [*OPEN, "paused"])
            if goal["status"] in OPEN or goal_moves.planned_only(goal) or goal.get("start_after")
        ]
    for goal in goals:
        title = goal.get("title") or (goal.get("statement") or "")[:120]
        try:
            its_tasks = tasks.list(None, goal["id"], None)
            needs = of_goal(goal, its_tasks)
        except Exception as err:  # noqa: BLE001 - one goal's trouble does not hide the others' needs
            # Most often the task API did not answer.
            log.warning(
                "could not read what goal %s needs: %s: %s",
                goal["id"],
                type(err).__name__,
                err,
                extra={"problem": "outside"},
            )
            continue
        found += [{**need, "goal": title} for need in needs]
        try:
            held += waiting_of_goal(goal, its_tasks)
        except Exception as err:  # noqa: BLE001 - the needs are still the answer
            log.info("goal %s: what an outage holds of it could not be read, and is read again: %s", goal["id"], err)
    try:
        for task in tasks.held_by("outside"):
            if not task.get("goal_id") and (system := held_by(task)):
                held.append(_waits(system, "open_task", task.get("title") or task["id"], None, task_id=task["id"]))
    except Exception as err:  # noqa: BLE001 - the needs are still the answer
        log.info("the tasks of no goal that an outage holds could not be read, and are read again: %s", err)
    try:
        alone = [t for t in tasks.held_by("operator") if not t.get("goal_id")]
    except Exception as err:  # noqa: BLE001 - the goals' needs are still the answer
        log.warning(
            "could not read the tasks of no goal that wait on the operator: %s", err, extra={"problem": "outside"}
        )
        alone = []
    for task in alone:
        found += [{**need, "goal": ""} for need in actions.for_task(task)]
    if events is not None:
        try:
            found += [{**need, "goal": ""} for need in actions.for_settings(settings_reports(events))]
        except Exception as err:  # noqa: BLE001 - the goals' and tasks' needs are still the answer
            log.warning("could not read the services' settings reports: %s", err, extra={"problem": "outside"})
            found += [{**n, "goal": ""} for n in _unreadable("settings reports", err)]
    if owners.asking_admin():
        found += health_part()
    # Held work is in no need, whatever listed it: the served list is the last word.
    waits = {item["task_id"] for item in held if item["task_id"]} | {item["ref"] for item in held if item["ref"]}
    found = [
        n for n in found if not ((n.get("task_id") and n["task_id"] in waits) or (n.get("ref") and n["ref"] in waits))
    ]
    found = one_each(found)
    seen: set[str] = set()
    apart = [item for item in held if not (item["key"] in seen or seen.add(item["key"]))]
    return [{**need, "key": key_of(need), "said": actions.said_of(need)} for need in found], apart


def one_each(found: list[dict]) -> list[dict]:
    """The needs with each missing GitHub permission once, however many goals act as that connection: its first
    need stays, naming and counting the issues of every goal held for it. It lists every such goal (`goal_ids`),
    so each goal's page shows it: a page picks a goal's needs by goal, and `goal_id` names only the first."""
    first: dict[str, dict] = {}
    out = []
    for need in found:
        if need["action"] != "grant_github":
            out.append(need)
        elif need["signature"] not in first:
            goal_ids = [need["goal_id"]] if need.get("goal_id") else []
            first[need["signature"]] = need = {**need, "issues": list(need.get("issues") or []), "goal_ids": goal_ids}
            out.append(need)
        else:
            merged = first[need["signature"]]
            merged["issues"] += need.get("issues") or []
            merged["what"] = actions.scope_said(merged["scope"], len(merged["issues"]))
            if need.get("goal_id") and need["goal_id"] not in merged["goal_ids"]:
                merged["goal_ids"].append(need["goal_id"])
    return out


def _unreadable(what: str, err: Exception) -> list[dict]:
    """A need that says the services' `what` could not be read, so an empty list is not taken for a clean one.
    Only a sysadmin (or a service's own work) is told: the events are the deployment's."""
    if owners.asking() is not None and not owners.asking_admin():
        return []
    text = f"The planner could not read the services' {what}. Check the event service."
    return [
        {
            "what": text,
            "ref": "",
            "action": "check_events",
            "task_id": "",
            "pr_url": "",
            "asks": actions.ASKS["check_events"],
            "title": f"Cannot read {what}",
            "goal_id": "",
            "search": "could not read the services",
            "signature": f"unreadable:{what}",
        }
    ]


def key_of(need: dict) -> str:
    """A need's name for a page to keep its row by: the task, else the issue, else the repo it is about, else the goal
    and what is asked. A Board card names the need it offers by it (board.place, `need_key`), so no page matches one by
    its fields."""
    if need["action"] == "grant_github":
        return f"grant_github:{need['signature']}"
    about = (
        need.get("task_id")
        or need.get("ref")
        or need.get("repo")
        or need.get("goal_id")
        or need.get("signature")
        or need.get("title")
        or ""
    )
    return f"{need['action']}:{about}"


# How often the planner reads the whole list, so a change that no event says is told (watch).
WATCH_SECONDS = 60.0
# The event that tells every page showing a goal's needs, or the deployment's own, that they changed.
CHANGED = "needs_changed"
# Each goal's needs and held work at the watch's last reading, by goal id ("" for those of no goal). None before
# its first reading.
_watched: dict[str, str] | None = None
_watch_lock = threading.Lock()


def watch(tasks: Any, events: Any) -> list[str]:
    """One turn of the planner's needs watch (`passes.every`): reads the whole list as the deployment, and tells
    each goal whose needs or held work changed since the last reading with a `needs_changed` event, and the
    deployment's own needs with one that names no goal. Returns the goal ids told, "" for the deployment's own.

    Most changes have an event of their own, and a page reads the list again at once. The rest change with
    time, or with a write that records no event: a goal that stood still long enough to be stuck, a split Muxxy
    promised that is now late, a failing base the sweep noted. This tells those, so no page reads the list on a
    pace of its own."""
    global _watched
    found, held = gather_both(tasks, events)
    by_goal: dict[str, list[dict]] = {}
    for item in [*found, *health_part(), *held]:
        # A need that several goals share (one_each) is told to each of them.
        for goal_id in item.get("goal_ids") or [str(item.get("goal_id") or "")]:
            by_goal.setdefault(goal_id, []).append(item)
    now = {
        goal_id: json.dumps(sorted(items, key=lambda i: str(i.get("key") or "")), sort_keys=True, default=str)
        for goal_id, items in by_goal.items()
    }
    with _watch_lock:
        before, _watched = _watched, now
    if before is None:
        return []
    told = sorted(goal_id for goal_id in set(before) | set(now) if before.get(goal_id) != now.get(goal_id))
    for goal_id in told:
        if goal_id:
            events.emit(CHANGED, {"goal_id": goal_id}, actor="planner", tags={"goal_id": goal_id})
        else:
            events.emit(CHANGED, {}, actor="planner")
    return told


def forget_watch() -> None:
    """Forget the watch's last reading: a test starts from none."""
    global _watched
    with _watch_lock:
        _watched = None


# Whether the last read of what informs a sysadmin failed, so an outage is logged once and not at every poll.
_informs_down = threading.Event()


def informing(events: Any, who: str) -> list[dict]:
    """What informs this user and asks nothing (informs.py): a sysadmin's alone, and never a need. A failed read
    serves none: the needs are still the answer, and an item read later is still unread then.

    A failed read is logged at info, once until a read works again. The event service, whose outage it is, is
    where a warning would be reported, and the sysadmin's needs already say it cannot be read (check_events)."""
    if events is None or not owners.asking_admin():
        return []
    try:
        found = [
            {**item, "said": plain_words.stated(item["what"])} for item in informs.gather(events, who.strip().lower())
        ]
    except Exception as err:  # noqa: BLE001 - the needs are still the answer
        if not _informs_down.is_set():
            _informs_down.set()
            log.info("what informs a sysadmin could not be read, and is read again: %s: %s", type(err).__name__, err)
        return []
    if _informs_down.is_set():
        _informs_down.clear()
        log.info("what informs a sysadmin is read again")
    return found


class Read(BaseModel):
    # The items an Inbox showed: no more than it is served.
    keys: list[str] = Field(max_length=informs.NEWEST)


def register(app: FastAPI, operator: Callable[..., str], tasks: Any, events: Any = None) -> None:
    """Adds the routes. tasks: the Task API client; events: the event client, for the services' settings reports
    and what informs a sysadmin."""

    @app.get("/v1/needs")
    async def needs(who: str = Depends(operator)) -> dict:
        """Everything that needs the operator now, and how many: the one list the console's Needs you, its
        inbox and its counts are drawn from. `waiting` is apart from it: the work a system outside Muxxy holds,
        each item in a need's shape with `held_by`, the system's id. Nothing in it is asked of anyone, and it
        is not counted. `informs` is apart too: for a sysadmin, what Muxxy did on its own, each with a link and
        no action, until they read it. It is not counted either."""
        (found, held), told = await asyncio.gather(
            asyncio.to_thread(gather_both, tasks, events), asyncio.to_thread(informing, events, who)
        )
        return {"needs": found, "count": len(found), "waiting": held, "informs": told}

    @app.post("/v1/sysadmin/informs/read", dependencies=[Depends(auth.admin_only)])
    def read_informs(body: Read, who: str = Depends(operator)) -> dict:
        """Marks these informing items read for the sysadmin asking, so they leave their Inbox. Only a sysadmin,
        whom they are served to, may: the same rule as serving them."""
        if not owners.asking_admin():
            raise inbound.NotAllowed("only a sysadmin may mark these read; sign in as a sysadmin to do it")
        return {"read": informs.mark_read(who.strip().lower(), body.keys)}
