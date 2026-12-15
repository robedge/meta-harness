"""The planner watching the pull requests of tasks that ended ready or review_unresolved, without Postgres."""

from typing import Any

import pytest

from meta_harness.events.client import stable_event_id
from meta_harness.events.types import by_key
from meta_harness.planner import progress, sweep
from meta_harness.run_service import events as run_events
from meta_harness import code_hosts
from meta_harness import said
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
    PullRequest,
)
from meta_harness.tasks.client import TaskApiError
import checks_said

GOAL = "g-prs"
REPO = "davecthomas/meta-harness"


class Events:
    def __init__(self):
        self.events = []

    def emit(self, event_type, payload=None, **fields):
        self.events.append({"event_type": event_type, "payload": payload or {}, **fields})
        return fields.get("event_id", "id")


class Tasks:
    def __init__(self, *tasks):
        self.tasks = {t["id"]: dict(t) for t in tasks}
        self.moves = []

    def list(self, statuses=None, goal_id=None, limit=100):
        assert goal_id == GOAL
        return [t for t in self.tasks.values() if not statuses or t["status"] in statuses][:limit]

    def page(self, statuses=None, goal_id=None, limit=25, offset=0):
        found = self.list(statuses, goal_id, len(self.tasks))
        return {"tasks": found[offset : offset + limit], "total": len(found), "offset": offset, "limit": limit}

    def set_status(self, task_id, status, reason=None, **fields):
        self.moves.append((task_id, status, reason))
        self.tasks[task_id]["status"] = status
        return self.tasks[task_id]


@pytest.fixture(autouse=True)
def ends(monkeypatch):
    """The planner's record of the pull request ends a sweep recorded, in memory: {(task id, pull request): outcome}."""
    saved: dict[tuple[str, str], str] = {}
    monkeypatch.setattr(sweep, "_save_end", lambda task_id, pr_url, state: saved.setdefault((task_id, pr_url), state))
    monkeypatch.setattr(sweep, "_ended", lambda pulls: {t for t, url in pulls.items() if (t, url) in saved})
    return saved


def _url(number: int) -> str:
    return f"https://github.com/{REPO}/pull/{number}"


class Host:
    def __init__(self, pulls: dict[int, PullRequest], runs: dict[str, list[CheckRun]] | None = None):
        self.pulls = pulls
        self.runs = runs or {}
        self.reads = []

    async def read_pull_request(self, repo, number):
        self.reads.append((repo, number))
        if number not in self.pulls:
            raise CodeHostError("GitHub answered 404", retryable=False, status=404)
        return self.pulls[number]

    async def check_runs(self, repo, sha):
        return self.runs.get(sha, [])

    # Every pull request merges into main (_pull), whose newest commit is base, and sits on it: its checks are
    # runs["base"].
    async def branch_head(self, repo, branch):
        return "base"

    async def merge_base(self, repo, base, sha):
        return "base"


def _task(task_id: str, number: int, status: str = "ready") -> dict:
    return {
        "id": task_id,
        "goal_id": GOAL,
        "status": status,
        "pr_url": f"https://github.com/{REPO}/pull/{number}",
        "head_sha": "first",
    }


def _pull(number: int, state: str, head: str = "abc123", merge: str = "") -> PullRequest:
    return PullRequest(REPO, number, f"https://github.com/{REPO}/pull/{number}", state, head, merge, base="main")


def _run(name: str, status: str = "completed", ended: str | None = PASSED, **more: Any) -> CheckRun:
    return CheckRun(name=name, status=status, ended=ended, summary="", **more)


async def _watch(tasks, host, events=None):
    events = events or Events()
    result = sweep.SweepResult(GOAL)
    await sweep._watch_pull_requests({"id": GOAL}, tasks, events, host, result)
    return result, events


async def test_a_merged_pull_request_closes_its_task_with_the_workflows_event_id():
    tasks = Tasks(_task("t-1", 11))
    result, events = await _watch(tasks, Host({11: _pull(11, "merged", merge="m1")}))

    assert tasks.moves == [("t-1", "closed", "its pull request merged")]
    assert result.merged == ["t-1"] and not result.errors
    [event] = events.events
    assert event["event_type"] == "pull_request_merged"
    assert event["payload"] == {"pr_url": f"https://github.com/{REPO}/pull/11", "head_sha": "abc123", "merge_sha": "m1"}
    assert event["task_id"] == "t-1" and event["tags"] == {"goal_id": GOAL}
    # One fact, one event, whoever saw it: the RunTask workflow's merge activity makes the same id.
    assert event["event_id"] == run_events.stable_id("t-1", "pull_request_merged", f"https://github.com/{REPO}/pull/11")


async def test_each_pull_request_of_a_task_has_its_end_recorded_once():
    """A task reopened after its pull request merged opens a second one. Its end is a fact of its own, which the end
    of the first one must not stand for."""
    first, second = _task("t-r", 41), _task("t-r", 42)
    events = Events()
    for task, number in ((first, 41), (second, 42)):
        sweep._emit_end({"id": GOAL}, task, _pull(number, "merged", merge=f"m{number}"), events)
        sweep._emit_end({"id": GOAL}, task, _pull(number, "merged", merge=f"m{number}"), events)

    ids = [e["event_id"] for e in events.events]
    assert len(set(ids)) == 2 and ids[0] == ids[1] and ids[2] == ids[3]
    assert ids[2] == run_events.stable_id("t-r", "pull_request_merged", f"https://github.com/{REPO}/pull/42")


async def test_a_pull_request_closed_without_merging_cancels_its_task():
    tasks = Tasks(_task("t-2", 12, status="review_unresolved"))
    result, events = await _watch(tasks, Host({12: _pull(12, "closed")}))

    assert tasks.moves == [("t-2", "canceled", "its pull request was closed without merging")]
    assert result.canceled == ["t-2"]
    [event] = events.events
    assert event["event_type"] == "pull_request_closed"
    assert event["event_id"] == stable_event_id("t-2", "pull_request_closed", f"https://github.com/{REPO}/pull/12")


async def _watch_canceled(tasks, host, events):
    result = sweep.SweepResult(GOAL)
    await sweep._watch_canceled_pull_requests({"id": GOAL}, tasks, events, host, result)
    return result


async def test_a_canceled_tasks_pull_request_merged_or_closed_later_is_recorded_once_and_the_task_stays_canceled(
    ends,
):
    from meta_harness.planner import cost_facts

    class Reader(Events):
        def read(self, from_position=0, limit=500, before_position=None, **filters):
            types = filters["event_type"].split(",")
            found = [{**e, "position": n} for n, e in enumerate(self.events, 1) if e["event_type"] in types]
            return {"events": [e for e in found if e["position"] > from_position][:limit]}

    tasks = Tasks(_task("t-m", 21, "canceled"), _task("t-c", 22, "canceled"), _task("t-q", 23, "queued"))
    host = Host({21: _pull(21, "open"), 22: _pull(22, "draft"), 23: _pull(23, "merged")})
    events = Reader()
    first = await _watch_canceled(tasks, host, events)
    assert first.ended == [] and events.events == [], "still open: nothing ended yet"
    assert sorted(host.reads) == [(REPO, 21), (REPO, 22)], "only the canceled tasks' pull requests"
    recorded = cost_facts.pull_request_ends(events)
    facts = {t["id"]: cost_facts.outcome(t, cost_facts.ended(recorded, t)) for t in tasks.tasks.values()}
    assert facts["t-m"] == facts["t-c"] == "open"

    # An operator merges one by hand, and closes the other without merging.
    host.pulls[21] = _pull(21, "merged", merge="m21")
    host.pulls[22] = _pull(22, "closed")
    later = await _watch_canceled(tasks, host, events)

    assert sorted(later.ended) == ["t-c", "t-m"] and not later.errors
    by_task = {e["task_id"]: e for e in events.events}
    assert by_task["t-m"]["event_type"] == "pull_request_merged"
    assert by_task["t-m"]["event_id"] == run_events.stable_id(
        "t-m", "pull_request_merged", f"https://github.com/{REPO}/pull/21"
    )
    assert by_task["t-c"]["event_type"] == "pull_request_closed"
    assert tasks.moves == [] and tasks.tasks["t-m"]["status"] == "canceled", "the task stays canceled"
    assert ends == {("t-m", _url(21)): "merged", ("t-c", _url(22)): "closed"}
    recorded = cost_facts.pull_request_ends(events)
    assert cost_facts.outcome(tasks.tasks["t-m"], cost_facts.ended(recorded, tasks.tasks["t-m"])) == "merged"
    assert cost_facts.outcome(tasks.tasks["t-c"], cost_facts.ended(recorded, tasks.tasks["t-c"])) == "closed"

    reads = len(host.reads)
    again = await _watch_canceled(tasks, host, events)
    assert again.ended == [] and len(host.reads) == reads, "an ended pull request is not read again"


async def test_a_reopened_tasks_second_pull_request_has_its_end_recorded_beside_the_first(ends):
    """A task reopened after its pull request merged opens a second one. When that one merges, its end is recorded
    too: an end kept by task stood for it, and the second one's was dropped."""
    tasks = Tasks(_task("t-r", 51))
    host = Host({51: _pull(51, "merged", merge="m51")})
    events = Events()
    await _watch(tasks, host, events)

    # Its issue opened again: the task is made over, and its new run opens a second pull request, which merges too.
    tasks.tasks["t-r"].update(status="ready", pr_url=_url(52))
    host.pulls[52] = _pull(52, "merged", merge="m52")
    result, _ = await _watch(tasks, host, events)

    assert result.merged == ["t-r"] and tasks.tasks["t-r"]["status"] == "closed"
    assert ends == {("t-r", _url(51)): "merged", ("t-r", _url(52)): "merged"}
    assert [e["payload"]["pr_url"] for e in events.events] == [_url(51), _url(52)]


async def test_a_restarted_tasks_closed_first_and_merged_second_pull_requests_are_both_recorded(ends):
    """A person closed the task's first pull request, and the sweep recorded that end. Started over, the task opens a
    second one, is canceled with it still open, and a person merges it later. The watch of ended tasks reads the
    second one until its end is recorded: the first one's end does not stand for it."""
    tasks = Tasks(_task("t-s", 61, "review_unresolved"))
    host = Host({61: _pull(61, "closed")})
    events = Events()
    await _watch(tasks, host, events)
    assert tasks.tasks["t-s"]["status"] == "canceled"

    tasks.tasks["t-s"].update(status="canceled", pr_url=_url(62))
    host.pulls[62] = _pull(62, "open")
    first = await _watch_canceled(tasks, host, events)
    assert first.ended == [] and host.reads[-1] == (REPO, 62), "the second pull request is read"

    host.pulls[62] = _pull(62, "merged", merge="m62")
    later = await _watch_canceled(tasks, host, events)

    assert later.ended == ["t-s"] and tasks.tasks["t-s"]["status"] == "canceled"
    assert ends == {("t-s", _url(61)): "closed", ("t-s", _url(62)): "merged"}
    assert [(e["event_type"], e["payload"]["pr_url"]) for e in events.events] == [
        ("pull_request_closed", _url(61)),
        ("pull_request_merged", _url(62)),
    ]
    reads = len(host.reads)
    assert (await _watch_canceled(tasks, host, events)).ended == [] and len(host.reads) == reads, "read once ended"


async def test_a_pull_request_the_watch_ended_is_not_read_again_once_its_task_is_canceled(ends):
    tasks = Tasks(_task("t-8", 18, status="review_unresolved"))
    host = Host({18: _pull(18, "closed")})
    events = Events()
    await _watch(tasks, host, events)
    assert tasks.tasks["t-8"]["status"] == "canceled" and ends == {("t-8", _url(18)): "closed"}

    result = await _watch_canceled(tasks, host, events)
    assert result.ended == [] and host.reads == [(REPO, 18)] and len(events.events) == 1


async def test_a_canceled_task_of_no_goals_pull_request_merged_or_closed_later_is_recorded_once(ends):
    from meta_harness.planner import activity

    class AllTasks(Tasks):
        def list(self, statuses=None, goal_id=None, limit=100):
            assert goal_id is None, "tasks of no goal are found among every task"
            return [t for t in self.tasks.values() if not statuses or t["status"] in statuses][:limit]

    tasks = AllTasks(
        {**_task("t-m", 31, "canceled"), "goal_id": None},
        {**_task("t-c", 32, "canceled"), "goal_id": None},
        _task("t-g", 33, "canceled"),
    )
    host = Host({31: _pull(31, "open"), 32: _pull(32, "open"), 33: _pull(33, "merged")})
    events = Events()
    first = await sweep.follow_up_goalless(tasks, events, host)
    assert first.ended == [] and events.events == [] and not first.errors, "still open: nothing ended yet"
    assert sorted(host.reads) == [(REPO, 31), (REPO, 32)], "only the tasks of no goal: a goal's follow-up has its own"
    assert activity.pr_state(tasks.tasks["t-m"], []) == "waiting", "canceled with its pull request open"

    # An operator merges one by hand, and closes the other without merging.
    host.pulls[31] = _pull(31, "merged", merge="m31")
    host.pulls[32] = _pull(32, "closed")
    later = await sweep.follow_up_goalless(tasks, events, host)

    assert sorted(later.ended) == ["t-c", "t-m"] and not later.errors
    by_task = {e["task_id"]: e for e in events.events}
    assert by_task["t-m"]["event_type"] == "pull_request_merged" and by_task["t-m"]["tags"] == {}
    assert by_task["t-m"]["event_id"] == run_events.stable_id(
        "t-m", "pull_request_merged", f"https://github.com/{REPO}/pull/31"
    )
    assert by_task["t-c"]["event_type"] == "pull_request_closed"
    assert tasks.moves == [] and tasks.tasks["t-m"]["status"] == "canceled", "the task stays canceled"
    assert ends == {("t-m", _url(31)): "merged", ("t-c", _url(32)): "closed"}
    assert activity.pr_state(tasks.tasks["t-m"], [by_task["t-m"]]) == "merged"
    assert activity.pr_state(tasks.tasks["t-c"], [by_task["t-c"]]) == "closed"

    reads = len(host.reads)
    again = await sweep.follow_up_goalless(tasks, events, host)
    assert again.ended == [] and len(host.reads) == reads, "an ended pull request is not read again"


async def test_settled_checks_on_a_new_head_are_recorded_once_per_outcome():
    tasks = Tasks(_task("t-3", 13))
    host = Host({13: _pull(13, "open", head="h2")}, {"h2": [_run("lint"), _run("tests", ended=FAILED)]})
    events = Events()
    await _watch(tasks, host, events)
    await _watch(tasks, host, events)

    assert tasks.moves == []
    assert [e["event_type"] for e in events.events] == ["pull_request_checks", "pull_request_checks"]
    first, second = events.events
    assert first["payload"] == {"head_sha": "h2", "state": "failed", "failed": ["tests"]}
    # A repeated sweep sends the same event id, so the event service keeps one.
    assert first["event_id"] == second["event_id"] == run_events.checks_id("t-3", "h2", "failed", ["tests"])

    # A person re-runs the failed job at the same head, and it passes: a new outcome, with an id of its own.
    host.runs["h2"] = [_run("lint"), _run("tests")]
    await _watch(tasks, host, events)
    assert events.events[-1]["payload"]["state"] == "passed" and events.events[-1]["event_id"] != first["event_id"]


async def test_a_check_that_stopped_is_recorded_apart_and_never_as_a_failure_of_the_change():
    tasks = Tasks(_task("t-6", 16))
    stopped = _run("web", ended=STOPPED, stop=TIME_LIMIT, reason="10m0s", limit_seconds=600)
    host = Host({16: _pull(16, "open", head="h6")}, {"h6": [_run("lint"), stopped]})
    events = Events()
    await _watch(tasks, host, events)

    [recorded] = events.events
    assert recorded["schema_version"] == run_events.CHECKS_VERSION
    assert recorded["payload"] == {
        "head_sha": "h6",
        "state": "stopped",
        "failed": [],
        "stopped": [{"name": "web", "stop": TIME_LIMIT, "reason": "10m0s", "limit_seconds": 600}],
    }
    assert recorded["event_id"] == run_events.checks_id("t-6", "h6", "stopped", ["web"])
    assert progress.pull_request_view(None, [{**recorded, "position": 1}])["checks"]["stopped"] == ["web"]

    # With a failure of the change beside it, the failure decides, as the run's own wait decides.
    host.runs["h6"] = [_run("tests", ended=FAILED), stopped]
    await _watch(tasks, host, events)
    assert events.events[-1]["payload"] == {"head_sha": "h6", "state": "failed", "failed": ["tests"]}


async def test_a_failure_the_base_has_too_is_recorded_beside_the_pass_as_the_runs_wait_records_it():
    tasks = Tasks(_task("t-5", 15))
    failing = [_run("lint"), _run("tests", ended=FAILED)]
    host = Host({15: _pull(15, "open", head="h4")}, {"h4": failing, "base": [_run("tests", ended=FAILED)]})
    events = Events()
    await _watch(tasks, host, events)

    [recorded] = events.events
    assert recorded["payload"] == {"head_sha": "h4", "state": "passed", "failed": [], "inherited": ["tests"]}


async def test_the_sweep_records_what_checks_state_says_for_every_mix():
    """Which failed and which stopped is code_hosts.checks_state's, and whose each failure is base_failures.state_of's.
    The payload and the event id are pull_request_checks v2's, as before."""
    tasks = Tasks(_task("t-7", 17))
    stopped = _run("web", ended=STOPPED, stop=TIME_LIMIT, reason="10m0s", limit_seconds=600)
    replaced = _run("web", ended=STOPPED, stop=REPLACED, reason="Canceling since a higher priority waiting request")
    host = Host({17: _pull(17, "open", head="h7")}, {"base": [_run("tests", ended=FAILED)]})
    events = Events()

    # Every failure the base's, and a stop beside it: stopped, with the base's failure listed apart.
    host.runs["h7"] = [_run("tests", ended=FAILED), stopped]
    await _watch(tasks, host, events)
    assert events.events[-1]["payload"] == {
        "head_sha": "h7",
        "state": "stopped",
        "failed": [],
        "inherited": ["tests"],
        "stopped": [{"name": "web", "stop": TIME_LIMIT, "reason": "10m0s", "limit_seconds": 600}],
    }
    assert events.events[-1]["event_id"] == run_events.checks_id("t-7", "h7", "stopped", ["web"])

    # A replaced check whose newer run passed on the same commit is that run's: passed.
    host.runs["h7"] = [replaced, _run("web"), _run("lint")]
    await _watch(tasks, host, events)
    assert events.events[-1]["payload"] == {"head_sha": "h7", "state": "passed", "failed": []}

    # With no newer run there, it has not run to its end: a stop, canceled, in the host's own words.
    host.runs["h7"] = [replaced, _run("lint")]
    await _watch(tasks, host, events)
    assert events.events[-1]["payload"]["stopped"] == [
        {"name": "web", "stop": CANCELED, "reason": replaced.reason, "limit_seconds": None}
    ]


@pytest.mark.parametrize("runs", [[], [_run("tests", status="in_progress", ended=None)]])
async def test_pending_or_missing_checks_record_nothing_yet(runs):
    tasks = Tasks(_task("t-4", 14))
    _, events = await _watch(tasks, Host({14: _pull(14, "draft", head="h3")}, {"h3": runs}))
    assert events.events == [] and tasks.moves == []


async def test_only_tasks_with_a_github_pull_request_are_read_and_errors_are_kept():
    local = {**_task("t-5", 15), "pr_url": "file:///runs/x/pull-request.md"}
    none = {**_task("t-6", 16), "pr_url": None}
    tasks = Tasks(local, none, _task("t-7", 17))
    host = Host({})
    result, events = await _watch(tasks, host)

    assert host.reads == [(REPO, 17)]
    assert result.errors and "t-7" in result.errors[0]
    assert events.events == [] and tasks.moves == []


async def test_an_unreachable_task_api_is_an_error_not_a_crash():
    class Down(Tasks):
        def list(self, statuses=None, goal_id=None, limit=100):
            raise TaskApiError(503, "down")

    result, _ = await _watch(Down(), Host({}))
    assert result.errors


def test_the_pull_request_events_are_registered():
    registered = by_key()
    for name in ("pull_request_checks", "pull_request_merged", "pull_request_closed"):
        assert (name, 1) in registered


# --- Reading a pull request and its checks from GitHub ------------------------------------------------


@pytest.mark.parametrize(
    ("pull", "state"),
    [
        ({"state": "open", "draft": False}, "open"),
        ({"state": "open", "draft": True}, "draft"),
        ({"state": "closed", "merged": True, "merge_commit_sha": "m9"}, "merged"),
        ({"state": "closed", "merged": False}, "closed"),
    ],
)
async def test_read_pull_request_reads_its_state_and_head(monkeypatch, pull, state):
    calls = []

    async def github(repo, permissions, method, path, **kwargs):
        calls.append((permissions, method, path))
        return {**pull, "head": {"sha": "h1"}, "base": {"ref": "main"}, "html_url": f"https://github.com/{repo}/pull/5"}

    monkeypatch.setattr(code_hosts.GitHub, "_github", staticmethod(github))
    found = await code_hosts.of().read_pull_request(REPO, 5)

    assert found.state == state and found.head_sha == "h1" and found.base == "main"
    assert found.merge_sha == ("m9" if state == "merged" else "")
    assert calls == [({"pull_requests": "read"}, "GET", f"/repos/{REPO}/pulls/5")]


def test_checks_state_says_pending_until_every_check_completes():
    assert code_hosts.github.checks_state([]).state == "none"
    assert code_hosts.github.checks_state([_run("a"), _run("b", "queued", None)]).state == "pending"
    assert code_hosts.github.checks_state([_run("a"), _run("b", skipped=True)]).state == "passed"
    failed = code_hosts.github.checks_state([_run("a", ended=FAILED), _run("b", ended=STOPPED, stop=TIME_LIMIT)])
    assert (failed.state, failed.failed, failed.stopped) == ("failed", ["a"], ["b"])


# --- A commit's checks tell a stopped check from a failed one (code_hosts.checks_state) -------------------------


def test_a_failure_beside_a_stop_is_failed_and_each_is_listed_apart():
    found = code_hosts.checks_state(
        [_run("lint", ended=FAILED), _run("test", ended=STOPPED, stop=CANCELED), _run("build")], ["lint", "test"]
    )
    assert (found.state, found.failed, found.stopped, found.missing) == ("failed", ["lint"], ["test"], [])


def test_a_stop_alone_is_stopped_and_no_failure():
    found = code_hosts.checks_state([_run("lint"), _run("test", ended=STOPPED, stop=TIME_LIMIT, limit_seconds=600)])
    assert (found.state, found.failed, found.stopped) == ("stopped", [], ["test"])
    assert [(run.name, run.stop) for run in found.unpassed] == [("test", TIME_LIMIT)]


def test_a_stop_says_more_than_a_missing_required_check():
    found = code_hosts.checks_state([_run("test", ended=STOPPED, stop=LOST_RUNNER)], ["test", "deploy"])
    assert (found.state, found.stopped, found.missing) == ("stopped", ["test"], ["deploy"])


def test_a_check_a_newer_run_replaced_is_left_to_that_run():
    """The newer run of the same check on the commit says how it stands: here it passed, so nothing stopped."""
    replaced = _run("test", ended=STOPPED, stop=REPLACED, reason="Canceling since a higher priority waiting request")
    found = code_hosts.checks_state([replaced, _run("test"), _run("lint")])
    assert (found.state, found.failed, found.stopped) == ("passed", [], [])
    failed = code_hosts.checks_state([replaced, _run("test", ended=FAILED)])
    assert (failed.state, failed.failed, failed.stopped) == ("failed", ["test"], [])


def test_a_replaced_check_whose_newer_run_is_not_there_counts_as_canceled():
    """Nothing on the commit says how the check stands, so it has not run to its end there: a stop, which no person
    reads as replaced, with the host's own words kept."""
    reason = "Canceling since a higher priority waiting request for 'CI-refs/pull/5' exists"
    found = code_hosts.checks_state([_run("test", ended=STOPPED, stop=REPLACED, reason=reason), _run("lint")])
    assert (found.state, found.stopped) == ("stopped", ["test"])
    [run] = found.unpassed
    assert (run.stop, run.reason) == (CANCELED, reason)
    words = said.stop_said(run.stop, run.reason)
    assert words.startswith("canceling since") and said.STOP_WORDS[REPLACED] not in words
    assert said.stop_said(run.stop) == said.STOP_WORDS[CANCELED]


# --- The goal's issues view --------------------------------------------------------------------------


def _event(position, task_id, event_type, **payload):
    return {"position": position, "task_id": task_id, "event_type": event_type, "payload": payload}


def test_each_issue_shows_its_task_status_pull_request_state_and_checks():
    links = [
        {"ref": "github:o/r#1", "repo": "o/r", "state": "open", "task_id": "t-1", "depends_on": []},
        {"ref": "github:o/r#2", "repo": "o/r", "state": "closed", "task_id": "t-2", "depends_on": []},
        {"ref": "github:o/r#3", "repo": "o/r", "state": "open", "task_id": "t-3", "depends_on": []},
        {"ref": "github:o/r#4", "repo": "o/r", "state": "open", "task_id": None, "refused_reason": "no checks"},
    ]
    tasks = [
        {"id": "t-1", "status": "ready", "pr_url": "https://github.com/o/r/pull/9", "head_sha": "h0"},
        {"id": "t-2", "status": "closed", "pr_url": "https://github.com/o/r/pull/10", "head_sha": "h5"},
        {"id": "t-3", "status": "queued", "pr_url": None, "head_sha": None},
    ]
    recorded = [
        _event(1, "t-1", "pull_request_opened", pr_url="https://github.com/o/r/pull/9"),
        _event(2, "t-1", "pull_request_checks", head_sha="h0", state="failed", failed=["tests"]),
        _event(3, "t-1", "pull_request_checks", head_sha="h1", state="passed", failed=[], inherited=["lint"]),
        _event(4, "t-2", "pull_request_checks", head_sha="h5", state="passed", failed=[]),
        _event(5, "t-2", "pull_request_merged", pr_url="https://github.com/o/r/pull/10", head_sha="h5"),
    ]
    shown = {i["ref"]: i for i in progress.issues_progress(links, tasks, recorded)}

    first = shown["github:o/r#1"]
    assert (first["task_status"], first["pr_state"]) == ("ready", "open")
    # A check that fails on the base too is named beside the pass, as the run's wait recorded it.
    assert first["checks"] == {
        "head_sha": "h1",
        "state": "passed",
        "failed": [],
        "inherited": ["lint"],
        "stopped": [],
        "head": None,
    }
    assert shown["github:o/r#2"]["checks"]["inherited"] == []
    assert (shown["github:o/r#2"]["pr_state"], shown["github:o/r#2"]["task_status"]) == ("merged", "closed")
    assert shown["github:o/r#3"]["pr_url"] is None and shown["github:o/r#3"]["checks"] is None
    assert shown["github:o/r#4"]["task_status"] is None and shown["github:o/r#4"]["refused_reason"] == "no checks"


def test_each_issue_says_whose_words_its_pull_request_s_summary_is():
    links = [
        {"ref": "github:o/r#1", "repo": "o/r", "state": "open", "task_id": "t-1", "depends_on": []},
        {"ref": "github:o/r#2", "repo": "o/r", "state": "open", "task_id": "t-2", "depends_on": []},
        {"ref": "github:o/r#3", "repo": "o/r", "state": "open", "task_id": "t-3", "depends_on": []},
        {"ref": "github:o/r#4", "repo": "o/r", "state": "open", "task_id": None},
    ]
    pr = "https://github.com/o/r/pull/"
    tasks = [{"id": f"t-{n}", "status": "running", "pr_url": f"{pr}{n}", "head_sha": "h"} for n in (1, 2, 3)]
    recorded = [
        _event(1, "t-1", "pull_request_summary", pr_url=f"{pr}1", fix_round=0, source="run"),
        _event(2, "t-1", "pull_request_summary", pr_url=f"{pr}1", fix_round=1, source="files"),
        _event(3, "t-1", "pull_request_summary", pr_url=f"{pr}1", fix_round=2, source="run"),
        _event(4, "t-2", "pull_request_summary", pr_url=f"{pr}2", fix_round=0, source="recorded"),
    ]
    shown = {i["ref"]: i for i in progress.issues_progress(links, tasks, recorded)}

    assert (shown["github:o/r#1"]["summary_source"], shown["github:o/r#1"]["fix_summaries_written"]) == ("run", 1)
    assert (shown["github:o/r#2"]["summary_source"], shown["github:o/r#2"]["fix_summaries_written"]) == ("recorded", 0)
    assert shown["github:o/r#3"]["summary_source"] is None, "a pull request from before summaries were recorded"
    assert shown["github:o/r#4"]["summary_source"] is None and shown["github:o/r#4"]["fix_summaries_written"] == 0
    assert "pull_request_summary" in progress.PR_EVENT_TYPES


def test_an_issues_checks_say_stopped_and_replaced_from_either_version_of_the_record():
    """A Board card's checks badge reads the newest record of its pull request's checks. Version 1 knew passed, failed
    and none, and named every check that did not pass as failed. Version 2 tells a stop apart, and says when a newer
    commit holds the checks (`head`), whose own record comes once they end: the card says so in the meantime."""
    task = {"id": "t-1", "status": "running", "pr_url": "https://github.com/o/r/pull/9", "head_sha": "h2"}
    pr = task["pr_url"]
    old = _event(2, "t-1", "pull_request_checks", head_sha="h0", state="failed", failed=["tests"])
    stopped = _event(
        3, "t-1", "pull_request_checks", head_sha="h1", state="stopped", failed=[], stopped=[{"name": "web"}]
    )
    replaced = _event(4, "t-1", "pull_request_checks", head_sha="h1", state="replaced", failed=[], head="h2")
    opened = _event(1, "t-1", "pull_request_opened", pr_url=pr)

    def checks(*recorded: dict) -> dict:
        return progress.pull_request_view(task, [opened, *recorded])["checks"]

    assert checks(old) == {
        "head_sha": "h0",
        "state": "failed",
        "failed": ["tests"],
        "inherited": [],
        "stopped": [],
        "head": None,
    }
    assert (checks(old, stopped)["state"], checks(old, stopped)["stopped"]) == ("stopped", ["web"])
    found = checks(old, stopped, replaced)
    assert (found["state"], found["head_sha"], found["head"], found["stopped"]) == ("replaced", "h1", "h2", [])


def test_an_open_pull_request_with_no_recorded_checks_is_pending_and_a_closed_one_says_so():
    task = {"id": "t-1", "status": "ready", "pr_url": "https://github.com/o/r/pull/9", "head_sha": "h0"}
    pending = {"head_sha": "h0", "state": "pending", "failed": [], "inherited": [], "stopped": [], "head": None}
    assert progress.pull_request_view(task, [])["checks"] == pending
    closed = progress.pull_request_view(task, [_event(1, "t-1", "pull_request_closed", pr_url=task["pr_url"])])
    assert closed["pr_state"] == "closed" and closed["checks"] is None


@pytest.mark.parametrize("end", ["pull_request_merged", "pull_request_closed"])
def test_a_reopened_or_restarted_tasks_issue_shows_the_end_of_the_pull_request_it_holds_now(end):
    """The task's earlier pull request merged, or a person closed it, and the one its new work opened is open."""
    first, second = "https://github.com/o/r/pull/9", "https://github.com/o/r/pull/12"
    task = {"id": "t-1", "status": "running", "pr_url": second, "head_sha": "h2"}
    recorded = [
        _event(1, "t-1", "pull_request_opened", pr_url=first),
        _event(2, "t-1", end, pr_url=first),
        _event(3, "t-1", "pull_request_opened", pr_url=second),
    ]

    assert progress.pull_request_view(task, recorded)["pr_state"] == "open"
    merged = [*recorded, _event(4, "t-1", "pull_request_merged", pr_url=second)]
    assert progress.pull_request_view(task, merged)["pr_state"] == "merged"


def test_pull_request_events_are_read_for_the_tasks_page_by_page(monkeypatch):
    monkeypatch.setattr(progress, "EVENTS_PER_READ", 2)
    stored = [_event(n, "t-1", "pull_request_checks", head_sha=f"h{n}", state="passed") for n in range(1, 4)]
    reads = []

    class Reader:
        def read(self, from_position=0, limit=500, before_position=None, **filters):
            reads.append((from_position, filters))
            page = [e for e in stored if e["position"] > from_position][:limit]
            return {"events": page, "next_position": page[-1]["position"] if page else from_position}

    found = progress.pull_request_events(Reader(), ["t-1"])

    assert [e["position"] for e in found] == [1, 2, 3]
    assert reads[0][1] == {"task_id": "t-1", "event_type": ",".join(progress.PR_EVENT_TYPES)}


async def test_check_details_lists_each_check_with_its_times_and_log(monkeypatch):
    from meta_harness import code_hosts

    async def github(repo, permissions, method, path, **kwargs):
        if path.endswith("/check-runs"):
            run = {"name": "tests", "status": "completed", "conclusion": "success", "html_url": "https://x/1"}
            going = {
                "name": "Sandbox",
                "status": "in_progress",
                "conclusion": None,
                "started_at": "2026-11-18T23:35:00Z",
            }
            return {
                "check_runs": [
                    {**run, "started_at": "2026-11-18T23:35:00Z", "completed_at": "2026-11-18T23:36:47Z"},
                    going,
                ]
            }
        return {"statuses": [{"context": "scan", "state": "success", "target_url": "https://x/s"}]}

    monkeypatch.setattr(code_hosts.GitHub, "_github", staticmethod(github))

    found = await code_hosts.of().check_details("o/r", "abc")

    assert [c["name"] for c in found] == ["Sandbox", "scan", "tests"]
    assert (found[2]["seconds"], found[2]["url"]) == (107, "https://x/1")
    assert (found[0]["status"], found[0]["seconds"]) == ("in_progress", None)
    assert (found[1]["conclusion"], found[1]["url"]) == ("success", "https://x/s")


async def test_a_check_the_default_branch_skipped_is_read_where_it_last_ran(monkeypatch):
    from meta_harness import code_hosts

    def pull(sha, merged_at):
        return {"head": {"sha": sha}, "merged_at": merged_at}

    def check(name, conclusion, seconds):
        return {"name": name, **checks_said.of("completed", conclusion), "seconds": seconds}

    on = {
        "docs": [check("tests", "skipped", 0), check("sandbox", "skipped", 0)],
        "newer": [check("tests", "success", 420), check("sandbox", "skipped", 0), check("lint", "success", 5)],
        "older": [check("tests", "success", 999), check("sandbox", "success", 780)],
    }
    read = []

    async def github(repo, permissions, method, path, **kwargs):
        assert (path, kwargs["params"]["state"]) == ("/repos/o/r/pulls", "closed")
        # GitHub lists them by their last change: one closed without merging, and an older one commented on since.
        return [
            pull("shut", None),
            pull("older", "2026-12-12T01"),
            pull("docs", "2026-12-14"),
            pull("newer", "2026-12-13"),
        ]

    async def check_details(repo, ref):
        read.append(ref)
        return on[ref]

    monkeypatch.setattr(code_hosts.GitHub, "_github", staticmethod(github))
    monkeypatch.setattr(code_hosts.GitHub, "check_details", staticmethod(check_details))

    found = await code_hosts.of().ran_before_merging("o/r", {"tests", "sandbox", "gone"})
    assert {c["name"]: c["seconds"] for c in found} == {"tests": 420, "sandbox": 780}
    assert read == ["docs", "newer", "older"]
    read.clear()
    assert len(await code_hosts.of().ran_before_merging("o/r", {"tests"})) == 1 and read == ["docs", "newer"]
    read.clear()
    assert await code_hosts.of().ran_before_merging("o/r", set()) == [] and read == []


async def test_a_failed_tasks_pull_request_closed_by_hand_is_recorded_and_the_task_stays_failed(ends):
    tasks = Tasks(_task("t-f", 41, "failed"), _task("t-r", 42, "ready"))
    host = Host({41: _pull(41, "closed"), 42: _pull(42, "merged", merge="m42")})
    events = Events()

    result = await _watch_canceled(tasks, host, events)

    assert result.ended == ["t-f"] and ends == {("t-f", _url(41)): "closed"}
    assert [e["event_type"] for e in events.events] == ["pull_request_closed"]
    assert tasks.moves == [] and tasks.tasks["t-f"]["status"] == "failed", "the task stays failed"
    assert host.reads == [(REPO, 41)], "a ready task of a swept goal is the sweep's own watch's to read"


async def test_an_ended_goals_parked_tasks_end_with_their_pull_requests(ends):
    tasks = Tasks(_task("t-r", 43, "ready"), _task("t-u", 44, "review_unresolved"), _task("t-o", 45, "ready"))
    host = Host({43: _pull(43, "merged", merge="m43"), 44: _pull(44, "closed"), 45: _pull(45, "open")})
    events = Events()
    result = sweep.SweepResult(GOAL)

    await sweep._watch_canceled_pull_requests({"id": GOAL, "status": "canceled"}, tasks, events, host, result)

    assert not result.errors
    assert sorted(tasks.moves) == [
        ("t-r", "closed", "its pull request merged"),
        ("t-u", "canceled", "its pull request was closed without merging"),
    ], "no sweep watches a goal that ended, so the follow-up ends these as a sweep would"
    assert tasks.tasks["t-o"]["status"] == "ready", "still open: left as it is"
    assert ends == {("t-r", _url(43)): "merged", ("t-u", _url(44)): "closed"}


async def test_no_watch_of_the_planner_ends_a_running_task_whose_pull_request_is_closed_for_a_restart(ends):
    """The run's wait for its checks closes and reopens the pull request when the base has a workflow change its branch
    lacks (run_service/checks_again.py restart). The task is running then: its run watches the pull request, and no
    watch of the planner reads it, whatever the goal's status."""
    tasks = Tasks(_task("t-w", 46, "running"))
    host = Host({46: _pull(46, "closed")})
    events = Events()

    await _watch(tasks, host, events)
    for status in ("active", *sweep.FOLLOWED_UP_STATUSES):
        result = sweep.SweepResult(GOAL)
        await sweep._watch_canceled_pull_requests({"id": GOAL, "status": status}, tasks, events, host, result)

    assert tasks.moves == [] and tasks.tasks["t-w"]["status"] == "running"
    assert host.reads == [] and events.events == [] and ends == {}


def test_a_pull_request_waits_on_the_operator_only_when_the_task_manager_says_the_operator_has_its_task():
    from meta_harness.planner import activity

    def state(status, standing=None):
        return activity.pr_state({"status": status, "standing": standing}, [])

    yours = {"owner": "operator", "over": False}
    managers = {"owner": "supervisor", "over": False}
    over = {"owner": "planner", "over": True}
    assert (state("ready", yours), state("failed", yours)) == ("waiting", "blocked")
    assert (state("ready", managers), state("failed", managers)) == ("in_review", "in_review"), (
        "the Task Manager is merging or retrying it: nothing waits on a person"
    )
    assert (state("canceled", over), state("failed", over)) == ("left_open", "left_open"), (
        "its task is over and nobody is asked to act, which is what Needs you says too"
    )
    assert (state("ready"), state("review_unresolved")) == ("waiting", "blocked"), "not looked at yet: by its status"
    assert state("running", yours) == "in_review"
