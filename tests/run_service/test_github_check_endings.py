"""The GitHub adapter says how a check ended: passed, failed or stopped, and why a stopped one stopped.

On 2026-12-14 GitHub stopped the console check of pull request #1675 at its 10-minute time limit. GitHub said so on
the job, and its conclusion was only `cancelled`. Muxxy read the stopped check as a failed one and sent a fix run
for it. The adapter reads the conclusion with what GitHub wrote on the job (its annotations), so a caller knows a
stop from a failure. The answers faked here are GitHub's own, as this repo's checks got them.

The reviewer of that work found two gaps, closed here. The adapter read one page of a job's annotations, and kept a
read that found no note of GitHub's for good: a time-limit note on a later page, or one GitHub wrote after the first
read, was read as no note. And a commit status that errored was read as failed, so it went to a fix run, though no
step of the change failed and nothing can start it again.
"""

import logging
from collections.abc import Callable
from typing import Any

import pytest

from meta_harness import code_hosts, said
from meta_harness.code_hosts import (
    CANCELED,
    ERRORED,
    FAILED,
    LOST_RUNNER,
    NEEDS_ACTION,
    NOT_STARTED,
    PASSED,
    REPLACED,
    STALE,
    STOPPED,
    TIME_LIMIT,
    CodeHostError,
)
from meta_harness.supervisor import failures

CANCELED_SAID = "The operation was canceled."
LIMIT_SAID = "The job has exceeded the maximum execution time of 10m0s"
REPLACED_SAID = "Canceling since a higher priority waiting request for control-plane-refs/pull/1670/merge exists"


def _check(number: int, name: str, conclusion: str | None, run: int = 1, **more: Any) -> dict:
    """A check run as GitHub lists it on a commit: a job of GitHub Actions workflow run `run`."""
    url = f"https://github.com/o/r/actions/runs/{run}/job/{number}"
    done = {"status": "completed", "conclusion": conclusion} if conclusion else {"status": "in_progress"}
    return {"id": number, "name": name, "app": {"slug": "github-actions"}, "details_url": url, **done, **more}


def _note(message: str, path: str = ".github") -> dict:
    """An annotation as GitHub gives it: what its runner wrote on a job is filed under .github."""
    return {"path": path, "annotation_level": "failure", "message": message}


class GitHub:
    """GitHub's answers about one commit: its check runs, its commit statuses, and the annotations of each check
    run by id, a page at a time as GitHub gives them, or an error for one that cannot be read. read: the check runs
    whose annotations were asked for, once for each page."""

    def __init__(
        self, checks: list[dict], notes: dict[int, list[dict] | Exception], statuses: list | None = None
    ) -> None:
        self.checks, self.notes, self.statuses = checks, notes, statuses or []
        self.read: list[int] = []

    async def call(self, repo: str, permissions: dict[str, str], method: str, path: str, **kwargs: Any) -> Any:
        if path.endswith("/check-runs"):
            return {"check_runs": self.checks}
        if path.endswith("/status"):
            return {"statuses": self.statuses}
        assert path.endswith("/annotations") and permissions == code_hosts.github.READ_CHECKS, path
        number = int(path.split("/")[-2])
        self.read.append(number)
        answer = self.notes.get(number, [])
        if isinstance(answer, Exception):
            raise answer
        page, size = kwargs["params"]["page"], kwargs["params"]["per_page"]
        return answer[(page - 1) * size : page * size]


# Starts a fake GitHub with a commit's check runs, their annotations by id and its commit statuses.
Start = Callable[..., GitHub]


class Clock:
    """The clock a read of notes is timed by, moved by hand."""

    def __init__(self) -> None:
        self.now = 1000.0

    def __call__(self) -> float:
        return self.now


@pytest.fixture
def clock(monkeypatch: pytest.MonkeyPatch) -> Clock:
    found = Clock()
    monkeypatch.setattr(code_hosts.github, "_clock", found)
    return found


@pytest.fixture
def github(monkeypatch: pytest.MonkeyPatch, clock: Clock) -> Start:
    monkeypatch.setattr(code_hosts.github, "_read_notes", {})

    def start(checks: list[dict], notes: dict | None = None, statuses: list | None = None) -> GitHub:
        host = GitHub(checks, notes or {}, statuses)
        monkeypatch.setattr(code_hosts.GitHub, "_github", staticmethod(host.call))
        return host

    return start


async def _ended(checks: list[dict], notes: dict | None, github: Start) -> dict[str, tuple]:
    """How each check on the commit ended, as check_runs reads it: (ended, stop, reason, limit_seconds)."""
    github(checks, notes)
    runs = await code_hosts.of().check_runs("o/r", "abc")
    return {r.name: (r.ended, r.stop, r.reason, r.limit_seconds) for r in runs}


async def test_a_canceled_check_whose_annotation_names_its_time_limit_stopped_at_that_limit(github: Start) -> None:
    ended = await _ended(
        [_check(7, "console web app", "cancelled")], {7: [_note(LIMIT_SAID), _note(CANCELED_SAID)]}, github
    )

    assert ended["console web app"] == (STOPPED, TIME_LIMIT, LIMIT_SAID, 600)


@pytest.mark.parametrize(
    "said, seconds",
    [
        ("The job running on runner GitHub Actions 5 has exceeded the maximum execution time of 360 minutes.", 21600),
        ("The job has exceeded the maximum execution time of 1h0m0s", 3600),
        ("The job has exceeded the maximum execution time of 45s", 45),
    ],
    ids=["in minutes", "an hour as a Go duration", "seconds"],
)
async def test_each_way_github_words_a_time_limit_is_read(github: Start, said: str, seconds: int) -> None:
    ended = await _ended([_check(7, "tests", "cancelled")], {7: [_note(said)]}, github)

    assert ended["tests"] == (STOPPED, TIME_LIMIT, said, seconds)


async def test_every_canceled_job_of_a_replaced_workflow_run_was_replaced_and_no_other(github: Start) -> None:
    checks = [
        _check(1, "control plane tests", "cancelled", run=40),
        # Canceled before they started: GitHub wrote nothing on them.
        _check(2, "console web app", "cancelled", run=40),
        _check(3, "sandbox", "cancelled", run=40),
        _check(4, "lint", "success", run=40),
        # Another workflow run on the same commit, canceled by a person.
        _check(5, "deploy", "cancelled", run=41),
    ]
    notes = {1: [_note(REPLACED_SAID), _note(CANCELED_SAID)], 5: [_note("The run was canceled by @someone.")]}

    ended = await _ended(checks, notes, github)

    for name in ("control plane tests", "console web app", "sandbox"):
        assert ended[name] == (STOPPED, REPLACED, REPLACED_SAID, None), name
    assert ended["lint"][0] == PASSED
    assert ended["deploy"] == (STOPPED, CANCELED, "The run was canceled by @someone.", None)


@pytest.mark.parametrize(
    "said",
    [
        "The hosted runner lost communication with the server.",
        "The self-hosted runner: build-3 lost communication with the server.",
        "The runner has received a shutdown signal. This can happen when the runner service is stopped.",
    ],
)
async def test_a_job_whose_runner_was_lost_stopped_and_did_not_fail(github: Start, said: str) -> None:
    ended = await _ended([_check(7, "tests", "failure")], {7: [_note(said)]}, github)

    assert ended["tests"] == (STOPPED, LOST_RUNNER, said, None)


@pytest.mark.parametrize(
    "conclusion, notes, ended",
    [
        ("cancelled", [_note(CANCELED_SAID)], (STOPPED, CANCELED, CANCELED_SAID, None)),
        ("cancelled", [], (STOPPED, CANCELED, "", None)),
        ("timed_out", [], (STOPPED, TIME_LIMIT, "", None)),
        ("stale", [], (STOPPED, STALE, "", None)),
        ("startup_failure", [], (STOPPED, NOT_STARTED, "", None)),
        ("action_required", [], (STOPPED, NEEDS_ACTION, "", None)),
        ("failure", [_note("Process completed with exit code 1.")], (FAILED, "", "", None)),
        ("success", [], (PASSED, "", "", None)),
        ("neutral", [], (PASSED, "", "", None)),
        ("skipped", [], (PASSED, "", "", None)),
    ],
)
async def test_each_conclusion_reads_as_how_the_check_ended(
    github: Start, conclusion: str, notes: list[dict], ended: tuple
) -> None:
    found = await _ended([_check(7, "tests", conclusion)], {7: notes}, github)

    assert found["tests"] == ended


async def test_only_a_check_that_ran_its_work_and_passed_succeeded(github: Start) -> None:
    github([_check(1, "tests", "success"), _check(2, "scan", "neutral"), _check(3, "deploy", "skipped")])

    runs = {r.name: r for r in await code_hosts.of().check_runs("o/r", "abc")}

    assert [(n, r.succeeded, r.skipped, r.neutral) for n, r in runs.items()] == [
        ("tests", True, False, False),
        ("scan", False, False, True),
        ("deploy", False, True, False),
    ]


async def test_a_note_a_step_made_on_a_file_is_not_the_runners_word(github: Start) -> None:
    ended = await _ended(
        [_check(7, "tests", "failure")],
        {7: [_note("lost communication with the server", path="tests/test_net.py")]},
        github,
    )

    assert ended["tests"] == (FAILED, "", "", None)


async def test_annotations_that_cannot_be_read_leave_the_conclusion_and_one_warning_each(
    github: Start, caplog: pytest.LogCaptureFixture
) -> None:
    checks = [_check(7, "console web app", "cancelled"), _check(8, "tests", "failure"), _check(9, "lint", "success")]
    notes = {7: CodeHostError("GitHub answered 502"), 8: CodeHostError("GitHub answered 502")}

    with caplog.at_level(logging.WARNING, logger="meta_harness.run_service"):
        ended = await _ended(checks, notes, github)

    assert ended["console web app"] == (STOPPED, CANCELED, "", None)
    assert ended["tests"] == (FAILED, "", "", None)
    assert ended["lint"][0] == PASSED
    warned = [r for r in caplog.records if r.levelno == logging.WARNING]
    assert [r.getMessage() for r in warned] == [
        "o/r: what GitHub wrote on the check console web app could not be read, so its conclusion alone says how it "
        "ended: GitHub answered 502",
        "o/r: what GitHub wrote on the check tests could not be read, so its conclusion alone says how it ended: "
        "GitHub answered 502",
    ]
    assert all(getattr(r, "problem", None) == "outside" for r in warned)


async def test_annotations_are_read_once_and_never_for_a_check_that_passed_or_still_runs(github: Start) -> None:
    checks = [
        _check(7, "console web app", "cancelled"),
        _check(8, "lint", "success"),
        _check(9, "sandbox", None),
        # Another app's check: GitHub's runner writes nothing on it.
        {**_check(10, "GitGuardian", "failure"), "app": {"slug": "gitguardian"}},
    ]
    host = github(checks, {7: [_note(LIMIT_SAID)]})

    await code_hosts.of().check_runs("o/r", "abc")
    await code_hosts.of().check_details("o/r", "abc")

    assert host.read == [7], "a completed check run never changes, so what was read of it is kept"


async def test_annotations_that_could_not_be_read_are_read_again(github: Start) -> None:
    host = github([_check(7, "tests", "cancelled")], {7: CodeHostError("GitHub answered 502")})
    assert (await code_hosts.of().check_runs("o/r", "abc"))[0].stop == CANCELED

    host.notes[7] = [_note(LIMIT_SAID)]
    assert (await code_hosts.of().check_runs("o/r", "abc"))[0].stop == TIME_LIMIT


async def test_a_commit_status_passes_fails_stops_on_an_error_or_still_runs(github: Start) -> None:
    """A status that errored is a stop: the system that posts it reported an error of its own. No GitHub Actions run
    stands behind it, so nothing starts it again, and it goes to a person (failures.of_check), never to a fix run."""
    statuses = [
        {"context": "ci/a", "state": "success"},
        {"context": "ci/b", "state": "failure", "description": "2 tests failed"},
        {"context": "ci/c", "state": "error", "description": "The build could not start"},
        {"context": "ci/d", "state": "pending"},
        {"context": "ci/e", "state": "error"},
    ]
    github([], statuses=statuses)

    runs = await code_hosts.of().check_runs("o/r", "abc")

    assert [(r.name, r.status, r.ended, r.stop, r.reason, r.actions_run) for r in runs] == [
        ("ci/a", "completed", PASSED, "", "", None),
        ("ci/b", "completed", FAILED, "", "", None),
        ("ci/c", "completed", STOPPED, ERRORED, "The build could not start", None),
        ("ci/d", "in_progress", None, "", "", None),
        ("ci/e", "completed", STOPPED, ERRORED, "", None),
    ]
    details = {c["name"]: c for c in await code_hosts.of().check_details("o/r", "abc")}
    assert [(details[n]["ended"], details[n]["stop"]) for n in ("ci/b", "ci/c")] == [(FAILED, ""), (STOPPED, ERRORED)]
    found = {r.name: r for r in runs}
    assert failures.of_check(found["ci/c"].ended, found["ci/c"].stop, startable=False) == failures.CheckFailure(
        failures.OUTSIDE, failures.ASK_PERSON, failures.CHECK_STOPPED
    )
    assert failures.of_check(found["ci/b"].ended, found["ci/b"].stop).step == failures.FIX_RUN
    assert said.stopped_line(ERRORED, found["ci/e"].reason) == (
        "Stopped before finishing: the system running it reported an error."
    )


async def test_a_time_limit_note_on_a_later_page_of_annotations_is_read(github: Start) -> None:
    """A job's steps wrote 150 notes on the repo's files before GitHub wrote its own as it stopped the job."""
    lint = [_note(f"Line too long ({n})", path="src/app.py") for n in range(150)]
    host = github([_check(7, "lint", "cancelled")], {7: [*lint, _note(LIMIT_SAID), _note(CANCELED_SAID)]})

    [run] = await code_hosts.of().check_runs("o/r", "abc")

    assert (run.ended, run.stop, run.reason, run.limit_seconds) == (STOPPED, TIME_LIMIT, LIMIT_SAID, 600)
    assert host.read == [7, 7]


async def test_a_job_with_more_notes_than_the_most_read_costs_that_many_calls_once(github: Start, clock: Clock) -> None:
    most = code_hosts.github.NOTES_PAGES_MOST
    lint = [_note(f"Line too long ({n})", path="src/app.py") for n in range(most * 100 + 1)]
    host = github([_check(7, "lint", "failure")], {7: [*lint, _note("lost communication with the server")]})

    [run] = await code_hosts.of().check_runs("o/r", "abc")
    clock.now += 10 * code_hosts.github.NO_NOTES_SECONDS
    await code_hosts.of().check_runs("o/r", "abc")

    assert run.ended == FAILED
    assert host.read == [7] * most, "a read again would read the same pages, so the cut read is kept"


async def test_a_job_read_with_no_note_of_githubs_is_read_again_after_a_short_time(github: Start, clock: Clock) -> None:
    """GitHub wrote its time-limit note after the first read. Within NO_NOTES_SECONDS the read stands, and every
    reader shares it. Past it the job is read again, under the 30-second pause of the waits for checks, so a wait's
    next read sees the note. A note once read is kept for good."""
    host = github([_check(7, "console web app", "cancelled")], {7: []})
    assert (await code_hosts.of().check_runs("o/r", "abc"))[0].stop == CANCELED

    host.notes[7] = [_note(LIMIT_SAID), _note(CANCELED_SAID)]
    clock.now += code_hosts.github.NO_NOTES_SECONDS - 1
    assert (await code_hosts.of().check_runs("o/r", "abc"))[0].stop == CANCELED
    assert host.read == [7]

    clock.now += 2
    [run] = await code_hosts.of().check_runs("o/r", "abc")
    assert (run.ended, run.stop, run.limit_seconds) == (STOPPED, TIME_LIMIT, 600)
    assert host.read == [7, 7]

    clock.now += 3600
    await code_hosts.of().check_details("o/r", "abc")
    assert host.read == [7, 7]


def test_a_read_with_no_note_stands_for_less_than_the_pause_of_the_waits_for_checks() -> None:
    from meta_harness.run_service import activities

    assert 0 < code_hosts.github.NO_NOTES_SECONDS < activities.CHECKS_POLL_SECONDS


async def test_a_pull_requests_files_are_read_from_every_page(monkeypatch: pytest.MonkeyPatch) -> None:
    files = [{"filename": f"src/f{n}.py", "status": "added", "additions": 1} for n in range(250)]
    asked: list[dict] = []

    async def call(repo: str, permissions: dict[str, str], method: str, path: str, **kwargs: Any) -> Any:
        assert path == "/repos/o/r/pulls/5/files", path
        asked.append(kwargs["params"])
        page, size = kwargs["params"]["page"], kwargs["params"]["per_page"]
        return files[(page - 1) * size : page * size]

    monkeypatch.setattr(code_hosts.GitHub, "_github", staticmethod(call))

    found = await code_hosts.of().pull_request_files("o/r", 5)

    assert [f["path"] for f in found] == [f["filename"] for f in files]
    assert [a["page"] for a in asked] == [1, 2, 3]


async def test_check_details_carries_how_each_check_ended_beside_githubs_own_word(github: Start) -> None:
    checks = [_check(7, "console web app", "cancelled"), _check(8, "deploy", "skipped"), _check(9, "sandbox", None)]
    github(checks, {7: [_note(LIMIT_SAID), _note(CANCELED_SAID)]}, [{"context": "ci/a", "state": "failure"}])

    found = {c["name"]: c for c in await code_hosts.of().check_details("o/r", "abc")}

    assert {k: found["console web app"][k] for k in ("conclusion", "ended", "stop", "reason", "limit_seconds")} == {
        "conclusion": "cancelled",
        "ended": STOPPED,
        "stop": TIME_LIMIT,
        "reason": LIMIT_SAID,
        "limit_seconds": 600,
    }
    assert (found["deploy"]["conclusion"], found["deploy"]["ended"], found["deploy"]["skipped"]) == (
        "skipped",
        PASSED,
        True,
    )
    assert (found["sandbox"]["conclusion"], found["sandbox"]["ended"]) == (None, None)
    assert (found["ci/a"]["conclusion"], found["ci/a"]["ended"]) == ("failure", FAILED)
    # check_runs reads the same check the same way.
    run = next(r for r in await code_hosts.of().check_runs("o/r", "abc") if r.name == "console web app")
    assert (run.ended, run.stop, run.reason, run.limit_seconds) == (STOPPED, TIME_LIMIT, LIMIT_SAID, 600)
