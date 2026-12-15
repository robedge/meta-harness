"""One pass of the supervisor: look at every open task, decide who has it, and move the ones no one has.

A pass reads each task that has not ended closed, gathers where it stands (its row, its RunTask workflow in
Temporal, its pull request on the code host, its goal), asks rules.decide who has it, and saves the answer
(standing.py). Where the answer is the supervisor, the pass acts:

    recover               a task with no workflow behind it goes back to the queue, to resume where its pull
                          request stands, with what it spent carried over; a task asked to cancel is canceled
    end_at_pull_request   a task whose pull request merged or closed, which no goal's sweep covers, is closed
                          or canceled, and so is a queued task sent back to a pull request that a person merged
                          or closed since
    stop_at_pull_request  a running task whose pull request merged or closed outside Muxxy has its run stopped,
                          and its run ends it as merged or as closed, in every goal
    merge                 a ready task of a goal that merges by itself, whose pull request the code host
                          would take or that conflicts with its base, goes back for its merge; the merge
                          step resolves a conflict in a fix run first
    review                one whose checks failed after its review goes back through its review loop, and so
                          does a ready task one of whose checks stopped, whoever merges it: its loop's wait
                          starts the check again, and the review that passed stands at the same commit. So does
                          a task that waits for its repo's time limit, once the default branch changed a
                          workflow file its pull request does not stand on, once for those commits
    wait                  one whose checks have not reported is looked at again next pass, and so is one that
                          waits on an outside system that is down (meta_harness/outside.py): GitHub Actions, the
                          code host, a model provider, the tracker, Temporal. Nothing is retried into an outage
                          and none of the task's tries or clocks run through it
    restart_checks        one whose required checks never started, with GitHub Actions up, has its pull request
                          closed and reopened so GitHub starts them, once per head commit
    retry                 a failed task whose failure was the system's (failures.py) runs again, after a
                          wait that grows with each try; a review loop the system stopped goes back the same
    cancel_for_goal       a task that has not started, of a goal that ended, is canceled

Every action is safe to repeat: the task service refuses a move that no longer applies. A task is acted on
only after it has stood in its situation for GRACE, so a status write still on its way is not taken for a
lost one, and an action that fails is tried again with a longer wait each time. Nothing a pass cannot read
(Temporal, the code host, one goal) stops the pass: that task's facts say unknown, and no one is moved on
an unknown.
"""

import asyncio
import dataclasses
import logging
import time
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from collections.abc import Awaitable, Callable
from typing import Any, Protocol

from meta_harness import spend
from meta_harness import acting, db, errors, fallback, outside, owners, said, shown, user_keys
from meta_harness.planner import check_limits, cost_facts, store as goal_store
from meta_harness import code_hosts
from meta_harness.code_hosts import CodeHostError
from meta_harness.supervisor import diagnose, explain, failures, ledger, pulls, remedies, standing, stops, too_large
from meta_harness.supervisor.remedies import registry
from meta_harness.supervisor.remedies.drive import UNCOUNTED_SITUATIONS, Retry
from meta_harness.supervisor.remedies.raise_limit import for_task, over_ceiling, will_raise
from meta_harness.config.kinds import max_turns_for, remedy_tries
from meta_harness.run_service import base_failures, checks_again, routing
from meta_harness.scheduler.admission import has_open_pull_request
from meta_harness.supervisor.rules import (
    GOES_STALE,
    OPEN_STATUSES,
    RETRY_WINDOW,
    SET_ASIDE,
    SWEPT,
    Decision,
    Facts,
    after_restart,
    decide,
    retries,
    retry_wait,
)
from meta_harness.tasks.client import TaskApiError, TaskClient
from meta_harness import work
from meta_harness.events.client import Events

log = logging.getLogger("meta_harness.supervisor")

# How long a task stands with no one having it before the supervisor recovers it. A workflow that just
# ended may still be writing the task's last status, and one just started has not marked it running yet.
GRACE = timedelta(minutes=3)
# The wait before an action that failed is tried again: doubled each time, up to the longest.
RETRY_FIRST = timedelta(minutes=1)
RETRY_LONGEST = timedelta(hours=1)
# How long a read of a pull request stands, so a pass does not read every parked task's each minute.
PULL_SECONDS = 300.0
# How long a read of how a pull request stands for a merge is kept: shorter, since a merge waits on it.
MERGEABLE_SECONDS = 120.0
# The longest a wait of the supervisor's that no outside system ends lasts before it asks a person (rules.GOES_STALE):
# a pull request's checks that have not reported, or a change a failed task's run needs that has not merged.
WAIT_LONGEST = timedelta(hours=24)
# How long a read of a repo's default branch head stands: a task that waits for a change reads it each pass.
BASE_SECONDS = 300.0
# How long a pull request's required checks may have no run at all, with GitHub Actions up, before the supervisor
# restarts them; and after a restart, how long it waits again before it asks a person. GitHub starts a pull
# request's workflows within a minute or two when it is well. Read at startup: a bad value falls back to 600
# and says so (fallback.py).
CHECKS_MISSING_SECONDS = fallback.seconds("MH_CHECKS_MISSING_SECONDS", 600.0)
# The wait for required checks to start, with GitHub Actions up. An outage is not part of it: once GitHub
# recovers it may still start the workflows it held, so the wait starts again then.
MISSING_WAITS = ("checks_missing_waiting",)
# What _failure answers besides failures.kind's two: the model that reads an unknown failure could not be asked
# (rules: failure_unread), or the goal's owner has no model key to ask it with (rules: needs_model_key).
UNREAD = "unread"
NO_KEY = "no_key"


class Workflows(Protocol):
    async def state(self, task_id: str) -> str:
        """running, ended, none or unknown (rules.WORKFLOWS)."""
        ...

    async def end_at_pull_request(self, task_id: str, state: str, pr_url: str) -> bool:
        """Stops the task's run because its pull request ended outside Muxxy, and the run ends the task as that end.
        False when no workflow is running to stop. Raises WorkflowUnreachable when Temporal does not answer."""
        ...


class WorkflowUnreachable(errors.OutsideError):
    """Temporal did not take the Task Manager's word for a task's workflow. The next pass tries again."""


@dataclass
class PassResult:
    looked_at: int = 0
    # Task ids by what the supervisor did, and what it could not do.
    recovered: list[str] = field(default_factory=list)
    # Sent back for a merge, or through the review loop.
    driven: list[str] = field(default_factory=list)
    ended: list[str] = field(default_factory=list)
    canceled: list[str] = field(default_factory=list)
    errors: list[str] = field(default_factory=list)
    # How many tasks each owner has.
    owners: dict[str, int] = field(default_factory=dict)


class TemporalWorkflows:
    """Whether a task's RunTask workflow is running, from Temporal."""

    def __init__(self) -> None:
        self._client = None

    async def state(self, task_id: str) -> str:
        from temporalio.client import WorkflowExecutionStatus
        from temporalio.service import RPCError, RPCStatusCode

        from meta_harness.run_service import start

        try:
            if self._client is None:
                self._client = await start.client()
            described = await self._client.get_workflow_handle(task_id).describe()
        except RPCError as err:
            if err.status == RPCStatusCode.NOT_FOUND:
                outside.worked("temporal")
                return "none"
            outside.gave_up("temporal", str(err))
            return "unknown"
        except Exception as err:  # noqa: BLE001 - Temporal not reachable: the task's workflow is unknown, not gone
            self._client = None
            outside.gave_up("temporal", str(err))
            return "unknown"
        outside.worked("temporal")
        return "running" if described.status in (None, WorkflowExecutionStatus.RUNNING) else "ended"

    async def end_at_pull_request(self, task_id: str, state: str, pr_url: str) -> bool:
        """Cancels the task's RunTask workflow with a reason that names its pull request's end (pulls.cancel_reason).
        The run stops and is counted as for any cancel, and the workflow ends the task as merged or as closed."""
        from temporalio.service import RPCError, RPCStatusCode

        from meta_harness.run_service import start

        try:
            if self._client is None:
                self._client = await start.client()
            await self._client.get_workflow_handle(task_id).cancel(reason=pulls.cancel_reason(state, pr_url))
        except RPCError as err:
            if err.status == RPCStatusCode.NOT_FOUND:
                outside.worked("temporal")
                return False
            outside.gave_up("temporal", str(err))
            raise WorkflowUnreachable(f"Temporal did not take the stop of the task's run: {err}") from err
        except Exception as err:  # noqa: BLE001 - Temporal not reachable: the stop is tried again next pass
            self._client = None
            outside.gave_up("temporal", str(err))
            raise WorkflowUnreachable(f"Temporal did not take the stop of the task's run: {err}") from err
        outside.worked("temporal")
        return True


class Supervisor:
    def __init__(
        self,
        tasks: TaskClient,
        events: Events,
        workflows: Workflows,
        host: code_hosts.CodeHost | None = None,
        diagnoser: diagnose.Diagnoser | None = None,
        actions_down: Callable[[], Awaitable[bool]] | None = None,
        health: Callable[[], Awaitable[outside.Health]] | None = None,
    ) -> None:
        self.tasks = tasks
        self.events = events
        self.diagnoser = diagnoser or diagnose.diagnose
        self.workflows = workflows
        self.host = host or code_hosts.of()
        # Which outside systems are down (outside.health), read once at the start of each pass. actions_down
        # is a test's own word for GitHub Actions, over whatever the reading says.
        self.health = health or outside.health
        self.actions_down = actions_down
        self._health = outside.Health()
        # When the supervisor last let one task try each system that had gone quiet (outside.State.unsettled).
        self._probed: dict[str, datetime] = {}
        self._pulls: dict[str, tuple[float, Any]] = {}
        # How each task's pull request stands for a merge, read at most once every MERGEABLE_SECONDS (_Mergeable).
        self._mergeable: dict[str, _Mergeable] = {}
        # Each repo's default branch head, for the tasks that wait for a change to merge (_base_moved).
        self._bases: dict[str, tuple[float, str]] = {}
        # For each task that waits for its repo's time limit: the default branch head and the pull request head its
        # last answer of checks_again.workflows_behind was for, that answer, and the default branch's workflow commits
        # it was read against (_limit_facts). Asked again only once either head moves.
        self._behind: dict[str, tuple[str, str, bool, str]] = {}
        # Each default branch's workflow commits, read once in a pass for every task that waits on it.
        self._workflow_reads: dict[tuple[str, str], list[str]] = {}
        # The open issue that raises each repo's time limit for a check, by (repo, check key), read once in a pass.
        self._raising: dict[tuple[str, tuple[str, int]], str] = {}
        # The issue each waiting task waited for at its last look: once it is no longer open, the default branch is
        # read fresh, so the task goes back to its checks as soon as the change is on it.
        self._raised: dict[str, str] = {}

    async def pass_once(self, now: datetime | None = None) -> PassResult:
        """Look at every open task once. Raises only when the tasks cannot be listed at all."""
        now = now or datetime.now(UTC)
        result = PassResult()
        self._workflow_reads, self._raising = {}, {}
        self._health = await self._read_health()
        found = await asyncio.to_thread(cost_facts.every_task, self.tasks, None, list(OPEN_STATUSES))
        before = await asyncio.to_thread(_standings)
        admitted = await asyncio.to_thread(_admitted)
        goals: dict[str, dict | None] = {}
        by_id = {task["id"]: task for task in found}
        for task in found:
            work.current().acting(await asyncio.to_thread(acting.of_goal, task.get("goal_id"))).begin()
            result.looked_at += 1
            try:
                goal = await self._goal(task.get("goal_id"), goals)
                earlier = before.get(task["id"])
                # A wait no outside system ends goes stale once it has lasted WAIT_LONGEST, and stays stale while
                # it is still that wait's stop (rules.GOES_STALE): one rule for every such wait.
                stale = earlier is not None and (
                    earlier.situation in (*GOES_STALE.values(), SET_ASIDE)
                    or (earlier.situation in GOES_STALE and now - earlier.since >= WAIT_LONGEST)
                )
                facts, pull = await self._facts(task, goal, task["id"] in admitted, stale, now, earlier)
                if task["status"] == "blocked" and facts.goal in SWEPT:
                    how, blocker = await asyncio.to_thread(dependency, task, by_id, before)
                    # An issue an outage holds: this task waits with it ("name|system", dependency).
                    if how == "outside":
                        blocker, _, held = blocker.partition("|")
                        facts = dataclasses.replace(facts, blocker=blocker, blocked_by=held)
                    else:
                        facts = dataclasses.replace(facts, dependency=how, blocker=blocker)
                decision = decide(facts)
            except Exception as err:  # noqa: BLE001 - one task's facts must not stop the pass for the rest
                log.warning(
                    "could not read %s's facts: %s: %s", task["id"], type(err).__name__, err, extra={"problem": "work"}
                )
                result.errors.append(f"{task['id']}: {err}")
                continue
            result.owners[decision.owner] = result.owners.get(decision.owner, 0) + 1
            changed = await asyncio.to_thread(_save, task["id"], decision)
            # A stop is logged once: when the task reaches it, or when a situation the Task Manager was acting on
            # is handed to a person (standing.save sees no change then: the situation is the same).
            handed = earlier is not None and earlier.owner != "operator" and earlier.situation == decision.situation
            if (changed or handed) and stops.stopped(decision.owner, decision.situation, decision.kind):
                stops.logged(task["id"], str(decision.facts.get("cause") or decision.situation), decision.reason)
            if changed:
                self.events.emit(
                    "task_standing",
                    {
                        "owner": decision.owner,
                        "situation": decision.situation,
                        "reason": decision.reason,
                        "ask": decision.ask,
                        **({"system": decision.system} if decision.system else {}),
                        # The system's name, so a page that draws the wait later names it, though it has recovered.
                        **(
                            {"system_name": outside.BY_ID[decision.system].name}
                            if decision.system in outside.BY_ID
                            else {}
                        ),
                        "kind": decision.kind,
                        "facts": decision.facts,
                        "autonomy": facts.autonomy,
                        # What a person reads at the goal's autonomy: one sentence at Assertive and YOLO.
                        "said": said.served(decision.reason, decision.kind, decision.facts, facts.autonomy),
                    },
                    task_id=task["id"],
                    actor="supervisor",
                    # The version that carries what a person reads at the goal's autonomy (said.py `served`).
                    schema_version=5,
                )
            if decision.action == "end_hold" and await asyncio.to_thread(
                ledger.applied_within, task["id"], "raise_limit", RAISE_SETTLES_MINUTES
            ):
                # The raise was made a moment ago and its answer may still be on its way to the workflow: an
                # end sent now could arrive with it and win. The hold is looked at again on a later pass.
                continue
            if decision.action and _due(decision, earlier if not changed else None, now):
                await self._act(task, goal, pull, decision, result, facts)
        await asyncio.to_thread(_forget, [task["id"] for task in found])
        return result

    async def _read_health(self) -> outside.Health:
        """Which outside systems are down, for this pass. Unreadable reads as all up, as outside.py says."""
        try:
            health = await self.health()
        except Exception as err:  # noqa: BLE001 - nothing waits on a guess
            log.warning(
                "which outside systems are down could not be read, so all are taken as up: %s",
                err,
                extra={"problem": "outside"},
            )
            health = outside.Health()
        if self.actions_down is not None:
            try:
                down = bool(await self.actions_down())
            except Exception as err:  # noqa: BLE001 - an unread status page reads as up
                log.warning(
                    "whether GitHub Actions is down could not be read, so it is taken as up: %s",
                    err,
                    extra={"problem": "outside"},
                )
                down = False
            health = outside.Health(health)
            health["github_actions"] = outside.State("github_actions", down=down, source=outside.STATUS_PAGE)
        return health

    def _outside(self, task: dict, now: datetime) -> tuple[str, bool]:
        """For a failed or unresolved task: the outside system its failure names when that system is down now,
        and whether that system has come back since the task stopped (so it is tried once more, uncounted).

        A system that went quiet with no success since (unsettled) is tried by one task at a time: that task
        goes, the others still wait, and whether it works or fails settles the system for all of them."""
        system = failures.of(task).outside
        if not system:
            return "", False
        state = self._health.of(system)
        if state.down:
            return system, False
        changed = task.get("status_changed_at")
        stopped = datetime.fromisoformat(str(changed)) if changed else None
        if state.unsettled:
            last = self._probed.get(system)
            if last is not None and now - last < timedelta(seconds=outside.WINDOW_SECONDS):
                return system, False
            self._probed[system] = now
            return "", True
        return "", self._health.recovered_after(system, stopped) is not None

    async def _goal(self, goal_id: str | None, known: dict[str, dict | None]) -> dict | None:
        if not goal_id:
            return None
        if goal_id not in known:
            known[goal_id] = await asyncio.to_thread(_goal, goal_id)
        return known[goal_id]

    async def _facts(
        self,
        task: dict,
        goal: dict | None,
        admitted: bool,
        stale: bool,
        now: datetime,
        earlier: standing.Standing | None = None,
    ) -> tuple[Facts, Any]:
        status = task["status"]
        workflow = "none"
        if status in shown.LIVE or (status == "queued" and admitted):
            workflow = await self.workflows.state(task["id"])
        # Every task that holds its pull request has it read: has_open_pull_request is the one definition of which
        # do, and the scheduler holds their paths by it. A canceled task's is read too, which it may have left open.
        held_state, held = "none", None
        if task.get("pr_url") and (has_open_pull_request(task) or status == "canceled"):
            held_state, held = await self._pull(task)
        # A task parked at its pull request, or canceled, is decided on all of it. A queued or running one only on
        # its end: one that merged or closed outside Muxxy while the task held it. Muxxy's own merge is not that:
        # its run goes on to the merge commit's checks.
        parked = status in ("ready", "review_unresolved", "canceled")
        if not parked and pulls.ended_while_held(held, task, now):
            # An end stops a run only as a fresh read shows it. A restart of the checks closes the pull request for a
            # moment (pulls.SETTLES), and a read kept from that moment for PULL_SECONDS can outlive SETTLES.
            held_state, held = await self._pull(task, fresh=True)
        ended_outside = (
            not parked
            and pulls.ended_while_held(held, task, now)
            and not (held_state == "merged" and await asyncio.to_thread(_merged_it, self.events, task))
        )
        pull_state, pull = (held_state, held) if parked or ended_outside else ("none", None)
        auto_merge = bool(goal and goal.get("auto_merge"))
        how = "unknown"
        # A task the supervisor may merge has its pull request's mergeability read, and so does an unresolved
        # review's: a conflict there is resolved, or said to the operator who has it.
        # A merge that was asked for and waits for the base keeps the ask: `resume` says what was asked last.
        merge_asked = status == "ready" and task.get("resume") == "merge" and failures.waits_for_base(task)
        may_merge = status == "ready" and ((auto_merge and goal["status"] in SWEPT) or merge_asked)
        # A ready task's pull request is read whoever merges it: a person asked to merge reads how it stands now,
        # a conflict or failed checks included, as the supervisor does for a merge of its own.
        if pull_state == "open" and status in ("ready", "review_unresolved"):
            how = await self._how_mergeable(task, pull)
        if how == "clean" and await asyncio.to_thread(_checks_never_ran, task, pull.head_sha if pull else ""):
            # GitHub says it can merge and refuses each merge for a required check that has not run: the checks
            # never started, whatever the pull request's state says.
            how = "checks_missing"
            # The refused asks were the wait: the checks are restarted now, once, and a person is asked only
            # if the merge is refused the same way as often again after that.
            missing = {**await self._missing(task, pull, earlier, now), "missing_long": True}
        elif how == "checks_missing":
            missing = await self._missing(task, pull, earlier, now)
        elif how == "checks_stopped":
            # A check that stopped is started again through the task's review loop, which waits for GitHub Actions
            # while it is down (rules._stopped_check).
            missing = {"actions_down": self._health.is_down("github_actions")}
        else:
            missing = {}
        seen = Reviews()
        if pull_state == "open":
            seen = await asyncio.to_thread(reviews_seen, self.events, task["id"])
        # A retry after the worker's own restart is not one of the task's tries: it has a count of its own.
        tried, most = retries(task)
        wait = retry_wait(tried)
        # The last review passed the commit the pull request is at, whatever the workflow's reason says.
        passed_head = bool(seen.clean_head) and pull is not None and seen.clean_head == pull.head_sha
        stopped = status in ("failed", "review_unresolved")
        failure = await self._failure(task) if stopped else "permanent"
        permission = failures.of(task).permission if stopped else None
        if failure == NO_KEY:
            failure, permission = failures.PERMANENT, permission or "model_key"
        waits_on, after_outside = self._outside(task, now) if stopped and not permission else ("", False)
        if failure == UNREAD and self._health.is_down("model_gateway"):
            waits_on = waits_on or "model_gateway"
        # A merge that waits on checks waits on GitHub Actions while it is down, and one the code host will not
        # describe waits on the code host while that is: neither is a wait a person can end.
        if (
            pull_state == "open"
            and (may_merge or stopped)
            and how in ("checks_pending", "checks_missing", "checks_stopped")
        ):
            waits_on = waits_on or ("github_actions" if self._health.is_down("github_actions") else "")
        if "unknown" in (pull_state, how if pull_state == "open" and (may_merge or stopped) else ""):
            hosts = self._health.first_down(("github_api", "github_pulls"))
            waits_on = waits_on or (hosts.id if hosts else "")
        needs = tuple(system for system in outside.RUN_NEEDS if self._health.is_down(system))
        # A task that has used more turns than its size allows is not converging: the Task Manager's own
        # send-backs stop, and the task's next step is a person's or it is set aside.
        past_turns = (stopped or status == "ready") and await asyncio.to_thread(over_turns, self.events, task)
        # Its run needs a change that is not on the default branch yet (rules._waits_for_work). Its rerun is the retry
        # remedy's, so with that remedy off (retry_left) a person is asked at once.
        unmerged = status == "failed" and failures.of(task).unmerged
        if missing.get("actions_down") and not waits_on:
            waits_on = "github_actions"
        # What stopped it, as its card says it: a stop said.py has no sentence for is said in the card's words.
        diagnosed = (explain.diagnose(task) or {}) if stopped else {}
        # A check whose time limit is too low: the task waits for its repo's limit (rules._limit_low).
        limit = check_limits.of_task(task) if pull_state == "open" else None
        return (
            Facts(
                status=status,
                workflow=workflow,
                pull=pull_state,
                goal=goal["status"] if goal else "none",
                waiting_on=task.get("waiting_on") or "",
                cancel_requested=bool(task.get("cancel_requested")),
                held_for_operator=failures.of(task).held_for_operator,
                security_refused=failures.of(task).security_refused,
                unreviewed=failures.of(task).unreviewed,
                # A planning task is taken up with Plan again, from its goal.
                stopped_by_switch=bool(task.get("stopped_by_switch")) and task.get("task_type") != "plan",
                head=pull.head_sha if pull is not None else "",
                merge_refused_at_head=how == "clean"
                and await asyncio.to_thread(_merge_refused_at, task, pull.head_sha if pull is not None else ""),
                admitted=admitted,
                auto_merge=auto_merge,
                merge_asked=merge_asked,
                autonomy=str((goal or {}).get("autonomy") or "standard"),
                mergeable=how,
                drives_left=tried < most,
                restarted=after_restart(task),
                restart_retries=int(task.get("restart_retries") or 0),
                failure=failure,
                outside=waits_on,
                unmerged=unmerged,
                base_moved=unmerged and await self._base_moved(task),
                change=str((task.get("reason_facts") or {}).get("change") or "") if unmerged else "",
                needs_down=needs,
                after_outside=after_outside,
                permission=permission or "",
                blocked_what=str((task.get("reason_facts") or {}).get("what") or "") if permission == "sandbox" else "",
                blocked_needs=str((task.get("reason_facts") or {}).get("needs") or "")
                if permission == "sandbox"
                else "",
                retry_due=_since_status(task, now) >= wait,
                retry_at=_retry_at(task, wait),
                diagnosis=str(diagnosed.get("kind") or "").split(":")[0],
                diagnosis_cause=str(diagnosed.get("cause") or ""),
                diagnosis_fix=str(diagnosed.get("fix") or ""),
                lift=failures.lift_of(task, permission) if stopped else failures.RUN,
                failed_long_ago=_since_status(task, now) > RETRY_WINDOW,
                # Only a wait can go stale: any other situation is acted on, or is an operator's already.
                stale=stale,
                **(
                    await asyncio.to_thread(self._remedies_left, task, past_turns)
                    if status in ("failed", "review_unresolved")
                    else {}
                ),
                start_over_left=status in ("ready", "review_unresolved")
                and pull_state == "open"
                and not past_turns
                and await asyncio.to_thread(_start_over_left, task, self.events),
                raise_left=task.get("waiting_on") == "budget" and await asyncio.to_thread(self._may_raise, task, goal),
                own_limit=task.get("waiting_on") == "budget" and for_task(task),
                ended_outside=ended_outside,
                over_ceiling=task.get("waiting_on") == "budget" and await asyncio.to_thread(over_ceiling, task),
                clean_review=status == "review_unresolved" and (failures.of(task).clean_blocked or passed_head),
                review_stands=passed_head,
                reviews=seen.rounds,
                clean_reviews=seen.clean,
                findings_open=seen.findings_open,
                number=int(getattr(pull, "number", 0) or 0),
                **missing,
                **_cause(task, stopped),
                **self._stopped_facts(task, how),
                **(await self._limit_facts(task, pull, limit) if limit is not None else {}),
            ),
            pull,
        )

    async def _missing(self, task: dict, pull: Any, earlier: standing.Standing | None, now: datetime) -> dict[str, Any]:
        """The facts of a pull request whose required checks have no run on its head: which they are, whether
        GitHub Actions is down, whether they have been missing past CHECKS_MISSING_SECONDS, and whether the
        supervisor already restarted them at this head. The wait is timed from when the task's standing became
        a wait for them, so after a restart, or once an outage ends, it starts again."""
        cached = self._mergeable.get(task["id"])
        names = cached.missing if cached else ()
        down = self._health.is_down("github_actions")
        waited = earlier is not None and (
            earlier.situation in ("checks_missing_restarted", SET_ASIDE)
            or (earlier.situation in MISSING_WAITS and now - earlier.since >= timedelta(seconds=CHECKS_MISSING_SECONDS))
        )
        head = pull.head_sha if pull is not None else ""
        restarted = await asyncio.to_thread(_restarted_at, task, head)
        return {
            "missing_checks": tuple(names),
            "actions_down": down,
            "missing_long": waited,
            "checks_restarted": restarted,
        }

    @spend.records("failure_diagnosed")
    async def _failure(self, task: dict) -> str:
        """Whether the task's failure was the system's or its own: by the rules (failures.kind) when its reason
        names a failure they know, else as a model read it once (diagnose.py), recorded in the ledger."""
        reason = str(task.get("status_reason") or "")
        found = failures.of(task)
        if not reason or found.known:
            return found.kind
        because = said.capped(reason)
        found = await asyncio.to_thread(ledger.finding, task["id"], "diagnose", because)
        if found:
            return found
        try:
            # The task's goal's owner's keys pay for the model that reads its failure.
            owner = await asyncio.to_thread(owners.owner_of_goal, task.get("goal_id"))
            with work.current().paid_by(owner or None).about(task.get("repo")).run():
                kind, why, model, cost = await self.diagnoser(reason)
        except user_keys.NoKeys as err:
            # The goal's owner has no model key: theirs to add, at every level (rules.PERMISSIONS).
            log.info("task %s: its failure could not be read without a model key: %s", task["id"], err)
            return NO_KEY
        except diagnose.DiagnoseError as err:
            # The model that reads failures did not answer. That says nothing about the task: it is read again
            # next pass, and the system that keeps failing is counted as down (outside.py): the provider when the
            # gateway's answer names a provider's failure, else the gateway.
            outside.gave_up(outside.classify(err) or "model_gateway", str(err))
            log.info("task %s: its failure could not be read yet, and is read again next pass: %s", task["id"], err)
            return UNREAD
        system = kind == failures.TRANSIENT
        self.events.emit(
            "failure_diagnosed",
            {"goal_id": task.get("goal_id") or "", "kind": kind, "model": model, "usd_cost": cost},
            task_id=task["id"],
            actor="supervisor",
        )
        await self._record(
            {
                "task_id": task["id"],
                "goal_id": task.get("goal_id"),
                "situation": "failure_unclear",
                "remedy": "diagnose",
                "try": 1,
                "of": 1,
                "because": because,
                "outcome": "done",
                "did": f"read its failure as {'a problem outside it' if system else 'a problem in its own work'}: {why}",
                "next": "it is retried like any other failure from outside it"
                if system
                else "it is handled like any other failure in its own work",
                "error": None,
                "finding": kind,
            }
        )
        return kind

    def _may_raise(self, task: dict, goal: dict | None) -> bool:
        """Whether a task held for budget may have its spend limit raised by the supervisor (raise_limit)."""
        return will_raise(task, goal)

    def _remedies_left(self, task: dict, past_turns: bool = False) -> dict[str, Any]:
        """Whether each remedy for a failed or unresolved task still has tries left: the task policy's tries,
        less those the ledger counts. A task whose last route was already the complex tier has no stronger
        model to try, and one past its size's turns (past_turns) gets neither a stronger model nor more fix
        rounds: only a split is left to it, as too_large decides. Nor does a stop that counted a run's whole spend
        limit (failures.Cause.guessed): the send-back would carry that guess, and its first run would stop for budget.
        The retry remedy's tries are the task's drives, or its restart retries after the worker's own restart
        (rules.retries), which the Task API counts, so the policy only turns it on or off (retry_left)."""
        policy = routing.task_policy()
        stronger = last_tier(self.events, task["id"]) != "complex" and ledger.tries(
            task["id"], "retry_stronger"
        ) < remedy_tries(policy, "retry_stronger")
        stronger = stronger and not ledger.gave_way(task["id"], "retry_stronger")
        again = ledger.tries(task["id"], "fix_again") < remedy_tries(policy, "fix_again")
        guessed = failures.of(task).guessed
        again = again and not ledger.gave_way(task["id"], "fix_again") and not past_turns and not guessed
        stronger = stronger and not past_turns and not guessed
        # A failed task too large for one run is the planner's to split, within its tries (too_large).
        split = too_large.too_large(task, self.events)
        return {
            "stronger_left": stronger,
            "fix_again_left": again,
            "split_left": split,
            "retry_left": Retry().enabled(policy),
        }

    async def _pull(self, task: dict, fresh: bool = False) -> tuple[str, Any]:
        """The task's pull request's state on the code host, read at most once every PULL_SECONDS, or now when
        fresh."""
        cached = self._pulls.get(task["id"])
        if cached and not fresh and time.monotonic() - cached[0] < PULL_SECONDS:
            pull = cached[1]
        else:
            try:
                repo, number = code_hosts.pr_number(task["pr_url"])
            except CodeHostError:
                # A local repo's pull request is a file, with no code host to read it from.
                return "none", None
            try:
                pull = await self.host.read_pull_request(repo, number)
            except Exception:  # noqa: BLE001 - the code host did not answer: unknown, and no one is moved on it
                return "unknown", None
            self._pulls[task["id"]] = (time.monotonic(), pull)
        return ("open" if pull.state in ("open", "draft") else pull.state), pull

    async def _how_mergeable(self, task: dict, pull: Any) -> str:
        """How the task's open pull request stands for a merge (pulls.MERGEABLE), read at most once every
        MERGEABLE_SECONDS. A code host that does not answer reads as unknown, which the supervisor waits on."""
        cached = self._mergeable.get(task["id"])
        if cached and time.monotonic() - cached.at < MERGEABLE_SECONDS:
            return cached.how
        try:
            raw = await self.host.pull_request(pull.repo, pull.number)
            head = str((raw.get("head") or {}).get("sha") or pull.head_sha)
            base = str((raw.get("base") or {}).get("ref") or "")
            # What the base branch requires: a required check with no run on the head is not a pass.
            required = await self.host.required_checks(pull.repo, base)
            checks = (
                code_hosts.checks_state(await self.host.check_runs(pull.repo, head), required)
                if head
                else code_hosts.ChecksState("none", [])
            )
        except Exception:  # noqa: BLE001 - unknown, and the next pass asks again
            return "unknown"
        # A failure the base has too is not the change's, as the run's own wait judged it (base_failures.py).
        state, whose = await base_failures.state_of(pull.repo, base, head, checks, host=self.host)
        if state == pulls.INHERITED and not whose.unfixed:
            state = pulls.FIXED_ON_BASE
        how = pulls.mergeable(raw, state)
        stopped = [run for run in checks.unpassed if run.name in checks.stopped]
        self._mergeable[task["id"]] = _Mergeable(
            time.monotonic(), how, tuple(checks.missing), _named_facts(said.stopped_facts(stopped)), base
        )
        return how

    def _stopped_facts(self, task: dict, how: str) -> dict[str, Any]:
        """For a pull request with a check that stopped (mergeable checks_stopped), of a task whose review loop did not
        end on one: what the Task Manager read of it, for its sentence (rules.Facts cause_facts). Nothing for any
        other: a loop that ended on a check that stopped has the data its run recorded (_cause)."""
        cached = self._mergeable.get(task["id"])
        if how != "checks_stopped" or cached is None or failures.check_stop(task):
            return {}
        return {"cause_facts": cached.stopped}

    async def _base_moved(self, task: dict) -> bool:
        """Whether the task's repo's default branch has moved since the commit its last run started from (that
        run's run_guidance `base`), so a change the run needed may be on it now. False when either is unknown: the
        task then waits, and its wait goes stale and asks a person."""
        repo = str(task.get("repo") or "")
        started = await asyncio.to_thread(run_base, self.events, task["id"]) if repo else ""
        if not started:
            return False
        head = await self._base_head(repo)
        return bool(head) and head != started

    async def _base_head(self, repo: str, fresh: bool = False) -> str:
        """The newest commit of the repo's default branch, read at most once every BASE_SECONDS for all its tasks, or
        now when fresh. Empty when the code host does not answer: the next pass asks again."""
        cached = self._bases.get(repo)
        if cached and not fresh and time.monotonic() - cached[0] < BASE_SECONDS:
            return cached[1]
        try:
            head = await self.host.base_head(repo)
        except Exception:  # noqa: BLE001 - unknown, and no one is moved on an unknown
            return ""
        self._bases[repo] = (time.monotonic(), head)
        return head

    async def _limit_facts(self, task: dict, pull: Any, check: check_limits.Check) -> dict[str, Any]:
        """For a task whose check stopped at a time limit that is too low (check_limits.of_task): the open issue that
        raises that limit, by its name (rules.Facts limit_issue), and the default branch's workflow commits its pull
        request does not stand on, when its checks have not run with them yet (workflows_behind, _ran_with).

        The code host is asked (checks_again.workflows_behind) only once the default branch's newest commit or the
        pull request's head moved since the answer held for the task, and the branch's workflow commits are read once
        in a pass for all its tasks: a pass with nothing new on the default branch asks nothing. An answer the code
        host could not give is asked again next pass, and the task waits meanwhile."""
        repo = str(task.get("repo") or getattr(pull, "repo", "") or "")
        key = (repo.lower(), check.key)
        if key not in self._raising:
            found = await asyncio.to_thread(check_limits.raising, {repo: [check]})
            self._raising[key] = found.get(repo, {}).get(check.key, "")
        ref = self._raising[key]
        # Named as a blocked task names the issue it waits on (dependency).
        named = {"limit_issue": ref.removeprefix("github:")} if ref else {}
        was = self._raised.get(task["id"], "")
        self._raised[task["id"]] = ref
        head = str(getattr(pull, "head_sha", "") or "")
        read = self._mergeable.get(task["id"])
        base_head = await self._base_head(repo, fresh=bool(was) and not ref)
        if not head or not base_head or read is None or not read.base:
            return named
        held = self._behind.get(task["id"])
        if held is not None and held[:2] == (base_head, head):
            behind, commits = held[2], held[3]
        else:
            answer, err = await checks_again.workflows_behind(repo, read.base, head, self._workflow_reads, self.host)
            if answer is None:
                log.info("task %s: whether %s has a workflow change its branch lacks could not be read: %s",
                         task["id"], read.base, err)  # fmt: skip
                return named
            behind, commits = answer, checks_again.workflow_key(self._workflow_reads.get((repo, read.base)) or [])
            self._behind[task["id"]] = (base_head, head, behind, commits)
        if not behind or not commits or await asyncio.to_thread(_ran_with, task["id"], head, commits):
            return named
        return {**named, "workflows_behind": commits}

    def forget_reads(self, task_id: str) -> None:
        """Drop what was read of the task's pull request, so the next pass reads it fresh after a remedy."""
        self._mergeable.pop(task_id, None)
        self._pulls.pop(task_id, None)

    async def _act(
        self,
        task: dict,
        goal: dict | None,
        pull: Any,
        decision: Decision,
        result: PassResult,
        facts: Facts | None = None,
    ) -> None:
        """Apply the remedy the decision names, and record the try in the ledger (ledger.py). facts: what the decision
        was made from, which a remedy's words may name (remedies.Context)."""
        task_id = task["id"]
        try:
            remedy = registry.get(decision.action)
        except ValueError as err:
            result.errors.append(f"{task_id}: {err}")
            return
        tried = remedy.tries(task) + 1
        record = {
            "task_id": task_id,
            "goal_id": task.get("goal_id"),
            "situation": decision.situation,
            "remedy": remedy.id,
            "try": tried,
            # A send-back that is none of the task's tries has no limit to be counted against.
            "of": None if decision.situation in UNCOUNTED_SITUATIONS else remedy.of(task),
            "because": decision.reason,
        }
        try:
            outcome = await remedy.apply(remedies.Context(task, goal, pull, decision, self, facts))
        except (TaskApiError, CodeHostError, WorkflowUnreachable, ValueError) as err:
            result.errors.append(f"{task_id}: {decision.action}: {err}")
            await asyncio.to_thread(_acted, task_id, said.capped(str(err)))
            await self._record(
                {
                    **record,
                    "outcome": "failed",
                    "did": "could not apply it",
                    "next": "it is tried again later",
                    "error": said.capped(str(err)),
                }
            )
            status = err.status if isinstance(err, TaskApiError) else 0
            refused = 400 <= status < 500 and status != 409
            if refused and await asyncio.to_thread(ledger.refused_in_a_row, task_id, remedy.id) == ledger.REFUSALS:
                # Muxxy's own service refused its own remedy: a defect in Muxxy, whatever the task. It names no
                # task, so System health keeps one problem for the remedy and files it.
                log.error(
                    "the Task Manager's %s was refused %d times in a row for one task (Task API %d). Where the "
                    "remedy has a next step the Task Manager takes it; otherwise it tries again each hour. This "
                    "is a defect in Muxxy: file it from the Health page",
                    remedy.id,
                    ledger.REFUSALS,
                    status,
                    extra={"problem": "defect"},
                )
            return
        if outcome is None:
            return
        if remedy.id == "cancel_for_goal":
            result.canceled.append(task_id)
        elif outcome.outcome == "done":
            result.ended.append(task_id)
        else:
            (result.recovered if remedy.id == "recover" else result.driven).append(task_id)
        await asyncio.to_thread(_acted, task_id, "")
        await self._record(
            {
                **record,
                "outcome": outcome.outcome,
                "did": outcome.did,
                "next": outcome.next,
                "error": None,
                **({"finding": outcome.finding or decision.finding} if (outcome.finding or decision.finding) else {}),
            }
        )
        # What the supervisor did for one task: that task's own state, which is no System health problem.
        log.info("task %s: %s, so the supervisor %s", task_id, decision.reason, outcome.did)

    async def _record(self, record: dict) -> None:
        """One try in the ledger: its row, and its remedy_applied event. A ledger that cannot be written is
        logged: the remedy stands either way."""
        try:
            await asyncio.to_thread(ledger.write, record)
        except Exception as err:  # noqa: BLE001 - the remedy was applied; only its record is missing
            # Most often a row the database refuses, which only a code change fixes; a database outage is rarer.
            log.error(
                "task %s: could not record remedy %s: %s",
                record["task_id"],
                record["remedy"],
                err,
                extra={"problem": "defect"},
            )
        payload = {k: record[k] for k in ("situation", "remedy", "try", "outcome", "because", "did", "next")}
        payload["of"] = record["of"] or 0
        if record.get("error"):
            payload["error"] = record["error"]
        self.events.emit("remedy_applied", payload, task_id=record["task_id"], actor="supervisor")


def _due(decision: Decision, earlier: standing.Standing | None, now: datetime) -> bool:
    """Whether the supervisor acts on the task this pass. A recovery waits for the task to have stood GRACE
    with no workflow; any action that failed waits longer after each failure before it is tried again."""
    if decision.action == "recover" and (earlier is None or now - earlier.since < GRACE):
        return False
    if earlier is None or earlier.acted_at is None:
        return True
    wait = min(RETRY_FIRST * (2 ** max(earlier.attempts - 1, 0)), RETRY_LONGEST)
    return now - earlier.acted_at >= wait


# The data the run recorded of a pull request's check that stopped (run_service/workflows.py _stop_facts), which the
# Task Manager's sentence names in words (said.py CHECK_WORDS).
CHECK_FACTS = ("check", "check_stop", "reason", "limit_seconds", "usual_seconds", "step", "started")


def _cause(task: dict, stopped: bool) -> dict[str, Any]:
    """The cause a failed or review_unresolved task stopped on, read once for every rule (rules.Facts cause): what its
    record names that the table knows (failures.of; for a review loop, failures.review_stop). For a review loop that
    ended on a check that stopped, where no failure was the work's, the check's data as the run recorded it too
    (rules.Facts cause_facts). Nothing for any other task."""
    if not stopped:
        return {}
    cause = failures.review_stop(task) if task.get("status") == "review_unresolved" else failures.of(task).cause
    named = _named_facts(task.get("reason_facts") or {}) if cause in failures.CHECK_CAUSES else ()
    return {"cause": cause, **({"cause_facts": named} if named else {})}


def _named_facts(recorded: dict[str, Any]) -> tuple[tuple[str, Any], ...]:
    """The data of checks that stopped that a sentence names (CHECK_FACTS), as rules.Facts holds it: each fact that
    has a value, a list as a tuple of its words."""
    named = []
    for key in CHECK_FACTS:
        value = recorded.get(key)
        if isinstance(value, list):
            value = tuple(str(v) for v in value if str(v))
        if value not in (None, "", (), False):
            named.append((key, value))
    return tuple(named)


@dataclass(frozen=True)
class _Mergeable:
    """What the Task Manager read of a task's pull request for a merge (_how_mergeable): when, how it stands
    (pulls.MERGEABLE), the required checks its head has no run of, the data of the checks that stopped there, for a
    sentence (_named_facts), and the branch it merges into."""

    at: float
    how: str
    missing: tuple[str, ...]
    stopped: tuple[tuple[str, Any], ...]
    base: str = ""


def dependency(task: dict, by_id: dict[str, dict], before: dict[str, standing.Standing]) -> tuple[str, str]:
    """Where the issues a blocked task waits on stand (rules.DEPENDENCIES), and the first one in the way.

    A blocked task is queued when every issue it depends on closes, which needs each to be worked on. One
    is in the way when its task ended without closing it and waits on an operator (stuck), when it is the
    task's own issue, or when no goal holds it, so no task will ever close it (unheld). An issue whose task
    waits on an outside system's outage holds this one too, and nobody is asked (outside). An issue whose task
    is running, queued, or being retried by the supervisor is not in the way.
    """
    own = task.get("external_ref") or ""
    with db.session(autocommit=True) as conn:
        link = goal_store.link(conn, own) if own else None
        refs = (link or {}).get("depends_on") or task.get("depends_on") or []
        unheld = ""
        held_by: tuple[str, str] | None = None
        for ref in refs:
            name = str(ref).removeprefix("github:")
            if ref == own:
                return "stuck", f"{name}, its own issue"
            held = goal_store.link(conn, ref)
            if held is None or held.get("dropped"):
                unheld = unheld or name
                continue
            if held["state"] == "closed" or not held.get("task_id"):
                continue
            other = by_id.get(held["task_id"])
            was = before.get(held["task_id"])
            ended = other and other["status"] in ("failed", "canceled", "review_unresolved")
            if ended and was and (was.owner == "operator" or was.situation == SET_ASIDE):
                return "stuck", name
            if other and other["status"] in ("blocked", "ready") and was and was.situation == SET_ASIDE:
                return "stuck", name
            if was and was.owner == "outside" and was.system:
                # Not in the way of anyone a person could ask: it waits out an outage, and so does this one.
                held_by = held_by or (name, was.system)
    if unheld:
        return "unheld", unheld
    # "name|system": the first issue an outage holds, and the outside system holding it.
    return ("outside", f"{held_by[0]}|{held_by[1]}") if held_by else ("open", "")


@dataclass(frozen=True)
class Reviews:
    """What a task's reviews came to, from its pull_request_reviewed events."""

    rounds: int = 0
    clean: int = 0
    # The findings the last review left open, and the commit it passed when it was clean.
    findings_open: int = 0
    clean_head: str = ""


def reviews_seen(events: Events, task_id: str) -> Reviews:
    """The task's reviews so far. An event service that cannot be read gives none, and the rules then decide
    as they did before a review was read."""
    try:
        found = events.read(0, 500, task_id=task_id, event_type="pull_request_reviewed").get("events") or []
    except Exception as err:  # noqa: BLE001 - unread is the same as none
        log.warning("task %s: its reviews could not be read: %s", task_id, err, extra={"problem": "outside"})
        return Reviews()
    verdicts = [e.get("payload") or {} for e in found]
    if not verdicts:
        return Reviews()
    last = verdicts[-1]
    clean = last.get("verdict") == "clean"
    return Reviews(
        rounds=len(verdicts),
        clean=sum(1 for v in verdicts if v.get("verdict") == "clean"),
        findings_open=0 if clean else int(last.get("findings") or 0),
        clean_head=str(last.get("head_sha") or "") if clean else "",
    )


def run_base(events: Events, task_id: str) -> str:
    """The commit the task's last run started from, as its run_guidance event records it. Empty when no run
    recorded one, or the event service cannot be read."""
    try:
        found = events.read(0, 500, task_id=task_id, event_type="run_guidance").get("events") or []
    except Exception as err:  # noqa: BLE001 - unread is the same as none
        log.warning("task %s: its runs' guidance could not be read: %s", task_id, err, extra={"problem": "outside"})
        return ""
    return str((found[-1].get("payload") or {}).get("base") or "") if found else ""


def last_tier(events: Events, task_id: str) -> str:
    """The tier the task's last route picked, from its task_routed events; empty when it was never routed."""
    found = events.read(0, 500, task_id=task_id, event_type="task_routed").get("events") or []
    return str((found[-1].get("payload") or {}).get("tier") or "") if found else ""


def _start_over_left(task: dict, events: Events | None = None) -> bool:
    """Whether the supervisor may still start the task over: the task policy's tries, less those in the ledger,
    and room under the task's spend limit for a run that costs what its last one did. A start over keeps what
    the task spent, so one with no room would only be held for budget at its first run."""
    if ledger.tries(task["id"], "start_over") >= remedy_tries(routing.task_policy(), "start_over"):
        return False
    if ledger.gave_way(task["id"], "start_over"):
        return False
    if events is None or task.get("max_usd") is None:
        return True
    spent, last = spent_and_last(events, task["id"])
    return Decimal(str(task["max_usd"])) - spent >= last


# How often the merge is asked for at one commit when each refusal was only a check still running.
MERGE_ASKS_PER_HEAD = 5


def _merge_refused_at(task: dict, head: str) -> bool:
    """Whether the supervisor already asked for the task's merge at this commit and was refused. A refusal for
    a required check that was still running does not count, up to MERGE_ASKS_PER_HEAD asks: the code host said
    the pull request could merge a moment before its check had finished."""
    if not head or failures.waits_for_base(task):
        # The code host was not asked: the merge waited for the base.
        return False
    asked = [
        row
        for row in ledger.read(task_id=task["id"], limit=50)
        if row["remedy"] == "merge" and row["situation"] == "merge_due" and head[:12] in (row["because"] or "")
    ]
    if not asked:
        return False
    # A refusal for a required check that has not run is GitHub's to clear, not a person's (_checks_never_ran).
    return not failures.of(task).merge_waits_on_checks


def _checks_never_ran(task: dict, head: str) -> bool:
    """Whether the task's merge was asked for MERGE_ASKS_PER_HEAD times at this commit and each time refused
    only because a required check had not run: its checks never started."""
    if not head or not failures.of(task).merge_waits_on_checks:
        return False
    asked = 0
    # Newest first: only the asks since the checks were last restarted at this commit count.
    for row in ledger.read(task_id=task["id"], limit=50):
        if checks_again.restarted_at(row, head):
            break
        if row["remedy"] == "merge" and row["situation"] == "merge_due" and head[:12] in (row["because"] or ""):
            asked += 1
    return asked >= MERGE_ASKS_PER_HEAD


def _ran_with(task_id: str, head: str, commits: str) -> bool:
    """Whether the task's checks already ran with the default branch's workflow files of these commits
    (checks_again.workflow_key): the Task Manager sent it back for them (rules check_limit_raised), or the wait for its
    checks restarted them at this head with them (checks_again.restarted_for). Then a send-back runs nothing new."""
    for row in ledger.read(task_id=task_id, limit=50):
        if row["situation"] == "check_limit_raised" and row.get("finding") == commits and row["outcome"] != "failed":
            return True
        if checks_again.restarted_at(row, head) and checks_again.restarted_for(row.get("finding")) == commits:
            return True
    return False


def _restarted_at(task: dict, head: str) -> bool:
    """Whether the checks of the task's pull request were already restarted at this head commit, by the supervisor,
    the run's wait for its checks or a person (checks_again.restarted_at), or the supervisor may not restart them at
    all (the task policy's `remedies.restart_checks` is 0)."""
    if remedy_tries(routing.task_policy(), "restart_checks") <= 0:
        return True
    if not head:
        return False
    return any(checks_again.restarted_at(row, head) for row in ledger.read(task_id=task["id"], limit=50))


def _retry_at(task: dict, wait: timedelta) -> str:
    """When the wait before the next try of a stopped task ends, as an ISO time; empty with no time kept."""
    changed = task.get("status_changed_at")
    return (datetime.fromisoformat(str(changed)) + wait).isoformat() if changed else ""


def _since_status(task: dict, now: datetime) -> timedelta:
    """How long the task has been in its status. One with no time kept for it has been there longer than
    anything waits: it changed before the time was kept."""
    changed = task.get("status_changed_at")
    if not changed:
        return timedelta.max
    return now - datetime.fromisoformat(str(changed))


# How long after a raise the Task Manager sends no end to the same hold.
RAISE_SETTLES_MINUTES = 5

# What a run that ended without reporting its turns counts as: it died or timed out, and those are the runs
# that used the most.
UNREPORTED_TURNS = 80


def turns_so_far(events: Events, task_id: str) -> int:
    """The turns the task's runs have used since a person last sent it back or started it over: each run's
    reported turns (run_finished), and UNREPORTED_TURNS for a run that finished with none reported."""
    kinds = "attempt_finished,run_finished,task_retried,task_restarted"
    page = events.read(0, 5000, task_id=task_id, event_type=kinds)
    reported: dict[Any, int] = {}
    attempts: list[tuple[Any, bool]] = []
    for event in page.get("events") or []:
        kind = event["event_type"]
        if kind in ("task_retried", "task_restarted"):
            reported, attempts = {}, []
        elif kind == "run_finished":
            reported[event.get("run_id")] = int((event.get("payload") or {}).get("turns") or 0)
        else:
            # A run that spent nothing never reached a model: a candidate that failed in an outage used no turns.
            spent = Decimal(str((event.get("payload") or {}).get("spent_usd") or 0)) > 0
            attempts.append((event.get("run_id"), spent))
    return sum(reported[run] if run in reported else (UNREPORTED_TURNS if spent else 0) for run, spent in attempts)


def _size(task: dict) -> str | None:
    """The size the planner gave the task's issue; None for a task with no issue or an issue never sized."""
    ref = task.get("external_ref")
    if not ref:
        return None
    with db.session(autocommit=True) as conn:
        row = conn.execute(
            "SELECT size FROM planner.issue_link WHERE ref = %s AND goal_id IS NOT DISTINCT FROM %s",
            (ref, task.get("goal_id")),
        ).fetchone()
    return str(row[0]) if row and row[0] else None


def over_turns(events: Events, task: dict) -> bool:
    """Whether the task has used more turns than the task policy lets a task of its size use. Past it the Task
    Manager sends the task back no more by itself: no stronger retry, further fix rounds or start over. A
    merge, a check restart, a retry after an outage and the one counted raise are none of those."""
    most = max_turns_for(routing.task_policy(), _size(task))
    return most is not None and turns_so_far(events, task["id"]) > most


def _merged_it(events: Events, task: dict) -> bool:
    """Whether Muxxy merged the task's pull request itself: its run records pull_request_merged as it merges. The
    goal sweep and the Task Manager record the same event for a merge they found, which is not Muxxy's own. Only
    a merge of the pull request the task holds now counts: a reopened task's earlier one may have been Muxxy's."""
    found = events.read(0, 50, task_id=task["id"], event_type="pull_request_merged").get("events") or []
    return any(event.get("source") == "run" for event in pulls.of_pull_request(found, task["pr_url"]))


def spent_and_last(events: Events, task_id: str) -> tuple[Decimal, Decimal]:
    """What the task's runs have spent since a person last sent it back to the queue or started it over, and
    what the last of those runs cost, from the runs' attempt_finished events."""
    page = events.read(0, 5000, task_id=task_id, event_type="attempt_finished,task_retried,task_restarted")
    spent = last = Decimal(0)
    for event in page.get("events") or []:
        if event["event_type"] in ("task_retried", "task_restarted"):
            spent = last = Decimal(0)
        else:
            last = Decimal(str((event.get("payload") or {}).get("spent_usd") or 0))
            spent += last
    return spent, last


def spent_so_far(events: Events, task_id: str) -> Decimal:
    """What the task's runs have spent since a person last sent it back to the queue or started it over. A
    recovered task's next workflow counts it against the task's spend limit, so a recovery never gives a task
    its limit to spend again. The Task Manager's own start over is a drive, so it keeps the count."""
    return spent_and_last(events, task_id)[0]


def _standings() -> dict[str, standing.Standing]:
    with db.session(autocommit=True) as conn:
        return standing.read(conn)


def _save(task_id: str, decision: Decision) -> bool:
    with db.session(autocommit=True) as conn:
        return standing.save(conn, task_id, decision)


def _acted(task_id: str, error: str) -> None:
    with db.session(autocommit=True) as conn:
        standing.acted(conn, task_id, error)


def _forget(keep: list[str]) -> None:
    with db.session(autocommit=True) as conn:
        standing.forget(conn, keep)


def _admitted() -> set[str]:
    """The tasks the scheduler holds a place for: it started a workflow for each."""
    with db.session(autocommit=True) as conn:
        return {row[0] for row in conn.execute("SELECT DISTINCT task_id FROM scheduler.repo_area_lock").fetchall()}


def _goal(goal_id: str) -> dict | None:
    with db.session(autocommit=True) as conn:
        try:
            return goal_store.get(conn, goal_id)
        except goal_store.NotFound:
            return None
