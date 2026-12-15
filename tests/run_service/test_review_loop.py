"""The review loop on a task's pull request, against stand-in activities on Temporal's time-skipping test server.

Each test scripts the checks on each head commit, each review run's verdict,
and what each fix run pushes, then checks how the loop ends: clean, after
fixes, or review_unresolved at a limit.
"""

import asyncio
import re
import uuid
from dataclasses import dataclass, field

import pytest
from temporalio import activity
from temporalio.client import WorkflowFailureError
from temporalio.exceptions import ApplicationError
from temporalio.testing import WorkflowEnvironment
from temporalio.worker import Worker

from meta_harness.run_service.base_checks import BaseChecksRequest, BaseChecksResult, FailedBaseCheck
from meta_harness.run_service.security_review import judged
from meta_harness.run_service.shared import (
    BaseHealth,
    BaseHealthRequest,
    BaseRepair,
    BaseRepairRequest,
    WAITS_FOR_BASE,
    BaseRequest,
    Candidate,
    ChecksRequest,
    CommentRequest,
    ChecksResult,
    CleanupResult,
    FailedCheck,
    FollowUpsRequest,
    HarnessRequest,
    HarnessResult,
    LoopPromptRequest,
    MergeChecksRequest,
    MergeRequest,
    MergeResult,
    PostReviewRequest,
    PreparedRun,
    PublishRequest,
    PublishResult,
    ReviewPolicy,
    RouteRequest,
    RouteResult,
    RunTaskInput,
    SecurityRequest,
    SecurityResult,
    SecurityVerdict,
    StoppedCheck,
)
from meta_harness.run_service.workflows import RunTask
from meta_harness import prompts

QUEUE = "test-review-loop"
REPO = "owner/repo"
BRANCH = "mh/test"


def _ided(findings: list[dict], round_no: int) -> list[dict]:
    """Findings as the workflow carries them: each with its id, its round and its number from 1."""
    return [{**f, "id": f"{round_no}.{n}"} for n, f in enumerate(findings, 1)]


def _pair(profile: str, engine: str, model: str) -> Candidate:
    return Candidate(
        label=f"harness:{profile}/{engine}:{model}",
        profile_name=profile,
        engine=engine,
        model=model,
        profile={"name": profile, "tools": ["read"], "max_turns": 10, "max_minutes": 30, "image": "x"},
    )


AUTHOR = _pair("pi-lean", "claude", "sonnet")
REVIEWER_A = _pair("pi-review", "claude", "opus")
REVIEWER_B = _pair("pi-review", "openai", "sol")
CLEAN = {"verdict": "clean", "summary": "Looks right.", "findings": []}
CHANGES = {
    "verdict": "changes",
    "summary": "One bug.",
    "findings": [{"path": "app.py", "line": 3, "body": "Off by one."}],
}


@dataclass
class Script:
    """The loop's world: checks per head commit, verdicts per review, commits per fix, and what was asked."""

    # The checks' state on each head commit; a head not listed passes. inherited: a check failed there that fails
    # on the base too, which wait_checks leaves out of failed (base_failures.py). A ChecksResult is the answer itself.
    checks: dict[str, "str | ChecksResult"] = field(default_factory=dict)
    # The checks' state on a head once a wait runs failed ones once more (ChecksRequest.again), as checks says it; a
    # head not listed answers as in checks. And each wait's request.
    checks_again: dict[str, "str | ChecksResult"] = field(default_factory=dict)
    checks_asked: list[ChecksRequest] = field(default_factory=list)
    # Each review run's verdict, in order: a dict, or None for a run that ends without one.
    verdicts: list[dict | None] = field(default_factory=list)
    # The commit each fix run's publish returns, in order. The first publish (the PR) returns "c0".
    fix_commits: list[str] = field(default_factory=list)
    reviewers: list[Candidate] = field(default_factory=lambda: [REVIEWER_A, REVIEWER_B])
    max_rounds: int = 3
    unresolved: list[str] = field(default_factory=list)
    run_cost: str = "1.00"
    # The goal's auto_merge, and each merge's result in order (a state, or (state, new head)).
    auto_merge: bool = False
    # When the goal's merge opens, for a System health fix outside off hours; "" for every other goal.
    merge_opens: str = ""
    merges: list = field(default_factory=list)
    # Each merge commit's checks in order: passed, failed, silent (failed with no output), none or pending.
    # None left: passed.
    merge_checks: list[str] = field(default_factory=list)
    # A fix run after a merge changes no file, so its publish opens no pull request.
    fix_changes_nothing: bool = False
    # What each publish answers first, in order: the digest of a workflow change nobody approved yet, or "" to
    # push. None left: it pushes.
    approvals: list[str] = field(default_factory=list)
    # The task's own run changes no file, so there is no pull request at all.
    run_changes_nothing: bool = False
    # Each security review, in order: what is answered with no run, or the verdict its run ends with (a list
    # with the verdict, or None for a run with none). None left: the goal's level asks a person.
    security: list[SecurityResult | list] = field(default_factory=list)
    # How many fix runs the task has for a change a security review refused (security_review.take_fix). None:
    # the result says nothing of it, as one kept before the count did.
    security_fixes: int | None = None
    security_verdict: dict | None = None
    security_asked: list[SecurityRequest] = field(default_factory=list)
    security_kept: list[SecurityVerdict] = field(default_factory=list)
    # How long a merge waits for the base's own checks (0: it does not look), and how they stand each time it
    # looks: healthy, running or failed. None left: healthy.
    merge_wait_minutes: int = 0
    # How long a review that asks for changes waits for an operator before its fix run; 0: no wait.
    hold_minutes: int = 0
    # Whether the goal's level asks no person.
    nobody: bool = False
    comments: list = field(default_factory=list)
    # How many times the worker stops under the first run before it is left to finish.
    worker_restarts: int = 0
    # How many times a deploy stops the worker under the first run, as core reports it (retryable), before it is
    # left to finish. And each run_harness attempt's number and the heartbeat details it started with.
    run_stops: int = 0
    run_attempts: list[tuple[int, list]] = field(default_factory=list)
    # How many times a deploy stops the worker under the base's checks, as core reports it (retryable).
    base_stops: int = 0
    # How many times the worker stops under the loop's wait for checks, as a deploy does.
    loop_restarts: int = 0
    # How many times the worker stops under prepare, as a deploy stops it.
    prepare_restarts: int = 0
    prepared_times: int = 0
    base: list[str] = field(default_factory=list)
    base_asked: list[BaseRepairRequest] = field(default_factory=list)
    # The follow-ups each review after the first is found to have, in order (finding indexes). None left: none.
    follow_ups: list[list[int]] = field(default_factory=list)
    follow_ups_asked: list[FollowUpsRequest] = field(default_factory=list)
    # What bringing the base in before each review finds, in order: current, conflict, or (head_changed, new
    # head), with "same" third when the pull request's own diff did not change. None left: current.
    bases: list = field(default_factory=list)
    bases_asked: list[BaseRequest] = field(default_factory=list)
    # The repo's standing checks that fail on the base (one whose output is "found later" is known only once
    # the base's checks have run), and whether any had no result when the task started.
    base_checks: list[FailedBaseCheck] = field(default_factory=list)
    base_missing: bool = False
    base_asked_about: list[BaseChecksRequest] = field(default_factory=list)
    base_ran: list[BaseChecksRequest] = field(default_factory=list)
    # Each run goes on until it is canceled, heartbeating, and started is set once it runs.
    cancel_runs: bool = False
    # The type of the error a canceled run ends with when it ends on its own as the cancel comes; "": the cancel.
    cancel_ends_as: str = ""
    started: asyncio.Event = field(default_factory=asyncio.Event)
    # What cleanup_run reads off a run's grant: None for a cost no one learned.
    cleanup_cost: str | None = "0"

    # What the agent's blocked tool reported: the first run ends `blocked` with it, and changes nothing.
    run_blocked: dict | None = None
    # What the agent's needs_work tool reported: the first run ends `needs_work` with it, after changing a file.
    run_needs_work: dict | None = None
    runs: list[HarnessRequest] = field(default_factory=list)
    prompts: list[LoopPromptRequest] = field(default_factory=list)
    waited_on: list[str] = field(default_factory=list)
    posted: list[PostReviewRequest] = field(default_factory=list)
    publishes: int = 0
    policy_asked_for: list[str] = field(default_factory=list)
    # The loop's fix author each policy read named, when it was not the pair that wrote the pull request.
    policy_fixers: list[str] = field(default_factory=list)
    merge_requests: list[MergeRequest] = field(default_factory=list)
    merge_checked: list[MergeChecksRequest] = field(default_factory=list)
    publish_requests: list[PublishRequest] = field(default_factory=list)
    goals_asked: list[str] = field(default_factory=list)

    def activities(self):
        @activity.defn(name="prepare")
        async def prepare(request: RunTaskInput) -> PreparedRun:
            self.prepared_times += 1
            if self.prepare_restarts > 0:
                self.prepare_restarts -= 1
                # As a worker's stop ends an activity: retryable, so Temporal's retries would spend its tries.
                raise ApplicationError("Worker is shutting down", type="WorkerShutdown")
            return PreparedRun(
                template="repo-task-v1",
                prompt="task",
                repo=REPO,
                title="Fix the bug",
                description="The bug is in app.py.",
                checks=["pytest -q"],
            )

        @activity.defn(name="route")
        async def route(request: RouteRequest) -> RouteResult:
            return RouteResult(
                tier="standard",
                method="classifier",
                confidence=0.9,
                candidates=[AUTHOR],
                tiers=["standard"],
                on_exhausted="fail",
                classifier_usd="0",
                config_id="c",
                thinking="medium",
            )

        @activity.defn(name="run_harness")
        async def run_harness(request: HarnessRequest) -> HarnessResult:
            self.runs.append(request)
            info = activity.info()
            self.run_attempts.append((info.attempt, list(info.heartbeat_details)))
            if self.run_stops > 0:
                self.run_stops -= 1
                # What the run read before the stop, which its heartbeat keeps for the next attempt.
                activity.heartbeat({"last_event_id": info.attempt * 10, "started": True})
                # As core reports a worker's stop: retryable, so the retry policy decides whether it spends a try.
                raise ApplicationError(
                    "Worker is shutting down and this activity did not complete in time", type="WorkerShutdown"
                )
            if self.worker_restarts > 0:
                self.worker_restarts -= 1
                # What a run activity ends with when its worker shuts down under it.
                raise ApplicationError("Worker is shutting down", type="WorkerShutdown", non_retryable=True)
            if self.cancel_runs:
                self.started.set()
                try:
                    while True:
                        activity.heartbeat()
                        await asyncio.sleep(0.05)
                except asyncio.CancelledError:
                    if not self.cancel_ends_as:
                        raise
                    raise ApplicationError(
                        f"{self.cancel_ends_as}: no answer", type=self.cancel_ends_as, non_retryable=True
                    ) from None
            review = None
            if self.run_blocked is not None and request.prompt == "task":
                return HarnessResult(
                    attempt=1,
                    run_id=request.run_id,
                    status="FINISHED",
                    end_reason="blocked",
                    reattached=False,
                    turns=2,
                    failed_calls=1,
                    tokens_in=10,
                    tokens_out=5,
                    usd=1.0,
                    files_changed=[],
                    answer=None,
                    spend_limit_usd=request.spend_limit_usd,
                    grant_spent_usd=self.run_cost,
                    blocked=self.run_blocked,
                )
            if self.run_needs_work is not None and request.prompt == "task":
                return HarnessResult(
                    attempt=1,
                    run_id=request.run_id,
                    status="FINISHED",
                    end_reason="needs_work",
                    reattached=False,
                    turns=4,
                    failed_calls=0,
                    tokens_in=10,
                    tokens_out=5,
                    usd=1.0,
                    files_changed=["app.py"],
                    answer=None,
                    spend_limit_usd=request.spend_limit_usd,
                    grant_spent_usd=self.run_cost,
                    needs_work=self.run_needs_work,
                )
            if request.prompt in ("review", "already_done"):
                review = self.verdicts.pop(0)
            if request.prompt == "security":
                review = self.security_verdict
            return HarnessResult(
                attempt=1,
                run_id=request.run_id,
                status="FINISHED",
                end_reason="completed",
                reattached=False,
                turns=3,
                failed_calls=0,
                tokens_in=10,
                tokens_out=5,
                usd=1.0,
                files_changed=[],
                answer="done",
                spend_limit_usd=request.spend_limit_usd,
                grant_spent_usd=self.run_cost,
                review=review,
            )

        @activity.defn(name="cleanup_run")
        async def cleanup_run(run_id: str) -> CleanupResult:
            return CleanupResult(grant_spent_usd=self.cleanup_cost)

        @activity.defn(name="publish")
        async def publish(request: PublishRequest) -> PublishResult:
            self.publish_requests.append(request)
            if digest := self.approvals.pop(0) if self.approvals else "":
                assert request.can_wait, "only a workflow that can wait is told so"
                files = [".github/workflows/ci.yml"]
                return PublishResult(BRANCH, "main", "", files, pr_url="", created=False, approval=digest)
            commit = "c0" if self.publishes == 0 else (self.fix_commits.pop(0) if self.fix_commits else "c-new")
            self.publishes += 1
            if (self.fix_changes_nothing and self.publishes > 1) or self.run_changes_nothing:
                return PublishResult(
                    branch=request.branch or BRANCH, base="main", commit="", files=[], pr_url="", created=False
                )
            return PublishResult(
                branch=request.branch or BRANCH,
                base="main",
                commit=commit,
                files=["app.py"],
                pr_url=f"https://github.com/{REPO}/pull/7",
                created=self.publishes == 1,
            )

        @activity.defn(name="wait_checks")
        async def wait_checks(request: ChecksRequest) -> ChecksResult:
            self.waited_on.append(request.head_sha)
            self.checks_asked.append(request)
            if self.loop_restarts > 0:
                self.loop_restarts -= 1
                raise ApplicationError("Worker is shutting down", type="WorkerShutdown", non_retryable=True)
            again = request.again and request.head_sha in self.checks_again
            state = (self.checks_again if again else self.checks).get(request.head_sha, "passed")
            if isinstance(state, ChecksResult):
                return state
            if state == "inherited":
                # tests failed, and fails on the base too: wait_checks says it passed, with the base's failure beside.
                return ChecksResult(state="passed", passed=["lint"], inherited=["tests"])
            failed = [FailedCheck("tests", "1 failed: test_app")] if state == "failed" else []
            return ChecksResult(state=state, failed=failed, passed=["tests"] if state == "passed" else [])

        @activity.defn(name="wait_merge_checks")
        async def wait_merge_checks(request: MergeChecksRequest) -> ChecksResult:
            self.merge_checked.append(request)
            state = self.merge_checks.pop(0) if self.merge_checks else "passed"
            failed = [FailedCheck("deploy", "terraform apply failed")] if state in ("failed", "pending") else []
            if state == "silent":
                state, failed = "failed", [FailedCheck("deploy", "")]
            return ChecksResult(state=state, failed=failed)

        @activity.defn(name="review_policy")
        async def review_policy(author_model: str, fixer_model: str = "") -> ReviewPolicy:
            self.policy_asked_for.append(author_model)
            if fixer_model:
                self.policy_fixers.append(fixer_model)
            reviewers = [r for r in self.reviewers if f"{r.engine}:{r.model}" != author_model]
            # The loop's own fix author reviews only when no other model can, as the activity says.
            reviewers = [r for r in reviewers if f"{r.engine}:{r.model}" != fixer_model] or reviewers
            return ReviewPolicy(
                reviewers=reviewers,
                max_rounds=self.max_rounds,
                unresolved=self.unresolved,
                merge_wait_minutes=self.merge_wait_minutes,
                hold_minutes=self.hold_minutes,
            )

        @activity.defn(name="post_comment")
        async def post_comment(request: CommentRequest) -> str:
            self.comments.append(request)
            return "https://github.com/owner/repo/pull/7#comment"

        @activity.defn(name="base_health")
        async def base_health(request: BaseHealthRequest) -> BaseHealth:
            self.base_asked.append(request)
            state = self.base.pop(0) if self.base else "healthy"
            return BaseHealth(state=state, sha="b0b0b0b0b0b0", checks=[] if state == "healthy" else ["deploy"])

        @activity.defn(name="repair_base")
        async def repair_base(request: BaseRepairRequest) -> BaseRepair:
            # A policy of 0 minutes is read by the activity itself, which then does not look.
            if self.merge_wait_minutes <= 0:
                return BaseRepair("healthy")
            self.base_asked.append(request)
            state = self.base.pop(0) if self.base else "healthy"
            return BaseRepair(state, "b0b0b0b0b0b0", [] if state == "healthy" else ["deploy"], self.merge_wait_minutes)

        @activity.defn(name="loop_prompt")
        async def loop_prompt(request: LoopPromptRequest) -> str:
            self.prompts.append(request)
            return request.kind

        @activity.defn(name="post_review")
        async def post_review(request: PostReviewRequest) -> str:
            self.posted.append(request)
            return f"https://github.com/{REPO}/pull/7#review-{request.round_no}"

        @activity.defn(name="review_follow_ups")
        async def review_follow_ups(request: FollowUpsRequest) -> list[int]:
            self.follow_ups_asked.append(request)
            return self.follow_ups.pop(0) if self.follow_ups else []

        @activity.defn(name="goal_auto_merge")
        async def goal_auto_merge(goal_id: str) -> bool:
            self.goals_asked.append(goal_id)
            return self.auto_merge

        @activity.defn(name="goal_merge_opens")
        async def goal_merge_opens(goal_id: str) -> str:
            return self.merge_opens

        @activity.defn(name="merge_pr")
        async def merge_pr(request: MergeRequest) -> MergeResult:
            self.merge_requests.append(request)
            answer = self.merges.pop(0) if self.merges else "merged"
            if isinstance(answer, MergeResult):
                return answer
            # A tuple is (state, new head), with "same" third when the pull request's own diff did not change.
            state, head, *same = answer if isinstance(answer, tuple) else (answer, request.head_sha)
            return MergeResult(
                state=state,
                merge_sha="m1" if state == "merged" else "",
                head_sha=head,
                detail="x",
                same_diff=bool(same),
            )

        @activity.defn(name="asks_nobody")
        async def asks_nobody(goal_id: str) -> bool:
            return self.nobody

        @activity.defn(name="security_prompt")
        async def security_prompt(request: SecurityRequest) -> SecurityResult:
            self.security_asked.append(request)
            answer = self.security.pop(0) if self.security else SecurityResult(asked=False)
            if isinstance(answer, SecurityResult):
                return answer
            self.security_verdict = answer[0]
            return SecurityResult(asked=True, subject=f"s-{request.subject or request.head_sha}", prompt="security")

        @activity.defn(name="keep_security_review")
        async def keep_security_review(request: SecurityVerdict) -> SecurityResult:
            self.security_kept.append(request)
            found = judged(request.review, request.reviewer)
            fix = None
            if not found.passed and self.security_fixes is not None:
                fix, self.security_fixes = self.security_fixes > 0, self.security_fixes - 1
            return SecurityResult(True, found.passed, found.summary, found.findings, subject=request.subject, fix=fix)

        @activity.defn(name="bring_base")
        async def bring_base(request: BaseRequest) -> MergeResult:
            self.bases_asked.append(request)
            answer = self.bases.pop(0) if self.bases else "current"
            state, head, *same = answer if isinstance(answer, tuple) else (answer, request.head_sha)
            return MergeResult(state=state, head_sha=head, detail="x", same_diff=bool(same))

        @activity.defn(name="known_base_checks")
        async def known_base_checks(request: BaseChecksRequest) -> BaseChecksResult:
            self.base_asked_about.append(request)
            return BaseChecksResult(
                commit="b0",
                failing=[c for c in self.base_checks if c.output != "found later"],
                missing=self.base_missing,
            )

        @activity.defn(name="run_base_checks")
        async def run_base_checks(request: BaseChecksRequest) -> BaseChecksResult:
            self.base_ran.append(request)
            if self.base_stops > 0:
                self.base_stops -= 1
                raise ApplicationError(
                    "Worker is shutting down and this activity did not complete in time", type="WorkerShutdown"
                )
            return BaseChecksResult(commit=request.commit, failing=list(self.base_checks))

        return [
            known_base_checks,
            run_base_checks,
            bring_base,
            goal_auto_merge,
            goal_merge_opens,
            merge_pr,
            prepare,
            route,
            run_harness,
            cleanup_run,
            publish,
            wait_checks,
            wait_merge_checks,
            base_health,
            repair_base,
            asks_nobody,
            security_prompt,
            keep_security_review,
            post_comment,
            review_policy,
            loop_prompt,
            post_review,
            review_follow_ups,
        ]


@pytest.fixture
async def env():
    try:
        environment = await WorkflowEnvironment.start_time_skipping()
    except Exception as err:  # noqa: BLE001 - the test server is a download; without it these tests cannot run
        pytest.skip(f"Temporal's time-skipping test server is not available: {err}")
    async with environment:
        yield environment


async def _run(env: WorkflowEnvironment, script: Script, spend: str = "10.00", review: bool = True, goal_id=""):
    async with Worker(env.client, task_queue=QUEUE, workflows=[RunTask], activities=script.activities()):
        return await env.client.execute_workflow(
            RunTask.run,
            RunTaskInput(task="Fix the bug.", repo=REPO, spend_limit_usd=spend, review=review, goal_id=goal_id),
            id=f"run-task-test-{uuid.uuid4().hex[:8]}",
            task_queue=QUEUE,
        )


def _kinds(result) -> list[str | None]:
    return [a.tier for a in result.attempts]


async def test_a_clean_first_review_by_another_model_ends_the_loop_clean(env):
    script = Script(verdicts=[CLEAN])

    result = await _run(env, script)

    assert result.outcome == "clean"
    assert _kinds(result) == ["standard", "review"]
    # The author's model asked for its reviewers, so the policy can leave it out.
    assert script.policy_asked_for == ["claude:sonnet"]
    review_run = script.runs[1]
    assert review_run.candidate.label == REVIEWER_A.label
    assert review_run.branch == BRANCH, "a review run clones the pull request's branch"
    assert review_run.thinking is None
    assert [p.round_no for p in script.posted] == [1]
    assert script.posted[0].head_sha == "c0" and script.posted[0].review == CLEAN
    review_prompt = script.prompts[0]
    assert (review_prompt.title, review_prompt.description, review_prompt.checks) == (
        "Fix the bug",
        "The bug is in app.py.",
        ["pytest -q"],
    )
    assert (review_prompt.base, review_prompt.branch) == ("main", BRANCH)


async def test_changes_go_to_a_fix_on_the_author_and_the_new_head_is_checked_and_reviewed(env):
    script = Script(verdicts=[CHANGES, CLEAN], fix_commits=["c1"])

    result = await _run(env, script)

    assert result.outcome == "clean"
    assert _kinds(result) == ["standard", "review", "fix", "review"]
    fix_run = script.runs[2]
    assert fix_run.candidate.label == AUTHOR.label
    assert fix_run.branch == BRANCH
    assert fix_run.thinking == "medium", "a fix run keeps the routed tier's thinking"
    fix_prompt = next(p for p in script.prompts if p.kind == "fix")
    assert fix_prompt.findings == _ided(CHANGES["findings"], 1) and fix_prompt.summary == "One bug."
    assert fix_prompt.round_no == 1
    assert script.waited_on == ["c0", "c1"]
    assert [(p.round_no, p.head_sha) for p in script.posted] == [(1, "c0"), (2, "c1")]
    assert result.outcome_reason.startswith("The review passed.")


async def test_failed_checks_go_to_a_fix_with_the_check_output_before_any_review(env):
    script = Script(checks={"c0": "failed"}, verdicts=[CLEAN], fix_commits=["c1"])

    result = await _run(env, script)

    assert result.outcome == "clean"
    assert _kinds(result) == ["standard", "fix", "review"]
    fix_prompt = script.prompts[0]
    assert fix_prompt.kind == "fix"
    assert [c.name for c in fix_prompt.failed_checks] == ["tests"]
    assert script.waited_on == ["c0", "c1"]


async def test_a_pull_request_whose_only_failed_check_fails_on_the_base_too_goes_to_review_with_no_fix(env):
    # The base's own failing check is separate work (first principle 2): a fix run told to leave it changed
    # nothing, and the task ended review_unresolved.
    script = Script(checks={"c0": "inherited"}, verdicts=[CLEAN], auto_merge=True)

    result = await _run(env, script, goal_id="g-1")

    assert result.outcome == "merged"
    assert _kinds(result) == ["standard", "review"], "no fix run"
    assert all(p.kind != "fix" for p in script.prompts)
    review_prompt = next(p for p in script.prompts if p.kind == "review")
    assert review_prompt.base_failing == ["tests"], "the reviewer is told the base fails it too"
    assert review_prompt.passed_checks == ["lint"]
    assert script.waited_on == ["c0"]


async def test_a_failure_only_the_pull_request_has_still_goes_to_a_fix(env):
    script = Script(checks={"c0": "failed"}, verdicts=[CLEAN], fix_commits=["c1"], auto_merge=True)

    result = await _run(env, script, goal_id="g-1")

    assert result.outcome == "merged"
    assert _kinds(result) == ["standard", "fix", "review"]
    assert [c.name for c in next(p for p in script.prompts if p.kind == "fix").failed_checks] == ["tests"]


# --- A check that stopped goes to its owner (failures.of_check) ---

WEB = "console web app"


def _stopped(cause: str, system: str = "", **check) -> ChecksResult:
    """What the wait answers for a check that stopped where no failure was the work's."""
    return ChecksResult(state="stopped", cause=cause, stopped=[StoppedCheck(WEB, **check)], system=system)


LIMIT_LOW = _stopped("check_limit_low", stop="time_limit", limit_seconds=600, usual_seconds=480, started=True)


async def test_december_14_a_check_stopped_after_a_fix_run_ends_the_loop_with_no_fix_run_and_no_findings(env):
    """GitHub stopped a pull request's check at its 10-minute limit twice. Muxxy sent a fix run for each stop, and said
    the review still had findings when no review had run."""
    script = Script(checks={"c0": "failed", "c1": LIMIT_LOW}, verdicts=[CLEAN], fix_commits=["c1"])

    result = await _run(env, script)

    assert result.outcome == "review_unresolved"
    assert _kinds(result) == ["standard", "fix"], "a fix run for the failure, none for the stop, and no review"
    assert script.waited_on == ["c0", "c1"] and script.posted == []
    assert result.outcome_reason == (
        "Console web app stopped at its 10-minute time limit, and it usually takes 8 minutes, so the limit is too low."
    )
    assert "finding" not in result.outcome_reason and "review" not in result.outcome_reason


async def test_a_check_stopped_twice_at_its_limit_with_no_usual_time_starts_no_fix_run(env):
    unknown = _stopped("check_limit_unknown", stop="time_limit", limit_seconds=600, step="build", started=True)
    script = Script(checks={"c0": unknown})

    result = await _run(env, script)

    assert result.outcome == "review_unresolved" and _kinds(result) == ["standard"]
    assert result.outcome_reason == (
        'Console web app stopped twice at its 10-minute time limit, in the step "build", and Muxxy has no usual time '
        "to judge the limit by."
    )


async def test_a_check_stopped_while_github_actions_is_down_names_actions_and_starts_nothing(env):
    down = _stopped("checks_stopped_outside", stop="time_limit", limit_seconds=600, system="github_actions")
    script = Script(checks={"c0": down})

    result = await _run(env, script)

    assert result.outcome == "review_unresolved" and _kinds(result) == ["standard"]
    assert (
        result.outcome_reason
        == "Console web app stopped while GitHub Actions was down. (outside_system github_actions)"
    )


async def test_a_check_stopped_at_twice_its_usual_time_goes_to_a_fix_run_with_the_limit(env):
    stopped = FailedCheck(WEB, "", stop="time_limit", limit_seconds=1200, usual_seconds=600, step="build")
    script = Script(checks={"c0": ChecksResult(state="failed", failed=[stopped])}, verdicts=[CLEAN], fix_commits=["c1"])

    result = await _run(env, script)

    assert result.outcome == "clean" and _kinds(result) == ["standard", "fix", "review"]
    [told] = next(p for p in script.prompts if p.kind == "fix").failed_checks
    assert (told.limit_seconds, told.usual_seconds, told.step) == (1200, 600, "build")


async def test_checks_a_newer_commit_holds_start_nothing_and_the_loop_goes_on_at_the_new_head(env):
    script = Script(checks={"c0": ChecksResult(state="replaced", head="c5")}, verdicts=[CLEAN])

    result = await _run(env, script)

    assert result.outcome == "clean" and _kinds(result) == ["standard", "review"], "no fix run, and nobody asked"
    assert script.waited_on == ["c0", "c5"]
    assert [p.head_sha for p in script.posted] == ["c5"], "the review is of the new head"


async def test_a_merge_github_refuses_for_checks_the_base_fails_too_waits_for_the_base(env):
    refused = MergeResult(
        state="blocked", head_sha="c0", detail="405: required status check tests failed", checks="inherited"
    )
    script = Script(checks={"c0": "inherited"}, verdicts=[CLEAN], auto_merge=True, merges=[refused])

    result = await _run(env, script, goal_id="g-1")

    assert result.outcome == "clean", "the task ends ready, and the Task Manager merges it once the base passes"
    assert "once the default branch's checks pass" in result.outcome_reason
    assert _kinds(result) == ["standard", "review"]


async def test_the_loop_stops_unresolved_after_max_rounds_of_fixes(env):
    script = Script(verdicts=[CHANGES, CHANGES, CHANGES], fix_commits=["c1", "c2"], max_rounds=2)

    result = await _run(env, script)

    assert result.outcome == "review_unresolved"
    assert "2 fix rounds" in result.outcome_reason
    assert _kinds(result) == ["standard", "review", "fix", "review", "fix", "review"]


async def test_a_fix_that_changes_nothing_ends_the_loop(env):
    script = Script(verdicts=[CHANGES], fix_commits=["c0"])

    result = await _run(env, script)

    assert result.outcome == "review_unresolved"
    assert "changed nothing" in result.outcome_reason


async def test_a_reviewer_with_no_verdict_hands_the_round_to_the_next_reviewer(env):
    script = Script(verdicts=[None, CLEAN])

    result = await _run(env, script)

    assert result.outcome == "clean"
    assert [r.candidate.label for r in script.runs[1:]] == [REVIEWER_A.label, REVIEWER_B.label]
    assert script.posted[0].reviewer == REVIEWER_B.label


async def test_no_reviewer_leaves_the_pull_request_unreviewed_with_the_reason(env):
    script = Script(reviewers=[], unresolved=["harness:pi-review/claude:opus: unknown harness profile pi-review"])

    result = await _run(env, script)

    assert result.outcome == "unreviewed"
    assert "unknown harness profile pi-review" in result.outcome_reason
    assert _kinds(result) == ["standard"]
    assert script.posted == []


async def test_the_spend_limit_stops_the_loop(env):
    # The first run spends $2 of $3, a review spends the rest, and no fix can start.
    script = Script(verdicts=[CHANGES], run_cost="1.50")

    result = await _run(env, script, spend="3.00")

    assert result.outcome == "review_unresolved"
    assert "spend limit" in result.outcome_reason
    assert _kinds(result) == ["standard", "review"]


async def test_with_the_loop_off_the_pull_request_is_left_as_opened(env):
    script = Script()

    result = await _run(env, script, review=False)

    assert result.outcome == ""
    assert _kinds(result) == ["standard"]
    assert script.waited_on == []


# --- The merge ----------------------------------------------------------------------------------------


async def test_a_clean_pull_request_merges_at_the_reviewed_commit_when_its_goal_allows(env):
    script = Script(verdicts=[CLEAN], auto_merge=True)

    result = await _run(env, script, goal_id="g-1")

    assert result.outcome == "merged"
    assert script.goals_asked == ["g-1"]
    merge = script.merge_requests[0]
    assert (merge.head_sha, merge.base, merge.branch) == ("c0", "main", BRANCH)
    assert result.outcome_reason.startswith("The review passed. Pull request #7 merged")


async def test_a_failed_check_on_the_merge_commit_becomes_a_fix_pull_request_that_merges(env):
    script = Script(verdicts=[CLEAN, CLEAN], auto_merge=True, merge_checks=["failed", "passed"])

    result = await _run(env, script, goal_id="g-1")

    assert result.outcome == "merged"
    assert [c.merge_sha for c in script.merge_checked] == ["m1", "m1"]
    assert script.merge_checked[0].base == "main"
    fix_run = script.runs[2]
    assert fix_run.branch == "", "the fix after a merge starts from the base, not the merged branch"
    fix_prompt = next(p for p in script.prompts if p.merged_pr)
    assert fix_prompt.merged_pr == f"https://github.com/{REPO}/pull/7"
    assert [f.name for f in fix_prompt.failed_checks] == ["deploy"]
    fix_pr = script.publish_requests[1]
    assert fix_pr.branch.endswith("-merge-1") and fix_pr.branch.startswith("mh/")
    assert fix_pr.ticket == "", "the issue closed with the first merge, so the fix closes nothing"
    assert "deploy failed on its merge commit" in fix_pr.note
    assert len(script.merge_requests) == 2, "the fix pull request went through the review loop and merged"
    assert "the merge commit's checks: passed" in result.outcome_reason


async def test_a_merge_check_that_failed_with_no_output_starts_no_fix_run(env):
    script = Script(verdicts=[CLEAN], auto_merge=True, merge_checks=["silent"])

    result = await _run(env, script, goal_id="g-1")

    assert result.outcome == "merge_checks_failed"
    assert "deploy failed on the merge commit m1 with no output a fix run could act on" in result.outcome_reason
    assert _kinds(result) == ["standard", "review"], "no fix run"


async def test_a_fix_that_changed_nothing_looks_at_the_merge_checks_once_more(env):
    passed = Script(verdicts=[CLEAN], auto_merge=True, merge_checks=["failed", "passed"], fix_changes_nothing=True)
    result = await _run(env, passed, goal_id="g-1")
    assert result.outcome == "merged", "a newer commit's passing run settled it"
    assert len(passed.merge_checked) == 2 and _kinds(result).count("fix") == 1

    failed = Script(verdicts=[CLEAN], auto_merge=True, merge_checks=["failed", "failed"], fix_changes_nothing=True)
    result = await _run(env, failed, goal_id="g-1")
    assert result.outcome == "merge_checks_failed" and "its fix changed nothing" in result.outcome_reason
    assert _kinds(result).count("fix") == 1, "no second fix run"


async def test_failures_are_logged_as_warnings_that_name_the_task_and_the_run(env, caplog):
    import logging

    caplog.set_level(logging.WARNING, logger="temporalio.workflow")
    script = Script(verdicts=[None], auto_merge=True)

    result = await _run(env, script, goal_id="g-1")

    assert result.outcome == "review_unresolved"
    warned = [r.getMessage() for r in caplog.records if r.name == "temporalio.workflow" and r.levelname == "WARNING"]
    assert any(
        ":run-2: review run 2 on " in w and "ended with no verdict" in w and w.startswith("task ") for w in warned
    )

    caplog.clear()
    script = Script(verdicts=[CLEAN], auto_merge=True, merge_checks=["silent"])
    await _run(env, script, goal_id="g-1")
    warned = [r.getMessage() for r in caplog.records if r.name == "temporalio.workflow" and r.levelname == "WARNING"]
    assert any("checks on the merge commit m1 failed: deploy" in w for w in warned)


async def test_a_merge_commit_with_no_checks_ends_merged(env):
    script = Script(verdicts=[CLEAN], auto_merge=True, merge_checks=["none"])

    result = await _run(env, script, goal_id="g-1")

    assert result.outcome == "merged" and "the merge commit's checks: none ran" in result.outcome_reason
    assert script.publishes == 1


async def test_merge_checks_still_running_after_the_wait_fail_the_task(env):
    script = Script(verdicts=[CLEAN], auto_merge=True, merge_checks=["pending"])

    result = await _run(env, script, goal_id="g-1")

    assert result.outcome == "merge_checks_failed"
    assert "did not finish in 120 minutes: deploy" in result.outcome_reason


async def test_a_merge_commit_that_keeps_failing_uses_up_the_fix_rounds(env):
    script = Script(verdicts=[CLEAN, CLEAN], auto_merge=True, merge_checks=["failed", "failed"], max_rounds=1)

    result = await _run(env, script, goal_id="g-1")

    assert result.outcome == "merge_checks_failed"
    assert "the 1 fix rounds are used up" in result.outcome_reason


async def test_with_auto_merge_off_a_clean_pull_request_waits_for_an_operator(env):
    script = Script(verdicts=[CLEAN], auto_merge=False)

    result = await _run(env, script, goal_id="g-1")

    assert result.outcome == "clean"
    assert script.merge_requests == []
    assert "Its goal leaves merging to you, so press Merge" in result.outcome_reason


async def test_a_merge_that_waits_for_off_hours_says_when_muxxy_merges_and_asks_nobody(env):
    """VL-15336: a System health fix at YOLO passed review at 2:47 PM, and its task said its goal left merging to
    the person, who pressed a Merge that was refused."""
    script = Script(verdicts=[CLEAN], auto_merge=False, merge_opens="7 PM Chicago time")

    result = await _run(env, script, goal_id="g-1")

    assert result.outcome == "clean"
    assert script.merge_requests == []
    assert "Muxxy merges it at 7 PM Chicago time" in result.outcome_reason
    assert "press Merge" not in result.outcome_reason


@pytest.mark.parametrize(
    ("checks", "said"),
    [
        ("missing", "Ready to merge pull request #7 once GitHub runs its required checks. They haven't started yet."),
        ("pending", "Ready to merge pull request #7 once its required checks finish. They are still running."),
    ],
)
async def test_a_merge_refused_for_required_checks_says_so_in_plain_words(env, checks, said):
    """PR #903, 2026-12-02: GitHub Actions was down, GitHub refused the merge for its 5 required checks, and the
    task's reason was the review's model and commit, then the API path and JSON body of GitHub's refusal."""
    refused = MergeResult(
        state="blocked",
        head_sha="c0",
        detail='GitHub PUT /repos/o/r/pulls/7/merge answered 405: {"message":"5 of 5 required status checks are '
        'expected."} (mergeable_state blocked)',
        checks=checks,
        missing=["e2e", "tests"] if checks == "missing" else [],
    )
    script = Script(verdicts=[CLEAN], auto_merge=True, merges=[refused])

    result = await _run(env, script, goal_id="g-1")

    assert result.outcome == "clean" and result.outcome_reason == said
    for leaked in ("/repos/", "{", "mergeable_state", "harness:", "c0"):
        assert leaked not in result.outcome_reason
    assert not re.search(r"\b[0-9a-f]{7,40}\b", result.outcome_reason)
    from meta_harness.supervisor import failures

    assert failures.from_words(result.outcome_reason).merge_waits_on_checks, (
        "the Task Manager reads it as a wait on checks"
    )


async def test_a_merge_refused_for_a_rule_a_person_meets_names_the_pull_request_and_not_the_refusal(env):
    refused = MergeResult(state="blocked", head_sha="c0", detail="405: At least 1 approving review is required")
    script = Script(verdicts=[CLEAN], auto_merge=True, merges=[refused])

    result = await _run(env, script, goal_id="g-1")

    assert result.outcome == "clean"
    assert result.outcome_reason.startswith("The review passed. GitHub would not merge pull request #7 yet")
    assert "405" not in result.outcome_reason and "approving review" not in result.outcome_reason


async def test_a_merge_refused_while_a_check_stopped_names_the_check_and_never_says_it_failed(env):
    """The task ends ready with merge_refused_check_stopped (supervisor/failures.py CAUSES), and the Task Manager sends
    it back through its review loop, whose wait starts the check again."""
    refused = MergeResult(
        state="blocked",
        head_sha="c0",
        detail='405: Required status check "web" is expected.',
        checks="stopped",
        stopped=["web"],
    )
    script = Script(verdicts=[CLEAN], auto_merge=True, merges=[refused])

    result = await _run(env, script, goal_id="g-1")

    assert result.outcome == "clean"
    assert result.outcome_reason == (
        "The review passed. GitHub would not merge pull request #7, because web stopped before finishing. "
        "Muxxy runs web again."
    )
    assert "fail" not in result.outcome_reason and "405" not in result.outcome_reason


async def test_a_task_with_no_goal_never_merges_and_never_asks(env):
    script = Script(verdicts=[CLEAN], auto_merge=True)

    result = await _run(env, script)

    assert result.outcome == "clean" and script.goals_asked == [] and script.merge_requests == []
    assert "no goal" in result.outcome_reason


async def test_a_commit_after_the_review_is_checked_and_reviewed_before_it_merges(env):
    script = Script(verdicts=[CLEAN, CLEAN], auto_merge=True, merges=[("head_changed", "c9"), "merged"])

    result = await _run(env, script, goal_id="g-1")

    assert result.outcome == "merged"
    assert script.waited_on == ["c0", "c9"]
    assert [p.head_sha for p in script.posted] == ["c0", "c9"]
    assert [m.head_sha for m in script.merge_requests] == ["c0", "c9"]


async def test_the_base_brought_in_without_changing_the_diff_reruns_the_checks_and_merges_with_no_new_review(env):
    script = Script(verdicts=[CLEAN], auto_merge=True, merges=[("head_changed", "c9", "same"), "merged"])

    result = await _run(env, script, goal_id="g-1")

    assert result.outcome == "merged"
    assert script.waited_on == ["c0", "c9"], "the new head's checks run"
    assert [p.head_sha for p in script.posted] == ["c0"], "and it is not reviewed again"
    assert [m.head_sha for m in script.merge_requests] == ["c0", "c9"]
    assert result.outcome_reason.startswith("The review passed. Pull request #7 merged")


async def test_a_standing_clean_review_is_dropped_when_the_new_heads_checks_fail(env):
    script = Script(
        verdicts=[CLEAN, CLEAN],
        auto_merge=True,
        merges=[("head_changed", "c9", "same"), "merged"],
        checks={"c9": "failed"},
        fix_commits=["c10"],
    )

    result = await _run(env, script, goal_id="g-1")

    assert result.outcome == "merged"
    assert [p.head_sha for p in script.posted] == ["c0", "c10"], "the fix's commit is reviewed"


async def test_a_review_after_the_first_is_given_the_round_befores_findings(env):
    script = Script(verdicts=[CHANGES, CLEAN], fix_commits=["c1"])

    await _run(env, script)

    first, second = [p for p in script.prompts if p.kind == "review"]
    assert first.previous_findings == [] and first.round_no == 1
    assert second.round_no == 2 and second.previous_findings == _ided(CHANGES["findings"], 1)
    assert second.previous_summary == CHANGES["summary"]
    assert first.passed_checks == ["tests"] == second.passed_checks, "each review is told the checks that passed"


async def test_a_merge_waits_until_the_bases_own_checks_have_passed(env):
    script = Script(verdicts=[CLEAN], auto_merge=True, merge_wait_minutes=30, base=["running", "running", "healthy"])

    result = await _run(env, script, goal_id="g-1")

    assert result.outcome == "merged"
    assert len(script.base_asked) == 3 and script.base_asked[0].base == "main"
    assert len(script.merge_requests) == 1, "it merged once, after the base was healthy"


async def test_a_merge_waits_through_a_rerun_of_the_bases_checks_and_nobody_is_asked(env):
    script = Script(
        verdicts=[CLEAN], auto_merge=True, merge_wait_minutes=30, base=["rerunning", "rerunning", "healthy"]
    )

    result = await _run(env, script, goal_id="g-1")

    assert result.outcome == "merged" and len(script.base_asked) == 3 and len(script.merge_requests) == 1


async def test_a_base_that_reruns_did_not_repair_ends_the_wait_at_once(env):
    """The task holds a place among those that run at once, and the task that fixes the base needs one."""
    script = Script(verdicts=[CLEAN], auto_merge=True, merge_wait_minutes=30, base=["rerunning", "failed"])

    result = await _run(env, script, goal_id="g-1")

    assert result.outcome == "clean" and not script.merge_requests, "nothing merges onto a broken base"
    assert len(script.base_asked) == 2, "it does not wait out the 30 minutes"
    assert f"{WAITS_FOR_BASE}: main's checks (deploy) failed" in result.outcome_reason
    assert "b0b0b0b0b0b0" not in result.outcome_reason, "no commit in what a person reads"


async def test_a_wait_for_checks_that_do_not_end_gives_the_tasks_place_up(env):
    script = Script(verdicts=[CLEAN], auto_merge=True, merge_wait_minutes=2, base=["rerunning"] * 5)

    result = await _run(env, script, goal_id="g-1")

    assert result.outcome == "clean" and not script.merge_requests
    assert WAITS_FOR_BASE in result.outcome_reason and "are being rerun after 2 minutes" in result.outcome_reason


async def test_a_fix_for_the_bases_own_failed_check_merges_without_waiting_for_the_base(env):
    script = Script(
        verdicts=[CLEAN, CLEAN],
        auto_merge=True,
        merge_checks=["failed", "passed"],
        merge_wait_minutes=30,
        base=["healthy", "failed"],
    )

    result = await _run(env, script, goal_id="g-1")

    assert result.outcome == "merged" and len(script.merge_requests) == 2
    assert len(script.base_asked) == 1, "the first merge looked; the fix that repairs the base did not"


async def test_a_policy_with_no_wait_merges_without_looking_at_the_base(env):
    script = Script(verdicts=[CLEAN], auto_merge=True, base=["failed"])

    result = await _run(env, script, goal_id="g-1")

    assert result.outcome == "merged" and not script.base_asked


async def test_a_conflict_goes_to_a_fix_run_that_resolves_the_merge_then_merges(env):
    script = Script(verdicts=[CLEAN, CLEAN], auto_merge=True, merges=["conflict", "merged"], fix_commits=["c1"])

    result = await _run(env, script, goal_id="g-1")

    assert result.outcome == "merged"
    assert _kinds(result) == ["standard", "review", "fix", "review"]
    fix_run = script.runs[2]
    assert fix_run.merge_base == "main", "the host merges the base into the fix run's clone"
    fix_prompt = next(p for p in script.prompts if p.kind == "fix")
    assert fix_prompt.conflict is True
    assert [m.head_sha for m in script.merge_requests] == ["c0", "c1"]


async def test_the_base_is_brought_in_before_a_review_which_reads_the_new_head(env):
    script = Script(verdicts=[CLEAN], bases=[("head_changed", "c9")])

    result = await _run(env, script)

    assert result.outcome == "clean"
    assert script.bases_asked[0].head_sha == "c0" and script.bases_asked[0].base == "main"
    assert script.waited_on == ["c9"] and [p.head_sha for p in script.posted] == ["c9"]


async def test_a_conflict_with_the_base_is_resolved_before_any_review_and_uses_no_fix_round(env):
    # The task behind PR #437 passed review four times and never merged: each review read a branch that
    # conflicted with its base, and each conflict fix was reviewed in full again.
    script = Script(verdicts=[CHANGES, CLEAN], bases=["conflict"], fix_commits=["c1", "c2"], max_rounds=1)

    result = await _run(env, script)

    assert result.outcome == "clean"
    assert _kinds(result) == ["standard", "fix", "review", "fix", "review"]
    assert script.prompts[0].kind == "fix" and script.prompts[0].conflict
    assert [p.head_sha for p in script.posted] == ["c1", "c2"], "no review of the head that conflicted"


async def test_a_clean_review_a_conflict_keeps_from_merging_gets_its_conflict_fix_with_no_fix_round_left(env):
    script = Script(
        verdicts=[CHANGES, CLEAN, CLEAN],
        auto_merge=True,
        merges=["conflict", "merged"],
        fix_commits=["c1", "c2"],
        max_rounds=1,
    )

    result = await _run(env, script, goal_id="g-1")

    assert result.outcome == "merged"
    assert _kinds(result) == ["standard", "review", "fix", "review", "fix", "review"]


async def test_a_conflict_its_fix_runs_do_not_resolve_ends_the_loop_and_says_the_review_passed(env):
    script = Script(
        verdicts=[CLEAN],
        auto_merge=True,
        merges=["conflict"],
        bases=["current", "conflict"],
        fix_commits=["c1"],
        max_rounds=1,
    )

    result = await _run(env, script, goal_id="g-1")

    assert result.outcome == "review_unresolved"
    assert "came back clean" in result.outcome_reason
    assert result.outcome_reason.endswith("conflicts with its base, and 1 conflict fix runs did not resolve it")


async def test_the_loop_out_of_rounds_on_findings_still_says_so(env):
    script = Script(verdicts=[CHANGES, CHANGES], fix_commits=["c1"], max_rounds=1)

    result = await _run(env, script)

    assert result.outcome_reason == "the review loop used its 1 fix rounds"


async def test_a_pull_request_github_refuses_to_merge_ends_ready_with_the_reason(env):
    script = Script(verdicts=[CLEAN], auto_merge=True, merges=["blocked"])

    result = await _run(env, script, goal_id="g-1")

    assert result.outcome == "clean"
    assert "would not merge" in result.outcome_reason


async def test_an_unreviewed_pull_request_never_merges(env):
    script = Script(reviewers=[], unresolved=["no reviewer"], auto_merge=True)

    result = await _run(env, script, goal_id="g-1")

    assert result.outcome == "unreviewed"
    assert script.merge_requests == [] and script.goals_asked == []


async def test_a_run_the_workers_restart_interrupts_is_taken_up_again_and_the_task_does_not_fail(env):
    script = Script(verdicts=[CLEAN], worker_restarts=2)

    result = await _run(env, script)

    assert result.outcome == "clean", "the restart is not the run's failure"
    first, again, third, review = script.runs
    assert first.run_id == again.run_id == third.run_id, "the same run, which the activity re-attaches to"
    assert review.prompt == "review" and _kinds(result) == ["standard", "review"], "one attempt, not three"


async def test_a_review_loop_the_workers_restart_stops_goes_on_where_it_was_and_merges(env):
    """A deploy restarts the worker under the loop's wait for checks: that is no failure of the review and no
    try of the task's, so the loop goes on once the worker is back (VL-15043)."""
    script = Script(verdicts=[CLEAN], loop_restarts=2, auto_merge=True)

    result = await _run(env, script, goal_id="g-1")

    assert result.outcome == "merged", result.outcome_reason
    assert "review loop stopped" not in result.outcome_reason
    assert len(script.waited_on) >= 3, "the wait for checks was asked again after each restart"
    assert _kinds(result).count("review") == 1, "one review round, not one for each restart"


async def test_an_activity_a_deploy_stopped_runs_again_and_spends_no_try_of_the_task(env):
    """A deploy restarts the worker on every merge. An activity it cut short runs again once the worker is back,
    and the task goes on as if nothing happened (docs/technical-design.md, "Deploys")."""
    script = Script(verdicts=[CLEAN], prepare_restarts=2, auto_merge=True)

    result = await _run(env, script, goal_id="g-1")

    assert result.outcome == "merged", result.outcome_reason
    assert script.prepared_times == 3, "prepared again after each stop"
    assert _kinds(result) == ["standard", "review"], "one attempt, as with no deploy"


async def test_an_activity_a_worker_keeps_stopping_under_fails_in_the_end(env):
    from temporalio.client import WorkflowFailureError

    script = Script(verdicts=[CLEAN], prepare_restarts=50)

    with pytest.raises(WorkflowFailureError) as failure:
        await _run(env, script)

    assert failure.value.cause.cause.type == "WorkerShutdown"
    assert script.prepared_times == 6, "the activity and five more tries of it"


async def test_a_worker_that_keeps_stopping_under_the_review_loop_ends_it_as_before(env):
    script = Script(verdicts=[CLEAN], loop_restarts=50)

    result = await _run(env, script)

    assert result.outcome == "review_unresolved" and "WorkerShutdown" in result.outcome_reason


async def test_a_worker_that_keeps_stopping_under_a_run_fails_it_in_the_end(env):
    from temporalio.client import WorkflowFailureError

    script = Script(verdicts=[CLEAN], worker_restarts=50)

    with pytest.raises(WorkflowFailureError) as failure:
        await _run(env, script)

    assert "WorkerShutdown" in str(failure.value.cause)
    assert len(script.runs) == 6, "the run and five more tries of it"


async def test_a_run_a_deploy_stops_more_than_its_tries_goes_on_from_its_last_heartbeat(env):
    """A deploy stops the worker under a run, and core reports the stop as a failure Temporal retries. Five stops,
    more than the run's three tries, spend none of them: each next attempt of the same activity goes on from the
    last heartbeat, so it reads no event twice and no guidance again, and the workflow never takes it up anew."""
    script = Script(verdicts=[CLEAN], run_stops=5)

    result = await _run(env, script)

    assert result.outcome == "clean", "the stops are not the run's failure"
    first = script.run_attempts[:6]
    assert [attempt for attempt, _ in first] == [1, 2, 3, 4, 5, 6], "one activity: Temporal's attempts, in order"
    assert first[0][1] == [], "the first attempt starts with nothing"
    for (attempt, seen), (before, _) in zip(first[1:], first):
        assert seen == [{"last_event_id": before * 10, "started": True}], f"attempt {attempt} has the last heartbeat"
    assert len({run.run_id for run in script.runs[:6]}) == 1
    assert _kinds(result) == ["standard", "review"], "one attempt of the task, as with no deploy"


async def test_the_base_checks_a_deploy_stops_run_again_and_the_review_reads_them(env):
    """A deploy that stops the base's checks partway spends none of their one try: they run again once the worker
    is back, and the review reads what they found."""
    known = FailedBaseCheck("uv run ruff check .", "E501 line too long")
    later = FailedBaseCheck("uv run pytest -q", "found later")
    script = Script(verdicts=[CLEAN], base_checks=[known, later], base_missing=True, base_stops=2)

    result = await _run(env, script)

    assert result.outcome == "clean"
    assert len(script.base_ran) == 3, "run again after each stop"
    assert script.prompts[0].base_failing == ["uv run ruff check .", "uv run pytest -q"]


async def test_a_later_rounds_new_findings_on_code_it_passed_are_follow_ups_and_the_pull_request_merges(env):
    # #289: rounds kept finding something new in code they had already read, and the loop never ended.
    two = {**CHANGES, "findings": [*CHANGES["findings"], {"path": "lib.py", "line": 40, "body": "Also this."}]}
    script = Script(verdicts=[CHANGES, two], fix_commits=["c1"], auto_merge=True, follow_ups=[[0, 1]])

    result = await _run(env, script, goal_id="g-1")

    assert result.outcome == "merged"
    assert _kinds(result) == ["standard", "review", "fix", "review"], "no fix run for follow-ups"
    asked = script.follow_ups_asked[0]
    assert (asked.since, asked.head_sha) == ("c0", "c1") and asked.previous == _ided(CHANGES["findings"], 1)
    assert [p.follow_ups for p in script.posted] == [[], [0, 1]]


async def test_a_later_round_with_one_finding_that_holds_the_merge_sends_only_that_one_to_the_fix(env):
    two = {**CHANGES, "findings": [{"path": "lib.py", "line": 40, "body": "Old code."}, *CHANGES["findings"]]}
    script = Script(verdicts=[CHANGES, two, CLEAN], fix_commits=["c1", "c2"], follow_ups=[[0]])

    await _run(env, script, goal_id="g-1")

    second_fix = [p for p in script.prompts if p.kind == "fix"][1]
    assert [f["body"] for f in second_fix.findings] == ["Off by one."]


async def test_the_first_round_is_never_asked_for_follow_ups(env):
    script = Script(verdicts=[CHANGES, CLEAN], fix_commits=["c1"])

    await _run(env, script, goal_id="g-1")

    assert len(script.follow_ups_asked) == 0, "the second round was clean, and the first has nothing before it"


BUG = {"path": "app.py", "line": 3, "body": "Off by one.", "blocking": True}
LATER = {"path": "app.py", "line": 9, "body": "One more case the rule misses.", "blocking": False}


async def test_a_review_whose_findings_are_all_marked_follow_ups_merges_with_no_fix_run(env):
    # Better beats perfect: the task behind PR #437 was held twelve rounds for one more case its rule missed.
    only_later = {"verdict": "clean", "summary": "It does the task.", "findings": [LATER]}
    script = Script(verdicts=[only_later], auto_merge=True)

    result = await _run(env, script, goal_id="g-1")

    assert result.outcome == "merged"
    assert _kinds(result) == ["standard", "review"], "no fix run for a follow-up"
    assert [p.follow_ups for p in script.posted] == [[0]]
    assert "The review passed with follow-ups only." in result.outcome_reason


async def test_a_fix_run_gets_the_blocking_findings_and_not_the_ones_marked_follow_ups(env):
    mixed = {"verdict": "changes", "summary": "One bug.", "findings": [BUG, LATER]}
    script = Script(verdicts=[mixed, CLEAN], fix_commits=["c1"])

    result = await _run(env, script)

    assert result.outcome == "clean"
    fix_prompt = next(p for p in script.prompts if p.kind == "fix")
    assert fix_prompt.findings == [{**BUG, "id": "1.1"}], "the follow-up is gone, and the bug keeps its own id"
    assert script.posted[0].follow_ups == [1]


async def test_a_finding_with_no_mark_blocks_as_it_always_has(env):
    script = Script(verdicts=[CHANGES, CLEAN], fix_commits=["c1"])

    await _run(env, script)

    assert script.posted[0].follow_ups == [] and [p.kind for p in script.prompts].count("fix") == 1


ALREADY = {"verdict": "clean", "summary": "app.py already has the fix, from pull request #5.", "findings": []}


async def test_a_run_that_changes_nothing_is_closed_as_already_done_when_another_model_finds_the_work_on_the_base(env):
    script = Script(run_changes_nothing=True, verdicts=[ALREADY])

    result = await _run(env, script)

    assert result.outcome == "already_done"
    assert result.outcome_reason == (
        "the work is already on the base branch: app.py already has the fix, from pull request #5."
    )
    assert _kinds(result) == ["standard", "review"] and result.published is None
    # The check is told what the run said, and reads the base branch itself, not the run's empty branch.
    [asked] = script.prompts
    assert (asked.kind, asked.answer) == ("already_done", "done")
    assert script.runs[1].branch == "" and script.policy_asked_for == ["claude:sonnet"], "another model checks"
    assert [a.pr_review for a in result.attempts] == [True, False], "the check is no review of a pull request"


STEP = "Needs a person: grant the GitHub App the code scanning alerts permission. Where: github_app"
# As the review tool takes it: a changes verdict has a blocking finding (images/harness-pi owned-tools.ts).
PERSON = {
    "verdict": "changes",
    "summary": "Only a person can grant it.",
    "findings": [{"path": None, "line": None, "body": STEP, "blocking": True}],
}


def test_the_coding_run_and_its_check_are_told_how_to_say_only_a_person_can_do_the_work():
    from meta_harness.run_service import activities
    from meta_harness.run_service.prompt_activities import loop_template
    from meta_harness.run_service.shared import NEEDS_PERSON_REASON

    for name in (activities.REPO_TEMPLATE, loop_template("already_done")):
        text = prompts.source(name)
        assert f'starts "{NEEDS_PERSON_REASON}"' in text, name


async def test_a_run_that_changes_nothing_closes_with_the_step_when_only_a_person_can_do_the_work(env):
    script = Script(run_changes_nothing=True, verdicts=[PERSON])

    result = await _run(env, script)

    assert result.outcome == "needs_person" and result.published is None
    assert result.outcome_reason == STEP, "the planner holds the issue for a person with this step"
    assert _kinds(result) == ["standard", "review"], "no stronger model and no second try"


async def test_a_clean_check_that_names_a_persons_step_is_never_taken_as_already_done(env):
    script = Script(run_changes_nothing=True, verdicts=[{"verdict": "clean", "summary": STEP, "findings": []}])

    result = await _run(env, script)

    assert (result.outcome, result.outcome_reason) == ("needs_person", STEP), "the issue is never closed as done"


async def test_a_check_that_finds_code_work_beside_a_persons_step_fails_the_task_so_the_code_is_not_dropped(env):
    code = {"path": "api.py", "line": 3, "body": "Add the route that reads the alerts.", "blocking": True}
    mixed = {**PERSON, "findings": [*PERSON["findings"], code]}
    script = Script(run_changes_nothing=True, verdicts=[mixed])

    with pytest.raises(WorkflowFailureError) as failed:
        await _run(env, script)

    assert "the base branch does not have the work yet" in str(failed.value.cause)


async def test_a_run_that_ends_blocked_and_changed_nothing_fails_at_once_with_what_it_needed(env):
    wall = {"what": "the sandbox refused api.example.com with a 403", "needs": "egress to api.example.com"}
    script = Script(run_changes_nothing=True, run_blocked=wall, verdicts=[ALREADY])

    with pytest.raises(WorkflowFailureError) as failed:
        await _run(env, script)

    said = str(failed.value.cause)
    assert "ended blocked" in said and wall["what"] in said and wall["needs"] in said
    assert "changed nothing" not in said
    # One run: no check of the base branch, no stronger model, no second try.
    assert len(script.runs) == 1 and script.prompts == [] and script.policy_asked_for == []


async def test_a_run_that_changes_nothing_still_fails_when_the_base_does_not_have_the_work(env):
    script = Script(run_changes_nothing=True, verdicts=[CHANGES])

    with pytest.raises(WorkflowFailureError) as failed:
        await _run(env, script)

    said = str(failed.value.cause)
    assert "pi changed nothing in owner/repo" in said, "so it is handled as every such failure is"
    assert "the base branch does not have the work yet: Off by one." in said


async def test_a_run_that_changes_nothing_fails_as_before_with_no_other_model_to_ask_or_no_review(env):
    alone = Script(run_changes_nothing=True, reviewers=[])
    with pytest.raises(WorkflowFailureError) as failed:
        await _run(env, alone)
    assert str(failed.value.cause).endswith("pi changed nothing in owner/repo") and len(alone.runs) == 1

    unreviewed = Script(run_changes_nothing=True, verdicts=[ALREADY])
    with pytest.raises(WorkflowFailureError):
        await _run(env, unreviewed, review=False)
    assert len(unreviewed.runs) == 1, "a task that asked for no review gets no check either"


async def test_a_wait_for_checks_hands_over_as_soon_as_its_worker_stops(monkeypatch):
    """A deploy's drain would hold the worker for the whole wait: the wait ends at once and its next attempt, on the
    new worker, takes it up where it was (its heartbeat)."""
    import asyncio

    from temporalio.exceptions import ApplicationError as Failed
    from temporalio.testing import ActivityEnvironment

    from meta_harness.run_service import activities

    monkeypatch.setattr(activities, "CHECKS_POLL_SECONDS", 3600)
    env = ActivityEnvironment()
    pausing = asyncio.ensure_future(env.run(activities._poll_pause))
    await asyncio.sleep(0.05)
    env.worker_shutdown()

    with pytest.raises(Failed) as stopped:
        await asyncio.wait_for(pausing, 5)
    assert stopped.value.type == "WorkerShutdown" and not stopped.value.non_retryable
