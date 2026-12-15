"""A base whose own checks fail is rerun once for everyone who looks, and its failure then stands
(run_service/base_repair.py)."""

import asyncio
import uuid

import pytest
from temporalio.testing import ActivityEnvironment

from meta_harness import db, migrations
from meta_harness.run_service import activities, base_repair
from meta_harness import code_hosts
from meta_harness.code_hosts import (
    CANCELED,
    FAILED,
    LOST_RUNNER,
    PASSED,
    REPLACED,
    STOPPED,
    TIME_LIMIT,
    CheckRun,
    CodeHostError,
)
from meta_harness.run_service.shared import BaseRepairRequest, MergeChecksRequest

pytestmark = pytest.mark.db


# How a check set by Host.checks ended, by a word for it; None for one that still runs.
ENDED: dict[str | None, dict] = {
    None: {"ended": None},
    "passed": {"ended": PASSED},
    "failed": {"ended": FAILED},
    "canceled": {"ended": STOPPED, "stop": CANCELED},
    "replaced": {"ended": STOPPED, "stop": REPLACED, "reason": "Canceled by a higher priority waiting request."},
    "lost": {"ended": STOPPED, "stop": LOST_RUNNER, "reason": "The runner lost communication with the server."},
    "limit": {"ended": STOPPED, "stop": TIME_LIMIT, "limit_seconds": 1200},
    "skipped": {"ended": PASSED, "skipped": True},
}


class Host:
    """A code host with one branch: its head, each commit's checks, and the workflow runs that were rerun."""

    def __init__(self, monkeypatch):
        self.head = "c1"
        self.runs: dict[str, list[CheckRun]] = {}
        self.attempts: dict[int, int] = {}
        self.reran: list[int] = []
        self.queued = 0
        self.refuses = False
        # How long each check usually takes, and the step a check its time limit stopped was in.
        self.usual: dict[str, int] = {}
        self.step = ""
        names = ("branch_head", "check_runs", "run_attempt", "rerun_failed_jobs", "failed_job_log", "usual_seconds")
        for name in (*names, "stopped_step"):
            monkeypatch.setattr(code_hosts.GitHub, name, staticmethod(getattr(self, name)))
        monkeypatch.setattr(code_hosts.GitHub, "pending_suites", staticmethod(self.pending_suites))
        monkeypatch.setattr(base_repair, "most_reruns", lambda: 1)

    async def branch_head(self, repo, branch):
        return self.head

    async def check_runs(self, repo, sha):
        return list(self.runs.get(sha, []))

    async def pending_suites(self, repo, sha):
        return self.queued

    async def run_attempt(self, repo, run_id):
        return self.attempts.get(run_id, 1)

    async def rerun_failed_jobs(self, repo, run_id):
        await asyncio.sleep(0.01)
        if self.refuses:
            raise CodeHostError("403: no")
        self.reran.append(run_id)
        self.attempts[run_id] = self.attempts.get(run_id, 1) + 1

    async def failed_job_log(self, repo, run_id, check):
        return "curl: (22) The requested URL returned error: 403"

    async def usual_seconds(self, repo, found=None):
        return dict(self.usual)

    async def stopped_step(self, repo, run_id, check):
        return self.step

    def checks(self, *endings, sha=None, run=7):
        """Sets the head's checks: how each ended (a word of ENDED), or None for one that still runs."""
        self.runs[sha or self.head] = [
            CheckRun(f"check-{n}", "completed" if e else "in_progress", summary="", actions_run=run, **ENDED[e])
            for n, e in enumerate(endings)
        ]


@pytest.fixture
def host(monkeypatch):
    with db.connect(autocommit=True) as conn:
        migrations.apply(conn)
    return Host(monkeypatch)


@pytest.fixture
def repo():
    name = f"Owner/base-{uuid.uuid4().hex[:8]}"
    yield name
    with db.connect(autocommit=True) as conn:
        conn.execute("DELETE FROM run_service.base_repair WHERE repo = %s", (name.lower(),))


def _rerun_shown(repo: str) -> None:
    """The time a rerun has to show has passed."""
    with db.connect(autocommit=True) as conn:
        conn.execute(
            "UPDATE run_service.base_repair SET rerun_at = now() - interval '1 hour' WHERE repo = %s", (repo.lower(),)
        )


async def test_a_failed_job_is_rerun_once_for_everyone_and_then_passes(host, repo):
    host.checks("passed", "failed")

    looks = await asyncio.gather(*(base_repair.look(repo, "main", f"g-{n}") for n in range(5)))

    assert host.reran == [7], "five tasks looked at once, and one rerun was asked for"
    assert {found.state for found in looks} == {"rerunning"}
    assert [found.reran for found in looks if found.reran] == [["check-1"]]
    # The old failure still shows for a moment, then the rerun's job runs.
    assert (await base_repair.look(repo, "main")).state == "rerunning"
    host.checks("passed", None)
    assert (await base_repair.look(repo, "main")).state == "rerunning", "the job that runs is the rerun's"
    host.checks("passed", "passed")
    assert (await base_repair.look(repo, "main")).state == "healthy"
    assert host.reran == [7] and base_repair.current(repo)["state"] == "healthy"


async def test_a_job_that_fails_again_stands_with_its_log_and_is_not_rerun(host, repo):
    host.checks("failed")
    await base_repair.look(repo, "main", "g-1")
    _rerun_shown(repo)

    assert (await base_repair.look(repo, "main", "g-2")).state == "failed"
    _rerun_shown(repo)
    assert (await base_repair.look(repo, "main", "g-2")).state == "failed"

    kept = base_repair.current(repo)
    assert host.reran == [7] and kept["goal_id"] == "g-1", "the goal that found it keeps it"
    [check] = kept["checks"]
    assert check["name"] == "check-0" and "error: 403" in check["output"]
    assert check["url"] == f"https://github.com/{repo}/actions/runs/7"


async def test_a_check_that_is_no_actions_job_or_cannot_be_rerun_fails_at_once(host, repo):
    host.checks("failed", run=None)
    assert (await base_repair.look(repo, "main")).state == "failed" and host.reran == []

    host.head, host.refuses = "c2", True
    host.checks("failed")
    assert (await base_repair.look(repo, "main")).state == "failed"


async def test_a_failure_waits_for_the_rest_of_its_run_and_a_new_commit_for_its_checks_to_start(host, repo):
    host.checks("failed", None)
    assert (await base_repair.look(repo, "main")).state == "running" and host.reran == []

    host.head, host.queued = "c2", 1
    assert (await base_repair.look(repo, "main")).state == "running", "it has no check yet, and has not passed"
    host.queued = 0
    assert (await base_repair.look(repo, "main")).state == "healthy", "the repo runs no checks"
    assert base_repair.current(repo)["commit_sha"] == "c2"


async def test_a_deploy_a_newer_run_replaced_on_the_same_commit_and_a_local_repo_are_healthy(host, repo):
    """A deploy that a newer run replaced, with that run on the same commit, is nobody's (failures.unpassed): the
    newer run says how it stands. Nothing starts, and nobody is asked."""
    host.checks("passed", "replaced", "skipped")
    host.runs[host.head].append(CheckRun("check-1", "completed", summary="", actions_run=8, ended=PASSED))
    assert (await base_repair.look(repo, "main")).state == "healthy" and host.reran == []
    assert (await base_repair.look(repo, "main")).state == "healthy" and host.reran == []
    assert (await base_repair.look("/tmp/origin.git", "main")).state == "healthy"


async def test_a_replaced_check_whose_newer_run_is_not_on_the_commit_is_started_again_once(host, repo):
    """Nothing on the base's newest commit says how the check stands: it has not run to its end there, so it counts
    as canceled (failures.unpassed). It is started again once, then goes to a person, with the host's own words."""
    host.checks("passed", "replaced")

    found = await base_repair.look(repo, "main", "g-1")
    assert found.state == "rerunning" and host.reran == [7], "started again once"
    assert [(run.name, run.stop) for run in found.started] == [("check-1", CANCELED)]
    _rerun_shown(repo)

    assert (await base_repair.look(repo, "main", "g-1")).state == "failed" and host.reran == [7], "and only once"
    [check] = base_repair.current(repo)["checks"]
    assert (check["name"], check["next"], check["cause"]) == ("check-1", "ask_person", "check_stopped")
    assert (check["stop"], check["reason"]) == (CANCELED, "Canceled by a higher priority waiting request.")


async def test_a_replaced_check_is_not_started_again_once_the_base_has_a_newer_commit(host, repo, monkeypatch):
    """Its newer run is on the newer commit, whose own checks decide at the next look."""
    host.checks("passed", "replaced")

    async def merged_meanwhile(name, run_id):
        host.head = "c2"
        return 1

    monkeypatch.setattr(code_hosts.GitHub, "run_attempt", staticmethod(merged_meanwhile))
    assert (await base_repair.look(repo, "main")).state == "running" and host.reran == []


@pytest.mark.parametrize(
    ("ending", "stop", "reason"),
    [("canceled", CANCELED, ""), ("lost", LOST_RUNNER, "The runner lost communication with the server.")],
)
async def test_a_check_that_stops_on_the_base_is_started_again_once_then_goes_to_a_person(
    host, repo, ending, stop, reason
):
    host.checks("passed", ending)

    found = await base_repair.look(repo, "main", "g-1")
    assert found.state == "rerunning" and host.reran == [7], "a stop is started again once"
    assert [run.name for run in found.started] == ["check-1"] and found.reran == []
    _rerun_shown(repo)

    assert (await base_repair.look(repo, "main", "g-1")).state == "failed" and host.reran == [7], "and only once"
    [check] = base_repair.current(repo)["checks"]
    assert (check["name"], check["whose"], check["next"], check["cause"]) == (
        "check-1",
        "outside",
        "ask_person",
        "check_stopped",
    )
    assert (check["stop"], check["reason"], check["started"]) == (stop, reason, 1)
    assert base_repair.for_fix_run(check) is False, "no fix task is started for it"


async def test_a_check_that_stops_twice_at_a_roomy_limit_is_for_a_fix_task_with_its_limit_usual_time_and_step(
    host, repo
):
    host.usual, host.step = {"check-0": 300}, "Run e2e"
    host.checks("limit")
    assert (await base_repair.look(repo, "main", "g-1")).state == "rerunning"
    _rerun_shown(repo)

    assert (await base_repair.look(repo, "main", "g-1")).state == "failed"
    [check] = base_repair.current(repo)["checks"]
    assert (check["whose"], check["next"]) == ("work", "fix_run") and base_repair.for_fix_run(check)
    assert (check["limit_seconds"], check["usual_seconds"], check["step"], check["started"]) == (
        1200,
        300,
        "Run e2e",
        1,
    )


async def test_a_check_that_stops_twice_at_a_low_limit_asks_a_person_to_raise_it(host, repo):
    host.usual = {"check-0": 900}
    host.checks("limit")
    await base_repair.look(repo, "main", "g-1")
    _rerun_shown(repo)

    assert (await base_repair.look(repo, "main", "g-1")).state == "failed"
    [check] = base_repair.current(repo)["checks"]
    assert (check["next"], check["cause"]) == ("limit_too_low", "check_limit_low") and not base_repair.for_fix_run(
        check
    )


def test_a_row_kept_before_what_of_check_said_was_kept_reads_as_a_failure():
    """Code from before this change wrote only these keys, and its row still means a failure of the code."""
    assert base_repair.for_fix_run({"name": "tests", "output": "boom", "url": ""}) is True


async def test_an_operators_rerun_of_stops_offers_no_fix_task(host, repo):
    host.checks("lost")
    await base_repair.look(repo, "main")
    _rerun_shown(repo)
    assert (await base_repair.look(repo, "main")).state == "failed"

    host.refuses = True
    with pytest.raises(base_repair.RepairError, match="Run them again on GitHub") as refused:
        await base_repair.rerun(repo)
    assert "fix task" not in str(refused.value)

    host.head = "c2"
    host.checks("lost", run=None)
    assert (await base_repair.look(repo, "main")).state == "failed"
    with pytest.raises(base_repair.RepairError, match="Run them again where they run") as not_actions:
        await base_repair.rerun(repo)
    assert "fix task" not in str(not_actions.value)


async def test_an_operator_can_rerun_what_stands_however_often_it_ran(host, repo):
    with pytest.raises(base_repair.RepairError, match="Reload the page"):
        await base_repair.rerun(repo)
    host.checks("failed")
    host.attempts[7] = 5
    assert (await base_repair.look(repo, "main")).state == "failed" and host.reran == []

    assert await base_repair.rerun(repo) == ["check-0"] and host.reran == [7]
    assert (await base_repair.look(repo, "main")).state == "rerunning"
    with pytest.raises(base_repair.RepairError):
        await base_repair.rerun(repo)

    _rerun_shown(repo)
    assert (await base_repair.look(repo, "main")).state == "failed"
    host.refuses = True
    with pytest.raises(base_repair.RepairError, match="Start a fix task instead"):
        await base_repair.rerun(repo)
    assert base_repair.current(repo)["state"] == "failed", "a refused rerun leaves the failure standing"


async def test_a_merge_starts_the_repair_of_a_failing_base_and_does_not_wait_for_it(host, repo, monkeypatch):
    """A pull request merges when main is better with it than without it: main's own checks hold no merge."""
    wait = {"minutes": 60}
    monkeypatch.setattr(activities, "merge_wait_minutes", lambda: wait["minutes"])
    run = ActivityEnvironment().run
    host.checks("failed")

    assert (await run(activities.repair_base, BaseRepairRequest(repo, "main", task_id="", goal_id="g-1"))).state == (
        "healthy"
    )
    assert host.reran == [7] and base_repair.current(repo)["state"] == "rerunning", "the repair started"

    host.refuses, host.head = True, "c2"
    host.checks("failed", run=None)
    assert (await run(activities.repair_base, BaseRepairRequest(repo, "main"))).state == "healthy"
    assert base_repair.current(repo)["state"] == "failed", "a base that stays failed holds no merge either"

    async def down(name, branch):
        raise CodeHostError("GitHub is down")

    monkeypatch.setattr(code_hosts.GitHub, "branch_head", staticmethod(down))
    assert (await run(activities.repair_base, BaseRepairRequest(repo, "main"))).state == "healthy"
    wait["minutes"] = 0
    assert (await run(activities.repair_base, BaseRepairRequest(repo, "main"))).state == "healthy"


def _merge_world(host, monkeypatch):
    """A task waiting on its own merge's checks, with what it recorded and what the event said."""
    said: list[dict] = []

    async def record(*args):
        return None

    async def nobody(task_id):
        return None

    monkeypatch.setattr(activities, "_record_rerun", record)
    monkeypatch.setattr(activities, "_who_pays", nobody)
    monkeypatch.setattr(activities, "merge_wait_minutes", lambda: 60)
    monkeypatch.setattr(activities.events, "emit", lambda kind, payload, **fields: said.append(payload))
    monkeypatch.setattr(base_repair, "most_reruns", lambda: 0)
    return said


async def test_a_check_that_already_failed_before_the_merge_is_not_the_tasks_to_fix(host, repo, monkeypatch):
    said = _merge_world(host, monkeypatch)
    parents = {"c1": "c0"}

    async def parent_of(name, sha):
        return parents.get(sha, "")

    async def newest(name, base, sha):
        return host.head

    monkeypatch.setattr(code_hosts.GitHub, "parent_of", staticmethod(parent_of))
    monkeypatch.setattr(code_hosts.GitHub, "newest_containing", staticmethod(newest))
    monkeypatch.setattr(activities, "_live", lambda name, result, skipped=(): {"deploy_check": "check-0", "live": True})
    host.checks("failed", "passed", sha="c0")
    host.checks("failed", "failed")
    request = MergeChecksRequest(repo=repo, merge_sha="c1", base="main", task_id="t-9")

    result = await ActivityEnvironment().run(activities.wait_merge_checks, request)

    assert result.state == "failed" and [check.name for check in result.failed] == ["check-1"]
    assert said[-1]["inherited"] == ["check-0"] and said[-1]["live"] is False, "the deploy it inherited is not live"
    assert base_repair.current(repo)["state"] == "failed", "the base's own repair has the rest"

    host.checks("failed", "passed")
    said.clear()
    passed = await ActivityEnvironment().run(activities.wait_merge_checks, request)
    assert passed.state == "passed" and passed.failed == [] and said[-1]["inherited"] == ["check-0"]


async def test_a_failure_judged_on_a_commit_another_task_merged_is_that_tasks_to_fix(host, repo, monkeypatch):
    _merge_world(host, monkeypatch)
    host.checks("canceled", sha="c1")
    host.head = "c2"
    host.checks("failed")

    async def newest(name, base, sha):
        return "c2"

    async def parent_of(name, sha):
        return {"c1": "c0", "c2": "c1"}.get(sha, "")

    monkeypatch.setattr(code_hosts.GitHub, "parent_of", staticmethod(parent_of))
    monkeypatch.setattr(code_hosts.GitHub, "newest_containing", staticmethod(newest))
    request = MergeChecksRequest(repo=repo, merge_sha="c1", base="main", task_id="t-9")

    mine = await ActivityEnvironment().run(activities.wait_merge_checks, request)
    assert mine.state == "failed", "nobody else merged that commit, so it is this task's"

    base_repair.watch(repo, "main", "c2", "t-other", "")
    theirs = await ActivityEnvironment().run(activities.wait_merge_checks, request)
    assert theirs.state == "passed" and theirs.failed == []


async def test_a_check_a_merge_broke_stays_that_tasks_when_another_task_merges_after_it(host, repo, monkeypatch):
    """Two tasks merge back to back and the first broke a check. Each once took the failure for the other's."""
    _merge_world(host, monkeypatch)
    host.checks("passed", sha="c0")
    host.checks("failed", sha="c1")
    host.head = "c2"
    host.checks("failed")
    base_repair.watch(repo, "main", "c2", "t-second", "")

    async def newest(name, base, sha):
        return "c2"

    async def parent_of(name, sha):
        return {"c1": "c0", "c2": "c1"}.get(sha, "")

    monkeypatch.setattr(code_hosts.GitHub, "parent_of", staticmethod(parent_of))
    monkeypatch.setattr(code_hosts.GitHub, "newest_containing", staticmethod(newest))

    first = MergeChecksRequest(repo=repo, merge_sha="c1", base="main", task_id="t-first")
    broke = await ActivityEnvironment().run(activities.wait_merge_checks, first)
    assert broke.state == "failed" and [check.name for check in broke.failed] == ["check-0"], "it broke it"

    second = MergeChecksRequest(repo=repo, merge_sha="c2", base="main", task_id="t-second")
    after = await ActivityEnvironment().run(activities.wait_merge_checks, second)
    assert after.state == "passed" and after.failed == [], "the task that merged after it inherited the failure"


async def test_a_tasks_own_merge_reruns_a_failed_job_before_any_fix_run(host, repo, monkeypatch):
    host.checks("failed")
    recorded = []

    async def record(task_id, sha, names, most, situation, next_step):
        recorded.append((task_id, names, situation))

    async def newest(repo, base, sha):
        return host.head

    async def slept(seconds):
        # The rerun passes while the task waits.
        host.checks("passed")

    async def nobody(task_id):
        return None

    monkeypatch.setattr(activities, "_record_rerun", record)
    monkeypatch.setattr(activities, "_who_pays", nobody)
    monkeypatch.setattr(activities, "merge_wait_minutes", lambda: 60)
    monkeypatch.setattr(activities, "_live", lambda repo, result, skipped=(): {})
    monkeypatch.setattr(activities.events, "emit", lambda *args, **kwargs: None)
    monkeypatch.setattr(code_hosts.GitHub, "newest_containing", staticmethod(newest))
    monkeypatch.setattr(activities.asyncio, "sleep", slept)

    result = await ActivityEnvironment().run(
        activities.wait_merge_checks, MergeChecksRequest(repo=repo, merge_sha="c1", base="main", task_id="t-9")
    )

    assert result.state == "passed" and host.reran == [7]
    assert recorded == [("t-9", ["check-0"], "base_failed")]
    assert base_repair.current(repo)["task_id"] == "t-9", "what its merge broke is its own to fix"


async def test_a_local_repos_merge_has_no_checks_to_wait_for(monkeypatch):
    """Its checks are never read, so none of them is a skipped deploy."""
    emitted = []

    async def nobody(task_id):
        return None

    monkeypatch.setattr(code_hosts.github, "is_local", lambda repo: True)
    monkeypatch.setattr(activities, "_who_pays", nobody)
    monkeypatch.setattr(activities, "_live", lambda repo, result, skipped=(): {"skipped": sorted(skipped)})
    monkeypatch.setattr(activities.events, "emit", lambda kind, body, **kwargs: emitted.append(body))

    request = MergeChecksRequest(repo="/repos/mine", merge_sha="c1", base="main", task_id="t-9")
    result = await ActivityEnvironment().run(activities.wait_merge_checks, request)

    assert result.state == "none"
    assert [body["skipped"] for body in emitted if "skipped" in body] == [[]]


async def test_an_older_merges_job_is_not_rerun_over_a_newer_commit(host, repo, monkeypatch):
    monkeypatch.setattr(activities, "merge_wait_minutes", lambda: 60)
    host.head = "c2"
    request = MergeChecksRequest(repo=repo, merge_sha="c1", base="main", task_id="t-9")

    assert await ActivityEnvironment().run(activities._rerunning_merge, request) is False
    assert host.reran == []


async def test_nothing_is_rerun_once_the_base_has_a_newer_commit(host, repo, monkeypatch):
    """A failed job may be a deploy: run again on an older commit, it would put old code over new."""
    host.checks("failed")

    async def merged_meanwhile(name, run_id):
        host.head = "c2"
        return 1

    monkeypatch.setattr(code_hosts.GitHub, "run_attempt", staticmethod(merged_meanwhile))
    assert (await base_repair.look(repo, "main")).state == "running" and host.reran == []

    host.checks("failed", run=None, sha="c2")
    assert (await base_repair.look(repo, "main")).state == "failed"
    host.head = "c3"
    with pytest.raises(base_repair.RepairError, match="newer commit"):
        await base_repair.rerun(repo)
    assert host.reran == []


# --- an outage of GitHub Actions (meta_harness/outside.py) ---


def _actions(monkeypatch, down: dict) -> None:
    from meta_harness import outside

    async def page() -> dict[str, str]:
        return {"Actions": "major_outage"} if down["now"] else {}

    monkeypatch.setattr(outside, "_status_page", page)


async def test_checks_that_fail_in_an_actions_outage_are_held_not_rerun_and_count_only_after_they_run_again(
    host, repo, monkeypatch
):
    down = {"now": True}
    _actions(monkeypatch, down)
    host.checks("passed", "failed")

    for _ in range(3):
        held = await base_repair.look(repo, "main", "g-1")
        assert held.state == "running", "not failing: nothing that failed in the outage is counted"
    assert host.reran == [], "and a rerun now would use up the one it gets"
    assert base_repair.held_by(repo) == "github_actions"
    assert base_repair.current(repo)["state"] == "running"

    # Actions is back: the failed jobs run once more, and what they say then is the first that counts.
    down["now"] = False
    again = await base_repair.look(repo, "main", "g-1")
    assert again.state == "rerunning" and host.reran == [7]
    assert base_repair.held_by(repo) == ""
    _rerun_shown(repo)
    assert (await base_repair.look(repo, "main", "g-1")).state == "failed", "failing again after the outage counts"


async def test_a_base_that_failed_before_the_outage_was_known_starts_no_fix_task_while_it_lasts(
    host, repo, monkeypatch
):
    from meta_harness.planner import base_fix

    down = {"now": False}
    _actions(monkeypatch, down)
    host.checks("failed")
    await base_repair.look(repo, "main", "g-1")
    _rerun_shown(repo)
    assert (await base_repair.look(repo, "main", "g-1")).state == "failed"
    goal = {"id": "g-1", "repos": [repo], "autonomy": "full"}
    errors: list[str] = []
    assert list(await base_fix.host_failing(goal, None, errors)) == [repo.lower()]

    down["now"] = True
    assert await base_fix.host_failing(goal, None, errors) == {}, "no fix task for what an outage may have caused"
    assert base_repair.held_by(repo) == "github_actions" and errors == []


async def test_a_pull_requests_failed_check_waits_out_an_actions_outage_and_is_rerun_after_it(host, repo, monkeypatch):
    """As the base's repair holds its failed checks (above): no fix run is paid for a failure the outage may have
    caused, and a rerun now would use up its one."""
    from meta_harness.run_service.shared import ChecksRequest

    async def no_wait(seconds):
        return None

    monkeypatch.setattr(activities.asyncio, "sleep", no_wait)
    down = {"now": True}
    _actions(monkeypatch, down)
    host.runs["c0"] = [CheckRun("console", "completed", FAILED, "", 7)]
    request = ChecksRequest(repo=repo, head_sha="c0")

    held = await ActivityEnvironment().run(activities.wait_checks, request)
    assert (held.state, held.cause, held.failed) == ("stopped", "checks_stopped_outside", []), "it waits for Actions"
    assert host.reran == []
    down["now"] = False
    again = await ActivityEnvironment().run(activities.wait_checks, request)
    assert host.reran == [7] and again.state == "failed", "once Actions is back it is rerun, and fails again"


async def test_a_check_that_stops_during_an_actions_outage_is_held_and_started_again_after_it(host, repo, monkeypatch):
    down = {"now": True}
    _actions(monkeypatch, down)
    host.checks("passed", "canceled")

    assert (await base_repair.look(repo, "main", "g-1")).state == "running", "the outage's, not the code's"
    assert host.reran == [] and base_repair.held_by(repo) == "github_actions"

    down["now"] = False
    again = await base_repair.look(repo, "main", "g-1")
    assert again.state == "rerunning" and host.reran == [7] and [r.name for r in again.started] == ["check-1"]


async def test_a_tasks_look_at_the_base_records_a_start_in_words_true_for_a_stop(host, repo, monkeypatch):
    host.checks("canceled")
    started: list[tuple] = []

    async def record(task_id, sha, runs, most, situation, next_step, retries=None):
        started.append((task_id, sha, [run.name for run in runs], situation, retries))

    monkeypatch.setattr(activities, "_record_start", record)
    found = await activities.look_at_base(repo, "main", "t-9", "g-1")

    assert found.state == "rerunning" and found.reran == []
    assert started == [("t-9", "c1", ["check-0"], "base_stopped", None)], "the base's starts are counted by GitHub"


async def test_a_merge_commits_check_that_stops_is_started_again_then_left_to_the_base_and_its_event_says_so(
    host, repo, monkeypatch
):
    from dataclasses import asdict

    import jsonschema

    from meta_harness.events import types

    emitted: list[tuple[dict, dict]] = []
    recorded: list[str] = []

    async def record(task_id, sha, runs, most, situation, next_step, retries=None):
        recorded.append(situation)

    async def newest(name, base, sha):
        return host.head

    async def slept(seconds):
        # The time a start has to show passes while the task waits; the check stops again.
        _rerun_shown(repo)

    async def nobody(task_id):
        return None

    monkeypatch.setattr(activities, "_record_start", record)
    monkeypatch.setattr(activities, "_who_pays", nobody)
    monkeypatch.setattr(activities, "merge_wait_minutes", lambda: 60)
    monkeypatch.setattr(activities, "_live", lambda name, result, skipped=(): {"deploy_check": "check-1"})
    monkeypatch.setattr(activities.events, "emit", lambda kind, payload, **fields: emitted.append((payload, fields)))
    monkeypatch.setattr(code_hosts.GitHub, "newest_containing", staticmethod(newest))
    monkeypatch.setattr(activities.asyncio, "sleep", slept)
    host.checks("passed", "lost")
    request = MergeChecksRequest(repo=repo, merge_sha="c1", base="main", task_id="t-9")

    result = await ActivityEnvironment().run(activities.wait_merge_checks, request)

    assert host.reran == [7] and recorded == ["base_stopped"], "started again once, through the base's repair"
    assert result.state == "passed" and result.failed == [], "no fix run is spent on a stop that is not the work's"
    assert result.passed == ["check-0"] and result.cause == "check_stopped"
    [stopped] = result.stopped
    assert (stopped.name, stopped.stop, stopped.started) == ("check-1", LOST_RUNNER, True)
    assert base_repair.current(repo)["state"] == "failed", "the base's repair asks a person about it"
    [(payload, fields)] = [(p, f) for p, f in emitted if "merge_sha" in p]
    assert fields["schema_version"] == 2
    assert payload["stopped"] == [asdict(stopped)] and payload["cause"] == "check_stopped"
    assert payload["live"] is False, "a deploy that stopped did not make the change live"
    [v1] = [t.json_schema for t in types.REGISTRY if t.name == "merge_checks" and t.schema_version == 1]
    [v2] = [t.json_schema for t in types.REGISTRY if t.name == "merge_checks" and t.schema_version == 2]
    jsonschema.validate(payload, v2)
    jsonschema.validate({k: v for k, v in payload.items() if k in v1["properties"]}, v1)
    assert set(payload) <= set(v2["properties"]), "v2 declares every field the writer sends"
    assert set(asdict(stopped)) == set(v2["properties"]["stopped"]["items"]["properties"])


async def test_with_base_repair_off_a_merge_commits_stop_is_listed_and_a_failure_still_goes_to_a_fix_run(
    host, repo, monkeypatch
):
    """merge_wait_minutes 0: nothing looks at the base, so a stop that is not the work's is listed and nobody is
    asked, and no fix run is sent at it. A failure there is the task's to fix, as before."""
    looked: list[str] = []

    async def look(name, base, goal_id=""):
        looked.append(name)
        return base_repair.Base(base_repair.HEALTHY)

    async def newest(name, base, sha):
        return host.head

    async def nobody(task_id):
        return None

    monkeypatch.setattr(base_repair, "look", look)
    monkeypatch.setattr(activities, "merge_wait_minutes", lambda: 0)
    monkeypatch.setattr(activities, "_who_pays", nobody)
    monkeypatch.setattr(activities, "_live", lambda name, result, skipped=(): {})
    monkeypatch.setattr(activities.events, "emit", lambda *args, **kwargs: None)
    monkeypatch.setattr(code_hosts.GitHub, "newest_containing", staticmethod(newest))
    request = MergeChecksRequest(repo=repo, merge_sha="c1", base="main", task_id="t-9")
    host.checks("passed", "lost")

    stopped = await ActivityEnvironment().run(activities.wait_merge_checks, request)

    assert stopped.state == "passed" and stopped.failed == [] and [c.name for c in stopped.stopped] == ["check-1"]
    assert stopped.cause == "check_stopped" and host.reran == []

    host.checks("passed", "failed")
    failed = await ActivityEnvironment().run(activities.wait_merge_checks, request)

    assert failed.state == "failed" and [c.name for c in failed.failed] == ["check-1"], "a failure goes to a fix run"
    assert looked == [] and host.reran == [], "nothing looks at the base or runs a check again"
    assert base_repair.current(repo) is None


async def test_a_merge_commits_replaced_check_reads_as_the_bases_repair_reads_it(host, repo, monkeypatch):
    """The merge commit is the base's newest. A check a newer run replaced, with that run on the commit too, is left
    to it: the merge passed and lists nothing. With no newer run there, the check has not run to its end on the
    commit: the merge's event lists it as a stop, canceled with the host's words, which the base's repair starts again
    (failures.unpassed). The event never calls passed what the repair then runs again."""

    async def newest(name, base, sha):
        return host.head

    async def nobody(task_id):
        return None

    monkeypatch.setattr(activities, "merge_wait_minutes", lambda: 0)
    monkeypatch.setattr(activities, "_who_pays", nobody)
    monkeypatch.setattr(activities, "_live", lambda name, result, skipped=(): {})
    monkeypatch.setattr(activities.events, "emit", lambda *args, **kwargs: None)
    monkeypatch.setattr(code_hosts.GitHub, "newest_containing", staticmethod(newest))
    request = MergeChecksRequest(repo=repo, merge_sha="c1", base="main", task_id="t-9")
    host.checks("passed", "replaced")
    host.runs["c1"].append(CheckRun("check-1", "completed", summary="", actions_run=8, ended=PASSED))

    left = await ActivityEnvironment().run(activities.wait_merge_checks, request)

    assert (left.state, left.stopped, left.failed) == ("passed", [], [])
    assert left.passed == ["check-0", "check-1"]

    host.checks("passed", "replaced")
    alone = await ActivityEnvironment().run(activities.wait_merge_checks, request)

    assert alone.state == "passed" and alone.failed == [] and alone.cause == "check_stopped"
    [stopped] = alone.stopped
    assert (stopped.name, stopped.stop) == ("check-1", CANCELED)
    assert stopped.reason == "Canceled by a higher priority waiting request."
    assert [run.name for run in (await base_repair.look(repo, "main")).started] == ["check-1"]
