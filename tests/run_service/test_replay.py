"""Running workflows survive a deploy: recorded RunTask histories replay against the current workflow code.

A deploy restarts the worker, and Temporal replays every running workflow's
history against the new code. A change to which activities, timers or
signals RunTask runs, or their order, no longer matches a history recorded
before it, and Temporal retries that workflow task without end. So a change
like that goes behind `workflow.patched` (AGENTS.md), and this test replays
the histories under tests/run_service/histories against the code as it is.

The histories are recorded from the review loop's scripted runs, on the
time-skipping test server. To add one after a workflow change that is meant
to be recorded (behind its patch), run:

    MH_RECORD_HISTORIES=1 uv run pytest -q tests/run_service/test_replay.py

which records each scenario below that has no file yet. Recorded files are
never rewritten: they are the workflows a deploy would find running.
"""

import asyncio
import base64
import json
import logging
import re
import os
import uuid
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from temporalio import activity
from temporalio.activity import _Definition
from temporalio.client import WorkflowHistory
from temporalio.worker import Replayer, Worker

from meta_harness.events import store
from meta_harness.run_service import task_activities, workflows
from meta_harness.run_service.activities import NOT_TAKEN
from meta_harness.run_service.base_checks import FailedBaseCheck
from meta_harness.run_service.budget_activities import BudgetHold, GoalBudget
from meta_harness.run_service.prompt_activities import RunPromptRecord
from meta_harness.run_service.shared import (
    AttemptRecord,
    ChecksResult,
    DeliverRequest,
    HarnessRequest,
    MergeResult,
    OperatorMessage,
    PublishedRecord,
    RouteRecord,
    RunTaskInput,
    TaskSpec,
    TaskStatusRequest,
)
from meta_harness.run_service.workflows import RunTask

from .test_review_loop import CHANGES, CLEAN, LIMIT_LOW, QUEUE, REPO, Script, env  # noqa: F401 - env is a fixture
from .waits import beating

HISTORIES = Path(__file__).with_name("histories")

# What each recorded history ran: the review loop's verdicts and fix commits, and whether its goal merges.
# Every one is a Task API task, as every deployed RunTask is: it loads the task, moves its status, and records.
SCENARIOS = {
    "clean-review-merged": {"verdicts": [CLEAN], "goal_id": "g-1", "auto_merge": True},
    "changes-fix-clean-waiting": {"verdicts": [CHANGES, CLEAN], "fix_commits": ["c1"], "goal_id": "g-1"},
    "no-verdict-unresolved": {"verdicts": []},
    # Recorded after the operator-messages patch, so the patched path replays too.
    "patched-operator-messages-merged": {"verdicts": [CLEAN], "goal_id": "g-1", "auto_merge": True},
    # Recorded after the merge-checks patch: a failed check on the merge commit, fixed by a new pull request.
    "patched-merge-checks-fixed": {
        "verdicts": [CLEAN, CLEAN],
        "goal_id": "g-1",
        "auto_merge": True,
        "merge_checks": ["failed", "passed"],
    },
    # After the run-prompt patch: each run's prompt recorded before it starts, the fix run's after the merge too.
    # Built from patched-merge-checks-fixed, the same scenario, with the patch marker and the record_prompt
    # activities the new code schedules put in place; it replays only against code with the patch.
    "patched-run-prompt-merge-checks-fixed": {
        "verdicts": [CLEAN, CLEAN],
        "goal_id": "g-1",
        "auto_merge": True,
        "merge_checks": ["failed", "passed"],
    },
    # After the same-diff-no-review patch: the base came in without changing the diff, so the new head's checks
    # ran and it merged on the clean review it had.
    "patched-same-diff-merged": {
        "verdicts": [CLEAN],
        "goal_id": "g-1",
        "auto_merge": True,
        "merges": [("head_changed", "c9", "same"), "merged"],
    },
    # After the merge-checks-judged patch: the task says it waits on the merge commit's checks, and a check
    # that failed with no output starts no fix run.
    "patched-merge-checks-judged-silent": {
        "verdicts": [CLEAN],
        "goal_id": "g-1",
        "auto_merge": True,
        "merge_checks": ["silent"],
    },
    # After the workflow-approval patch: the push waits for a person to approve its change to a workflow file.
    "patched-workflow-approval": {
        "verdicts": [CLEAN],
        "goal_id": "g-1",
        "auto_merge": True,
        "approvals": ["d1"],
        "approve": True,
    },
    # After the no-review-hold patch: the policy's review wait is skipped where nobody is asked, and not where
    # a person is.
    "patched-no-review-hold": {
        "verdicts": [CHANGES, CLEAN],
        "fix_commits": ["c1"],
        "goal_id": "g-1",
        "auto_merge": True,
        "hold_minutes": 30,
        "nobody": True,
    },
    # After the loop-steps patch: the task says it waits for checks, reviews and fixes as each starts.
    "patched-loop-steps-fixed": {
        "verdicts": [CHANGES, CLEAN],
        "fix_commits": ["c1"],
        "goal_id": "g-1",
        "auto_merge": True,
    },
    "patched-review-hold-asks": {
        "verdicts": [CHANGES, CLEAN],
        "fix_commits": ["c1"],
        "goal_id": "g-1",
        "hold_minutes": 30,
    },
    # After the security-review patch: another model fails a workflow change, a fix run goes on from it, the
    # review passes the new one, and it is pushed and merged.
    "patched-security-review": {
        "verdicts": [CLEAN],
        "goal_id": "g-1",
        "auto_merge": True,
        "approvals": ["d1", "d2"],
        "security": [
            [{"verdict": "changes", "summary": "It leaks.", "findings": [{"path": "ci.yml", "body": "A secret."}]}],
            [CLEAN],
        ],
    },
    # And before the merge of a pull request: failed, fixed, and passed at the new commit.
    "patched-security-review-merge": {
        "verdicts": [CLEAN, CLEAN],
        "goal_id": "g-1",
        "auto_merge": True,
        "fix_commits": ["c1"],
        "security": [
            [{"verdict": "changes", "summary": "It leaks.", "findings": [{"path": "deploy/a", "body": "A secret."}]}],
            [CLEAN],
        ],
    },
    # A refused change gets one fix run, counted on the task: a workflow change refused again waits for a
    # person's approval, and a pull request refused again is left for a person to merge.
    "security-one-fix": {
        "verdicts": [CLEAN],
        "goal_id": "g-1",
        "auto_merge": True,
        "approvals": ["d1", "d2"],
        "approve": True,
        "security_fixes": 1,
        "security": [
            [{"verdict": "changes", "summary": "It leaks.", "findings": [{"path": "ci.yml", "body": "A secret."}]}],
            [{"verdict": "changes", "summary": "It leaks.", "findings": [{"path": "ci.yml", "body": "A secret."}]}],
        ],
    },
    "security-one-fix-merge": {
        "verdicts": [CLEAN, CLEAN],
        "goal_id": "g-1",
        "auto_merge": True,
        "fix_commits": ["c1"],
        "security_fixes": 1,
        "security": [
            [{"verdict": "changes", "summary": "It leaks.", "findings": [{"path": "deploy/a", "body": "A secret."}]}],
            [{"verdict": "changes", "summary": "It leaks.", "findings": [{"path": "deploy/a", "body": "A secret."}]}],
        ],
    },
    # After the base-repair patch: the merge waits through a rerun of the base's failed checks, then merges.
    "patched-base-repair": {
        "verdicts": [CLEAN],
        "goal_id": "g-1",
        "auto_merge": True,
        "merge_wait_minutes": 30,
        "base": ["rerunning", "healthy"],
    },
    # After the budget-hold patch: each run of a goal's task first reads the goal's budget.
    "patched-budget-hold-merged": {"verdicts": [CLEAN], "goal_id": "g-1", "auto_merge": True},
    # After the plan-task patch: a goal's planning task ends closed after its run, with no publish and no review.
    "patched-plan-task": {"goal_id": "g-1", "task_type": "plan"},
    # After the review-hold patch: a review that asks for changes waits for an operator, then its fix run starts.
    "patched-review-hold": {"verdicts": [CHANGES, CLEAN], "fix_commits": ["c1"], "goal_id": "g-1", "hold_minutes": 5},
    # After the smoke-task patch: a deploy's smoke task ends closed after its run, as a planning task does.
    "patched-smoke-task": {"task_type": "smoke"},
    # After the operator-review patch: an operator took the review over, and their verdict decided the round.
    "patched-operator-review": {
        "verdicts": [CHANGES, CLEAN],
        "fix_commits": ["c1"],
        "goal_id": "g-1",
        "claim": "dave",
        "operator_verdict": '{"keep": [1], "findings": [{"path": "app.py", "line": 3, "body": "Also this."}]}',
    },
    # After the worker-restart patch: the worker stops under the first run, and the same run is taken up again.
    "patched-worker-restart": {"verdicts": [CLEAN], "goal_id": "g-1", "auto_merge": True, "worker_restarts": 1},
    # After the review-loop-worker-restart patch: the worker stops under the loop's wait for checks, and the loop
    # goes on where it was.
    "patched-review-loop-worker-restart": {
        "verdicts": [CLEAN],
        "goal_id": "g-1",
        "auto_merge": True,
        "loop_restarts": 1,
    },
    # After the worker-stop-spends-no-try patch: the worker stops under prepare, which runs again once it is back.
    "patched-worker-stop-spends-no-try": {
        "verdicts": [CLEAN],
        "goal_id": "g-1",
        "auto_merge": True,
        "prepare_restarts": 1,
    },
    # After the review-follow-ups patch: a second round's new finding on code the first passed is a follow-up,
    # and the pull request merges with no second fix run.
    "patched-review-follow-ups": {
        "verdicts": [CHANGES, CHANGES],
        "fix_commits": ["c1"],
        "goal_id": "g-1",
        "auto_merge": True,
        "follow_ups": [[0]],
    },
    # After the base-before-review patch: the base conflicts before the first review, a fix run resolves it,
    # and the review reads the resolved head.
    "patched-base-before-review": {
        "verdicts": [CLEAN],
        "fix_commits": ["c1"],
        "goal_id": "g-1",
        "auto_merge": True,
        "bases": ["conflict"],
    },
    # After the conflict-status patch: the task says it is resolving a conflict while that fix run runs, and
    # says when it is resolved.
    "patched-conflict-status": {
        "verdicts": [CLEAN],
        "fix_commits": ["c1"],
        "goal_id": "g-1",
        "auto_merge": True,
        "bases": ["conflict"],
    },
    # After the review-dismiss-by-id patch: a held round's second finding is a follow-up, and an operator
    # dismisses finding 3 as the page numbers it, which the hold matches by the finding's id.
    "patched-review-dismiss-by-id": {
        "verdicts": [
            {
                "verdict": "changes",
                "summary": "Three things.",
                "findings": [
                    {"path": "pyproject.toml", "line": 3, "body": "Revert the version bump."},
                    {"path": "README.md", "line": 1, "body": "A later tidy-up.", "blocking": False},
                    {"path": "app.py", "line": 9, "body": "Off by one."},
                ],
            },
            CLEAN,
        ],
        "fix_commits": ["c1"],
        "goal_id": "g-1",
        "hold_minutes": 5,
        "words": ["dismiss:1:3:The test covers it.", "proceed:1"],
    },
    # After the review-merge-bar patch: the reviewer marked its one finding as a follow-up, so it merges with
    # no fix run.
    "patched-review-merge-bar": {
        "verdicts": [
            {
                "verdict": "clean",
                "summary": "It does the task.",
                "findings": [{"path": "app.py", "line": 9, "body": "One more case.", "blocking": False}],
            }
        ],
        "goal_id": "g-1",
        "auto_merge": True,
    },
    # After the nothing-changed-check patch: the run changed nothing, another model found the work on the base
    # branch, and the task closed as already done.
    "patched-nothing-changed-already-done": {
        "run_changes_nothing": True,
        "verdicts": [{"verdict": "clean", "summary": "app.py already has the fix.", "findings": []}],
        "goal_id": "g-1",
    },
    # After the needs-a-person patch: the run changed nothing, and the check found that only a person can do the
    # work, so the task closed with the step.
    "patched-nothing-changed-needs-a-person": {
        "run_changes_nothing": True,
        "verdicts": [
            {
                "verdict": "changes",
                "summary": "Only a person can grant it.",
                "findings": [
                    {
                        "path": None,
                        "line": None,
                        "body": "Needs a person: grant the App a permission.",
                        "blocking": True,
                    }
                ],
            }
        ],
        "goal_id": "g-1",
    },
    # After the sandbox-blocked patch: the run ends `blocked` and changed nothing, so the task records its cause
    # and fails with no already-done check, no stronger model and no split.
    "patched-sandbox-blocked": {
        "run_blocked": {"what": "the sandbox refused api.example.com with a 403", "needs": "egress to api.example.com"},
        "run_changes_nothing": True,
        "goal_id": "g-1",
    },
    # After the base-checks patch: the run is told a check that fails on the base, the checks with no result
    # run beside it, and the review reads what they found.
    "patched-base-checks": {
        "verdicts": [CLEAN],
        "goal_id": "g-1",
        "auto_merge": True,
        "base_missing": True,
        "base_checks": [
            FailedBaseCheck("uv run ruff check .", "E501 line too long"),
            FailedBaseCheck("uv run pytest -q", "found later"),
        ],
    },
    # After the canceled-run-cost patch: the task is canceled during its first run, and cleanup_run's cost for
    # it is recorded as its attempt before the task is marked canceled.
    "patched-canceled-run-cost": {"goal_id": "g-1", "cancel_runs": True, "cleanup_cost": "2.50"},
    # After the merge-base-health patch: the merge waits while the base's own checks run, then merges.
    "patched-merge-base-health": {
        "verdicts": [CLEAN],
        "goal_id": "g-1",
        "auto_merge": True,
        "merge_wait_minutes": 30,
        "base": ["running", "healthy"],
    },
    # After the merge-off-hours-said patch: a System health fix that passes review outside off hours ends ready
    # and says when Muxxy merges it.
    "patched-merge-off-hours-said": {"verdicts": [CLEAN], "goal_id": "g-1", "merge_opens": "7 PM Chicago time"},
    # After the run-failure-owner patch: a failure on Muxxy's side (failures.of_run) takes the same run up again,
    # and it finishes and merges.
    "patched-run-failure-owner": {"verdicts": [CLEAN], "goal_id": "g-1", "auto_merge": True, "worker_restarts": 1},
    # And one that keeps failing: after the waits, the task fails outside it, with no other candidate tried.
    "patched-run-failure-owner-outside": {"verdicts": [CLEAN], "goal_id": "g-1", "worker_restarts": 50},
    # After the needs-work-cause patch: the run ends `needs_work`, so the task records its cause and fails with
    # nothing published and no other run.
    "patched-needs-work-cause": {
        "run_needs_work": {"what": "the tasks client that another task adds, which has not merged"},
        "goal_id": "g-1",
    },
    # After the cancel-meets-run-end patch: the run took the task's cancel and ended on its own failure on Muxxy's
    # side all the same. The run is stopped and counted, not taken up again, and the task ends canceled.
    "patched-cancel-meets-run-end": {
        "goal_id": "g-1",
        "cancel_runs": True,
        "cancel_ends_as": "HarnessUnavailable",
        "cleanup_cost": "2.50",
    },
    # After the run-stop-keeps-tries patch: a deploy stops the worker under the first run four times, more than
    # its three tries, and Temporal's next attempt of the same activity goes on each time. The task merges.
    "patched-run-stop-keeps-tries": {"verdicts": [CLEAN], "goal_id": "g-1", "auto_merge": True, "run_stops": 4},
    # After the base-checks-stop-keeps-tries patch: a deploy stops the base's checks once, and they run again.
    "patched-base-checks-stop-keeps-tries": {
        "verdicts": [CLEAN],
        "goal_id": "g-1",
        "auto_merge": True,
        "base_missing": True,
        "base_checks": [FailedBaseCheck("uv run pytest -q", "found later")],
        "base_stops": 1,
    },
    # The head's only failed check fails on the base too: wait_checks says it passed with the base's failure
    # beside it, so no fix run starts, and the review and the merge follow. The workflow runs the steps it ran for
    # a pass before, so this needs no patch: it keeps the new path's answer under replay.
    "base-failures-reviewed": {
        "verdicts": [CLEAN],
        "goal_id": "g-1",
        "auto_merge": True,
        "checks": {"c0": "inherited"},
    },
    # The same, with GitHub refusing the merge for that check: the task ends ready, waiting for the base.
    "base-failures-merge-waits": {
        "verdicts": [CLEAN],
        "goal_id": "g-1",
        "auto_merge": True,
        "checks": {"c0": "inherited"},
        "merges": [
            MergeResult(state="blocked", head_sha="c0", detail="405: required check failed", checks="inherited")
        ],
    },
    # A check fails and gets its fix run, then stops at a time limit under twice its usual time at the fix's commit:
    # wait_checks says stopped, and the loop ends with no fix run and no review. The workflow acts only on an answer
    # the wait as it is now gives, so this needs no patch: it keeps the new path's answer under replay.
    "checks-stopped-limit-low": {
        "goal_id": "g-1",
        "checks": {"c0": "failed", "c1": LIMIT_LOW},
        "fix_commits": ["c1"],
    },
    # A newer commit holds the checks: nothing starts, and the loop goes on to review the pull request's new head.
    "checks-replaced-reviewed": {
        "verdicts": [CLEAN],
        "goal_id": "g-1",
        "checks": {"c0": ChecksResult(state="replaced", head="c5")},
    },
    # After the fix-changed-nothing-checks-again patch: a fix round asked only for a failed check changes nothing, so
    # the check runs once more at the same head. It fails the same way, and the loop ends on checks_still_fail.
    "patched-fix-changed-nothing-checks-fail": {
        "goal_id": "g-1",
        "checks": {"c0": "failed"},
        "checks_again": {"c0": "failed"},
        "fix_commits": ["c0"],
    },
    # The same, with the check passing once more: the review runs, and the task ends ready.
    "patched-fix-changed-nothing-checks-pass": {
        "verdicts": [CLEAN],
        "goal_id": "g-1",
        "checks": {"c0": "failed"},
        "checks_again": {"c0": "passed"},
        "fix_commits": ["c0"],
    },
}


def stored_attempt(record: AttemptRecord) -> None:
    """What the event service does with a run's attempt_finished: it refuses a payload its schema version does not
    allow, and the record activity fails with it. So a decision the workflow records and the event lacks fails here
    as it failed in production (a paused run's, before attempt_finished v2)."""
    store.validate(
        store.NewEvent(
            event_id=uuid.uuid4(),
            event_type="attempt_finished",
            schema_version=task_activities.ATTEMPT_FINISHED_VERSION,
            time_utc=datetime.now(UTC),
            source="run",
            payload=task_activities.attempt_finished(record),
        )
    )


def _task_activities(review: bool, goal_id: str, task_type: str = "") -> list:
    """Stand-ins for the task service and the record activities, which a Task API task runs."""

    @activity.defn(name="load_task")
    async def load_task(task_id: str) -> TaskSpec:
        return TaskSpec(
            task_id=task_id,
            status="queued",
            repo=REPO,
            title="Fix the bug",
            description="The bug is in app.py.",
            checks=["pytest -q"],
            pin="",
            floor="",
            ceiling="",
            spend_limit_usd="10.00",
            closes="owner/repo#1",
            goal_id=goal_id,
            task_type=task_type,
        )

    @activity.defn(name="set_task_status")
    async def set_task_status(request: TaskStatusRequest) -> str:
        return request.status

    @activity.defn(name="record_route")
    async def record_route(record: RouteRecord) -> None:
        return None

    @activity.defn(name="record_attempt")
    async def record_attempt(record: AttemptRecord) -> None:
        stored_attempt(record)

    @activity.defn(name="record_published")
    async def record_published(record: PublishedRecord) -> None:
        return None

    @activity.defn(name="record_prompt")
    async def record_prompt(record: RunPromptRecord) -> None:
        return None

    @activity.defn(name="goal_budget")
    async def goal_budget(goal_id: str) -> GoalBudget:
        return GoalBudget()

    @activity.defn(name="budget_hold")
    async def budget_hold(hold: BudgetHold) -> None:
        return None

    return [
        load_task,
        set_task_status,
        record_route,
        record_attempt,
        record_published,
        record_prompt,
        goal_budget,
        budget_hold,
    ]


def _histories() -> list[Path]:
    return sorted(HISTORIES.glob("*.json"))


def _public(history: str) -> str:
    """A recorded history as the public repo keeps it: the worker's identity (`<pid>@<hostname>`) and the
    checkout's path, which name the machine and account it was recorded on, are replaced."""
    text = json.dumps(json.loads(history), indent=1) + "\n"
    text = re.sub(r'("identity": ")[^"]*"', r'\g<1>1@worker"', text)
    text = re.sub(r"/[^\\\"\s]*/site-packages", "/venv/site-packages", text)
    return text.replace(str(Path(__file__).resolve().parents[2]) + "/", "/repo/")


def test_no_recorded_history_names_the_machine_it_was_recorded_on() -> None:
    for path in HISTORIES.glob("*.json"):
        text = path.read_text()
        assert set(re.findall(r'"identity": "([^"]*)"', text)) <= {"1@worker", ""}, path.name
        assert "/Users/" not in text and "/home/" not in text, path.name


@pytest.mark.skipif(not os.environ.get("MH_RECORD_HISTORIES"), reason="records histories only when asked")
@pytest.mark.parametrize("name", sorted(SCENARIOS))
async def test_record_a_history(env, name):  # noqa: F811 - env is the fixture imported above
    if (HISTORIES / f"{name}.json").exists():
        pytest.skip("recorded already: an old history is what a deploy finds running, so it stays as it is")
    scenario = dict(SCENARIOS[name])
    review = scenario.pop("review", True)
    goal_id = scenario.pop("goal_id", "")
    auto_merge = scenario.pop("auto_merge", False)
    task_type = scenario.pop("task_type", "")
    claim, operator_verdict = scenario.pop("claim", ""), scenario.pop("operator_verdict", "")
    # An operator's words to a held review, sent once the round waits for them.
    words = scenario.pop("words", [])
    # A person's approval of a workflow change, sent once the push waits for it.
    approve = scenario.pop("approve", False)
    script = Script(**scenario)
    script.auto_merge = auto_merge
    workflow_id = f"run-task-{name}"
    activities = [*script.activities(), *_task_activities(review, goal_id, task_type)]
    waiting = asyncio.Event()
    if claim or words or approve:
        # An operator's review: the claim arrives with the start, and the verdict once the round waits for it.
        # Or an operator's words to a review held for them.
        @activity.defn(name="budget_hold")
        async def budget_hold(hold: BudgetHold) -> None:
            if hold.waiting:
                waiting.set()

        activities = [a for a in activities if _Definition.from_callable(a).name != "budget_hold"] + [budget_hold]
    review_word = lambda n, text: OperatorMessage(message_id=n, text=text, when="review")  # noqa: E731
    # A run that waits to be canceled hears of it on a heartbeat, so heartbeats are sent at once.
    quick = {"max_heartbeat_throttle_interval": timedelta(milliseconds=50)} if script.cancel_runs else {}
    async with Worker(env.client, task_queue=QUEUE, workflows=[RunTask], activities=activities, **quick):
        handle = await env.client.start_workflow(
            RunTask.run,
            RunTaskInput(task="", repo="", task_id=f"t-{name}"),
            id=workflow_id,
            task_queue=QUEUE,
            **(
                {"start_signal": "operator_message", "start_signal_args": [review_word(1, f"claim:{claim}")]}
                if claim
                else {}
            ),
        )
        if claim:
            await asyncio.wait_for(waiting.wait(), timeout=30)
            await handle.signal(RunTask.operator_message, review_word(2, f"verdict:{operator_verdict}"))
        if approve:
            await asyncio.wait_for(waiting.wait(), timeout=30)
            await handle.signal(RunTask.operator_message, OperatorMessage(message_id=1, text="d1", when="workflow"))
        if words:
            await asyncio.wait_for(waiting.wait(), timeout=30)
            for n, word in enumerate(words, 1):
                await handle.signal(RunTask.operator_message, review_word(n, word))
        if script.cancel_runs:
            await asyncio.wait_for(script.started.wait(), timeout=30)
            await handle.cancel()
        try:
            await handle.result()
        except Exception:  # noqa: BLE001 - a run that ends in failure is a history all the same
            pass
        history = await handle.fetch_history()
    HISTORIES.mkdir(exist_ok=True)
    (HISTORIES / f"{name}.json").write_text(_public(history.to_json()))


@pytest.mark.parametrize("path", _histories(), ids=[p.stem for p in _histories()])
async def test_a_recorded_history_replays_against_the_current_workflow(path):
    history = WorkflowHistory.from_json(f"run-task-{path.stem}", path.read_text())
    await Replayer(workflows=[RunTask]).replay_workflow(history)


def test_there_are_histories_to_replay():
    assert _histories(), f"no recorded histories in {HISTORIES}: record them as the module docstring says"


def _recorded_patches() -> set[str]:
    """The patch ids the recorded histories hold. A history holds a patch's marker only when the workflow reached
    `workflow.patched` and took the new path, and the marker's id is base64 in the file, so no grep finds it."""
    found = set()
    for path in _histories():
        for event in json.loads(path.read_text())["events"]:
            marker = event.get("markerRecordedEventAttributes") or {}
            if marker.get("markerName") == "core_patch":
                for payload in marker["details"]["patch-data"]["payloads"]:
                    found.add(json.loads(base64.b64decode(payload["data"]))["id"])
    return found


def test_every_patched_path_has_a_recorded_history():
    """AGENTS.md: a workflow change behind `workflow.patched` comes with a recorded history of its new path. A
    history whose run never reached the patch replays only the old path, and the replay test cannot tell."""
    source = Path(workflows.__file__).parent
    patched = {p for f in source.glob("*.py") for p in re.findall(r'workflow\.patched\("([^"]+)"\)', f.read_text())}
    missing = sorted(patched - _recorded_patches())
    assert patched and not missing, f"no history takes these patched paths, record one as the docstring says: {missing}"


async def test_an_operator_message_reaches_the_run_in_progress(env):  # noqa: F811 - env is the fixture imported above
    import asyncio

    from temporalio.activity import _Definition

    from meta_harness.run_service.shared import DeliverRequest, HarnessRequest, OperatorMessage

    script = Script(verdicts=[CLEAN])
    delivered: list[DeliverRequest] = []
    started, reached = asyncio.Event(), asyncio.Event()
    activities = [*script.activities(), *_task_activities(True, "")]
    original = next(a for a in activities if _Definition.from_callable(a).name == "run_harness")

    @activity.defn(name="run_harness")
    async def run_harness(request: HarnessRequest):
        # The first run waits for the operator's message, so the message arrives while it is in progress.
        started.set()
        if not delivered:
            await asyncio.wait_for(reached.wait(), timeout=30)
        return await original(request)

    @activity.defn(name="deliver_message")
    async def deliver_message(request: DeliverRequest) -> str:
        delivered.append(request)
        reached.set()
        return "delivered"

    activities = [a for a in activities if _Definition.from_callable(a).name != "run_harness"]
    async with Worker(
        env.client, task_queue=QUEUE, workflows=[RunTask], activities=[*activities, run_harness, deliver_message]
    ):
        handle = await env.client.start_workflow(
            RunTask.run, RunTaskInput(task="", repo="", task_id="t-msg"), id="run-task-t-msg", task_queue=QUEUE
        )
        # Sent once the run has started, as its own record says: the workflow names its next run before it starts.
        await asyncio.wait_for(started.wait(), timeout=30)
        await handle.signal(
            RunTask.operator_message, OperatorMessage(message_id=7, text="Use the existing helper.", when="next_turn")
        )
        await handle.result()

    assert [(d.message.message_id, d.message.text) for d in delivered] == [(7, "Use the existing helper.")]
    assert delivered[0].run_id.endswith(":run-1")


async def _message_while_the_sandbox_starts(
    env,  # noqa: F811 - env is the fixture imported above
    name: str,
    answers: bool,
) -> tuple[list[DeliverRequest], list[DeliverRequest]]:
    """Runs a task and sends an operator message once its first run has started, before the run's sandbox answers,
    so the first offer of the message is not taken. answers: the sandbox answers from the second offer on, and the
    run waits for the message; else it never answers, and the run ends after the first offer. Returns every offer
    and the offers the harness server took."""
    script = Script(verdicts=[CLEAN])
    offers: list[DeliverRequest] = []
    taken: list[DeliverRequest] = []
    started, offered, reached = asyncio.Event(), asyncio.Event(), asyncio.Event()
    activities = [*script.activities(), *_task_activities(True, "")]
    original = next(a for a in activities if _Definition.from_callable(a).name == "run_harness")

    @activity.defn(name="run_harness")
    async def run_harness(request: HarnessRequest):
        if not started.is_set():
            started.set()
            assert await beating(reached if answers else offered)
        return await original(request)

    @activity.defn(name="deliver_message")
    async def deliver_message(request: DeliverRequest) -> str:
        offers.append(request)
        offered.set()
        if len(offers) == 1 or not answers:
            # As deliver_message answers while the run's sandbox starts: no container is running yet.
            return f"{NOT_TAKEN}: no sandbox for {request.run_id} is running"
        taken.append(request)
        reached.set()
        return "delivered"

    activities = [a for a in activities if _Definition.from_callable(a).name != "run_harness"]
    async with Worker(
        env.client, task_queue=QUEUE, workflows=[RunTask], activities=[*activities, run_harness, deliver_message]
    ):
        handle = await env.client.start_workflow(
            RunTask.run, RunTaskInput(task="", repo="", task_id=f"t-{name}"), id=f"run-task-{name}", task_queue=QUEUE
        )
        await asyncio.wait_for(started.wait(), timeout=30)
        await handle.signal(
            RunTask.operator_message, OperatorMessage(message_id=7, text="Use the existing helper.", when="next_turn")
        )
        await handle.result()
    return offers, taken


async def test_a_message_sent_while_the_runs_sandbox_starts_reaches_the_run(env):  # noqa: F811 - the fixture
    """The message came after the run started and before its sandbox answered. It found no sandbox and was dropped
    as if the run had ended."""
    offers, taken = await _message_while_the_sandbox_starts(env, "msg-starting", answers=True)

    assert len(offers) == 2 and {o.run_id for o in offers} == {taken[0].run_id}
    assert [(t.message.message_id, t.message.text) for t in taken] == [(7, "Use the existing helper.")]
    assert taken[0].run_id.endswith(":run-1")


async def test_a_message_its_run_never_took_is_logged_as_for_a_run_that_ended(env, caplog):  # noqa: F811
    caplog.set_level(logging.INFO, logger="temporalio.workflow")
    offers, taken = await _message_while_the_sandbox_starts(env, "msg-ended", answers=False)

    assert offers and taken == []
    said = [r for r in caplog.records if r.name == "temporalio.workflow" and "operator message 7" in r.getMessage()]
    assert "the run has ended" in said[-1].getMessage()
    assert all(r.levelname == "INFO" for r in said), "a message for a run that ended is no problem"


async def test_parallel_attempts_wait_for_the_operators_pick_and_publish_it(env):  # noqa: F811 - the fixture
    from temporalio.activity import _Definition

    from meta_harness.run_service.shared import OperatorMessage, PublishRequest, RouteRequest, RouteResult

    from .test_review_loop import AUTHOR, REVIEWER_B

    script = Script(verdicts=[CLEAN])
    published: list[PublishRequest] = []
    statuses: list[str] = []
    activities = [*script.activities(), *_task_activities(True, "")]
    by_name = {_Definition.from_callable(a).name: a for a in activities}

    @activity.defn(name="load_task")
    async def load_task(task_id: str) -> TaskSpec:
        spec = await by_name["load_task"](task_id)
        spec.attempts = 2
        return spec

    @activity.defn(name="route")
    async def route(request: RouteRequest) -> RouteResult:
        result = await by_name["route"](request)
        result.candidates = [AUTHOR, REVIEWER_B]
        return result

    @activity.defn(name="publish")
    async def publish(request: PublishRequest):
        published.append(request)
        return await by_name["publish"](request)

    @activity.defn(name="set_task_status")
    async def set_task_status(request: TaskStatusRequest) -> str:
        statuses.append(request.reason)
        return request.status

    replaced = {"load_task", "route", "publish", "set_task_status"}
    workers = [a for a in activities if _Definition.from_callable(a).name not in replaced]
    workers += [load_task, route, publish, set_task_status]
    async with Worker(env.client, task_queue=QUEUE, workflows=[RunTask], activities=workers):
        handle = await env.client.start_workflow(
            RunTask.run, RunTaskInput(task="", repo="", task_id="t-par"), id="run-task-t-par", task_queue=QUEUE
        )
        await handle.signal(RunTask.operator_message, OperatorMessage(message_id=9, text="2", when="choose"))
        result = await handle.result()
        history = await handle.fetch_history()

    assert [a.candidate for a in result.attempts[:2]] == [AUTHOR.label, REVIEWER_B.label]
    assert published[0].run_id.endswith(":run-2") and published[0].candidate == REVIEWER_B.label
    assert any("waiting for an operator to compare them" in s for s in statuses)
    path = HISTORIES / "patched-parallel-attempts.json"
    if os.environ.get("MH_RECORD_HISTORIES") and not path.exists():
        path.write_text(_public(history.to_json()))


async def test_a_sent_back_tasks_parallel_attempts_are_numbered_after_its_earlier_runs(env):  # noqa: F811
    """A task sent back with no pull request runs two attempts at once. Numbered from 1 again, they took its
    earlier run's id, and the run table and the event service kept the earlier run and dropped them."""
    from meta_harness.run_service.resume_activities import ResumeState
    from meta_harness.run_service.shared import Attempt, OperatorMessage, PublishRequest, RouteRequest, RouteResult

    from .test_review_loop import AUTHOR, REVIEWER_B

    script = Script(verdicts=[CLEAN])
    published: list[PublishRequest] = []
    statuses: list[TaskStatusRequest] = []
    recorded: list[str] = []
    activities = [*script.activities(), *_task_activities(True, "")]
    by_name = {_Definition.from_callable(a).name: a for a in activities}
    earlier = Attempt(1, "standard", AUTHOR.label, "run-task-t-back:run-1", "final", "it failed", "1.00")

    @activity.defn(name="load_task")
    async def load_task(task_id: str) -> TaskSpec:
        spec = await by_name["load_task"](task_id)
        spec.attempts, spec.retries = 2, 1
        return spec

    @activity.defn(name="resume_state")
    async def resume_state(task_id: str) -> ResumeState:
        return ResumeState(attempts=[earlier])

    @activity.defn(name="route")
    async def route(request: RouteRequest) -> RouteResult:
        result = await by_name["route"](request)
        result.candidates = [AUTHOR, REVIEWER_B]
        return result

    @activity.defn(name="publish")
    async def publish(request: PublishRequest):
        published.append(request)
        return await by_name["publish"](request)

    @activity.defn(name="set_task_status")
    async def set_task_status(request: TaskStatusRequest) -> str:
        statuses.append(request)
        return request.status

    @activity.defn(name="record_attempt")
    async def record_attempt(record: AttemptRecord) -> None:
        recorded.append(record.attempt.run_id)

    replaced = {"load_task", "route", "publish", "set_task_status", "record_attempt"}
    workers = [a for a in activities if _Definition.from_callable(a).name not in replaced]
    workers += [load_task, resume_state, route, publish, set_task_status, record_attempt]
    async with Worker(env.client, task_queue=QUEUE, workflows=[RunTask], activities=workers):
        handle = await env.client.start_workflow(
            RunTask.run, RunTaskInput(task="", repo="", task_id="t-back"), id="run-task-t-back", task_queue=QUEUE
        )
        await handle.signal(RunTask.operator_message, OperatorMessage(message_id=9, text="3", when="choose"))
        result = await handle.result()
        history = await handle.fetch_history()

    assert recorded[:2] == ["run-task-t-back:run-2", "run-task-t-back:run-3"]
    assert [a.attempt for a in result.attempts[:3]] == [1, 2, 3], "the earlier run stays first"
    assert published[0].run_id == "run-task-t-back:run-3" and published[0].candidate == REVIEWER_B.label
    waiting = next(s for s in statuses if s.reason_kind == "attempts_to_pick")
    assert waiting.reason_facts == {"count": 2, "attempts": [2, 3]}
    path = HISTORIES / "patched-parallel-runs-number-on.json"
    if os.environ.get("MH_RECORD_HISTORIES") and not path.exists():
        path.write_text(_public(history.to_json()))
