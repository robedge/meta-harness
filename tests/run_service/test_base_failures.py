"""Which of a change's failed checks the change caused (run_service/base_failures.py), and how the run service's
readers of a pull request's checks use that answer: the wait before a review, a merge GitHub refused, and the
sentence a person reads. tests/supervisor/test_merge_waits_for_base.py holds the Task Manager's read.

A pull request whose only failed checks also failed on the base went to a fix run told to leave them alone. It
changed nothing, and the task ended review_unresolved: a run spent, and a person asked.
"""

from typing import Any

from temporalio.testing import ActivityEnvironment

from meta_harness import code_hosts, said
from meta_harness.code_hosts import CANCELED, FAILED, PASSED, STOPPED, CheckRun
from meta_harness.run_service import activities, base_failures
from meta_harness.run_service.shared import ChecksRequest, MergeRequest

REPO = "o/r"


def _run(name: str, ended: str | None = PASSED, status: str = "completed", **more: Any) -> CheckRun:
    return CheckRun(name, status, ended, "", **more)


class Host:
    """A code host with a base branch: its newest commit, where the pull request's head sits on it, and each
    commit's checks."""

    def __init__(self, runs: dict[str, list[CheckRun]], newest: str = "b1", sits_on: str = "b1"):
        self.runs = runs
        self.newest = newest
        self.sits_on = sits_on
        self.raw = {"head": {"sha": "h1"}, "base": {"ref": "main"}, "mergeable": True, "mergeable_state": "blocked"}

    async def branch_head(self, repo: str, branch: str) -> str:
        assert branch == "main"
        return self.newest

    async def merge_base(self, repo: str, base: str, sha: str) -> str:
        return self.sits_on

    async def check_runs(self, repo: str, sha: str) -> list[CheckRun]:
        return self.runs.get(sha, [])

    async def pull_request(self, repo: str, number: int) -> dict:
        return self.raw

    async def required_checks(self, repo: str, branch: str) -> list[str]:
        return []


def _on_github(monkeypatch, host: Host) -> None:
    for name in ("branch_head", "merge_base", "check_runs", "pull_request", "required_checks"):
        monkeypatch.setattr(code_hosts.GitHub, name, staticmethod(getattr(host, name)))


# --- The one answer ------------------------------------------------------------------------------------


async def test_a_failure_the_base_newest_commit_shares_is_the_bases_and_still_unfixed():
    host = Host({"b1": [_run("tests", FAILED), _run("lint")]})

    whose = await base_failures.of_head(REPO, "main", "h1", ["tests"], host=host)

    assert (whose.caused, whose.inherited, whose.unfixed) == ([], ["tests"], ["tests"])


async def test_a_failure_only_the_head_has_is_the_changes():
    host = Host({"b1": [_run("tests"), _run("lint", FAILED)]})

    whose = await base_failures.of_head(REPO, "main", "h1", ["tests", "lint"], host=host)

    assert (whose.caused, whose.inherited) == (["tests"], ["lint"])


async def test_a_failure_the_base_has_fixed_since_the_head_was_built_stays_the_bases():
    # The base's repair merged (b2 passes), and the head still sits on b1, which failed it: bringing the base in
    # clears it, and a fix run would only repeat the base's fix.
    host = Host({"b1": [_run("tests", FAILED)], "b2": [_run("tests")]}, newest="b2", sits_on="b1")

    whose = await base_failures.of_head(REPO, "main", "h1", ["tests"], host=host)

    assert (whose.caused, whose.inherited, whose.unfixed) == ([], ["tests"], [])


async def test_a_check_still_running_on_the_base_says_nothing_and_a_canceled_one_is_no_failure():
    host = Host({"b1": [_run("tests", None, status="in_progress"), _run("deploy", STOPPED, stop=CANCELED)]})

    whose = await base_failures.of_head(REPO, "main", "h1", ["tests", "deploy"], host=host)

    assert whose.caused == ["deploy", "tests"] and whose.inherited == []


async def test_with_no_base_or_a_base_that_cannot_be_read_every_failure_is_the_changes():
    class Down(Host):
        async def branch_head(self, repo: str, branch: str) -> str:
            raise code_hosts.CodeHostError("GitHub answered 502")

    assert (await base_failures.of_head(REPO, "", "h1", ["tests"], host=Host({}))).caused == ["tests"]
    assert (await base_failures.of_head(REPO, "main", "h1", ["tests"], host=Down({}))).caused == ["tests"]


# --- The wait before a review --------------------------------------------------------------------------


async def test_wait_checks_passes_a_head_whose_only_failure_fails_on_the_base_too(monkeypatch):
    host = Host({"h1": [_run("tests", FAILED), _run("lint")], "b1": [_run("tests", FAILED)]})
    _on_github(monkeypatch, host)
    emitted = []
    monkeypatch.setattr(activities.events, "emit", lambda kind, payload, **_: emitted.append((kind, payload)))

    request = ChecksRequest(repo=REPO, head_sha="h1", task_id="t-1", base="main")
    result = await ActivityEnvironment().run(activities.wait_checks, request)

    assert (result.state, result.failed, result.passed, result.inherited) == ("passed", [], ["lint"], ["tests"])
    assert emitted == [
        ("pull_request_checks", {"head_sha": "h1", "state": "passed", "failed": [], "inherited": ["tests"]})
    ]


async def test_wait_checks_still_fails_a_head_on_a_failure_of_its_own(monkeypatch):
    host = Host({"h1": [_run("tests", FAILED), _run("lint", FAILED)], "b1": [_run("lint", FAILED)]})
    _on_github(monkeypatch, host)
    monkeypatch.setattr(activities.events, "emit", lambda *a, **k: None)

    request = ChecksRequest(repo=REPO, head_sha="h1", task_id="t-1", base="main")
    result = await ActivityEnvironment().run(activities.wait_checks, request)

    assert result.state == "failed" and [f.name for f in result.failed] == ["tests"]
    assert result.inherited == ["lint"]


# --- The checks' event ---------------------------------------------------------------------------------


async def test_a_check_that_failed_then_passed_at_one_head_records_two_events(monkeypatch):
    """The id was the task and the head, so a person who re-ran a failed job at the same head got a new outcome
    the event service dropped: the task's path kept "checks failed", and what reads the checks read the old one."""
    host = Host({"h1": [_run("tests", FAILED), _run("lint")]})
    _on_github(monkeypatch, host)
    # What the event service keeps: one event for each event id.
    stored: dict[str, dict] = {}
    monkeypatch.setattr(
        activities.events, "emit", lambda kind, payload, **fields: stored.setdefault(fields["event_id"], payload)
    )
    request = ChecksRequest(repo=REPO, head_sha="h1", task_id="t-1", base="main")

    await ActivityEnvironment().run(activities.wait_checks, request)
    await ActivityEnvironment().run(activities.wait_checks, request)
    # A person re-runs the failed job at the same head, and it passes.
    host.runs["h1"] = [_run("tests"), _run("lint")]
    await ActivityEnvironment().run(activities.wait_checks, request)

    assert [p["state"] for p in stored.values()] == ["failed", "passed"], "one event for each outcome"


async def test_the_sweep_and_the_runs_wait_that_see_one_outcome_record_one_event(monkeypatch):
    from meta_harness.code_hosts import PullRequest
    from meta_harness.planner import sweep

    host = Host({"h1": [_run("tests", FAILED), _run("lint", FAILED), _run("docs")]})
    _on_github(monkeypatch, host)
    ids: list[str] = []
    monkeypatch.setattr(activities.events, "emit", lambda kind, payload, **fields: ids.append(fields["event_id"]))

    class Events:
        def emit(self, kind, payload=None, **fields):
            ids.append(fields["event_id"])

    request = ChecksRequest(repo=REPO, head_sha="h1", task_id="t-1", base="main")
    await ActivityEnvironment().run(activities.wait_checks, request)
    pull = PullRequest(REPO, 7, f"https://github.com/{REPO}/pull/7", "open", "h1", "", base="main")
    await sweep._record_checks({"id": "g-1"}, {"id": "t-1"}, pull, host, Events())

    assert len(ids) == 2 and ids[0] == ids[1], "whoever sees it first, and in whatever order it lists the failures"


async def test_a_rerun_after_a_persons_retry_at_the_same_head_records_its_own_event(monkeypatch):
    """A person's retry gives each check a re-run again, and the ledger counts it. Its event had the id of the
    re-run before the retry, so the event service dropped it."""
    from meta_harness.supervisor import ledger

    monkeypatch.setattr(ledger, "write", lambda record: None)
    ids: list[str] = []
    monkeypatch.setattr(activities.events, "emit", lambda kind, payload, **fields: ids.append(fields["event_id"]))

    for retries in (0, 0, 1):
        await activities._record_rerun("t-1", "h1", ["tests"], 2, "checks_failed", "checks_rerun", retries=retries)

    assert ids[0] == ids[1] == activities.events.stable_id("t-1", "rerun_checks", "h1"), "the id it always had"
    assert ids[2] != ids[0]


# --- A merge GitHub refused ------------------------------------------------------------------------------


async def test_a_merge_refused_for_checks_the_base_fails_too_says_so(monkeypatch):
    host = Host({"h1": [_run("tests", FAILED)], "b1": [_run("tests", FAILED)]})
    _on_github(monkeypatch, host)

    async def merge_pull_request(repo, number, head_sha, base, kind="", provenance=None):
        return "blocked", "", head_sha, "405: Required status check tests is failing"

    async def pull_request_files(repo, number):
        return [{"path": "src/app.py", "previous_path": None}]

    monkeypatch.setattr(code_hosts.GitHub, "merge_pull_request", staticmethod(merge_pull_request))
    monkeypatch.setattr(code_hosts.GitHub, "pull_request_files", staticmethod(pull_request_files))
    request = MergeRequest(
        task_id="", repo=REPO, pr_url=f"https://github.com/{REPO}/pull/7", branch="mh/t-1", base="main", head_sha="h1"
    )

    refused = await ActivityEnvironment().run(activities.merge_pr, request)

    assert (refused.state, refused.checks) == ("blocked", "inherited")


# --- What a person reads ---------------------------------------------------------------------------------


def test_the_review_status_says_the_checks_passed_apart_from_the_bases():
    apart = said.happened("reviewing", {"number": 7, "found": "inherited", "checks": ["tests"]})
    assert (
        apart
        == "The checks of pull request #7 passed, apart from checks that were already failing on the default branch."
    )
    assert said.happened("reviewing", {"number": 7, "round": 1}) == "The checks of pull request #7 passed."
