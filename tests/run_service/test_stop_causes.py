"""A stop whose real cause differs from record to record records that cause as its `cause` fact
(supervisor/failures.py RECORDS_CAUSE): the review loop and the merge-checks loop, for each way a run can end without
finishing. The RunTask workflow runs against the review loop's scripted activities, with stand-ins for the task
service, the goal's budget and the hold. No model, gateway, GitHub or planner is called."""

import asyncio

import pytest
from temporalio import activity
from temporalio.activity import _Definition
from temporalio.client import WorkflowFailureError
from temporalio.exceptions import ApplicationError

from meta_harness.run_service.shared import HarnessRequest, HarnessResult, TaskStatusRequest
from meta_harness.supervisor import failures, too_large

from .test_budget_hold import World, _answer, _start
from .test_review_loop import CHANGES, CLEAN, REVIEWER_A, Script, env  # noqa: F401 - env is a fixture


def _name(fn) -> str:
    """An activity's name."""
    found = _Definition.from_callable(fn)
    assert found is not None and found.name is not None
    return found.name


class Ends(World):
    """The budget hold's world, where a run of a kind can end as scripted: "error:<type>" raises that error, and
    "end:<reason>" ends the run unfinished for that reason. None, or nothing left: the script's own run. And each
    status the task was given."""

    def __init__(self, script: Script, ends: dict[str, list[str | None]], limit: str = "10.00", goal_id: str = ""):
        super().__init__(script, limit=limit, goal_id=goal_id)
        self.ends = ends
        self.statuses: list[TaskStatusRequest] = []

    def activities(self) -> list:
        base = super().activities()
        scripted = next(a for a in base if _name(a) == "run_harness")

        @activity.defn(name="run_harness")
        async def run_harness(request: HarnessRequest) -> HarnessResult:
            planned = self.ends.get(request.prompt) or []
            step = planned.pop(0) if planned else None
            if step is None:
                return await scripted(request)
            self.script.runs.append(request)
            how, _, what = step.partition(":")
            if how == "error":
                raise ApplicationError(f"{what}: a stand-in error", type=what, non_retryable=True)
            return HarnessResult(
                attempt=1,
                run_id=request.run_id,
                status="EXPIRED" if what == "max_minutes" else "ERROR",
                end_reason=what,
                reattached=False,
                turns=3,
                failed_calls=0,
                tokens_in=10,
                tokens_out=5,
                usd=1.0,
                files_changed=[],
                answer=None,
                spend_limit_usd=request.spend_limit_usd,
                grant_spent_usd=self.script.run_cost,
                error="a stand-in end",
            )

        @activity.defn(name="set_task_status")
        async def set_task_status(request: TaskStatusRequest) -> str:
            self.statuses.append(request)
            return request.status

        mine = [run_harness, set_task_status]
        names = {_name(a) for a in mine}
        return [*(a for a in base if _name(a) not in names), *mine]

    def ended(self) -> TaskStatusRequest:
        """The status the task ended with."""
        return self.statuses[-1]


async def _run(env, world: Ends, name: str, end_hold: bool = False):  # noqa: F811 - env is the fixture's name
    """Runs the task to its end. end_hold: an operator ends the budget hold it comes to, so its next run gets no
    grant."""
    worker, handle = await _start(env, world, name)
    try:
        if end_hold:
            await _answer(handle, world, "end")
        try:
            await asyncio.wait_for(handle.result(), timeout=60)
        except WorkflowFailureError:
            pass
    finally:
        await worker.__aexit__(None, None, None)
    return world.ended()


# Each way a run can end without finishing: its end reason, the type of the error it raised (a run that never ended),
# and no grant at all. The cause it records, and how each is scripted.
UNFINISHED = [("max_turns", "end:max_turns"), ("cut_off", "end:cut_off"), ("Boom", "error:Boom")]


@pytest.mark.parametrize(("cause", "step"), UNFINISHED)
async def test_a_fix_run_that_did_not_finish_records_why_it_stopped(env, cause: str, step: str):  # noqa: F811
    world = Ends(Script(verdicts=[CHANGES]), {"fix": [step]})

    ended = await _run(env, world, f"fix-{cause}")

    assert (ended.status, ended.reason_kind) == ("review_unresolved", "fix_unfinished")
    assert ended.reason_facts["cause"] == cause


async def test_a_fix_run_with_no_grant_records_the_spend_limit(env):  # noqa: F811
    # The task's run and a review cost $2.00 of $1.50: the fix holds for budget, and an operator ends the hold.
    world = Ends(Script(verdicts=[CHANGES]), {}, limit="1.50")

    ended = await _run(env, world, "fix-grant", end_hold=True)

    assert (ended.reason_kind, ended.reason_facts["cause"]) == ("fix_unfinished", failures.NO_GRANT)


@pytest.mark.parametrize(("cause", "step"), [("model_error", "end:model_error"), ("Boom", "error:Boom")])
async def test_a_review_with_no_verdict_records_why_its_last_run_stopped(env, cause: str, step: str):  # noqa: F811
    world = Ends(Script(), {"review": [step, step]})

    ended = await _run(env, world, f"review-{cause}")

    assert (ended.status, ended.reason_kind) == ("review_unresolved", "review_no_verdict")
    assert ended.reason_facts["cause"] == cause


# Each way a reviewer's run can end that speaks of the task's own work (failures.reviewer_cause): it ran out of room,
# filled its disk, or its reply was cut off. A reviewer's run is not that work, so its stop records the reviewer's own
# cause, which Muxxy retries: no issue is split or edited for it.
OF_THE_WORK = ["end:max_turns", "end:max_minutes", "end:cut_off", "error:DiskLimit"]


def _reviewers(ended: TaskStatusRequest, step: str) -> bool:
    """Whether the record names the reviewer's own cause for how its run ended, and reads as a review Muxxy retries."""
    found = failures.of(_task(ended))
    own = failures.reviewer_cause(step.partition(":")[2])
    retried = (found.kind, found.lift, found.out_of_run) == (failures.TRANSIENT, failures.RUN, False)
    return ended.reason_facts.get("cause") == own == found.cause and own in failures.REVIEWER_STOPS and retried


@pytest.mark.parametrize("step", OF_THE_WORK)
async def test_a_review_whose_run_ended_on_the_tasks_own_work_records_the_reviewers_cause(env, step: str):  # noqa: F811
    world = Ends(Script(), {"review": [step, step]})

    ended = await _run(env, world, f"review-work-{step}")

    assert (ended.status, ended.reason_kind) == ("review_unresolved", "review_no_verdict")
    assert _reviewers(ended, step)


async def test_a_review_run_that_finished_with_no_verdict_records_its_own_end_not_an_earlier_error(env):  # noqa: F811
    world = Ends(Script(verdicts=[None]), {"review": ["error:Boom"]})

    ended = await _run(env, world, "review-after-error")

    assert ended.reason_kind == "review_no_verdict"
    assert ended.reason_facts["cause"] == "reviewer_no_verdict", "the last reviewer's run finished: the first's is old"


async def test_a_run_with_no_grant_after_an_earlier_error_records_the_spend_limit(env):  # noqa: F811
    """Round 1: the first reviewer's run raises, the second asks for changes, and a fix follows. Round 2: the first
    reviewer's run finishes with no verdict, and the second holds for budget until an operator ends the hold. $4.00
    of $4.50 is spent by then, and a review needs about $1.00."""
    world = Ends(Script(verdicts=[CHANGES, None], fix_commits=["c1"]), {"review": ["error:Boom"]}, limit="4.50")

    ended = await _run(env, world, "grant-after-error", end_hold=True)

    assert ended.reason_kind == "review_no_verdict" and ended.reason_facts["round"] == 2
    assert ended.reason_facts["cause"] == failures.NO_GRANT, "not the error of a run before it"


@pytest.mark.parametrize(("cause", "step"), UNFINISHED)
async def test_a_fix_after_the_merge_that_did_not_finish_records_why_it_stopped(env, cause: str, step: str):  # noqa: F811
    world = Ends(Script(verdicts=[CLEAN], auto_merge=True, merge_checks=["failed"]), {"fix": [step]}, goal_id="g-1")

    ended = await _run(env, world, f"merge-fix-{cause}")

    assert (ended.status, ended.reason_kind) == ("failed", "merge_checks_fix_unfinished")
    assert ended.reason_facts["cause"] == cause


async def test_a_fix_after_the_merge_with_no_grant_records_the_spend_limit(env):  # noqa: F811
    script = Script(verdicts=[CLEAN], auto_merge=True, merge_checks=["failed"])
    world = Ends(script, {}, limit="1.50", goal_id="g-1")

    ended = await _run(env, world, "merge-fix-grant", end_hold=True)

    assert (ended.reason_kind, ended.reason_facts["cause"]) == ("merge_checks_fix_unfinished", failures.NO_GRANT)


async def test_a_fix_after_the_merge_that_did_not_merge_records_the_cause_its_own_loop_ended_on(env):  # noqa: F811
    """The fix's pull request gets no verdict: its reviewers' runs end on the model provider's error."""
    script = Script(verdicts=[CLEAN], auto_merge=True, merge_checks=["failed"], reviewers=[REVIEWER_A])
    world = Ends(script, {"review": [None, "end:model_error"]}, goal_id="g-1")

    ended = await _run(env, world, "merge-fix-unresolved")

    assert (ended.status, ended.reason_kind) == ("review_unresolved", "merge_fix_unresolved")
    assert ended.reason_facts["cause"] == "model_error"
    assert failures.of(_task(ended)).cause == "model_error"


async def test_a_fix_after_the_merge_whose_review_ran_out_of_room_records_the_reviewers_cause(env):  # noqa: F811
    """The fix's pull request gets no verdict: its reviewer's run stops at its turn limit, the reviewer's own."""
    script = Script(verdicts=[CLEAN], auto_merge=True, merge_checks=["failed"], reviewers=[REVIEWER_A])
    world = Ends(script, {"review": [None, "end:max_turns"]}, goal_id="g-1")

    ended = await _run(env, world, "merge-fix-review-limit")

    assert (ended.status, ended.reason_kind) == ("review_unresolved", "merge_fix_unresolved")
    assert _reviewers(ended, "end:max_turns")


def _task(ended: TaskStatusRequest) -> dict:
    return {
        "status": ended.status,
        "status_reason": ended.reason,
        "reason_kind": ended.reason_kind,
        "reason_facts": ended.reason_facts,
    }


# A security review that gives no verdict: its reviewers' runs end on the model provider's error, or finish with none.
SECURITY_ENDS = [("model_error", ["end:model_error", "end:model_error"]), ("reviewer_no_verdict", [])]


@pytest.mark.parametrize(("cause", "steps"), SECURITY_ENDS)
async def test_a_merges_security_review_with_no_verdict_records_why_its_last_run_stopped(env, cause, steps):  # noqa: F811
    script = Script(verdicts=[CLEAN], auto_merge=True, security=[[None]])
    world = Ends(script, {"security": list(steps)}, goal_id="g-1")

    ended = await _run(env, world, f"security-merge-{cause}")

    assert (ended.status, ended.reason_kind) == ("review_unresolved", "security_no_verdict")
    assert ended.reason_facts["cause"] == cause


@pytest.mark.parametrize(("cause", "steps"), SECURITY_ENDS)
async def test_a_workflow_changes_security_review_with_no_verdict_records_why(env, cause, steps):  # noqa: F811
    script = Script(auto_merge=True, approvals=["d1"], security=[[None]])
    world = Ends(script, {"security": list(steps)}, goal_id="g-1")

    ended = await _run(env, world, f"security-push-{cause}")

    assert (ended.status, ended.reason_kind) == ("failed", "workflow_change_no_verdict")
    assert ended.reason_facts["cause"] == cause


@pytest.mark.parametrize("step", OF_THE_WORK)
async def test_a_merges_security_review_that_ran_out_of_room_records_the_reviewers_cause(env, step):  # noqa: F811
    script = Script(verdicts=[CLEAN], auto_merge=True, security=[[None]])
    world = Ends(script, {"security": [step, step]}, goal_id="g-1")

    ended = await _run(env, world, f"security-merge-work-{step}")

    assert (ended.status, ended.reason_kind) == ("review_unresolved", "security_no_verdict")
    assert _reviewers(ended, step)
    # The task's row keeps the pull request an earlier status named: no split, whatever the task's size.
    pr_url = next(s.pr_url for s in reversed(world.statuses) if s.pr_url)
    assert not too_large.larger_than_a_run({**_task(ended), "pr_url": pr_url, "complexity": "high"}, [])


@pytest.mark.parametrize("step", OF_THE_WORK)
async def test_a_workflow_change_review_that_ran_out_of_room_records_the_reviewers_cause(env, step):  # noqa: F811
    script = Script(auto_merge=True, approvals=["d1"], security=[[None]])
    world = Ends(script, {"security": [step, step]}, goal_id="g-1")

    ended = await _run(env, world, f"security-push-work-{step}")

    assert (ended.status, ended.reason_kind) == ("failed", "workflow_change_no_verdict")
    assert _reviewers(ended, step)
    # A failed task with no pull request, whose reason names the reviewer's turn limit: still no split, since the
    # limit was the reviewer's and a new review can pass.
    assert not too_large.larger_than_a_run({**_task(ended), "complexity": "high"}, [])


async def test_a_security_review_the_task_cannot_pay_for_records_the_spend_limit(env):  # noqa: F811
    """The task's run and the review cost $2.00 of $2.00: the security review holds for budget, nobody raises it
    within the hold, and no reviewer runs."""
    script = Script(verdicts=[CLEAN], auto_merge=True, security=[[None]])
    world = Ends(script, {}, limit="2.00", goal_id="g-1")

    ended = await _run(env, world, "security-grant")

    assert ended.reason_kind == "security_no_verdict" and ended.reason_facts["cause"] == failures.NO_GRANT
    assert "no one raised the budget" in world.holds[-1].reason
    assert not [r for r in script.runs if r.prompt == "security"]


async def test_a_conflict_that_kept_a_clean_review_from_merging_records_that_cause(env):  # noqa: F811
    script = Script(
        verdicts=[CLEAN],
        auto_merge=True,
        merges=["conflict"],
        bases=["current", "conflict"],
        fix_commits=["c1"],
        max_rounds=1,
    )
    world = Ends(script, {}, goal_id="g-1")

    ended = await _run(env, world, "clean-conflict")

    assert (ended.reason_kind, ended.reason_facts["cause"]) == ("conflict_unresolved", "clean_conflict_no_round")
    assert failures.of(_task(ended)).clean_blocked
