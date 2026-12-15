"""The GitHub adapter says how a commit's checks stand now, when a newer workflow run took an older one's place.

GitHub lists the check runs of every workflow run on a commit, and leaves out only the older attempts of one run. A
pull request closed and reopened starts its workflows again as new runs, and the commit keeps both: pull request
#1130 (commit cd04438952, closed and reopened on 2026-12-06) listed every check of "control plane" and "zero-cost
end-to-end check" twice, once for each run. The adapter leaves out the check runs of a workflow run that a newer run of
the same workflow took the place of, one started by the same event for the same branch or tag (GitHub._standing), for
check_runs and check_details alike. The answers faked here are shaped like that commit's.
"""

import logging
from typing import Any

import pytest

from meta_harness import code_hosts
from meta_harness.code_hosts import FAILED, PASSED, CodeHostError

CONTROL_PLANE = 410513676
OLD, NEW = 47674277579, 47675144084


def _check(number: int, name: str, conclusion: str, run: int, app: str = "github-actions") -> dict:
    """A check run as GitHub lists it on a commit: a job of GitHub Actions workflow run `run`."""
    return {
        "id": number,
        "name": name,
        "head_sha": "cd04438952",
        "app": {"slug": app},
        "details_url": f"https://github.com/o/r/actions/runs/{run}/job/{number}",
        "status": "completed",
        "conclusion": conclusion,
        "started_at": "2026-12-06T16:38:52Z",
        "completed_at": "2026-12-06T16:45:00Z",
    }


BRANCH = "VL-15257-trim-slop-skill"


def _run(
    run: int, number: int, event: str = "pull_request", workflow: int = CONTROL_PLANE, branch: str = BRANCH
) -> dict:
    """A workflow run as GitHub lists it for a commit."""
    return {
        "id": run,
        "workflow_id": workflow,
        "event": event,
        "run_number": number,
        "run_attempt": 1,
        "head_branch": branch,
    }


GUARDIAN = {**_check(9, "GitGuardian Security Checks", "success", 0, app="gitguardian"), "details_url": "https://x"}
# Before the restart the control plane tests failed; the run the reopen started passed them.
REOPENED = [
    _check(146163134567, "control plane tests", "success", NEW),
    _check(146163134577, "console web app", "success", NEW),
    GUARDIAN,
    _check(146160395519, "control plane tests", "failure", OLD),
    _check(146160395478, "console web app", "success", OLD),
]
RUNS = [_run(NEW, 3037), _run(OLD, 3036)]


class GitHub:
    """GitHub's answers about one commit: its check runs and its workflow runs, or an error for the latter. asked:
    the paths read."""

    def __init__(self, checks: list[dict], runs: list[dict] | Exception) -> None:
        self.checks, self.runs = checks, runs
        self.asked: list[str] = []

    async def call(self, repo: str, permissions: dict[str, str], method: str, path: str, **kwargs: Any) -> Any:
        self.asked.append(path)
        if path.endswith("/check-runs"):
            return {"check_runs": self.checks}
        if path.endswith("/status"):
            return {"statuses": []}
        if path.endswith("/annotations"):
            return []
        assert path == "/repos/o/r/actions/runs" and permissions == code_hosts.github.READ_ACTIONS, path
        assert kwargs["params"]["head_sha"] == "cd04438952"
        if isinstance(self.runs, Exception):
            raise self.runs
        return {"workflow_runs": self.runs}


@pytest.fixture
def github(monkeypatch: pytest.MonkeyPatch):
    def start(checks: list[dict], runs: list[dict] | Exception) -> GitHub:
        host = GitHub(checks, runs)
        monkeypatch.setattr(code_hosts.GitHub, "_github", staticmethod(host.call))
        monkeypatch.setattr(code_hosts.github, "_kept_runs", {})
        return host

    return start


async def test_the_checks_of_a_run_a_newer_run_of_its_workflow_took_the_place_of_are_left_out(github) -> None:
    host = github(REOPENED, RUNS)

    runs = await code_hosts.of().check_runs("o/r", "cd04438952")
    details = await code_hosts.of().check_details("o/r", "cd04438952")

    assert [(r.name, r.ended, r.actions_run) for r in runs] == [
        ("control plane tests", PASSED, NEW),
        ("console web app", PASSED, NEW),
        ("GitGuardian Security Checks", PASSED, None),
    ]
    assert sorted((d["name"], d["conclusion"]) for d in details) == [
        ("GitGuardian Security Checks", "success"),
        ("console web app", "success"),
        ("control plane tests", "success"),
    ]
    assert host.asked.count("/repos/o/r/actions/runs") == 1, "read once, and kept for the next read of its checks"


async def test_a_check_of_a_run_not_seen_before_reads_the_workflow_runs_again(github) -> None:
    """A second restart starts a third run. Its first check run is of a run the kept list lacks, so the commit's
    workflow runs are read again, and the two older runs' checks are left out."""
    host = github(REOPENED, RUNS)
    await code_hosts.of().check_runs("o/r", "cd04438952")
    await code_hosts.of().check_runs("o/r", "cd04438952")
    assert host.asked.count("/repos/o/r/actions/runs") == 1

    third = 47676000000
    host.checks = [_check(3, "control plane tests", "failure", third), *REOPENED]
    host.runs = [_run(third, 3038), *RUNS]
    runs = await code_hosts.of().check_runs("o/r", "cd04438952")

    assert host.asked.count("/repos/o/r/actions/runs") == 2
    assert [(r.ended, r.actions_run) for r in runs if r.name == "control plane tests"] == [(FAILED, third)]


async def test_after_the_restart_button_the_commits_checks_read_as_the_new_runs_say(github) -> None:
    """The person's Restart checks button closes and reopens the pull request. Before this read, the old failure
    still stood beside the new pass, and every reader of the commit's checks saw a failure."""
    github(REOPENED, RUNS)

    state = code_hosts.checks_state(await code_hosts.of().check_runs("o/r", "cd04438952"))

    assert (state.state, state.failed) == ("passed", [])


async def test_a_run_of_the_same_workflow_started_by_another_event_stands_beside_it(github) -> None:
    push, pull = 900, 901
    checks = [_check(1, "tests", "failure", push), _check(2, "tests", "success", pull)]
    github(checks, [_run(push, 5, event="push"), _run(pull, 6)])

    runs = await code_hosts.of().check_runs("o/r", "cd04438952")

    assert sorted((r.actions_run, r.ended) for r in runs) == [(push, FAILED), (pull, PASSED)]


async def test_a_run_of_the_same_workflow_for_another_branch_or_tag_stands_beside_it(github) -> None:
    """A tag pushed on the default branch's newest commit runs the workflow again for the tag, and its deploy job is
    skipped there. The default branch's own run still says how the deploy went."""
    main, tag = 900, 901
    checks = [_check(1, "deploy", "failure", main), _check(2, "deploy", "skipped", tag)]
    github(checks, [_run(main, 5, event="push", branch="main"), _run(tag, 6, event="push", branch="v1.2.0")])

    runs = await code_hosts.of().check_runs("o/r", "cd04438952")

    assert sorted((r.actions_run, r.ended) for r in runs if r.actions_run == main) == [(main, FAILED)]
    assert {r.actions_run for r in runs} == {main, tag}


async def test_a_commit_with_one_run_of_each_workflow_makes_no_extra_read(github) -> None:
    other = 47675144110
    checks = [
        _check(1, "control plane tests", "success", NEW),
        _check(2, "zero-cost end-to-end check", "failure", other),
    ]
    host = github(checks, AssertionError("the workflow runs were read"))

    runs = await code_hosts.of().check_runs("o/r", "cd04438952")
    await code_hosts.of().check_details("o/r", "cd04438952")

    assert [r.name for r in runs] == ["control plane tests", "zero-cost end-to-end check"]
    assert "/repos/o/r/actions/runs" not in host.asked


async def test_when_the_workflow_runs_cannot_be_read_every_check_run_stands_and_a_warning_says_what_to_do(
    github, caplog
) -> None:
    github(REOPENED, CodeHostError("GitHub answered 502", status=502))

    with caplog.at_level(logging.WARNING):
        runs = await code_hosts.of().check_runs("o/r", "cd04438952")

    assert len(runs) == len(REOPENED)
    [warned] = [r for r in caplog.records if "newer runs took the place of" in r.getMessage()]
    assert warned.levelno == logging.WARNING and "check its status page" in warned.getMessage()


async def test_the_workflow_runs_on_a_commit_are_read_with_their_workflow_event_number_and_branch(github) -> None:
    github([], RUNS + [{"id": None}])

    assert await code_hosts.of().workflow_runs("o/r", "cd04438952") == [
        code_hosts.WorkflowRun(NEW, CONTROL_PLANE, "pull_request", 3037, BRANCH),
        code_hosts.WorkflowRun(OLD, CONTROL_PLANE, "pull_request", 3036, BRANCH),
    ]
