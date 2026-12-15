"""The planner service and its part of the REST API: goals.

    GET, POST  /v1/goals                      list goals, or create one
    GET, PATCH /v1/goals/{id}                 a goal with its issues, or change any field an operator set on it
    GET        /v1/goals/{id}/issues          each issue with its task status, pull request, PR state and checks
    POST       /v1/goals/{id}/pause, /resume, /cancel   resume also starts a goal saved without starting
                                              cancel also ends the goal's tasks that have not started
    POST       /v1/goals/{id}/resume-budget   raise the budget of a goal over it or stopped by it (budget_api.py)
    POST       /v1/goals/{id}/complete, /reopen  set a goal met by hand, or make a met or canceled goal active again
    POST       /v1/goals/{id}/sweep           take in the goal's labeled issues now
    POST       /v1/goals/{id}/issues/run-anyway, /split   answer an issue the sweep held (sizing_api.py)
    GET        /v1/goals/{id}/change          what saving a change to the goal would do, from the page's values (goal_edits.py)
    POST       /v1/goals/{id}/change          save a whole change and plan the goal once (goal_save.py)
    GET        /v1/goals/{id}/spec            the specification the goal was created with (specs.py)
    GET, POST  /v1/goals/{id}/unstick         take each stuck task's recommended step, or say what it would do (unstick_api.py)
    POST       /v1/goals/{id}/issues/fix-draft, /fix-accept  draft and write what an issue lacks (fix_issue.py)
    GET, PUT   /v1/config/{kind}              configuration, with versions and rollback (meta_harness.config.api)
    GET, POST  /v1/admin/users                the console's users: invite, set a role, deprovision (users.py)
    GET, POST, PUT  /v1/sysadmin/health       the Health page: each problem, its dismissal and kind (health_api.py)
    GET        /v1/costs                      costs over time, by source, goal, model and more (costs/api.py)
    GET, PUT   /v1/me/settings                the signed-in user's own settings
    GET        /v1/activity                   every pull request opened lately, by repo, for the Repos page's Activity
    GET        /v1/overview/report            the planner's report on all running goals (overview.py)
    GET        /v1/overview/spend-today       what every task spent today (UTC), and the five that cost the most
    POST       /v1/overview/ask               answer the operator's question about the work from the same record
    GET        /health

Operators call it with an operator key (MH_OPERATOR_KEYS); control-plane
services with a service key (MH_SERVICE_KEYS). The planner sweeps every
active goal, and every goal stopped by its budget, every MH_PLANNER_SWEEP_SECONDS, and a goal at once when it first
starts (on creation, or on its first resume when it was saved with start false)
or is reopened. A sweep moves a goal to met once its issues are closed and its
tasks are done, and reports the merge or close of a `ready` or
`review_unresolved` task's pull request to the task service. A goal no sweep
covers, met, canceled, paused or stalled, is followed up hourly instead: its
issues' labels refreshed and its canceled tasks' pull requests watched for
their end (sweep.follow_up_goal), and so are the canceled tasks of no goal
(sweep.follow_up_goalless).
"""

from meta_harness import errors
import asyncio
import dataclasses
import functools
import logging
import json
from contextlib import asynccontextmanager
from collections.abc import Callable
from dataclasses import asdict
from datetime import UTC, datetime
from decimal import Decimal
from typing import Any, Literal, cast

from fastapi import Depends, FastAPI, Query, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field, ValidationError

from meta_harness import inbound
from meta_harness import clients, kept, passes
from meta_harness import said
from meta_harness import fallback, outbound
from meta_harness import charter, prompts
from meta_harness import said as plain_words
from meta_harness.outbound import rules as writing_rules
from meta_harness import acting, auth, db, github_user, outside, overrides, owners, retrying, user_keys
from meta_harness.costs import api as costs_api
from meta_harness.config import api as config_api
from meta_harness.config import programs as config_programs
from meta_harness.config import kinds
from meta_harness.config import store as config_store
from meta_harness.config.kinds import ConfigError, sandbox_ceiling
from meta_harness import github_app
from meta_harness.github_app import GitHubApps
from meta_harness import code_hosts
from meta_harness.run_service import base_failures
from meta_harness.run_service.provenance import COMMENT, Provenance, payload
from meta_harness import environment
from meta_harness.planner import (
    label_watch,
    later_work,
    branch_checks,
    person_steps,
    aside,
    goals,
    outside_api,
    restart_checks_api,
    acts_as_api,
    actions,
    activity,
    aside_api,
    assignees,
    auto_split,
    split_rule,
    close_removed,
    goal_changes,
    goal_changes_apply,
    goal_edits,
    goal_save,
    goal_cleanup,
    base_fix,
    check_limits,
    follow_ups,
    budget_api,
    github_api,
    health_api,
    cancel_issues,
    cost_facts,
    drafting,
    epics,
    fix_issue,
    goal_costs,
    intake,
    issue_repo,
    goal_moves,
    board,
    merge_checks,
    naming,
    narratives,
    plan_pass,
    plan_review,
    reach,
    repo_pick,
    lessons,
    lessons_api,
    security_alerts,
    repo_health,
    needs,
    next_steps,
    follow_on,
    overview,
    plan_api,
    planning,
    plans,
    progress,
    ready,
    ready_api,
    repos,
    running_time,
    settings,
    sizing,
    suggestions,
    updates,
    similar_goals,
    sizing_api,
    spec_draft,
    spec_files,
    specs,
    start_after,
    store,
    themes,
    unstick_api,
    sysadmin,
    watch,
    invite_email,
    issue_finder,
    public_pages,
    speech_api,
    talk,
    talk_api,
    talk_tools,
    user_keys_api,
    yolo,
    planning_spend,
    users,
    splits,
    shipped,
    filings,
)
from meta_harness.planner import refs as ref_rule
from meta_harness.planner.watch import WatchIn
from meta_harness.planner.sweep import (
    FOLLOW_UP_SECONDS,
    Events,
    SweepResult,
    cancel_goal_tasks,
    follow_up_goal,
    follow_up_goalless,
    followed_up_goals,
    refresh_states,
    sweep_goal,
    swept_goals,
    goal_tracker,
    still_as_read,
    find_repo,
)
from meta_harness.planner.tracker import Tracker, TrackerError, outside_author, parse_ref
from meta_harness.trackers import jira as jira_tracker
from meta_harness.trackers import registry as tracker_registry
from meta_harness.trackers.base import ASSIGNEE, Source
from meta_harness.supervisor import explain, failures, ledger, pulls
from meta_harness.supervisor.goals import goal_standing
from meta_harness.supervisor.loop import Supervisor, TemporalWorkflows, Workflows
from meta_harness.supervisor.rules import OPEN_STATUSES
from meta_harness.health import checks as health_checks
from meta_harness.health import filing as health_filing
from meta_harness.health import goals as health_goals
from meta_harness.health import rules as health_rules
from meta_harness.health import summary as health_summary
from meta_harness import shown, work
from meta_harness.health import store as health_store
from meta_harness.health import settings as health_settings
from meta_harness.tasks.client import TaskApiError, TaskClient
from meta_harness import spend

log = logging.getLogger("meta_harness.planner")

# The goals a timed sweep covers, whose record of their issues' states it keeps current.
SWEPT_STATUSES = ("active", "budget_exhausted")
# The name a goal's sweep, follow-up and plan's turn keep what they could not do under (swept).
SWEEP = "sweep"
# How long a read of the tracker for a goal no sweep covers stands, before its page reads it again.
STATE_CHECK_SECONDS = 60.0


class SpecIn(BaseModel):
    """A goal's specification, one of two ways: a document's text, with its name, or an issue of the goal's
    tracker by ref (a Jira epic), whose description is the specification."""

    # What the document is called: its file name, or a title. Left out for an issue: its key and title.
    name: str | None = Field(default=None, min_length=1, max_length=200)
    # Its text, as Markdown or plain text.
    text: str | None = Field(default=None, min_length=1, max_length=specs.MAX_CHARS)
    # The issue that holds it, as jira:PROJ-12. The plan's tasks are created under that issue.
    ref: str | None = Field(default=None, min_length=1, max_length=200)


class GoalIn(BaseModel):
    # The goal's short name, for lists. Left out: the planner's model writes one from the statement.
    title: str | None = Field(default=None, min_length=1, max_length=80)
    statement: str = Field(min_length=1, max_length=4000)
    # Empty only for a console user's goal planned from its text: Muxxy picks the repos as it saves it (create).
    repos: list[str] = Field(default_factory=list)
    # The label that queues an issue for the goal. None: the goal takes only the refs given.
    label: str | None = Field(default=None, min_length=1, max_length=100)
    # Issues the goal holds from the start, by ref (github:owner/repo#n), besides its label's.
    refs: list[str] = Field(default_factory=list, max_length=500)
    modality: str = "fix"
    auto_merge: bool = False
    # How much is done without asking: ask, standard or full (store.AUTONOMY). Left out: full when auto_merge
    # is on, else standard.
    autonomy: Literal["ask", "standard", "full", "yolo"] | None = None
    # Whether a second model reviews the goal's plans before the operator approves them (plan_review.py). Left
    # out: the creator's saved choice from New goal, else off.
    adversarial_review: bool | None = None
    max_usd: Decimal | None = Field(default=None, gt=0)
    # What the budget does when it is reached, and how far past it a block goal may go, in percent (budget.py).
    budget_mode: Literal["block", "warn"] = "block"
    budget_overage_percent: int = Field(default=10, ge=0, le=1000)
    # The most of its tasks that run at once, no more than the system's. None: the system's.
    max_parallel: int | None = Field(default=None, ge=1)
    priority: int = 0
    # True: an issue missing acceptance checks, paths or a testable outcome is held, not run (sizing.py).
    strict_issues: bool = False
    # Whether the files its runs create take a provenance header. None: config/provenance.json decides.
    provenance: bool | None = None
    # The issue tracker the goal uses, one for all its issues. Left out: the default tracker.
    tracker: str | None = Field(default=None, min_length=1, max_length=40)
    # What the tracker asks of a goal besides its repos (GET /v1/trackers, goal_settings): for Jira, its project.
    tracker_settings: dict[str, str] = Field(default_factory=dict)
    # False: save the goal paused and never started; resume starts it.
    start: bool = True
    # Goals this goal waits for, by id. Sent with start, the goal is saved paused and starts by itself once every
    # one is met or canceled (start_after.py). Sent with start false, it is refused: Save holds no wait.
    start_after: list[str] = Field(default_factory=list, max_length=20)
    # A specification to plan the goal from, for work that has no issues yet (specs.py): its planning task
    # breaks it down into tasks, which are created under one epic unless create_epic is off.
    spec: SpecIn | None = None
    # Whether approving its plan makes an epic, with the plan's tasks under it (epics.py). Left out: only for a
    # goal with a specification. A goal that names a parent makes none.
    create_epic: bool | None = None
    # True: plan and decompose the work only. Approving the plan creates its issues, and the goal then stops,
    # paused, with nothing built, until Build this plan resumes it. Only for a goal that is planned.
    plan_only: bool | None = None
    # The goal this one continues, by id (follow_on.py): its page links back, and its planning reads that goal's
    # record. Set by Add follow-on goal on a goal's Next steps.
    follows: str | None = Field(default=None, min_length=1, max_length=100)
    # Watch the label: each open issue with it joins the goal as it appears, until the watch stops (watch.py).
    # Such a goal may name no repo; its title and statement come from its label, and other words are refused.
    watch: WatchIn | None = None


class CancelIn(BaseModel):
    # True: also close, as not planned, the open issues the goal's plans created in its tracker.
    close_issues: bool = False


class LineCommentIn(BaseModel):
    path: str = Field(min_length=1)
    line: int = Field(ge=1)
    start_line: int | None = Field(default=None, ge=1)
    body: str = Field(min_length=1, max_length=8000)


class RefsIn(BaseModel):
    refs: list[str] = Field(min_length=1, max_length=500)


class TitleIn(BaseModel):
    statement: str = Field(min_length=1, max_length=4000)


class DraftIn(BaseModel):
    # The label to draft from, or several in `labels`: the draft reads the open issues of every one.
    label: str | None = Field(default=None, min_length=1)
    labels: list[str] = Field(default_factory=list, max_length=20)
    # The repos to read the label's issues from. Empty: every registered repo.
    repos: list[str] = Field(default_factory=list)
    # The issues to draft from, as refs. Empty: every open issue with the label.
    refs: list[str] = Field(default_factory=list)
    # Which tracker's issues, and what that tracker asks of a goal. Left out: the default tracker's.
    tracker: str | None = Field(default=None, min_length=1, max_length=40)
    tracker_settings: dict[str, str] = Field(default_factory=dict)


class GoalPatch(BaseModel):
    title: str | None = Field(default=None, min_length=1, max_length=80)
    # The goal's description. Its tasks already made keep the issues they came from; the next planning reads it.
    statement: str | None = Field(default=None, min_length=1, max_length=4000)
    # The label and repos the sweep lists issues by. Tasks the goal already made keep their issues; the next
    # sweep takes in issues by the new ones; an issue with no task yet in a repo dropped from repos is let go.
    # A label sent as null: the goal takes only the issues an operator picked for it by ref.
    label: str | None = Field(default=None, min_length=1, max_length=100)
    repos: list[str] | None = Field(default=None, min_length=1)
    auto_merge: bool | None = None
    # How much is done without asking: ask, standard or full (store.AUTONOMY). full turns auto_merge on.
    autonomy: Literal["ask", "standard", "full", "yolo"] | None = None
    priority: int | None = None
    # Sent as null: the goal has no budget. Nothing stops it for what it spends in all; each task keeps its limit.
    max_usd: Decimal | None = Field(default=None, gt=0)
    budget_mode: Literal["block", "warn"] | None = None
    budget_overage_percent: int | None = Field(default=None, ge=0, le=1000)
    # Sent as null: the goal goes back to the system's limit.
    max_parallel: int | None = Field(default=None, ge=1)
    # An issue it has not made a task yet is held, or let go, at the next sweep.
    strict_issues: bool | None = None
    # Whether the files its runs create from now on take a provenance header. Sent as null:
    # config/provenance.json decides again.
    provenance: bool | None = None
    # Whether a second model reviews the goal's plans (plan_review.py). Sent as null: left as it is.
    adversarial_review: bool | None = None


def system_max_parallel() -> int | None:
    """The task policy's max_parallel, the most tasks that run at once; None when the policy cannot be read,
    so a goal's own limit is not checked against it."""
    try:
        return config_store.max_parallel()
    except Exception:  # noqa: BLE001 - the scheduler refuses a bad policy at its own startup
        return None


def parallel_reason(max_parallel: int | None) -> str | None:
    """Why a goal cannot take this parallel limit: one above the system's."""
    system = system_max_parallel()
    if max_parallel is not None and system is not None and max_parallel > system:
        return f"`max_parallel` {max_parallel} is more than the system's {system}; a goal may only lower it"
    return None


def add_shipped_configuration(pool, events: Events) -> None:
    """At startup: what the shipped files add to the configuration reaches the active versions."""
    with pool.connection() as conn:
        for saved in [
            *config_store.sync_locked(conn),
            *config_store.add_shipped(conn),
            *config_store.raise_shipped_size_limits(conn),
            *config_store.add_shipped_to_profiles(conn),
            *config_store.replace_engines(conn),
            *config_store.rename_skills(conn),
        ]:
            print(f"[planner] configuration {saved['kind']} v{saved['version']}: {saved['note']}", flush=True)
            events.emit(
                "config_changed",
                {
                    "kind": saved["kind"],
                    "version": saved["version"],
                    "origin": saved["origin"],
                    "note": saved["note"],
                    "rolled_back_from": None,
                },
                actor=config_store.SHIPPED_BY,
            )


def supervisor_seconds() -> float:
    """How often the supervisor looks at every open task, from MH_SUPERVISOR_SECONDS: 60 when it is not set,
    0 to turn the supervisor off. A bad value falls back to 60, and says so (fallback.py)."""
    return fallback.seconds("MH_SUPERVISOR_SECONDS", 60.0)


def supervisor_late(last_pass: dict | None, every_seconds: float, now: datetime | None = None) -> bool:
    """Whether the supervisor is not keeping up: it is on, and it has not finished a pass, or its last one ended
    longer ago than five of its periods (five minutes at least). The Overview says so, since the list of what
    needs a person is the supervisor's and may then be missing something."""
    if not every_seconds:
        return False
    at = (last_pass or {}).get("at")
    try:
        finished = datetime.fromisoformat(str(at)) if at else None
    except ValueError:
        finished = None
    if finished is None:
        return True
    return ((now or datetime.now(UTC)) - finished).total_seconds() > max(300.0, every_seconds * 5)


def _changed_settings(before: Any, after: Any, at: str = "") -> dict[str, dict[str, Any]]:
    """Each setting that differs, by its dotted path, with its old and new value. A user's settings hold no
    secret, so the values are recorded as they are."""
    if isinstance(before, dict) and isinstance(after, dict):
        found: dict[str, dict[str, Any]] = {}
        for key in sorted(set(before) | set(after)):
            found |= _changed_settings(before.get(key), after.get(key), f"{at}.{key}" if at else key)
        return found
    return {} if before == after else {at: {"from": before, "to": after}}


def _stopped_said(check: dict[str, Any]) -> str:
    """How a check as check_details gives it stopped, as a sentence beside its name (said.stopped_line_of). "" for one
    still running and for one that passed or failed. A completed check whose ending the code host did not name did not
    finish, as failures.of_check reads it. A merge commit's run that a newer one stands in for (`replaced`) carries the
    same fields, with no status of its own: it completed."""
    if check.get("status", "completed") != "completed" or check.get("ended") in (code_hosts.PASSED, code_hosts.FAILED):
        return ""
    return said.stopped_line_of(check)


def _deploy_state(run: code_hosts.CheckRun) -> str:
    """How a repo's deploy job stands on its default branch, as the Repos page says it: running until it completes,
    then passed when it ran and succeeded. Failed when one of its own steps failed, or when it ended neutral and so
    deployed nothing, as before a stop was told apart. Any other ending is a stop before it finished, which is no
    failure of the change it deploys: a stop the code host named, or an ending it did not name (failures.of_check reads
    that as a stop too)."""
    if run.status != "completed":
        return "running"
    if run.succeeded:
        return "passed"
    if run.ended in (code_hosts.PASSED, code_hosts.FAILED):
        return "failed"
    return "stopped"


def create_app(
    events: Events,
    tracker: Tracker,
    tasks: TaskClient,
    database_url: str | None = None,
    operator_keys: dict[str, str] | None = None,
    service_keys: dict[str, str] | None = None,
    sweep_seconds: float | None = None,
    drafter=None,
    host: code_hosts.CodeHost | None = None,
    titler=None,
    workflows: Workflows | None = None,
    apps: GitHubApps | None = None,
    sizer: sizing.Sizer | None = None,
    update_writer: updates.Writer | None = None,
    fix_assessor: suggestions.Assessor | None = None,
    namer: naming.Namer | None = None,
    overview_writer: overview.Writer | None = None,
    overview_asker: overview.Asker | None = None,
    # A test's stand-in for GitHub, for an operator's own connection (github_api.py).
    github_transport: Any = None,
    gateway_transport: Any = None,
    provider_transport: Any = None,
    # What writes a narrative from its prompt: a test's stand-in for the model call.
    narrative_writer: Any = None,
    # What writes a goal's next steps from its prompt: a test's stand-in for the model call.
    next_steps_writer: Any = None,
    spec_drafter: Any = None,
) -> FastAPI:
    operators = operator_keys if operator_keys is not None else auth.keys_from_env("MH_OPERATOR_KEYS")
    services = service_keys if service_keys is not None else auth.keys_from_env("MH_SERVICE_KEYS")
    if not operators and not services:
        raise RuntimeError("set MH_OPERATOR_KEYS or MH_SERVICE_KEYS: the planner refuses to run without keys")
    interval = sweep_seconds if sweep_seconds is not None else fallback.seconds("MH_PLANNER_SWEEP_SECONDS", 60.0)

    # One sweep per goal at a time: the timed sweep, a new goal's first sweep and a requested one never overlap.
    locks: dict[str, asyncio.Lock] = {}
    # Each issue is sized before it becomes a task: one model call, the first time a sweep sees it.
    size = sizer or sizing.size_issue

    async def sweep_one(goal: dict) -> SweepResult:
        async with locks.setdefault(goal["id"], asyncio.Lock()):
            result = await sweep_goal(goal, tracker, tasks, events, host, size)
            # A merged pull request's follow-up findings become issues, one for each theme, for a later goal to take
            # in.
            try:
                result.follow_ups = await follow_ups.file(goal, tracker, events, result.errors)
            except Exception as err:  # noqa: BLE001 - logged; the next sweep looks again
                # follow_ups handles a tracker's and the event service's failures itself: what reaches here is unexpected.
                log.error(
                    "goal %s: its follow-ups could not be filed: %s: %s",
                    goal["id"],
                    type(err).__name__,
                    err,
                    extra={"problem": "defect"},
                )
            # A base branch one of the goal's tasks found failing gets its one fix task, or is asked about.
            try:
                await base_fix.look(goal, tracker, events, result.errors, tasks)
            except Exception as err:  # noqa: BLE001 - logged; the next sweep looks again
                # base_fix handles the code host's and a tracker's failures itself: what reaches here is unexpected.
                log.error(
                    "goal %s: its failing base could not be looked at: %s: %s",
                    goal["id"],
                    type(err).__name__,
                    err,
                    extra={"problem": "defect"},
                )
            # An issue the sweep held for its size is split by the planner itself, within its tries; the next
            # sweep takes the parts in.
            try:
                result.split = await auto_split.run(goal, tracker, events, tasks)
            except Exception as err:  # noqa: BLE001 - logged; the held issue keeps its Split and Run anyway
                # auto_split handles the task service's and a tracker's failures itself: what reaches here is unexpected.
                log.error(
                    "goal %s: the planner could not split its held issues: %s: %s",
                    goal["id"],
                    type(err).__name__,
                    err,
                    extra={"problem": "defect"},
                )
            # No plan, no start: an issue that joined after the plan was approved waits for a plan. A watching
            # goal plans it by an intake, at every level, and stays active (intake.py). Any other goal that asks
            # nobody plans again now, as the planner presses Plan again for a yolo goal (yolo.py); any other
            # asks its owner.
            if result.unplanned and intake.takes_in(goal):
                fresh, latest = await asyncio.to_thread(with_latest, goal["id"])
                if intake.due(fresh, latest):
                    try:
                        await intake.start(fresh, tasks, events, issues_to_plan)
                    except (planning.PlanError, TrackerError) as err:
                        result.errors.append(f"the goal's new issues could not be planned: {err}")
            elif result.unplanned and aside.asks_nobody(goal) and goal["status"] == "active":
                try:
                    await app.state.press_plan(goal["id"], "replan", plan_review.PLANNER)
                except (errors.NotNow, planning.PlanError, TrackerError, TaskApiError) as err:
                    result.errors.append(f"the goal could not be planned again for its new issues: {err}")
            # The goal's tasks have ended and its plan names later work: the planner plans that now, at every
            # autonomy level, in place of ending the goal (later_work.py).
            if result.later_due:
                try:
                    await later_work.start(
                        await asyncio.to_thread(load, goal["id"]),
                        plan_again=plan_again,
                        tasks=tasks,
                        events=events,
                        issues_of=issues_to_plan,
                    )
                except (errors.NotNow, planning.PlanError, TrackerError, TaskApiError, store.GoalError) as err:
                    result.errors.append(f"the goal's later work could not be planned: {err}")
            return result

    name = titler or drafting.title_goal
    # The GitHub Apps, to list the repos they are installed on: the tracker's, else the environment's.
    github = tracker.adapter("github") if hasattr(tracker, "adapter") else tracker
    apps = apps or getattr(github, "apps", None) or github_app.access()

    async def title_one(goal: dict) -> None:
        """Give a goal with no title one its model writes. A failure leaves it untitled, and the console shows
        the start of its statement instead."""
        try:
            with spend.recorded_on("goal_titled"):
                titled = await name(goal["statement"])
        except Exception as err:  # noqa: BLE001 - a title is a convenience: log it and go on
            log.warning("could not title goal %s: %s", goal["id"], err, extra={"problem": "outside"})
            return

        def save() -> bool:
            with app.state.pool.connection() as conn:
                return store.set_title(conn, goal["id"], titled.title)

        if not await asyncio.to_thread(save):
            return
        events.emit(
            "goal_titled",
            {"goal_id": goal["id"], "title": titled.title, "model": titled.model, "usd_cost": titled.usd_cost},
            actor="planner",
            tags={"goal_id": goal["id"]},
        )

    async def title_untitled() -> None:
        """At startup: title each goal that has none yet, one at a time, on its owner's keys."""

        def untitled() -> list[dict]:
            with app.state.pool.connection() as conn:
                return store.untitled(conn)

        for goal in await asyncio.to_thread(untitled):
            with work.current().paid_by(owners.owner_of(goal)).about(work.goal_repo(goal)).run():
                await title_one(goal)

    async def issues_to_plan(goal: dict) -> list:
        """The issues a goal's planning task plans over (issues_found), without those that wait for a status.

        Raises:
            TrackerError: The goal's tracker could not be read.
        """
        return (await issues_found(goal))[0]

    async def issues_found(goal: dict) -> tuple[list, list]:
        """The issues a goal already has, for its planning task to plan over: its label's open issues, those
        assigned to the meta-harness when it asked for them, and those picked for it by ref. Each once, and none
        that another open goal holds. Empty for a goal that plans its issues from its description. And beside
        them, the ones left out of planning for their status (ready.py).

        Raises:
            TrackerError: The goal's tracker could not be read.
        """
        source = goal_tracker(tracker, goal)
        found: dict[str, Any] = {}
        # A watching goal plans only its intake's issues, read one by one (intake.py): its label's issues reach
        # it through the label watch, and one that joined after the intake started waits for the next.
        taken = await asyncio.to_thread(intake_refs, goal) if intake.takes_in(goal) else None
        for repo in goal["repos"] if taken is None else []:
            listed = await source.list_open(repo, goal["label"]) if goal["label"] else []
            for issue in await epics.without([*listed, *await source.list_assigned(repo)]):
                found.setdefault(issue.ref, issue)

        def held() -> tuple[list[dict], dict[str, str], set[str]]:
            with app.state.pool.connection() as conn:
                return (
                    store.links(conn, goal["id"]),
                    store.holders(conn, list(found)),
                    store.dropped_refs(conn, goal["id"]),
                )

        links, holders, removed = await asyncio.to_thread(held)
        for link in links:
            if taken is not None and link["ref"] in taken:
                # In the repo the label watch gave it, which the intake's run works in.
                issue = await source.read(link["ref"])
                found[link["ref"]] = dataclasses.replace(issue, repo=link["repo"] or issue.repo)
            elif taken is None and link["ref"] not in found and link["state"] == "open":
                found[link["ref"]] = await source.read(link["ref"])
            # An issue Muxxy gave a repo is planned in it when its tracker names none, as the sweep runs it there.
            issue = found.get(link["ref"]) if taken is None else None
            if issue is not None and not issue.repo and (repo := issue_repo.given(link, goal["repos"])):
                found[link["ref"]] = dataclasses.replace(issue, repo=repo)
            elif issue is not None and not issue.repo:
                # A goal may have Muxxy find the repo of an issue that names none: the plan is then written with
                # it in place. A failed ask leaves the issue as it is, for the sweep to ask again.
                try:
                    if repo := await find_repo(goal, issue, link, events):
                        found[link["ref"]] = dataclasses.replace(issue, repo=repo)
                except planning.PlanError as err:
                    log.warning("could not find the repo of %s: %s", issue.ref, err, extra={"problem": "outside"})
        # One whose task is already under way is not the plan's to decide: a goal planned again plans the rest.
        # Nor is one removed from the goal, by an operator or by a plan before this one.
        # A goal from before every goal was planned has tasks no plan decided on: its first plan decides on all
        # its issues.
        tasked = {link["ref"] for link in links if link["task_id"]} if goal.get("plan_approved_at") else set()
        under_way = removed | tasked | {link["ref"] for link in links if link.get("split_into") is not None}
        # Nor one an earlier plan left for a person: its step stands until a person does it or removes the issue.
        under_way |= {link["ref"] for link in links if link.get("held_kind") == person_steps.HOLD}
        # Nor one a plan found in none of the goal's repos: a plan over the same repos would find the same.
        under_way |= {link["ref"] for link in links if issue_repo.elsewhere(link, goal["repos"])}
        # An outsider's issue an operator has read: picked by ref, or run anyway.
        approved = {link["ref"]: link for link in links if link.get("picked") or link.get("run_anyway")}
        # And it still says what it said then: one its author changed since waits to be read again.
        read = {ref for ref, link in approved.items() if ref in found and await still_as_read(found[ref], link)}
        mine = {link["ref"]: link for link in links}
        parts = {ref for link in links for ref in link.get("split_into") or []}
        open_issues = [
            i
            for i in found.values()
            if i.state == "open" and i.ref not in under_way and holders.get(i.ref, goal["id"]) == goal["id"]
        ]
        waiting = [i for i in open_issues if ready.waits(i, mine.get(i.ref), i.ref in parts)]
        left_out = {i.ref for i in waiting}
        planned = [
            # Anyone may open an issue, and the planning agent reads these as its instructions' material. So an
            # issue from someone with no write access reaches it by its title alone until an operator has read it,
            # as it reaches no task before then.
            i if i.ref in read or not outside_author(i) else dataclasses.replace(i, body=planning.withheld())
            for i in open_issues
            if i.ref not in left_out
        ]
        return planned, waiting

    def with_latest(goal_id: str) -> tuple[dict, dict | None]:
        """The goal and its newest plan, which tells a stranded intake from one with a plan of its own."""
        with app.state.pool.connection() as conn:
            return store.get(conn, goal_id), plans.latest(conn, goal_id)

    def intake_refs(goal: dict) -> list[str]:
        """The issues a watching goal's intake plans (intake.refs)."""
        with app.state.pool.connection() as conn:
            return intake.refs(conn, goal, intake.most())

    def plans_from_text(goal: dict) -> bool:
        """Whether the goal plans from text, with no open issue (specs.from_text)."""
        with app.state.pool.connection() as conn:
            return specs.from_text(conn, goal)

    async def must_be_complete(goal: dict) -> bool:
        """Whether the goal's project asks for a status, so each issue Muxxy creates there must be complete."""
        return bool(await ready.asked_for(goal_tracker(tracker, goal)))

    # Why each goal's first planning run last could not start, so the same failure is logged once.
    start_failures: dict[str, str] = {}

    async def plan_one(goal: dict, who: str) -> bool:
        """Start a planning goal's first planning run, over the issues the goal already has. It starts nothing
        for a goal that has a plan or a planning task (plan_pass.first_run_missing): a plan is made again only
        by Plan again, or by a bounded step of the planner's own. A failure is logged when it changes, and the
        planner tries again on its next pass. While issues wait for a status and the goal's owner has chosen
        nothing for them, it waits for that choice: they are asked once, before the run is paid for. A yolo goal
        asks nobody, and plans the rest. A goal that plans over issues that exist, and has none open yet, is
        not planned: a planning run would spend on nothing. It goes back to not started, and False comes back.
        A watching goal with none stays as it is, since the label watch brings its issues (watch.py)."""
        if not await asyncio.to_thread(plan_pass.first_run_missing, await asyncio.to_thread(load, goal["id"])):
            return True
        try:
            if not goal.get("repos"):
                # Muxxy found no repo for it already: its owner is asked to choose (actions.no_repo_found). A
                # sysadmin goal's repo is the one Muxxy runs from, which no pick may change.
                if goal.get("repo_reasons") is not None or owners.for_sysadmin(goal):
                    return True
                # A goal with no repos cannot be planned: a model picks them from the owner's writable repos.
                with work.Work.for_goal(goal).run():
                    picked = await repo_pick.pick(goal)
                try:
                    goal, _ = await asyncio.to_thread(
                        change_with, goal["id"], who, repos=list(picked), repo_reasons=picked
                    )
                except store.GoalError as err:
                    # The goal as it stands cannot take these repos. Its owner chooses them and is told why when
                    # that choice is refused too. The model is not asked again.
                    log.info(
                        "goal %s: Muxxy could not save the repos it picked: %s. It asks the goal's owner to choose them",
                        goal["id"],
                        err,
                    )
                    await asyncio.to_thread(change_with, goal["id"], who, repo_reasons={})
                    return True
                if not picked:
                    return True
            issues, waiting = await issues_found(goal)
            undecided = await asyncio.to_thread(ready.record, goal, waiting)
            if undecided and goal.get("autonomy") != yolo.YOLO:
                return True
            from_text = await asyncio.to_thread(plans_from_text, goal)
            if not issues and not from_text and goal.get("watch"):
                # A watching goal waits for its issues as it is: no planning run starts until one comes.
                return True
            if not issues and not from_text and not goal.get("plan_approved_at"):
                await asyncio.to_thread(move_with, goal["id"], who, "paused", {"planning"})
                log.info("goal %s: no open issue to plan over yet, so no planning task started", goal["id"])
                return False
            # The goal's first run, which the person who made or started the goal asked for.
            await planning.start(goal, tasks, events, who, issues=issues, unasked=False)
            start_failures.pop(goal["id"], None)
        except (planning.PlanError, TrackerError) as err:
            if start_failures.get(goal["id"]) != str(err):
                log.error(
                    "goal %s: its planning task could not start: %s. The planner tries again on its next pass",
                    goal["id"],
                    err,
                    extra={"problem": "outside"},
                )
                start_failures[goal["id"]] = str(err)
        return True

    async def suggest(goal: dict) -> None:
        """A planning goal's suggested fix: started for its latest plan when that has gaps a change to the plan
        would settle, and collected once its planning task ends. A failure is logged and leaves the plan as it
        is: the operator can still approve it or ask for a new one."""
        try:
            await suggestions.collect(goal, tasks, events)

            def latest() -> dict | None:
                with db.session(autocommit=True) as conn:
                    return plans.latest(conn, goal["id"])

            plan = await asyncio.to_thread(latest)
            # A goal whose plans are reviewed gets no fix for its own gaps: the review covers them, and more.
            if plan and not goal.get("plan_task_id") and not goal.get("adversarial_review"):
                await suggestions.maybe_start(goal, plan, tasks, events, issues_to_plan, fix_assessor)
        except (suggestions.SuggestionError, TrackerError) as err:
            # Most often the model call or the task service failed; a planning spend refusal also lands here.
            log.error(
                "goal %s: the planner could not suggest a fix for its plan: %s",
                goal["id"],
                err,
                extra={"problem": "outside"},
            )

    # What each goal's plan review last could not do, so the same failure is logged once.
    review_failures: dict[str, str] = {}

    async def review(goal: dict) -> None:
        """A planning goal's adversarial review (plan_review.py): an ended review is read into the plan's
        record and the planner sent back for what blocks, and a settled plan that is due a review gets one.
        A failure is logged when it changes and leaves the plan as it is, still the operator's to approve."""

        def latest() -> dict | None:
            with db.session(autocommit=True) as conn:
                return plans.latest(conn, goal["id"])

        fresh, plan = goal, None
        try:
            await plan_review.collect(goal, tasks, events, issues_to_plan)
            fresh = await asyncio.to_thread(load, goal["id"])
            plan = await asyncio.to_thread(latest)
            await plan_review.maybe_start(fresh, plan, tasks, events)
            review_failures.pop(goal["id"], None)
        except (plan_review.ReviewError, TrackerError) as err:
            if review_failures.get(goal["id"]) != str(err):
                # Most often planning_spend refused the goal's review; a reviewer missing from the setup also lands here.
                log.error("goal %s: %s", goal["id"], err, extra={"problem": "work"})
                review_failures[goal["id"]] = str(err)
            if isinstance(err, plan_review.ReviewError) and plan is not None:
                # Kept on the plan, so its page says it was not reviewed and why, and offers the review again.
                await asyncio.to_thread(plan_review.not_started, fresh, plan, str(err), events)

    async def update_goals(only: list[dict] | None = None) -> None:
        """The planner's update for each goal whose state has changed since its last. One that cannot be
        written is logged when its reason changes and tried again at the next pass: an update never stops a
        sweep, and the goal's page keeps the one before it."""
        for goal in only if only is not None else await listed(updates.goals, "updates"):
            try:
                with work.current().paid_by(owners.owner_of(goal)).about(work.goal_repo(goal)).run():
                    await updates.write(goal, tasks, events, update_writer)
            except asyncio.CancelledError:
                raise
            except Exception as err:  # noqa: BLE001 - logged; the next pass tries again
                said = str(err)
                if app.state.update_errors.get(goal["id"]) != said:
                    # Most often UpdateError, a model call that failed; the rest of write reads other services.
                    log.error(
                        "goal %s: the planner's update could not be written, and is tried again: %s: %s",
                        goal["id"],
                        type(err).__name__,
                        said,
                        extra={"problem": "outside"},
                    )
                app.state.update_errors[goal["id"]] = said
            else:
                app.state.update_errors.pop(goal["id"], None)

    async def refresh_overview() -> None:
        """A new Overview report when a goal changed (overview.py). A failure is logged there, and the next pass
        tries again: the report never stops a sweep."""
        try:
            await app.state.overview.refresh()
        except asyncio.CancelledError:
            raise
        except Exception as err:  # noqa: BLE001 - logged; the next pass tries again
            log.error(
                "planner: the Overview report could not be refreshed: %s: %s",
                type(err).__name__,
                err,
                extra={"problem": "defect"},
            )

    def planning_goals() -> list[dict]:
        """The goals with a plan in the making: those planning, and those working with an open intake
        (intake.py)."""
        with app.state.pool.connection() as conn:
            listed = store.list_goals(conn, ["planning", "active", "stalled", "budget_exhausted"])
            return [g for g in listed if plan_pass.planning(g)]

    def paused_drafting() -> list[dict]:
        """The paused goals with a planning run drafting, and the goals that only planned with a plan newer than
        the one they approved (goal_changes_apply.newer_plan)."""
        with app.state.pool.connection() as conn:
            return [
                g
                for g in store.list_goals(conn, ["paused"])
                if g.get("plan_task_id") or goal_changes_apply.newer_plan(conn, g)
            ]

    def has_newer_plan(goal: dict) -> bool:
        with app.state.pool.connection() as conn:
            return goal_changes_apply.newer_plan(conn, goal)

    async def collect_paused(goal: dict) -> None:
        """Saves a paused goal's plan once its run has ended. A goal that only planned and has a newer plan goes
        back to planning first, so its owner can approve that plan: a change once left such a goal paused with
        a plan nobody could approve."""
        if await asyncio.to_thread(has_newer_plan, goal):
            goal = await plan_again(goal["id"], "planner")
        await planning.collect(
            goal,
            tasks,
            events,
            sizer=size,
            issues_of=issues_to_plan,
            complete_of=must_be_complete,
            change_with=change_with,
        )

    async def plan_turn(goal: dict) -> None:
        """A planning goal's turn in the planner's pass: the one thing it waits on (plan_pass.waits_on) is
        done, when it is the planner's to do. A goal with no plan gets its first planning run, once its owner
        has chosen among issues that are not ready. Any other goal has each step in turn, and each step does
        nothing for a goal that does not wait on it: an ended planning task becomes the plan, an ended review
        is read, a review that is due starts, and a yolo goal takes its plan's recommended step
        (planner/yolo.py). No step is skipped because an earlier one returned: a plan the page's read saved
        used to miss its review that way. An intake whose run is starting has nothing of its own to collect,
        review or approve yet (plan_pass.STARTING)."""
        waits = await asyncio.to_thread(plan_pass.now, goal)
        if waits in plan_pass.STARTS_FIRST_RUN:
            # Its issues' statuses, or the goal's autonomy, may have changed since its owner was asked.
            await plan_one(goal, owners.owner_of(goal) or "planner")
            return
        if waits == plan_pass.STARTING:
            return
        await planning.collect(
            goal,
            tasks,
            events,
            sizer=size,
            issues_of=issues_to_plan,
            complete_of=must_be_complete,
            change_with=change_with,
        )
        if await cancel_empty(goal):
            return
        if await back_to_work(goal):
            return
        await suggest(goal)
        await review(goal)
        if goal.get("autonomy") == yolo.YOLO:
            fresh = await asyncio.to_thread(load, goal["id"])
            seen = await asyncio.to_thread(app.state.plan_shown, fresh)
            await yolo.step(
                fresh,
                seen["plan"],
                seen["asks"],
                app.state.press_plan,
                events,
                lambda plan: app.state.plan_has_sound(fresh["id"], plan),
            )

    async def back_to_work(goal: dict) -> bool:
        """Sends a goal back to work when the run that planned its later work found nothing left to build
        (later_work.nothing_left). Nobody is asked to approve a plan with no task: the goal's sweep then ends
        it, as it ends any goal whose work is done. Returns whether the goal went back."""

        def read() -> tuple[dict, dict | None]:
            with app.state.pool.connection() as conn:
                return store.get(conn, goal["id"]), plans.latest(conn, goal["id"])

        fresh, latest = await asyncio.to_thread(read)
        if not later_work.nothing_left(fresh, latest):
            return False
        try:
            await activate(goal["id"], plan_review.PLANNER)
        except errors.NotNow:
            # Its status changed since the read: a person moved it, and the move is theirs.
            return False
        log.info("goal %s: its later work is built, so it goes back to work to end", goal["id"])
        return True

    async def cancel_empty(goal: dict) -> bool:
        """Cancels a System health goal whose plan would do nothing, so no need asks for Plan again. Its problem
        keeps the plan's reason and goes back to filed at the health sweep (health/fixing.close_out). Returns
        whether the goal was canceled."""
        fresh = await asyncio.to_thread(load, goal["id"])
        why = await asyncio.to_thread(plan_pass.empty_health_plan, fresh)
        if why is None:
            return False
        async with locks.setdefault(goal["id"], asyncio.Lock()):
            await asyncio.to_thread(change, goal["id"], "planner", status="canceled")
        log.info("goal %s: canceled, its plan would do nothing: %s", goal["id"], why)
        return True

    async def plans_turn() -> None:
        """Every planning goal's turn (plan_turn), one goal's failure never stopping the next goal's."""
        await each(await listed(planning_goals, "plans"), plan_turn, "turn of its plan")
        await each(await listed(paused_drafting, "paused plans"), collect_paused, "collecting of its revised plan")

    async def follow_up_one(goal: dict) -> SweepResult:
        async with locks.setdefault(goal["id"], asyncio.Lock()):
            return await follow_up_goal(goal, tracker, tasks, events, host)

    def swept(goal_id: str, errors: list[str], source: str = SWEEP) -> None:
        """Keep what a goal's latest turn could not do, for its page and GET /v1/supervisor, and log it when it
        changes: every minute's sweep failing the same way is one line, not one a minute. Each source keeps its
        own list: the sweep's, which a follow-up or a plan's turn replaces for a goal no sweep covers, and the
        label watch's (label_watch.SOURCE). The minute sweep used to wipe a read error of the label's within a
        minute, and a good read with nothing to take in left an old one in place."""
        before = app.state.sweeps.get(goal_id) or {}
        by_source = {**(before.get("by_source") or {}), source: errors}
        app.state.sweeps[goal_id] = {
            # When the goal's own turn last ran: said.awaited counts the next sweep from it, so a look leaves it.
            "at": datetime.now(UTC).isoformat() if source == SWEEP else before.get("at"),
            # Every source's errors, each once: what the goal's page and the Overview show.
            "errors": list(dict.fromkeys(error for one_source in by_source.values() for error in one_source)),
            "by_source": by_source,
        }
        if errors and errors != (before.get("by_source") or {}).get(source):
            # A sweep's errors are most often a tracker's, the task service's or the code host's failures.
            log.warning(
                "goal %s: its sweep could not finish: %s",
                goal_id,
                "; ".join(errors)[:1000],
                extra={"problem": "outside"},
            )

    def read_only(goal_ids: set[str]) -> None:
        """Drop the label watch's errors of each goal it no longer reads (its watch stopped, it is paused or it
        ended), so a read that failed before then does not stay on the goal's page."""
        for goal_id, record in list(app.state.sweeps.items()):
            if goal_id not in goal_ids and (record.get("by_source") or {}).get(label_watch.SOURCE):
                swept(goal_id, [], source=label_watch.SOURCE)

    async def each(goals: list[dict], one, what: str) -> None:
        """Run one for each goal, one goal's failure never stopping the next goal's turn. A sweep used to be
        wrapped as a whole pass with its exceptions dropped, so one goal that raised left every goal after
        it unswept, with nothing to say so."""
        for goal in goals:
            try:
                # The goal's owner's keys pay for the model calls its work makes (user_keys.py), and its work on
                # GitHub is done as the operator it acts as, for this goal's turn only. The identity a sweep set
                # used to stay for whatever came next in the loop: the next goal's planning, or the daily read
                # of security alerts, then read and wrote GitHub with another user's token.
                with work.Work.for_goal(goal).run():
                    result = await one(goal)
            except asyncio.CancelledError:
                raise
            except Exception as err:  # noqa: BLE001 - recorded on the goal; the next goal still gets its turn
                # A goal's turn records other systems' failures in its result: what raises here is unexpected.
                log.error(
                    "planner: the %s failed on goal %s: %s: %s",
                    what,
                    goal["id"],
                    type(err).__name__,
                    err,
                    extra={"problem": "defect"},
                )
                swept(goal["id"], [f"the {what} failed: {err}"])
                continue
            swept(goal["id"], list(getattr(result, "errors", None) or []))

    async def listed(lister, what: str) -> list[dict]:
        try:
            return await asyncio.to_thread(lister)
        except Exception as err:  # noqa: BLE001 - logged; the next pass lists again
            log.error(
                "planner: could not list the goals for the %s: %s: %s",
                what,
                type(err).__name__,
                err,
                extra={"problem": "outside"},
            )
            return []

    def health_sweep() -> None:
        """System health's pass: outside systems' health read once, so an outage behind a problem says so as the
        list of needs reads it (actions.waits_out). Never raises."""
        try:
            systems = outside.health_now()
        except Exception as err:  # noqa: BLE001 - a problem is then judged with no outage behind it
            log.warning(
                "system health: outside systems' health could not be read: %s", err, extra={"problem": "outside"}
            )
            systems = None
        try:
            settings = health_settings.current()
            lines, suggestions = settings.lines, settings.suggestions
        except Exception as err:  # noqa: BLE001 - checked at startup; a later bad save keeps the shipped lines
            log.warning(
                "system health: its settings could not be read, so the shipped lines hold: %s",
                err,
                extra={"problem": "setup", "fix_at": "config:system_health"},
            )
            lines, suggestions = health_rules.Lines(), True
        health_store.sweep(
            events,
            lambda problem: actions.waits_out(problem, systems),
            lines,
            suggestions,
            # The causes Muxxy can check: a problem with one applies while the check fails (health/checks.py).
            health_checks.checker(app_grants, held_settings),
        )

    def app_grants() -> dict[str, dict[str, str]] | None:
        """What each GitHub App's installation grants now, read at most once in five minutes. None with no App
        set up, or when the read failed, so a problem about a permission keeps its last answer."""
        if apps is None:
            return None
        found = apps
        return health_checks.app_grants(lambda: asyncio.run(found.granted()))

    def held_settings() -> set[str] | None:
        """The settings the services still run on a default for, from each one's newest report. None when the
        reports cannot be read, so a problem about one keeps its last answer."""
        try:
            reports = needs.settings_reports(events)
        except Exception as err:  # noqa: BLE001 - the last answer stands, and the next sweep reads again
            log.warning(
                "system health: the services' settings reports could not be read: %s", err, extra={"problem": "outside"}
            )
            return None
        return {str(entry.get("setting") or "") for report in reports for entry in report.get("defaulted") or []}

    def sysadmin_emails() -> list[str]:
        """The admins who may sign in, the longest-standing first: whose tracker account System health's issues
        go to while no assignee is picked (health/settings.py match_assignee)."""
        with app.state.pool.connection() as conn:
            found = [u for u in users.list_users(conn) if u["role"] == "admin" and u["status"] != "deprovisioned"]
        return [u["email"] for u in sorted(found, key=lambda u: str(u.get("invited_at") or ""))]

    async def follow_up() -> None:
        """The follow-up of every goal no sweep covers, and of the tasks of no goal: once an hour."""
        await each(await listed(followed_up_goals, "follow-up"), follow_up_one, "follow-up")
        # The canceled tasks of no goal, which no goal's sweep lists.
        # Tasks of no goal: the deployment's own work, which its keys pay for.
        await passes.part("follow-up of tasks of no goal", lambda: follow_up_goalless(tasks, events, host))

    async def sweep_turn() -> None:
        """One turn of the planner's sweep, which `passes.every` repeats."""
        # A waiting goal whose wait is over starts first, so its first sweep and plan are this turn's.
        await passes.part("release of waiting goals", release_waiting)
        await each(await listed(swept_goals, "sweep"), sweep_one, "sweep")
        # System health: each problem the services logged, kept with its kind and priority (meta_harness/health).
        await asyncio.to_thread(health_sweep)
        # While no assignee is picked, the sysadmin's own tracker account is found by email.
        await health_settings.match_assignee(tracker, sysadmin_emails)
        # Then what System health files on its own, and what each filed issue is told (health/filing.py).
        await health_filing.sweep(tracker, events)
        # A goal no sweep covers, a met one most of all, keeps its issues' labels and its canceled tasks'
        # pull request ends true for costs by label and by outcome, less often. When each last ran is kept in
        # the database, so a deploy's restart runs neither again before its time (passes.when_due).
        await passes.when_due("follow-up", FOLLOW_UP_SECONDS, follow_up)
        # Each registered repo's open security alerts become issues, once a day. The deployment's own work: the
        # GitHub App, never a user's token.
        await passes.when_due(
            "security alerts", security_alerts.EVERY_SECONDS, lambda: security_alerts.file_all(tracker, events)
        )

        await plans_turn()
        await update_goals()
        await refresh_overview()
        # Tasks with no short name yet get one. A failure leaves them showing their titles.
        await passes.part("naming of tasks", lambda: naming.name_unnamed(tasks, events, namer))

    async def claim_waited(goal: dict, who: str) -> tuple[list[str], list[tuple[str, str]]]:
        """Takes the issues a waiting goal waited for and records issue_added for each. Returns what was left
        out, as sentences, and as the pairs still to claim. The goal's own fields are cleared by the move that
        starts it."""

        def claim() -> tuple[list[str], list[str], list[tuple[str, str]]]:
            with app.state.pool.connection() as conn:
                return start_after.claim(conn, goal)

        added, said, left = await asyncio.to_thread(claim)
        for ref in added:
            events.emit("issue_added", {"ref": ref, "goal_id": goal["id"]}, actor=who, tags={"goal_id": goal["id"]})
        return said, left

    async def keep_wait(goal: dict, who: str, left: list[tuple[str, str]]) -> None:
        """A start that did not go through leaves the goal waiting as it was, with the issues still to claim. A
        wait that is over (start_after.over) is not put back: the goal had something to plan by that rule and
        its start still found nothing, so the release pass would start it into nothing on every turn. It stays
        paused with no wait, as any goal started with nothing to plan does."""
        kept = {**goal, "start_after_refs": left}

        def ended() -> bool:
            with app.state.pool.connection() as conn:
                return start_after.over(conn, kept)

        if await asyncio.to_thread(ended):
            log.info("goal %s: its wait is over and its start found nothing to plan, so it stays paused", goal["id"])
            return
        await asyncio.to_thread(
            change, goal["id"], who, start_after=list(goal.get("start_after") or []), start_after_refs=left
        )

    async def release_one(goal: dict) -> None:
        """Starts a waiting goal whose wait is over, as Muxxy's own work: the same move as its Start."""
        _, left = await claim_waited(goal, start_after.ACTOR)
        moved, _ = await asyncio.to_thread(
            move_with,
            goal["id"],
            start_after.ACTOR,
            "planning" if store.started(goal) == "planning" else "active",
            {"paused"},
            start_after=[],
            start_after_refs=[],
        )
        if moved["status"] == "planning":
            if not await plan_one(moved, start_after.ACTOR):
                await keep_wait(goal, start_after.ACTOR, left)
        else:
            await sweep_one(moved)

    def waiting_goals_due() -> list[dict]:
        with app.state.pool.connection() as conn:
            return start_after.due(conn)

    async def release_waiting() -> None:
        """Every waiting goal whose wait is over starts, one goal's failure never stopping the next goal's."""
        await each(await listed(waiting_goals_due, "release of waiting goals"), release_one, "start of waiting goals")

    supervisor = Supervisor(tasks, events, workflows or TemporalWorkflows(), host)
    supervise_seconds = supervisor_seconds()

    async def supervise_turn() -> None:
        """Every MH_SUPERVISOR_SECONDS: look at every open task, and move the ones no one has. What a turn found
        is kept for GET /v1/supervisor, and a turn that fails is said there and recorded by `passes`, never
        dropped: the supervisor is what notices the rest, so its own trouble has to show."""
        started = datetime.now(UTC)
        try:
            found = await supervisor.pass_once()
        except Exception as err:
            last = getattr(app.state, "supervised", None) or {}
            app.state.supervised = {**last, "failed_at": started.isoformat(), "error": f"the pass failed: {err}"}
            raise
        app.state.supervised = {"at": started.isoformat(), "error": None, **asdict(found)}
        for error in found.errors:
            # Most often a remedy's call to the task service or the code host failed.
            log.warning("supervisor: %s", error, extra={"problem": "outside"})

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        app.state.pool = db.pool(database_url)
        if config_store.from_database():
            await asyncio.to_thread(add_shipped_configuration, app.state.pool, events)
        # When this planner started, by the database's clock: an intake opened before then may be stranded.
        await asyncio.to_thread(intake.begin)
        await asyncio.to_thread(end_orphaned_approvals)
        await resume_approvals()
        # The planner's own passes, off wherever the sweeps are (tests). Each is named, and a turn that fails is
        # recorded and logged under its name while the next still runs (meta_harness/passes.py).
        started: list[asyncio.Task | None] = []
        if interval > 0:
            started.append(passes.every("sweep", interval, sweep_turn))
            started.append(passes.once("titling of goals", title_untitled()))
            if label_watch.every_seconds() > 0:
                started.append(
                    passes.every(
                        "label watch", label_watch.every_seconds(), lambda: label_watch.turn(app.state.label_watch)
                    )
                )
            if costs_api.harvest_seconds() > 0:
                started.append(passes.every("cost harvest", costs_api.harvest_seconds(), app.state.harvest_costs))
            stream = clients.events("planner")
            started.append(passes.every("kept answers", kept.EVERY_SECONDS, lambda: kept.follow(stream)))
            started.append(passes.every("repo health", repo_health.RENEW_SECONDS, app.state.renew_repo_health))
            # Which outside systems are down, and what needs the operator, read on a pace: each change no other
            # event says is told to every page (outside.watch, needs.watch).
            started.append(passes.every("outside watch", outside.WATCH_SECONDS, outside.watch))
            started.append(
                passes.every("needs watch", needs.WATCH_SECONDS, lambda: asyncio.to_thread(needs.watch, tasks, events))
            )
            started.append(passes.once("the VM's size", asyncio.to_thread(costs_api.record_size, events)))
            if supervise_seconds > 0:
                started.append(passes.every("supervisor", supervise_seconds, supervise_turn))
            started.append(
                passes.every(
                    "shipped version", shipped.EVERY_SECONDS, lambda: shipped.record(events, tasks, code_hosts.of())
                )
            )
            started.append(
                passes.every(
                    "repo lessons", lessons.EVERY_SECONDS, lambda: lessons.turn(events, tasks, code_hosts.of())
                )
            )
        # System health's issue type and assignee, checked against the tracker's lists once the planner serves: a
        # name the tracker lacks turns System health off, and Needs you says so (health/settings.py).
        health_settings.install_report(lambda: events.emit("settings_checked", fallback.checked("planner")))
        if interval > 0:
            started.append(passes.once("check of System health's lists", health_settings.check_lists(tracker)))
        try:
            yield
        finally:
            passes.stop(*started)
            # Before the database goes: a running approval keeps its claim, and the next planner carries it on.
            app.state.stop_approvals()
            app.state.pool.close()

    async def resume_approvals() -> None:
        """Carries on the approvals a stopped planner left, as the people who approved them."""
        try:
            resumed = await app.state.resume_approvals()
        except Exception as err:  # noqa: BLE001 - the claims age out, and approving again carries on
            log.error(
                "could not carry on the approvals a stopped planner left: %s. Approve each plan again in %s "
                "minutes to finish it: the tasks already created are kept",
                err,
                plans.APPROVAL_CLAIM_MINUTES,
                extra={"problem": "outside"},
            )
            return
        for goal_id in resumed:
            log.info("goal %s: carrying on the approval a stopped planner left", goal_id)

    def end_orphaned_approvals() -> None:
        """An approval a stopped planner was running holds its plan until it ages out: it is let go here, and
        the goal's page reads it again."""
        try:
            with app.state.pool.connection() as conn:
                ended = plans.end_orphaned_approvals(conn)
        except Exception as err:  # noqa: BLE001 - the claims still age out; the planner starts all the same
            log.error(
                "could not let go of approvals left by a stopped planner: %s. They free in %s minutes",
                err,
                plans.APPROVAL_CLAIM_MINUTES,
                extra={"problem": "outside"},
            )
            return
        for goal_id in ended:
            log.warning(
                "goal %s: an approval left by a stopped planner was let go; approving again finishes it",
                goal_id,
                extra={"problem": "work"},
            )
            events.emit(
                "plan_approval_stopped",
                {"goal_id": goal_id, "reason": "the planner restarted"},
                actor="planner",
                tags={"goal_id": goal_id},
            )

    app = FastAPI(title="meta-harness planner", lifespan=lifespan)
    said.install_scrubber(app)

    @app.exception_handler(user_keys.NoKeys)
    async def no_keys(request: Request, err: user_keys.NoKeys) -> JSONResponse:
        """A model call for someone with no model key: what to do, in place of a bare server error."""
        return JSONResponse(status_code=409, content={"detail": str(err)})

    app.state.supervised = None
    # What each goal's latest sweep, follow-up, plan's turn and label watch look could not do (swept):
    # {goal_id: {at, errors, by_source}}.
    app.state.sweeps = {}
    # The pass that starts waiting goals, for a test or a caller that runs it by hand.
    app.state.release_waiting = release_waiting
    app.state.goal_costs = goal_costs.Cache(tasks, events)
    # Why each goal's latest update could not be written, for its page; empty when it was.
    app.state.update_errors = {}
    # The goals whose update is being written because a page found it out of date, and those writes.
    app.state.updates_writing = set()
    app.state.update_tasks = set()
    app.state.each = each
    # A planning goal's turn in the pass, and the goals that have one, for the pass and for its tests.
    app.state.plan_turn = plan_turn
    app.state.planning_goals = planning_goals
    # Every plan's turn in the pass, the paused goals' plans included.
    app.state.plans_turn = plans_turn
    app.state.supervisor = supervisor
    app.state.title_untitled = title_untitled

    calling = inbound.identify(services, operators, always_a_user=True)

    async def operator_async(who: inbound.Caller = Depends(calling)) -> str:
        """Who is acting: the operator key's label, or for a service key (the console) the operator it names. A
        console user the edge names is held to their own goals from here on (meta_harness/inbound.py)."""
        return who.actor

    operator = cast(Callable[..., str], operator_async)

    def load(goal_id: str) -> dict:
        with app.state.pool.connection() as conn:
            return store.get(conn, goal_id)

    def holding(refs: list[str]) -> dict[str, str]:
        """The open goal that holds each of the refs, for a route to read with asyncio.to_thread."""
        with app.state.pool.connection() as conn:
            return store.holders(conn, refs)

    def change(goal_id: str, who: str, **fields: Any) -> dict:
        goal, _ = change_with(goal_id, who, **fields)
        return goal

    def change_with(goal_id: str, who: str, event_extra: dict | None = None, **fields: Any) -> tuple[dict, dict]:
        """Change a goal and record goal_changed, and issue_dropped for each issue with no task that a change of
        repos let go. Returns (goal, the fields that changed with their old values). event_extra is added to
        the goal_changed payload."""
        dropped: list[str] = []
        with app.state.pool.connection() as conn, conn.transaction():
            # A reopen or a new label can turn a watch on where another goal watches the label (watch.py).
            watch.refuse_change(conn, goal_id, fields, who)
            goal, changed = store.update(conn, goal_id, dropped=dropped, **fields)
        goal_moves.record_change(events, goal, changed, who, **(event_extra or {}))
        for ref in dropped:
            events.emit("issue_dropped", {"ref": ref, "goal_id": goal_id}, actor=who, tags={"goal_id": goal_id})
        return goal, changed

    # The label watch's way into this service: for its pass, for the looks at one goal, and for a test that
    # runs a turn. One object, so a goal is looked at by one look at a time whoever starts it.
    app.state.label_watch = label_watch.Hooks(tracker, events, change_with, sweep_one, swept, read_only)

    def look_at_once(goal: dict) -> None:
        """Look at a watching goal's label now, behind the request, so its issues join without waiting for the
        watch's next turn."""
        passes.once(label_watch.ONE_GOAL, label_watch.look(app.state.label_watch, goal))

    def move(goal_id: str, who: str, status: str, origins: set[str]) -> dict:
        """Change a goal's status, but only from one of origins: resume is not reopen."""
        goal, _ = move_with(goal_id, who, status, origins)
        return goal

    def move_with(goal_id: str, who: str, status: str, origins: set[str], **also: Any) -> tuple[dict, dict]:
        """move, returning the fields that changed with their old values, as change_with does. A move to active
        is a start: a goal with no approved plan goes to planning instead (store.started). `also` changes in
        the same update."""
        goal = load(goal_id)
        current = goal["status"]
        if current not in origins:
            raise errors.NotNow(
                f"the goal is {current}, so it cannot become {status}. Reload the page to see what it can do now"
            )
        if status == "active":
            status = store.started(goal)
        return change_with(goal_id, who, status=status, **also)

    drafting.check_settings()
    repo_pick.check_settings()
    sizing.check_settings()
    fix_issue.check_settings()
    health_filing.check_settings()
    costs_api.check_settings()
    planning.check_settings()
    plan_review.check_settings()
    spend.check_settings()
    health_summary.check_settings()
    talk.check_settings()
    lessons.check_settings()
    github_user.check_settings()
    overview.check_settings()
    narratives.check_settings()
    similar_goals.check_settings()
    writing_rules.check_settings()
    charter.check_settings()
    prompts.check_settings()
    health_settings.check_settings()
    themes.check_settings()
    jira_tracker.check_allowed_hosts()
    draft = drafter or drafting.draft_goal

    # What a console user is told when they start a goal before connecting GitHub. The console draws the
    # Connect GitHub button beside it.
    CONNECT_FIRST = (
        "connect your GitHub account first: a goal works on GitHub as you, in the repos your account can push to. "
        "Press Connect GitHub, then create the goal again"
    )

    async def goal_repos(names: list[str], who: str) -> list[str]:
        """The repos a goal may name, each spelled as the registry or GitHub spells it: one in the registry, or
        one the operator can push to with their own GitHub connection. 422 names each other one and what to do."""
        found: list[str] = []
        unknown: list[str] = []
        reachable: dict[str, str] | None = None
        # A console user's goal acts on GitHub as them (docs/technical-design.md, "Users"): they connect their own
        # account first, and name only repos that account can push to. The registry alone does not open a repo
        # to them. An operator's key and a deployment with no GitHub sign-in set up use the registry, as before.
        own_access = owners.asking() is not None and github_user.settings() is not None
        if own_access:
            if not await asyncio.to_thread(acting.connected, who):
                raise errors.NotNow(CONNECT_FIRST)
            reachable = await pushable(who)
        for name in names:
            listed = repos.get(name)
            if own_access:
                if name.lower() in (reachable or {}) or (listed and listed.name.lower() in (reachable or {})):
                    found.append(listed.name if listed else (reachable or {})[name.lower()])
                else:
                    unknown.append(name)
                continue
            if listed:
                found.append(listed.name)
                continue
            if reachable is None:
                reachable = await pushable(who)
            if name.lower() in reachable:
                found.append(reachable[name.lower()])
            else:
                unknown.append(name)
        if unknown:
            raise errors.YoursToFix(unreached(unknown, who))
        return list(dict.fromkeys(found))

    async def pushable(who: str, write: bool = True) -> dict[str, str]:
        """The repos the operator can push to with their own connection, or with write False read, lowercased
        name to name; none when they have no working connection or GitHub cannot be read."""
        if not await asyncio.to_thread(acting.connected, who):
            return {}
        try:
            found = await reach.offered(who, transport=github_transport)
        except github_user.GitHubUserError:
            return {}
        return {r["name"].lower(): r["name"] for r in found["repos"] if r["access"] == "write" or not write}

    async def readable(names: list[str], who: str) -> list[str]:
        """The repos asked for, spelled as the registry or GitHub spells them, or every registered repo when
        none is asked for. Each must be in the registry or readable with the caller's own GitHub connection;
        404 otherwise. The rest of the request then reads GitHub as the caller when they have connected it."""
        connected = await asyncio.to_thread(acting.connected, who)
        work.current().acting(who if connected else "").begin()
        # A console user reads a repo with their own GitHub access, as their goals work with it. The registry
        # alone opens none to them: it once did, and a user with no connection read every registered repo's
        # issues and files through the GitHub App. An operator's key, and a deployment with no GitHub sign-in
        # set up, read the registry as before.
        own_access = owners.asking() is not None and github_user.settings() is not None
        if own_access:
            theirs = await pushable(who, write=False)
            if not names:
                return [r.name for r in repos.registry().values() if r.name.lower() in theirs]

            def spelled(name: str) -> str:
                listed = repos.get(name)
                return (listed.name if listed else name).lower()

            unknown = [n for n in names if spelled(n) not in theirs]
            if unknown:
                raise errors.NotThere(unreached(unknown, who).replace("push to", "read", 1))
            return [theirs[spelled(n)] for n in names]
        if not names:
            return [r.name for r in repos.registry().values()]
        theirs = await pushable(who, write=False) if any(repos.get(n) is None for n in names) else {}
        unknown = [n for n in names if repos.get(n) is None and n.lower() not in theirs]
        if unknown:
            raise errors.NotThere(unreached(unknown, who).replace("push to", "read", 1))
        return [repos.get(n).name if repos.get(n) else theirs[n.lower()] for n in names]

    def unreached(names: list[str], who: str) -> str:
        if not acting.connected(who):
            return (
                f"not in the repo registry: {', '.join(names)}. Connect GitHub in Settings to work in any repo you "
                "can push to"
            )
        return (
            f"your GitHub connection cannot push to {', '.join(names)}. Pick a repo you can push to, or add the "
            "account that owns it under GitHub in Settings"
        )

    def checked_refs(
        refs: list[str], goal_repos: list[str], scheme: str | None = None, settings: dict | None = None
    ) -> list[tuple[str, str]]:
        """Each ref with its repo's registry name, by the rule Find issues also asks (planner/refs.py). 422 with
        every reason when one is refused. scheme: the goal's tracker. settings: what the goal told its tracker."""
        answered = ref_rule.answers(refs, goal_repos, tracker, bound_tracker, scheme, settings).values()
        if wrong := [answer.why() for answer in answered if answer.refused]:
            raise errors.YoursToFix("; ".join(wrong))
        return [(answer.ref, answer.repo) for answer in answered]

    def add(goal: dict, who: str, refs: list[str], said: list[str]) -> list[str]:
        """Hold refs for the goal, and record each one held as issue_added. One an open goal holds is left out,
        and said gets a sentence for it and for each one moved from a goal that has ended."""
        pairs = checked_refs(refs, goal["repos"], goal.get("tracker") or "github", goal.get("tracker_settings"))
        with app.state.pool.connection() as conn:
            added = store.add_refs(conn, goal["id"], pairs, said)
        for ref in added:
            events.emit("issue_added", {"ref": ref, "goal_id": goal["id"]}, actor=who, tags={"goal_id": goal["id"]})
        return added

    def goal_settings(given: str | None) -> dict:
        """A tracker's goal settings from a query string's JSON. 422 for anything but an object."""
        if not given:
            return {}
        try:
            parsed = json.loads(given)
        except ValueError:
            parsed = None
        if not isinstance(parsed, dict):
            raise errors.YoursToFix('settings is a JSON object, such as {"project": "PROJ"}')
        return parsed

    def tracker_named(scheme: str | None):
        """The tracker by name, the default when none is named; the one tracker given, for a planner built
        with a single one. 422, saying which are set up, for one that is not."""
        if not hasattr(tracker, "named"):
            return tracker
        chosen = scheme or tracker_registry.default()
        if tracker_registry.settings(chosen) is None:
            set_up = ", ".join(sorted(tracker_registry.document().get("trackers") or {})) or "none"
            raise errors.YoursToFix(
                f"the tracker {chosen!r} is not set up (set up: {set_up}). Set it up under Configuration, "
                "Issue trackers, or choose one of those."
            )
        try:
            return tracker.named(chosen)
        except TrackerError as err:
            raise errors.YoursToFix(str(err)) from err

    def bound_tracker(scheme: str | None, names: list[str], settings: dict | None):
        """The tracker by name for a goal, or a goal to be: its repos and what it tells the tracker. 422 when
        what it tells cannot be used, saying why."""
        chosen = tracker_named(scheme)
        if not hasattr(chosen, "bound"):
            return chosen
        spec = tracker_registry.spec(getattr(chosen, "scheme", ""))
        if spec and (reasons := spec.check_goal(dict(settings or {}))):
            raise errors.YoursToFix("; ".join(reasons))
        return chosen.bound(Source(tuple(names), dict(settings or {})))

    async def open_issues(
        names: list[str], label: str | None, scheme: str | None = None, settings: dict | None = None
    ) -> dict[str, list]:
        source = bound_tracker(scheme, names, settings)
        found = await asyncio.gather(*(source.list_open(name, label) for name in names))
        # Not the epics Muxxy made: none of them is work for a goal to pick.
        return dict(zip(names, [await epics.without(issues) for issues in found], strict=True))

    # The configuration API, for every kind, until the run service has an HTTP API of its own.
    def in_use(kind: str, document: dict[str, Any]) -> list[str]:
        """What an open goal names stays in the configuration, and the refusal names the goals: a repo in the
        registry, and in the trackers what the goal told its tracker, such as its Jira project."""
        if kind == "trackers":
            with app.state.pool.connection() as conn:
                goals = store.list_goals(conn, list(store.OPEN_GOAL_STATUSES))
            reasons = []
            for goal in goals:
                scheme = goal.get("tracker") or "github"
                spec, site = tracker_registry.SUPPORTED.get(scheme), (document.get("trackers") or {}).get(scheme)
                if spec is None or not isinstance(site, dict):
                    continue  # A tracker that is not set up is refused by the document's own check.
                name = f"open goal {goal['id']} ({goal.get('title') or goal['statement'][:60]})"
                reasons += [
                    f"{scheme}: {why}: {name} uses it"
                    for why in spec.check_goal(goal.get("tracker_settings") or {}, site)
                ]
            return reasons
        if kind != "repos":
            return []
        kept = {name.lower() for name in (document.get("repos") or {})}
        with app.state.pool.connection() as conn:
            goals = store.list_goals(conn, list(store.OPEN_GOAL_STATUSES))
        reasons = []
        for goal in goals:
            for repo in goal["repos"]:
                if repo.lower() not in kept:
                    reasons.append(
                        f"open goal {goal['id']} ({goal.get('title') or goal['statement'][:60]}) works in {repo}: "
                        "keep the repo until that goal ends"
                    )
        return reasons

    app.include_router(config_api.router(lambda: app.state.pool, operator, events, in_use, filings.pickup_saved))

    @app.get("/health")
    def health() -> dict[str, str]:
        with app.state.pool.connection() as conn:
            conn.execute("SELECT 1")
        return {"status": "ok"}

    @app.get("/v1/repos")
    async def registered_repos(
        pushable_too: bool = Query(False, alias="pushable"), who: str = Depends(operator)
    ) -> dict:
        """The repo registry. With pushable=1, also every repo the caller can push to with their own GitHub
        connection (`registered` false): the repos a goal they create may name."""
        listed = [{"name": r.name, "tracker": r.tracker, "registered": True} for r in repos.registry().values()]
        if not pushable_too:
            return {"repos": listed}
        known = {r["name"].lower() for r in listed}
        theirs = [
            {"name": name, "tracker": "github", "registered": False}
            for lowered, name in (await pushable(who)).items()
            if lowered not in known
        ]
        return {"repos": listed + theirs}

    async def task_pull(task_id: str) -> tuple[dict, str, int]:
        """A task with its pull request's repo and number. 404 when the task has none."""
        task = await asyncio.to_thread(tasks.get, task_id)
        if not task.get("pr_url"):
            raise restart_checks_api.NoPullRequest()
        try:
            repo, number = code_hosts.pr_number(task["pr_url"])
        except code_hosts.CodeHostError as err:
            raise errors.NotThere(str(err)) from err
        # The rest of this request reads and writes the pull request as the goal's operator, when it has one.
        work.current().acting(await asyncio.to_thread(acting.of_goal, task.get("goal_id"))).begin()
        return task, repo, number

    restart_checks_api.register(app, operator, task_pull, events)

    @app.get("/v1/pulls/{task_id}/attempts")
    async def attempt_compare(task_id: str, who: str = Depends(operator)) -> dict:
        """A task's attempts side by side: each one's candidate, how it ended, its cost, and its changes from its own
        workspace. waiting says the task waits for an operator to pick one, and pickable which ones it waits on."""
        task = await asyncio.to_thread(tasks.get, task_id)
        with inbound.reading("the task's attempts", "Reload the page to try again"):
            page = await asyncio.to_thread(events.read, 0, 500, task_id=task_id, event_type="attempt_finished")
        found = []
        for event in page["events"]:
            p = event["payload"]
            entry = {
                "attempt": p.get("attempt"),
                "run_id": event.get("run_id"),
                "candidate": p.get("candidate"),
                "decision": p.get("decision"),
                "detail": p.get("detail"),
                # What the attempt's failure was, in words, when a rule knows it (supervisor/explain.py).
                "why": explain.named(p.get("detail")) if p.get("decision") != "finished" and p.get("detail") else None,
                "spent_usd": p.get("spent_usd"),
                "files": [],
                "patch": "",
            }
            if p.get("decision") == "finished" and event.get("run_id"):
                try:
                    entry |= await code_hosts.workspace_diff(task_id, event["run_id"])
                except Exception as err:  # noqa: BLE001 - one unreadable workspace says why and shows the rest
                    entry["patch"] = f"could not read the workspace: {err}"
            found.append(entry)
        waiting = (
            task["status"] == "running" and not task.get("pr_url") and task.get("reason_kind") == "attempts_to_pick"
        )
        # The attempts the task waits on, when it names them: a sent-back task also lists its earlier ones.
        named = (task.get("reason_facts") or {}).get("attempts")
        for entry in found:
            entry["pickable"] = (
                waiting
                and entry["decision"] == "finished"
                and (not isinstance(named, list) or not named or entry["attempt"] in named)
            )
        return {"task_id": task_id, "waiting": waiting, "attempts": found}

    @app.get("/v1/pulls/{task_id}/diff")
    async def pull_diff(task_id: str, who: str = Depends(operator)) -> dict:
        """The files the task's pull request changes against its base, with their patches, and its head commit.
        Served here with run service code, as the configuration API is, until the run service has an HTTP API."""
        _, repo, number = await task_pull(task_id)
        pull = await code_hosts.of().read_pull_request(repo, number)
        files = await code_hosts.of().pull_request_files(repo, number)
        return {"repo": repo, "number": number, "head_sha": pull.head_sha, "state": pull.state, "files": files}

    # Whose a pull request's failed checks are, kept (kept.py) as briefly as a running check's read. A repo's checks on
    # its default branch's newest commit are kept in branch_checks.py, where the planning prompt reads them too.
    checks = kept.Answers()

    async def whose_failures(repo: str, base: str, head: str, failed: list[str]) -> base_failures.Whose:
        """Whose the failed checks on a pull request's head are, as the run's own wait judges them
        (run_service/base_failures.py). Kept as briefly as a running check's read: the Checks tab reads every few
        seconds while a check runs, and the base's failures change far less often."""

        async def read() -> tuple[base_failures.Whose, bool]:
            return await base_failures.of_head(repo, base, head, failed), True

        return await checks.answer_async(
            ("whose", repo, base, head, *sorted(failed)),
            branch_checks.kept_for(),
            read,
            kinds=("repo",),
            seconds=branch_checks.RUNNING_CHECKS_SECONDS,
        )

    async def last_deploy(repo: str, deploy: str) -> dict | None:
        """The deploy job's run on the default branch's newest commit, whoever merged it: how it ended, when, its
        log, and the commit. None when that commit has no run of it, or skipped it, as a commit with nothing to
        deploy does. A run that stopped before it finished says so (_deploy_state), as the Checks tab says it."""
        _, found, commit = await branch_checks.head(repo)
        run = next((check for check in found if check["name"] == deploy), None)
        if run is None or run.get("skipped"):
            return None
        return {
            "check": deploy,
            "state": _deploy_state(code_hosts.CheckRun.of_details(run)),
            "at": run.get("completed_at") or run.get("started_at") or "",
            "url": run.get("url") or "",
            "sha": commit.get("sha", ""),
            "title": commit.get("title", ""),
        }

    @app.get("/v1/pulls/{task_id}/checks")
    async def pull_checks(task_id: str, who: str = Depends(operator)) -> dict:
        """The code host's checks on the commit the task waits on, for an operator to watch: its pull request's
        head, or its merge commit once merged (`of`). Each check has its state, how it ended (`ended`: passed, failed
        or stopped, with `stop`, `reason` and `limit_seconds` for a stop), times and log, `usual_seconds`, how long it
        took where it last ran on the default branch or before a merge, and `said`, the sentence for how a stopped
        one stopped (said.stopped_line), so the console reads no conclusion and keeps no words for a stop.

        `state` is how they stand together, from the one sum of a commit's checks (code_hosts.checks_state): pending
        until each has ended, then failed, stopped or passed. A failure of the change says failed at once, while other
        checks still run, as it did before stops were told apart. `failed` names the checks that failed and `stopped`
        those that stopped before they finished, each as it ends. On a pull request's head, a failed check the base
        fails too is the base's (first principle 2): it is listed in `inherited`, apart from `failed`, and the head
        stands as the task's own wait and the Task Manager judge it (base_failures.state_with): passed when every
        failure is the base's, stopped when a check stopped beside them. A merge commit's checks stand as the code
        host reports them. `usual_seconds` is how long the wait usually is: the slowest of these checks'. 404 for a
        task with no pull request, 502 when the code host cannot be read."""
        _, repo, number = await task_pull(task_id)
        pull = await code_hosts.of().read_pull_request(repo, number)
        sha = pull.merge_sha or pull.head_sha
        checks = await code_hosts.of().check_details(repo, sha) if sha else []
        # A merged task's run that a newer merge canceled or replaced counts by the newer run, as the task's
        # own wait counts it.
        if pull.merge_sha and checks:
            checks = await merge_checks.judged(repo, pull.merge_sha, checks)
        usual = await branch_checks.usual_seconds(repo)
        for check in checks:
            # One this commit skipped is waited on by nobody.
            check["usual_seconds"] = None if check.get("skipped") else usual.get(check["name"])
            check["said"] = _stopped_said(check)
            if check.get("replaced"):
                check["replaced"]["said"] = _stopped_said(check["replaced"])
        runs = [code_hosts.CheckRun.of_details(check) for check in checks]
        summed = code_hosts.checks_state(runs)
        # The sum names no check while one runs, so the checks that ended and count are named from the read it takes
        # (failures.unpassed), in the code host's order: a failure shows before the last check ends.
        unpassed = failures.unpassed(runs)
        failed = list(dict.fromkeys(run.name for run in unpassed if run.ended == code_hosts.FAILED))
        stopped = list(dict.fromkeys(run.name for run in unpassed if run.ended != code_hosts.FAILED))
        inherited: list[str] = []
        state = summed.state
        if failed and not pull.merge_sha:
            whose = await whose_failures(repo, pull.base, sha, failed)
            inherited = [name for name in failed if name in whose.inherited]
            failed = [name for name in failed if name not in whose.inherited]
            state = base_failures.state_with(summed, whose)
        if failed:
            state = "failed"
        # Workflows GitHub has queued and not started have no checks yet, so every check listed can have ended
        # while more are to come: on 2026-12-01 a page said "2 of 2 passed" before the main checks had started.
        waiting = False
        if sha and not failed and all(run.status == "completed" for run in runs):
            try:
                waiting = await code_hosts.of().pending_suites(repo, sha) > 0
            except code_hosts.CodeHostError as err:
                log.warning(
                    "%s: whether more checks are coming could not be read: %s", repo, err, extra={"problem": "outside"}
                )
        if waiting:
            state = "pending"
        elif state == pulls.INHERITED:
            # Every failure is the base's, and none stopped beside them: the change's own checks passed.
            state = "passed"
        return {
            "repo": repo,
            "number": number,
            "sha": sha,
            "of": "merge" if pull.merge_sha else "pull_request",
            "state": state,
            "passed": sum(1 for run in runs if run.status == "completed" and run.ended == code_hosts.PASSED),
            "failed": failed,
            # The checks that stopped before they finished, which are no failure of the change.
            "stopped": stopped,
            # The failed checks that fail on the base too, which are not the change's to fix.
            "inherited": inherited,
            "total": len(checks),
            # GitHub has workflows for this commit that have not started, so more checks are coming.
            "waiting_to_start": waiting,
            # Of the checks on this commit only: the default branch runs some a pull request does not (a deploy).
            "usual_seconds": max((c["usual_seconds"] for c in checks if c["usual_seconds"] is not None), default=None),
            "checks": checks,
        }

    @app.post("/v1/pulls/{task_id}/comments", status_code=201)
    async def pull_comment(task_id: str, body: LineCommentIn, who: str = Depends(operator)) -> dict:
        """A review comment on lines of the pull request, posted as the GitHub App, its text naming the operator."""
        _, repo, number = await task_pull(task_id)
        try:
            pull = await code_hosts.of().read_pull_request(repo, number)
            signed = Provenance(COMMENT, task=task_id, by=who)
            url = await code_hosts.of().comment_on_lines(
                repo,
                number,
                pull.head_sha,
                body.path,
                body.line,
                # The operator's own words: redacted and cut to fit, never rewritten.
                await outbound.prepare(
                    f"**{who}** wrote:\n\n{body.body}",
                    outbound.Context(outbound.GITHUB, outbound.COMMENT, outbound.PERSON),
                ),
                body.start_line,
                provenance=signed,
            )
        except code_hosts.CodeHostError as err:
            raise (errors.YoursToFix if err.status == 422 else errors.OutsideError)(str(err)) from err
        comment = {"path": body.path, "line": body.line, "start_line": body.start_line, "body": body.body, "url": url}
        events.emit("pull_request_commented", {**comment, "provenance": payload(signed)}, task_id=task_id, actor=who)
        return comment

    @app.get("/v1/search")
    def search(q: str = Query(min_length=1, max_length=200), who: str = Depends(operator)) -> dict:
        """Goals and tasks whose text holds q, for the console's command palette. Issues come in as their tasks:
        a task's title is its issue's. The planner reads its own goals and asks the Task API for tasks."""
        with app.state.pool.connection() as conn:
            goals = store.search_goals(conn, q)
        try:
            found = tasks.search(q)
        except (TaskApiError, AttributeError):
            found = []
        return {
            "goals": [
                {"id": g["id"], "title": g.get("title") or g["statement"][:80], "status": g["status"]} for g in goals
            ],
            "tasks": [
                {
                    "id": t["id"],
                    "title": t["title"],
                    "status": t["status"],
                    "shown": t.get("shown") or t["status"],
                    "ref": t.get("external_ref"),
                }
                for t in found
            ],
        }

    def saved_review(who: str) -> bool:
        """The adversarial plan review choice the user last made on New goal."""
        with app.state.pool.connection() as conn:
            return settings.read(conn, who).planner.plan_review

    @app.get("/v1/me/settings")
    def my_settings(who: str = Depends(operator)) -> dict:
        """The signed-in user's own settings, or the defaults when they have saved none."""
        with app.state.pool.connection() as conn:
            return settings.read(conn, who).model_dump(mode="json")

    @app.put("/v1/me/settings")
    async def save_my_settings(body: settings.UserSettings, who: str = Depends(operator)) -> dict:
        """Save the signed-in user's own settings. Each user writes only their own row. A default repo is one a
        goal of theirs could name: in the registry, or one they can push to with their own connection."""
        body.planner.repos = await goal_repos(body.planner.repos, who)
        # A repo's settings are kept by its name in lower case, as the registry reads names.
        body.overrides.repos = {name.strip().lower(): value for name, value in body.overrides.repos.items()}
        mine = body.overrides.model_dump(mode="json")
        reasons = overrides.check(mine, *sysadmin_defaults(), config_store.current_document("tiers"))
        if reasons:
            raise errors.YoursToFix(". ".join(reasons))

        def write() -> tuple[dict, dict]:
            with app.state.pool.connection() as conn:
                before = settings.read(conn, who).model_dump(mode="json")
                return before, settings.write(conn, who, body).model_dump(mode="json")

        before, saved = await asyncio.to_thread(write)
        overrides.forget(who)
        # Each change is on the record, so a setting that changed with nobody meaning it to can be traced: a
        # user's autonomy went from YOLO back to Standard on 2026-11-29, and nothing said what wrote it.
        changes = _changed_settings(before, saved)
        if changes:
            events.emit("user_settings_changed", {"changes": changes}, actor=who)
        return saved

    def sysadmin_defaults() -> tuple[dict, Any]:
        """The sysadmin's planning configuration and the most one task may spend: what a user's own values are
        held to."""
        return config_store.current_document("planning"), config_store.task_spend_ceiling()

    @app.get("/v1/me/defaults")
    def my_defaults(who: str = Depends(operator)) -> dict:
        """The sysadmin's defaults for what a user may override, for the Settings page to show beside each
        field: the planner's voice, the spend limit of a task of each size, the planning spend limits, and the
        most one task may spend."""
        from meta_harness.planner import voice as planner_voice

        planning_document, ceiling = sysadmin_defaults()
        policy = config_store.current_document("task_policy")
        return {
            "voice": planner_voice.of(planning_document),
            "budgets": {size: str(v) for size, v in (policy.get("max_usd_by_size") or {}).items()},
            "planning": {
                **({"max_usd": str(planning_document["max_usd"])} if "max_usd" in planning_document else {}),
                # The limit in force: a configuration that names none still has one (planning_spend.limit).
                "max_unasked_usd": f"{planning_spend.limit(planning_document):.2f}",
            },
            # How many tasks one issue may become (split_rule.py), shown with the rule beside it.
            "max_split_parts": split_rule.max_parts(planning_document),
            "max_new_tasks": later_work.most(planning_document),
            "max_task_usd": f"{ceiling:.2f}",
            # The levels of autonomy the sysadmin offers, least to most: the only ones a goal may take.
            "autonomy_modes": kinds.autonomy_modes(policy),
            # Each kind of task with the models that run it, and every model a user may pick for one.
            "tiers": [
                {"name": name, "models": models}
                for name, models in overrides.tier_models(config_store.current_document("tiers")).items()
            ],
            "models": overrides.allowed_models(config_store.current_document("tiers")),
            # The registry's checks and deploy check for each repo it lists.
            "repos": {
                name: {"default_checks": repo.default_checks, "deploy_check": repo.deploy_check}
                for name, repo in repos.registry().items()
            },
        }

    @app.get("/v1/repos/{owner}/{name}/checks")
    async def repo_checks(owner: str, name: str, who: str = Depends(operator)) -> dict:
        """The names of the checks on the newest commit of the repo's default branch: what a setting that names
        one of them (a repo's deploy check) is picked from. 502, saying why, when the code host cannot be read."""
        # Only a repo the caller may read: this once answered for any repo the GitHub App is installed on.
        repo = (await readable([f"{owner}/{name}"], who))[0]
        with inbound.reading(f"{repo}'s checks", "Type the check's name instead"):
            names = await code_hosts.of().check_names(repo)
        return {"repo": repo, "checks": names}

    @app.get("/v1/repos/available", dependencies=[Depends(auth.admin_only)])
    async def available_repos(who: str = Depends(operator)) -> dict:
        """The repos the deployment's GitHub Apps are installed on and the registry does not list yet, and where
        to install an app on more."""
        try:
            installed = await apps.installed()
        except Exception as err:  # noqa: BLE001 - say why; the page still lists the registry
            whose = "your GitHub repos" if isinstance(apps, github_app.PersonLogin) else "the GitHub Apps' repos"
            raise errors.OutsideError(f"could not list {whose}: {err}. Reload the page to try again") from err
        registered = {name.lower() for name in repos.registry()}
        return {
            "repos": sorted(
                (
                    {"name": r["name"], "private": r["private"]}
                    for r in installed
                    if r["name"].lower() not in registered
                ),
                key=lambda r: r["name"].lower(),
            ),
            "install_urls": sorted({r["install_url"] for r in installed} - {""}),
            "as_person": isinstance(apps, github_app.PersonLogin),
        }

    def starts_with(scheme: str, spec: Any, site: dict | None, who: str) -> dict[str, str]:
        """What a new goal of this user's starts with for a tracker: the tracker's own default, under what the
        user chose for themselves (their Jira project). A choice the tracker no longer takes is left out: a
        project the sysadmin stopped listing falls back to the default."""
        defaults = spec.goal_defaults(site)
        with app.state.pool.connection() as conn:
            mine = settings.read(conn, who).planner.tracker_settings.get(scheme) or {}
        # Their own account is not among these: New goal starts with it only where the tracker can assign it, and
        # a goal that names no assignee uses its owner's (assignees.person_for).
        asked = {setting.name for setting in spec.goal_settings} - {ASSIGNEE}
        chosen = {name: value for name, value in mine.items() if name in asked and value}
        if chosen and spec.check_goal({**defaults, **chosen}, site):
            return defaults
        return {**defaults, **chosen}

    @app.get("/v1/trackers")
    def list_trackers(who: str = Depends(operator)) -> dict:
        """Every tracker the meta-harness supports, as its adapter describes it: its settings, for the console's
        form; whether it is set up and signed in; and where its issues are read, for a link to one. `default` is
        the tracker a new goal uses when it names none."""
        document = tracker_registry.document()
        set_up = document.get("trackers") or {}
        found = []
        own = tracker_registry.OWN
        for scheme, spec in [*tracker_registry.SUPPORTED.items(), (own.scheme, own)]:
            adapter = tracker.adapter(scheme) if hasattr(tracker, "adapter") else None
            missing = [name for name in spec.credentials if not environment.by_name(name)]
            found.append(
                {
                    "scheme": scheme,
                    "title": spec.title,
                    "description": spec.description,
                    "settings": [asdict(setting) for setting in spec.settings],
                    # What a goal that uses it says besides its repos, for the New goal form.
                    "goal_settings": [asdict(setting) for setting in spec.goal_settings],
                    # What a new goal starts with for them, from the tracker's settings: Jira's default project.
                    # The signed-in user's own choice comes first: their Jira project.
                    "goal_defaults": starts_with(scheme, spec, set_up.get(scheme), who) if scheme in set_up else {},
                    "credentials": spec.credentials,
                    # The meta-harness's own tracker has nothing to set up: it is the choice of no tracker.
                    "configured": scheme in set_up or spec is own,
                    "built_in": spec is own,
                    # Signed in: every secret its sign-in needs is in the planner's environment.
                    "signed_in": not missing,
                    "missing_credentials": missing,
                    "writes_progress": spec.writes_progress,
                    # The start of an issue's address, when the tracker's issues have one place: the console
                    # adds the issue's key. Null for a tracker whose address depends on the repo.
                    "issue_url_prefix": getattr(adapter, "issue_url_prefix", lambda: None)(),
                }
            )
        return {"default": tracker_registry.default(), "trackers": found}

    @app.get("/v1/trackers/{scheme}/choices/{setting}")
    async def tracker_choices(scheme: str, setting: str, request: Request, who: str = Depends(operator)) -> dict:
        """What the console offers for one of a tracker's settings, as value and label, so a name is picked and
        not typed. The query says what the setting belongs to, which the adapter reads: Jira's `projects` (every
        project of the site) and `project` (the listed ones, for a goal) take none; its `issue_type` and
        `statuses` take `project`, and list that project's own. Empty for a setting with nothing to list. 422
        when the tracker is not set up, 502 when it cannot be read, each saying why. For `assignee`, `suggested`
        is the one person with the asker's email, for them to confirm, and `mine` who they are in this tracker
        (assignees.account_of); each is "" when there is none."""
        adapter = tracker_named(scheme)
        if not hasattr(adapter, "choices"):
            return {"choices": []}
        found = await adapter.choices(setting, dict(request.query_params))
        if setting != ASSIGNEE:
            return {"choices": found}
        mine = await asyncio.to_thread(assignees.account_of, who, scheme)
        return {"choices": found, "suggested": assignees.suggested(found, who), "mine": mine}

    @app.get("/v1/labels")
    async def labels(
        repo: str | None = None,
        tracker: str | None = None,
        settings: str | None = None,
        who: str = Depends(operator),
    ) -> dict:
        """Every label on the open issues of the registered repos, or of one, with its issue counts and how many an
        open goal holds. tracker: which tracker's issues, the default's when left out; settings: what that
        tracker asks of a goal, as JSON (for Jira, {"project": "PROJ"})."""
        names = await readable([repo] if repo else [], who)
        source = bound_tracker(tracker, names, goal_settings(settings))
        if open_labels := getattr(source, "open_labels", None):
            # A tracker that keeps its project's labels (Jira): no issue is read in full for them.
            found = await open_labels()

            def counted() -> list[dict]:
                made = epics.among([ref for ref, _ in found])
                kept = [(ref, labels) for ref, labels in found if ref not in made]
                return drafting.count_project_labels(kept, holding([ref for ref, _ in kept]))

            return {"repos": names, "labels": await asyncio.to_thread(counted)}
        issues = await open_issues(names, None, tracker, goal_settings(settings))
        held = await asyncio.to_thread(holding, [i.ref for found in issues.values() for i in found])
        return {"repos": names, "labels": drafting.count_labels(issues, held)}

    @app.get("/v1/repos/{owner}/{name}/issues")
    async def repo_issues(
        owner: str,
        name: str,
        label: str | None = Query(default=None, min_length=1),
        q: str | None = None,
        cursor: int = Query(0, ge=0),
        limit: int = Query(100, ge=1, le=500),
        tracker: str | None = None,
        settings: str | None = None,
        who: str = Depends(operator),
    ):
        """A registered repo's open issues, with the label if given and the text q in their titles if given,
        newest first, a page at a time from cursor. Each names the open goal that holds it, if any. tracker:
        which tracker's issues; the default's when left out."""
        [repo] = await readable([f"{owner}/{name}"], who)
        issues = (await open_issues([repo], label, tracker, goal_settings(settings)))[repo]
        if q:
            issues = [i for i in issues if q.lower() in i.title.lower()]
        issues = sorted(issues, key=lambda i: i.number, reverse=True)
        total = len(issues)
        issues = issues[cursor : cursor + limit]
        held = await asyncio.to_thread(holding, [i.ref for i in issues])
        return {
            "repo": repo,
            "label": label,
            "total": total,
            "next_cursor": cursor + limit if cursor + limit < total else None,
            "issues": [
                {
                    "ref": i.ref,
                    "number": i.number,
                    "title": i.title,
                    "labels": i.labels,
                    "updated_at": i.updated_at,
                    "held_by": held.get(i.ref),
                }
                for i in issues
            ],
        }

    @app.post("/v1/goals/scope-need")
    async def new_goal_needs(body: DraftIn, who: str = Depends(operator)) -> dict:
        """What the New goal page asks before the goal starts: the GitHub permission need, when an issue's Paths
        name a workflow file and the connection the goal will act as lacks the scope. Nothing is saved."""
        labels = list(dict.fromkeys([name.strip() for name in [*body.labels, body.label or ""] if name.strip()]))
        if not labels and not body.refs:
            return {"needs": []}
        missing = await asyncio.to_thread(needs.missing_scopes, {"acts_as": who})
        if github_user.WORKFLOW_SCOPE not in missing:
            return {"needs": []}
        names = await readable(body.repos, who)
        # Each ref is checked before any read, as a draft's are, and the refs it gives are the ones kept.
        scheme = getattr(tracker_named(body.tracker), "scheme", "") or None
        picked = [r for r, _ in checked_refs(body.refs, names, scheme, body.tracker_settings)] if body.refs else []
        by_ref: dict[str, Any] = {}
        for name in labels:
            for found in (await open_issues(names, name, body.tracker, body.tracker_settings)).values():
                by_ref.update({i.ref: i for i in found})
        if picked:
            if not labels:
                source = bound_tracker(body.tracker, names, body.tracker_settings)
                for ref in picked:
                    by_ref[ref] = await source.read(ref)
            by_ref = {ref: i for ref, i in by_ref.items() if ref in set(picked)}
        return {"needs": actions.for_new_goal({ref: list(i.paths) for ref, i in by_ref.items()}, missing, who)}

    @app.post("/v1/goals/title")
    async def title_from(body: TitleIn, who: str = Depends(operator)) -> dict:
        """The title a goal with this description would get, saved nowhere: the New goal page shows it as the
        page's title before the goal is saved, as the title the goal is then created with."""
        try:
            with spend.recorded_on("goal_titled"):
                titled = await name(body.statement)
        except Exception as err:  # noqa: BLE001 - the model is the caller's 502
            raise errors.OutsideError(
                f"no title could be written ({err}). Type one with the pencil, or save without"
            ) from err
        # What the title cost is recorded, as a saved goal's is: of no goal yet, so it counts as planning.
        events.emit(
            "goal_titled",
            {"goal_id": "", "title": titled.title, "model": titled.model, "usd_cost": titled.usd_cost},
            actor=who,
        )
        return {"title": titled.title}

    @app.post("/v1/goals/draft")
    async def draft_goal(body: DraftIn, who: str = Depends(operator)) -> dict:
        """A goal drafted by a model from the open issues of one label or of several. Nothing is saved: the
        operator edits it first. A goal takes one label, so a draft from several comes back with `label` null
        and the issues it read in `refs`, for the goal to hold as picked issues."""
        labels = list(dict.fromkeys([name.strip() for name in [*body.labels, body.label or ""] if name.strip()]))
        if not labels and not body.refs:
            raise errors.YoursToFix(
                "name the label to draft from, in label or labels, or the issues picked by hand, in refs"
            )
        names = await readable(body.repos, who)
        # Each ref is one of the goal's repos' or of the sysadmin's Jira projects, checked before any read.
        scheme = getattr(tracker_named(body.tracker), "scheme", "") or None
        picked = [r for r, _ in checked_refs(body.refs, names, scheme, body.tracker_settings)] if body.refs else []
        by_ref: dict[str, Any] = {}
        for name in labels:
            for found in (await open_issues(names, name, body.tracker, body.tracker_settings)).values():
                by_ref.update({i.ref: i for i in found if i.ref not in by_ref})
        # Issues picked by hand, with no label: each is read from its tracker.
        if not labels:
            source = bound_tracker(body.tracker, names, body.tracker_settings)
            for ref in picked:
                by_ref[ref] = await source.read(ref)
        issues = list(by_ref.values())
        # What the model is told the label is, and what the draft is recorded under.
        said = ", ".join(labels) or "the issues picked by hand"
        if picked:
            # The refs as checked, spelled as the registry spells their repo: a ref typed in other case is kept.
            wanted = set(picked)
            issues = [i for i in issues if i.ref in wanted]
        with spend.recorded_on("goal_drafted"):
            drafted = await draft(said, issues)
        events.emit(
            "goal_drafted",
            {
                "label": said,
                "repos": names,
                "issues": len(issues),
                "model": drafted.model,
                "usd_cost": drafted.usd_cost,
            },
            actor=who,
        )
        return {
            **asdict(drafted),
            "label": labels[0] if len(labels) == 1 else None,
            "labels": labels,
            "repos": names,
            "refs": [i.ref for i in issues],
        }

    async def loaded_spec(body: GoalIn, scheme: str | None, names: list[str]) -> tuple[str, str] | None:
        """The goal's specification as (name, text), or None when it has none. One given as an issue is read
        from the goal's tracker, and that issue becomes the goal's parent where the tracker has parents, so
        the plan's tasks are created under it and no second epic is made. 422 says what is wrong and what to
        send."""
        spec = body.spec
        if spec is None:
            return None
        if (spec.text is None) == (spec.ref is None):
            raise errors.YoursToFix(
                "a specification is its text, with a name, or an issue's ref such as jira:PROJ-12: send one of the two"
            )
        if spec.text is not None:
            if not spec.name:
                raise errors.YoursToFix("a specification sent as text needs a name: its file name will do")
            return spec.name.strip(), spec.text
        # The issue is one of the goal's own: of its Jira project, or of a repo it names. Any other was read
        # with the deployment's account and saved as the goal's specification, whoever could see it.
        checked_refs([str(spec.ref)], names, scheme, body.tracker_settings)
        reader = ref_rule.reader(tracker, bound_tracker, scheme, names, body.tracker_settings)
        try:
            issue = await reader.read(spec.ref)
        except (TrackerError, ValueError) as err:
            raise errors.YoursToFix(
                f"the specification {spec.ref} could not be read: {err}. Name an issue of the goal's tracker "
                "by its ref, such as jira:PROJ-12, or load the specification as a file"
            ) from err
        if not (issue.body or "").strip():
            raise errors.YoursToFix(
                f"{spec.ref} has no description to plan from: write the specification there, or load it as a file"
            )
        # The issue is where the plan's tasks go, unless the goal names another parent, when its tracker takes one.
        under = {"parent": issue.ref, **body.tracker_settings}
        registered = tracker_registry.spec(scheme or "")
        if registered and not registered.check_goal(dict(under)):
            body.tracker_settings = under
        return f"{spec.name or splits.short(issue.ref) + ': ' + issue.title}"[:200], issue.body[: specs.MAX_CHARS]

    def goal_source(body: GoalIn, assigned: bool) -> list[str]:
        """What the goal is created from, as the page names it. A spec or a prompt stands in for the label, which
        the plan's issues share. The prompt's text is never kept."""
        found: list[str] = []
        if body.spec is not None:
            found.append(splits.short(body.spec.ref) if body.spec.ref else (body.spec.name or "").strip())
        elif body.modality in store.PLANNED_MODALITIES:
            found.append("prompt")
        elif body.label:
            found.append(body.label)
        if body.refs:
            found.append("picked issues")
        if assigned:
            found.append("assigned issues")
        return list(dict.fromkeys(f for f in found if f))

    def mode_allowed(mode: str | None) -> None:
        """Refuses a level of autonomy the sysadmin does not offer (the task policy's autonomy_modes)."""
        offered = kinds.autonomy_modes(config_store.current_document("task_policy"))
        if mode is not None and mode not in offered:
            raise errors.YoursToFix(
                f"{mode} is not a level this deployment offers. Pick one of {', '.join(offered)}, or have a "
                "sysadmin allow it under Configuration, Task policy"
            )

    async def repos_may_be_left_out(body: GoalIn) -> None:
        """Refuses a goal with no repos unless a console user with their own GitHub access plans it from its
        description or from a specification sent as text: then Muxxy picks the repos as it saves the goal. A
        label is refused too: it takes the issues that carry it in the goal's repos, which the pick never sees.
        So the checks the route runs before the pick read no repo name."""
        own_access = owners.asking() is not None and github_user.settings() is not None
        from_text = body.modality in store.PLANNED_MODALITIES or (body.spec is not None and body.spec.text is not None)
        by_ref = body.refs or (body.spec is not None and body.spec.ref is not None)
        if not (own_access and from_text) or by_ref or body.label:
            raise errors.YoursToFix(
                "Pick its repos: a goal that takes issues by label or by key, or plans from a specification issue, "
                "needs them."
            )

    async def picked_for(body: GoalIn, who: str) -> dict[str, str]:
        """The repos Muxxy picks for a goal not saved yet, with their reasons. Refuses with why when the pick
        fails or finds none, so no goal is saved without a repo."""
        goal = {"title": body.title, "statement": body.statement, "owner": who}
        text = body.spec.text if body.spec is not None else None
        try:
            picked = await repo_pick.pick(goal, spec_text=text or "", request=work.current())
        except planning.PlanError as err:
            raise errors.YoursToFix(str(err)) from err
        if not picked:
            raise errors.YoursToFix(
                "Muxxy found no repo this goal needs among the repos you can push to. Pick your repos."
            )
        return picked

    @app.post("/v1/goals", status_code=201)
    async def create(body: GoalIn, who: str = Depends(operator)) -> dict:
        # The level the goal ends at, however it was named: auto_merge alone means full.
        mode_allowed(body.autonomy or ("full" if body.auto_merge else None))

        def check_wait() -> None:
            with app.state.pool.connection() as conn:
                start_after.check(conn, body.start_after, body.start)

        await asyncio.to_thread(check_wait)
        if body.follows:
            # A goal the person cannot read is, to them, no goal: this refuses it as a missing one.
            await asyncio.to_thread(load, body.follows)
        # A watching goal's repos are the ones its issues are in, which it gains as they come.
        picks_repos = not body.repos and body.watch is None
        if picks_repos:
            await repos_may_be_left_out(body)
        names = await goal_repos(body.repos, who)
        # A console user's own keys pay for their goal's model calls: with none set, the goal could not run.
        if owners.asking() is not None and await asyncio.to_thread(user_keys_api.standing, who) == user_keys_api.NONE:
            raise errors.NotNow(
                f"add a model key first: your keys pay for the goal's model calls. {user_keys_api.ADD_A_KEY}"
            )
        # A goal with a specification is planned from it, whatever else it takes in. Every goal is planned before
        # its work starts (goals.make); this one plans its issues from its own words.
        from_text = body.modality in store.PLANNED_MODALITIES or body.spec is not None
        if body.watch is not None:
            watch.refuse_new(body.label, body.max_usd, from_text, bool(body.plan_only))
            # Its words come from its label: other words the person sent are refused, never dropped.
            watch.refuse_text(str(body.label), body.title, body.statement)
        # A goal that plans its own issues needs neither: its plan's issues get a label of the goal's own. Nor
        # does one that takes the issues assigned to the meta-harness in its tracker.
        chosen_tracker = body.tracker or tracker_registry.default()
        spec = tracker_registry.spec(chosen_tracker)
        if spec:
            # What the goal does not say starts as its creator's own choice, else the tracker's default: their
            # Jira project, else the site's default project.
            defaults = await asyncio.to_thread(
                starts_with, chosen_tracker, spec, tracker_registry.settings(chosen_tracker), who
            )
            body.tracker_settings = {**defaults, **body.tracker_settings}
        assigned = bool(spec and spec.takes_assigned(body.tracker_settings))
        if chosen_tracker == tracker_registry.OWN.scheme and not from_text:
            raise errors.YoursToFix(
                "a goal with no issue tracker has no issues to start from, so it has to be planned from its "
                "description. Choose to plan it from the description, or choose a tracker for the goal"
            )
        if not body.label and not body.refs and not from_text and not assigned:
            raise errors.YoursToFix(
                "a goal needs issues to work on: give it a label, or pick the issues yourself. Where its "
                "tracker supports it, the goal can also take the issues assigned to Muxxy"
            )
        if why := parallel_reason(body.max_parallel):
            raise errors.YoursToFix(why)
        watched: dict | None = None
        if body.watch is not None:
            watched = watch.new(await goal_repos(body.watch.repos, who))
        # One tracker for all the goal's issues: the one it names, else the default, fixed from here on.
        scheme = getattr(tracker_named(body.tracker), "scheme", "") or None
        # What the tracker asks of a goal is checked before the goal exists: a Jira goal names its project.
        bound_tracker(scheme, names, body.tracker_settings)
        loaded = await loaded_spec(body, scheme, names)
        pairs = checked_refs(body.refs, names, scheme, body.tracker_settings)
        if watched is not None:
            body.title, body.statement = watch.title(str(body.label)), watch.statement(str(body.label))
        fields = {
            **body.model_dump(exclude={"refs", "autonomy", "spec", "adversarial_review", "follows", "watch"}),
            "watch": watched,
            # full is auto_merge on, whichever of the two the caller sent.
            "auto_merge": body.auto_merge if body.autonomy is None else body.autonomy in store.MERGES_ITSELF,
            "tracker": scheme,
            "tracker_settings": body.tracker_settings or None,
            "source": goal_source(body, assigned),
            "plan_only": bool(body.plan_only),
        }
        new = store.NewGoal(**{**fields, "repos": names})
        store.check_new(new)
        # The paid pick runs last, once every check that costs nothing has passed: a refused request pays for no
        # model call. A goal whose repos Muxxy picks names no repo before it (repos_may_be_left_out).
        reasons: dict[str, str] | None = None
        if picks_repos:
            reasons = await picked_for(body, who)
            new = dataclasses.replace(new, repos=list(reasons))
        # An issue an open goal holds is left out, so the rest of the goal is saved; said says so.
        said: list[str] = []

        def save() -> tuple[dict, list[str], tuple[int, dict] | None]:
            """Saves the goal in one transaction: the goal, its level, its issues and its spec are saved together
            or not at all, so a save refused for any of them leaves no goal behind (the pool's connections commit
            each statement). Run with asyncio.to_thread: a watching goal's save may wait on its label's lock, and
            that wait holds up no other request. Returns the goal, the issues another goal held, and for a
            watching goal its plan's version and the fields its start changed."""
            with app.state.pool.connection() as conn, conn.transaction():
                if watched is not None:
                    # First, so the label stays locked until the goal is saved: a second goal for it waits, then
                    # sees this.
                    taken = {"label": body.label, "tracker": scheme, "tracker_settings": body.tracker_settings}
                    watch.refuse_taken(conn, {**taken, "watch": watched}, who)
                goal, held = goals.make(conn, who, new, pairs, autonomy=body.autonomy, said=said)
                if reasons:
                    goal, _ = store.update(conn, goal["id"], repo_reasons=reasons)
                if loaded is not None:
                    specs.save(conn, goal["id"], loaded[0], loaded[1], who)
                if from_text and not goal["label"]:
                    goal, _ = store.update(conn, goal["id"], label=planning.goal_label(goal))
                if watched is None:
                    return goal, held, None
                # Active at once, with an empty plan its creator approved: no planning run until an issue comes.
                goal, version, moved = watch.start(conn, goal, who)
                return goal, held, (version, moved)

        goal, held, started = await asyncio.to_thread(save)
        # A goal acts as the operator who created it, once they have connected GitHub: its work on GitHub then
        # uses their access. With no connection it uses the GitHub App, as before.
        if await asyncio.to_thread(acting.connected, who):
            await asyncio.to_thread(acting.set_for, goal["id"], who)
            goal["acts_as"] = who
        reviewed = body.adversarial_review
        if reviewed is None:
            reviewed = await asyncio.to_thread(saved_review, who)
        if reviewed:
            await asyncio.to_thread(plan_review.set_enabled, goal["id"], True)
            goal["adversarial_review"] = True
        if body.follows:
            # Before its planning task starts, which reads the record of the goal it continues.
            await asyncio.to_thread(follow_on.record_link, goal["id"], body.follows)
        goals.announce(events, goal, held, who)
        if started is not None:
            watch.announce_start(events, goal, *started, who)
            # The open issues that already have its label join now.
            look_at_once(goal)
        if goal["status"] == "planning":
            # Before the answer goes back, so the goal it shows already names its planning task.
            await plan_one(goal, who)
            goal = await asyncio.to_thread(load, goal["id"])
        if not goal["title"]:
            passes.once("titling of a goal", title_one(goal))
        # What happened to the issues another goal had, for the console to say once the goal is saved.
        return {**goal, "said": said}

    @app.get("/v1/goals")
    def list_goals(
        status: str | None = None,
        limit: int = Query(100, ge=1, le=1000),
        offset: int = Query(0, ge=0),
        who: str = Depends(operator),
    ) -> dict:
        with app.state.pool.connection() as conn:
            goals, total = store.page_goals(conn, status.split(",") if status else None, limit, offset)
        return {"goals": rows(goals), "total": total, "offset": offset, "limit": limit}

    def rows(goals: list[dict]) -> list[dict]:
        """Each goal as every page shows it, from its stored row. The goal list and a goal's own read both serve
        this and nothing else builds it, so a page that reads one goal can put its row into every list that
        holds the goal."""
        standings(goals)
        # What each goal has cost, the same total as its Spend section; unknown, with why, when unreadable.
        goal_costs.give(goals, *app.state.goal_costs.get())
        # What a person may do to each goal, and how it stands against its budget (goal_moves.py).
        goal_moves.give(goals)
        # Whether the page shows the goal's plan (plan_pass.planning).
        plan_pass.give(goals)
        return goals

    def standings(goals: list[dict]) -> None:
        """Give each goal its `standing`: whether it is moving, held, or waits on an operator, from where its
        tasks stand in the supervisor's record. One read of the open tasks serves every goal asked for, and
        one goal asked for alone reads its own tasks only. A Task API that does not answer leaves the standing
        out: the goal is still shown."""
        wanted = [goal for goal in goals if goal["status"] not in ("met", "canceled")]
        for goal in goals:
            goal["standing"] = goal_standing(goal["status"], []) if goal not in wanted else None
        if not wanted:
            return
        try:
            found = cost_facts.every_task(tasks, wanted[0]["id"] if len(wanted) == 1 else None, list(OPEN_STATUSES))
        except Exception as err:  # noqa: BLE001 - a goal's page does not fail for want of its standing
            log.warning("could not read the tasks for the goals' standings: %s", err, extra={"problem": "outside"})
            return
        by_goal: dict[str, list[dict]] = {}
        for task in found:
            by_goal.setdefault(task.get("goal_id") or "", []).append(task)
        with app.state.pool.connection() as conn:
            for goal in wanted:
                refused = sum(
                    1 for link in store.links(conn, goal["id"]) if link["refused_reason"] and link["state"] == "open"
                )
                of_goal = by_goal.get(goal["id"], [])
                # Whether its plan waits on the operator comes from the one list of what does (needs.py), so
                # the goal's badge and the Overview's Needs you say the same.
                waits = plan_pass.planning(goal) and needs.plan_waits(needs.of_goal(goal, of_goal))
                goal["standing"] = goal_standing(goal["status"], of_goal, refused, plan_waits=waits)

    # For each goal no sweep covers: when its issues' states were last read from the tracker, and whether
    # every one could be read.
    checked: dict[str, tuple[float, str, bool]] = {}

    async def current_states(goal: dict) -> dict:
        """For a goal no sweep covers, read its open issues' states from the tracker, at most once every
        STATE_CHECK_SECONDS, so its page never shows the state its last sweep saw as today's. Returns when
        the states were last read and whether every one could be; nothing for a swept goal, whose sweep
        keeps them."""
        if goal["status"] in SWEPT_STATUSES:
            return {"states_checked_at": None, "states_complete": True}
        now = asyncio.get_running_loop().time()
        last = checked.get(goal["id"])
        if last is None or now - last[0] >= STATE_CHECK_SECONDS:
            errors = await refresh_states(goal, tracker, events)
            for error in errors:
                log.warning(
                    "goal %s: could not read an issue's state: %s", goal["id"], error, extra={"problem": "outside"}
                )
            last = (now, datetime.now(UTC).isoformat(), not errors)
            checked[goal["id"]] = last
        return {"states_checked_at": last[1], "states_complete": last[2]}

    @app.get("/v1/goals/{goal_id}")
    async def read(goal_id: str, who: str = Depends(operator)) -> dict:
        return await served(goal_id)

    async def served(goal_id: str) -> dict:
        """The goal as its own read serves it: its row as every list shows it (`rows`), and what only its page
        shows. GET /v1/goals/{id} answers this, and so does each send that changes the goal, so the console puts
        the answer into every list that holds the goal with no second read. Nothing else builds it."""
        goal = await asyncio.to_thread(load, goal_id)
        goal.update(await current_states(goal))

        def links() -> list[dict]:
            with app.state.pool.connection() as conn:
                return store.links(conn, goal_id)

        goal["issues"] = await asyncio.to_thread(links)
        goal["changes"] = await asyncio.to_thread(goal_changes.changes_of, goal_id)

        def waits() -> list[dict]:
            with app.state.pool.connection() as conn:
                return start_after.standing(conn, goal)

        # The goals it waits for, each with its title and status, and the issues it takes when they end.
        goal["waits_for"] = await asyncio.to_thread(waits)
        goal["start_after_pending"] = [ref for ref, _ in goal.get("start_after_refs") or []]

        def spec() -> dict | None:
            with app.state.pool.connection() as conn:
                return specs.summary(conn, goal_id)

        # The specification the goal was created with, by name and length: GET /v1/goals/{id}/spec has its text.
        goal["spec"] = await asyncio.to_thread(spec)
        # When the planner last swept the goal, and what that sweep could not do: empty when it did all of it.
        goal["sweep"] = app.state.sweeps.get(goal_id)
        # What the page says of the tasks and issues it waits for, with the time of the next sweep.
        goal["awaited"] = said.awaited(
            (goal["sweep"] or {}).get("at"),
            interval,
            planning=plan_pass.planning(goal),
            plan_only=bool(goal.get("plan_only")),
            approves_itself=goal.get("autonomy") == yolo.YOLO,
        )
        # The row every list shows for the goal: how it stands, what it has cost, what a person may do to it.
        await asyncio.to_thread(rows, [goal])
        # How long the goal has run, worked out from its records so every open page agrees (running_time.py).
        await asyncio.to_thread(running_time.give, goal, events.read)  # pyright: ignore[reportAttributeAccessIssue]
        # What the goal watches, with when it last took issues in, and which.
        goal["watch"] = await asyncio.to_thread(watch.served, goal, events.read)  # pyright: ignore[reportAttributeAccessIssue]
        if owners.for_sysadmin(goal):
            # The problem a sysadmin goal fixes, shown above its board so its reason is in view.
            def problem() -> dict | None:
                with app.state.pool.connection() as conn:
                    return health_goals.problem_for(conn, goal)

            goal["health_problem"] = await asyncio.to_thread(problem)
        return goal

    @app.get("/v1/goals/{goal_id}/updates")
    async def goal_updates(goal_id: str, who: str = Depends(operator)) -> dict:
        """The planner's updates on the goal, newest first, whether it writes them, why the latest could
        not be written when it could not, and where a planning goal's plan stands now."""
        goal = await asyncio.to_thread(load, goal_id)
        # An update is a model's words about the goal as it stood when written. Once the goal has moved (a plan
        # approved, a goal canceled, a task merged), those words are about a goal that is gone: the page is told
        # so at once, and the planner writes the new one now, not at its next pass.
        moved = False
        # A goal that only planned gets one update after its approval, which says Build this plan starts it.
        planned = goal_moves.planned_only(goal)
        if updates.settings()["enabled"] and (goal["status"] not in ("met", "canceled", "paused") or planned):
            try:
                moved = await updates.stale(goal, tasks, events)
            except Exception as err:  # noqa: BLE001 - the page still shows the last update, as written
                # updates.stale reads the event, task and tracker services, which are most often what failed.
                log.error(
                    "goal %s: could not tell whether its update is current: %s",
                    goal_id,
                    err,
                    extra={"problem": "outside"},
                )
        # A goal that has had all the updates the configuration allows gets no more: trying again on every read
        # of the page only logged the same refusal every 15 seconds (2026-12-02). A raised limit lets it write.
        capped = await asyncio.to_thread(updates.at_cap, goal_id)
        if moved and goal_id not in app.state.updates_writing and not capped:
            app.state.updates_writing.add(goal_id)

            async def rewrite() -> None:
                try:
                    await updates.write(goal, tasks, events, update_writer, asked=True)
                    app.state.update_errors.pop(goal_id, None)
                except updates.UpdateLimitReached as err:
                    log.warning(
                        "goal %s: its update was not written after the goal moved: %s",
                        goal_id,
                        err,
                        extra={"problem": "setup", "fix_at": "config:planning"},
                    )
                    app.state.update_errors[goal_id] = str(err)
                except updates.UpdateError as err:
                    log.error(
                        "goal %s: its update could not be written after the goal moved: %s",
                        goal_id,
                        err,
                        extra={"problem": "outside"},
                    )
                    app.state.update_errors[goal_id] = str(err)
                finally:
                    app.state.updates_writing.discard(goal_id)

            task = passes.once("rewrite of a goal's update", rewrite())
            app.state.update_tasks.add(task)
            task.add_done_callback(app.state.update_tasks.discard)
        written = await asyncio.to_thread(updates.latest, goal_id)
        standing = await asyncio.to_thread(updates.plan_standing, goal)
        most = int(updates.settings()["max_per_goal"])
        says = plain_words.updates_served(
            {
                "then": (written[0].get("plan_version") if written else None),
                "now": (standing or {}).get("version"),
                "most": most,
            }
        )
        if planned:
            # The panel's note under an update from before the approval names the step that is left.
            says["paused"] = says["planned"]
        return {
            # True: the goal has moved since the latest update, which is shown as the one before, not as now.
            "stale": moved,
            "updates": written,
            # Where the plan stands now: an update written about a version since replaced asks nothing.
            "plan": standing,
            # The goal has had every update the configuration allows: no more is written, and the panel says so
            # in place of saying one is on its way.
            "capped": bool(written) and int(written[0].get("number") or 0) >= most,
            # A paused goal gets no update: the panel says its latest one is from before the pause. One that only
            # planned gets one after its approval, unless it has had its share of updates.
            "paused": goal["status"] == "paused" and bool(written) and (not planned or capped),
            # The panel's own sentences about its updates, as the server says them (said.py UPDATES).
            "says": says,
            # What the goal needs now, from the one list every page reads: the panel's rows and buttons.
            "needs": (await asyncio.to_thread(needs.by_id, goal_id, tasks))[1]
            if goal["status"] not in ("met", "canceled")
            else [],
            "enabled": bool(updates.settings()["enabled"]),
            "error": app.state.update_errors.get(goal_id),
        }

    @app.post("/v1/goals/{goal_id}/updates")
    async def ask_for_update(goal_id: str, who: str = Depends(operator)) -> dict:
        """Has the planner write an update now, whether or not anything has changed since its last."""
        goal = await asyncio.to_thread(load, goal_id)
        if not updates.settings()["enabled"]:
            raise errors.NotNow(
                "the planner's updates are off: turn them on in Configuration, Planning, then ask again"
            )
        try:
            written = await updates.write(goal, tasks, events, update_writer, asked=True)
        except updates.UpdateError as err:
            log.error(
                "goal %s: the update an operator asked for could not be written: %s",
                goal_id,
                err,
                extra={"problem": "outside"},
            )
            raise errors.OutsideError(f"the update could not be written: {err}. Ask again") from err
        app.state.update_errors.pop(goal_id, None)
        return {"update": written}

    @app.get("/v1/goals/{goal_id}/issues")
    async def goal_issues(goal_id: str, who: str = Depends(operator)) -> dict:
        """Each of the goal's issues with its task's status, pull request URL, pull request state and checks,
        the goal's status, and for a goal no sweep covers, when its issues' states were read from the tracker.
        Each held issue Muxxy splits itself says so (muxxy_split, auto_split.mark).

        The task's facts come from the Task API and the events recorded on it, never from the task
        service's tables.
        """
        goal = await asyncio.to_thread(load, goal_id)
        states = await current_states(goal)
        shown = await asyncio.to_thread(issues_view, goal_id, goal)
        await read_missing_titles(goal, shown)
        # Whether Muxxy is splitting each held issue itself, so its card hides Split and Run anyway.
        await asyncio.to_thread(auto_split.mark, goal, shown)
        return {"goal_id": goal_id, "goal_status": goal["status"], **states, "issues": shown}

    @app.get("/v1/goals/{goal_id}/cancel-effects")
    def goal_cancel_effects(goal_id: str, who: str = Depends(operator)) -> dict:
        """What canceling the goal would do to each of its tasks, by the rule the cancel applies: the ids of
        those canceled, those stopped, and those left with a pull request open (goal_moves.cancel_effect)."""
        load(goal_id)
        with inbound.reading("the goal's tasks", "Open the dialog again to retry"):
            found = tasks.list(None, goal_id, None)
        return {"goal_id": goal_id, **goal_moves.cancel_effect(found)}

    async def read_missing_titles(goal: dict, shown: list[dict]) -> None:
        """Give a row with no task and no title the issue's title, read from its tracker and kept on the link,
        so a goal that started shows it before a sweep has read the issue. A failed read leaves the row as it was."""
        source = goal_tracker(tracker, goal)
        for row in shown:
            if row["title"] or row["task_id"]:
                continue
            try:
                issue = await source.read(row["ref"])
            except Exception as err:  # noqa: BLE001 - a title is a convenience: the page loads without it
                log.warning(
                    "goal %s: could not read the title of %s: %s",
                    goal["id"],
                    row["ref"],
                    err,
                    extra={"problem": "outside"},
                )
                continue
            row["title"] = issue.title[:300]
            await asyncio.to_thread(keep_link_title, row["ref"], row["title"])

    def keep_link_title(ref: str, title: str) -> None:
        """Keeps an issue's title on its link (store.set_link_title), for a route to run with asyncio.to_thread."""
        with app.state.pool.connection() as conn:
            store.set_link_title(conn, ref, title)

    def issues_view(goal_id: str, goal: dict | None = None) -> list[dict]:
        """The goal's issues with their tasks' facts and, given the goal, where each stands on its Board and
        what a person may do about it (board.place)."""
        with app.state.pool.connection() as conn:
            links = store.links(conn, goal_id)
        task_ids = [link["task_id"] for link in links if link["task_id"]]
        with inbound.reading("the goal's tasks", "Reload the page to try again"):
            found = tasks.list(None, goal_id, None) if task_ids else []
            known = {task["id"] for task in found}
            for task_id in task_ids:
                if task_id not in known:
                    found.append(tasks.get(task_id))
        with inbound.reading("the tasks' events", "Reload the page to try again"):
            recorded = progress.pull_request_events(events, task_ids) if task_ids else []
            # The issues whose failed task outgrew one run and that a person may split now.
            outgrown = auto_split.offers_split(links, found, events) if task_ids else set()
        rows = progress.issues_progress(links, found, recorded, outgrown)
        if goal is None:
            return rows
        try:
            # The goal's needs, from the one list (needs.py): what puts an issue in Needs attention.
            asked = needs.of_goal(goal, found) if goal["status"] not in ("met", "canceled") else []
        except Exception as err:  # noqa: BLE001 - the Board still shows, with nothing in Needs attention
            # The Board's own reads ran just before: what fails here is most often the needs' logic.
            log.warning(
                "goal %s: could not read what it needs, for its Board: %s", goal_id, err, extra={"problem": "defect"}
            )
            asked = []
        return board.place(goal, rows, found, asked)

    @app.get("/v1/goals/{goal_id}/spend")
    def goal_spend(goal_id: str, who: str = Depends(operator)) -> dict:
        """Where the goal's money went: each of its tasks with what its runs spent, in all and by kind of run
        (the task's own runs, reviews, fixes), most expensive first, and the goal's total against its budget."""
        from meta_harness.events import pages
        from meta_harness.tasks import spend

        goal = load(goal_id)
        with inbound.reading("the goal's tasks", "Reload the page to try again"):
            found = tasks.list(None, goal_id, None)
        rows = []
        for task in found:
            with inbound.reading("the tasks' events", "Reload the page to try again"):
                recorded = pages.every(events.read, task_id=task["id"], event_type=",".join(spend.SPEND_EVENT_TYPES))
            runs = spend.runs(recorded)
            rows.append(
                {
                    "task_id": task["id"],
                    "title": task.get("title"),
                    "status": task["status"],
                    # The one status every page shows for it (shown.py), as the Task API served it.
                    "shown": task.get("shown") or task["status"],
                    "external_ref": task.get("external_ref"),
                    **spend.totals(runs),
                }
            )
        rows.sort(key=lambda row: Decimal(row["usd"]), reverse=True)
        by_kind = {kind: str(sum((Decimal(r["by_kind"][kind]) for r in rows), Decimal(0))) for kind in spend.KINDS}
        total = str(sum((Decimal(r["usd"]) for r in rows), Decimal(0)))
        return {"goal_id": goal_id, "max_usd": goal["max_usd"], "usd": total, "by_kind": by_kind, "tasks": rows}

    @app.post("/v1/goals/{goal_id}/issues")
    async def add_issues(goal_id: str, body: RefsIn, who: str = Depends(operator)) -> dict:
        """Hold issues for the goal by ref. An active goal takes them in at once."""
        goal = await asyncio.to_thread(load, goal_id)
        if goal["status"] in ("met", "canceled"):
            raise errors.NotNow(f"the goal is {goal['status']}: reopen it first")
        said: list[str] = []
        added = await asyncio.to_thread(add, goal, who, body.refs, said)
        if added and goal["status"] == "active":
            passes.once("sweep of one goal", sweep_one(goal))
        # What happened to an issue another goal had, for the console to say.
        return {"goal_id": goal_id, "added": added, "said": said}

    def drop(goal_id: str, ref: str, force: bool, who: str) -> dict:
        """Remove an issue from the goal and cancel its live task, as `drop_issue` says. The route and the
        goal change save (goal_save.py) both call it."""
        load(goal_id)
        with app.state.pool.connection() as conn:
            link = store.link(conn, ref)
        if link is None or link["goal_id"] != goal_id or link.get("dropped"):
            raise errors.NotThere(f"{ref} is not one of this goal's issues. Reload the page to see the issues it has")
        ended = None
        if link["task_id"]:
            with inbound.reading("the issue's task", "Try again"):
                task = tasks.get(link["task_id"])
            live = task["status"] in shown.NOT_OVER
            if live and task.get("pr_url") and not force:
                raise errors.NotNow(
                    f"its task {task['id']} has pull request {task['pr_url']} open and waiting to merge. Removing the "
                    "issue cancels the task and leaves the pull request open. Reload the page, then remove "
                    "it again"
                )
            if live:
                try:
                    tasks.cancel(task["id"], f"its issue was removed from goal {goal_id}", who)
                except TaskApiError as err:
                    raise errors.OutsideError(f"could not cancel the issue's task: {err}. Try again") from err
                ended = task["id"]
        with app.state.pool.connection() as conn:
            store.drop_ref(conn, goal_id, ref)
        events.emit("issue_dropped", {"ref": ref, "goal_id": goal_id}, actor=who, tags={"goal_id": goal_id})
        return {"goal_id": goal_id, "dropped": ref, "task_canceled": ended}

    @app.delete("/v1/goals/{goal_id}/issues/{ref:path}")
    def drop_issue(goal_id: str, ref: str, force: bool = False, who: str = Depends(operator)) -> dict:
        """Remove an issue from the goal, whether or not it has a task yet.

        The goal holds the issue no longer: its sweep never takes it in again by its label, it does not
        count toward the goal being met, and another goal may take it. Nothing changes on the tracker. A
        task of the issue that has not ended is canceled: one queued or blocked at once, one running as a
        cancel stops it. A task with a pull request open has work done and waiting, so it is refused (409)
        unless `force` is set; with it the task is canceled and the pull request is left open for the
        operator. Adding the issue back by ref holds it again.
        """
        return drop(goal_id, ref, force, who)

    @app.get("/v1/activity")
    def pull_request_activity(days: int = Query(91, ge=1, le=366), who: str = Depends(operator)) -> dict:
        """Every pull request the meta-harness opened in the last days, and their repos by latest contribution,
        for the Repos page's Activity tab. Only repos in the registry are shown."""
        with inbound.reading("the tasks", "Reload the page to try again"):
            # Only the repos in Muxxy's registry (Repos, Settings): a task's repo may be one that was since
            # removed from it, or one a user reached with their own GitHub connection.
            listed = [t for t in cost_facts.every_task(tasks) if repos.get(str(t.get("repo") or ""))]
            return activity.activity(listed, events, days)

    @app.patch("/v1/goals/{goal_id}")
    async def patch(goal_id: str, body: GoalPatch, who: str = Depends(operator)) -> dict:
        """Change only the fields sent. A field that may be empty (label, max_usd, max_parallel, provenance) is
        cleared when sent as null; any other sent as null is left as it is. A change to the budget takes effect at
        once: the goal's standing is worked out again, and its tasks held for the budget look again. Answers the
        goal as its own read serves it."""
        fields = {k: v for k, v in body.model_dump().items() if v is not None}
        # Saved by plan_review, not store.update, so it leaves the fields `change` takes.
        review = fields.pop("adversarial_review", None)
        for clearable in ("label", "max_usd", "max_parallel", "provenance"):
            if clearable in body.model_fields_set:
                fields[clearable] = getattr(body, clearable)
        if "max_parallel" in fields and (why := parallel_reason(body.max_parallel)):
            raise errors.YoursToFix(why)
        # Turning merging on without naming a level moves the goal to full, so that is checked too.
        mode_allowed(fields.get("autonomy") or ("full" if fields.get("auto_merge") else None))
        # A bad budget is the request's fault (422), not a clash with the goal's state.
        store.check_budget(fields.get("budget_mode"), fields.get("budget_overage_percent"), fields.get("max_usd"))
        if "repos" in fields:
            fields["repos"] = await goal_repos(fields["repos"], who)
        if fields:
            goal = await asyncio.to_thread(lambda: change(goal_id, who, **fields))
        else:
            # Only the review was sent: the goal is read first, so a goal that is not there or not theirs is refused.
            goal = await asyncio.to_thread(load, goal_id)
        if review is not None:
            await asyncio.to_thread(plan_review.set_enabled, goal_id, review)
        if "repos" in fields:
            await repos_changed(goal, who)
        if {"max_usd", "budget_mode", "budget_overage_percent"} & set(fields):
            try:
                await budget_api.changed(goal, tasks, events, who)
            except Exception as err:  # noqa: BLE001 - the change is saved; the next sweep looks at the budget
                # Most often the task or event service failed under the budget's look.
                log.warning("goal %s: could not look at its new budget: %s", goal_id, err, extra={"problem": "outside"})
        return await served(goal_id)

    @app.get("/v1/supervisor")
    def supervised(who: str = Depends(operator)) -> dict:
        """What the supervisor's last pass found: when it ran, how many tasks each owner has, what it
        recovered, ended and canceled, and what it could not do. `every_seconds` is how often it runs (0: it
        is off), so a page can tell a late pass from a quiet one."""
        failing = {goal_id: found for goal_id, found in app.state.sweeps.items() if found["errors"]}
        if owners.asking() is not None:
            # A console user reads what failed for their own goals only.
            with app.state.pool.connection() as conn:
                mine = {goal["id"] for goal in store.list_goals(conn, None)}
            failing = {goal_id: found for goal_id, found in failing.items() if goal_id in mine}
        return {
            "every_seconds": supervise_seconds,
            "last_pass": app.state.supervised,
            "sweeps_failing": failing,
            "late": supervisor_late(app.state.supervised, supervise_seconds),
            # Each background pass of this service: when it last ran and why it last failed (passes.py). The
            # deployment's own, so an admin reads them.
            "passes": passes.statuses() if owners.asking() is None or owners.asking_admin() else [],
            # The words for a failed pass, with `until` the next pass's time (said.py).
            "said": plain_words.supervisor_failed(
                (app.state.supervised or {}).get("error"),
                (app.state.supervised or {}).get("failed_at"),
                supervise_seconds,
            ),
        }

    @app.get("/v1/supervisor/remedies")
    def remedies_applied(
        task_id: str | None = None,
        goal_id: str | None = None,
        limit: int = Query(100, ge=1, le=500),
        who: str = Depends(operator),
    ) -> dict:
        """What the supervisor did to unstick tasks, newest first: for one task, one goal, or all. Each is one
        try of one remedy, with why it was needed, what was done and what happens next (supervisor/ledger.py)."""
        return {"remedies": ledger.read(task_id, goal_id, limit)}

    @app.get("/v1/limits")
    def limits(who: str = Depends(operator)) -> dict:
        """The system's parallel limit, which a goal's own inherits and may lower, and the VM's ceiling on it."""
        try:
            ceiling = sandbox_ceiling()
        except ConfigError:
            ceiling = None
        return {
            "max_parallel": system_max_parallel(),
            "max_sandboxes": ceiling,
            # Every goal is planned before its work starts. Kept for a console from before that rule, for one
            # release (docs/technical-design.md, "Creating a goal").
            "plans_every_goal": True,
            # Where a plan's new tasks go unless the operator says otherwise at approval.
            "track_new_tasks": planning.tracks_new_tasks(),
        }

    def tell_running(goal_id: str, when: str, who: str) -> None:
        """Tells each running task of the goal that its goal was paused or resumed: a coding or fix run stops
        after its turn and holds, and goes on at resume. Reviews, checks and merges go on (VL-15196). A task the
        word does not reach is logged; the goal's status is changed all the same, and no new run starts."""
        try:
            running = tasks.list(["running"], goal_id, None)
        except TaskApiError as err:
            log.error(
                "goal %s: could not read its running tasks to say it was %s: %s",
                goal_id,
                when + "d",
                err,
                extra={"problem": "outside"},
            )
            return
        for task in running:
            try:
                tasks.message(task["id"], when, actor=who)
            except TaskApiError as err:
                log.error(
                    "goal %s: task %s was not told the goal's %s: %s",
                    goal_id,
                    task["id"],
                    when,
                    err,
                    extra={"problem": "outside"},
                )

    @app.post("/v1/goals/{goal_id}/pause")
    async def pause(goal_id: str, who: str = Depends(operator)) -> dict:
        """Pause the goal: no task of it starts, and each coding or fix run in progress stops after its current
        turn, keeping its work, until it resumes. Reviews, checks and merges in progress go on."""
        goal = await asyncio.to_thread(change, goal_id, who, status="paused")
        await asyncio.to_thread(tell_running, goal_id, "pause", who)
        return goal

    @app.post("/v1/goals/{goal_id}/resume")
    async def resume(goal_id: str, who: str = Depends(operator)) -> dict:
        """Make the goal active, but not a met or canceled one: that is reopen. Its first start, for a goal
        saved without starting, sweeps it at once. A goal that plans its own issues, with no approved plan
        yet, goes to planning instead, and its planning task starts. Build this plan never builds an older plan
        while a newer one waits: a goal that only planned with a newer plan goes to planning instead, for its
        owner to approve that plan (goal_changes_apply.newer_plan)."""
        current = await asyncio.to_thread(load, goal_id)
        if await asyncio.to_thread(has_newer_plan, current):
            goal = await plan_again(goal_id, who)
            return {**goal, "said": [goal_changes_apply.NEWER_PLAN]}
        # A goal that waits for others starts now: it takes the issues it waited for, and the wait ends.
        said: list[str] = []
        left: list[tuple[str, str]] = []
        clears: dict[str, Any] = {}
        if current["status"] == "paused" and (current.get("start_after") or current.get("start_after_refs")):
            said, left = await claim_waited(current, who)
            clears = {"start_after": [], "start_after_refs": []}
        if current["status"] == "paused" and store.started(current) == "planning":
            goal, _ = await asyncio.to_thread(move_with, goal_id, who, "planning", {"paused"}, **clears)
            if not await plan_one(goal, who):
                if clears:
                    await keep_wait(current, who, left)
                where = (
                    f"Label an open issue `{goal['label']}` in its repos, or pick issues"
                    if goal["label"]
                    else "Pick issues"
                )
                raise errors.NotNow(
                    f"the goal has no open issue to plan yet. {where} with Add issues, then start it again"
                )
            return {**await asyncio.to_thread(load, goal_id), **({"said": said} if said else {})}
        goal, changed = await asyncio.to_thread(
            move_with, goal_id, who, "active", {"active", "paused", "stalled", "budget_exhausted"}, **clears
        )
        if current["status"] == "paused":
            await asyncio.to_thread(tell_running, goal_id, "resume", who)
        if goal.get("plan_only"):
            # Build this plan: the goal that only planned now builds what it planned, and a later plan of it
            # builds too.
            goal = await asyncio.to_thread(change, goal_id, who, plan_only=False)
        if "started_at" in changed:
            passes.once("sweep of one goal", sweep_one(goal))
        if watch.watching(goal) and current["status"] != "active":
            # What its label gained while the goal was stopped joins now.
            look_at_once(goal)
        return {**goal, "said": said} if said else goal

    @app.post("/v1/goals/{goal_id}/cancel")
    async def cancel(goal_id: str, body: CancelIn | None = None, who: str = Depends(operator)) -> dict:
        """Cancel the goal, and end its work: its queued and blocked tasks with no pull request are canceled,
        and its running tasks are asked to stop, whether they have a pull request or not. A parked task with a
        pull request open is left for the operator, and every pull request stays open. The goal comes back with
        `tasks`: the task ids canceled, stopping, left, and any the task service refused. With `close_issues`,
        the open issues the goal's plans created are closed in its tracker as not planned, except the issue of
        each task whose pull request is still open, stopped or left. The goal then comes back with `issues`
        too: the refs closed, and each that could not be with why (cancel_issues.py)."""
        # Under the goal's sweep lock, so a sweep in progress makes no task after these are ended.
        async with locks.setdefault(goal_id, asyncio.Lock()):
            goal = await asyncio.to_thread(change, goal_id, who, status="canceled")
            done = await cancel_goal_tasks(goal, tasks, who)
        for error in done["errors"]:
            log.warning("goal %s: could not end a task on cancel: %s", goal_id, error, extra={"problem": "outside"})
        if body is None or not body.close_issues:
            return {**goal, "tasks": done}
        try:
            kept = await cancel_issues.with_open_pull_request(goal_id, tasks)
        except TaskApiError as err:
            log.warning(
                "goal %s: could not read its tasks to close its issues: %s", goal_id, err, extra={"problem": "work"}
            )
            why = f"the goal's tasks could not be read ({err}), so no issue was closed. Close them from the goal's page"
            return {**goal, "tasks": done, "issues": {"closed": [], "errors": [why]}}
        closed = await cancel_issues.close_created(goal, goal_tracker(tracker, goal), who, kept)
        for error in closed["errors"]:
            # Most often the tracker failed; a tracker with no not-planned close also lands here.
            log.warning(
                "goal %s: could not close an issue its plan created: %s", goal_id, error, extra={"problem": "outside"}
            )
        return {**goal, "tasks": done, "issues": closed}

    @app.post("/v1/goals/{goal_id}/complete")
    def complete(goal_id: str, who: str = Depends(operator)) -> dict:
        """Set a goal met by hand, for one whose remaining issues no longer matter."""
        before = load(goal_id)["status"]
        goal = move(goal_id, who, "met", {"active", "paused", "stalled", "met"})
        if before != "met":
            events.emit(
                "goal_met",
                {"goal_id": goal_id, "reason": f"completed by {who}"},
                actor=who,
                tags={"goal_id": goal_id},
            )
        return goal

    @app.post("/v1/goals/{goal_id}/reopen")
    async def reopen(goal_id: str, who: str = Depends(operator)) -> dict:
        """Make a met or canceled goal active again, and take in its label's open issues at once."""
        goal = await asyncio.to_thread(move, goal_id, who, "active", {"met", "canceled", "active"})
        if goal["status"] == "planning":
            # A goal from before every goal was planned is planned first (store.started).
            await plan_one(goal, who)
            return await asyncio.to_thread(load, goal_id)
        passes.once("sweep of one goal", sweep_one(goal))
        return goal

    @app.post("/v1/goals/{goal_id}/sweep")
    async def sweep_now(goal_id: str, who: str = Depends(operator)) -> dict:
        goal = await asyncio.to_thread(load, goal_id)
        if goal["status"] not in ("active", "budget_exhausted"):
            raise errors.NotNow(f"the goal is {goal['status']}")
        # A watching goal's sweep reads no label (sweep.py), so its label is read first: a look takes in what
        # the label gained and sweeps the goal when it took anything.
        looked = await label_watch.look(app.state.label_watch, goal)
        result = looked.swept or await sweep_one(await asyncio.to_thread(load, goal_id))
        return {**asdict(result), "errors": [*looked.problems, *result.errors]}

    async def activate(goal_id: str, who: str) -> None:
        """An approved plan's goal becomes active, and its first sweep takes the created issues in. A goal that
        only plans stops instead, paused: its issues exist, and nothing is built until Build this plan
        resumes it. No sweep takes a paused goal's issues in, and its epic stays open. An intake's plan
        (intake.py) ends the intake and sweeps the goal, which was active all along: no status moves."""
        current = await asyncio.to_thread(load, goal_id)
        if current.get("intake_at"):
            await asyncio.to_thread(intake.close, goal_id)
            passes.once("sweep of one goal", sweep_one(await asyncio.to_thread(load, goal_id)))
            return
        if current.get("plan_only"):
            await asyncio.to_thread(move_with, goal_id, who, "paused", {"planning"})
            return
        goal, _ = await asyncio.to_thread(move_with, goal_id, who, "active", {"planning"})

        async def start() -> None:
            # The sweep makes the tasks; then the planner says so, in place of its update that asked for approval.
            await sweep_one(goal)
            await update_goals([goal])

        passes.once("start of a goal", start())

    async def plan_again(goal_id: str, who: str, back: bool = False) -> dict:
        """A goal whose approved plan may be planned again (goal_moves.replannable) goes back to planning. One
        under way keeps its running tasks going, and the scheduler starts none of its others until the new plan is
        approved. One that only planned is paused again by its new plan's approval (activate), and Build this plan
        builds that plan. Any other goal is refused. back: its new planning run did not start, so it goes back to
        work under the plan it has, or to waiting, paused, for Build this plan. A watching goal moves no status:
        its intake runs again (intake.again), and ends when it has no plan of its own and its run did not start
        (intake.back)."""
        goal = await asyncio.to_thread(load, goal_id)
        if intake.takes_in(goal):
            return await asyncio.to_thread(intake.back if back else intake.again, goal_id)
        if back:
            to = "paused" if goal.get("plan_only") else "active"
            goal, _ = await asyncio.to_thread(move_with, goal_id, who, to, {"planning"})
        else:
            # move_with refuses a goal the rule does not take, or one whose status changed since this read.
            origins = {goal["status"]} if goal_moves.replannable(goal) else set()
            goal, _ = await asyncio.to_thread(move_with, goal_id, who, "planning", origins)
        return goal

    plan_api.register(
        app,
        operator,
        load,
        events,
        tracker,
        tasks,
        activate,
        issues_to_plan,
        plan_again,
        served,
        sizer=size,
        complete_of=must_be_complete,
        change_with=change_with,
    )
    apply_change = goal_changes_apply.applier(load, plan_again, issues_to_plan, tasks, events)

    async def repos_changed(goal: dict, who: str) -> None:
        """A person changed the goal's repos. Each issue held for its repo that has one of the goal's repos left
        to be in goes there (issue_repo.place), and the goal is planned again to take those issues in, the way
        a described change plans it again (goal_changes_apply). A watching goal's next intake plans them
        (intake.refs). When the planning run does not start, the change stays saved and the issues wait for
        Plan again, which their need offers (actions.LIFTS, after_plan)."""
        if goal["status"] in goal_changes.CLOSED:
            return

        def place() -> list[tuple[str, str]]:
            with app.state.pool.connection() as conn:
                return issue_repo.place(conn, goal)

        placed = await asyncio.to_thread(place)
        if not placed or intake.takes_in(goal):
            return
        try:
            asked = await asyncio.to_thread(goal_changes.add, goal["id"], issue_repo.note(placed), who, events)
            refused = await apply_change(goal["id"], who, asked["text"])
        except Exception as err:  # noqa: BLE001 - the repos are saved and the issues placed
            refused = [str(err)]
        if refused:
            log.error(
                "goal %s: its repos changed and %d of its issues have a repo now, but the planner could not plan "
                "it again: %s. The change stays saved; Plan again on the goal's page takes the issues in",
                goal["id"],
                len(placed),
                " ".join(refused),
                extra={"problem": "work"},
            )

    goal_changes.register(app, operator, served, events, apply_change)
    budget_api.register(app, operator, load, change_with, events, tasks)
    base_fix.register(app, operator, load, tracker, events)
    check_limits.register(app, operator, load, tracker, events)
    repo_health.register(app, operator, tasks, events, branch_checks.usual_seconds, last_deploy, branch_checks.names)
    github_api.register(app, operator, events, github_transport)
    reach.register(app, operator, github_transport)
    lessons_api.register(app, operator)
    acts_as_api.register(app, operator, load, events, github_transport)
    watch.register(app, operator, load, events, look_at_once, served)
    similar_goals.register(app, operator, events, gateway_transport)
    speech_api.register(app, operator, gateway_transport)

    def open_goals() -> list[dict]:
        """The asking person's open goals, newest first, each as every list shows it."""
        with app.state.pool.connection() as conn:
            found, _ = store.page_goals(conn, list(store.OPEN_GOAL_STATUSES), 100, 0)
        return rows(found)

    # A conversation's tools answer from what the pages are served: the goal list's rows, the plan as its page
    # shows it, and the palette's search.
    talk_api.register(
        app,
        operator,
        tasks,
        events,
        gateway_transport,
        talk_tools.Reads(
            goals=open_goals,
            goal=lambda goal_id: rows([load(goal_id)])[0],
            plan=lambda goal_id: app.state.plan_shown(load(goal_id)),
            search=lambda text: search(q=text, who=""),
        ),
    )
    # An operator waits on this sizing (Fix with AI sizes the changed issue), so it keeps the default deadline.
    size_now = sizer or functools.partial(sizing.size_issue, policy=retrying.DEFAULT)
    sizing_api.register(app, operator, load, events, tracker, sweep_one, tasks=tasks, sizer=size_now)
    ready_api.register(app, operator, load, events, plan_one, sweep_one)
    unstick_api.register(app, operator, load, tasks)
    aside_api.register(app, operator, load, move, tasks, events, sweep_one)
    specs.register(app, operator, load)
    cancel_issues.register(app, operator, load, tracker, tasks)
    goal_edits.register(app, operator, goal_repos)
    goal_save.register(
        app,
        operator,
        goal_save.Hooks(
            patch_model=GoalPatch,
            goal_repos=goal_repos,
            mode_allowed=mode_allowed,
            parallel_reason=parallel_reason,
            load=load,
            change_with=change_with,
            add=add,
            check_refs=checked_refs,
            locks=locks,
            served=served,
            apply_change=apply_change,
            events=events,
            tasks=tasks,
            tracker=tracker,
            drop=drop,
        ),
    )
    close_removed.register(app, operator, load, tracker)
    goal_cleanup.register(app, operator)
    spec_files.register(app, operator, readable)
    issue_finder.register(app, operator, readable, tracker, bound_tracker, goal_settings)

    async def spec_issue(
        ref: str, scheme: str | None, names: list[str], settings: dict[str, str], who: str = ""
    ) -> Any:
        """An issue of a goal's tracker, read to draft the goal from: 422 says why it could not be read, and
        404 that the caller cannot read a repo named."""
        # Every named repo is one the caller may read, as when a goal is created: the read goes out as them.
        spelled = await readable(names, who) if names else []
        # Only an issue the goal could take: of its Jira project, or of a repo it names. New goal drafts from a
        # specification before its repos are chosen: then a GitHub issue's own repo must be one the asker's
        # goal could name, and a Jira issue is still held to the goal's project.
        if spelled or not ref.startswith("github:"):
            checked_refs([ref], spelled or ["no/repo-chosen-yet"], scheme, settings)
        else:
            try:
                await goal_repos([parse_ref(ref)[0]], owners.asking() or "")
            except ValueError as err:
                raise errors.YoursToFix(f"{ref} is not an issue's ref: {err}") from err
        reader = ref_rule.reader(tracker, bound_tracker, scheme, spelled, settings)
        try:
            return await reader.read(ref)
        except (TrackerError, ValueError) as err:
            raise errors.YoursToFix(
                f"the specification {ref} could not be read: {err}. Pick an issue of the goal's tracker, "
                "or write the title and description yourself"
            ) from err

    spec_draft.register(app, operator, spec_issue, spec_drafter)
    users.register(app, operator, events)
    invite_email.register(app, operator, events)
    public_pages.register(app, operator, events)
    sysadmin.register(app, operator)

    async def health_goal_started(goal: dict, who: str) -> None:
        """Sets a sysadmin goal Fix it started going, as POST /v1/goals does a goal a person creates."""
        if goal["status"] == "active":
            passes.once("sweep of one goal", sweep_one(goal))
        elif goal["status"] == "planning":
            # Planned as its owner's work, not the sysadmin's who pressed Fix it.
            await plan_one(goal, owners.owner_of(goal) or "planner")

    health_api.register(app, operator, tracker, events, health_goal_started, apps=apps)
    # Whether users' own model keys are on is read once here: a setting that is none of its values stops the
    # service, since misreading it would send a user's calls out on the deployment's keys.
    user_keys.backend()
    # Where the image builder writes each image's programs: a bad value falls back, recorded, at startup.
    config_programs.directory()
    user_keys.install(user_keys_api.resolve, user_keys_api.job_profile, user_keys_api.providers_of)
    user_keys_api.register_routes(
        app, operator, events, gateway_transport, tasks=tasks, load=load, provider_transport=provider_transport
    )
    app.state.overview = overview.Overviews(events, tasks, overview_writer, overview_asker)
    overview.register(app, operator, app.state.overview)
    narratives.register(app, operator, load, narratives.Narratives(tasks, events, narrative_writer))
    needs.register(app, operator, tasks, events)
    outside_api.register(app, operator, tasks)

    async def start_goal(fields: dict, who: str) -> dict:
        """Creates a goal as POST /v1/goals does, for one started from a next step."""
        try:
            return await create(GoalIn(**fields), who)
        except ValidationError as err:
            raise errors.YoursToFix(f"the new goal could not be made: {err}. Create it from New goal instead") from err

    next_steps.register(app, operator, load, next_steps.NextSteps(tasks, events, next_steps_writer), start_goal)

    def admin(who: inbound.Caller = Depends(calling)) -> bool:
        """Whether the caller is an admin: an operator key is, and the edge names the role of who it acts for."""
        return who.admin

    def goal_or_none(goal_id: str) -> dict | None:
        if not goal_id:
            return None
        try:
            with app.state.pool.connection() as conn:
                return store.get(conn, goal_id)
        except store.NotFound:
            return None

    def task_facts() -> dict[str, dict]:
        """Each task's issue labels and pull request outcome, for costs by label and by outcome."""
        found = cost_facts.every_task(tasks)
        ends = cost_facts.pull_request_ends(events)
        with app.state.pool.connection() as conn:
            return cost_facts.task_facts(conn, found, ends)

    app.state.harvest_costs = costs_api.register(app, operator, admin, events, tasks, goal_or_none, task_facts)

    return app
