"""The planning step of a feature goal: a planning task drafts the goal's issues, and nothing else runs until
an operator approves the plan.

A feature goal starts in `planning`. The planner starts one task with task_type `plan`, pinned to the planning
candidate config/planner.json names (code names no profile and no model). Its run reads the goal's repos and
calls create_issue once per issue; each call is an issue_drafted event. When the task ends, those drafts
become the goal's plan, version 1. An operator edits it (each save a new version), asks for a new plan with a
note (a new planning task), or approves it. On approval the planner creates the issues on the code host, in
dependency order, with the goal's label, and the goal becomes active: its sweep takes the issues in as it
takes any labeled issue. A goal whose tracker settings name a `parent` (a Jira epic) has each issue created
under it in its own tracker. A parent the tracker refuses is left off and recorded as an
`issue_parent_refused` event that says what to do, and the approval goes on.

Only the control plane writes to the code host: the planning run proposes, and this module creates.
"""

import asyncio
import functools
import logging
import re
from collections.abc import Mapping, Sequence
from typing import Any, Protocol

from meta_harness import shown
from meta_harness import outbound
from meta_harness import db, goal_repos, overrides, prompts
from meta_harness.config import kinds as config_kinds
from meta_harness.config import store as config_store
from meta_harness.health import store as health_store
from meta_harness.planner import person_steps, voice
from meta_harness.trackers.base import TrackerError
from meta_harness.planner import (
    assignees,
    branch_checks,
    draft_sizes,
    epics,
    filings,
    goal_changes,
    follow_on,
    issue_repo,
    later_work,
    linked_repos,
    planning_spend,
    plans,
    ready,
    specs,
    split_rule,
    splits,
    store,
    stuck_causes,
)
from meta_harness.planner.drafting import PLANNER_CONFIG_PATH
from meta_harness.supervisor import failures
from meta_harness.planner.tracker import Issue, ref_for, task_text
from meta_harness.run_service import own_checks, provenance, writing
from meta_harness.tasks.client import TaskApiError, TaskClient
from meta_harness import errors
from meta_harness.events.client import Events

log = logging.getLogger("meta_harness.planner")

# What a planning run records its plan as: a new task, a decision on an issue the goal had, and the summary.
PLAN_EVENTS = ("issue_drafted", "issue_planned", "plan_summarized")
# A planning task whose status is one of these has ended, and its drafts are read (closed) or it failed.
ENDED = set(shown.RUN_ENDED)
# The limit a run ended at, as its task's reason names it, and what a plan calls that limit.
# The limit a planning run ended at, by its task's recorded cause (supervisor/failures.py CAUSES).
_LIMITS = {
    "max_turns": "turns",
    "turn_limit": "turns",
    "max_minutes": "time",
    "time_limit": "time",
    "spend_limit": "spend",
    "spend_limit_used": "spend",
}
# The planning task that carries on from a plan whose run ended at a limit. One is started for a plan, by the
# planner itself; if it ends at a limit too, what happens next is the operator's.
_CONTINUES = re.compile(r":continue$")
# The planning run's tools, which the prompt names (images/harness-pi/extension/owned-tools.ts).
CREATE_ISSUE, PLAN_ISSUE, PLAN_SUMMARY = "create_issue", "plan_issue", "plan_summary"
# The prompts a planning run is asked with (config/prompts): the prompt and each block it has only sometimes.
PROMPTS = (
    "plan-goal-v2",
    "plan-goal-issues",
    "plan-goal-issues-cut",
    "plan-goal-issue",
    "plan-goal-issue-empty",
    "plan-goal-no-issues",
    "plan-goal-no-issues-spec",
    "plan-goal-held",
    "plan-goal-questions",
    "plan-goal-budget-track",
    "plan-goal-budget-block",
    "plan-goal-note",
    "plan-goal-revising",
    "plan-goal-changes",
    "plan-goal-continues",
    "plan-goal-draft",
    "plan-goal-waits",
    "plan-continue",
    "plan-withheld",
    "plan-goal-spec",
    "plan-goal-spec-cut",
    "plan-goal-stuck",
    "plan-goal-later",
    "plan-goal-later-named",
    "plan-goal-later-built",
    "plan-goal-later-note",
)


def continue_note() -> str:
    """The note a planning task that carries on from a plan whose run ended at a limit is asked with."""
    return prompts.render("plan-continue", plan_summary=PLAN_SUMMARY).text


def later_note() -> str:
    """The note the run that plans a goal's later work is asked with (later_work.start)."""
    return prompts.render("plan-goal-later-note", plan_summary=PLAN_SUMMARY).text


def withheld() -> str:
    """What the planning agent is shown in place of the text of an issue from someone with no write access, until
    an operator has read it."""
    return prompts.render("plan-withheld").text


# How a TrackerRefused's text starts.
REFUSED = "the issue tracker refused"


class PlanError(errors.OutsideError, RuntimeError):
    """The plan cannot be used as asked. The message says why, for the operator."""


class TrackerRefused(PlanError):
    """The tracker refused while the plan's issues were created. The API answers it 502, since asking again may
    work, where it answers any other PlanError 409. Told by its class, never by its words."""


class IssueWriter(Protocol):
    async def ensure_label(self, repo: str, label: str) -> None: ...

    async def create_issue(
        self, repo: str, title: str, body: str, labels: list[str], parent: str | None = None
    ) -> Issue: ...


# The values the old `goals` setting took. Every goal is planned now (docs/technical-design.md, "Creating a goal"): a saved
# value is still checked and is ignored, until a later change removes the key.
EVERY_GOAL, FROM_DESCRIPTION = "all", "from_description"
GOALS = (EVERY_GOAL, FROM_DESCRIPTION)
# What a planning task is shown of the goal's issues when the configuration does not say: how many, and how
# much of each one's text.
MAX_ISSUES, ISSUE_CHARS = 60, 4000


def settings() -> dict[str, Any]:
    """The planning configuration (config/kinds.py's `planning`): the candidate a planning task is pinned to,
    its spend limit, which goals are planned (`goals`), how much of a goal's issues its planning task is shown,
    and whether a plan's new tasks go to the goal's tracker by default. The console's active version, or the
    planning section of config/planner.json."""
    # Read for the user the work is for: their own voice and planning limits, where they set any.
    return overrides.planning(config_store.current_document("planning"))


def tracks_new_tasks() -> bool:
    """Whether a plan's new tasks go to the goal's tracker unless the operator says otherwise."""
    return bool(settings().get("track_new_tasks", True))


def check_settings() -> None:
    """Raises RuntimeError naming what is wrong with the planning configuration."""
    try:
        config = settings()
    except (OSError, ValueError, KeyError) as err:
        raise RuntimeError(f"{PLANNER_CONFIG_PATH.name}: no planning settings ({err})") from err
    if reasons := config_kinds.check_planning(config, None):
        raise RuntimeError(f"the planning configuration ({PLANNER_CONFIG_PATH.name}'s planning): {'; '.join(reasons)}")
    check_prompts(config)


def check_prompts(config: dict[str, Any]) -> None:
    """Fills every planning prompt (PROMPTS) as a planning run does, each block at least once, so a prompt file
    missing from config/prompts, or one whose names no longer match the code's, stops the planner at startup
    rather than a goal's plan. Raises RuntimeError naming the prompt."""
    goal = {"title": "t", "statement": "s", "repos": ["o/r"]}
    many = [
        Issue(f"o/r#{n}", "o/r", n, "t", "" if n == 1 else "b", [], "open")
        for n in range(1, int(config.get("max_issues", MAX_ISSUES)) + 2)
    ]
    previous = [{"draft_id": "d1", "repo": "o/r", "title": "t", "body": "b", "depends_on": ["d0"]}]
    try:
        for policy in ("track", "block"):
            filled(config, policy, goal, "n", previous, many)
        # The specification's block, cut, and the stuck tasks' block.
        long_spec = {"name": "s.md", "text": "x" * (int(config.get("spec_chars", specs.PROMPT_CHARS)) + 1)}
        filled(config, "track", goal, None, None, [], spec=long_spec, stuck=[("o/r", "s", "w")])
        _issues([], True, config)
        _issues([], False, config)
        continue_note()
        withheld()
        # Parts no code fills yet: the goal-changes and follow-on tasks do. Fill them here so a drifted name stops startup.
        prompts.render("plan-goal-changes", changes="c")
        prompts.render("plan-goal-continues", title="t", statement="s", record="r")
        # What a goal built a few tasks at a time is told (later_work.py).
        filled(config, "track", goal, None, None, [], later=later_work.rule(config))
        # A repo with checks of its own: every other fill says the repo runs none.
        filled(config, "track", goal, None, None, [], own={"o/r": ["ci"]})
        prompts.render("plan-goal-later-named", later="l", opening=later_work.OPENING)
        prompts.render("plan-goal-later-built", built="b")
        later_note()
    except prompts.PromptError as err:
        raise RuntimeError(f"the planning prompt: {err}") from err


def goal_label(goal: dict) -> str:
    """The label a feature goal with none of its own gets: its plan's issues carry it, and the operator can
    put it on more issues by hand."""
    return f"meta-harness:goal-{goal['id'][:8]}"


def prompt(
    goal: dict,
    note: str | None,
    previous: list[dict[str, Any]] | None,
    issues: list[Issue] | None = None,
    spec: dict[str, Any] | None = None,
    stuck: list[tuple[str, str, str]] | None = None,
    changes: list[dict[str, Any]] | None = None,
    earlier: prompts.Prompt | None = None,
    later: prompts.Prompt | None = None,
    own: Mapping[str, Sequence[str]] | None = None,
) -> str:
    """What the planning task is asked (config/prompts/plan-goal-v2.txt): the goal, its repos and the checks each
    runs of its own, the specification it was created with if it has one, the issues it already has, and the rules
    for the plan. A replan adds the operator's note and the plan it replaces. later: what a goal built a few tasks
    at a time is told (later_work.told). own: each repo's own checks by name (own_checks.names); a repo it leaves
    out runs none."""
    return filled(
        settings(),
        config_store.budget_policy(),
        goal,
        note,
        previous,
        issues,
        spec,
        stuck,
        changes,
        earlier,
        later,
        own,
    )


def filled(
    config: dict[str, Any],
    budget_policy: str,
    goal: dict,
    note: str | None,
    previous: list[dict[str, Any]] | None,
    issues: list[Issue] | None = None,
    spec: dict[str, Any] | None = None,
    stuck: list[tuple[str, str, str]] | None = None,
    changes: list[dict[str, Any]] | None = None,
    earlier: prompts.Prompt | None = None,
    later: prompts.Prompt | None = None,
    own: Mapping[str, Sequence[str]] | None = None,
) -> str:
    """The planning prompt for a planning configuration and a budget policy (prompt). changes: the goal's
    changes, oldest first, which every run keeps. later: the rule for later work and what the goal has built
    (later_work.told), None for a goal planned whole. own: each repo's own checks by name; a repo it leaves out
    runs none."""
    after = ""
    if later:
        after += "\n\n" + later.text
    if changes:
        listed = "\n".join(f"- {c['text']} (asked by {c['by']}, {c['at']})" for c in changes)
        after += "\n\n" + prompts.render("plan-goal-changes", changes=listed).text
    if earlier:
        after += "\n\n" + earlier.text
    if note:
        # The note as given, whitespace and all: only the prompt's own ends are trimmed.
        after += "\n\n" + prompts.render("plan-goal-note").text + "\n" + note
    if previous:
        after += "\n\n" + revising(previous)
    if others := other_repos(goal):
        after += "\n\n" + prompts.render("plan-goal-other-repos", repos=", ".join(others)).text
    return prompts.render(
        "plan-goal-v2",
        title=goal.get("title") or "",
        statement=goal["statement"],
        repos=", ".join(goal["repos"]),
        first_repo=goal_repos.run_repos(goal["repos"])[0],
        others=goal_repos.where_others(goal["repos"]),
        own_checks=prompts.joined("\n", [own_checks.fact(repo, (own or {}).get(repo, ())) for repo in goal["repos"]]),
        spec=specs.prompt_block(spec, int(config.get("spec_chars", specs.PROMPT_CHARS))) if spec else "",
        stuck=stuck_causes.block(stuck or []),
        issues=_issues(issues or [], bool(spec), config) + "\n\n",
        leave_out=plans.LEAVE_OUT,
        person_prefix=person_steps.PREFIX,
        split_rule="\n".join(f"- {line}" for line in split_rule.prompt_lines(split_rule.max_parts(config))),
        held=held(),
        guard_gap=plans.GUARD_GAP,
        plan_summary=PLAN_SUMMARY,
        voice=voice.instructions(config, "plan"),
        questions=questions(budget_policy),
        after=after,
    ).text


def _issues(issues: list[Issue], spec: bool, config: dict[str, Any]) -> str:
    """The prompt's block for the goal's issues, or the line that says it has none."""
    if not issues:
        name = "plan-goal-no-issues-spec" if spec else "plan-goal-no-issues"
        return prompts.render(name, create_issue=CREATE_ISSUE).text
    chars = int(config.get("issue_chars", ISSUE_CHARS))
    shown = issues[: int(config.get("max_issues", MAX_ISSUES))]
    cut = prompts.render("plan-goal-issues-cut", shown=str(len(shown))).text if len(shown) < len(issues) else ""
    entries = []
    for issue in shown:
        # As a task's prompt carries an issue: no HTML comment, which whoever labeled it never saw, and no
        # line shaped like the markers here, which would end the block early.
        body = task_text(issue.body or "").strip()
        body = body[:chars] + " [cut]" if len(body) > chars else body
        where = {"ref": issue.ref, "repo": issue.repo, "title": task_text(issue.title)}
        entries.append(
            prompts.render("plan-goal-issue", **where, body=body).text
            if body
            else prompts.render("plan-goal-issue-empty", **where).text
        )
    return prompts.render(
        "plan-goal-issues",
        count=f"{len(issues)} issue{'' if len(issues) == 1 else 's'}",
        cut=f" {cut}" if cut else "",
        plan_issue=PLAN_ISSUE,
        create_issue=CREATE_ISSUE,
        keep=plans.KEEP,
        split=plans.SPLIT,
        leave_out=plans.LEAVE_OUT,
        issues="\n\n".join(entries),
    ).text


def held() -> str:
    """What the planning run is told about held paths. A change to one merges only once a security review or
    a person passes it, so a task that mixes one into other work holds all of it (2026-12-05: a task with one
    line in a held file waited a day). Each line is a path prefix and the control it holds."""
    from meta_harness.run_service.activities import HELD_PATHS

    paths = "\n".join(f"  {path}: {what}" for path, what in HELD_PATHS.items())
    return prompts.render("plan-goal-held", paths=paths).text


def questions(budget_policy: str) -> str:
    """What the planning run is told about writing a gap, the plan's open question, and its answers. The
    operator reads a gap alone, so it names the setting it asks about, and a gap about a case that cannot
    happen on this deployment is not written."""
    policy = "track" if budget_policy == "track" else "block"
    now = prompts.render(f"plan-goal-budget-{policy}", policy=policy).text
    return prompts.render("plan-goal-questions", now=now).text


def draft_heading(draft: dict[str, Any]) -> str:
    """A plan's task as a heading line, as a revising run and the plan's reviewer read it: its draft_id, repo,
    title and what it waits for (config/prompts/plan-goal-draft.txt). A draft with a `state` (not started,
    running or done) has it at the end of the line."""
    waits = (
        prompts.render("plan-goal-waits", refs=", ".join(draft["depends_on"])).text if draft.get("depends_on") else ""
    )
    return prompts.render(
        "plan-goal-draft",
        draft_id=draft["draft_id"],
        repo=draft["repo"],
        title=task_text(draft["title"]),
        waits=(f" {waits}" if waits else "") + (f" [{draft['state']}]" if draft.get("state") else ""),
    ).text


def with_states(goal_id: str, latest: dict[str, Any]) -> list[dict[str, Any]]:
    """The plan's drafts, each marked not started, running or done, for a run that revises the plan: a task a
    run is on is not to be rewritten under it. A draft with no issue, or an issue no task has taken, is not
    started; one whose issue is closed is done."""
    with db.session(autocommit=True) as conn:
        links = {link["ref"]: link for link in store.links(conn, goal_id)}
    marked = []
    for draft in latest["drafts"]:
        link = links.get((latest.get("created") or {}).get(draft["draft_id"]))
        if link is None or not link.get("task_id"):
            state = "not started"
        else:
            state = "running" if link["state"] == "open" else "done"
        marked.append({**draft, "state": state})
    return marked


def revising(previous: list[dict[str, Any]]) -> str:
    """What a run that revises a plan is told: the plan's tasks in full, and that its result is that plan with
    its changes over it (plans.merge). With only the titles to go on, a revising run wrote every task again."""
    # A draft with no body still has its line, blank.
    drafts = [draft_heading(draft) + "\n" + draft["body"].strip() for draft in previous]
    return prompts.render(
        "plan-goal-revising",
        create_issue=CREATE_ISSUE,
        plan_issue=PLAN_ISSUE,
        plan_summary=PLAN_SUMMARY,
        leave_out=plans.LEAVE_OUT,
        split=plans.SPLIT,
        drafts="\n\n".join(drafts),
    ).text


def revised(latest: dict | None) -> bool:
    """Whether a planning run started now revises that plan: it has tasks, and it was never approved. An
    approved plan's tasks are issues by now, and a run after it plans over those."""
    return bool(latest and latest.get("drafts") and not latest.get("created"))


def stopped_at(task: dict) -> str | None:
    """The limit the planning task's run ended at (turns, time or spend); None when it ended otherwise."""
    if task.get("status") == "closed":
        return None
    read = failures.of(task)
    if read.cause in _LIMITS:
        return _LIMITS[read.cause]
    # A record with no cause was read by its words (failures.from_words), which carry the limit they named.
    if read.diagnosis == "spend_limit":
        return "spend"
    named = str(read.found[0] or "").lower() if read.diagnosis == "limit" and read.found else ""
    return _LIMITS.get(named)


def intake_repos(repos: list[str], issues: list[Issue]) -> list[str]:
    """The goal's repos that an intake's issues name, in the goal's order; all of them when the issues name
    none of them."""
    named = {issue.repo.lower() for issue in issues if issue.repo}
    return [repo for repo in repos if repo.lower() in named] or list(repos)


def _plan_count(goal_id: str) -> int:
    with db.session(autocommit=True) as conn:
        latest = plans.latest(conn, goal_id)
    return latest["version"] if latest else 0


async def start(
    goal: dict,
    tasks: TaskClient,
    events: Events,
    who: str,
    note: str | None = None,
    issues: list[Issue] | None = None,
    external_ref: str | None = None,
    record: bool = True,
    *,
    unasked: bool,
    later: bool = False,
) -> dict:
    """Starts the goal's planning task and records it on the goal, with the issues it was given to plan over
    (issues: those the goal already has). Returns the task. A suggested fix's planning task (suggestions.py)
    passes its own external_ref and record=False: the goal's plan is not being redrafted, so nothing waits on
    it. unasked: the planner starts this run itself, so it is refused once planning has spent what it may on
    the goal without asking (planning_spend.py). Every caller says which it is: a run the planner started was
    once recorded as its owner's, and no limit counted it. Whoever asked, no run starts for a goal that has
    started more planning runs in the last hour than any goal should (planning_spend.runaway). later: the run
    plans the goal's later work (later_work.start), which starts the count of what planning spends unasked again.
    No run starts for a met or canceled goal, so a caller passes the goal as it read it last.

    Raises:
        PlanError: The task could not be started, or no planning run may start for the goal now.
    """
    if goal.get("status") in goal_changes.CLOSED:
        raise PlanError(f"the goal is {goal['status']}, so no planning run starts for it")
    config = settings()
    if goal.get("intake_at") and issues and not str(external_ref or "").endswith(":repos"):
        # A watching goal's intake works in the repos its new issues name, not in every repo it took in (intake.py).
        # The run that reads the repos a plan linked to (linked_repos.take) keeps them: no issue names them.
        goal = {**goal, "repos": intake_repos(goal["repos"], issues)}
    if why := await asyncio.to_thread(planning_spend.runaway, goal["id"], tasks):
        log.error("goal %s: no planning run was started: %s", goal["id"], why, extra={"problem": "defect"})
        raise PlanError(why)
    if unasked:
        why = await asyncio.to_thread(planning_spend.refusal, goal, config, tasks, events, later)
        if why:
            raise PlanError(why)

    def previous() -> dict | None:
        with db.session(autocommit=True) as conn:
            return plans.latest(conn, goal["id"])

    latest = await asyncio.to_thread(previous)
    # A run that plans later work revises nothing: the plan before it is built, and the run is told what its
    # issues built (later_work.told) in place of that plan's tasks in full.
    before = (
        await asyncio.to_thread(with_states, goal["id"], latest)
        if latest is not None and latest.get("drafts") and not later
        else None
    )
    changes = await asyncio.to_thread(goal_changes.changes_of, goal["id"])
    told = await asyncio.to_thread(later_work.told, goal, config, latest)
    number = (latest["version"] if latest else 0) + 1
    try:
        task = await asyncio.to_thread(
            tasks.create,
            # One planning task per plan asked for: a retry of this call finds the same task.
            external_ref=external_ref or f"plan:{goal['id']}:{number}:{len(note or '')}",
            repo=goal_repos.run_repos(goal["repos"])[0],
            reads=goal_repos.run_repos(goal["repos"])[1],
            task_type="plan",
            priority=goal["priority"],
            title=f"Plan: {goal.get('title') or goal['statement']}"[:300],
            description=prompt(
                goal,
                note,
                before,
                issues,
                await asyncio.to_thread(specs.of, goal["id"]),
                await asyncio.to_thread(stuck_causes.recent, list(goal["repos"])),
                changes,
                await asyncio.to_thread(follow_on.block, goal, tasks, events),
                told,
                # Each repo's own checks, from the planner's kept read of them, which Repo health shows too.
                {repo: await own_checks.names(repo, branch_checks.names) for repo in goal["repos"]},
            ),
            acceptance_checks=[],
            goal_id=goal["id"],
            # Every planning model in order (AI models, Plan a goal): the next is tried when a run on the
            # one before cannot go on.
            pin=",".join(config.get("candidates") or [config["candidate"]]),
            max_usd=str(config["max_usd"]),
        )
    except TaskApiError as err:
        raise PlanError(f"could not start the planning task: {err}") from err

    def on_goal() -> None:
        with db.session(autocommit=True) as conn:
            plans.set_plan_task(
                conn,
                goal["id"],
                task["id"],
                [plans.clean_issue(vars(i)) for i in issues or []],
                base_version=latest["version"] if before and revised(latest) else None,
            )

    if record:
        await asyncio.to_thread(on_goal)
    events.emit(
        "plan_requested",
        {"goal_id": goal["id"], "task_id": task["id"], "note": note},
        actor=who,
        tags={"goal_id": goal["id"]},
    )
    return task


# The goals whose ended planning task is being collected now.
_collecting: set[str] = set()


# What Muxxy is doing with each goal's ended planning run before it saves the plan: reading the run's drafts,
# sizing them (how many of how many so far), or the writing pass. Kept while one caller collects the plan (collect),
# so the Plan tab says the step under way. Each names the planning task whose run it collects.
_steps: dict[str, dict[str, Any]] = {}


def step(goal_id: str) -> dict[str, Any] | None:
    """The step under way in collecting the goal's plan: {"step": "reading"}, {"step": "sizing", "sized", "of"}
    or {"step": "writing"}, each with `wrote`: whether the run finished its plan, or failed, was canceled or
    stopped at a limit, and `task_id`: the planning task whose run it collects. None when no collecting of it is
    under way.

    It ends a moment after the plan is saved. A read takes it before it reads the goal's plan, and shows it
    through `as_read`."""
    found = _steps.get(goal_id)
    return dict(found) if found else None


def as_read(goal: dict, plan: dict | None, taken: dict[str, Any] | None) -> tuple[dict, dict[str, Any] | None]:
    """The goal and the step under way, as a read shows them beside the goal's newest plan. taken: what `step`
    said before the plan was read.

    The save clears the goal's planning task in the same commit as the plan, and the step ends a moment later.
    A read can still hold the goal from before the save and the plan from after it, or a step taken before the
    save. Each once showed the saved plan beside a step that said Muxxy was still writing it. So the plan read
    decides: once it is the plan the run made, the run is over and no step shows. The step is taken before the
    plan is read: taken after, it could be gone while the plan read is from before the save, and the page would
    say the planner task is still writing the plan."""
    task_id = goal.get("plan_task_id")
    if task_id and plan is not None and plan.get("task_id") == task_id:
        return {**goal, "plan_task_id": None}, None
    if not taken or not task_id or taken.get("task_id") != task_id:
        return goal, None
    return goal, taken


async def collect(
    goal: dict,
    tasks: TaskClient,
    events: Events,
    sizer: Any = None,
    issues_of: Any = None,
    complete_of: Any = None,
    change_with: Any = None,
) -> dict | None:
    """Turns an ended planning task's drafts into the goal's next plan version. Returns the plan saved, or None
    when the goal has no planning task, the task still runs, its plan is saved already, or another collecting
    of it is under way.

    One goal's plan is collected by one caller at a time. Collecting sizes every new task, a model call
    each, and both the sweep and each read of the plan's page ask for it: every read once started its own
    sizing of the whole plan beside the others, which sized one task five times and met the gateway's request
    limit.

    With change_with (service.change_with) and issues_of, the repos the run named as linked to the goal's are
    added to the goal, and the goal is planned again to read them (linked_repos.py).
    """
    if goal["id"] in _collecting:
        return None
    _collecting.add(goal["id"])
    try:
        return await _collect(goal, tasks, events, sizer, issues_of, complete_of, change_with)
    finally:
        _collecting.discard(goal["id"])
        _steps.pop(goal["id"], None)


async def plain_plan(
    goal_id: str,
    drafts: list[dict[str, Any]],
    summary: str,
    gaps: list[str],
    choices: dict[str, list[str]],
    events: Events,
    task_id: str | None = None,
    items: list[dict[str, Any]] | None = None,
) -> tuple[list[dict[str, Any]], str, list[str], dict[str, list[str]], list[dict[str, Any]]]:
    """What a planning run wrote, after the writing pass: each task's title and body, the plan's summary, the
    gaps it wrote and each gap's answers, kept under the gap's new words, and the reason for each decision on the
    goal's issues (items). The Plan tab shows them, the tasks become issues, and a split's or a person's reason
    goes to the issue's tracker: the operator approves the words that are filed. A text the pass leaves nothing
    of stays as the run wrote it, so the plan keeps every task and every answer. An answer the pass made longer
    is cut to a button's length again. A question about a guard is matched by its fixed opening and stays as it
    is, but its answers go through the pass like any other; the gaps this code writes about broad paths are
    written again from the new titles.

    What code reads back never goes through the pass: an item's kind is a field of its own (plans.clean_item), a
    person's step keeps the place it ends with, and a gap that says work is already done keeps its opening, which
    the goal's page reads (AlreadyDone.tsx).

    task_id: the planning task that wrote the plan, named on the writing_checked event, so its page shows the pass."""
    items = [plans.clean_item(i) for i in items or []]
    broad = set(plans.broad_path_gaps(drafts))
    done = {g: plans.opening(g)[1] for g in gaps if g not in broad and plans.opening(g)[0] == plans.ALREADY_DONE}
    own = [g for g in gaps if g not in broad and g not in done and not g.startswith(plans.GUARD_GAP)]
    # Once each: gaps can offer the same answer, and it reads the same under each of them.
    answers = list(dict.fromkeys(answer for listed in choices.values() for answer in listed))
    steps = [person_steps.parts(i["reason"]) if plans.left_for_person(i) else (i["reason"], "") for i in items]
    if not drafts and not summary and not own and not answers and not done and not any(w for w, _ in steps):
        return drafts, summary, gaps, choices, items
    # A task's words become an issue, which an engineer or an agent works from. The summary, the gaps and their
    # answers are for the operator, on the Plan tab: an answer is a button that plans again. A reason, and what a
    # gap says is already done, name the files, commits and issues they are about, as an engineer's text does.
    titles, bodies, shown, offered, reasons = await asyncio.gather(
        outbound.plain([d["title"] for d in drafts], outbound.TITLE),
        outbound.plain([d["body"] for d in drafts], outbound.BODY, outbound.ENGINEER),
        outbound.plain([summary, *own], outbound.BODY),
        outbound.plain(answers),
        outbound.plain([*(words for words, _ in steps), *done.values()], outbound.COMMENT, outbound.ENGINEER),
    )
    made = [*titles, *bodies, *shown, *offered, *reasons]
    # Recorded as an issue's texts: the event's kinds are fixed, and a plan's tasks become issues.
    looked = outbound.writing_outcomes([m for m in made if isinstance(m, outbound.Checked)])
    if payload := writing.record("issue", looked, goal_id=goal_id):
        events.emit("writing_checked", payload, actor="planner", task_id=task_id, tags={"goal_id": goal_id})
    said = [str(m).strip() for m in made]
    n = len(drafts)
    titled = [{**d, "title": said[i] or d["title"], "body": said[n + i] or d["body"]} for i, d in enumerate(drafts)]
    renamed = {gap: said[2 * n + 1 + i] or gap for i, gap in enumerate(own)}
    first = 2 * n + 1 + len(own)
    worded = dict(zip(answers, said[first : first + len(answers)], strict=True))
    first += len(answers)
    reasoned = [
        {**item, "reason": " ".join(p for p in (said[first + i] or words, where) if p)}
        for i, (item, (words, where)) in enumerate(zip(items, steps, strict=True))
    ]
    first += len(items)
    renamed |= {
        gap: f"{plans.OPENINGS[plans.ALREADY_DONE]} {said[first + i] or rest}".strip()
        for i, (gap, rest) in enumerate(done.items())
    }
    kept = [renamed.get(g, g) for g in gaps if g not in broad]
    answered = {gap: plans.options([worded[a] or a for a in listed]) for gap, listed in choices.items()}
    return (
        titled,
        said[2 * n] or summary,
        [*kept, *plans.broad_path_gaps(titled)],
        # An answer the pass made into another one stays as the run wrote it: a gap offers two answers or more.
        {renamed.get(gap, gap): o if len(o) >= 2 else choices[gap] for gap, o in answered.items()},
        reasoned,
    )


async def _collect(
    goal: dict,
    tasks: TaskClient,
    events: Events,
    sizer: Any,
    issues_of: Any,
    complete_of: Any = None,
    change_with: Any = None,
) -> dict | None:
    """collect, for the one caller that has the goal.

    With a sizer, each new task is sized as an issue is before it runs (draft_sizes.py). One that is too
    large for a pull request, or lacks what a run needs, makes the plan not approvable, saying why. With
    issues_of too (the goal's issues to plan over), the planner is then sent back to resize those tasks, for
    the planning configuration's resize_rounds at most: the goal keeps a planning task, and its page says the
    planner is still working.

    With complete_of (whether the goal's new issues must be complete), a goal whose project asks for a status
    is held to what a strict goal is: Muxxy moves what it creates there to that status (ready.py).

    A task that failed, or drafted nothing, saves a plan with no drafts and the reason, so the operator sees
    why and can ask for a new one.
    """
    task_id = goal.get("plan_task_id")
    if not task_id:
        return None
    try:
        task = await asyncio.to_thread(tasks.get, task_id)
    except TaskApiError as err:
        log.warning(
            "could not read planning task %s of goal %s: %s", task_id, goal["id"], err, extra={"problem": "outside"}
        )
        return None
    if task["status"] not in ENDED:
        return None
    _steps[goal["id"]] = {
        "step": "reading",
        "wrote": task["status"] == "closed" and not stopped_at(task),
        "task_id": task_id,
    }

    def issues_given() -> list[dict[str, Any]]:
        with db.session(autocommit=True) as conn:
            return plans.plan_issues(conn, goal["id"])

    def revises() -> dict | None:
        if not goal.get("plan_base_version"):
            return None
        with db.session(autocommit=True) as conn:
            return plans.at(conn, goal["id"], goal["plan_base_version"])

    def newest() -> dict | None:
        with db.session(autocommit=True) as conn:
            return plans.latest(conn, goal["id"])

    issues = await asyncio.to_thread(issues_given)
    before = await asyncio.to_thread(newest)
    found = await gather(
        goal,
        task,
        events,
        issues,
        base=await asyncio.to_thread(revises),
        newest=before,
        # A plan holds a few new tasks, and names the rest as later work (later_work.py).
        most=later_work.most(settings()) if later_work.applies(goal) else None,
    )
    drafts, items, summary, gaps, invalid = (found[k] for k in ("drafts", "items", "summary", "gaps", "invalid"))
    invalid_facts = dict(found.get("invalid_facts") or {})
    gap_choices = found.get("gap_choices") or {}
    stopped = stopped_at(task)
    complete = bool(drafts) and complete_of is not None and bool(await complete_of(goal))
    held_to = {**goal, "strict_issues": True} if complete else goal
    if drafts and sizer is not None:
        _steps[goal["id"]].update(step="sizing", sized=0, of=len(drafts))

    def sized(count: int) -> None:
        _steps[goal["id"]]["sized"] = count

    oversized = await draft_sizes.findings(held_to, drafts, sizer, events, sized, task_id) if drafts else []
    drafts = draft_sizes.with_sizes(goal, drafts) if sizer is not None else drafts
    invalid = [*invalid, *draft_sizes.reasons(oversized)]
    invalid_facts.update(draft_sizes.facts(oversized))
    _steps[goal["id"]].update(step="writing")
    drafts, summary, gaps, gap_choices, items = await plain_plan(
        goal["id"], drafts, summary, gaps, gap_choices, events, task_id, items
    )
    later = await later_work.plain(found["later"], list((before or {}).get("later") or []))

    def save() -> dict | None:
        # One commit: the plan, the changes it took in and the goal's cleared planning task show together.
        with db.session(autocommit=True) as conn, conn.transaction():
            if plans.from_task(conn, goal["id"], task_id):
                return None
            taken = goal_changes.pending(conn, goal["id"])
            plan = plans.save(
                conn,
                goal["id"],
                drafts,
                invalid,
                "planned",
                "planner",
                task_id=task_id,
                note=goal_changes.note_of(taken),
                items=items,
                summary=summary,
                gaps=gaps,
                gap_choices=gap_choices,
                issues=issues,
                stopped_at=stopped,
                invalid_facts=invalid_facts,
                later=later,
            )
            goal_changes.mark(conn, goal["id"], taken, plan["version"])
            plans.set_plan_task(conn, goal["id"], None)
            # An issue whose code is in a repo the goal lacks is held for its repo at once: its need asks for the
            # repo before anyone is asked to approve a plan without it.
            issue_repo.hold(conn, goal, items, issues, issue_repo.read_by(task))
            return plan

    plan = await asyncio.to_thread(save)
    # Saved: the Plan tab shows the plan, and a run started next (to resize or carry on) is the one to describe.
    # A read goes by the plan it read (as_read), so the step ending here, a moment later, changes nothing it shows.
    _steps.pop(goal["id"], None)
    if plan is None:
        return None
    emit_saved(events, plan, "planner")
    if change_with is not None and issues_of is not None:
        # Every step after this one works from the goal take read again, with any repos it added.
        started, goal = await linked_repos.take(goal, plan, task_id, tasks, events, change_with, issues_of)
        if started:
            # The run that reads the new repos revises this plan, and takes in any change that waits too.
            return plan
    if issues_of is not None and await revise_for_waiting(goal, plan, tasks, events, issues_of):
        return plan
    if stopped and issues_of is not None and not _CONTINUES.search(str(task.get("external_ref") or "")):
        # The obvious next step, taken without asking: carry on from what the run recorded, once.
        try:
            await start(
                goal,
                tasks,
                events,
                "planner",
                note=continue_note(),
                issues=await issues_of(goal),
                external_ref=f"plan:{goal['id']}:{plan['version']}:continue",
                unasked=True,
            )
        except Exception as err:  # noqa: BLE001 - the plan stands, saying where it stopped
            # Most often planning_spend refused another unasked run on this goal; a task service failure is rarer.
            log.error(
                "goal %s: planning stopped at its %s limit and could not be continued: %s. The plan holds what "
                "was drafted; Plan again on the goal's page continues from it",
                goal["id"],
                stopped,
                err,
                extra={"problem": "work"},
            )
        return plan
    rounds = int(settings().get("resize_rounds", draft_sizes.DEFAULT_ROUNDS))
    round_no = draft_sizes.round_of(task) + 1
    if oversized and not stopped and issues_of is not None and round_no <= rounds:
        # Not the operator's to fix yet: the planner resizes its own tasks first.
        try:
            await start(
                goal,
                tasks,
                events,
                "planner",
                note=draft_sizes.note(oversized),
                issues=await issues_of(goal),
                external_ref=draft_sizes.resize_ref(goal["id"], plan["version"], round_no),
                unasked=True,
            )
        except Exception as err:  # noqa: BLE001 - the plan stands, saying which tasks are too large
            # Most often planning_spend refused another unasked run on this goal; a task service failure is rarer.
            log.error(
                "goal %s: the planner could not be sent back to resize its plan: %s. The plan says which "
                "tasks are too large; Replan on the goal's page asks again",
                goal["id"],
                err,
                extra={"problem": "work"},
            )
    return plan


async def revise_for_waiting(goal: dict, plan: dict, tasks: TaskClient, events: Events, issues_of: Any) -> bool:
    """Starts one revising run for the changes saved while the run that wrote `plan` drafted. Its note holds every
    one, oldest first. It starts before any review or approval, at every autonomy level, since the goal then
    waits on a planning task. Returns whether a run started. A change saved while that run drafts waits again.

    A paused goal gets no run, since no task of a paused goal starts. One that only planned goes back to planning
    first (service.collect_paused), since only a planning goal's plan can be approved: a run started while it
    stayed paused wrote a plan nobody could approve."""
    if goal.get("status") == "paused":
        return False
    waiting = [c for c in await asyncio.to_thread(goal_changes.changes_of, goal["id"]) if c.get("plan_version") is None]
    if not waiting:
        return False
    try:
        await start(
            goal,
            tasks,
            events,
            "planner",
            note=goal_changes.note_of(waiting),
            issues=await issues_of(goal),
            external_ref=f"plan:{goal['id']}:{plan['version']}:changes",
            unasked=False,
        )
    except Exception as err:  # noqa: BLE001 - the plan stands without the changes, which stay waiting
        log.error(
            "goal %s: the planner could not revise its plan for the changes saved while it drafted: %s. "
            "The changes stay saved; Plan again on the goal's page takes them in",
            goal["id"],
            err,
            extra={"problem": "work"},
        )
        return False
    return True


def other_repos(goal: dict) -> list[str]:
    """The registered repos a goal may gain that it does not have: the ones its planning run is told of and may
    name as needed (linked_repos.take adds them). Only for a goal that has Muxxy find its issues' repos
    (jira.finds_repo), on a deployment that runs installed coding tools."""
    from meta_harness.local_clis import tools as local_tools
    from meta_harness.planner import repos
    from meta_harness.trackers import jira

    if not local_tools.enabled() or goal.get("tracker") != jira.SCHEME:
        return []
    if not jira.finds_repo(goal.get("tracker_settings") or {}):
        return []
    have = {str(name).lower() for name in goal.get("repos") or []}
    return [name for name in repos.registry() if name.lower() not in have]


async def gather(
    goal: dict,
    task: dict,
    events: Events,
    issues: list[dict[str, Any]],
    base: dict | None = None,
    newest: dict | None = None,
    most: int | None = None,
) -> dict[str, Any]:
    """What an ended planning task recorded, as a plan: its drafts, its decisions on the issues it was given,
    its summary and gaps, the work it leaves for later, and why the plan cannot be approved, if it cannot. base:
    the plan the run revised, when it revised one; the result is then that plan with the run's changes over it
    (plans.merge), and what the run did not record again (a decision, the summary, the gaps) is the base's.

    newest: the goal's newest plan, whose later work stands when the run says nothing of it (later_work.kept).
    most: the most new tasks the plan holds. The first stay, and the others are named as later work
    (later_work.cut). None holds the plan to no limit, as a fix to a plan's gaps is held to none."""

    def read() -> list[dict[str, Any]]:
        return events.read(0, 5000, task_id=task["id"], event_type=",".join(PLAN_EVENTS))["events"]

    recorded = await asyncio.to_thread(read)

    def of(event_type: str) -> list[dict[str, Any]]:
        return [e for e in recorded if e["event_type"] == event_type]

    drafts = plans.latest_drafts(of("issue_drafted"))
    decided = plans.latest_items(of("issue_planned"))
    summary, gaps = plans.latest_summary(of("plan_summarized"))
    # The later work the run named is the plan's own, kept apart from its gaps: it asks the operator nothing.
    wrote, gaps = later_work.lines(gaps) if later_work.applies(goal) else ([], gaps)
    choices = plans.latest_choices(of("plan_summarized"), gaps)
    later_run = later_work.is_run(task)
    # A later run that ended well and said what it found: its word on what is left is the goal's.
    finished = later_run and task["status"] == "closed" and bool(of("plan_summarized"))
    if later_run and not base and newest and newest.get("created"):
        drafts = later_work.after_ended(drafts, {d["draft_id"] for d in newest.get("drafts") or []})
    if base:
        removed = plans.replaced(list(base.get("drafts") or []), drafts, decided)
        drafts, decided = plans.merge(list(base.get("drafts") or []), drafts, decided)
        again = {item["ref"] for item in decided}
        # An issue the base split names its tasks by id: a task this run split again or left out is renamed to
        # what replaced it, so the issue never names a task the plan no longer has.
        decided = [*plans.renamed([i for i in base.get("items") or [] if i["ref"] not in again], removed), *decided]
        if not of("plan_summarized"):
            summary, gaps = str(base.get("summary") or ""), list(base.get("gaps") or [])
            choices = dict(base.get("gap_choices") or {})
    items = plans.complete(decided, issues)
    later = later_work.kept(wrote, list((newest or {}).get("later") or []), finished)
    if most is not None:
        drafts, left = later_work.cut(drafts, items, most)
        later = list(dict.fromkeys([*later, *left]))
    if finished and not drafts and not any(i["decision"] == plans.KEEP for i in items):
        # A later run that planned nothing ends the chain: what it still named is said, and is planned by no run.
        gaps, later = [*gaps, *later_work.not_planned(later)], []
    # A draft that names a whole top-level directory would make every task touching it wait for this one: a
    # gap the planner's suggested fix can settle by naming the files.
    gaps = [*gaps, *plans.broad_path_gaps(drafts)]
    invalid_facts: dict[str, dict] = {}
    if task["status"] != "closed":
        limit = stopped_at(task)
        invalid = [
            f"planning stopped at its {limit} limit with {len(drafts)} task{'' if len(drafts) == 1 else 's'} drafted, "
            "so the plan is not finished. Plan again continues from these tasks"
            if limit
            else f"the planning task ended {task['status']}: {task.get('status_reason') or 'no reason was recorded'}"
        ]
        invalid_facts[invalid[0]] = (
            {"kind": "stopped", "limit": limit, "tasks": len(drafts)}
            if limit
            else {"kind": "ended", "status": task["status"]}
        )
    else:
        invalid = plans.validate(
            drafts,
            goal["repos"],
            items,
            issues,
            split_rule.max_parts(settings()),
            bool(goal.get("intake_at")),
            # A later run that finds nothing left to build writes no task (later_work.nothing_left).
            may_be_empty=finished,
        )
    return {
        "drafts": drafts,
        "items": items,
        "summary": summary,
        "later": later,
        "gaps": gaps,
        "gap_choices": choices,
        "invalid": invalid,
        "invalid_facts": invalid_facts,
    }


def emit_saved(events: Events, plan: dict, who: str) -> None:
    events.emit(
        "plan_saved",
        {
            "goal_id": plan["goal_id"],
            "version": plan["version"],
            "source": plan["source"],
            "drafts": len(plan["drafts"]),
            "invalid": plan["invalid"],
        },
        actor=who,
        # A version a planning task wrote names it, so the task's page links to the plan.
        task_id=plan.get("task_id"),
        tags={"goal_id": plan["goal_id"]},
    )


def edit(
    goal: dict,
    drafts: list[dict[str, Any]],
    who: str,
    events: Events,
    items: list[dict[str, Any]] | None = None,
) -> dict:
    """Saves an operator's edited plan as the goal's next version, valid or not: its new tasks, and its
    decisions on the goal's issues when given (items; None keeps those of the version before). The summary,
    the gaps and the issues the plan was made over are the planner's, and carry over."""
    cleaned = [plans.clean(d) for d in drafts]
    with db.session(autocommit=True) as conn:
        before = plans.latest(conn, goal["id"]) or {}
        issues = list(before.get("issues") or [])
        decided = plans.complete(
            [plans.clean_item(i) for i in items] if items is not None else list(before.get("items") or []), issues
        )
        invalid = plans.validate(
            cleaned, goal["repos"], decided, issues, split_rule.max_parts(settings()), bool(goal.get("intake_at"))
        )
        plan = plans.save(
            conn,
            goal["id"],
            cleaned,
            invalid,
            "edited",
            who,
            items=decided,
            summary=str(before.get("summary") or ""),
            gaps=list(before.get("gaps") or []),
            gap_choices=dict(before.get("gap_choices") or {}),
            issues=issues,
        )
    emit_saved(events, plan, who)
    return plan


def parent_refused(events: Events, goal_id: str, ref: str, parent: str, from_ref: str = "") -> None:
    """Records that a plan's issue was created without the goal's parent, which the tracker refused, and what a
    person does about it. from_ref: the issue the plan split into this one, "" for a new task."""
    events.emit(
        "issue_parent_refused",
        {
            "ref": ref,
            "parent": parent,
            "from_ref": from_ref,
            "goal_id": goal_id,
            "action": f"The tracker refused to make {parent}, the goal's parent, the parent of {ref}, so {ref} has "
            f"no parent. Set its parent to {parent} in the tracker, and check that the goal's parent setting names "
            "an epic of its project.",
        },
        actor="planner",
        tags={"goal_id": goal_id},
    )


def issue_body(draft: dict[str, Any], created: dict[str, str]) -> str:
    """A draft's body as its issue's: with a Depends on: line naming the issues its dependencies became."""
    names = []
    for dep in draft["depends_on"]:
        if dep in created and created[dep].startswith("github:"):
            repo, _, number = created[dep].removeprefix("github:").partition("#")
            names.append(f"#{number}" if repo.lower() == draft["repo"].lower() else f"{repo}#{number}")
        elif dep in created and created[dep].startswith("mh:"):
            # A task kept in the meta-harness is named by its whole ref, which is all it has.
            names.append(created[dep])
        elif dep in created:
            # Another tracker's issue is named by its key: jira:PROJ-12 as PROJ-12.
            names.append(created[dep].partition(":")[2])
        else:
            names.append(dep)
    body = draft["body"].rstrip()
    return f"{body}\n\nDepends on: {', '.join(names)}\n" if names else f"{body}\n"


async def _epic(goal: dict, plan: dict, writer: Any, who: str, spec: dict[str, Any] | None, label: str) -> str:
    """The ref of the epic made for the goal, when it asks for one (epics.wanted) and names no parent: one issue
    for the broad work, which the plan's tasks are created under. "" when it does not, and for a tracker that
    keeps no epics. The ref is saved as the goal's epic and its parent as soon as the epic exists, so an
    approval asked again makes no second one.

    The epic carries the goal's label. No goal takes it in as a task (epics.without)."""
    create = getattr(writer, "create_epic", None)
    if not epics.wanted(goal, spec) or create is None:
        return ""
    where = getattr(writer, "scheme", "github")
    said = [
        goal["statement"].strip(),
        "",
        f"Planned{' from the specification ' + spec['name'] if spec else ''}, as {len(plan['drafts'])} "
        f"task{'' if len(plan['drafts']) == 1 else 's'} under this issue.",
    ]
    if plan.get("summary"):
        said += ["", "## The plan", "", str(plan["summary"]).strip()]
    key = f"epic:{goal['id']}"
    signed = provenance.Provenance(
        provenance.ISSUE, goal=goal["id"], task=plan.get("task_id") or "", by=who, filing=filings.mark(key)
    )
    body = await outbound.for_tracker("\n".join(said), where, outbound.BODY, outbound.GENERATED, provenance=signed)
    title = await outbound.for_tracker(
        # The goal's title went through the writing pass when a model wrote it (drafting.cleaned), and one a
        # person wrote, or the start of their statement, is theirs: neither is rewritten here.
        goal.get("title") or goal["statement"][:80],
        where,
        outbound.TITLE,
        outbound.FIXED,
    )
    repo = sorted({d["repo"] for d in plan["drafts"]})[0]
    await writer.ensure_label(repo, label)
    # Searched under each of the goal's repos too: a Jira epic names no repo, and is listed under the first.
    epic = await filings.once(
        key, writer, repo, body, lambda: create(repo, title, body, [label]), goal["id"], label, look_in=goal["repos"]
    )
    ref = epic.ref or ref_for(epic.repo, epic.number)
    await asyncio.to_thread(epics.keep, goal["id"], ref)
    return ref


async def approve(
    goal: dict,
    writer: IssueWriter,
    events: Events,
    who: str,
    tracked: bool = True,
    originals: Any = None,
    spec: dict[str, Any] | None = None,
) -> dict:
    """Applies the goal's plan. Its new tasks become issues, in dependency order, with the goal's label, in
    the tracker `writer` writes to: the goal's own, or the meta-harness's (tracked says which, for the
    record). Then each decision on an issue the goal already had is settled: a kept one is taken into the goal
    with what the plan says it waits on, a split one is replaced by its new tasks, and one left out is removed.
    Returns the plan with the issue each new task became.

    spec: the specification the goal was created with, if any. Such a goal's new tasks are created under one
    epic that stands for the whole, made here when the goal names no parent of its own.

    Each issue is noted as soon as it exists, so an approval the tracker interrupted is asked again and
    carries on from the next task, making none twice. Settling a decision twice changes nothing.

    Raises:
        PlanError: The goal has no plan, the plan is invalid, or the tracker refused: its reason is given.
    """

    def load() -> dict | None:
        with db.session(autocommit=True) as conn:
            return plans.latest(conn, goal["id"])

    plan = await asyncio.to_thread(load)
    if plan is None:
        raise PlanError("the goal has no plan yet: its planning task has not ended")
    if plan["invalid"]:
        raise PlanError(f"the plan cannot be approved: {'; '.join(plan['invalid'])}")
    # Looked at again here: a draft may have been edited since its planning run ended.
    status = await ready.asked_for(writer)
    if status and (lacking := ready.incomplete(plan["drafts"])):
        raise PlanError(
            f"the plan cannot be approved: its new issues go to {status}, so each must be complete, and "
            f"{'; '.join(lacking)}. Then approve again"
        )
    label = goal["label"] or goal_label(goal)
    # The issue the goal's tracker settings name to hold its plan's issues; only the goal's own tracker has it.
    parent = str((goal.get("tracker_settings") or {}).get("parent") or "").strip() if tracked else ""
    if tracked and not parent and plan["drafts"]:
        # One epic for the whole, when the goal asks for it, with its tasks created under it.
        parent = await _epic(goal, plan, writer, who, spec, label)
    under = {"parent": parent} if parent else {}
    created: dict[str, str] = dict(plan["created"])
    # Each new task that takes the place of an issue the plan split, and that issue: its body says where it came from.
    origin = {
        draft_id: item["ref"]
        for item in plan.get("items") or []
        if item["decision"] == plans.SPLIT
        for draft_id in item["replaced_by"]
    }
    try:
        for repo in sorted({d["repo"] for d in plan["drafts"]}):
            await writer.ensure_label(repo, label)
        for draft in plans.ordered(plan["drafts"]):
            if draft["draft_id"] in created:
                continue
            labels = list(dict.fromkeys([label, *draft["labels"]]))
            # The draft's body goes through the writing pass before it becomes an issue. The plan keeps the
            # draft as it was approved; the pass's record says what changed.
            where = getattr(writer, "scheme", "github")
            checked = await outbound.for_tracker(draft["body"], where, outbound.BODY, outbound.GENERATED)
            payload = writing.record(
                "issue", outbound.writing_outcomes([checked]), goal_id=goal["id"], draft_id=draft["draft_id"]
            )
            if payload:
                events.emit("writing_checked", payload, actor="planner", tags={"goal_id": goal["id"]})
            text = issue_body({**draft, "body": str(checked)}, created)
            if draft["draft_id"] in origin:
                text = splits.with_origin(text, origin[draft["draft_id"]])
            # Last, after the writing pass: the issue says which goal's plan, drafted by which planning task and
            # approved by whom, it came from. The lines added here are fixed, so the whole goes out as composed.
            # Its filing's key names the plan version and the draft: an approval cut between the tracker's answer
            # and the note below finds the issue by it, and files none twice (filings.py).
            key = f"plan:{goal['id']}:{plan['version']}:{draft['draft_id']}"
            signed = provenance.Provenance(
                provenance.ISSUE, goal=goal["id"], task=plan.get("task_id") or "", by=who, filing=filings.mark(key)
            )
            text = await outbound.for_tracker(text, where, outbound.BODY, outbound.FIXED, provenance=signed)
            # The title had its writing pass when the plan was saved (plain_plan), and a person may have edited
            # it since: it is filed as it stands.
            title = await outbound.for_tracker(draft["title"], where, outbound.TITLE, outbound.FIXED)
            issue = await filings.once(
                key,
                writer,
                draft["repo"],
                text,
                functools.partial(writer.create_issue, draft["repo"], title, text, labels, **under),
                goal["id"],
                label,
                parent=parent,
            )
            ref = issue.ref or ref_for(draft["repo"], issue.number)
            created[draft["draft_id"]] = ref
            if parent and getattr(issue, "parent", None) != parent:
                parent_refused(events, goal["id"], ref, parent, origin.get(draft["draft_id"], ""))

            # What it waits on, as refs: the plan's word, kept beside the Depends on: line in its text, which a
            # tracker reads only for its own kind of issue.
            waits = [created.get(dep, dep) for dep in draft["depends_on"]]

            def note(
                draft_id: str = draft["draft_id"], ref: str = ref, repo: str = draft["repo"], waits: list[str] = waits
            ) -> None:
                with db.session(autocommit=True) as conn:
                    plans.record_created(conn, goal["id"], plan["version"], draft_id, ref)
                    store.add_refs(conn, goal["id"], [(ref, repo)])
                    store.plan_keep(conn, goal["id"], ref, repo, [w for w in waits if ":" in w])

            await asyncio.to_thread(note)
            events.emit(
                "issue_added",
                {"ref": ref, "goal_id": goal["id"]},
                actor=who,
                tags={"goal_id": goal["id"]},
            )
            # Assigned once it is noted, so a person the tracker refuses never costs the issue: it is reported.
            await assignees.assign_new(goal, writer, ref, events)
            await ready.make_ready(goal, writer, ref, events)
    except TrackerError as err:
        made = f" after creating {len(created)} of {len(plan['drafts'])} issues" if created else ""
        raise TrackerRefused(f"{REFUSED}{made}: {err}. Approve again to carry on") from err
    repo_of = {issue["ref"]: issue["repo"] for issue in plan.get("issues") or []}

    def settle() -> None:
        with db.session(autocommit=True) as conn:
            plans.set_tracked(conn, goal["id"], plan["version"], tracked)
            for item in plan.get("items") or []:
                ref, repo = item["ref"], goal_repos.item_repo(goal["repos"], repo_of.get(item["ref"]))
                # The kind is the item's own field (plans.kind_of): the reason's words had the writing pass.
                if plans.left_for_person(item):
                    step, fix_at = person_steps.step(item["reason"])
                    held = f"{person_steps.PREFIX} {step}"
                    # Its readers are told the step as any held issue's are told why (tracker_replies.py).
                    if store.plan_for_person(conn, goal["id"], ref, repo, held, fix_at):
                        # The goal's own System health problem is setup from now on: no fix starts on it.
                        health_store.left_for_person(conn, ref, goal["id"], fix_at)
                elif plans.left_for_repo(item):
                    # It stays the goal's, held for its repo since the plan was saved (issue_repo.hold), or
                    # placed in a repo since then. Approving the plan changes neither.
                    continue
                elif item["decision"] == plans.LEAVE_OUT:
                    store.plan_leave_out(conn, goal["id"], ref, repo)
                elif item["decision"] == plans.SPLIT:
                    into = [created[d] for d in item["replaced_by"] if d in created]
                    store.plan_split(
                        conn, goal["id"], ref, repo, into, splits.plan_reason(len(into), item["reason"] or "")
                    )
                else:
                    store.plan_keep(conn, goal["id"], ref, repo, [created.get(d, d) for d in item["depends_on"]])

    try:
        await asyncio.to_thread(settle)
    except store.GoalError as err:
        raise PlanError(
            f"the plan cannot be applied: {err}. Remove that issue from the plan, then approve again"
        ) from err
    # Each split issue's readers learn where its work went.
    for item in plan.get("items") or []:
        if item["decision"] == plans.SPLIT and (into := [created[d] for d in item["replaced_by"] if d in created]):
            # The issue it split is the goal's tracker's, wherever the new tasks were written.
            await splits.announce(originals or writer, item["ref"], into, goal_id=goal["id"], by=who)
    events.emit(
        "plan_approved",
        {"goal_id": goal["id"], "version": plan["version"], "issues": list(created.values())},
        actor=who,
        tags={"goal_id": goal["id"]},
    )
    return {**plan, "created": created}
