"""A task an operator sent back to the queue picks up at its pull request instead of starting over.

The RunTask workflow runs against the review loop's scripted activities, with stand-ins for the task service
and for resume_state, which reads the pull request and the earlier runs. No model, gateway or GitHub is called.
"""

import os
from dataclasses import replace

import pytest
from temporalio import activity
from temporalio.activity import _Definition
from temporalio.testing import ActivityEnvironment
from temporalio.worker import Worker

from meta_harness import code_hosts, said
from meta_harness.events.client import stable_event_id
from meta_harness.run_service.resume_activities import ResumeState, author_of
from meta_harness.run_service.shared import (
    WAITS_FOR_BASE,
    Attempt,
    PublishResult,
    RouteRecord,
    RunTaskInput,
    TaskSpec,
    TaskStatusRequest,
)
from meta_harness.run_service.workflows import RunTask

from .test_replay import HISTORIES, _public, _task_activities
from .test_review_loop import AUTHOR, CHANGES, CLEAN, LIMIT_LOW, QUEUE, REPO, Script, env  # noqa: F401 - env is a fixture

PR = f"https://github.com/{REPO}/pull/7"
EARLIER = [
    Attempt(1, "standard", AUTHOR.label, "run-task-t-1:run-1", "finished", "ended FINISHED (completed)", "4.00"),
    Attempt(2, "review", "harness:pi-review/openai:sol", "run-task-t-1:run-2", "finished", "ended FINISHED", "0.25"),
    Attempt(3, "fix", AUTHOR.label, "run-task-t-1:run-3", "final", "ended ERROR (spend_limit)", "0.85"),
]


def _open(state: str = "open") -> ResumeState:
    published = PublishResult(branch="mh/t-1", base="main", commit="c5", files=[], pr_url=PR, created=False)
    return ResumeState(pr_state=state, published=published, author=AUTHOR, attempts=list(EARLIER))


async def _resume(
    env,  # noqa: F811
    script: Script,
    resume: str,
    state: ResumeState,
    goal_id: str = "",
    record: str = "",
    extra=(),
    resume_by: str = "",
    floor: str = "",
    ceiling: str = "",
):
    statuses: list[TaskStatusRequest] = []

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
            floor=floor,
            ceiling=ceiling,
            spend_limit_usd="10.00",
            closes="owner/repo#1",
            goal_id=goal_id,
            resume=resume,
            resume_by=resume_by,
            retries=1,
        )

    @activity.defn(name="resume_state")
    async def resume_state(task_id: str) -> ResumeState:
        return state

    @activity.defn(name="set_task_status")
    async def set_task_status(request: TaskStatusRequest) -> str:
        statuses.append(request)
        return request.status

    base = [*script.activities(), *_task_activities(True, goal_id)]
    # An activity in extra takes the place of the one of its name.
    replaced = {"load_task", "set_task_status", *(_Definition.from_callable(a).name for a in extra)}
    kept = [a for a in base if _Definition.from_callable(a).name not in replaced]
    activities = [*kept, load_task, resume_state, set_task_status, *extra]
    async with Worker(env.client, task_queue=QUEUE, workflows=[RunTask], activities=activities):
        handle = await env.client.start_workflow(
            RunTask.run, RunTaskInput(task="", repo="", task_id="t-1"), id=f"run-task-t-1-{resume}", task_queue=QUEUE
        )
        result = await handle.result()
        if record:
            # A resumed task's history, for test_replay to replay against later code (its docstring says why).
            history = await handle.fetch_history()
            (HISTORIES / f"{record}.json").write_text(_public(history.to_json()))
    return result, statuses


async def test_a_retried_task_with_an_open_pull_request_goes_back_into_the_review_loop(env):  # noqa: F811
    script = Script(verdicts=[CHANGES, CLEAN], fix_commits=["c6"])

    result, statuses = await _resume(env, script, "review", _open())

    assert result.outcome == "clean" and result.harness is None
    assert [r.prompt for r in script.runs] == ["review", "fix", "review"], "no new first run"
    assert script.waited_on[0] == "c5", "the loop starts at the pull request's head"
    assert [r.run_id.rsplit(":", 1)[1] for r in script.runs] == ["run-4", "run-5", "run-6"], (
        "numbered after the earlier runs"
    )
    assert script.runs[1].candidate.label == AUTHOR.label and script.runs[1].branch == "mh/t-1"
    assert statuses[0].reason.endswith("again (retry 1)")
    assert (statuses[-1].status, statuses[-1].pr_url) == ("ready", PR)


async def test_a_retried_task_whose_pull_request_has_merged_closes_without_a_run(env):  # noqa: F811
    script = Script()

    result, statuses = await _resume(env, script, "review", _open("merged"))

    assert result.outcome == "merged" and not script.runs
    assert statuses[-1].status == "closed" and "had merged" in statuses[-1].reason


async def test_a_retried_task_whose_pull_request_was_closed_starts_a_new_first_run_numbered_on(env):  # noqa: F811
    script = Script(verdicts=[CLEAN])

    result, _ = await _resume(env, script, "review", _open("closed"))

    assert result.outcome == "clean"
    assert [r.prompt for r in script.runs][1:] == ["review"] and script.runs[0].prompt != "review"
    assert script.runs[0].run_id.endswith(":run-4")


async def test_a_task_retried_with_no_pull_request_numbers_its_runs_after_the_earlier_ones(env):  # noqa: F811
    """Numbered from 1 again, each run found the directory, the clone and the record of the failed run with
    its number, and a review run read that old tree, not the pull request."""
    script = Script(verdicts=[CLEAN])
    failed = ResumeState(attempts=list(EARLIER))

    result, _ = await _resume(env, script, "", failed)

    assert result.outcome == "clean"
    assert [r.run_id.rsplit(":", 1)[-1] for r in script.runs] == ["run-4", "run-5"], "a first run, then its review"
    assert script.runs[0].prompt != "review" and script.runs[1].prompt == "review"


def _routes() -> tuple[list[RouteRecord], object]:
    """The routes a workflow records, and the activity that records them."""
    routes: list[RouteRecord] = []

    @activity.defn(name="record_route")
    async def record_route(record: RouteRecord) -> None:
        routes.append(record)

    return routes, record_route


@pytest.mark.parametrize(
    "resume,state",
    [("", ResumeState(attempts=list(EARLIER), route_no=2)), ("review", replace(_open("closed"), route_no=2))],
    ids=["retried with no pull request", "its pull request closed"],
)
async def test_a_sent_back_task_numbers_its_routes_after_the_earlier_ones(env, resume, state):  # noqa: F811
    """Numbered from 1 again, a retried task's first route took the first workflow's number: the store kept the
    old row, the event service dropped the new event, and what reads the task's tier read the old one."""
    routes, record_route = _routes()

    await _resume(env, Script(verdicts=[CLEAN]), resume, state, extra=[record_route])

    assert [r.route_no for r in routes] == [3]


@pytest.mark.skipif(not os.environ.get("MH_RECORD_HISTORIES"), reason="records histories only when asked")
async def test_record_the_retried_routes_number_on_history(env):  # noqa: F811
    # After the retried-routes-number-on patch: a task retried with no pull request numbers its routes on.
    if (HISTORIES / "patched-retried-routes-number-on.json").exists():
        pytest.skip("recorded already: an old history is what a deploy finds running, so it stays as it is")
    await _resume(
        env,
        Script(verdicts=[CLEAN]),
        "",
        ResumeState(attempts=list(EARLIER), route_no=2),
        record="patched-retried-routes-number-on",
    )


@pytest.mark.skipif(not os.environ.get("MH_RECORD_HISTORIES"), reason="records histories only when asked")
async def test_record_the_retried_runs_number_on_history(env):  # noqa: F811
    # After the retried-runs-number-on patch: a task retried with no pull request reads its earlier runs first.
    if (HISTORIES / "patched-retried-runs-number-on.json").exists():
        pytest.skip("recorded already: an old history is what a deploy finds running, so it stays as it is")
    await _resume(
        env,
        Script(verdicts=[CLEAN]),
        "",
        ResumeState(attempts=list(EARLIER)),
        record="patched-retried-runs-number-on",
    )


async def test_a_task_started_over_closes_its_pull_request_and_runs_fresh_from_the_base(env):  # noqa: F811
    from meta_harness.run_service.restart_activities import RestartRequest

    closed: list[RestartRequest] = []

    @activity.defn(name="close_for_restart")
    async def close_for_restart(request: RestartRequest) -> str:
        closed.append(request)
        return "closed the pull request, and deleted the branch mh/t-1"

    script = Script(verdicts=[CLEAN])
    result, _ = await _resume(env, script, "restart", _open(), extra=[close_for_restart])

    assert [(c.pr_url, c.branch, c.task_id) for c in closed] == [(PR, "mh/t-1", "t-1")]
    assert result.outcome == "clean"
    assert script.runs[0].prompt != "review" and script.runs[0].run_id.endswith(":run-4"), "a new first run"
    assert [r.prompt for r in script.runs][1:] == ["review"]


def _github_pull(monkeypatch, pull: dict) -> list[tuple[str, dict, dict]]:
    """GitHub's answers for one pull request, whose state the test sets, and the events the run service emits."""
    from meta_harness.run_service import events

    async def github(repo, permissions, method, path, **kwargs):
        if method == "GET":
            return dict(pull)
        if method == "DELETE" and pull.get("gone"):
            raise code_hosts.CodeHostError("Reference does not exist", status=422)
        return {"html_url": f"{PR}#c"}

    emitted: list[tuple[str, dict, dict]] = []
    monkeypatch.setattr(code_hosts.GitHub, "_github", staticmethod(github))
    monkeypatch.setattr(events, "emit", lambda kind, payload, **fields: emitted.append((kind, payload, fields)))
    return emitted


async def test_a_task_started_over_records_the_close_of_its_old_pull_request_once(monkeypatch):
    """The planner's sweep never reads the old pull request again: the task is running, then holds a new one. So
    the close is recorded where Muxxy closes it, with the id the sweep makes for the same close."""
    from meta_harness.run_service.restart_activities import RestartRequest, close_for_restart

    pull = {"state": "open"}
    emitted = _github_pull(monkeypatch, pull)
    request = RestartRequest(task_id="t-1", repo=REPO, pr_url=PR, branch="mh/t-1")

    await ActivityEnvironment().run(close_for_restart, request)
    # A retried activity finds it closed and its branch gone, and records the same event again.
    pull.update(state="closed", gone=True)
    await ActivityEnvironment().run(close_for_restart, request)

    assert [(kind, payload) for kind, payload, _ in emitted] == [("pull_request_closed", {"pr_url": PR})] * 2
    assert {fields["task_id"] for _, _, fields in emitted} == {"t-1"}
    # One id for both, the sweep's own: the event service keeps one event, whoever records it.
    assert {fields["event_id"] for _, _, fields in emitted} == {stable_event_id("t-1", "pull_request_closed", PR)}


async def test_a_task_started_over_whose_pull_request_had_merged_records_no_close(monkeypatch):
    from meta_harness.run_service.restart_activities import RestartRequest, close_for_restart

    emitted = _github_pull(monkeypatch, {"state": "closed", "merged": True})

    did = await ActivityEnvironment().run(
        close_for_restart, RestartRequest(task_id="t-1", repo=REPO, pr_url=PR, branch="mh/t-1")
    )

    assert did.startswith(code_hosts.LEFT_MERGED)
    assert emitted == [], "a merged pull request did not close: the merge is its end"


async def test_a_merge_an_operator_asked_for_merges_whatever_the_goal_says_then_waits_on_its_checks(env):  # noqa: F811
    script = Script(auto_merge=False)

    result, statuses = await _resume(env, script, "merge", _open(), goal_id="g-1")

    assert result.outcome == "merged" and not script.runs, "no review: the operator asked"
    assert not script.goals_asked, "the goal's auto_merge is not asked"
    assert [m.head_sha for m in script.merge_requests] == ["c5"]
    assert len(script.merge_checked) == 1 and statuses[-1].status == "closed"


async def test_only_an_operators_merge_is_sent_as_one_so_the_supervisors_never_lifts_the_operator_hold(env):  # noqa: F811
    """merge_pr holds a pull request that changes .github/ or deploy/ unless an operator asked: the workflow
    says who did, from the task, and the supervisor's merge of an auto-merge goal's task is not an operator's."""
    for who, operator in (("operator", True), ("supervisor", False), ("", False)):
        script = Script(auto_merge=True)

        await _resume(env, script, "merge", _open(), goal_id="g-1", resume_by=who)

        assert [(m.asked_for, m.by_operator) for m in script.merge_requests] == [(True, operator)], who


async def test_a_merge_asked_for_on_a_head_that_moved_goes_through_checks_and_review_first(env):  # noqa: F811
    script = Script(verdicts=[CLEAN], auto_merge=True, merges=[("head_changed", "c9"), "merged"])

    result, _ = await _resume(env, script, "merge", _open(), goal_id="g-1")

    assert result.outcome == "merged"
    assert script.waited_on == ["c9"] and [p.head_sha for p in script.posted] == ["c9"]


async def test_a_merge_asked_for_that_conflicts_resolves_the_conflict_before_any_review(env):  # noqa: F811
    # #258: the supervisor asked for the merge of a pull request with a clean review that had fallen behind
    # its base. Reviewed first, it met new findings each round and never reached the merge's conflict fix.
    # The scripted publish returns "c0" first, here the fix run's commit.
    script = Script(verdicts=[CLEAN], auto_merge=True, merges=["conflict", "merged"])

    result, _ = await _resume(env, script, "merge", _open(), goal_id="g-1")

    assert result.outcome == "merged"
    assert [r.prompt for r in script.runs] == ["fix", "review"], "the conflict is fixed, then the result reviewed"
    assert script.runs[0].merge_base == "main", "the host merges the base into the fix run's clone"
    assert next(p for p in script.prompts if p.kind == "fix").conflict is True
    assert script.waited_on == ["c0"] and [m.head_sha for m in script.merge_requests] == ["c5", "c0"]


async def test_a_task_says_it_is_resolving_a_conflict_while_that_fix_run_runs_and_when_it_is_resolved(env):  # noqa: F811
    # An operator who pressed Merge saw a fix run start, with nothing to say it only resolved the conflict.
    script = Script(verdicts=[CLEAN], auto_merge=True, merges=["conflict", "merged"])

    _, statuses = await _resume(env, script, "merge", _open(), goal_id="g-1")

    said = [s.reason for s in statuses if s.status == "running"]
    assert "resolving its pull request's conflict with main" in said
    assert "its conflict with main is resolved, and its checks and a review come next" in said
    assert said.index("resolving its pull request's conflict with main") < said.index(
        "its conflict with main is resolved, and its checks and a review come next"
    )


async def test_a_resumed_task_numbers_its_review_rounds_after_the_ones_it_had(env):  # noqa: F811
    # #288: a resumed workflow numbered its rounds from 1 again, and the task's round 1 event, review file and
    # pull request title were the earlier round 1's. EARLIER holds one finished review run.
    script = Script(verdicts=[CHANGES, CLEAN], fix_commits=["c6"])

    await _resume(env, script, "review", _open())

    assert [p.round_no for p in script.posted] == [2, 3]


def _earlier_with(*extra: Attempt) -> ResumeState:
    state = _open()
    state.attempts = [*EARLIER[:1], *extra]
    return state


NOTHING = Attempt(
    2, "review", "harness:pi-review/openai:sol", "run-task-t-1:run-2", "finished", "ended", "0.25", pr_review=False
)


async def test_a_retried_task_whose_first_try_changed_nothing_gets_review_round_1(env):  # noqa: F811
    # #873: the check that asks whether the base has the work is a review-tier run, and the retry counted it.
    script = Script(verdicts=[CLEAN])

    await _resume(env, script, "review", _earlier_with(NOTHING))

    assert [p.round_no for p in script.posted] == [1]


async def test_a_security_review_before_the_first_review_takes_no_round_number(env):  # noqa: F811
    security = Attempt(3, "review", "harness:pi-review/openai:sol", "run-task-t-1:run-3", "finished", "", "0.1", False)
    script = Script(verdicts=[CHANGES, CLEAN], fix_commits=["c6"])

    await _resume(env, script, "review", _earlier_with(NOTHING, security))

    assert [p.round_no for p in script.posted] == [1, 2]


async def test_a_resumed_task_goes_on_from_its_pull_request_reviews_only(env):  # noqa: F811
    first = Attempt(2, "review", "harness:pi-review/openai:sol", "run-task-t-1:run-2", "finished", "", "0.2")
    second = Attempt(4, "review", "harness:pi-review/openai:sol", "run-task-t-1:run-4", "finished", "", "0.2")
    script = Script(verdicts=[CLEAN])

    await _resume(env, script, "review", _earlier_with(first, NOTHING, second))

    assert [p.round_no for p in script.posted] == [3]


async def test_a_merge_asked_for_whose_base_came_in_without_changing_the_diff_merges_with_no_review(env):  # noqa: F811
    # #289: on #258 the base came in, the pull request's own diff stayed the same, and it was reviewed again.
    script = Script(auto_merge=True, merges=[("head_changed", "c9", "same"), "merged"])

    result, _ = await _resume(env, script, "merge", _open(), goal_id="g-1")

    assert result.outcome == "merged" and not script.runs, "no review: only the base came in"
    assert script.waited_on == ["c9"], "the new head's checks run"


async def test_a_merge_an_operator_asked_for_still_merges_after_the_base_came_in_with_auto_merge_off(env):  # noqa: F811
    # Seen on production, 2026-11-19: an operator pressed Merge on a goal with auto_merge off while main had
    # moved. The base came in, the checks passed, and the task went back to waiting for the operator.
    script = Script(auto_merge=False, merges=[("head_changed", "c9", "same"), "merged"])

    result, _ = await _resume(env, script, "merge", _open(), goal_id="g-1")

    assert result.outcome == "merged", result.outcome_reason
    assert not script.runs and script.waited_on == ["c9"]


async def test_a_merge_an_operator_asked_for_still_merges_after_a_new_commit_is_reviewed_clean(env):  # noqa: F811
    # The head moved with a changed diff: it is reviewed again, and the clean review merges as asked.
    script = Script(verdicts=[CLEAN], auto_merge=False, merges=[("head_changed", "c9", "changed"), "merged"])

    result, _ = await _resume(env, script, "merge", _open(), goal_id="g-1")

    assert result.outcome == "merged", result.outcome_reason


def _passed(head: str) -> ResumeState:
    state = _open()
    state.clean_head, state.clean = head, f"review round 2 by harness:pi-review/openai:sol came back clean at {head}"
    return state


async def test_a_retried_task_still_at_the_commit_its_last_review_passed_is_not_reviewed_again(env):  # noqa: F811
    # The task behind PR #437: a retry reviewed the commit a review had just passed, and got findings.
    script = Script(auto_merge=True)

    result, statuses = await _resume(env, script, "review", _passed("c5"), goal_id="g-1")

    assert result.outcome == "merged" and not script.runs, "no review: the commit had passed one"
    assert script.waited_on == ["c5"] and [m.head_sha for m in script.merge_requests] == ["c5"]
    assert result.outcome_reason.startswith("The review passed.")
    # Its status says the review stands and only its checks run again: a review comes next for none of it.
    [back] = [s for s in statuses if s.reason_kind in ("back_to_checks", "back_to_review")]
    assert back.reason_kind == "back_to_checks" and "last review passed at this commit" in back.reason
    assert said.kind_text("back_to_checks", back.reason_facts) == (
        "Pull request #7 is open again. Its last review passed, and it hasn't changed since, so only its checks run "
        "again."
    )


async def test_a_retried_task_whose_head_moved_past_its_clean_review_is_reviewed(env):  # noqa: F811
    script = Script(verdicts=[CLEAN], auto_merge=True)

    result, statuses = await _resume(env, script, "review", _passed("c4"), goal_id="g-1")

    assert result.outcome == "merged" and [r.prompt for r in script.runs] == ["review"]
    [back] = [s for s in statuses if s.reason_kind in ("back_to_checks", "back_to_review")]
    assert back.reason_kind == "back_to_review", "a review comes next, and its status says so"


# A task that waited for its repo's time limit, sent back by the Task Manager once the default branch changed a
# workflow file (supervisor/rules.py check_limit_raised): the action is "review", as a person's retry sends it.


async def test_a_task_sent_back_for_a_workflow_change_with_no_review_standing_brings_the_base_in_first(env):  # noqa: F811
    """The base comes into the branch, so the new head has the changed workflow file and its checks run there from
    nothing. A stop again at a limit still too low ends the loop waiting again, with no fix run and no review."""
    script = Script(bases=[("head_changed", "c9")], verdicts=[CLEAN], auto_merge=True)

    result, _ = await _resume(env, script, "review", _open(), goal_id="g-1")

    assert [b.head_sha for b in script.bases_asked][:1] == ["c5"] and script.waited_on[0] == "c9"
    assert result.outcome == "merged" and [r.prompt for r in script.runs] == ["review"]

    again = Script(bases=[("head_changed", "c9")], checks={"c9": LIMIT_LOW})
    result, _ = await _resume(env, again, "review", _open(), goal_id="g-1")
    assert result.outcome == "review_unresolved" and not again.runs and again.waited_on == ["c9"]
    assert result.outcome_reason.startswith("Console web app stopped at its 10-minute time limit")


async def test_a_task_sent_back_for_a_workflow_change_with_its_review_standing_merges_once_its_checks_pass(
    env,  # noqa: F811
):
    """The review passed at the head, so the base does not come in and nothing is reviewed again: the wait for the
    checks at the same head restarts the stopped check with the base's files (activities._settle, for_limit;
    test_restart_on_workflow_change.py), and once it passes the task merges."""
    script = Script(auto_merge=True)

    result, _ = await _resume(env, script, "review", _passed("c5"), goal_id="g-1")

    assert script.bases_asked == [] and script.waited_on == ["c5"] and not script.runs
    assert result.outcome == "merged" and [m.head_sha for m in script.merge_requests] == ["c5"]

    again = Script(auto_merge=True, checks={"c5": LIMIT_LOW})
    result, _ = await _resume(env, again, "review", _passed("c5"), goal_id="g-1")
    assert result.outcome == "review_unresolved" and not again.runs and not again.merge_requests
    assert again.bases_asked == [] and again.waited_on == ["c5"], "no new commit: it ends at the same head"


@pytest.mark.skipif(not os.environ.get("MH_RECORD_HISTORIES"), reason="records histories only when asked")
async def test_record_the_clean_review_stands_history(env):  # noqa: F811
    # After the clean-review-stands patch: a retried task at the commit its last review passed merges unreviewed.
    if (HISTORIES / "patched-clean-review-stands.json").exists():
        pytest.skip("recorded already: an old history is what a deploy finds running, so it stays as it is")
    await _resume(
        env, Script(auto_merge=True), "review", _passed("c5"), goal_id="g-1", record="patched-clean-review-stands"
    )


@pytest.mark.skipif(not os.environ.get("MH_RECORD_HISTORIES"), reason="records histories only when asked")
async def test_record_the_merge_asked_stands_history(env):  # noqa: F811
    # After the merge-asked-stands patch: a merge asked for on a goal with auto_merge off merges once the base is in.
    if (HISTORIES / "patched-merge-asked-stands.json").exists():
        pytest.skip("recorded already: an old history is what a deploy finds running, so it stays as it is")
    script = Script(auto_merge=False, merges=[("head_changed", "c9", "same"), "merged"])
    await _resume(env, script, "merge", _open(), goal_id="g-1", record="patched-merge-asked-stands")


@pytest.mark.skipif(not os.environ.get("MH_RECORD_HISTORIES"), reason="records histories only when asked")
async def test_record_the_conflict_first_history(env):  # noqa: F811
    # After the conflict-first patch: a merge asked for that conflicts starts with the fix run that resolves it.
    if (HISTORIES / "patched-conflict-first.json").exists():
        pytest.skip("recorded already: an old history is what a deploy finds running, so it stays as it is")
    script = Script(verdicts=[CLEAN], auto_merge=True, merges=["conflict", "merged"])
    await _resume(env, script, "merge", _open(), goal_id="g-1", record="patched-conflict-first")


@pytest.mark.skipif(not os.environ.get("MH_RECORD_HISTORIES"), reason="records histories only when asked")
async def test_record_the_resumed_rounds_history(env):  # noqa: F811
    # After the resumed-rounds patch: a resumed task's review rounds follow the ones it had.
    if (HISTORIES / "patched-resumed-rounds.json").exists():
        pytest.skip("recorded already: an old history is what a deploy finds running, so it stays as it is")
    script = Script(verdicts=[CHANGES, CLEAN], fix_commits=["c6"])
    await _resume(env, script, "review", _open(), record="patched-resumed-rounds")


@pytest.mark.skipif(not os.environ.get("MH_RECORD_HISTORIES"), reason="records histories only when asked")
async def test_record_the_pr_review_rounds_history(env):  # noqa: F811
    # After the pr-review-rounds patch: a run that checks for done work or reviews security takes no round number.
    if (HISTORIES / "patched-pr-review-rounds.json").exists():
        pytest.skip("recorded already: an old history is what a deploy finds running, so it stays as it is")
    script = Script(verdicts=[CLEAN])
    await _resume(env, script, "review", _earlier_with(NOTHING), record="patched-pr-review-rounds")


@pytest.mark.skipif(not os.environ.get("MH_RECORD_HISTORIES"), reason="records histories only when asked")
async def test_record_the_resume_standing_history(env):  # noqa: F811
    # After the resume-standing patch: a merge asked for whose base came in with the same diff merges unreviewed.
    if (HISTORIES / "patched-resume-standing.json").exists():
        pytest.skip("recorded already: an old history is what a deploy finds running, so it stays as it is")
    script = Script(auto_merge=True, merges=[("head_changed", "c9", "same"), "merged"])
    await _resume(env, script, "merge", _open(), goal_id="g-1", record="patched-resume-standing")


def test_the_author_is_the_pair_of_the_last_finished_run_that_was_not_a_review_or_fix(monkeypatch):
    from meta_harness.run_service import routing

    monkeypatch.setattr(routing, "replace_engine", lambda pair: pair)
    monkeypatch.setattr(routing, "pinned", lambda pair: f"candidate for {pair}")
    assert author_of(EARLIER) == f"candidate for {AUTHOR.label}"
    assert author_of([a for a in EARLIER if a.tier != "standard"]) is None


@pytest.mark.parametrize("who", ["operator", "supervisor"])
async def test_a_resumed_merge_reads_the_base_whoever_asked_for_it(env, who):  # noqa: F811
    """It once read nothing: the wait was set only by the review loop, so a merge asked for again went straight
    onto a failing base."""
    failing = Script(auto_merge=True, merge_wait_minutes=30, base=["failed"])

    result, statuses = await _resume(env, failing, "merge", _open(), goal_id="g-1", resume_by=who)

    assert result.outcome == "clean" and not failing.merge_requests
    assert statuses[-1].status == "ready" and WAITS_FOR_BASE in statuses[-1].reason
    assert failing.base_asked[0].goal_id == "g-1" and failing.base_asked[0].task_id == "t-1"


async def test_a_resumed_merge_merges_once_the_base_passes(env):  # noqa: F811
    script = Script(auto_merge=True, merge_wait_minutes=30, base=["rerunning", "healthy"])

    result, _ = await _resume(env, script, "merge", _open(), goal_id="g-1")

    assert result.outcome == "merged" and len(script.base_asked) == 2 and len(script.merge_requests) == 1
