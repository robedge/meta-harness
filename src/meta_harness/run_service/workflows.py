"""The RunTask workflow: prepare, route, then the run loop over the tier's candidates.

The design's section 6.3. The route activity asks the ai-api-unified router
for the task's tier and the tier's candidates, each a harness profile and a
model. The workflow runs one run_harness activity per candidate, and its
Decide step reads how each run ended, asking supervisor/failures.py (of_run)
whose a failure is and what comes next:

- FINISHED ends the loop, and the task completes.
- A failure on Muxxy's side keeps the run, its sandbox and its model: a
  timeout or lost heartbeat, a worker's stop, a sandbox, harness server or
  HTTP Gateway that did not answer, or a run that ended harness_error or
  server_shutdown. The workflow waits and takes the same run up again by its
  run id, up to WORKER_RESTARTS times. Then the task goes back to the queue as
  failing outside it, naming the cause (behind the run-failure-owner patch).
  A worker's stop, which a deploy causes, spends none of the run's tries:
  Temporal's next attempt goes on from the last heartbeat, and the run has
  WORKER_RESTARTS more attempts for stops (behind the run-stop-keeps-tries
  patch). The workflow takes the run up again only once those are used.
  The task's retry then goes on from the run's work on the same model, not
  from the base (_kept_work, behind the retry-keeps-work patch).
- The model provider's failure (model_error) tries the next candidate, and so
  does a run that lost a service it was given, whose sandbox cannot be kept.
- A run that ended on a limit (max_turns, max_minutes, spend_limit) is final,
  and so is a refused configuration. Trying another candidate after a run
  spent its budget would spend it again.

When a tier's candidates are used up and the router's on_exhausted is
escalate, the workflow routes again one tier up, under the task's ceiling.
A pinned task runs its one pair, with no routing and no escalation.

A repo task's runs each start from a fresh clone of the repo. When a run
finishes, the publish activity commits pi's changes to the branch mh/<REF>,
pushes it and opens the pull request. A finished run that changed nothing
fails the task.

Then the review loop (docs/technical-design.md, Review loop) runs on the pull
request, in this workflow:

1. wait_checks waits for the code host's checks on the head commit.
2. Failed checks go to a fix run. Passing checks, or none, go to a review run
   on the first reviewer pair in config/task_policy.json whose model did not
   write the pull request, on the pull request's branch. Its submit_review
   verdict is posted on the pull request.
3. A clean verdict ends the loop. A changes verdict goes to a fix run: the
   pair that wrote the pull request, in a new pi session on the branch, whose
   publish pushes to the same branch. Then back to step 1.

4. After a clean review, when the task's goal has auto_merge on, merge_pr
   merges the pull request at the reviewed head commit. A commit that landed
   after the review goes back to step 1, so it is checked and reviewed too, and
   so does a branch merge_pr brought the base's newest commits into: merges
   are one at a time per repo, each on a head that holds the base. A conflict
   with the base goes to a fix run that resolves the merge the host started,
   and back to step 1. A merge asked for again (an operator's, or the
   supervisor's) that meets a conflict starts with that fix run, before any
   review.

The loop ends review_unresolved after max_rounds fix runs, when the task's
spend limit is used up, when a fix run changes nothing, or when no reviewer
pair returns a verdict. A merged pull request ends the task closed. A clean
one that does not merge (auto_merge off, no goal, or GitHub refusing) ends it
ready, with the reason.

Before each run of a Task API task, record_prompt records the run's filled-in
prompt as run_prompt (behind the run-prompt patch), so an operator can tell a
bad prompt from a bad model.

The task's spend limit covers all its runs: each run's grant gets what the
earlier runs left, or the task's share of what its goal has left when that is
less. A task with too little for its next run holds for an operator, who
raises the limit or ends it (budget_activities.py). A run run_harness gave up on still counts, from what
cleanup_run reads off its grant, and so does a run canceled with its workflow (behind the canceled-run-cost
patch). A run whose cost no one could learn counts its whole spend limit (behind the unknown-run-cost patch), and
so does a canceled run whose cleanup failed (behind the canceled-cleanup-cost patch). So does a failed run whose
cleanup failed, which then ends the task as run_cleanup_failed, a person's to retry (behind the failed-cleanup-cost
patch). A run's record is tried until it is stored (RUN_COST_RETRY), so an outage never drops its cost.

When a task's pull request merges or closes outside Muxxy, the Task Manager cancels its workflow with a reason
that says so (supervisor/pulls.py). The run stops and is counted as for any cancel, and the task ends as that end:
closed when it merged, canceled when it was closed without merging (behind the pr-ended-outside patch).

Workflow code runs in the SDK's sandbox and must be deterministic: no I/O, no
clocks, no subprocesses. All of that lives in the activities. The activity and
payload modules are passed through the sandbox so it does not reload them.

workflow.logger skips its output while the worker replays history, so each
step logs once, when it first runs. A worker that picks the workflow up from
history prints one line saying it replayed.
"""

import asyncio
import itertools
import json
import re
from collections.abc import Iterator, Sequence
from dataclasses import replace
from datetime import timedelta
from decimal import Decimal
from typing import Any

from temporalio import workflow
from temporalio.common import RetryPolicy
from temporalio.exceptions import ActivityError, ApplicationError, CancelledError, TimeoutError

with workflow.unsafe.imports_passed_through():
    from meta_harness.said import capped, happened, kind_text, stopped_facts
    from meta_harness.run_service.activities import (
        HELD_FOR_OPERATOR,
        NOT_TAKEN,
        REPO_TEMPLATES,
        cleanup_run,
        deliver_message,
        goal_auto_merge,
        goal_merge_opens,
        loop_prompt,
        merge_pr,
        post_review,
        review_follow_ups,
        prepare,
        publish,
        review_policy,
        route,
        run_harness,
        base_health,
        repair_base,
        asks_nobody,
        security_prompt,
        keep_security_review,
        post_comment,
        wait_checks,
        wait_merge_checks,
    )
    from meta_harness.run_service.base_activities import bring_base
    from meta_harness.run_service.base_checks import (
        BaseChecksRequest,
        BaseChecksResult,
        known_base_checks,
        run_base_checks,
        said_to_run,
    )
    from meta_harness.run_service.pause_activities import keep_paused_work
    from meta_harness.supervisor import failures, pulls
    from meta_harness import outside
    from meta_harness.run_service.budget_activities import (
        BudgetHold,
        ParallelRequest,
        budget_hold,
        goal_budget,
        goal_parallel_budget,
    )
    from meta_harness.run_service.prompt_activities import RunPromptRecord, loop_template, record_prompt
    from meta_harness.run_service import run_provenance
    from meta_harness.run_service.security_review import TEMPLATE as SECURITY_TEMPLATE
    from meta_harness.run_service.resume_activities import ResumeState, resume_state
    from meta_harness.run_service.restart_activities import RestartRequest, close_for_restart
    from meta_harness.money import usd
    from meta_harness import budget_request
    from meta_harness.run_service.shared import (
        FollowUpsRequest,
        ALREADY_DONE,
        ASKED_CHECKS,
        ASKED_CONFLICT,
        ASKED_FINDINGS,
        ASKED_SECURITY,
        ALREADY_DONE_REASON,
        NEEDS_PERSON,
        needs_person,
        Attempt,
        BaseHealthRequest,
        BaseRepairRequest,
        SecurityRequest,
        SecurityResult,
        SecurityVerdict,
        BaseRequest,
        CommentRequest,
        DeliverRequest,
        OperatorMessage,
        ChecksRequest,
        ChecksResult,
        LoopPromptRequest,
        MergeChecksRequest,
        ref_for,
        MergeRequest,
        NO_REVIEWER,
        WAITS_FOR_BASE,
        WORK_RUNS,
        MergeResult,
        PostReviewRequest,
        AttemptRecord,
        Candidate,
        PublishedRecord,
        RouteRecord,
        TaskStatusRequest,
        HarnessRequest,
        HarnessResult,
        PreparedRun,
        PublishRequest,
        PublishResult,
        ReviewPolicy,
        RouteRequest,
        RouteResult,
        RunTaskInput,
        RunTaskResult,
        run_id_for,
    )
    from meta_harness.run_service.task_activities import (
        load_task,
        record_attempt,
        record_published,
        record_route,
        set_task_status,
    )

TASK_API_TIMEOUT = timedelta(seconds=30)
# A refused call fails at once (task_activities marks it non-retryable); an unreachable task service is retried.
TASK_API_RETRY = RetryPolicy(initial_interval=timedelta(seconds=2), maximum_attempts=10)
RECORD_TIMEOUT = timedelta(seconds=30)
RECORD_RETRY = RetryPolicy(initial_interval=timedelta(seconds=2), maximum_attempts=10)
# A run's record holds what it spent, which its task and goal add up: it is tried until it is stored, so an outage
# makes it late and loses nothing. A refusal (non-retryable) still fails at once.
RUN_COST_RETRY = RetryPolicy(
    initial_interval=timedelta(seconds=2), maximum_interval=timedelta(minutes=1), maximum_attempts=0
)
PREPARE_TIMEOUT = timedelta(seconds=30)
PREPARE_RETRY = RetryPolicy(maximum_attempts=3)
ROUTE_TIMEOUT = timedelta(seconds=60)
ROUTE_RETRY = RetryPolicy(maximum_attempts=3, non_retryable_error_types=["HarnessConfigError"])
CLEANUP_TIMEOUT = timedelta(seconds=60)
PUBLISH_TIMEOUT = timedelta(minutes=2)
PUBLISH_RETRY = RetryPolicy(initial_interval=timedelta(seconds=5), maximum_attempts=3)
# A run_harness attempt may take its profile's max_minutes plus this much: the clone, the per-run
# sandbox's start, and the Collect step after pi stops at its own limit.
HARNESS_GRACE = timedelta(minutes=10)
# The limit for a profile that names no max_minutes.
DEFAULT_RUN_MINUTES = 30
# A worker that stops heartbeating for this long is treated as gone, and the attempt is retried.
HARNESS_HEARTBEAT_TIMEOUT = timedelta(seconds=10)
HARNESS_RETRY = RetryPolicy(
    initial_interval=timedelta(seconds=2),
    maximum_attempts=3,
    non_retryable_error_types=["HarnessConfigError"],
)
# The failure a run activity ends with when its worker shuts down, how many times one run is taken up again
# after a failure on Muxxy's side (failures.of_run), and how long the workflow waits before each.
WORKER_SHUTDOWN = "WorkerShutdown"
WORKER_RESTARTS = 5
# How much of what the check of the base branch found is kept as a task's reason.
ALREADY_DONE_CHARS = 1200
WORKER_RESTART_WAIT = timedelta(seconds=20)
# How long an operator message waits before it is offered again to a run whose harness server did not take it: the
# run's sandbox is still starting. Short, since a pause's stop that waits lets the run spend; each offer is one look
# at the run's container.
MESSAGE_AGAIN = timedelta(seconds=5)
# How many times a message is offered to a run that has started and not taken it: about ten minutes, as long as the
# clone and the sandbox's start may take (HARNESS_GRACE). A server that has not taken it by then never will.
MESSAGE_OFFERS = 120
# The kinds of run a paused goal stops: one that writes code. A review, a check run or a merge goes on (VL-15196).
# The same kinds a message steers (shared.WORK_RUNS).
PAUSES = WORK_RUNS
# How the harness ends a run stopped after its turn on an operator's word, which a pause sends.
STOPPED_BY_OPERATOR = "stopped_by_operator"
# What a run that goes on after its goal resumed is told first, when the paused run left work.
RESUMED = (
    "Your goal was paused partway through this task, and is running again. The work done before the pause is "
    "in the workspace, not yet committed. Read it first, then finish the task.\n\n"
)
# What a run that goes on from its task's last try is told first, when that try stopped on a failure that was not
# the work's (failures.goes_on) and left work.
RETRIED = (
    "The last try at this task stopped when a system it needed failed. The work it did before it stopped is in the "
    "workspace, uncommitted. Read it first, then finish the task.\n\n"
)
# The review loop's steps. A repo's checks may take a while; wait_checks heartbeats while it polls.
CHECKS_TIMEOUT = timedelta(minutes=75)
CHECKS_HEARTBEAT_TIMEOUT = timedelta(minutes=2)
# Longer than wait_merge_checks's own 120 minutes, which ends the wait with a result.
MERGE_CHECKS_TIMEOUT = timedelta(minutes=125)
# How often a merge waiting for the base's own checks looks again.
BASE_HEALTH_POLL_MINUTES = 1
# How long a task held for budget waits for an operator before it ends as it would have. It holds its repo-area
# lock and its place in the parallel limit while it waits.
BUDGET_HOLD = timedelta(hours=24)
# How long a push waits for a person to approve its change to a workflow file. The task keeps its place meanwhile.
APPROVAL_HOLD = timedelta(hours=24)
# How often a task held for its goal's budget looks again, so raising the goal's budget lets its tasks go on.
BUDGET_RECHECK = timedelta(minutes=5)
# The least a run is started with. A run given less ends on its spend limit before it can do anything.
MIN_RUN_USD = Decimal("0.10")
CODE_HOST_TIMEOUT = timedelta(minutes=2)
# The base's checks, in a sandbox of their own: a clone, the sandbox's start, and each check at its own limit.
BASE_CHECKS_TIMEOUT = timedelta(hours=2)
BASE_CHECKS_HEARTBEAT = timedelta(minutes=2)
CODE_HOST_RETRY = RetryPolicy(initial_interval=timedelta(seconds=5), maximum_attempts=5)


def adds_guidance(repo: str, kind: str, template: str) -> bool:
    """Whether a run adds an AGENTS.md to a repo that has none: a coding run, not a review, a fix or a plan. A
    workflow that started under the coding prompt of the release before keeps that prompt's name, so it counts."""
    return bool(repo) and kind == "task" and template in REPO_TEMPLATES


def gets_guidance(repo: str, template: str) -> bool:
    """Whether a run is given the repository's AGENTS.md files: every run on a repo but the security review."""
    return bool(repo) and template != SECURITY_TEMPLATE


# What a fix run is asked when a security review did not pass a pull request, above the review's findings.
SECURITY_ASKS = (
    "A security review did not pass this pull request, so it was not merged. It changes files that run with "
    "the control plane's own access once merged. Fix each finding. If the task does not need a change to those "
    "files, take it out."
)

# The patch behind which a fix round asked only for failed checks that changes nothing runs those checks once more at
# the same head, and their result decides (RunTask._fix, _review_loop). A workflow from before it ends the loop there.
CHECKS_AGAIN_PATCH = "fix-changed-nothing-checks-again"
# Who makes a sent-back task's fix runs, as the status that sends it back to review records it (RunTask._fix_author):
# a pair routed at the task's floor, above the tier its work was written at, or the pair that wrote it, when routing
# gave none stronger. said.py FIXES_BY words each. A task whose floor is not above that tier records neither.
FIXES_STRONGER = "stronger"
FIXES_SAME = "same"


@workflow.defn
class RunTask:
    def __init__(self) -> None:
        self._current_run_id: str | None = None
        self._task_id = ""
        # What is known of the repo's standing checks on its base branch, once asked, and the activity still
        # running the ones with no result (run_service/base_checks.py).
        self._base_asked = False
        self._base = BaseChecksResult()
        self._base_run = None
        # The task's goal, for the publish activity's provenance headers.
        self._goal_id = ""
        self._route_no = 0
        # Operators' messages to the runs in progress, in the order they came, until each is handed over, with the
        # run each is for: a pause's stop names its run, and "" goes to the runs in progress when it is handed over.
        self._messages: list[tuple[OperatorMessage, str]] = []
        # The attempt an operator picked, when the task made several at once.
        self._chosen: int | None = None
        # An operator's answer to a budget hold: "raise", "raise:<new spend limit>" or "end".
        self._budget_answer: str | None = None
        # Whether an operator approved a change to a workflow file since the push was last tried. Only a word to
        # try again: the push itself reads whether that exact change was approved.
        self._workflow_approved = False
        # Set once a budget hold ended with no more budget: the task then ends, and never holds again.
        self._budget_ended = False
        # Whether that hold was for the goal's budget, and how it ended (_no_grant). Data only.
        self._ended_hold: tuple[bool, str] | None = None
        self._task_type = ""
        # The repos the task's runs read besides their own (TaskSpec.reads).
        self._reads: list[str] = []
        # An operator's words on a review held for them, as they came: "dismiss:<round>:<n>:<why>", "proceed:<round>".
        self._review_words: list[str] = []
        # The operator who took the review over ("" when no one has), and their verdict once they give it, as
        # JSON: {"keep": [the agent's findings they keep, from 1], "findings": [their own]}.
        self._review_claim = ""
        self._operator_verdict: str | None = None
        # What the Task API task came from, and each of its runs' provenance by run id, built as the run starts.
        self._origin: run_provenance.TaskOrigin | None = None
        self._provenance: dict[str, dict] = {}
        # The kind and facts of how the task ends (said.py KINDS), set where its outcome is decided and read when
        # its status is written. Data only: no activity, timer or signal changes, so replay is unaffected.
        self._why: tuple[str, dict] | None = None
        # Why the last run that never ended stopped: the type of the error run_harness raised, or, for a run that got
        # no grant to start with, failures.NO_GRANT or GOAL_BUDGET_ENDED (_stopped_by, _no_grant).
        self._cause = ""
        # The cause of the last run's failure on Muxxy's side, once taking the run up again did not get it past
        # (failures.of_run); "" for any other end. Data only, set and read in the same step.
        self._outside = ""
        # The runs that failed and whose cleanup failed too, so each counts its whole spend limit and ends the task
        # once it is recorded (_try, _unclosed_end). Data only.
        self._unclosed: set[str] = set()
        # The goal is paused (operator_message "pause", until "resume"): no coding or fix run starts, and one
        # running stops after its current turn and holds (VL-15196). Data only until a pause signal arrives.
        self._goal_paused = False
        # The runs asked to stop because their goal was paused, so each one's stop holds instead of publishing.
        self._pause_stopping: set[str] = set()
        # Each such stop, by the run it is handed to, until that run's harness server takes it or it is dropped: a
        # resume before then withdraws it. Under "" before every-run-in-progress, which handed it to the run named
        # when its turn came.
        self._pause_stops: dict[str, OperatorMessage] = {}
        # Whether a run waits out its paused goal and says so on the task, so parallel attempts hold once.
        self._holding = False
        # Each run from when it is named until _try returns: "" until its run_harness starts, then its kind (only a
        # coding or fix run pauses). A message for one of them waits for its harness server to take it; a message
        # for any other run is for one that ended. Data only: set where the run starts and ends.
        self._live: dict[str, str] = {}
        # The runs whose cancel was counted (_record_canceled), so a run is counted once wherever its cancel came.
        self._canceled_runs: set[str] = set()
        # The run a retried task's first run goes on from, and that run's pair, when the task was sent back after a
        # failure that was not the work's and the run left work (_kept_work). Data only: set where it is decided.
        self._go_on: tuple[str, Candidate] | None = None

    @workflow.signal
    def operator_message(self, message: OperatorMessage) -> None:
        """An operator's message for the runs in progress, or stop, or the pick among parallel attempts. The
        scheduler sends it from the task service."""
        if message.when == "choose":
            self._chosen = int(message.text)
            return
        if message.when == "budget":
            self._budget_answer = message.text
            return
        if message.when == "workflow":
            self._workflow_approved = True
            return
        if message.when == "pause":
            # The goal was paused: each coding or fix run in progress stops after its current turn and holds, the
            # task's one run or each of its parallel attempts. Behind a patch: before it, the stop went only to the
            # run the task named, and parallel attempts name none, so a pause stopped none of them.
            self._goal_paused = True
            if workflow.patched("every-run-in-progress"):
                for run_id, kind in self._live.items():
                    if kind in PAUSES and run_id not in self._pause_stopping:
                        self._stop_for_pause(message.message_id, run_id, run_id)
            elif self._current_run_id and self._live.get(self._current_run_id) in PAUSES and not self._pause_stopping:
                self._stop_for_pause(message.message_id, self._current_run_id, "")
            return
        if message.when == "resume":
            self._goal_paused = False
            return
        if message.when == "review":
            # An operator review: "claim:<who>", "release", "verdict:<json>". Any other word is for a held review.
            kind, _, rest = message.text.partition(":")
            if kind == "claim":
                self._review_claim = rest
            elif kind == "release":
                self._review_claim = ""
            elif kind == "verdict":
                self._operator_verdict = rest
            else:
                self._review_words.append(message.text)
            return
        self._messages.append((message, ""))

    def _stop_for_pause(self, message_id: int, run_id: str, to: str) -> None:
        """Asks a run to stop after its turn because its goal was paused, so its stop holds instead of publishing.
        to: the run the stop is handed to, or "" for the run the task names when the stop's turn comes."""
        stop = OperatorMessage(message_id, "", "stop")
        self._pause_stopping.add(run_id)
        self._pause_stops[to] = stop
        self._messages.append((stop, to))

    def _in_progress(self) -> list[str]:
        """The runs a message goes to: every run in progress, which is several while parallel attempts run. Behind
        a patch: before it, a message went only to the run the task named, and parallel attempts name none."""
        if workflow.patched("every-run-in-progress"):
            return list(self._live)
        return [self._current_run_id] if self._current_run_id else []

    async def _deliver_messages(self) -> None:
        """Hands each operator message to the runs in progress, as it comes and in order, for the life of the
        workflow. Parallel attempts each take it at once, so none waits for another's sandbox to start."""
        while True:
            await workflow.wait_condition(lambda: bool(self._messages))
            message, to = self._messages.pop(0)
            runs = [to] if to else self._in_progress()
            if not runs:
                workflow.logger.info("operator message %s: no run in progress", message.message_id)
                continue
            if len(runs) == 1:
                await self._deliver(message, runs[0])
            else:
                await asyncio.gather(*(self._deliver(message, run_id) for run_id in runs))
            if self._pause_stops.get(to) is message:
                del self._pause_stops[to]

    async def _deliver(self, message: OperatorMessage, run_id: str) -> None:
        """Hands one message to the run's harness server. A server that did not take it (NOT_TAKEN), because the
        run's sandbox is still starting, is offered it again while the run goes on: once the run has started, and
        then every MESSAGE_AGAIN, up to MESSAGE_OFFERS times. So a message or a pause sent then reaches the run. One
        the run never took is dropped once the run ends, and the log says so. A pause's stop is withdrawn when the
        goal resumes before the run took it. Behind a patch, asked for only when a server did not take a message, so
        a workflow that never met that replays as it ran."""
        offers, told = 0, False
        while not self._withdrawn(message):
            try:
                said = await self._activity(
                    deliver_message,
                    DeliverRequest(run_id=run_id, message=message),
                    start_to_close_timeout=timedelta(seconds=30),
                    retry_policy=RetryPolicy(maximum_attempts=3),
                )
            except ActivityError as err:
                workflow.logger.warning(
                    "operator message %s not delivered: %s",
                    message.message_id,
                    err.cause or err,
                    extra={"problem": "outside"},
                )
                return
            if not said.startswith(NOT_TAKEN) or not workflow.patched("message-waits-for-run"):
                workflow.logger.info("operator message %s: %s", message.message_id, said)
                return
            if run_id not in self._live:
                workflow.logger.info("operator message %s: %s, and the run has ended", message.message_id, said)
                return
            if not told:
                workflow.logger.info(
                    "operator message %s: %s, so it waits for the run's sandbox", message.message_id, said
                )
                told = True
            if not self._live[run_id]:
                # The run is named and has not started: its prompt is being recorded, or it holds for its paused goal.
                await workflow.wait_condition(lambda: self._live.get(run_id) != "")
                continue
            offers += 1
            if offers > MESSAGE_OFFERS:
                workflow.logger.warning(
                    "operator message %s not delivered: %s",
                    message.message_id,
                    f"{said}, {MESSAGE_OFFERS} times while the run went on",
                    extra={"problem": "outside"},
                )
                return
            try:
                await workflow.wait_condition(lambda: run_id not in self._live, timeout=MESSAGE_AGAIN)
            except asyncio.TimeoutError:
                pass

    def _withdrawn(self, message: OperatorMessage) -> bool:
        """Whether the message is a pause's stop that the run did not take before its goal resumed. The run then
        goes on, so the stop is not sent. Behind _deliver's patch, asked for only then."""
        to = next((run_id for run_id, stop in self._pause_stops.items() if stop is message), None)
        if to is None or self._goal_paused or not workflow.patched("message-waits-for-run"):
            return False
        if to:
            self._pause_stopping.discard(to)
        else:
            self._pause_stopping.clear()
        workflow.logger.info("operator message %s: the goal resumed before the run took its stop", message.message_id)
        return True

    @workflow.query
    def current_run_id(self) -> str | None:
        """The run the task is on now, so `make watch` and `make status` find its per-run sandbox: while parallel
        attempts run, which name no run, the first still going."""
        return self._current_run_id or next(iter(self._live), None)

    @workflow.run
    async def run(self, request: RunTaskInput) -> RunTaskResult:
        """A task from the Task API, or a task the caller's REF and text describe.

        A Task API task is loaded from the task service and moved through its
        statuses: running while its runs go, then ready with its pull request,
        failed, or canceled. Its routing and runs are recorded as they happen.
        """
        if not request.task_id:
            return await self._run_loop(request)
        self._task_id = request.task_id
        # Behind a patch: workflows started before it have no message delivery, and replay as they ran.
        if workflow.patched("operator-messages"):
            asyncio.ensure_future(self._deliver_messages())
        spec = await self._activity(
            load_task, request.task_id, start_to_close_timeout=TASK_API_TIMEOUT, retry_policy=TASK_API_RETRY
        )
        request = RunTaskInput(
            task=spec.description,
            title=spec.title,
            repo=spec.repo,
            checks=spec.checks,
            pin=spec.pin,
            floor=spec.floor,
            ceiling=spec.ceiling,
            spend_limit_usd=spec.spend_limit_usd,
            closes=spec.closes,
            task_id=spec.task_id,
            goal_id=spec.goal_id,
            attempts=spec.attempts,
            resume=spec.resume,
            resume_by=spec.resume_by,
            retries=spec.retries,
            task_type=spec.task_type,
        )
        self._task_type = spec.task_type
        self._reads = list(spec.reads)
        self._origin = run_provenance.TaskOrigin(
            task_id=spec.task_id,
            goal_id=spec.goal_id,
            issue=spec.external_ref,
            parent_task_id=spec.parent_task_id,
            task_type=spec.task_type,
            repo=spec.repo,
            retries=spec.retries,
        )
        self._goal_id = spec.goal_id or ""
        again = f" again (retry {spec.retries})" if spec.retries else ""
        started = {"retries": spec.retries} if spec.retries else {}
        await self._task_status("running", f"Muxxy started the task's run{again}", kind="run_started", facts=started)
        try:
            result = await self._run_loop(request)
        except asyncio.CancelledError:
            await self._end_canceled()
            raise
        except ActivityError as err:
            if isinstance(err.cause, CancelledError):
                await self._end_canceled()
            else:
                kind, facts = _error_kind(err.cause or err)
                self._log_failed(kind, err.cause or err)
                await self._task_status("failed", capped(str(err.cause or err)), kind=kind, facts=facts)
            raise
        except ApplicationError as err:
            kind, facts = self._why or _error_kind(err)
            self._log_failed(kind, err)
            await self._task_status("failed", capped(str(err)), kind=kind, facts=facts)
            raise
        pr_url = result.published.pr_url if result.published else ""
        kind, facts = self._why or ("run_finished", {})
        facts = {**_pr_facts(pr_url), **facts}
        if result.outcome == "review_unresolved":
            # How a run ended is the task's own state: INFO, and no System health problem.
            workflow.logger.info("%s ended review_unresolved: %s", self._where(), result.outcome_reason)
            await self._task_status("review_unresolved", result.outcome_reason, pr_url, kind=kind, facts=facts)
        elif result.outcome in ("merged", "planned", ALREADY_DONE, NEEDS_PERSON):
            await self._task_status("closed", result.outcome_reason, pr_url, kind=kind, facts=facts)
        elif result.outcome == "merge_checks_failed":
            workflow.logger.info("%s failed: %s", self._where(), result.outcome_reason)
            await self._task_status("failed", capped(result.outcome_reason), pr_url, kind=kind, facts=facts)
        elif pr_url:
            if result.outcome == "unreviewed" or "GitHub would not merge" in result.outcome_reason:
                workflow.logger.info("%s ended %s: %s", self._where(), result.outcome, result.outcome_reason)
            reason = result.outcome_reason or "the run finished"
            await self._task_status("ready", reason, pr_url, kind=kind, facts=facts)
        else:
            await self._task_status("closed", "the run finished", kind="run_finished")
        return result

    async def _end_canceled(self) -> None:
        """Ends the task as its cancel says. A cancel the Task Manager sent because the task's pull request merged
        or closed outside Muxxy ends it as that end (supervisor/pulls.py end_of): closed when it merged, canceled as
        closed without merging. Its run was stopped and counted as for any cancel. Any other cancel ends it canceled.
        Behind a patch, asked for only on the Task Manager's cancel, so every other workflow replays as it ran."""
        state, pr_url = pulls.ended_outside(workflow.cancellation_reason())
        if state and workflow.patched("pr-ended-outside"):
            status, reason = pulls.end_of(state)
            # The task's own state, which a person changed on the code host: INFO, and no System health problem.
            workflow.logger.info("%s: its pull request %s outside Muxxy, so it ends %s", self._where(), state, status)
            await self._task_status(
                status,
                reason,
                pr_url,
                kind="pull_merged_outside" if state == "merged" else "pull_closed_outside",
            )
            return
        await self._task_status("canceled", "the task was canceled", kind="run_canceled")

    def _because(self, kind: str, **facts: Any) -> None:
        """Records the kind and facts of how the task ends (said.py KINDS), for the status the workflow writes
        when it does."""
        self._why = (kind, {key: value for key, value in facts.items() if value not in (None, "", [], ())})

    def _stopped_by(self, harness: HarnessResult | None) -> str:
        """Why the last run stopped, as the `cause` fact of a stop whose cause differs from record to record
        (failures.RECORDS_CAUSE): its end reason when it ended, else the type of the error it raised, or why it got
        no grant to start with (_no_grant)."""
        return harness.end_reason if harness is not None else self._cause

    def _holds(self) -> bool:
        """Whether this task holds for budget rather than ending when it runs out. Behind a patch: a workflow
        from before it ends, as it always did."""
        # A deploy's smoke task never holds: nobody is there to answer, and the deploy is waiting.
        if self._task_type == "smoke":
            return False
        return bool(self._task_id) and not self._budget_ended and workflow.patched("budget-hold")

    async def _grant(
        self, goal_id: str, limit: Decimal, spent: Decimal, need: Decimal, what: str
    ) -> tuple[Decimal | None, Decimal]:
        """What the next run may spend, and the task's spend limit, which an operator may have raised.

        The run gets what the task has left, or the task's share of what its goal has left when that is less.
        When that is under what the run needs (need: what the last run of its kind cost), the task holds:
        it stays running, marked as waiting on an operator for budget, until the operator raises the limit or
        ends it, or BUDGET_HOLD passes. A task held for its goal's budget looks again every BUDGET_RECHECK,
        so raising the goal's budget lets it go on. An answer that was not enough writes the hold again, with
        what is short now: the console reads that write as the answer taken. None: the task must end, out of
        budget.
        """
        if not self._holds():
            left = limit - spent
            return (left if left > 0 else None), limit
        need = max(need, MIN_RUN_USD)
        waited = timedelta(0)
        held = False
        answered = False
        while True:
            left = limit - spent
            why = "" if left >= need else budget_request.task_why(left, limit)
            share = None
            if goal_id:
                goal = await self._activity(
                    goal_budget, goal_id, start_to_close_timeout=TASK_API_TIMEOUT, retry_policy=TASK_API_RETRY
                )
                share = goal.share()
                if not why and share is not None and share < need:
                    why = budget_request.goal_why(
                        goal_id, goal.spent_usd, goal.max_usd, share, goal.running, goal.granted_usd
                    )
            if not why:
                if held:
                    await self._budget_hold(False, f"the budget was raised; carrying on with {what}")
                return (left if share is None else min(left, share)), limit
            for_goal = budget_request.for_goal(why)
            if not held:
                held = True
                self._budget_answer = None
                # Written by budget_request, which the Task API reads it back with to serve the request's amounts.
                await self._budget_hold(True, budget_request.hold_reason(what, need, why))
                # A budget hold is the task's own state: INFO, and no System health problem.
                workflow.logger.info("%s is held for budget before %s: %s", self._where(), what, why)
            elif answered and workflow.patched("budget-hold-again"):
                # Still short after an operator's answer: the reason says so with the amounts as they are now.
                await self._budget_hold(True, budget_request.hold_reason(what, need, why))
            wait = min(BUDGET_RECHECK, BUDGET_HOLD - waited) if for_goal else BUDGET_HOLD - waited
            try:
                await workflow.wait_condition(lambda: self._budget_answer is not None, timeout=wait)
            except asyncio.TimeoutError:
                waited += wait
            answer, self._budget_answer = self._budget_answer, None
            answered = answer is not None
            if answer == "end" or (answer is None and waited >= BUDGET_HOLD):
                ended = _hold_ended(answer)
                await self._budget_hold(False, f"{why}, and {ended}")
                self._budget_ended = True
                self._ended_hold = (for_goal, ended)
                return None, limit
            limit = _raised(answer, limit)

    def _no_grant(self, limit: Decimal) -> tuple[str, str]:
        """Why a run got no grant, as the cause its stop records and the words of its reason: the goal's budget, when
        the hold for it ended with none, else the task's spend limit. Data only, read from the hold's own end."""
        held = self._ended_hold
        if held is not None and held[0]:
            return failures.GOAL_BUDGET_ENDED, f"the goal had no budget left for the task's runs, and {held[1]}"
        return failures.NO_GRANT, f"the task spent its {usd(limit)} spend limit"

    async def _parallel_grant(
        self, picked: list[Candidate], limit: Decimal
    ) -> tuple[list[Candidate], Decimal, Decimal]:
        """Reserves the parallel first runs' shares of what the goal has left, as _grant does for one run, and
        returns the candidates that fit, each one's share, and the task's spend limit, which an operator may have
        raised while it held, as _grant returns it. Shares are equal parts of the task's limit: a goal with room
        for fewer starts the first of them. With room for none the task holds for budget, looks again every
        BUDGET_RECHECK, and ends when an operator ends it or BUDGET_HOLD passes. An answer that starts no run
        writes the hold again, with what is short now."""
        runs = len(picked)
        waited = timedelta(0)
        held = False
        answered = False
        while True:
            share = (limit / runs).quantize(Decimal("0.0001"))
            goal = await self._activity(
                goal_parallel_budget,
                ParallelRequest(self._goal_id, runs, str(share)),
                start_to_close_timeout=TASK_API_TIMEOUT,
                retry_policy=TASK_API_RETRY,
            )
            if goal.fit < 0 or goal.fit >= 1:
                if held:
                    await self._budget_hold(False, "the budget was raised; carrying on with the parallel runs")
                fit = runs if goal.fit < 0 else goal.fit
                if fit < runs:
                    workflow.logger.info(
                        "%s: goal %s has room for %d of %d parallel runs", self._where(), self._goal_id, fit, runs
                    )
                return picked[:fit], share, limit
            # What the whole goal has left, said once: it is no share of each of its running tasks.
            why = budget_request.goal_left_why(self._goal_id, goal.max_usd, goal.left_usd, goal.granted_usd)
            reason = budget_request.hold_reason("a parallel run", max(share, MIN_RUN_USD), why, parallel=True)
            if not held:
                held = True
                self._budget_answer = None
                await self._budget_hold(True, reason)
                workflow.logger.info("%s is held for budget before its parallel runs: %s", self._where(), why)
            elif answered and workflow.patched("parallel-hold-again"):
                # Still no room after an operator's answer: the reason says so with the amounts as they are now,
                # and the console reads that write as the answer taken (_grant's budget-hold-again).
                await self._budget_hold(True, reason)
            wait = min(BUDGET_RECHECK, BUDGET_HOLD - waited)
            try:
                await workflow.wait_condition(lambda: self._budget_answer is not None, timeout=wait)
            except asyncio.TimeoutError:
                waited += wait
            answer, self._budget_answer = self._budget_answer, None
            answered = answer is not None
            if answer == "end" or (answer is None and waited >= BUDGET_HOLD):
                ended = _hold_ended(answer)
                await self._budget_hold(False, f"{why}, and {ended}")
                self._budget_ended = True
                self._because("goal_budget_ended", ended=ended)
                raise _failed(f"the goal had no budget left for the parallel runs, and {ended}", [])
            limit = _raised(answer, limit)

    async def _budget_hold(self, waiting: bool, reason: str) -> None:
        await self._hold(waiting, reason, "budget")

    async def _hold(self, waiting: bool, reason: str, on: str) -> None:
        """Marks the running task as waiting on an operator (for budget, or for its review), or as waiting no
        longer, with why."""
        await self._activity(
            budget_hold,
            BudgetHold(task_id=self._task_id, waiting=waiting, reason=reason, on=on),
            start_to_close_timeout=TASK_API_TIMEOUT,
            retry_policy=TASK_API_RETRY,
        )

    async def _hold_paused(self, pr_url: str = "") -> None:
        """Waits while the task's goal is paused, saying so on the task, and that it goes on once it resumes.
        Parallel attempts that wait at once share one hold, so the task says it once. Behind a patch, asked for
        only when a second attempt waits, so a workflow that never met that replays as it ran."""
        if self._holding and workflow.patched("every-run-in-progress"):
            await workflow.wait_condition(lambda: not self._goal_paused)
            return
        self._holding = True
        try:
            await self._task_status(
                "running", "its goal is paused, so it waits to go on", pr_url, kind="paused_with_goal"
            )
            await workflow.wait_condition(lambda: not self._goal_paused)
            await self._task_status("running", "its goal resumed, so it goes on", pr_url, kind="resumed_with_goal")
        finally:
            self._holding = False

    async def _keep(self, run_id: str) -> str:
        """Keeps a run's work as a commit that is never pushed, and returns the run the next one goes on from:
        run_id, or "" when it left nothing to go on from (pause_activities.py)."""
        kept = await self._activity(
            keep_paused_work, run_id, start_to_close_timeout=CLEANUP_TIMEOUT, retry_policy=PREPARE_RETRY
        )
        return run_id if kept else ""

    async def _keep_paused(self, run_id: str, pr_url: str = "") -> str:
        """Keeps a paused run's work, waits for the goal to resume, and returns the run the next one goes on from:
        run_id, or "" when it changed nothing."""
        kept = await self._keep(run_id)
        await self._hold_paused(pr_url)
        return kept

    def _where(self, run_id: str = "") -> str:
        """How a warning or error names its task and run, so a search for either id finds every line about it."""
        task = self._task_id or workflow.info().workflow_id
        run = run_id or self._current_run_id
        return f"task {task} run {run}" if run else f"task {task}"

    def _log_failed(self, kind: str, said: object) -> None:
        """Logs a failed run under the line for its kind. A run that failed on its own work is the task's state:
        INFO, and no System health problem. The other two are Muxxy's errors. A problem's mark is its newest
        sighting's, so each of those has its own words, which makes it its own problem."""
        if _own_outcome(kind):
            workflow.logger.info("%s failed: %s", self._where(), said)
        elif kind == UNKNOWN_ERROR:
            # An error none of the run's kinds names: Muxxy's own code did not expect it.
            workflow.logger.error("%s failed unexpectedly: %s", self._where(), said, extra={"problem": "defect"})
        else:
            # A system the run needs was down: Muxxy waits it out.
            workflow.logger.error("%s could not run: %s", self._where(), said, extra={"problem": "outside"})

    async def _task_status(
        self, status: str, reason: str, pr_url: str = "", *, kind: str, facts: dict | None = None
    ) -> None:
        """Moves the task, with the kind of change and its facts (said.py KINDS) beside the reason for the log."""
        facts = {**_pr_facts(pr_url), **(facts or {})}
        await self._activity(
            set_task_status,
            TaskStatusRequest(
                task_id=self._task_id,
                status=status,
                reason=reason,
                pr_url=pr_url,
                reason_kind=kind,
                reason_facts=facts,
            ),
            start_to_close_timeout=TASK_API_TIMEOUT,
            retry_policy=TASK_API_RETRY,
        )

    async def _record(self, activity_fn, record) -> None:
        await self._activity(activity_fn, record, start_to_close_timeout=RECORD_TIMEOUT, retry_policy=RECORD_RETRY)

    async def _record_attempt(self, record: AttemptRecord) -> None:
        """Records a run as its task's attempt, with what it spent. Every run's record goes through here, so none
        gives up on an outage and drops the run's cost from its task's and goal's spend (RUN_COST_RETRY)."""
        await self._activity(record_attempt, record, start_to_close_timeout=RECORD_TIMEOUT, retry_policy=RUN_COST_RETRY)

    async def _run_loop(self, request: RunTaskInput) -> RunTaskResult:
        info = workflow.info()
        log = workflow.logger
        if workflow.unsafe.is_replaying():
            # workflow.logger is silent during replay, so this one line uses print.
            print(
                f"[workflow] {info.workflow_id}: this worker has no state for the workflow, "
                "so it replays the history to rebuild it. Steps already in the history do not run again.",
                flush=True,
            )
        log.info(
            "%s: started, run id %s, %s, %s, spend limit $%s",
            info.workflow_id,
            info.run_id,
            "task text from the caller" if request.task else f"template {request.template}",
            f"pinned to {request.pin}" if request.pin else _hints(request),
            request.spend_limit_usd,
        )
        prepared = await self._activity(
            prepare, request, start_to_close_timeout=PREPARE_TIMEOUT, retry_policy=PREPARE_RETRY
        )
        log.info("%s: prepare returned a %d-character prompt", info.workflow_id, len(prepared.prompt))

        limit = Decimal(request.spend_limit_usd)
        spent = Decimal(0)
        attempts: list[Attempt] = []
        if request.resume and self._task_id:
            # An operator sent the task back: pick up at its open pull request, or close it if that merged.
            # Otherwise a new first run follows, its runs numbered after the earlier ones.
            resumed, attempts = await self._resume(request, prepared, limit)
            if resumed is not None:
                return resumed
        elif request.retries > 0 and self._task_id and workflow.patched("retried-runs-number-on"):
            # A task sent back with no pull request starts over, and its runs are numbered after the earlier
            # ones too. Numbered from 1 again, each run found the directory, the clone and the record of the
            # failed run with its number: it worked in that run's leftovers, and a review run read an old
            # tree, not the pull request.
            state = await self._earlier_work()
            attempts = list(state.attempts)
        route_result: RouteResult | None = None
        floor = request.floor
        # Behind a patch: only a task asked for several attempts takes this path, and only after the patch.
        if request.attempts > 1 and not prepared.pinned and workflow.patched("parallel-attempts"):
            return await self._parallel_attempts(request, prepared, limit, attempts)
        while True:
            if prepared.pinned:
                tier: str | None = None
                # A pinned task tries its pairs in order. One started before a pin could name several has one.
                candidates = [prepared.pinned, *prepared.pinned_more]
            else:
                route_result = await self._route(prepared.prompt, floor, request.ceiling)
                tier, candidates = route_result.tier, route_result.candidates
            pending = list(candidates)
            # The paused run the next one goes on from, and whether its prompt says it was paused.
            resume_from, resumed = "", False
            if self._go_on is not None:
                # A retry after a failure that was not the work's: the pair of the last try goes first, on its work.
                resume_from, kept_by = self._go_on
                self._go_on = None
                pending = [kept_by, *(c for c in pending if c.label != kept_by.label)]
            while pending:
                candidate = pending.pop(0)
                if not self._base_asked and prepared.repo and request.task_type not in ("plan", "smoke"):
                    self._base_asked = True
                    if workflow.patched("base-checks"):
                        await self._ask_base(request, prepared, candidate)
                left, limit = await self._grant(
                    request.goal_id, limit, spent, _need(attempts, "task"), f"run {len(attempts) + 1}"
                )
                if left is None:
                    cause, spent_words = self._no_grant(limit)
                    if cause == failures.GOAL_BUDGET_ENDED:
                        # The hold was for the goal's budget, not the task's own limit (_no_grant).
                        self._because("goal_budget_ended", ended=self._ended_hold[1] if self._ended_hold else "")
                        raise _failed(spent_words, attempts)
                    self._because("spend_limit_used", usd=usd(limit), runs=len(attempts))
                    raise _failed(f"the task spent its {usd(limit)} spend limit after {len(attempts)} runs", attempts)
                attempt = len(attempts) + 1
                run_id = run_id_for(info.workflow_id, attempt)
                self._current_run_id = run_id
                harness, decision, detail, run_spent = await self._try(
                    (RESUMED if resumed else RETRIED if resume_from else "")
                    + prepared.prompt
                    + said_to_run(self._base.failing),
                    run_id,
                    candidate,
                    left,
                    prepared.repo,
                    route_result.thinking if route_result is not None and not prepared.pinned else None,
                    kind="task",
                    template=prepared.template,
                    tier=tier,
                    follows=attempts[-1].run_id if attempts else "",
                    attempt=attempt,
                    **({"from_run": resume_from} if resume_from else {}),
                )
                resume_from = ""
                spent += run_spent
                attempts.append(
                    Attempt(
                        attempt=attempt,
                        tier=tier,
                        candidate=candidate.label,
                        run_id=run_id,
                        decision=decision,
                        detail=detail,
                        spent_usd=str(run_spent),
                    )
                )
                if self._task_id:
                    await self._record_attempt(AttemptRecord(self._task_id, attempts[-1], candidate, harness))
                log.info(
                    "%s: run %d on %s: %s, so the Decide step says %s. Spent $%s of $%s",
                    info.workflow_id,
                    attempt,
                    candidate.label,
                    detail,
                    decision,
                    spent,
                    limit,
                )
                if decision != "finished":
                    log.warning(
                        "%s: run %d (%s tier) on %s did not finish: %s",
                        self._where(run_id),
                        attempt,
                        tier,
                        candidate.label,
                        detail,
                        extra={"problem": "work"},
                    )
                self._unclosed_end(attempts[-1:], attempts)
                if decision == "paused":
                    # Its goal was paused: the work is kept, and the same candidate goes on from it on resume.
                    resume_from = await self._keep_paused(run_id)
                    resumed = resumed or bool(resume_from)
                    pending.insert(0, candidate)
                    continue
                if decision == "finished" and harness is not None:
                    return await self._finish(
                        request, prepared, route_result, candidate, harness, attempt, attempts, limit, spent
                    )
                if decision == "final" and _out_of_budget(harness) and self._holds():
                    # The run stopped at its spend limit with its work unfinished: ask for more, on the same
                    # candidate, before giving the task up.
                    pending.insert(0, candidate)
                    continue
                if decision == "final" and self._outside:
                    # Muxxy's side failed under the run, and taking it up again did not get it past: the task goes
                    # back to the queue as failing outside it, and its outcome names the cause.
                    self._because("run_system_down", run=attempt, cause=self._outside)
                    raise _failed(
                        f"run {attempt} on {candidate.label} stopped on Muxxy's side, and Muxxy took it up again "
                        f"{WORKER_RESTARTS} times: {detail}",
                        attempts,
                    )
                if decision == "final":
                    self._because("run_ended_for_good", run=attempt, cause=self._stopped_by(harness))
                    raise _failed(f"run {attempt} on {candidate.label} ended for good: {detail}", attempts)
            next_tier = self._escalation(route_result, request) if not prepared.pinned else None
            if next_tier is None:
                self._because("every_candidate_failed", runs=len(attempts))
                raise _failed(f"every candidate failed ({len(attempts)} runs)", attempts)
            log.info(
                "%s: tier %s has no candidates left, so the task escalates to %s", info.workflow_id, tier, next_tier
            )
            floor = next_tier

    async def _ask_base(self, request: RunTaskInput, prepared: PreparedRun, candidate: Candidate) -> None:
        """Reads what is kept of the repo's standing checks on its base, so the task's runs are told what
        already fails there, and starts the checks with no result beside the first run: the task waits on
        none of them, and its reviews read how they ended. A base that cannot be asked about is no reason to
        hold the task: it runs untold."""
        asked = BaseChecksRequest(
            repo=prepared.repo,
            task_id=self._task_id,
            goal_id=request.goal_id,
            image=str(candidate.profile.get("image") or ""),
            profile=dict(candidate.profile),
        )
        try:
            self._base = await self._activity(
                known_base_checks, asked, start_to_close_timeout=CODE_HOST_TIMEOUT, retry_policy=PREPARE_RETRY
            )
        except ActivityError as err:
            workflow.logger.warning(
                "%s: the base's checks could not be read: %s",
                self._where(),
                err.cause or err,
                extra={"problem": "outside"},
            )
            return
        if self._base.missing and asked.image:
            asked.commit = self._base.commit
            options: dict[str, Any] = {
                "start_to_close_timeout": BASE_CHECKS_TIMEOUT,
                "heartbeat_timeout": BASE_CHECKS_HEARTBEAT,
                "retry_policy": RetryPolicy(maximum_attempts=1),
            }
            # A deploy that stops the checks partway spends none of their one try: they run again once the worker
            # is back, and only the checks with no result yet run. Behind a patch: a workflow from before it
            # started them as it did then, and replays so.
            if workflow.patched("base-checks-stop-keeps-tries"):
                self._base_run = asyncio.ensure_future(self._activity(run_base_checks, asked, **options))
            else:
                self._base_run = workflow.start_activity(run_base_checks, asked, **options)

    async def _base_failing(self) -> list[str]:
        """The standing checks that fail on the base, for a review: waits for the base's checks when they are
        still running. One that could not be run tells the review nothing."""
        if self._base_run is not None:
            running, self._base_run = self._base_run, None
            try:
                self._base = await running
            except ActivityError as err:
                workflow.logger.warning(
                    "%s: the base's checks did not run: %s",
                    self._where(),
                    err.cause or err,
                    extra={"problem": "outside"},
                )
        return [check.command for check in self._base.failing]

    async def _finish(
        self,
        request: RunTaskInput,
        prepared: PreparedRun,
        route_result: RouteResult | None,
        candidate: Candidate,
        harness: HarnessResult,
        attempt: int,
        attempts: list[Attempt],
        limit: Decimal,
        spent: Decimal,
    ) -> RunTaskResult:
        """A finished run's end: publish its changes, then the review loop on its pull request."""
        info = workflow.info()
        # A planning task proposes issues and changes no file: nothing to publish, no pull request, no review.
        # Behind a patch, as every change to what a workflow runs is.
        # A deploy's smoke task only shows that a task still runs: its run finished, and that is the result.
        if request.task_type == "smoke" and workflow.patched("smoke-task"):
            workflow.logger.info("%s: the smoke run finished", info.workflow_id)
            self._because("smoke_finished")
            return RunTaskResult(
                template=prepared.template,
                prompt=prepared.prompt,
                route=route_result,
                attempts=attempts,
                harness=harness,
                spent_usd=str(spent),
                outcome="planned",
                outcome_reason=f"the smoke run finished in {harness.turns} turns for {usd(spent)}",
            )
        if request.task_type == "plan" and workflow.patched("plan-task"):
            workflow.logger.info("%s: the planning run finished; the planner reads its drafts", info.workflow_id)
            self._because("planned")
            return RunTaskResult(
                template=prepared.template,
                prompt=prepared.prompt,
                route=route_result,
                attempts=attempts,
                harness=harness,
                spent_usd=str(spent),
                outcome="planned",
                outcome_reason="the planning run finished, and the planner reads its drafts into the goal's plan",
            )
        # The agent said the work needs a change that is not on the base branch yet, such as another task's that has
        # not merged. Nothing it did is published: the task fails with that cause, which Muxxy waits out without
        # asking anyone (supervisor/failures.py). Behind a patch, asked for only here, so a workflow that never
        # meets that end replays as it ran.
        if harness.end_reason == "needs_work" and workflow.patched("needs-work-cause"):
            change = str((harness.needs_work or {}).get("what") or "")
            self._because("needs_work", run=attempt, change=change)
            said = f"run {attempt} needs work that is not on the base branch yet" + (f": {change}" if change else "")
            raise _failed(said[:500], attempts)
        published = None
        if prepared.repo:
            # What a fix run needs, should a security review not pass a workflow change of this run: the task's
            # spend and runs. No pull request yet.
            thinking = route_result.thinking if route_result is not None and not prepared.pinned else None
            none = PublishResult(branch="", base="", commit="", files=[], pr_url="", created=False)
            first = _Loop(request, prepared, candidate, none, limit, spent, attempts, thinking)
            published = await self._publish(prepared, harness, candidate, spent, fixer=first)
            limit, spent = first.limit, first.spent
        if published is not None and not published.pr_url:
            nothing = f"run {attempt} finished, but pi changed nothing in {prepared.repo}"
            # The agent said the sandbox, its profile or a missing permission stopped it. Another model, a
            # stronger one or a split meets the same wall, so the task records the cause and asks a person.
            # Behind a patch: it skips the already-done check's activities.
            if harness.end_reason == "blocked" and workflow.patched("sandbox-blocked"):
                wall = harness.blocked or {}
                what, needs = str(wall.get("what") or ""), str(wall.get("needs") or "")
                self._because("sandbox_blocked", run=attempt, what=what, needs=needs)
                raise _failed(f"run {attempt} ended blocked: {what}; it needs {needs}"[:500], attempts)
            # A run changes nothing when it could not do the work, and also when the base branch has the work
            # already: another task, or a person, merged it first. Failing the second sends the task round its
            # retries for work that is done. So another model reads the base branch and says which it is.
            # Behind a patch, as every change to what a workflow runs is.
            if request.review and workflow.patched("nothing-changed-check"):
                loop = _Loop(request, prepared, candidate, published, limit, spent, attempts, None)
                done, said, step = await self._already_done(loop, harness)
                # The check found that no change to the repository can do the work: a person takes a step, and the
                # task closes with no pull request, its issue held for them. Behind a patch: it ends a workflow
                # that failed, or closed as already done, before it.
                if step and workflow.patched("needs-a-person"):
                    workflow.logger.info("%s: only a person can do the work: %s", info.workflow_id, step)
                    self._because("needs_person")
                    return RunTaskResult(
                        template=prepared.template,
                        prompt=prepared.prompt,
                        route=route_result,
                        attempts=attempts,
                        harness=harness,
                        spent_usd=str(loop.spent),
                        outcome=NEEDS_PERSON,
                        outcome_reason=step,
                    )
                if done:
                    workflow.logger.info("%s: the base branch already has the work: %s", info.workflow_id, said)
                    self._because("already_done")
                    return RunTaskResult(
                        template=prepared.template,
                        prompt=prepared.prompt,
                        route=route_result,
                        attempts=attempts,
                        harness=harness,
                        spent_usd=str(loop.spent),
                        outcome=ALREADY_DONE,
                        outcome_reason=f"{ALREADY_DONE_REASON}{said}",
                    )
                if said:
                    nothing = f"{nothing}, and the base branch does not have the work yet: {said}"
            self._because("nothing_changed", run=attempt)
            raise _failed(nothing, attempts)
        if self._task_id and published is not None:
            await self._record(record_published, PublishedRecord(self._task_id, published))
        outcome, reason = "", ""
        if published is not None and request.review:
            thinking = route_result.thinking if route_result is not None and not prepared.pinned else None
            loop = _Loop(request, prepared, candidate, published, limit, spent, attempts, thinking)
            outcome, reason = await self._review_loop(loop)
            # Behind a patch: workflows started before it end closed at the merge, and replay as they ran.
            if outcome == "merged" and loop.merge_sha and workflow.patched("merge-checks"):
                outcome, reason = await self._after_merge(loop, reason)
                published = loop.published
            spent = loop.spent
        workflow.logger.info(
            "%s: completed%s", info.workflow_id, f", review loop {outcome}: {reason}" if outcome else ""
        )
        return RunTaskResult(
            template=prepared.template,
            prompt=prepared.prompt,
            route=route_result,
            attempts=attempts,
            harness=harness,
            spent_usd=str(spent),
            published=published,
            outcome=outcome,
            outcome_reason=reason,
        )

    async def _parallel_attempts(
        self, request: RunTaskInput, prepared: PreparedRun, limit: Decimal, earlier: list[Attempt] | None = None
    ) -> RunTaskResult:
        """Several attempts at once, each on one of the tier's candidates with an equal share of the spend limit,
        each in its own sandbox and workspace. The finished ones wait for an operator to pick one, whose changes
        publish as the pull request; the others are never pushed. earlier: the task's runs before it was sent back,
        which these are numbered after, so no run takes an earlier run's id, its record or its events. An attempt
        its paused goal stopped holds, and goes on from its own work once the goal resumes (_attempt)."""
        info = workflow.info()
        # Behind a patch: numbered from 1 again, a sent-back task's attempts took its earlier runs' ids, and the
        # run table and the event service kept the earlier runs and dropped these.
        attempts: list[Attempt] = list(earlier or []) if earlier and workflow.patched("parallel-runs-number-on") else []
        first = len(attempts) + 1
        route_result = await self._route(prepared.prompt, request.floor, request.ceiling)
        picked = route_result.candidates[: request.attempts]
        share = (limit / len(picked)).quantize(Decimal("0.0001"))
        if self._goal_id and self._holds() and workflow.patched("parallel-goal-budget"):
            picked, share, raised = await self._parallel_grant(picked, limit)
            # The review loop and its fix runs go on under the limit an operator raised during the hold. Behind a
            # patch: a workflow from before it kept the limit it started with, and could hold again for it.
            if raised != limit and workflow.patched("parallel-raise-kept"):
                limit = raised
        # The numbers an attempt that goes on after a pause takes, after every attempt's first run.
        numbers = itertools.count(first + len(picked))
        before = len(attempts)
        runs = await asyncio.gather(
            *(
                self._attempt(prepared, route_result, candidate, share, number, attempts, numbers)
                for number, candidate in enumerate(picked, start=first)
            )
        )
        finished: dict[int, tuple[Candidate, HarnessResult]] = {}
        for candidate, last in zip(picked, runs):
            if last is None:
                continue
            number, harness, decision, detail, run_spent = last
            attempts.append(
                Attempt(
                    attempt=number,
                    tier=route_result.tier,
                    candidate=candidate.label,
                    run_id=run_id_for(info.workflow_id, number),
                    decision=decision,
                    detail=detail,
                    spent_usd=str(run_spent),
                )
            )
            if self._task_id:
                await self._record_attempt(AttemptRecord(self._task_id, attempts[-1], candidate, harness))
            if decision == "finished" and harness is not None:
                finished[number] = (candidate, harness)
        spent = sum((Decimal(a.spent_usd) for a in attempts[before:]), Decimal(0))
        if not finished:
            self._unclosed_end(attempts[before:], attempts)
            self._because("no_attempt_finished", count=len(picked))
            raise _failed(f"none of the {len(picked)} attempts finished", attempts)
        if len(finished) == 1:
            number = next(iter(finished))
        else:
            if self._task_id:
                await self._task_status(
                    "running",
                    f"{len(finished)} attempts finished: waiting for an operator to compare them and pick one",
                    kind="attempts_to_pick",
                    # The attempts it waits on: a sent-back task also lists its earlier ones, which cannot be picked.
                    facts={"count": len(finished), "attempts": sorted(finished)},
                )
            await workflow.wait_condition(lambda: self._chosen in finished)
            number = self._chosen
        workflow.logger.info("%s: attempt %s picked of %s", info.workflow_id, number, sorted(finished))
        candidate, harness = finished[number]
        self._current_run_id = harness.run_id
        return await self._finish(request, prepared, route_result, candidate, harness, number, attempts, limit, spent)

    async def _attempt(
        self,
        prepared: PreparedRun,
        route_result: RouteResult,
        candidate: Candidate,
        share: Decimal,
        number: int,
        attempts: list[Attempt],
        numbers: Iterator[int],
    ) -> tuple[int, HarnessResult | None, str, str, Decimal] | None:
        """One of a task's parallel attempts: a run on its candidate with its share of the spend limit. A run its
        paused goal stopped after its turn is recorded with its spend and its work kept, and the attempt holds.
        Once the goal resumes, the attempt goes on from that work in a new run, numbered after every other, told it
        was paused, with what is left of its share. Returns its last run's number, result, decision, why and spend
        for its caller to record, or None when its last run was paused and recorded and too little of its share is
        left to go on. Behind a patch, asked for only when a run was paused, which only that patch's stop does."""
        info = workflow.info()
        prompt, from_run, follows, left = prepared.prompt, "", "", share
        while True:
            run_id = run_id_for(info.workflow_id, number)
            harness, decision, detail, run_spent = await self._try(
                prompt,
                run_id,
                candidate,
                left,
                prepared.repo,
                route_result.thinking,
                kind="task",
                template=prepared.template,
                tier=route_result.tier,
                follows=follows,
                from_run=from_run,
                attempt=number,
            )
            if decision != "paused" or not workflow.patched("every-run-in-progress"):
                return number, harness, decision, detail, run_spent
            attempts.append(
                Attempt(
                    attempt=number,
                    tier=route_result.tier,
                    candidate=candidate.label,
                    run_id=run_id,
                    decision=decision,
                    detail=detail,
                    spent_usd=str(run_spent),
                )
            )
            if self._task_id:
                await self._record_attempt(AttemptRecord(self._task_id, attempts[-1], candidate, harness))
            workflow.logger.info("%s: attempt %d on %s: %s", info.workflow_id, number, candidate.label, detail)
            # Its goal was paused: the work is kept, and the attempt goes on from it on resume, as a single run does.
            kept = await self._keep_paused(run_id)
            if kept:
                from_run = kept
                prompt = prompt if prompt.startswith(RESUMED) else RESUMED + prompt
            follows, left = run_id, left - run_spent
            if left < MIN_RUN_USD:
                workflow.logger.info(
                    "%s: attempt %d on %s has $%s of its share left, too little to go on",
                    info.workflow_id,
                    number,
                    candidate.label,
                    left,
                )
                return None
            number = next(numbers)

    async def _route(self, prompt: str, floor: str, ceiling: str) -> RouteResult:
        """The router's tier and candidates for the task, between floor and ceiling, recorded as the task's next route
        (record_route): every route its runs take is in its record, numbered on from the routes it had, and what reads
        the task's tier reads the newest. The run loop, parallel attempts and a sent-back task's fix runs all route
        here (_fix_author)."""
        info = workflow.info()
        result = await self._activity(
            route,
            RouteRequest(prompt=prompt, floor=floor, ceiling=ceiling, task_id=self._task_id),
            start_to_close_timeout=ROUTE_TIMEOUT,
            retry_policy=ROUTE_RETRY,
        )
        confidence = f", confidence {result.confidence:.2f}" if result.confidence is not None else ""
        workflow.logger.info(
            "%s: routed to tier %s (%s%s), candidates %s",
            info.workflow_id,
            result.tier,
            result.method,
            confidence,
            ", ".join(c.label for c in result.candidates),
        )
        if self._task_id:
            self._route_no += 1
            await self._record(record_route, RouteRecord(self._task_id, self._route_no, floor, ceiling, result))
        return result

    async def _publish(
        self,
        prepared: PreparedRun,
        harness: HarnessResult,
        candidate: Candidate,
        spent: Decimal,
        fix_round: int = 0,
        fixer: "_Loop | None" = None,
        head: str = "",
        asked: str = "",
        checks: Sequence[str] = (),
        review_round: int = 0,
    ) -> PublishResult:
        """Publishes a run: the task's own, or a fix round's to its open pull request. head: a fix round's, the commit
        the branch stood at before its run, so the round's summary says whether it changed anything. asked, checks and
        review_round: what the fix round was asked to fix, which its summary records (PublishRequest). Data only: the
        same activity runs, so a recorded history replays as it ran."""
        info = workflow.info()
        workflow.logger.info("%s: publishing run %s to %s", info.workflow_id, harness.run_id, prepared.repo)
        published = await self._push(
            PublishRequest(
                run_id=harness.run_id,
                repo=prepared.repo,
                ticket=prepared.ticket,
                title=prepared.title,
                candidate=candidate.label,
                summary=harness.answer,
                summary_source=harness.answer_source,
                spent_usd=str(spent),
                task_id=self._task_id,
                fix_round=fix_round,
                provenance=self._provenance.get(harness.run_id),
                goal_id=self._goal_id,
                head=head,
                asked=asked,
                checks=list(checks),
                review_round=review_round,
            ),
            fixer,
        )
        if published.pr_url:
            workflow.logger.info("%s: pull request %s", info.workflow_id, published.pr_url)
        return published

    async def _push(self, request: PublishRequest, fixer: "_Loop | None" = None) -> PublishResult:
        """Publishes a run. When it changed a workflow file, nothing is pushed until that exact change is passed:
        by a person, or, at Assertive and YOLO, by another model's security review (_security). The task then
        publishes again, and the push itself checks who passed it (code_hosts.of().publish), so a word that came
        early, or for another change, only asks again. A change the review does not pass goes to a fix run,
        within the task's fix rounds (fixer carries the task's spend and runs), and the task ends when none is
        left. Where a person is asked, nobody's approval within a day ends the task. Behind patches: a workflow from before
        `workflow-approval` is refused such a push, and one from before `security-review` asks a person."""
        request.can_wait = bool(self._task_id) and workflow.patched("workflow-approval")
        started, held = workflow.now(), False
        # The change a review passed, how many fix runs a review's findings have had, and what the review said
        # of a change it refused with no fix run left: a person's to approve, at every level.
        passed, rounds, refused = "", 0, ""
        while True:
            self._workflow_approved = False
            published = await self._activity(
                publish, request, start_to_close_timeout=PUBLISH_TIMEOUT, retry_policy=PUBLISH_RETRY
            )
            if not published.approval:
                if held:
                    await self._hold(False, "its workflow change was approved and pushed", "workflow_change")
                return published
            names = ", ".join(published.files)
            reviews = request.can_wait and not held and published.approval != passed
            if fixer is not None and reviews and workflow.patched("security-review"):
                checking = f"another model is checking its change to {names} for security before it is pushed"
                files = list(published.files)
                await self._task_status(
                    "running", checking, fixer.published.pr_url, kind="security_checking", facts={"files": files}
                )
                checked = await self._security(fixer, published.approval)
                if checked.asked and checked.passed:
                    # The push reads the verdict itself. A change it still refuses is then a person's.
                    passed = published.approval
                    continue
                if checked.asked:
                    # Nobody is asked at this level. What is not passed is fixed, or the task ends and says why.
                    # Each said without its own full stop, which the reason below puts after it.
                    ended = f"its security review gave no verdict: {checked.why.rstrip('.')}"
                    if not checked.why:
                        ended = f"a security review did not pass it: {checked.summary.rstrip('.')}"
                        # A result that says whether a fix run was left carries the task's own count, which a
                        # send-back does not start again. One from before that counts rounds within this push.
                        if checked.fix is False:
                            refused = checked.summary.rstrip(".")
                        elif checked.fix or rounds < await self._fix_rounds(fixer):
                            rounds += 1
                            fixed = await self._security_fix(fixer, request.run_id, published, checked, rounds)
                            if fixed:
                                request.run_id, request.provenance = fixed, self._provenance.get(fixed)
                                continue
                            ended += ". Its fix run did not finish"
                    if not refused:
                        self._because(
                            "workflow_change_no_verdict" if checked.why else "workflow_change_insecure",
                            files=list(published.files),
                            cause=checked.cause,
                        )
                        raise ApplicationError(
                            f"it changed {names}, and {ended}. Nothing was pushed",
                            type="NotApproved",
                            non_retryable=True,
                        )
            waiting = f"it changed {names}, and nothing is pushed until you approve that change"
            if refused and not held:
                # The person gets the whole day: the review and the fix run before it count for nothing.
                started = workflow.now()
            if refused:
                waiting = (
                    f"a security review did not pass its change to {names}, after the one fix run it gets: "
                    f"{refused}. Nothing is pushed until you approve that change"
                )
            await self._hold(True, waiting, "workflow_change")
            held = True
            workflow.logger.info("%s: waits for %s to be approved", self._where(), names)
            left = APPROVAL_HOLD - (workflow.now() - started)
            try:
                await workflow.wait_condition(lambda: self._workflow_approved, timeout=max(left, timedelta(0)))
            except asyncio.TimeoutError:
                ended = f"nobody approved its change to {names} within a day, so nothing was pushed"
                self._because("workflow_change_not_approved", files=list(published.files))
                await self._hold(False, ended, "workflow_change")
                raise ApplicationError(ended, type="NotApproved", non_retryable=True) from None

    async def _security(self, loop: "_Loop", subject: str = "", pr_url: str = "") -> SecurityResult:
        """Another model's security review of a change, when the goal's level leaves it to one: a workflow
        change by its digest, or, with pr_url, the pull request at the loop's head. It is a review run, so the
        task's spend limit holds, and it runs on the default branch, which the change's author cannot have
        changed. A review that gives no verdict is no pass: it comes back with why, and with the cause its last run
        stopped on as data the task's record keeps, unless that cause speaks of the task's own work
        (failures.reviewer_cause)."""
        try:
            check = await self._activity(
                security_prompt,
                SecurityRequest(
                    task_id=self._task_id,
                    goal_id=loop.request.goal_id or self._goal_id,
                    repo=loop.prepared.repo,
                    title=loop.prepared.title,
                    description=loop.prepared.description,
                    subject=subject,
                    pr_url=pr_url,
                    head_sha=loop.head if pr_url else "",
                ),
                start_to_close_timeout=CODE_HOST_TIMEOUT,
                retry_policy=CODE_HOST_RETRY,
            )
            if not check.prompt:
                return check
            policy = await self._review_policy(loop)
            why = "no other model can review it. A sysadmin can add one under AI models, Review a pull request"
            cause = ""
            for reviewer in policy.reviewers:
                if loop.left() <= 0 and not self._holds():
                    spent = f"the task spent its {usd(loop.limit)} spend limit"
                    return SecurityResult(asked=True, why=spent, cause=failures.NO_GRANT)
                harness, detail = await self._loop_run(
                    loop,
                    check.prompt,
                    reviewer,
                    "review",
                    thinking=None,
                    branch="",
                    template=SECURITY_TEMPLATE,
                    of_pr=False,
                    purpose="a security review of the change to the held files",
                )
                if harness is not None and harness.review:
                    return await self._activity(
                        keep_security_review,
                        SecurityVerdict(
                            task_id=self._task_id,
                            goal_id=loop.request.goal_id or self._goal_id,
                            subject=check.subject,
                            reviewer=reviewer.label,
                            run_id=harness.run_id,
                            review=harness.review,
                        ),
                        start_to_close_timeout=RECORD_TIMEOUT,
                        retry_policy=RECORD_RETRY,
                    )
                why = f"{reviewer.label} gave no verdict: {detail or 'it ended without one'}"
                cause = failures.reviewer_cause(self._stopped_by(harness))
            return SecurityResult(asked=True, why=why, cause=cause)
        except ActivityError as err:
            if isinstance(err.cause, CancelledError):
                raise
            workflow.logger.warning(
                "%s: the security review failed: %s", self._where(), err.cause or err, extra={"problem": "outside"}
            )
            cause = failures.reviewer_cause(getattr(err.cause, "type", None) or "")
            return SecurityResult(asked=True, why=capped(str(err.cause or err)), cause=cause)

    async def _fix_rounds(self, loop: "_Loop") -> int:
        """How many fix runs the task policy allows."""
        policy = await self._review_policy(loop)
        return policy.max_rounds

    async def _review_policy(self, loop: "_Loop") -> ReviewPolicy:
        """The task policy's review rules for the loop's pull request: its reviewers, its fix rounds and its waits. The
        model that wrote the pull request never reviews it. The model that makes the loop's fix runs, when another
        (a stronger model's, _fix_author), reviews only when no other model can, like the model of every run that
        committed to the branch (activities.review_policy): its fixes land during the loop, and the reviewers are
        read once for the whole loop. The one call of the activity, so every review, security review and check of
        the work keeps that rule."""
        writer = f"{loop.writer.engine}:{loop.writer.model}"
        fixer = f"{loop.author.engine}:{loop.author.model}"
        # One value, as every workflow from before the fix author could differ sent it, so its history replays.
        args = [writer] if fixer == writer else [writer, fixer]
        return await self._activity(
            review_policy, args=args, start_to_close_timeout=RECORD_TIMEOUT, retry_policy=PREPARE_RETRY
        )

    async def _security_fix(
        self, loop: "_Loop", from_run: str, published: PublishResult, checked: SecurityResult, round_no: int
    ) -> str:
        """A fix run for what a security review found in a workflow change that was not pushed. It goes on from
        the commit the last run left on this machine (from_run), since no branch on the code host has it.
        Returns the fix run's id, or "" when it did not finish."""
        names = ", ".join(published.files)
        if loop.left() <= 0 and not self._holds():
            return ""
        fix = loop.prompt_request(
            "fix",
            findings=list(checked.findings),
            summary=(
                f"A security review did not pass this branch's change to {names}, so nothing was pushed. The "
                "work so far is in /workspace and is not committed: `git diff HEAD` shows it. "
                f"{checked.summary} Fix each finding. If the task does not need a change to those files, take "
                "it out."
            ),
            round_no=round_no,
        )
        fix.branch, fix.base = published.branch or fix.branch, published.base or fix.base
        fixing = f"fixing what the security review found in its change to {names}"
        files = list(published.files)
        await self._task_status(
            "running", fixing, loop.published.pr_url, kind="security_fixing", facts={"files": files}
        )
        prompt = await self._loop_prompt(fix)
        harness, _ = await self._loop_run(
            loop,
            prompt,
            loop.author,
            "fix",
            loop.thinking,
            branch="",
            from_run=from_run,
            purpose="a fix for what the security review found",
        )
        if harness is None or harness.status != "FINISHED":
            return ""
        return harness.run_id

    async def _earlier_work(self) -> ResumeState:
        """What a sent-back task did before this workflow: its pull request, its runs and its routes. This workflow's
        routes are numbered after the task's, as its runs are. Numbered from 1 again, a retried task's first route
        took the first workflow's number: the store kept the old row, the event service dropped the new event, and
        what reads the task's tier read the old one. Behind a patch, since a workflow from before it numbered from 1."""
        state = await self._activity(
            resume_state, self._task_id, start_to_close_timeout=CODE_HOST_TIMEOUT, retry_policy=CODE_HOST_RETRY
        )
        if workflow.patched("retried-routes-number-on"):
            self._route_no = state.route_no
        return state

    async def _resume(
        self, request: RunTaskInput, prepared: PreparedRun, limit: Decimal
    ) -> tuple[RunTaskResult | None, list[Attempt]]:
        """Picks a retried task up at its pull request. Returns the result, or None with the earlier runs when
        a new first run must be made: the task has no pull request, it was closed unmerged, or the pair that
        wrote it can no longer be resolved. A task sent back after a failure that was not the work's has that
        first run go on from its last try's work (_kept_work).

        An open pull request goes back through the review loop with the task's fix rounds counted afresh, or,
        when an operator asked for the merge, is merged whatever its goal's auto_merge says. One that has
        merged since ends the task merged.
        """
        info = workflow.info()
        state = await self._earlier_work()
        attempts = list(state.attempts)
        # The route its fix runs took, when the task's floor is above the tier its work was written at (_fix_author).
        routed: RouteResult | None = None

        def result(outcome: str, reason: str, published: PublishResult | None, spent: Decimal) -> RunTaskResult:
            workflow.logger.info("%s: resumed (%s), %s: %s", info.workflow_id, request.resume, outcome, reason)
            return RunTaskResult(
                template=prepared.template,
                prompt=prepared.prompt,
                route=routed,
                attempts=attempts,
                harness=None,
                spent_usd=str(spent),
                published=published,
                outcome=outcome,
                outcome_reason=reason,
            )

        # resume_state names the pull request whenever it says how it stands.
        if state.pr_state == "merged" and state.published is not None:
            merged = f"its pull request {state.published.pr_url} had merged"
            self._because("merged_before")
            return result("merged", merged, state.published, Decimal(0)), attempts
        if request.resume == "restart":
            # An operator started the task over: its pull request is closed and its branch deleted, and a new
            # first run starts from the current base. A new resume value, so no earlier history reaches here.
            if state.pr_state == "open" and state.published is not None:
                await self._activity(
                    close_for_restart,
                    RestartRequest(
                        task_id=self._task_id,
                        repo=prepared.repo,
                        pr_url=state.published.pr_url,
                        branch=state.published.branch,
                    ),
                    start_to_close_timeout=CODE_HOST_TIMEOUT,
                    retry_policy=CODE_HOST_RETRY,
                )
            return None, attempts
        if state.pr_state != "open" or state.published is None or state.author is None:
            # Sent back after a failure that was not the work's: the new first run goes on from the last try's
            # work. A new resume value, asked for only here, so no earlier history reaches the patch.
            if request.resume == failures.GOES_ON and workflow.patched("retry-keeps-work"):
                self._go_on = await self._kept_work(request, prepared, state)
            return None, attempts
        loop = _Loop(request, prepared, state.author, state.published, limit, Decimal(0), attempts, None)
        fixes_by, fixes, routed = await self._fix_author(loop, request, prepared, state)
        # Whether the last review passed at the pull request's head, so that verdict stands and only its checks run
        # again (`passed` below): the status says so (back_to_checks), and back_to_review is for a resume that reviews.
        # Data only: the same status write runs with other words, so a recorded history replays as it ran.
        keeps = request.resume != "merge" and bool(state.clean_head) and state.clean_head == loop.head
        await self._task_status(
            "running",
            "its pull request is open again, back to its checks"
            + ("; its last review passed at this commit and stands" if keeps else " and review")
            + fixes_by,
            loop.published.pr_url,
            kind="back_to_checks" if keeps else "back_to_review",
            facts=fixes,
        )
        if request.resume == "merge":
            asked = f"an operator asked for the merge at {loop.head[:12]}"
            merged = await self._merge(loop, asked, asked_for=True)
            if merged.state == "merged":
                loop.merge_sha = merged.merge_sha
                outcome, reason = "merged", merged.detail
            elif merged.state == "blocked":
                outcome, reason = "clean", merged.detail
            elif merged.state == "unchecked":
                outcome, reason = "review_unresolved", merged.detail
            else:
                # The head moved, a security review did not pass it, or it conflicts with its base: checks, review and fixes come first. A conflict
                # is resolved before anything else: a review of a head that cannot merge only finds more to fix,
                # and the loop reaches the merge, and its conflict fix, only through a clean review.
                loop.head = merged.head_sha or loop.head
                conflict = merged.state == "conflict" and workflow.patched("conflict-first")
                # The base came in without changing the pull request's own diff: the merge asked for stands, and
                # the new head's checks are all that run before it.
                standing = ""
                if merged.state == "head_changed" and workflow.patched("resume-standing"):
                    standing = self._still_clean(merged, asked, loop)
                # The operator's word stands through whatever the loop does first: when its checks, review and
                # fixes come back clean, the pull request merges whatever its goal's auto_merge says. It used to
                # be asked of the goal again, so a merge asked for while main had moved waited for the operator
                # a second time.
                asked_for = workflow.patched("merge-asked-stands")
                outcome, reason = await self._review_loop(
                    loop, conflict=conflict, standing=standing, asked_for=asked_for
                )
        else:
            # The pull request is still at the commit its last review passed: that verdict stands, so its
            # checks and the merge are all that is left, and no review is spent on a commit already passed.
            passed = ""
            if state.clean_head and state.clean_head == loop.head and workflow.patched("clean-review-stands"):
                passed = state.clean
            outcome, reason = await self._review_loop(loop, standing=passed)
        if outcome == "merged" and loop.merge_sha:
            outcome, reason = await self._after_merge(loop, reason)
        return result(outcome, reason, loop.published, loop.spent), attempts

    async def _kept_work(
        self, request: RunTaskInput, prepared: PreparedRun, state: ResumeState
    ) -> tuple[str, Candidate] | None:
        """The run a retried task goes on from, and the pair that made it: its last coding run, once that run's
        work is kept as a commit that is never pushed, the way a paused run's is (_keep). Its sandbox is gone, and
        its workspace stays in the task's run folder. None, so the task's first run starts from the base, when the
        task publishes nothing or makes several attempts at once, the run left no work or its folder is gone, or
        its pair can no longer be resolved."""
        where = self._where()
        if request.task_type in ("plan", "smoke") or (request.attempts > 1 and not prepared.pinned):
            return None
        if not state.last_run or state.last_by is None:
            workflow.logger.info("%s: no earlier run it can go on from, so it starts from the base", where)
            return None
        try:
            kept = await self._keep(state.last_run)
        except ActivityError as err:
            if isinstance(err.cause, CancelledError):
                raise
            workflow.logger.warning(
                "%s: could not keep the work of run %s, so the task starts from the base: %s",
                where,
                state.last_run,
                err.cause or err,
                extra={"problem": "defect"},
            )
            return None
        if not kept:
            workflow.logger.info("%s: run %s left no work, so the task starts from the base", where, state.last_run)
            return None
        workflow.logger.info("%s: goes on from the work of run %s on %s", where, kept, state.last_by.label)
        return kept, state.last_by

    async def _fix_author(
        self, loop: "_Loop", request: RunTaskInput, prepared: PreparedRun, state: ResumeState
    ) -> tuple[str, dict[str, Any], RouteResult | None]:
        """Who makes a sent-back task's fix runs: the pair that wrote its work, unless the task's floor is now above the
        tier that pair was routed at, as when the Task Manager asked for a stronger model's fix rounds (fix_again).
        Then the router the run loop asks gives a pair at the floor (_route, which records the route), and it makes
        every fix run of the loop, at its tier's thinking level. The model that wrote the pull request still never
        reviews it, and the new pair reviews only when no other model can (_review_policy).

        When routing gives nothing stronger (no candidate above that tier, a ceiling below the floor, no key for the
        tier's models), the pair that wrote it goes on, and the task never fails for it. Returns what the status that
        sends the task back to review adds of it: in words for its reason, and as facts that name the pair and whether
        it is stronger (FIXES_STRONGER, FIXES_SAME), which said.py words. And the route, when one was asked. A pinned
        task runs its pin. Behind a patch, since a workflow from before it never routed here."""
        if prepared.pinned or not _above(request.floor, state.author_tier, state.tiers):
            return "", {}, None
        if not workflow.patched("resumed-fixes-at-floor"):
            return "", {}, None
        wrote = loop.author
        try:
            routed = await self._route(prepared.prompt, request.floor, request.ceiling)
        except ActivityError as err:
            if isinstance(err.cause, CancelledError):
                raise
            self._log_unrouted(err)
            facts = {"fixes": FIXES_SAME, "fixer": wrote.label, "floor": request.floor}
            return f"; routing at the {request.floor} tier failed, so {wrote.label} fixes it", facts, None
        if routed.candidates and _above(routed.tier, state.author_tier, routed.tiers):
            loop.author, loop.thinking = routed.candidates[0], routed.thinking
            workflow.logger.info(
                "%s: its fix runs go to %s, routed at tier %s above %s's tier %s",
                self._where(),
                loop.author.label,
                routed.tier,
                wrote.label,
                state.author_tier,
            )
            facts = {"fixes": FIXES_STRONGER, "fixer": loop.author.label, "tier": routed.tier}
            return f"; its fix runs are on {loop.author.label}, routed at the {routed.tier} tier", facts, routed
        # The route is the router's answer, recorded as any other: a ceiling or the tiers gave it no higher tier.
        workflow.logger.info(
            "%s: routing at tier %s gave tier %s, no higher than %s's, so that pair makes the fix runs",
            self._where(),
            request.floor,
            routed.tier,
            wrote.label,
        )
        facts = {"fixes": FIXES_SAME, "fixer": wrote.label, "floor": request.floor, "tier": routed.tier}
        return f"; routing at the {request.floor} tier gave {routed.tier}, so {wrote.label} fixes it", facts, routed

    def _log_unrouted(self, err: ActivityError) -> None:
        """Logs a route a sent-back task's fix runs could not get, under the mark of its cause: a setting (no key for
        the tier's models, a candidate that does not resolve), the HTTP Gateway, or Muxxy's own code. Each has its own
        words, so System health tells them apart."""
        unrouted, where = getattr(err.cause, "type", None) or "", self._where()
        if unrouted == "HarnessConfigError":
            workflow.logger.warning(
                "%s: a setting kept the fix runs from a stronger model, so the model that wrote the work makes them: %s",
                where,
                err.cause or err,
                extra={"problem": "setup", "fix_at": "config:tiers"},
            )
        elif unrouted == "GatewayRouteError":
            workflow.logger.warning(
                "%s: the HTTP Gateway did not route the fix runs to a stronger model, so the model that wrote the work "
                "makes them: %s",
                where,
                err.cause or err,
                extra={"problem": "outside"},
            )
        else:
            workflow.logger.error(
                "%s: routing the fix runs to a stronger model failed unexpectedly, so the model that wrote the work "
                "makes them: %s",
                where,
                err.cause or err,
                extra={"problem": "defect"},
            )

    async def _review_loop(
        self,
        loop: "_Loop",
        conflict: bool = False,
        standing: str = "",
        asked_for: bool = False,
        restarts: int = 0,
    ) -> tuple[str, str]:
        """The review loop on the task's pull request. Returns its outcome and why. With conflict, the pull
        request conflicts with its base, and the loop starts with the fix run that resolves it. With asked_for,
        an operator asked for the merge, so a clean pull request merges whatever its goal's auto_merge says."""
        info = workflow.info()
        log = workflow.logger
        try:
            policy = await self._review_policy(loop)
            loop.max_rounds = policy.max_rounds
            loop.merge_wait_minutes = policy.merge_wait_minutes
            fixes = 0
            # Rounds are numbered over the task's life, not this workflow's: a resumed task's reviews, and a
            # merge fix's, follow the ones it had, so what is keyed on the round (its event, its file, its
            # title on the pull request) never meets an earlier round's.
            reviews = _earlier_rounds(loop.attempts) if workflow.patched("resumed-rounds") else 0
            # A clean verdict that still stands at the new head: the base was brought in and the pull request's
            # own diff is what the reviewer read. Its checks run again, and it merges with no new review. A
            # resumed merge may start with one.
            # The head the last round reviewed, so the next can tell new findings on code it passed.
            reviewed = ""
            follows = workflow.patched("review-follow-ups")
            # Behind a patch: the task says each step of the loop as it starts it, so its status is never an
            # earlier step's. Workflows from before it said only some of them.
            steps = workflow.patched("loop-steps") and bool(self._task_id)
            # The round before's findings and summary, which the next review judges first.
            previous: dict = {}
            # The clean verdict a conflict with the base kept from merging, while that is what the next fix is
            # for: a loop out of rounds then says the review passed, so neither an operator nor the supervisor
            # reads it as findings the fixes did not settle.
            clean_blocked = ""
            # The base comes into the branch before each review, so a clean review is of a commit that merges
            # at once, and a conflict is resolved before a review is spent on a commit that could not merge.
            # Conflict fixes are counted apart from the fix rounds for findings and failed checks, so a base
            # that keeps moving does not use up the rounds the review's findings need.
            base_first = workflow.patched("base-before-review")
            resolves = 0
            if conflict:
                if base_first:
                    resolves += 1
                else:
                    fixes += 1
                stopped = await self._fix(
                    loop, loop.prompt_request("fix", conflict=True), fixes + resolves, asked=ASKED_CONFLICT
                )
                if stopped:
                    return "review_unresolved", stopped
            while True:
                # Why a security review kept this round's clean pull request from merging, when one did.
                insecure = ""
                # The failed checks the last fix round was asked for and left unchanged (_fix, behind its patch): this
                # wait runs them once more at the same head, so the base is not brought in first.
                again, loop.again = loop.again, []
                if base_first and not standing and not again:
                    brought = await self._activity(
                        bring_base,
                        BaseRequest(
                            task_id=self._task_id,
                            repo=loop.prepared.repo,
                            pr_url=loop.published.pr_url,
                            base=loop.published.base,
                            head_sha=loop.head,
                        ),
                        start_to_close_timeout=CODE_HOST_TIMEOUT,
                        retry_policy=CODE_HOST_RETRY,
                    )
                    if brought.state == "head_changed":
                        log.info(
                            "%s: %s came in before the review: %s",
                            info.workflow_id,
                            loop.published.base,
                            brought.head_sha[:12],
                        )
                        loop.head = brought.head_sha
                    elif brought.state == "conflict":
                        if resolves >= policy.max_rounds:
                            self._because(
                                "conflict_unresolved", rounds=policy.max_rounds, cause=_conflict_cause(clean_blocked)
                            )
                            return "review_unresolved", _unresolved_conflict(clean_blocked, policy.max_rounds)
                        resolves += 1
                        stopped = await self._fix(
                            loop, loop.prompt_request("fix", conflict=True), fixes + resolves, asked=ASKED_CONFLICT
                        )
                        if stopped:
                            return "review_unresolved", stopped
                        continue
                if steps:
                    waiting = f"its pull request is open, waiting for its checks at {loop.head[:12]}"
                    await self._task_status("running", waiting, loop.published.pr_url, kind="waiting_for_checks")
                checks = await self._activity(
                    wait_checks,
                    ChecksRequest(
                        repo=loop.prepared.repo,
                        head_sha=loop.head,
                        task_id=self._task_id,
                        base=loop.published.base,
                        pr_url=loop.published.pr_url,
                        again=again,
                    ),
                    start_to_close_timeout=CHECKS_TIMEOUT,
                    heartbeat_timeout=CHECKS_HEARTBEAT_TIMEOUT,
                    retry_policy=CODE_HOST_RETRY,
                )
                log.info("%s: checks at %s: %s", info.workflow_id, loop.head[:12], checks.state)
                # A check that stopped where no failure is the work's goes to its owner (failures.of_check): no fix run
                # and no review. And a newer commit holds the checks: nothing starts, nobody is asked, and the loop goes
                # on at the pull request's head. Data only: only the wait as it is now gives these two answers, and the
                # same steps run for every answer it gave before, so a recorded history replays as it ran.
                if checks.state == "stopped":
                    # The cause is the kind (failures.CHECK_CAUSES), and the facts are the check's data: said.py words
                    # them wherever they are read.
                    stop_facts = _stop_facts(checks)
                    self._because(checks.cause, **stop_facts)
                    # A stop during an outage names the system in its reason, as the error of a run's does.
                    return "review_unresolved", outside.mark(happened(checks.cause, stop_facts), checks.system)
                if checks.state == "replaced":
                    log.info("%s: a newer commit holds the checks: %s", info.workflow_id, checks.head[:12])
                    # A new commit gets its own review: a clean verdict on the old one no longer stands.
                    loop.head, standing, clean_blocked = checks.head, "", ""
                    continue
                # A check that fails on the base too is the base's, not the change's (base_failures.py): wait_checks
                # leaves it out of failed and lists it in inherited. So a pull request whose every failure is the
                # base's has passed: no fix run is spent on it, and it goes on to its review. Data only: the same
                # steps run for the same answer, so a recorded history replays as it ran.
                # Run once more after a fix round asked only for them changed nothing, the checks decide: passed, the
                # review runs; stopped, the stop goes to its owner, as above. Failed the same way, the loop ends with a
                # cause of its own, which no review's findings are: the Task Manager gives a stronger model one try,
                # then asks a person with the fix run's answer (supervisor/rules.py _parked).
                still = [c.name for c in checks.failed if c.name in again] if checks.state == "failed" else []
                if still:
                    round_no = fixes + resolves
                    self._because("checks_still_fail", round=round_no, checks=still, asked=ASKED_CHECKS)
                    return "review_unresolved", (
                        f"fix round {round_no} changed nothing, and {', '.join(still)} still failed at {loop.head[:12]}"
                    )
                if checks.state == "failed":
                    standing, clean_blocked = "", ""
                    fix = loop.prompt_request("fix", failed_checks=checks.failed)
                elif standing:
                    clean, standing = f"{standing}, and its checks passed at {loop.head[:12]}", ""
                    merged = await self._merge(loop, clean, asked_for=asked_for)
                    if merged.state == "head_changed":
                        loop.head = merged.head_sha
                        standing = self._still_clean(merged, clean, loop)
                        continue
                    if merged.state == "unchecked":
                        return "review_unresolved", merged.detail
                    if merged.state not in ("conflict", "insecure"):
                        loop.merge_sha = merged.merge_sha if merged.state == "merged" else ""
                        return ("merged" if merged.state == "merged" else "clean"), merged.detail
                    if merged.state == "insecure":
                        insecure = merged.detail
                        fix = loop.prompt_request("fix", findings=list(merged.findings), summary=SECURITY_ASKS)
                    else:
                        clean_blocked = clean
                        fix = loop.prompt_request("fix", conflict=True)
                else:
                    if not policy.reviewers:
                        why = "; ".join(policy.unresolved) or "every reviewer pair is the model that wrote it"
                        self._because("unreviewed")
                        return "unreviewed", f"{NO_REVIEWER}: {why}"
                    reviews += 1
                    if steps:
                        apart = (
                            f", apart from {', '.join(checks.inherited)}, which fail on {loop.published.base} too"
                            if checks.inherited
                            else ""
                        )
                        reviewing = f"its checks passed{apart}, and review {reviews} of its pull request is running"
                        # The base's failures are said beside the pass (said.py _FOUND), so the card does not read
                        # as every check passing.
                        found = {"found": "inherited", "checks": list(checks.inherited)} if checks.inherited else {}
                        await self._task_status(
                            "running",
                            reviewing,
                            loop.published.pr_url,
                            kind="reviewing",
                            facts={"round": reviews, **found},
                        )
                    review, reviewer, (why, cause) = await self._review(
                        loop, policy.reviewers, reviews, previous, list(checks.passed), list(checks.inherited)
                    )
                    if review is None:
                        self._because("review_no_verdict", round=reviews, cause=cause)
                        return "review_unresolved", f"review round {reviews} got no verdict: {why}"
                    # A round after the first: a new finding on code the round before passed, which no fix has
                    # touched since, is a follow-up and does not hold the merge.
                    later: list[int] = []
                    if follows and reviewed and review["verdict"] != "clean" and review.get("findings"):
                        later = await self._activity(
                            review_follow_ups,
                            FollowUpsRequest(
                                repo=loop.prepared.repo,
                                since=reviewed,
                                head_sha=loop.head,
                                findings=list(review.get("findings") or []),
                                previous=list(previous.get("findings") or []),
                            ),
                            start_to_close_timeout=CODE_HOST_TIMEOUT,
                            retry_policy=CODE_HOST_RETRY,
                        )
                    if follows:
                        reviewed = loop.head
                    # The reviewer's own sorting: a finding it marked as not blocking is a follow-up. The main
                    # branch is better with the pull request than without it, so the finding does not hold it.
                    marked = [n for n, f in enumerate(review.get("findings") or []) if f.get("blocking") is False]
                    if marked and workflow.patched("review-merge-bar"):
                        later = sorted({*later, *marked})
                    await self._activity(
                        post_review,
                        PostReviewRequest(
                            task_id=self._task_id,
                            repo=loop.prepared.repo,
                            pr_url=loop.published.pr_url,
                            head_sha=loop.head,
                            reviewer=reviewer,
                            review=review,
                            round_no=reviews,
                            follow_ups=later,
                        ),
                        start_to_close_timeout=CODE_HOST_TIMEOUT,
                        retry_policy=CODE_HOST_RETRY,
                    )
                    log.info("%s: review round %d by %s: %s", info.workflow_id, reviews, reviewer, review["verdict"])
                    # Each finding keeps its id, its round and its number in the reviewer's list, however the
                    # list is filtered after: the next round's reviewer judges it by that id (finding_resolved).
                    # Data only: no activity, timer or signal changes, so replay is unaffected.
                    findings = [{**f, "id": f"{reviews}.{n}"} for n, f in enumerate(review.get("findings") or [], 1)]
                    clean = f"review round {reviews} by {reviewer} came back clean at {loop.head[:12]}"
                    if later:
                        findings = [f for n, f in enumerate(findings) if n not in set(later)]
                        if not findings:
                            review = {**review, "verdict": "clean"}
                            clean = (
                                f"review round {reviews} by {reviewer} raised only follow-ups, which do not block "
                                f"the merge, at {loop.head[:12]}"
                            )
                    all_dismissed = False
                    # An operator who took the review over decides the round: the fix run gets the agent's
                    # findings they kept and their own, and with none the round is clean.
                    theirs = await self._operator_review(loop, reviews, findings)
                    if theirs is not None:
                        who, findings = theirs
                        all_dismissed = not findings
                        clean = f"{who} reviewed round {reviews} and asked for no change at {loop.head[:12]}"
                        review = {**review, "verdict": "changes" if findings else "clean"}
                    elif review["verdict"] != "clean" and findings and policy.hold_minutes > 0:
                        findings = await self._review_hold(loop, reviews, findings, policy.hold_minutes)
                        all_dismissed = not findings
                        if all_dismissed:
                            clean = f"an operator dismissed every finding of review round {reviews} at {loop.head[:12]}"
                    if review["verdict"] == "clean" or all_dismissed:
                        previous = {}
                        merged = await self._merge(loop, clean, asked_for=asked_for)
                        if merged.state == "head_changed":
                            log.info("%s: a commit landed after the review: %s", info.workflow_id, merged.head_sha)
                            loop.head = merged.head_sha
                            standing = self._still_clean(merged, clean, loop)
                            continue
                        if merged.state == "unchecked":
                            return "review_unresolved", merged.detail
                        if merged.state not in ("conflict", "insecure"):
                            loop.merge_sha = merged.merge_sha if merged.state == "merged" else ""
                            return ("merged" if merged.state == "merged" else "clean"), merged.detail
                        if merged.state == "insecure":
                            insecure = merged.detail
                            fix = loop.prompt_request("fix", findings=list(merged.findings), summary=SECURITY_ASKS)
                        else:
                            clean_blocked = clean
                            fix = loop.prompt_request("fix", conflict=True)
                    else:
                        clean_blocked = ""
                        previous = {**review, "findings": findings}
                        fix = loop.prompt_request(
                            "fix",
                            findings=findings,
                            summary=str(review.get("summary") or ""),
                        )
                if base_first and fix.conflict:
                    if resolves >= policy.max_rounds:
                        self._because(
                            "conflict_unresolved", rounds=policy.max_rounds, cause=_conflict_cause(clean_blocked)
                        )
                        return "review_unresolved", _unresolved_conflict(clean_blocked, policy.max_rounds)
                    resolves += 1
                else:
                    if fixes >= policy.max_rounds:
                        if insecure:
                            self._because("insecure_no_round", rounds=policy.max_rounds)
                            return "review_unresolved", (
                                f"{insecure}. No fix round was left for it: the loop used its "
                                f"{policy.max_rounds} fix rounds"
                            )
                        if clean_blocked:
                            self._because("clean_conflict_no_round", rounds=policy.max_rounds)
                            return "review_unresolved", (
                                f"{clean_blocked}, but the pull request conflicts with its base. No fix round was "
                                f"left to resolve it: the loop used its {policy.max_rounds} fix rounds"
                            )
                        self._because("fix_rounds_used", rounds=policy.max_rounds)
                        return "review_unresolved", f"the review loop used its {policy.max_rounds} fix rounds"
                    fixes += 1
                if steps and not fix.conflict:
                    found = "the security review" if insecure else f"review {reviews}"
                    what = (
                        f"its failed checks: {', '.join(c.name for c in fix.failed_checks)}"
                        if fix.failed_checks
                        else f"what {found} found"
                    )
                    await self._task_status(
                        "running",
                        f"fixing {what}",
                        loop.published.pr_url,
                        kind="fixing_checks"
                        if fix.failed_checks
                        else "fixing_security"
                        if insecure
                        else "fixing_findings",
                        facts={"checks": [c.name for c in fix.failed_checks], "round": reviews},
                    )
                # What the round is asked to fix, which a round that changes nothing records (_fix). Data only.
                asked = (
                    ASKED_CONFLICT
                    if fix.conflict
                    else ASKED_CHECKS
                    if fix.failed_checks
                    else ASKED_SECURITY
                    if insecure
                    else ASKED_FINDINGS
                )
                stopped = await self._fix(loop, fix, fixes + resolves, asked=asked, review=reviews)
                if stopped:
                    return "review_unresolved", stopped
        except ActivityError as err:
            if isinstance(err.cause, CancelledError):
                raise
            # The worker stopped under one of the loop's steps: a deploy restarts it on every merge. That is not
            # the review's failure, and no try of the task's. Once the new worker is up, the loop goes on where
            # the pull request stands: its rounds are counted from the task's runs, so none repeats. Behind a
            # patch, asked for only here, so a workflow that never meets a restart replays as it ran.
            stopped_by = getattr(err.cause, "type", None)
            if (
                stopped_by == WORKER_SHUTDOWN
                and restarts < WORKER_RESTARTS
                and workflow.patched("review-loop-worker-restart")
            ):
                # A deploy restarted the worker: the loop waits for it, as for another system.
                log.warning(
                    "%s: the worker restarted under the review loop; going on once it is back (%d of %d)",
                    info.workflow_id,
                    restarts + 1,
                    WORKER_RESTARTS,
                    extra={"problem": "outside"},
                )
                await workflow.sleep(WORKER_RESTART_WAIT)
                # The loop brings the base in first, which finds a conflict that is still there.
                return await self._review_loop(loop, False, standing, asked_for, restarts + 1)
            self._because("review_loop_stopped", cause=stopped_by)
            return "review_unresolved", capped(f"the review loop stopped: {err.cause or err}")

    async def _after_merge(self, loop: "_Loop", reason: str) -> tuple[str, str]:
        """After a merge: wait for the merge commit's checks, deploys included. A failure becomes a fix run on a new
        branch from the base, whose pull request goes through the review loop, the merge and this wait again,
        within the task policy's fix rounds and the task's spend limit. Returns the outcome and why."""
        info = workflow.info()
        rounds = 0
        # The merge's reason is a sentence; what is said after it here follows a semicolon.
        reason = reason.rstrip(".")
        # Behind a patch: workflows from before it say nothing while they wait, and fix any failure.
        told = workflow.patched("merge-checks-judged")
        rechecked = False
        while True:
            if told and self._task_id:
                waiting = f"{reason}; waiting for its checks on the default branch"
                await self._task_status("running", waiting, loop.published.pr_url, kind="merge_checks_waiting")
            checks = await self._activity(
                wait_merge_checks,
                MergeChecksRequest(
                    repo=loop.prepared.repo,
                    merge_sha=loop.merge_sha,
                    base=loop.published.base,
                    task_id=self._task_id,
                    round_no=rounds,
                ),
                start_to_close_timeout=MERGE_CHECKS_TIMEOUT,
                heartbeat_timeout=CHECKS_HEARTBEAT_TIMEOUT,
                retry_policy=CODE_HOST_RETRY,
            )
            names = ", ".join(f.name for f in checks.failed)
            failed = [f.name for f in checks.failed]
            workflow.logger.info("%s: checks on merge %s: %s", info.workflow_id, loop.merge_sha[:12], checks.state)
            if checks.state in ("failed", "pending"):
                workflow.logger.warning(
                    "%s: checks on the merge commit %s %s: %s",
                    self._where(),
                    loop.merge_sha[:12],
                    "failed" if checks.state == "failed" else "did not finish",
                    names,
                    extra={"problem": "work"},
                )
            if checks.state in ("passed", "none"):
                found = "passed" if checks.state == "passed" else "none ran"
                # The base's own failures, and the checks that stopped where no failure was the work's, which the
                # base's repair has (activities._merge_answer). Data only: the wait answers passed for them, as it
                # did for the base's failures, and the same steps run for a passed answer as before, so a recorded
                # history replays as it ran and this needs no patch.
                left = [*checks.inherited, *(check.name for check in checks.stopped)]
                if left:
                    # Said, so a merge whose deploy the base had already broken or that stopped is not read as live.
                    found = f"passed, except {', '.join(left)}, which this merge did not break"
                state = "inherited" if checks.inherited else "stopped" if checks.stopped else checks.state
                self._because("merged", found=state)
                return "merged", f"{reason}; the merge commit's checks: {found}"
            if checks.state == "pending":
                self._because("merge_checks_pending", checks=failed)
                return (
                    "merge_checks_failed",
                    f"{reason}; the merge commit's checks did not finish in 120 minutes: {names}",
                )
            merged_pr = loop.published.pr_url
            if rechecked:
                self._because("merge_checks_fix_nothing", checks=failed)
                return (
                    "merge_checks_failed",
                    f"{reason}; {names} failed on the merge commit, and its fix changed nothing",
                )
            if told and not any(f.summary.strip() or f.stop for f in checks.failed):
                # A fix run changes code, and a check that says nothing gives it nothing to change. A check that
                # fails with no output is its runner's failure more often than the code's, so the Task Manager
                # reads this as GitHub Actions' (outside.classify): it waits while Actions is down, and retries.
                # Reading the check's run is never what a person is asked to do. A check that stopped never comes
                # here: one that is not the work's is left out of failed, and one that is (its time limit, at twice
                # its usual time or more) carries its limit, usual time and step (stop), which a fix run acts on.
                # The wait set stop on no merge commit's check before, so a recorded history replays as it ran.
                self._because("merge_checks_no_output", checks=failed)
                return "merge_checks_failed", (
                    f"{reason}; {names} failed on the merge commit {loop.merge_sha[:12]} with no output a fix run "
                    "could act on, so no fix run started"
                )
            if rounds >= loop.max_rounds:
                self._because("merge_checks_rounds_used", checks=failed)
                return "merge_checks_failed", (
                    f"{reason}; {names} failed on the merge commit, and the {loop.max_rounds} fix rounds are used up"
                )
            if loop.left() <= 0 and not self._holds():
                self._because("merge_checks_spend_used", checks=failed)
                return (
                    "merge_checks_failed",
                    f"{reason}; {names} failed on the merge commit, and the spend limit is used up",
                )
            rounds += 1
            fix = loop.prompt_request("fix", failed_checks=checks.failed, merged_pr=merged_pr, round_no=rounds)
            fix.branch = loop.published.base
            if told and self._task_id:
                fixing = f"{reason}; fixing {names}, which failed on the default branch after the merge"
                await self._task_status(
                    "running", fixing, merged_pr, kind="merge_checks_fixing", facts={"checks": failed}
                )
            prompt = await self._loop_prompt(fix)
            harness, detail = await self._loop_run(
                loop,
                prompt,
                loop.author,
                "fix",
                loop.thinking,
                branch="",
                purpose="a fix for the checks that failed after the merge",
            )
            if harness is None or harness.status != "FINISHED":
                self._because("merge_checks_fix_unfinished", checks=failed, cause=self._stopped_by(harness))
                return (
                    "merge_checks_failed",
                    f"{reason}; {names} failed on the merge commit, and its fix did not finish: {detail}",
                )
            published = await self._push(
                PublishRequest(
                    run_id=harness.run_id,
                    repo=loop.prepared.repo,
                    ticket="",
                    title=f"Fix {names} after #{merged_pr.rsplit('/', 1)[-1]}",
                    candidate=loop.author.label,
                    summary=harness.answer,
                    summary_source=harness.answer_source,
                    spent_usd=str(loop.spent),
                    branch=run_provenance.branch_name(
                        ref_for(info.workflow_id), self._provenance.get(harness.run_id), f"-merge-{rounds}"
                    ),
                    note=(
                        f"{merged_pr} merged, and then {names} failed on its merge commit {loop.merge_sha[:12]}. "
                        "This pull request fixes that. It closes no issue: the merged one closed it."
                    ),
                    task_id=self._task_id,
                    provenance=self._provenance.get(harness.run_id),
                    goal_id=self._goal_id,
                ),
                loop,
            )
            if not published.pr_url:
                if told:
                    # Nothing to change may mean nothing was wrong with the code: look once more, since a newer
                    # commit's passing run of the same check settles it.
                    rechecked = True
                    continue
                self._because("merge_checks_fix_nothing", checks=failed)
                return (
                    "merge_checks_failed",
                    f"{reason}; {names} failed on the merge commit, and its fix changed nothing",
                )
            if self._task_id:
                await self._record(record_published, PublishedRecord(self._task_id, published))
            loop.published = published
            loop.head = published.commit
            loop.merge_sha = ""
            loop.merge_fix = True
            outcome, reason = await self._review_loop(loop)
            if outcome != "merged" or not loop.merge_sha:
                if outcome == "merged":
                    outcome = "merge_checks_failed"
                # A refusal of the security review keeps its kind: a person merges such a task, at every level.
                if not (self._why and self._why[0] == "security_refused"):
                    # The cause the fix's own loop ended on, which the table reads (failures.RECORDS_CAUSE).
                    cause = failures.wrapped_cause(*(self._why or ("", {})))
                    self._because("merge_fix_unresolved", checks=failed, cause=cause, **_pr_facts(merged_pr))
                return outcome, f"the fix for {names} after {merged_pr}: {reason}"

    async def _review_hold(self, loop: "_Loop", round_no: int, findings: list[dict], minutes: int) -> list[dict]:
        """Holds a review that asks for changes for an operator, before its fix run. Returns the findings the
        fix run is asked for: all of them, less those the operator dismissed.

        A wrong finding costs a fix round and can undo right work. So when the task policy sets
        review.hold_minutes, the task waits that long, marked as waiting on its review. The operator may
        dismiss findings, each with why, and may say go on now. The dismissals are posted on the pull
        request. Behind a patch: a workflow from before it sends every finding straight to the fix run.
        """
        if not self._task_id or not findings or not workflow.patched("review-hold"):
            return findings
        # Assertive and YOLO ask nobody, so the fix run starts at once. Behind a patch: a workflow from before
        # it waits as it did.
        goal_id = loop.request.goal_id or self._goal_id
        if goal_id and workflow.patched("no-review-hold"):
            if await self._activity(
                asks_nobody, goal_id, start_to_close_timeout=TASK_API_TIMEOUT, retry_policy=TASK_API_RETRY
            ):
                return findings
        # A dismissal names a finding by its number in the reviewer's list, as the task's page shows it. The
        # findings held here have the follow-ups taken out, so their positions can differ: they are matched by
        # the id each carries (round.number), and only a finding from before ids were kept is matched by place.
        by_id = workflow.patched("review-dismiss-by-id")

        def number(position: int, finding: dict) -> int:
            made, _, n = str(finding.get("id") or "").partition(".")
            return int(n) if by_id and made == str(round_no) and n.isdigit() else position

        numbered = {number(position, f): f for position, f in enumerate(findings, 1)}
        self._review_words = []
        count = f"{len(findings)} {'finding' if len(findings) == 1 else 'findings'}"
        waiting = (
            f"review round {round_no} asked for changes ({count}); waiting {minutes} minutes for an operator "
            "to dismiss any that are wrong before the fix run"
        )
        await self._hold(True, waiting, "review")
        dismissed: dict[int, str] = {}
        left = timedelta(minutes=minutes)
        started = workflow.now()
        proceed = False
        while not proceed and left > timedelta(0):
            try:
                await workflow.wait_condition(lambda: bool(self._review_words), timeout=left)
            except asyncio.TimeoutError:
                break
            words, self._review_words = self._review_words, []
            for word in words:
                kind, _, rest = word.partition(":")
                number, _, rest = rest.partition(":")
                if not number.isdigit() or int(number) != round_no:
                    continue
                if kind == "proceed":
                    proceed = True
                elif kind == "dismiss":
                    finding, _, why = rest.partition(":")
                    if finding.isdigit() and int(finding) in numbered:
                        dismissed[int(finding)] = why
            left = timedelta(minutes=minutes) - (workflow.now() - started)
        kept = [f for n, f in numbered.items() if n not in dismissed]
        if dismissed:
            lines = [f"**Muxxy review, round {round_no}**: an operator dismissed {len(dismissed)} of {count}."]
            for n in sorted(dismissed):
                where = numbered[n].get("path") or "the change"
                lines.append(f"- Finding {n} ({where}): dismissed. {dismissed[n]}")
            await self._activity(
                post_comment,
                CommentRequest(
                    repo=loop.prepared.repo,
                    pr_url=loop.published.pr_url,
                    body="\n".join(lines),
                    task_id=self._task_id,
                ),
                start_to_close_timeout=CODE_HOST_TIMEOUT,
                retry_policy=CODE_HOST_RETRY,
            )
        after = (
            f"{len(kept)} of {count} go to the fix run"
            if kept
            else "every finding was dismissed, so the round counts as clean"
        )
        await self._hold(False, f"review round {round_no}: {after}", "review")
        return kept

    async def _operator_review(
        self, loop: "_Loop", round_no: int, findings: list[dict]
    ) -> tuple[str, list[dict]] | None:
        """Waits for the verdict of an operator who took this review over. Returns who, and the findings the
        fix run is asked for: the agent's that they kept, then their own. None when no one holds the review,
        or they released it: the round then decides on the agent's verdict, as it always did.

        The agent's review has finished and is posted by now, so the operator starts from its findings. The
        task waits, marked as waiting on the operator's review, for as long as they take: nothing releases a
        claim but the operator. Their verdict is posted on the pull request under their name. Behind a patch:
        a workflow from before it takes no claim.
        """
        if not self._task_id or not self._review_claim or not workflow.patched("operator-review"):
            return None
        who = self._review_claim
        self._operator_verdict = None
        count = f"{len(findings)} {'finding' if len(findings) == 1 else 'findings'}"
        await self._hold(
            True,
            f"review round {round_no}: {who} took the review over. The agent's review found {count}; "
            f"the round waits for {who}'s verdict",
            "operator_review",
        )
        await workflow.wait_condition(lambda: self._operator_verdict is not None or not self._review_claim)
        if self._operator_verdict is None:
            await self._hold(
                False,
                f"review round {round_no}: {who} gave the review back, so the agent's verdict decides",
                "operator_review",
            )
            return None
        verdict, self._operator_verdict, self._review_claim = json.loads(self._operator_verdict), None, ""
        keep = {int(n) for n in verdict.get("keep") or []}
        kept = [f for n, f in enumerate(findings, 1) if n in keep]
        own = [dict(f) for f in verdict.get("findings") or []]
        asked = kept + own
        lines = [f"**Review by {who}, round {round_no}**: {'changes needed' if asked else 'no change needed'}."]
        if findings:
            lines.append(f"Of the agent's {count}, {who} kept {len(kept)}.")
        for finding in own:
            where = finding.get("path") or "the change"
            line = f":{finding['line']}" if finding.get("line") else ""
            lines.append(f"- {where}{line}: {finding.get('body', '')}")
        await self._activity(
            post_comment,
            CommentRequest(
                repo=loop.prepared.repo,
                pr_url=loop.published.pr_url,
                body="\n".join(lines),
                task_id=self._task_id,
            ),
            start_to_close_timeout=CODE_HOST_TIMEOUT,
            retry_policy=CODE_HOST_RETRY,
        )
        after = f"{len(asked)} findings go to the fix run" if asked else "no change is asked for, so the round is clean"
        await self._hold(False, f"review round {round_no}: {who} reviewed it; {after}", "operator_review")
        return who, asked

    async def _wait_for_base(self, loop: "_Loop", clean: str) -> str:
        """Waits until the base branch's newest commit's checks have passed, so nothing merges onto a broken
        base. Returns "" once they have, or why the merge is given up: they were still failed, or still
        running, after the task policy's merge_wait_minutes.

        A fix for a check that failed after the task's own merge does not wait: it is what repairs the base.
        Behind a patch: a workflow from before it merges without looking.
        """
        if workflow.patched("base-repair"):
            return await self._wait_for_repair(loop, clean)
        if loop.merge_wait_minutes <= 0 or loop.merge_fix or not workflow.patched("merge-base-health"):
            return ""
        base = loop.published.base
        waited, told = 0, False
        while True:
            health = await self._activity(
                base_health,
                BaseHealthRequest(repo=loop.prepared.repo, base=base),
                start_to_close_timeout=CODE_HOST_TIMEOUT,
                retry_policy=CODE_HOST_RETRY,
            )
            if health.state == "healthy":
                return ""
            what = f"{base}'s checks at {health.sha[:12]} ({', '.join(health.checks)})"
            how = "have failed" if health.state == "failed" else "are still running"
            if waited >= loop.merge_wait_minutes:
                self._because("base_pending", how=_base_how(health.state), minutes=loop.merge_wait_minutes)
                return (
                    f"{what} {how} after {loop.merge_wait_minutes} minutes, so the pull request was not merged: "
                    "merge it once they pass"
                )
            if not told and self._task_id:
                told = True
                await self._task_status(
                    "running",
                    f"{clean}; waiting to merge: {what} {how}",
                    loop.published.pr_url,
                    kind="waiting_for_base",
                    facts={"how": _base_how(health.state)},
                )
                workflow.logger.info("%s: waiting to merge: %s %s", workflow.info().workflow_id, what, how)
            await workflow.sleep(timedelta(minutes=BASE_HEALTH_POLL_MINUTES))
            waited += BASE_HEALTH_POLL_MINUTES

    async def _wait_for_repair(self, loop: "_Loop", clean: str) -> str:
        """Reads the base before every merge, a resumed one too, while Muxxy repairs a failing one
        (base_repair.py). Returns "" once its checks have passed, or why the merge waits without this task.

        The task waits here only while checks run, and only for the policy's minutes: it holds a place among
        the tasks that run at once, and the task that fixes the base needs one. After that it ends ready, and
        the Task Manager asks for its merge once the base passes."""
        if loop.merge_fix:
            return ""
        base = loop.published.base
        waited, told = 0, ""
        while True:
            found = await self._activity(
                repair_base,
                BaseRepairRequest(
                    repo=loop.prepared.repo,
                    base=base,
                    task_id=self._task_id,
                    goal_id=self._goal_id,
                    issue=self._origin.issue if self._origin else "",
                ),
                start_to_close_timeout=CODE_HOST_TIMEOUT,
                retry_policy=CODE_HOST_RETRY,
            )
            if found.state == "healthy":
                return ""
            what = f"{base}'s checks at {found.sha[:12]} ({', '.join(found.checks)})"
            if found.state == "failed":
                self._because("base_failing")
                return f"{WAITS_FOR_BASE}: {what} failed, and rerunning them did not repair it"
            how = "failed and are being rerun" if found.state == "rerunning" else "are still running"
            if waited >= found.wait_minutes:
                self._because("base_pending", how=_base_how(found.state), minutes=found.wait_minutes)
                return f"{WAITS_FOR_BASE}: {what} {how} after {found.wait_minutes} minutes"
            if how != told and self._task_id:
                told = how
                await self._task_status(
                    "running",
                    f"{clean}; waiting to merge: {what} {how}",
                    loop.published.pr_url,
                    kind="waiting_for_base",
                    facts={"how": _base_how(found.state)},
                )
                workflow.logger.info("%s: waiting to merge: %s %s", workflow.info().workflow_id, what, how)
            await workflow.sleep(timedelta(minutes=BASE_HEALTH_POLL_MINUTES))
            waited += BASE_HEALTH_POLL_MINUTES

    def _still_clean(self, merged: MergeResult, clean: str, loop: "_Loop") -> str:
        """The clean verdict to merge on at the new head with no new review, or "" when it must be reviewed again.

        It stands when the head changed but the pull request's own diff did not: the base was brought in and
        touched none of its files. Behind a patch: workflows from before it review every new head."""
        if not merged.same_diff or not workflow.patched("same-diff-no-review"):
            return ""
        workflow.logger.info(
            "%s: the head moved to %s with the same diff, so the clean review stands",
            workflow.info().workflow_id,
            merged.head_sha[:12],
        )
        return (
            f"{clean}; Muxxy merged the latest {loop.published.base} into the pull request, and its own changes "
            "are the same"
        )

    async def _review(
        self,
        loop: "_Loop",
        reviewers: list[Candidate],
        round_no: int,
        previous: dict | None = None,
        passed_checks: list[str] | None = None,
        inherited: list[str] | None = None,
    ) -> tuple[dict | None, str, tuple[str, str]]:
        """One review round: each reviewer pair in order until one returns a verdict. previous is the round
        before's review, when it asked for changes: this round judges its findings first. passed_checks are
        the code host's checks that passed at this head, which the reviewer does not run again. inherited are
        the head's checks that failed and fail on the base too: the reviewer is told they do not hold the pull
        request, as it is told of the base's failing standing checks. With no verdict, it returns why: in words, and
        as the cause the last reviewer run stopped on, data the task's record keeps unless that cause speaks of the
        task's own work (failures.reviewer_cause)."""
        before = previous or {}
        prompt = await self._loop_prompt(
            loop.prompt_request(
                "review",
                round_no=round_no,
                previous_findings=list(before.get("findings") or []),
                previous_summary=str(before.get("summary") or ""),
                passed_checks=list(passed_checks or []),
                base_failing=[*await self._base_failing(), *(inherited or [])],
            )
        )
        why = cause = ""
        for reviewer in reviewers:
            if loop.left() <= 0 and not self._holds():
                return None, "", (f"the task spent its {usd(loop.limit)} spend limit", failures.NO_GRANT)
            harness, detail = await self._loop_run(
                loop, prompt, reviewer, "review", thinking=None, purpose="a review of the pull request"
            )
            if harness is not None and harness.review:
                return harness.review, reviewer.label, ("", "")
            why, cause = f"{reviewer.label}: {detail}", failures.reviewer_cause(self._stopped_by(harness))
        return None, "", (why, cause)

    async def _merge(self, loop: "_Loop", clean: str, asked_for: bool = False):
        """The merge after a clean review, when the goal allows it or an operator asked for it. Returns the
        merge's result, whose detail is the reason the task ends with."""
        auto = asked_for
        if loop.request.goal_id and not asked_for:
            auto = await self._activity(
                goal_auto_merge,
                loop.request.goal_id,
                start_to_close_timeout=TASK_API_TIMEOUT,
                retry_policy=TASK_API_RETRY,
            )
        # The reasons below are what a person reads on the task: the pull request by its number, what happens
        # next, and no commit, model or profile. GitHub's own refusal goes to the log only.
        said, pr = _review_said(clean), _pull_named(loop.published.pr_url)
        if not auto:
            # goal_merge_opens answers "" since System health fixes stopped waiting for off hours, so this branch
            # never says ready_off_hours now. The call stays behind its patch so workflows from before replay.
            opens = ""
            if loop.request.goal_id and workflow.patched("merge-off-hours-said"):
                opens = await self._activity(
                    goal_merge_opens,
                    loop.request.goal_id,
                    start_to_close_timeout=TASK_API_TIMEOUT,
                    retry_policy=TASK_API_RETRY,
                )
            if opens:
                self._because("ready_off_hours", opens=opens)
                held = f"Muxxy merges it at {opens}: a System health fix merges in off hours."
                return MergeResult(state="ready", detail=f"{said} {_first_upper(pr)} is ready to merge. {held}")
            why = (
                "Its goal leaves merging to you, so press Merge on the task's page."
                if loop.request.goal_id
                else "It has no goal that merges it, so press Merge on the task's page."
            )
            self._because("ready_for_merge" if loop.request.goal_id else "ready_no_goal")
            return MergeResult(state="ready", detail=f"{said} {_first_upper(pr)} is ready to merge. {why}")
        if held := await self._wait_for_base(loop, clean):
            return MergeResult(state="blocked", detail=f"{said} {_first_upper(pr)}: {_no_commits(held)}.")
        # A pull request that changes what runs with the control plane's own access: at Assertive and YOLO
        # another model reviews that change for security, where a person merged it before. An operator's own
        # merge needs none. Behind a patch: a workflow from before it holds such a merge for an operator.
        by_operator = asked_for and loop.request.resume_by == "operator"
        if self._task_id and not by_operator and workflow.patched("security-review"):
            checked = await self._security(loop, pr_url=loop.published.pr_url)
            if checked.asked and not checked.passed and not checked.why and checked.fix is False:
                # The task had its one fix run for a refused change. Sent back again it would be refused again,
                # so the merge is a person's, at every level.
                self._because("security_refused", found=checked.summary.rstrip("."))
                return MergeResult(
                    state="blocked",
                    head_sha=loop.head,
                    detail=(
                        f"{said} A security review did not pass {pr}, after the one fix run it gets: "
                        f"{checked.summary.rstrip('.')}. Read the change, then use Merge on the task's page."
                    ),
                    findings=list(checked.findings),
                )
            if checked.asked and not checked.passed and not checked.why:
                return MergeResult(
                    state="insecure",
                    head_sha=loop.head,
                    detail=f"{said} A security review did not pass {pr}: {checked.summary.rstrip('.')}",
                    findings=list(checked.findings),
                )
            if checked.asked and not checked.passed:
                # Nobody is asked at this level. The round ends unresolved, which the supervisor takes on.
                workflow.logger.warning(
                    "%s: the security review gave no verdict: %s", self._where(), checked.why, extra={"problem": "work"}
                )
                why = f"{said} The security review of {pr} gave no verdict, so it did not merge. The Task Manager takes it on."
                self._because("security_no_verdict", cause=checked.cause)
                return MergeResult(state="unchecked", head_sha=loop.head, detail=why)
        merged = await self._activity(
            merge_pr,
            MergeRequest(
                task_id=self._task_id,
                repo=loop.prepared.repo,
                pr_url=loop.published.pr_url,
                branch=loop.published.branch,
                base=loop.published.base,
                head_sha=loop.head,
                kind=version_kind(loop.request.task_type) if loop.merge_fix is False else "fix",
                asked_for=asked_for,
                by_operator=by_operator,
                goal_id=loop.request.goal_id,
            ),
            start_to_close_timeout=CODE_HOST_TIMEOUT,
            retry_policy=CODE_HOST_RETRY,
        )
        workflow.logger.info("%s: merge at %s: %s", workflow.info().workflow_id, loop.head[:12], merged.state)
        if merged.state in ("blocked", "conflict") and not merged.detail.startswith(HELD_FOR_OPERATOR):
            workflow.logger.warning(
                "%s: the merge of %s at %s was %s: %s",
                self._where(),
                loop.published.pr_url,
                loop.head[:12],
                "refused" if merged.state == "blocked" else "a conflict",
                merged.detail,
                extra={"problem": "work"},
            )
        if merged.state == "merged":
            merged.detail = f"{said} {_first_upper(pr)} merged."
            # Only a merge whose checks are not waited on ends here; one whose are says how they ended.
            self._because("merged", found="passed")
        elif merged.state == "blocked" and merged.detail.startswith(HELD_FOR_OPERATOR):
            merged.detail = f"{said} {_first_upper(pr)} is {merged.detail}"
            self._because("held_for_operator")
        elif merged.state == "blocked":
            merged.detail = _refused(said, pr, merged, _pr_facts(loop.published.pr_url))
            # Which kind is data the merge's answer carries, so no patch: the same activities run in the same order.
            # Old code reads a refusal with stopped checks as a rule not met (merge_refused_by_github).
            if merged.checks == "stopped":
                # A check on its head stopped: the task is ready again, and the Task Manager sends it back through its
                # review loop, whose wait starts the check again (supervisor/rules.py _stopped_check).
                self._because("merge_refused_check_stopped", check=merged.stopped)
            else:
                # Refused only for checks that fail on the base too: the merge waits for the base's repair, and the
                # Task Manager merges it once the base passes them (supervisor/rules.py _to_merge).
                self._because("base_failing" if merged.checks == "inherited" else "merge_refused_by_github")
        return merged

    async def _fix(self, loop: "_Loop", fix: LoopPromptRequest, round_no: int, asked: str = "", review: int = 0) -> str:
        """One fix run on the pull request's branch, published to it. Returns why the loop must stop, or "".

        asked: what the round was asked to fix (shared.ASKS), and review: the review round whose findings it fixes. Its
        summary records them, with the failed checks by name, and a round that changes nothing is recorded with asked.
        One asked only for failed checks does not stop the loop: behind a patch, the loop's next wait runs those
        checks once more at the same head (loop.again), and their result decides. A fix run that finds nothing to
        change has usually found that the check fails for a reason outside the change. A merge's own fix loop ends
        as before."""
        if loop.left() <= 0 and not self._holds():
            self._because("fix_spend_used", round=round_no)
            return f"the task spent its {usd(loop.limit)} spend limit before fix round {round_no}"
        fix.round_no = round_no
        prompt = await self._loop_prompt(fix)
        merge_base = loop.published.base if fix.conflict else ""
        # A fix run that resolves a conflict changes none of the work, and a person watching must be able to
        # tell: the task says so while it runs, and says when the conflict is resolved.
        said = bool(fix.conflict and self._task_id) and workflow.patched("conflict-status")
        if said:
            resolving = f"resolving its pull request's conflict with {loop.published.base}"
            await self._task_status("running", resolving, loop.published.pr_url, kind="resolving_conflict")
        purpose = (
            f"a fix for the conflict with {loop.published.base}"
            if fix.conflict
            else "a fix for what the checks and the review found"
        )
        harness, detail = await self._loop_run(
            loop, prompt, loop.author, "fix", thinking=loop.thinking, merge_base=merge_base, purpose=purpose
        )
        if said and harness is not None and harness.status == "FINISHED":
            resolved = f"its conflict with {loop.published.base} is resolved, and its checks and a review come next"
            await self._task_status("running", resolved, loop.published.pr_url, kind="conflict_resolved")
        if harness is None or harness.status != "FINISHED":
            self._because("fix_unfinished", round=round_no, cause=self._stopped_by(harness))
            return f"fix round {round_no} on {loop.author.label} did not finish: {detail}"
        checks = [check.name for check in fix.failed_checks] if asked == ASKED_CHECKS else []
        republished = await self._publish(
            loop.prepared,
            harness,
            loop.author,
            loop.spent,
            fix_round=round_no,
            fixer=loop,
            head=loop.head,
            asked=asked,
            checks=checks,
            review_round=review if asked == ASKED_FINDINGS else 0,
        )
        if not republished.pr_url or republished.commit == loop.head:
            checks_only = asked == ASKED_CHECKS and not loop.merge_fix
            if checks_only and workflow.patched(CHECKS_AGAIN_PATCH):
                loop.again = checks
                return ""
            self._because("fix_changed_nothing", round=round_no, **({"asked": asked} if asked else {}))
            return f"fix round {round_no} changed nothing"
        loop.head = republished.commit
        return ""

    async def _loop_run(
        self,
        loop: "_Loop",
        prompt: str,
        candidate: Candidate,
        kind: str,
        thinking: str | None,
        merge_base: str = "",
        branch: str | None = None,
        template: str = "",
        from_run: str = "",
        of_pr: bool = True,
        purpose: str = "",
    ) -> tuple[HarnessResult | None, str]:
        """A review or fix run on the pull request's branch, or on branch when given ("": the repo's default
        branch), recorded as the task's next attempt. template: the prompt's, when it is not its kind's own.
        from_run: the run whose unpushed commit it goes on from. of_pr: False for a review-tier run that is not
        a review of the pull request, which then takes no review round number. purpose: what the run is for, in
        words, which a budget hold names."""
        while True:
            harness, detail = await self._one_loop_run(
                loop, prompt, candidate, kind, thinking, merge_base, branch, template, from_run, of_pr, purpose
            )
            last = loop.attempts[-1] if loop.attempts else None
            if last is not None and last.decision == "paused":
                # Its goal was paused: the work is kept, and the run goes on from it on resume. A merge base was
                # brought in by the paused run already, and its work holds that merge.
                kept = await self._keep_paused(last.run_id, loop.published.pr_url if loop.published else "")
                if kept:
                    from_run, merge_base = kept, ""
                    prompt = prompt if prompt.startswith(RESUMED) else RESUMED + prompt
                continue
            # A run that stopped at its spend limit left its work unfinished: ask for more and run it again.
            if not (_out_of_budget(harness) and self._holds()):
                return harness, detail

    async def _one_loop_run(
        self,
        loop: "_Loop",
        prompt: str,
        candidate: Candidate,
        kind: str,
        thinking: str | None,
        merge_base: str,
        branch: str | None,
        template: str = "",
        from_run: str = "",
        of_pr: bool = True,
        purpose: str = "",
    ) -> tuple[HarnessResult | None, str]:
        """One review or fix run, once the task and its goal have the budget for it."""
        info = workflow.info()
        attempt = len(loop.attempts) + 1
        # A budget hold names what the run is for, so the person raising the limit knows what it buys.
        what = f"{purpose} ({kind} run {attempt})" if purpose else f"{kind} run {attempt}"
        grant, loop.limit = await self._grant(
            loop.request.goal_id, loop.limit, loop.spent, _need(loop.attempts, kind), what
        )
        if grant is None:
            self._cause, words = self._no_grant(loop.limit)
            return None, words
        run_id = run_id_for(info.workflow_id, attempt)
        self._current_run_id = run_id
        harness, decision, detail, run_spent = await self._try(
            prompt,
            run_id,
            candidate,
            grant,
            loop.prepared.repo,
            thinking,
            branch=loop.published.branch if branch is None else branch,
            merge_base=merge_base,
            kind=kind,
            template=template or loop_template(kind),
            follows=loop.attempts[-1].run_id if loop.attempts else "",
            from_run=from_run,
            attempt=attempt,
        )
        loop.spent += run_spent
        loop.attempts.append(
            Attempt(
                attempt=attempt,
                tier=kind,
                candidate=candidate.label,
                run_id=run_id,
                decision=decision,
                detail=detail,
                spent_usd=str(run_spent),
                # Behind a patch: a workflow from before it numbers every review-tier run as a round.
                pr_review=of_pr or not workflow.patched("pr-review-rounds"),
            )
        )
        if self._task_id:
            await self._record_attempt(AttemptRecord(self._task_id, loop.attempts[-1], candidate, harness))
        self._unclosed_end(loop.attempts[-1:], loop.attempts)
        workflow.logger.info(
            "%s: %s run %d on %s: %s. Spent $%s of $%s",
            info.workflow_id,
            kind,
            attempt,
            candidate.label,
            detail,
            loop.spent,
            loop.limit,
        )
        if harness is None or harness.status != "FINISHED":
            workflow.logger.warning(
                "%s: %s run %d on %s did not finish: %s",
                self._where(run_id),
                kind,
                attempt,
                candidate.label,
                detail,
                extra={"problem": "work"},
            )
        elif kind == "review" and not harness.review:
            workflow.logger.warning(
                "%s: review run %d on %s ended with no verdict: %s",
                self._where(run_id),
                attempt,
                candidate.label,
                detail,
                extra={"problem": "work"},
            )
        return harness, detail

    async def _already_done(self, loop: "_Loop", harness: HarnessResult) -> tuple[bool, str, str]:
        """Whether the base branch already has the work of a task whose run changed nothing, as another model
        that read it says, with what that model found, and the step a person takes when that model found no change
        to the repository can do the work: every blocking finding is such a step, or a clean verdict's summary is
        one, which is never taken as done. (False, "", "") when no other model could be asked: the task then fails
        as one that changed nothing always has."""
        policy = await self._review_policy(loop)
        if not policy.reviewers:
            return False, "", ""
        prompt = await self._loop_prompt(loop.prompt_request("already_done", answer=harness.answer or ""))
        for reviewer in policy.reviewers:
            if loop.left() <= 0 and not self._holds():
                return False, "", ""
            # On the base branch itself: the run's own branch holds nothing the base does not.
            checked, _ = await self._loop_run(
                loop,
                prompt,
                reviewer,
                "review",
                thinking=None,
                branch="",
                template=loop_template("already_done"),
                purpose="a check that the work is already on the default branch",
                of_pr=False,
            )
            if checked is not None and checked.review:
                review = checked.review
                summary = str(review.get("summary") or "").strip()
                if review.get("verdict") == "clean" and needs_person(summary):
                    return False, summary[:ALREADY_DONE_CHARS], summary[:ALREADY_DONE_CHARS]
                if review.get("verdict") == "clean":
                    return True, summary[:ALREADY_DONE_CHARS], ""
                bodies = [str(f.get("body") or "").strip() for f in review.get("findings") or []]
                blocking = [
                    str(f.get("body") or "").strip() for f in review.get("findings") or [] if f.get("blocking", True)
                ]
                missing = "; ".join(bodies)
                # A step only when every part the check found missing is a person's: code work is never dropped.
                step = "; ".join(blocking) if blocking and all(needs_person(b) for b in blocking) else ""
                return False, (missing or summary).strip()[:ALREADY_DONE_CHARS], step[:ALREADY_DONE_CHARS]
        return False, "", ""

    async def _activity(self, fn: Any, *args: Any, **options: Any) -> Any:
        """An activity's result, as workflow.execute_activity gives it. A deploy restarts the worker on every merge,
        and a stop that cuts an activity short is no failure of its work, so it spends none of the activity's tries.
        A worker stop ends the activity at once, and it runs again once the worker is back, up to WORKER_RESTARTS
        times. An activity that takes up its work where its last attempt left it (RESUMES) keeps Temporal's own
        retries, which carry that over, with WORKER_RESTARTS more of them for the stops. Behind a patch."""
        if workflow.patched("worker-stop-spends-no-try"):
            options["retry_policy"] = _through_stops(fn, options.get("retry_policy"))
        restarts = 0
        while True:
            try:
                return await workflow.execute_activity(fn, *args, **options)
            except ActivityError as err:
                stopped = getattr(err.cause, "type", None) == WORKER_SHUTDOWN
                if not (stopped and restarts < WORKER_RESTARTS and workflow.patched("worker-stop-spends-no-try")):
                    raise
                restarts += 1
                workflow.logger.warning(
                    "%s: the worker restarted under %s; running it again once the worker is back (%d of %d)",
                    self._where(),
                    getattr(fn, "__name__", "an activity"),
                    restarts,
                    WORKER_RESTARTS,
                    extra={"problem": "outside"},
                )
                await workflow.sleep(WORKER_RESTART_WAIT)

    async def _loop_prompt(self, request: LoopPromptRequest) -> str:
        return await self._activity(
            loop_prompt, request, start_to_close_timeout=PREPARE_TIMEOUT, retry_policy=PREPARE_RETRY
        )

    async def _try(
        self,
        prompt: str,
        run_id: str,
        candidate: Candidate,
        left: Decimal,
        repo: str,
        thinking: str | None,
        branch: str = "",
        merge_base: str = "",
        kind: str = "task",
        template: str = "",
        tier: str | None = None,
        follows: str = "",
        from_run: str = "",
        attempt: int = 0,
    ) -> tuple[HarnessResult | None, str, str, Decimal]:
        """One run on one candidate. Returns the result, the decision, why, and what the run spent.

        A Task API task's run first records its prompt as run_prompt, so an operator sees what the run was given,
        and its provenance as run_provenance: the task it came from and the run it follows (follows).

        A run canceled with its workflow records what it spent as run number attempt, before the cancel goes on,
        so its task and goal count it. A run whose cost could not be learned counts all of left, its spend limit.
        So does a failed run whose cleanup failed: it is final, and its caller ends the task once it records it
        (_unclosed_end).
        """
        # The attempt's tier as its caller records it: the route's tier for a task run, else the run's kind.
        attempt_tier = tier if kind == "task" else kind
        run_kind = kind
        # Set before anything is awaited, so a message for the run waits for it from the moment it is named.
        self._live[run_id] = ""
        # A coding or fix run does not start while its goal is paused. Asked for only when one is, so a workflow
        # that never meets a pause replays as it ran.
        if run_kind in PAUSES and self._goal_paused and workflow.patched("goal-pause"):
            await self._hold_paused()
        made = None
        if self._origin is not None:
            made = run_provenance.build(self._origin, run_id, kind, candidate.label, template, tier, follows)
            self._provenance[run_id] = made
        # Behind a patch: workflows started before it record no prompt, and replay as they ran.
        if self._task_id and workflow.patched("run-prompt"):
            await self._record(
                record_prompt, RunPromptRecord(self._task_id, run_id, kind, template, prompt, provenance=made)
            )
        restarts = 0
        failed: ActivityError | None = None
        kind = ""
        # A pause after the check above found no run in progress to stop: it came while the prompt was recorded, or
        # as the hold above ended. So the run holds here until its goal runs again. Nothing is awaited from here to
        # the run's start, so a later pause finds the run in progress and stops it after its turn. Asked for only
        # when the goal is paused here, so a workflow that never meets that replays as it ran.
        while run_kind in PAUSES and self._goal_paused and workflow.patched("goal-pause-before-run"):
            await self._hold_paused()
        self._live[run_id] = run_kind
        self._outside = ""
        # The run's result when it stopped after its turn on an operator's word, kept where the result is in hand.
        stopped: HarnessResult | None = None
        # A deploy that stops the worker under the run spends none of its tries: run_harness keeps Temporal's
        # retries, whose next attempt goes on from the last heartbeat, with WORKER_RESTARTS more of them for stops
        # (_through_stops). Behind a patch: a workflow from before it gave the run three tries, and replays so.
        retries = (
            _through_stops(run_harness, HARNESS_RETRY) if workflow.patched("run-stop-keeps-tries") else HARNESS_RETRY
        )
        while True:
            try:
                harness = await workflow.execute_activity(
                    run_harness,
                    HarnessRequest(
                        run_id=run_id,
                        prompt=prompt,
                        candidate=candidate,
                        spend_limit_usd=str(left),
                        repo=repo,
                        task_id=self._task_id,
                        thinking=thinking,
                        branch=branch,
                        merge_base=merge_base,
                        from_run=from_run,
                        # The repository's guidance goes to every run but the security review, which the change's
                        # author must never instruct (docs/technical-design.md, "Repository guidance").
                        guidance=gets_guidance(repo, template),
                        adds_guidance=adds_guidance(repo, run_kind, template),
                        reads=self._reads,
                        # A coding task's run may end needs_work: _finish reads that end before it publishes.
                        needs_work=run_kind == "task" and self._task_type not in ("plan", "smoke"),
                    ),
                    start_to_close_timeout=harness_timeout(candidate),
                    heartbeat_timeout=HARNESS_HEARTBEAT_TIMEOUT,
                    retry_policy=retries,
                    # On cancel, wait until the activity has stopped pi before the workflow ends.
                    cancellation_type=workflow.ActivityCancellationType.WAIT_CANCELLATION_COMPLETED,
                )
                await self._stop_if_canceled(run_id, candidate, left, attempt, attempt_tier)
                stopped = harness if harness.end_reason == STOPPED_BY_OPERATOR else None
                if harness.status != "FINISHED" and stopped is None:
                    answer = failures.of_run("", harness.end_reason or "", harness.error or "")
                    if self._take_up_again(answer, run_id, restarts):
                        restarts += 1
                        await self._wait_to_take_up(run_id, candidate, left, attempt, attempt_tier)
                        continue
                break
            except asyncio.CancelledError:
                # The cancel came with run_harness's own end, which the SDK raises bare in place of that end, or in
                # a wait to take the run up again. Either way the run is stopped and counted, once.
                if self._cancel_came():
                    await self._record_canceled(run_id, candidate, left, attempt, attempt_tier)
                raise
            except ActivityError as err:
                if isinstance(err.cause, CancelledError):
                    workflow.logger.info("%s: canceled, and run_harness has stopped pi", workflow.info().workflow_id)
                    # Behind a patch: a workflow canceled before it ended without counting its run, and replays so.
                    if workflow.patched("canceled-run-cost"):
                        await self._record_canceled(run_id, candidate, left, attempt, attempt_tier)
                    raise
                await self._stop_if_canceled(run_id, candidate, left, attempt, attempt_tier)
                # A timeout keeps its name: the Task Manager reads it as one that passes (supervisor/failures.py).
                kind = (
                    err.cause.type
                    if isinstance(err.cause, ApplicationError)
                    else ("TimeoutError" if isinstance(err.cause, TimeoutError) else "")
                )
                # A failure on Muxxy's side keeps the run, its sandbox and its model: the same run is taken up
                # again by its run id, and the activity re-attaches to it.
                if self._take_up_again(failures.of_run(kind, "", str(err.cause or err)), run_id, restarts):
                    restarts += 1
                    await self._wait_to_take_up(run_id, candidate, left, attempt, attempt_tier)
                    continue
                # The worker stopped under the run: a deploy restarts it on every merge. That is not the
                # run's failure. The run goes on in its sandbox, so the same run is taken up again once the
                # worker is back: the activity re-attaches to it by its run id. Since run-stop-keeps-tries,
                # Temporal's own attempts take the first stops, and this is reached once they are all used.
                # Behind a patch, which is asked for only here, so a workflow that never meets a restart
                # replays as it ran.
                if kind == WORKER_SHUTDOWN and restarts < WORKER_RESTARTS and workflow.patched("worker-restart"):
                    restarts += 1
                    # A deploy restarted the worker: the run waits for it, as for another system.
                    workflow.logger.warning(
                        "%s: the worker restarted under run %s; taking the run up again (%d of %d)",
                        self._where(),
                        run_id,
                        restarts,
                        WORKER_RESTARTS,
                        extra={"problem": "outside"},
                    )
                    await workflow.sleep(WORKER_RESTART_WAIT)
                    continue
                failed = err
                break
        if failed is not None:
            self._live.pop(run_id, None)
            err = failed
            detail = f"run_harness failed ({kind}): {err.cause}"
            self._cause = kind
            try:
                cleanup = await self._activity(
                    cleanup_run, run_id, start_to_close_timeout=CLEANUP_TIMEOUT, retry_policy=PREPARE_RETRY
                )
            except ActivityError as unclosed:
                # Behind a patch, asked for only here: a workflow from before it failed the task with the cleanup's
                # error, and recorded nothing for the run.
                if isinstance(unclosed.cause, CancelledError) or not workflow.patched("failed-cleanup-cost"):
                    raise
                # No one read what the run spent, so it counts its whole spend limit. Its caller records it, and the
                # task ends then (_unclosed_end): a next run would start into a limit the guess used up.
                self._unclosed.add(run_id)
                detail = f"{detail}; cleanup_run failed: {unclosed.cause or unclosed}"
                return None, "final", detail, self._run_cost(run_id, None, left)
            run_spent = self._run_cost(run_id, cleanup.grant_spent_usd, left)
            if cleanup.sandbox_left:
                detail = f"{detail}; its sandbox was left: {cleanup.sandbox_left}"
            answer = failures.of_run(kind, "", str(err.cause or err))
            return None, self._decide(answer, failures.earlier_step(kind, "")), detail, run_spent
        self._live.pop(run_id, None)
        run_spent = self._run_cost(run_id, harness.grant_spent_usd, left)
        detail = f"ended {harness.status} ({harness.end_reason})"
        paused = run_id in self._pause_stopping
        self._pause_stopping.discard(run_id)
        # Stopped after its turn because its goal was paused: its work holds for the resume, unpublished.
        if paused and stopped is not None and workflow.patched("goal-pause"):
            return stopped, "paused", f"{detail}: its goal was paused", run_spent
        if harness.status == "FINISHED":
            return harness, "finished", detail, run_spent
        answer = failures.of_run("", harness.end_reason or "", harness.error or "")
        decision = self._decide(answer, failures.earlier_step("", harness.end_reason or ""))
        return harness, decision, f"{detail}: {harness.error}", run_spent

    def _take_up_again(self, answer: failures.RunFailure, run_id: str, restarts: int) -> bool:
        """Whether the run is taken up again after its failure: yes for Muxxy's side (failures.of_run), up to
        WORKER_RESTARTS times. The run keeps its sandbox and its model, so a timeout, a lost heartbeat or a system
        that did not answer spends no other candidate. Behind a patch, asked for only here, so a workflow that
        never meets such a failure replays as it ran."""
        if answer.step != failures.TAKE_UP_AGAIN or restarts >= WORKER_RESTARTS:
            return False
        if not workflow.patched("run-failure-owner"):
            return False
        if answer.cause == WORKER_SHUTDOWN:
            # A deploy restarted the worker: the run waits for it, as for another system.
            workflow.logger.warning(
                "%s: the worker restarted under run %s; taking the run up again (%d of %d)",
                self._where(),
                run_id,
                restarts + 1,
                WORKER_RESTARTS,
                extra={"problem": "outside"},
            )
        else:
            workflow.logger.warning(
                "%s: run %s stopped on Muxxy's side (%s); taking the run up again (%d of %d)",
                self._where(),
                run_id,
                answer.cause,
                restarts + 1,
                WORKER_RESTARTS,
                extra={"problem": "outside"},
            )
        return True

    async def _wait_to_take_up(
        self, run_id: str, candidate: Candidate, limit: Decimal, attempt: int, tier: str | None
    ) -> None:
        """Waits before the run is taken up again. A cancel in the wait stops the run and counts what it spent,
        as a cancel during the run does, so a run still going in its sandbox is never left running."""
        try:
            await workflow.sleep(WORKER_RESTART_WAIT)
        except asyncio.CancelledError:
            await self._record_canceled(run_id, candidate, limit, attempt, tier)
            raise

    def _cancel_came(self) -> bool:
        """Whether the workflow's cancel has come, for a run that ended on its own as it came. Behind a patch,
        asked for only once a cancel has come, so a workflow never canceled replays as it ran."""
        return workflow.cancellation_reason() is not None and workflow.patched("cancel-meets-run-end")

    async def _stop_if_canceled(
        self, run_id: str, candidate: Candidate, limit: Decimal, attempt: int, tier: str | None
    ) -> None:
        """Stops the run when the workflow's cancel came as run_harness ended on its own. The SDK hands such a
        cancel to the activity, which never sees it, so the run would go on: taken up again, moved to the next
        candidate or published for a canceled task. It is stopped and counted, as one canceled during the run is,
        and the cancel goes on."""
        if self._cancel_came():
            await self._record_canceled(run_id, candidate, limit, attempt, tier)
            raise asyncio.CancelledError

    def _decide(self, answer: failures.RunFailure, earlier: str) -> str:
        """The decision for a run that did not finish, from failures.of_run's answer. One on Muxxy's side gets
        here after it was taken up again WORKER_RESTARTS times: it is final, and the task goes back to the queue
        as failing outside it (_outside, which _run_loop reads). A workflow from before patch run-failure-owner
        takes the step it took then (earlier), so it replays as it ran."""
        if answer.step == earlier or not workflow.patched("run-failure-owner"):
            return earlier
        if answer.step == failures.TAKE_UP_AGAIN:
            self._outside = answer.cause
            return "final"
        return answer.step

    def _run_cost(self, run_id: str, said: str | None, limit: Decimal) -> Decimal:
        """What a run counts against its task and goal: what its grant spent, or its whole spend limit when no
        one could learn that. Behind a patch: a workflow from before it counted an unknown cost as nothing."""
        if said is not None:
            return Decimal(said)
        if not workflow.patched("unknown-run-cost"):
            return Decimal(0)
        # Reached when the HTTP Gateway or the store could not say what the run spent.
        workflow.logger.error(
            "%s: what the run spent could not be learned, so its whole spend limit $%s counts against the task "
            "and its goal",
            self._where(run_id),
            limit,
            extra={"problem": "outside"},
        )
        return limit

    def _unclosed_end(self, runs: list[Attempt], attempts: list[Attempt]) -> None:
        """Ends the task once one of these recorded runs failed and its cleanup failed too (_try). Such a run counts
        its whole spend limit, which uses up what the task had left. A next run would then hold for budget, or end
        as out of budget, and hide the real cause. So the task fails here, wherever the run ran: its own run, a
        review or fix run, or one of its parallel attempts once none of them finished. The kind names the cleanup,
        and the Task Manager leaves the task to a person (supervisor/failures.py CAUSES), whose Retry gives it its
        spend limit again."""
        run = next((a for a in runs if a.run_id in self._unclosed), None)
        if run is None:
            return
        spent = usd(run.spent_usd)
        self._because("run_cleanup_failed", run=run.attempt, usd=spent)
        raise _failed(
            f"run {run.attempt} on {run.candidate} failed and its cleanup failed too, so it counts its whole {spent} "
            f"spend limit: {run.detail}",
            attempts,
        )

    async def _record_canceled(
        self, run_id: str, candidate: Candidate, limit: Decimal, attempt: int, tier: str | None
    ) -> None:
        """Counts a run canceled with its workflow, once: cleanup_run stops it and reads what it spent, kept when
        run_harness revoked its grant, and a Task API task records it as its attempt, which its goal's spend adds
        up. A cleanup that fails leaves the cost unknown, so the run counts its whole spend limit. The record
        waits out an outage (RUN_COST_RETRY). A record refused for good is logged, and the task still ends
        canceled."""
        if run_id in self._canceled_runs:
            return
        self._canceled_runs.add(run_id)
        try:
            cleanup = await self._activity(
                cleanup_run, run_id, start_to_close_timeout=CLEANUP_TIMEOUT, retry_policy=PREPARE_RETRY
            )
            said = cleanup.grant_spent_usd
        except ActivityError as unclosed:
            # Behind a patch, asked for only here: a workflow from before it recorded nothing for the run.
            if not workflow.patched("canceled-cleanup-cost"):
                self._canceled_unrecorded(run_id, unclosed)
                return
            said = None
        spent = self._run_cost(run_id, said, limit)
        workflow.logger.info("%s: the canceled run spent $%s", self._where(run_id), spent)
        if not self._task_id or attempt <= 0:
            return
        canceled = Attempt(
            attempt=attempt,
            tier=tier,
            candidate=candidate.label,
            run_id=run_id,
            decision="final",
            detail="canceled with its task",
            spent_usd=str(spent),
        )
        try:
            await self._record_attempt(AttemptRecord(self._task_id, canceled, candidate, None))
        except ActivityError as unrecorded:
            self._canceled_unrecorded(run_id, unrecorded)

    def _canceled_unrecorded(self, run_id: str, err: ActivityError) -> None:
        """Logs a canceled run whose cost was not recorded. The task still ends canceled: a failure here does not
        make it a failed task."""
        workflow.logger.error(
            "%s: the canceled run's cost was not recorded: %s",
            self._where(run_id),
            err.cause or err,
            extra={"problem": "outside"},
        )

    @staticmethod
    def _escalation(route_result: RouteResult | None, request: RunTaskInput) -> str | None:
        """The tier one above the one just used up, when the router escalates and the ceiling allows it."""
        if route_result is None or route_result.on_exhausted != "escalate":
            return None
        index = route_result.tiers.index(route_result.tier)
        if index + 1 >= len(route_result.tiers):
            return None
        if request.ceiling and route_result.tiers.index(request.ceiling) <= index:
            return None
        return route_result.tiers[index + 1]


# The activities that take up their work where the last attempt left it, from their heartbeat (activities.py): the
# waits for checks, and a run, whose next attempt re-attaches after the last event it read without reading the
# repository's guidance again.
RESUMES = frozenset({"wait_checks", "wait_merge_checks", "run_harness"})


def _through_stops(fn: Any, policy: RetryPolicy | None) -> RetryPolicy:
    """An activity's retry policy with a worker's stop spending none of its tries (RunTask._activity). A worker's
    stop fails the activity as WorkerShutdown, which Temporal retries like any other failure. One in RESUMES keeps
    those retries, since only Temporal's next attempt has the last heartbeat, and gets WORKER_RESTARTS more of them
    for stops. Any other stops at once, and the workflow runs it again."""
    policy = policy or RetryPolicy()
    if getattr(fn, "__name__", "") in RESUMES:
        more = policy.maximum_attempts + WORKER_RESTARTS if policy.maximum_attempts else 0
        return replace(policy, maximum_attempts=more)
    kept = list(policy.non_retryable_error_types or [])
    return replace(policy, non_retryable_error_types=[*kept, WORKER_SHUTDOWN])


def _pr_facts(pr_url: str) -> dict:
    """The pull request's number, for the facts a person's sentence names; empty when there is none."""
    found = re.search(r"/pull/(\d+)$", pr_url or "")
    return {"number": int(found[1])} if found else {}


def _stop_facts(checks: ChecksResult) -> dict[str, Any]:
    """The data a record of pull request checks that stopped keeps, for said.py to word where it is read: the checks'
    names, how the first stopped and the host's words for it, its time limit and usual time in seconds, the step that
    was running, whether Muxxy had started them again at this commit, and the outside system."""
    stopped = checks.stopped
    return {
        **stopped_facts(stopped),
        "limit_seconds": next((c.limit_seconds for c in stopped if c.limit_seconds), None),
        "usual_seconds": next((c.usual_seconds for c in stopped if c.usual_seconds), None),
        "step": next((c.step for c in stopped if c.step), ""),
        "started": True if any(c.started for c in stopped) else None,
        "system": checks.system,
    }


def _base_how(state: str) -> str:
    """How the default branch's checks stand, as a sentence says it after "the default branch's checks"."""
    return {"failed": "fail", "rerunning": "failed and are being run again"}.get(state, "are still running")


# The failures a task's run ends on that the workflow did not decide itself, by their type: the kind of each.
ERROR_KINDS = {
    "CodeHostError": "run_code_host_error",
    "NoModelKey": "run_no_model_key",
    "HarnessConfigError": "run_config_error",
    "ImageMissing": "run_config_error",
    "SandboxUnavailable": "run_system_down",
    "HarnessUnavailable": "run_system_down",
    "GatewayUnavailable": "run_system_down",
    "ServiceLost": "run_system_down",
    "DiskLimit": "run_disk_limit",
}


# The kind of an activity's error of a type ERROR_KINDS does not name.
UNKNOWN_ERROR = "run_error"


def _own_outcome(kind: str) -> bool:
    """Whether a task's failure of this kind is that task's own outcome, which System health counts as work
    (docs/technical-design.md). An error of no known kind may be Muxxy's bug, and a system that is down is an
    outage: neither is the task's own, so the rules decide those."""
    return kind not in (UNKNOWN_ERROR, "run_system_down")


def _error_kind(err: BaseException) -> tuple[str, dict]:
    """The kind of a failure the workflow did not decide itself (said.py KINDS), from its type."""
    cause = getattr(err, "type", None) or ""
    return ERROR_KINDS.get(cause, UNKNOWN_ERROR), ({"cause": cause} if cause else {})


def _pull_named(pr_url: str) -> str:
    """The pull request as a person is told of it: by its number, or "the pull request" for a local repo's."""
    found = re.search(r"/pull/(\d+)$", pr_url or "")
    return f"pull request #{found[1]}" if found else "the pull request"


def _first_upper(text: str) -> str:
    return text[:1].upper() + text[1:]


# A commit named in a reason, " at 0123456789ab": a person has no use for it there.
_AT_COMMIT = re.compile(r" at [0-9a-f]{7,40}\b")


def _no_commits(text: str) -> str:
    """The text without the commits it names."""
    return _AT_COMMIT.sub("", text).rstrip(". ")


def _review_said(clean: str) -> str:
    """What the review loop's clean verdict comes to, in plain words for a merge's reason: who passed the pull
    request, without the round, the model, the harness profile or the commit the verdict names."""
    if clean.startswith("an operator asked for the merge"):
        return "An operator asked for the merge."
    if found := re.match(r"(.+?) reviewed round \d+ and asked for no change", clean):
        return f"{_first_upper(found[1])} reviewed it and asked for no change."
    if "dismissed every finding" in clean:
        return "An operator dismissed every finding of the review."
    if "raised only follow-ups" in clean:
        return "The review passed with follow-ups only."
    if "came back clean" in clean:
        return "The review passed."
    return f"{_first_upper(_no_commits(clean))}."


def _refused(said: str, pr: str, merged: MergeResult, facts: dict[str, Any]) -> str:
    """Why GitHub's refusal left a reviewed pull request unmerged, and what happens next, in plain words. facts: the
    pull request's number, for a sentence said.py words."""
    if merged.checks == "missing":
        return f"Ready to merge {pr} once GitHub runs its required checks. They haven't started yet."
    if merged.checks == "pending":
        return f"Ready to merge {pr} once its required checks finish. They are still running."
    if merged.checks == "inherited":
        return f"{said} Ready to merge {pr} once the default branch's checks pass. The checks it fails also fail there."
    if merged.checks == "stopped":
        # In the formal voice, as the other refusals are written: "GitHub would not merge" is how the run's end is
        # logged (RunTask.run).
        stopped = {**facts, "check": merged.stopped}
        return f"{said} {kind_text('merge_refused_check_stopped', stopped, {'tone': 'formal'})}"
    return (
        f"{said} GitHub would not merge {pr} yet: a rule on its branch is not met. The Task Manager tries the "
        "merge again, and asks you if GitHub still refuses."
    )


def _conflict_cause(clean_blocked: str) -> str:
    """The cause a conflict its fix runs did not resolve records when a clean review is what the conflict kept from
    merging: the same as a clean review with no fix round left for its conflict (failures.CAUSES), whose words its
    reason has. "" for any other: the kind's own row reads it."""
    return "clean_conflict_no_round" if clean_blocked else ""


def _unresolved_conflict(clean_blocked: str, tries: int) -> str:
    """Why a loop ended on a conflict with the base that its conflict fixes did not resolve. It names the
    clean verdict the conflict kept from merging, when there is one, in the words the supervisor reads."""
    tried = f"{tries} conflict fix runs did not resolve it"
    if clean_blocked:
        return f"{clean_blocked}, but the pull request conflicts with its base, and {tried}"
    return f"the pull request conflicts with its base, and {tried}"


def _above(tier: str, other: str, tiers: list[str]) -> bool:
    """Whether tier is above other among the router's tiers, lowest first. False when either is not one of them: a
    pinned pair has no tier, and a history from before the tiers were read names none."""
    return tier in tiers and other in tiers and tiers.index(tier) > tiers.index(other)


def _earlier_rounds(attempts: list[Attempt]) -> int:
    """How many review rounds the task has had: its runs that reviewed the pull request and finished. A round whose first reviewer
    pair gave no verdict and whose next did counts twice, which skips a number but never repeats one."""
    return sum(1 for a in attempts if a.tier == "review" and a.decision == "finished" and a.pr_review)


class _Loop:
    """What the review loop carries between its steps: the pull request, its head, and the task's spend."""

    def __init__(
        self,
        request: RunTaskInput,
        prepared: PreparedRun,
        author: Candidate,
        published: PublishResult,
        limit: Decimal,
        spent: Decimal,
        attempts: list[Attempt],
        thinking: str | None,
    ) -> None:
        self.request = request
        self.prepared = prepared
        # The pair that makes the loop's fix runs, and the pair that wrote the pull request, which never reviews it:
        # the same pair, unless a sent-back task's fixes go to a stronger one (RunTask._fix_author).
        self.author = author
        self.writer = author
        self.published = published
        self.head = published.commit
        self.limit = limit
        self.spent = spent
        self.attempts = attempts
        self.thinking = thinking
        # The merge commit, once the review loop merges; the task policy's fix rounds, once the loop reads them.
        self.merge_sha = ""
        self.max_rounds = 0
        # Whether the pull request in the loop is a fix for a check that failed after the task's own merge.
        self.merge_fix = False
        # How long a merge waits for the base's own checks, from the task policy; 0: it does not wait.
        self.merge_wait_minutes = 0
        # The failed checks a fix round asked only for them left unchanged (RunTask._fix): the loop's next wait runs
        # them once more at the same head, and their result decides.
        self.again: list[str] = []

    def left(self) -> Decimal:
        return self.limit - self.spent

    def prompt_request(self, kind: str, **fields) -> LoopPromptRequest:
        return LoopPromptRequest(
            kind=kind,
            repo=self.prepared.repo,
            title=self.prepared.title,
            description=self.prepared.description,
            checks=list(self.prepared.checks),
            base=self.published.base,
            branch=self.published.branch,
            pr_url=self.published.pr_url,
            task_id=self.request.task_id,
            **fields,
        )


def version_kind(task_type: str) -> str:
    """What kind of change a task's merge is, for a version worked out from history: a feature task is a
    feature, a docs or test task ships nothing, and any other task of the Task API is a fix. A task with no
    type (one started by hand, outside the Task API) says nothing, and the commit's subject decides."""
    if not task_type:
        return ""
    if task_type == "feature":
        return "feature"
    return "none" if task_type in ("docs", "test") else "fix"


def _need(attempts: list[Attempt], kind: str) -> Decimal:
    """What a run of this kind (task, review or fix) is likely to need: what the task's last run of that kind
    spent, or nothing when it has made none."""
    same = [a for a in attempts if (a.tier if a.tier in ("review", "fix") else "task") == kind]
    return Decimal(same[-1].spent_usd) if same else Decimal(0)


def _raised(answer: str | None, limit: Decimal) -> Decimal:
    """The task's spend limit after an operator's answer to a budget hold: the new limit a "raise:<limit>" names,
    else the limit it had. A raise with no amount only tells the task to look at its goal's budget again."""
    return Decimal(answer.partition(":")[2]) if answer and answer.startswith("raise:") else limit


def _hold_ended(answer: str | None) -> str:
    """How a budget hold ended without the budget it waited for, for its reason and the task's failure: an
    operator's answer, or BUDGET_HOLD passing with none."""
    hours = int(BUDGET_HOLD.total_seconds() // 3600)
    return "an operator ended it" if answer else f"no one raised the budget within {hours} hours"


def _out_of_budget(harness: HarnessResult | None) -> bool:
    """Whether the run stopped because its spend limit was reached."""
    return harness is not None and harness.status != "FINISHED" and harness.end_reason == "spend_limit"


def harness_timeout(candidate: Candidate) -> timedelta:
    """How long one run_harness attempt may take: the profile's max_minutes and the grace for start and Collect."""
    minutes = float(candidate.profile.get("max_minutes") or DEFAULT_RUN_MINUTES)
    return timedelta(minutes=minutes) + HARNESS_GRACE


def _hints(request: RunTaskInput) -> str:
    hints = [f"floor {request.floor}" if request.floor else "", f"ceiling {request.ceiling}" if request.ceiling else ""]
    return "routed by the ai-api-unified router" + "".join(f", {hint}" for hint in hints if hint)


def _failed(message: str, attempts: list[Attempt]) -> ApplicationError:
    """The task's failure, with every run it tried, so the starter can print them."""
    return ApplicationError(message, [vars(a) for a in attempts], type="TaskFailed", non_retryable=True)
