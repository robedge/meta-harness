"""The task service and its Task API.

    POST /v1/tasks                       submit a task, idempotent on the caller's external_ref
    GET  /v1/tasks?external_ref=...      the caller's task with that external_ref
    GET  /v1/tasks?status=queued,...     list tasks; a caller sees its own, a service sees all
    GET  /v1/tasks/{id}                  the task; `held` says why the scheduler holds a queued one
    POST /v1/tasks/{id}/cancel           cancel a task that has not started, or flag a running one
    POST /v1/tasks/{id}/review/claim, /release, /verdict   an operator takes a review over, gives it back, or
                                         gives their verdict
    POST /v1/tasks/{id}/status           a control-plane service moves a task (service keys only)
    GET  /health

Callers authenticate with a Task API key (MH_TASK_API_KEYS). Control-plane
services use a service key (MH_SERVICE_KEYS), which may also create review and
fix tasks and set any task's status. Each change appends an event.
"""

from meta_harness import errors
import json
import logging

from collections.abc import Callable
from contextlib import asynccontextmanager
from decimal import Decimal
from typing import Literal
from datetime import date, datetime, timedelta, timezone

import psycopg
from fastapi import Depends, FastAPI, Query, Response
from pydantic import BaseModel, Field

from meta_harness import inbound
from meta_harness import said, shown
from meta_harness import auth, budget_request, db, local_repos, owners, prompts
from meta_harness import code_hosts
from meta_harness.scheduler import holds
from meta_harness.supervisor import explain, moves, pulls, standing
from meta_harness.tasks import (
    leaderboard,
    performance,
    questions,
    reviewers,
    reviews,
    run_times,
    spend,
    steering,
    store,
    workflow_changes,
)
from meta_harness.said import capped
from meta_harness.events import pages
from meta_harness.events.client import Events


Caller = inbound.Caller


class TaskIn(BaseModel):
    external_ref: str = Field(min_length=1, max_length=300)
    repo: str = Field(min_length=1)
    task_type: str
    priority: int = 0
    title: str = Field(min_length=1, max_length=300)
    description: str
    acceptance_checks: list[str]
    parent_task_id: str | None = None
    goal_id: str | None = None
    depends_on: list[str] | None = None
    paths: list[str] | None = None
    complexity: str | None = None
    max_tier: str | None = None
    max_usd: Decimal | None = Field(default=None, gt=0)
    pin: str | None = None
    # The repos its runs read besides their own, cloned read-only at /repos/<owner>/<name>.
    reads: list[str] = Field(default_factory=list)


# A task left with its pull request open and no workflow watching it; an operator clears it.
# A comma list of stages (shown.STAGES), for the list's stage filter.
STAGE_LIST = rf"^({'|'.join(shown.STAGES)})(,({'|'.join(shown.STAGES)}))*$"
CLEARABLE = ("ready", "review_unresolved")
# A move to one of these is logged, failed as an error and the rest as warnings, whoever set it.
LOGGED_STATUSES = ("failed", "review_unresolved", "canceled")

log = logging.getLogger("meta_harness.tasks")


class AttemptsIn(BaseModel):
    count: int = Field(ge=1, le=4)


class MessageIn(BaseModel):
    text: str = Field(default="", max_length=8000)
    # next_turn: steer the agent at its next turn. after_stop: when it would otherwise stop. stop: end the run
    # after the turn in progress, keeping its work.
    when: str = "next_turn"


class CancelIn(BaseModel):
    reason: str = "canceled through the Task API"


class StatusIn(BaseModel):
    status: str
    reason: str | None = None
    pr_url: str | None = None
    head_sha: str | None = None
    owner: str | None = None
    # What the running task waits on an operator for: "budget", or "" once it no longer waits.
    waiting_on: str | None = None
    # The kind of change and its facts (said.py KINDS), which say what a person reads.
    reason_kind: str | None = Field(default=None, max_length=64)
    reason_facts: dict | None = None


class NameIn(BaseModel):
    name: str = Field(max_length=200)


class FindingIn(BaseModel):
    body: str = Field(min_length=1, max_length=4000)
    path: str | None = Field(default=None, max_length=500)
    line: int | None = Field(default=None, ge=1)


class VerdictIn(BaseModel):
    verdict: Literal["clean", "changes"]
    # The agent's findings the operator keeps, numbered from 1.
    keep: list[int] = Field(default_factory=list, max_length=200)
    findings: list[FindingIn] = Field(default_factory=list, max_length=100)


class RetryIn(BaseModel):
    # The task's new spend limit, for the runs of its next workflow. Left out: the limit it has.
    max_usd: Decimal | None = Field(default=None, gt=0)
    # high: the task's next runs route at least to the complex tier, a stronger model, as the supervisor's
    # retry_stronger and fix_again remedies do. Left out: the tier its runs had.
    complexity: Literal["high"] | None = None


class RecoverIn(BaseModel):
    # What the supervisor found: the task's workflow ended without ending it, or it has none.
    why: str = Field(min_length=1, max_length=500)
    # What the task's runs have spent so far, which its next workflow counts against its spend limit.
    spent_usd: Decimal = Field(default=Decimal(0), ge=0)


class ApproveIn(BaseModel):
    # The change that was shown: an approval is for that one and no other.
    digest: str = Field(min_length=64, max_length=64)


class StoppedIn(BaseModel):
    # The try of the task the kill switch stopped: a later one is not marked.
    retries: int = Field(ge=0)


class DriveIn(BaseModel):
    # merge: ask for the pull request's merge. review: send it back through checks, review and fixes.
    # restart: close the pull request and run the task fresh from the current base.
    action: Literal["merge", "review", "retry", "restart"]
    # What the supervisor found, which the task's reason carries.
    why: str = Field(min_length=1, max_length=500)
    spent_usd: Decimal = Field(default=Decimal(0), ge=0)
    # False: not one of the task's three tries, as for a retry after the worker's own restart or after an outside
    # system came back.
    counted: bool = True
    # high: the task's next runs route at least to the complex tier, for a remedy that tries a stronger model.
    complexity: Literal["high"] | None = None
    # True: a retry after the worker's own restart, which counts against the task's restart retries. False: any
    # other drive. Left out by a supervisor from before it, as during a deploy: every uncounted retry counts there.
    after_restart: bool | None = None


class DismissIn(BaseModel):
    # Why the finding is wrong, or not worth a fix run: shown on the review and posted on the pull request.
    reason: str = Field(min_length=1, max_length=2000)


class BudgetIn(BaseModel):
    # raise: carry on, with max_usd as the task's new spend limit when given. end: end the task as it would have.
    action: Literal["raise", "end"]
    max_usd: Decimal | None = Field(default=None, gt=0)


def requested(task: dict) -> dict | None:
    """What a task held for budget asks for, as numbers (budget_request.parse); None for any other task."""
    if task.get("status") != "running" or task.get("waiting_on") != "budget":
        return None
    request = budget_request.parse(task.get("status_reason"))
    if request and request.get("for") == "task" and task.get("max_usd") is not None:
        # The hold's sentence counts from what the task had left when its workflow started. The limit to
        # raise is the task's whole one, which is more by what its earlier runs spent: a raise worked out
        # from the sentence alone came out below the limit the task already had, and was refused.
        from meta_harness.config import store as config_store

        limit = Decimal(str(task["max_usd"]))
        to = limit + Decimal(request["add_usd"])
        ceiling = config_store.task_spend_ceiling()
        request |= {
            "limit_usd": f"{limit:.2f}",
            "to_usd": f"{to:.2f}",
            "ceiling_usd": f"{ceiling:.2f}",
            "over_ceiling": to > ceiling,
        }
        if manager := _manager_raise(task):
            request["manager"] = manager
    return request


def _page_read[T](task: dict, unread: str, read: Callable[[], T], otherwise: T) -> T:
    """What `read` gives for the task's own page, such as whether the Task Manager is about to act on the task.
    That helps a person decide and is not the task itself, so a read that fails never takes the page down: the
    page gets `otherwise` and shows the task and its buttons as before (first principle 10). The failure is logged
    as a warning, with `unread` as its words and the task's id as their one value, for System health."""
    try:
        return read()
    except Exception:  # noqa: BLE001 - the page shows the task without this part
        log.warning(unread, task.get("id"), exc_info=True, extra={"problem": "defect"})
        return otherwise


def _goal_of(task: dict) -> dict | None:
    """The task's goal as stored, for what its page says the Task Manager will do; None for a task with no goal.

    Raises:
        goal_store.NotFound: The task names a goal that is not there.
    """
    from meta_harness.planner import store as goal_store

    if not task.get("goal_id"):
        return None
    with db.session(autocommit=True) as conn:
        return goal_store.get(conn, task["goal_id"])


def retry_coming(task: dict, standing: dict | None, now: datetime | None = None) -> dict:
    """Whether the Task Manager is about to retry the failed task (rules.retry_coming), and the line to show. It is
    read only where the Task Manager's record (`standing`, as stored) may claim a retry (moves.may_claim_retry).
    Nothing is coming when what the rule needs cannot be read: the page then shows Retry."""
    off = {"coming": False, "says": "", "until": None, "reason": ""}
    if not moves.may_claim_retry(standing, task):
        return off
    return _page_read(
        task,
        "task %s: whether the Task Manager retries it could not be read",
        lambda: _retry_coming(task, now or datetime.now(timezone.utc)),
        off,
    )


def with_claims(task: dict, record: dict | None) -> dict:
    """The task with what the Task Manager says it is about to do for it: raise its limit (`budget_request`) or
    retry it (`retry`). Once such a step is 2 minutes late, the task's standing reads these and gives the step to a
    person (moves.claim_passed). record: the Task Manager's record of the task, as stored."""
    task["budget_request"] = requested(task)
    task["retry"] = retry_coming(task, record)
    return task


def claims_passed(conn: psycopg.Connection) -> list[str]:
    """The tasks a person has though the Task Manager's record names another owner: a raise or a retry it claimed
    ran out untaken (moves.has_it). The lists by who has a task filter on the record, so they read these too, and a
    list says who has a task as the task's own page does."""
    found = store.claimable(conn)
    records = standing.for_tasks(conn, [task["id"] for task in found])
    return [
        task["id"]
        for task in found
        if (record := records.get(task["id"])) is not None
        and moves.has_it(record, with_claims(task, record)) != record.get("owner")
    ]


def _retry_coming(task: dict, now: datetime) -> dict:
    """retry_coming's answer from the reads the rule needs: the ledger, the task's goal and the task policy."""
    from meta_harness.config import store as config_store
    from meta_harness.planner import store as goal_store
    from meta_harness.supervisor import failures, ledger, rules
    from meta_harness.supervisor.remedies.drive import Retry

    reason = str(task.get("status_reason") or "")
    # A reason the rules cannot read was read once by a model, which the ledger kept (supervisor.loop._failure).
    found = failures.of(task)
    failure = found.kind if found.known else ledger.finding(task["id"], "diagnose", capped(reason))
    try:
        goal = _goal_of(task)
    except goal_store.NotFound:
        goal = None
    status, autonomy = (goal["status"], str(goal.get("autonomy") or "standard")) if goal else ("none", "standard")
    enabled = Retry().enabled(config_store.current_document("task_policy"))
    return rules.retry_coming(
        task, now, enabled=enabled, failure=failure or failures.PERMANENT, goal=status, autonomy=autonomy
    )


def _at_level(task: dict, autonomy: str | None) -> None:
    """The task's own status sentence as its goal's level asks: one sentence at Assertive and YOLO, whose owner
    asked not to be asked, with the full ones under Details (said.served)."""
    if autonomy in said.BRIEF_AT and "status_reason" in task:
        task["said"] = said.served(
            task["status_reason"],
            task.get("reason_kind"),
            task.get("reason_facts"),
            autonomy,
            raw_by=task.get("reason_author"),
        )
        said.link_pull(task["said"], task.get("pr_url"))


def _starts(task: dict) -> dict | None:
    """What a queued task nothing holds waits for, as a person reads it (said.py WAITS `next`); None for a held
    task, whose hold says it, and for a task in any other status."""
    if task.get("status") != "queued" or task.get("held"):
        return None
    return said.waits_served("", "next")


def _manager_raise(task: dict) -> dict | None:
    """Whether the Task Manager is about to raise this task's limit, for the budget hold to say so
    (raise_limit.for_page). None when it will not, or the rule cannot be read: the hold then asks as before."""
    from meta_harness.supervisor.remedies import raise_limit

    return _page_read(
        task,
        "task %s: whether the Task Manager raises its limit could not be read",
        lambda: raise_limit.for_page(task, _goal_of(task)),
        None,
    )


def _choosable(task: dict, number: int) -> None:
    """Refuses a pick among parallel attempts that the task does not wait on: a sent-back task also lists its
    earlier attempts, and a pick of one of them would leave the task waiting.

    Raises:
        YoursToFix: The task waits on a pick and names its attempts, and number is not one of them.
    """
    facts = task.get("reason_facts") or {}
    waiting = facts.get("attempts") if task.get("reason_kind") == "attempts_to_pick" else None
    if isinstance(waiting, list) and waiting and number not in waiting:
        *rest, last = [str(n) for n in waiting]
        listed = f"{', '.join(rest)} and {last}" if rest else last
        raise errors.YoursToFix(f"the task waits on attempts {listed}. Pick one of those")


def create_app(
    events: Events,
    database_url: str | None = None,
    caller_keys: dict[str, str] | None = None,
    service_keys: dict[str, str] | None = None,
) -> FastAPI:
    callers = caller_keys if caller_keys is not None else auth.keys_from_env("MH_TASK_API_KEYS")
    services = service_keys if service_keys is not None else auth.keys_from_env("MH_SERVICE_KEYS")
    if not callers and not services:
        raise RuntimeError("set MH_TASK_API_KEYS or MH_SERVICE_KEYS: the Task API refuses to run without keys")
    local_repos.check_settings()
    # The supervisor runs here, and asks a model with a prompt from config/prompts.
    prompts.check_settings()

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        app.state.pool = db.pool(database_url)
        try:
            yield
        finally:
            app.state.pool.close()

    app = FastAPI(title="meta-harness task service", lifespan=lifespan)
    said.install_scrubber(app)

    def within_ceiling(max_usd: Decimal | None) -> None:
        """Refuse a spend limit above the task policy's ceiling for one task, naming the ceiling."""
        from meta_harness.config import store as config_store

        ceiling = config_store.task_spend_ceiling()
        if max_usd is not None and max_usd > ceiling:
            raise errors.YoursToFix(
                f"max_usd {max_usd} is above ${ceiling:.2f}, the most one task may spend "
                "(the task policy's max_task_usd). Set a lower limit, or have a sysadmin raise max_task_usd"
            )

    # Who is calling (meta_harness/inbound.py): a console user the edge names, or one a service calls for, is
    # held to the tasks of their own goals from here on.
    caller = inbound.identify(services, callers)

    def service_only(who: Caller = Depends(caller)) -> Caller:
        """A control-plane service acting for itself. The edge also holds a service key, and names the signed-in
        user's role on everything it forwards (X-MH-Role), which no service does: a request that carries a role
        came from a browser, and is refused here whether or not the edge's own list of such calls has it."""
        if not who.service or who.from_browser:
            raise inbound.NotAllowed("only Muxxy's own services may do this")
        return who

    def visible(task: dict, who: Caller) -> dict:
        if not who.service and task["caller"] != who.label:
            raise errors.NotThere("no such task")
        return task

    def emit_status(task: dict, previous: str, actor: str) -> None:
        if task["status"] != previous:
            if task["status"] in LOGGED_STATUSES:
                # A task's state, which its page shows: INFO with no problem mark, so System health, which lists
                # Muxxy's own errors, never lists it. The workflow's log names a bug in Muxxy itself.
                if task["status"] == "failed":
                    log.info("task %s failed (was %s): %s", task["id"], previous, task["status_reason"])
                else:
                    log.info("task %s is %s (was %s): %s", task["id"], task["status"], previous, task["status_reason"])
            cause, next_step = said.failure(task) if task["status"] == "failed" else (None, None)
            events.emit(
                "task_status_changed",
                {
                    "from": previous,
                    "to": task["status"],
                    "reason": task["status_reason"],
                    "reason_kind": task.get("reason_kind"),
                    "reason_facts": task.get("reason_facts"),
                    "said": task.get("said"),
                    "cause": cause,
                    "next": next_step,
                    "summary": explain.stop_title(task),
                },
                task_id=task["id"],
                actor=actor,
                # The version that carries the change's kind, facts, reader words, failure diagnosis (said.py) and
                # the title of the step a review loop stopped at (explain.stop_title).
                schema_version=5,
            )

    @app.get("/health")
    def health() -> dict[str, str]:
        with app.state.pool.connection() as conn:
            conn.execute("SELECT 1")
        return {"status": "ok"}

    def check_repos(body: TaskIn) -> None:
        """Refuse a local repo or read that is not approved, and a read that has no checkout folder of its own."""
        # The run service clones and pushes to a local repo on its host, so only a vouched-for path is taken. A
        # repo the task reads is cloned the same way, under the same rules.
        for name in [body.repo, *body.reads]:
            if local_repos.is_local(name) and not local_repos.allowed(name):
                raise errors.YoursToFix(local_repos.refusal(name))
        # Each read is cloned at /repos/<its checkout name>, so a name must be a repo's, and two must not share one.
        where: dict[str, str] = {}
        for read in body.reads:
            name = code_hosts.checkout_name(read)
            if name is None:
                raise errors.YoursToFix(
                    f"{read!r} is not a repo to read. Name it as owner/name, or as the path of a local bare repo"
                )
            if (other := where.setdefault(name.lower(), read)) != read:
                raise errors.YoursToFix(f"{other} and {read} would be read in the same folder: name one of them")

    @app.post("/v1/tasks", status_code=201)
    def submit(body: TaskIn, response: Response, who: Caller = Depends(caller)) -> dict:
        within_ceiling(body.max_usd)
        check_repos(body)
        if not who.service:
            # A caller's key is not the planner's. It names a repo only from the registry, the deployment's own
            # list of where it works, and it puts no task into a goal: a goal's budget and limits are its own.
            from meta_harness.planner import repos

            for name in [body.repo, *body.reads]:
                if not local_repos.is_local(name) and repos.get(name) is None:
                    raise errors.YoursToFix(
                        f"{name} is not in the repo registry. Add it on the console's Repos page, or name "
                        "one that is there"
                    )
            if body.goal_id:
                raise errors.YoursToFix(
                    "goal_id is the planner's to set. Leave it out; to add work to a goal, give its issue "
                    "the goal's label"
                )
        renewed = None
        with app.state.pool.connection() as conn:
            new = store.NewTask(**body.model_dump())
            task, created = store.create(conn, who.label, new, internal=who.service)
            # The issue has a task already. One that ended with no pull request is made over from what
            # is submitted now, for a control-plane service (the planner taking the issue in again).
            if not created and who.service:
                renewed = store.renew(conn, task["id"], new, who.actor)
        if renewed:
            task, previous = renewed
            emit_status(task, previous, who.actor)
            events.emit(
                "task_retried",
                {
                    "action": "retry",
                    "resume": task["resume"],
                    "max_usd": task["max_usd"],
                    "retries": task["retries"],
                    "renewed": True,
                },
                task_id=task["id"],
                actor=who.actor,
            )
            response.status_code = 200
            return task
        if created:
            events.emit(
                "task_created",
                {
                    "external_ref": task["external_ref"],
                    "repo": task["repo"],
                    "task_type": task["task_type"],
                    "status": task["status"],
                    "goal_id": task["goal_id"],
                    "parent_task_id": task["parent_task_id"],
                },
                task_id=task["id"],
                actor=who.actor,
            )
        else:
            response.status_code = 200
        return task

    @app.post("/v1/tasks/{task_id}/reopen")
    def reopen(task_id: str, body: TaskIn, who: Caller = Depends(service_only)) -> dict:
        """Put a closed task back in the queue from its issue's current text, as the planner does when a watched
        issue is opened again. The task keeps its id and external ref. 409 for a task that is not closed."""
        within_ceiling(body.max_usd)
        check_repos(body)
        with app.state.pool.connection() as conn:
            task, previous = store.reopen(conn, task_id, store.NewTask(**body.model_dump()), who.actor)
        emit_status(task, previous, who.actor)
        return row(task)

    def rows(tasks: list[dict]) -> list[dict]:
        """Each task as every page shows it, from its stored row. The list and the task's own read both serve
        this and nothing else builds it, so a page that reads one task can put its row into every list that
        holds the task. Call it after the caller's database block: it takes a connection of its own and gives
        it back before it reads the run events, so no connection waits on the event service."""
        with app.state.pool.connection() as conn:
            # Why the scheduler holds a queued task, from the scheduler's own record of it.
            held = holds.for_tasks(conn, [t["id"] for t in tasks if t["status"] == "queued"])
            levels = shown.goal_autonomies(conn, [str(t.get("goal_id") or "") for t in tasks])
            level = {t["id"]: levels.get(str(t.get("goal_id") or "")) for t in tasks}
            # Who has each task, from the supervisor's own record of it. A closed task is nobody's.
            standings = standing.for_tasks(
                conn, [t["id"] for t in tasks if t["status"] != "closed"], {k: v for k, v in level.items() if v}
            )
            for task in tasks:
                task["held"] = held.get(task["id"])
                task["starts"] = _starts(task)
                _at_level(task, level[task["id"]])
                # What the Task Manager says it is about to do comes first. Once such a step is 2 minutes late, the
                # moves read these same answers and give the step back to the person (moves.claim_passed).
                with_claims(task, standings.get(task["id"]))
                task["standing"] = moves.served(standings.get(task["id"]), task, level[task["id"]])
                # Its run ended at its pull request, so Clear takes it off the lists (the route's own rule).
                task["clearable"] = task["status"] in CLEARABLE
            # The one status each shows on every page (shown.py), from the fields above and its goal's status.
            shown.mark(conn, tasks)
        ran = run_times.for_tasks(events, [t["id"] for t in tasks])
        for task in tasks:
            task.update(ran[task["id"]])
        return tasks

    def row(task: dict) -> dict:
        """The task's row as it stands once a person's send is done, for the send's answer: a page shows the
        answer and reads nothing again."""
        return rows([task])[0]

    def run_events(task_id: str) -> list[dict]:
        """Every run_prompt and attempt_finished of the task, for whether a run is in progress (steering)."""
        return pages.every(events.read, task_id=task_id, event_type=",".join(steering.EVENT_TYPES))

    @app.get("/v1/tasks")
    def find_or_list(
        external_ref: str | None = None,
        status: str | None = None,
        stage: str | None = Query(default=None, pattern=STAGE_LIST),
        goal_id: str | None = None,
        pr: bool | None = None,
        q: str | None = Query(default=None, max_length=200),
        waiting: bool | None = None,
        smoke: bool = False,
        has_it: Literal["operator", "supervisor", "workflow", "scheduler", "planner", "outside"] | None = None,
        limit: int = Query(100, ge=1, le=1000),
        offset: int = Query(0, ge=0),
        who: Caller = Depends(caller),
    ) -> dict:
        owner = None if who.service else who.label
        with app.state.pool.connection() as conn:
            if external_ref is not None:
                found = store.find(conn, owner, external_ref)
                shown.mark(conn, [found])
                return found
            statuses = status.split(",") if status else None
            # Who has a task is who its page says (moves.has_it), not only who its record names.
            claimed = claims_passed(conn) if has_it else None
            tasks, total = store.list_tasks(
                conn,
                owner,
                statuses,
                goal_id,
                limit,
                offset,
                pr,
                q,
                waiting,
                smoke,
                has_it,
                stages=stage.split(",") if stage else None,
                claimed=claimed,
            )
        return {"tasks": rows(tasks), "total": total, "offset": offset, "limit": limit}

    @app.get("/v1/tasks/unnamed")
    def unnamed(limit: int = Query(60, ge=1, le=200), who: Caller = Depends(service_only)) -> dict:
        """The newest tasks with no short name yet, for the planner to name, and the names their goals have."""
        with app.state.pool.connection() as conn:
            found, taken = store.unnamed(conn, limit)
        return {"tasks": found, "taken": taken}

    @app.get("/v1/tasks/{task_id}")
    def read(task_id: str, who: Caller = Depends(caller)) -> dict:
        """The task as every list shows it (rows), with `retry`, the retry Muxxy will make by itself."""
        with app.state.pool.connection() as conn:
            found = visible(store.get(conn, task_id), who)
        [task] = rows([found])
        return task

    @app.post("/v1/tasks/{task_id}/cancel")
    def cancel(task_id: str, body: CancelIn | None = None, who: Caller = Depends(caller)) -> dict:
        reason = (body or CancelIn()).reason
        with app.state.pool.connection() as conn:
            visible(store.get(conn, task_id), who)
            task, previous = store.request_cancel(conn, task_id, reason)
        if task["status"] == "canceled":
            emit_status(task, previous, who.actor)
        else:
            events.emit("task_cancel_requested", {"reason": reason}, task_id=task_id, actor=who.actor)
        return row(task)

    @app.post("/v1/tasks/{task_id}/attempts")
    def attempts(task_id: str, body: AttemptsIn, who: Caller = Depends(caller)) -> dict:
        """Run a task that has not started as several attempts at once, on its tier's candidates, for the operator
        to compare and pick one."""
        with app.state.pool.connection() as conn:
            visible(store.get(conn, task_id), who)
            task = store.set_attempts(conn, task_id, body.count)
        return row(task)

    @app.post("/v1/tasks/{task_id}/messages", status_code=202)
    def message(task_id: str, body: MessageIn, who: Caller = Depends(caller)) -> dict:
        """An operator's message to a running task, or stop after the current turn. The scheduler hands it to the
        task's RunTask workflow, which gives it to the run in progress."""
        if body.when == "budget":
            raise errors.YoursToFix("answer a budget hold with POST /v1/tasks/{id}/budget")
        if body.when == "review":
            raise errors.YoursToFix("answer a held review with POST /v1/tasks/{id}/reviews/...")
        if body.when not in ("stop", "pause", "resume") and not body.text.strip():
            raise errors.YoursToFix("a message needs text. Write what to tell the run, then send it")
        if body.when == "choose" and not body.text.strip().isdigit():
            raise errors.YoursToFix("choose names the attempt's number")
        with app.state.pool.connection() as conn:
            task = visible(store.get(conn, task_id), who)
            if body.when == "choose":
                _choosable(task, int(body.text.strip()))
        # Only a steer reads the run events, after the block above: pause, resume and choose reach the task while
        # the event service is down, and no connection waits on it.
        steering.refuse_without_run(task, body.when, lambda: run_events(task_id))
        with app.state.pool.connection() as conn:
            queued = store.add_message(conn, task_id, body.text.strip(), body.when, who.actor)
        if queued["deliver"] == "choose":
            events.emit(
                "attempt_chosen",
                {"message_id": queued["id"], "attempt": int(queued["body"])},
                task_id=task_id,
                actor=who.actor,
            )
        else:
            events.emit(
                "operator_message",
                {"message_id": queued["id"], "text": queued["body"], "when": queued["deliver"]},
                task_id=task_id,
                actor=who.actor,
            )
        return {"message_id": queued["id"], "when": queued["deliver"]}

    questions.routes(app, events, caller, visible)

    def requeue(task_id: str, action: str, max_usd: Decimal | None, who: Caller, complexity: str | None = None) -> dict:
        # These are a person's moves: they start a new count of what the task spent, and a person's merge is
        # the approval of a held change. A service acting for itself, under its own name or none, has /drive,
        # which carries the spend over and leaves the security review in place.
        if who.service and owners.asking() is None:
            raise inbound.NotAllowed(
                f"{action} is a person's move, and {who.actor!r} is a service. "
                "Send the task back with `POST /v1/tasks/{id}/drive`"
            )
        with app.state.pool.connection() as conn:
            visible(store.get(conn, task_id), who)
            task, previous = store.requeue(conn, task_id, action, max_usd, who.actor, complexity)
        emit_status(task, previous, who.actor)
        if action == "restart":
            restarted = {"max_usd": task["max_usd"], "retries": task["retries"], "pr_url": task.get("pr_url") or ""}
            events.emit("task_restarted", restarted, task_id=task_id, actor=who.actor)
            return row(task)
        retried = {"action": action, "resume": task["resume"], "max_usd": task["max_usd"], "retries": task["retries"]}
        events.emit("task_retried", retried, task_id=task_id, actor=who.actor)
        return row(task)

    @app.post("/v1/tasks/{task_id}/restart", status_code=202)
    def restart(task_id: str, body: RetryIn | None = None, who: Caller = Depends(caller)) -> dict:
        """Start a task with a pull request over: back to the queue, where its workflow closes the pull request
        with a comment, deletes its branch and runs the task fresh from the current base. From ready,
        review_unresolved, failed or canceled. Its runs start from nothing spent, against max_usd when given."""
        body = body or RetryIn()
        within_ceiling(body.max_usd)
        return requeue(task_id, "restart", body.max_usd, who, body.complexity)

    @app.post("/v1/tasks/{task_id}/retry", status_code=202)
    def retry(task_id: str, body: RetryIn | None = None, who: Caller = Depends(caller)) -> dict:
        """Send a ready, review_unresolved, failed or canceled task back to the queue. With a pull request it resumes
        at the review loop (or closes, when the pull request has merged); without one it starts a new first run.
        Its runs start from nothing spent, against max_usd when given. complexity high: on a stronger model."""
        body = body or RetryIn()
        within_ceiling(body.max_usd)
        return requeue(task_id, "retry", body.max_usd, who, body.complexity)

    @app.post("/v1/tasks/{task_id}/merge", status_code=202)
    def merge(task_id: str, who: Caller = Depends(caller)) -> dict:
        """Ask for a ready or review_unresolved task's pull request to be merged: through the merge queue, as an
        auto-merge would, whatever its goal's auto_merge says, then the wait for the merge commit's checks. A
        person's merge is theirs at any hour: only Muxxy's own merge of a System health fix waits for off hours
        (supervisor/rules.py)."""
        return requeue(task_id, "merge", None, who)

    def review_word(task_id: str, word: str, who: Caller) -> dict:
        with app.state.pool.connection() as conn:
            visible(store.get(conn, task_id), who)
            return store.review_word(conn, task_id, word, who.actor)

    @app.post("/v1/tasks/{task_id}/reviews/{round_no}/findings/{finding}/dismiss", status_code=202)
    def dismiss_finding(
        task_id: str, round_no: int, finding: int, body: DismissIn, who: Caller = Depends(caller)
    ) -> dict:
        """Dismiss one finding (numbered from 1) of the review a task holds for an operator, with why: the fix
        run is not asked for it. With every finding dismissed, the round counts as clean."""
        if finding < 1:
            raise errors.YoursToFix("findings are numbered from 1")
        reason = " ".join(body.reason.split())
        task = review_word(task_id, f"dismiss:{round_no}:{finding}:{reason}", who)
        dismissed = {"round": round_no, "finding": finding, "reason": reason}
        events.emit("finding_dismissed", dismissed, task_id=task_id, actor=who.actor)
        return row(task)

    def operator_review(task_id: str, who: Caller, change, event: str, payload: dict) -> dict:
        with app.state.pool.connection() as conn:
            visible(store.get(conn, task_id), who)
            task = change(conn)
        events.emit(event, payload, task_id=task_id, actor=who.actor)
        return row(task)

    @app.post("/v1/tasks/{task_id}/review/claim", status_code=202)
    def claim_review(task_id: str, who: Caller = Depends(caller)) -> dict:
        """Take the review of a running task's pull request over. The agent's review still finishes, and the
        round then waits for this operator's verdict. The first claim wins; another operator's is refused,
        naming who holds it."""
        return operator_review(
            task_id, who, lambda conn: store.claim_review(conn, task_id, who.actor), "operator_review_claimed", {}
        )

    @app.post("/v1/tasks/{task_id}/review/release", status_code=202)
    def release_review(task_id: str, who: Caller = Depends(caller)) -> dict:
        """Give a claimed review back: the round decides on the agent's verdict."""
        return operator_review(
            task_id,
            who,
            lambda conn: store.end_review_claim(conn, task_id, who.actor, "release"),
            "operator_review_released",
            {},
        )

    @app.post("/v1/tasks/{task_id}/review/verdict", status_code=202)
    def review_verdict(task_id: str, body: VerdictIn, who: Caller = Depends(caller)) -> dict:
        """The verdict of the operator who holds the review, once the agent's review has finished: which of the
        agent's findings they keep (numbered from 1) and their own. With none of either the round is clean;
        otherwise the fix run is asked for them. Posted on the pull request under the operator's name."""
        if body.verdict == "clean" and (body.keep or body.findings):
            raise errors.YoursToFix(
                "a clean verdict cannot keep or add a finding. Remove the findings, or choose changes"
            )
        if body.verdict == "changes" and not (body.keep or body.findings):
            raise errors.YoursToFix("a changes verdict needs at least one finding. Keep or add one, or choose clean")
        word = "verdict:" + json.dumps(
            {"keep": sorted(set(body.keep)), "findings": [f.model_dump(exclude_none=True) for f in body.findings]}
        )
        submitted = {"verdict": body.verdict, "kept": len(set(body.keep)), "findings": len(body.findings)}
        return operator_review(
            task_id,
            who,
            lambda conn: store.end_review_claim(conn, task_id, who.actor, word),
            "operator_review_submitted",
            submitted,
        )

    @app.post("/v1/tasks/{task_id}/reviews/{round_no}/proceed", status_code=202)
    def proceed_review(task_id: str, round_no: int, who: Caller = Depends(caller)) -> dict:
        """End the wait on a held review now: its fix run starts with the findings not dismissed, or, with
        none left, the round counts as clean."""
        task = review_word(task_id, f"proceed:{round_no}", who)
        events.emit("review_proceeded", {"round": round_no}, task_id=task_id, actor=who.actor)
        return row(task)

    @app.post("/v1/tasks/{task_id}/budget", status_code=202)
    def budget(task_id: str, body: BudgetIn, who: Caller = Depends(caller)) -> dict:
        """An operator's answer to a task held for budget: raise its spend limit (or carry on, when its goal's
        budget was raised) or end it. The scheduler hands the answer to the task's workflow."""
        within_ceiling(body.max_usd)
        with app.state.pool.connection() as conn:
            visible(store.get(conn, task_id), who)
            task = store.decide_budget(conn, task_id, body.action, body.max_usd, who.actor)
        decided = {"action": body.action, "max_usd": str(body.max_usd) if body.max_usd is not None else None}
        events.emit("budget_decision", decided, task_id=task_id, actor=who.actor)
        return row(task)

    @app.get("/v1/tasks/{task_id}/workflow-change")
    def workflow_change(task_id: str, who: Caller = Depends(caller)) -> dict:
        """The change to the repo's workflow files that the task's push waits with: its digest, the files and
        the whole change. 404 when it waits with none."""
        with app.state.pool.connection() as conn:
            visible(store.get(conn, task_id), who)
            change = workflow_changes.waiting(conn, task_id)
        if change is None:
            raise errors.NotThere("the task has no workflow change waiting for approval. Reload the page")
        return change

    @app.post("/v1/tasks/{task_id}/workflow-change/approve", status_code=202)
    def approve_workflow_change(task_id: str, body: ApproveIn, who: Caller = Depends(caller)) -> dict:
        """A person approves the change they were shown, by its digest, and the task then pushes it. Only the
        person signed in to the console who can see the task: never an API key or a service's own work, since
        the changed workflow runs with the repo's secrets. 409 when the task waits with another change."""
        person = owners.asking()
        if not who.service or not person:
            raise inbound.NotAllowed(
                "only a person signed in to the console can approve a workflow change. Approve it on the task's page"
            )
        with app.state.pool.connection() as conn:
            visible(store.get(conn, task_id), who)
            change = workflow_changes.approve(conn, task_id, body.digest, person)
            task = store.get(conn, task_id)
        approved = {"digest": body.digest, "files": change["files"]}
        events.emit("workflow_change_approved", approved, task_id=task_id, actor=person)
        return row(task)

    @app.get("/v1/messages/pending")
    def pending(who: Caller = Depends(service_only)) -> dict:
        """Operator messages the scheduler has yet to hand over. Services only."""
        with app.state.pool.connection() as conn:
            return {"messages": store.pending_messages(conn)}

    @app.post("/v1/messages/{message_id}/delivered")
    def delivered(message_id: int, who: Caller = Depends(service_only)) -> dict:
        with app.state.pool.connection() as conn:
            store.mark_delivered(conn, message_id)
        return {"message_id": message_id}

    @app.get("/v1/tasks/{task_id}/reviews")
    def task_reviews(task_id: str, who: Caller = Depends(caller)) -> dict:
        """The task's review rounds on its pull request, oldest first, each with what came next."""
        with app.state.pool.connection() as conn:
            task = visible(store.get(conn, task_id), who)
        with inbound.reading("the task's events", "Reload to try again"):
            recorded = pages.every(events.read, task_id=task_id, event_type=",".join(reviews.SHOWN_EVENT_TYPES))
        return {"task_id": task_id, "rounds": reviews.rounds(task, recorded)}

    @app.get("/v1/performance")
    def performance_numbers(
        days: int = Query(30, ge=1, le=365),
        first: date | None = Query(default=None, alias="from"),
        last: date | None = Query(default=None, alias="to"),
        who: Caller = Depends(caller),
    ) -> dict:
        """What the work cost for the tasks whose last run finished in a range: from one day to another (UTC,
        both included), or with neither the last `days`. The cost per task, per pull request and per goal, the
        dollar-hours per successfully completed task and the tries to green, each as an average and a median,
        the first-try green rate, and the total, wasted, review-loop and planning spend (tasks/performance.py)."""
        until = datetime.now(timezone.utc)
        since = until - timedelta(days=days)
        if first or last:
            end = last or until.date()
            start = first or end - timedelta(days=days - 1)
            if start > end or (end - start).days > 365:
                raise errors.YoursToFix("give a span of 1 to 366 days, with the start on or before the end")
            since = datetime.combine(start, datetime.min.time(), timezone.utc)
            until = datetime.combine(end + timedelta(days=1), datetime.min.time(), timezone.utc)
        with inbound.reading("the run events", "Reload to try again"):
            recorded = pages.every(events.read, event_type=",".join(performance.EVENT_TYPES))
        ids = sorted({e["task_id"] for e in recorded if e.get("task_id")})
        with app.state.pool.connection() as conn:
            # A console user's figures are of their own goals' tasks only.
            mine = store.seen(conn, ids)
            recorded = [e for e in recorded if e.get("task_id") in mine]
            goals, types = store.goals_of(conn, sorted(mine))
        numbers = performance.summary(recorded, goals, since, until, types)
        mine = numbers["dollar_hours_per_completed_task"]
        return {
            "since": since.isoformat(),
            "until": until.isoformat(),
            **numbers,
            # The date of the first record, so the page can say when a range starts before it.
            "first_record": performance.first_record(recorded),
            # Where that figure stands among measured harness and model pairs (tasks/leaderboard.py). The
            # average is the one their figures are: Σ(D × H) over Σ C.
            "leaderboard": leaderboard.board(mine["average"], numbers["tasks"]),
        }

    @app.get("/v1/performance/series")
    def performance_series(
        first: date = Query(alias="from"),
        last: date = Query(alias="to"),
        bucket: str = Query("day", pattern="^(day|week)$"),
        who: Caller = Depends(caller),
    ) -> dict:
        """Each big Performance figure over a range, a day or a week at a time, for a chart: each bucket's
        average and median, the range's own, and a trend line (tasks/performance.py, series). The tasks are the
        same as GET /v1/performance takes for the range."""
        if first > last or (last - first).days > 365:
            raise errors.YoursToFix("give a span of 1 to 366 days, with the start on or before the end")
        since = datetime.combine(first, datetime.min.time(), timezone.utc)
        until = datetime.combine(last + timedelta(days=1), datetime.min.time(), timezone.utc)
        with inbound.reading("the run events", "Reload to try again"):
            recorded = pages.every(events.read, event_type=",".join(performance.EVENT_TYPES))
        ids = sorted({e["task_id"] for e in recorded if e.get("task_id")})
        with app.state.pool.connection() as conn:
            # A console user's figures are of their own goals' tasks only.
            mine = store.seen(conn, ids)
            recorded = [e for e in recorded if e.get("task_id") in mine]
            goals, types = store.goals_of(conn, sorted(mine))
        return performance.series(recorded, goals, since, until, types, bucket)

    @app.get("/v1/reviewers")
    def reviewers_table(days: int = Query(30, ge=1, le=365), who: Caller = Depends(caller)) -> dict:
        """How each reviewer's findings turned out over the last `days`: rounds, findings, fixed, not fixed,
        dismissed and never judged, and what its review runs cost (tasks/reviewers.py). Read from the events."""
        until = datetime.now(timezone.utc)
        since = until - timedelta(days=days)
        with inbound.reading("the review events", "Reload to try again"):
            recorded = pages.every(events.read, event_type=",".join(reviewers.EVENT_TYPES))
        with app.state.pool.connection() as conn:
            mine = store.seen(conn, sorted({e["task_id"] for e in recorded if e.get("task_id")}))
        return {
            "since": since.isoformat(),
            "until": until.isoformat(),
            "reviewers": reviewers.table([e for e in recorded if e.get("task_id") in mine], since, until),
        }

    @app.get("/v1/tasks/{task_id}/spend")
    def task_spend(task_id: str, who: Caller = Depends(caller)) -> dict:
        """Where the task's money went: each of its runs with its kind, turns, tokens and cost, oldest first,
        and their totals against the task's spend limit."""
        with app.state.pool.connection() as conn:
            task = visible(store.get(conn, task_id), who)
        with inbound.reading("the task's events", "Reload to try again"):
            recorded = pages.every(events.read, task_id=task_id, event_type=",".join(spend.SPEND_EVENT_TYPES))
        rows = spend.runs(recorded)
        return {
            "task_id": task_id,
            "max_usd": task["max_usd"],
            "runs": rows,
            "totals": spend.totals(rows, spend.writing(recorded)),
        }

    @app.post("/v1/tasks/{task_id}/clear")
    def clear(task_id: str, who: Caller = Depends(caller)) -> dict:
        """Take a ready or review_unresolved task off the list: closed when its pull request merged, as the
        merge's recorded event shows, else canceled. The pull request on GitHub is left as it is. Only a merge of
        the pull request it holds now counts: a reopened task's earlier one merged too (pulls.of_pull_request)."""
        with app.state.pool.connection() as conn:
            task = visible(store.get(conn, task_id), who)
        if task["status"] not in CLEARABLE:
            raise errors.NotNow(
                f"the task is {task['status']}, and only a task waiting at its pull request can be cleared. Reload the page"
            )
        number = (task.get("pr_url") or "").rstrip("/").rsplit("/", 1)[-1] or "?"
        try:
            recorded = pages.every(events.read, task_id=task_id, event_type="pull_request_merged")
            merged = bool(pulls.of_pull_request(recorded, task.get("pr_url") or ""))
        except Exception:  # noqa: BLE001 - an unreadable record clears as canceled, which the reason says
            merged = False
        if merged:
            status, reason = "closed", f"its pull request #{number} merged"
        else:
            status, reason = "canceled", f"cleared by {who.actor} with pull request #{number} not merged"
        with app.state.pool.connection() as conn:
            task, previous = store.set_status(conn, task_id, status, reason)
        emit_status(task, previous, who.actor)
        return row(task)

    @app.post("/v1/tasks/{task_id}/recover")
    def recover(task_id: str, body: RecoverIn, who: Caller = Depends(service_only)) -> dict:
        """The supervisor's move for a running or admitted task that has no RunTask workflow behind it: back
        to the queue for a new workflow, canceled when it was asked to cancel, or failed once it has been
        recovered too often. 409 for a task in any other status."""
        with app.state.pool.connection() as conn:
            task, previous = store.recover(conn, task_id, body.why, body.spent_usd)
        emit_status(task, previous, who.actor)
        events.emit(
            "task_recovered",
            {"from": previous, "to": task["status"], "recoveries": task["recoveries"], "why": body.why},
            task_id=task_id,
            actor=who.actor,
        )
        return task

    @app.post("/v1/tasks/{task_id}/stopped-by-switch")
    def stopped_by_switch(task_id: str, body: StoppedIn, who: Caller = Depends(service_only)) -> dict:
        """The scheduler's record that the kill switch stopped this try of the task. Answers whether the task
        is marked: one that has moved on, or that someone had asked to cancel, is not."""
        with app.state.pool.connection() as conn:
            return {"marked": store.mark_stopped_by_switch(conn, task_id, body.retries)}

    @app.post("/v1/tasks/{task_id}/drive", status_code=202)
    def drive(task_id: str, body: DriveIn, who: Caller = Depends(service_only)) -> dict:
        """The supervisor's move for a ready or review_unresolved task it can move on: back to the queue for
        its pull request's merge, or through its review loop, with what it spent carried over. 409 for a task
        in any other status, one with no pull request, or one already sent back as often as allowed."""
        with app.state.pool.connection() as conn:
            task, previous = store.drive(
                conn, task_id, body.action, body.why, body.spent_usd, body.counted, body.complexity, body.after_restart
            )
        emit_status(task, previous, who.actor)
        events.emit(
            "task_driven",
            {"action": body.action, "why": body.why, "drives": task["drives"], "resume": task["resume"]},
            task_id=task_id,
            actor=who.actor,
        )
        return task

    @app.post("/v1/tasks/{task_id}/name")
    def set_name(task_id: str, body: NameIn, who: Caller = Depends(service_only)) -> dict:
        """Give a task its short name: the planner's, once it has written one."""
        with app.state.pool.connection() as conn:
            return store.set_name(conn, task_id, body.name)

    @app.post("/v1/tasks/{task_id}/status")
    def set_status(task_id: str, body: StatusIn, who: Caller = Depends(service_only)) -> dict:
        settable = {"pr_url", "head_sha", "owner", "waiting_on", "reason_kind", "reason_facts"}
        fields = {k: v for k, v in body.model_dump().items() if k in settable and v is not None}
        with app.state.pool.connection() as conn:
            before = store.get(conn, task_id)
            task, previous = store.set_status(conn, task_id, body.status, body.reason, **fields)
        emit_status(task, previous, who.actor)
        if task["waiting_on"] == "budget" and before.get("waiting_on") != "budget":
            log.info("task %s is held for budget: %s", task_id, task["status_reason"])
            events.emit("budget_hold", {"reason": task["status_reason"] or ""}, task_id=task_id, actor=who.actor)
        # A review held before its fix run, or a round waiting for the verdict of the operator who took it over.
        if task["waiting_on"] in ("review", "operator_review") and before.get("waiting_on") != task["waiting_on"]:
            events.emit("review_hold", {"reason": task["status_reason"] or ""}, task_id=task_id, actor=who.actor)
        if task["waiting_on"] == "workflow_change" and before.get("waiting_on") != "workflow_change":
            reason = {"reason": task["status_reason"] or ""}
            events.emit("workflow_change_held", reason, task_id=task_id, actor=who.actor)
        return task

    return app
