"""Starting a pull request's checks again picks up the base's workflow files.

GitHub re-runs a workflow run with the workflow files it started with. So when the base has a commit that changed a
workflow file and that the pull request's branch does not stand on, a re-run of a check's failed jobs would stop at
the limit its run started with, whatever the base says now. The wait for the pull request's checks closes and reopens
it in place of the re-run (checks_again.workflows_behind, checks_again.restart). A reopen starts only the workflows a
pull request event runs (checks_again.reopen_starts), so the restart is the re-run or start of those checks, and the
others are re-run as before. The commit keeps the old runs beside the new ones, and the code host's read of its checks
leaves the old ones out (test_github_newer_runs.py), so the fake host here answers with the new runs alone. A person's
Restart checks button records through the same function, and the Task Manager reads every restart at a head by one
rule (checks_again.restarted_at).
"""

import json
import logging
from types import SimpleNamespace

from fastapi import FastAPI
from fastapi.testclient import TestClient
from temporalio.testing import ActivityEnvironment

from meta_harness import code_hosts
from meta_harness.code_hosts import CANCELED, FAILED, PASSED, STOPPED, TIME_LIMIT, CheckRun, CodeHostError, WorkflowRun
from meta_harness.planner import restart_checks_api
from meta_harness.run_service import activities, checks_again
from meta_harness.run_service.shared import ChecksRequest
from meta_harness.supervisor import ledger, loop

from .test_review_activities import FAIL, LIMIT, PASS, RUNNING, WEB, _checks, _remedies

HEAD = "abc1234"
PULL = "https://github.com/o/r/pull/9"
# A stop that goes to a person once it was started again at its commit (failures.of_check, check_stopped).
STOP = CheckRun(WEB, "completed", STOPPED, "", actions_run=7, stop=CANCELED, reason="The run was canceled.")


async def _wait(head: str = HEAD) -> object:
    request = ChecksRequest(repo="o/r", head_sha=head, task_id="t-1", base="main", pr_url=PULL)
    return await ActivityEnvironment().run(activities.wait_checks, request)


def _behind(seen: dict, head: str = HEAD) -> None:
    """The base has a workflow commit the head's branch does not stand on, and the pull request is at head."""
    seen.update(workflows=["w2w2w2w"], holds={"w1w1w1w"}, head=head)


# --- The read: the newest commit on a branch that changed a workflow file ---


def _github(monkeypatch, listed: dict[str, list[dict]]) -> list[tuple[str, str, dict]]:
    calls: list[tuple[str, str, dict]] = []

    async def call(repo, permissions, method, path, **kwargs):
        calls.append((method, path, kwargs.get("params")))
        return listed[kwargs["params"]["path"]]

    monkeypatch.setattr(code_hosts.GitHub, "_github", staticmethod(call))
    return calls


async def test_the_newest_commit_that_changed_each_place_of_workflow_files_is_read_from_the_branch(monkeypatch):
    calls = _github(monkeypatch, {".github/workflows": [{"sha": "w1"}], ".github/actions": [{"sha": "a1"}]})

    assert await code_hosts.of().workflow_commits("o/r", "main") == ["w1", "a1"]
    assert calls == [
        ("GET", "/repos/o/r/commits", {"sha": "main", "path": ".github/workflows", "per_page": 1}),
        ("GET", "/repos/o/r/commits", {"sha": "main", "path": ".github/actions", "per_page": 1}),
    ]
    assert code_hosts.github.WORKFLOW_PATHS == (".github/workflows", ".github/actions")


async def test_a_base_that_never_changed_a_workflow_file_has_no_workflow_commit(monkeypatch):
    _github(monkeypatch, {".github/workflows": [], ".github/actions": []})
    assert await code_hosts.of().workflow_commits("o/r", "main") == []

    # One commit that changed both places is named once.
    _github(monkeypatch, {".github/workflows": [{"sha": "w1"}], ".github/actions": [{"sha": "w1"}]})
    assert await code_hosts.of().workflow_commits("o/r", "main") == ["w1"]


# --- The question: does the base have a workflow commit the branch does not stand on? ---


def _host(monkeypatch, workflows, stands_on: str = "b0", holds: set[str] = frozenset()) -> list[str]:
    asked: list[str] = []

    async def workflow_commits(repo, branch):
        asked.append("workflow_commits")
        if isinstance(workflows, Exception):
            raise workflows
        return workflows

    async def merge_base(repo, base, sha):
        asked.append("merge_base")
        return stands_on

    async def contains(repo, commit, sha):
        asked.append(f"contains {sha}")
        return commit == sha or sha in holds

    for name, fn in {"workflow_commits": workflow_commits, "merge_base": merge_base, "contains": contains}.items():
        monkeypatch.setattr(code_hosts.GitHub, name, staticmethod(fn))
    return asked


async def test_a_branch_that_stands_on_the_newest_workflow_commit_is_not_behind(monkeypatch):
    _host(monkeypatch, ["w1", "a1"], holds={"w1", "a1"})
    assert await checks_again.workflows_behind("o/r", "main", HEAD) == (False, None)


async def test_a_base_with_a_newer_workflow_commit_is_ahead_of_the_branch(monkeypatch):
    _host(monkeypatch, ["w2", "a1"], holds={"a1"})
    assert await checks_again.workflows_behind("o/r", "main", HEAD) == (True, None)


async def test_a_base_with_no_workflow_commit_asks_nothing_more(monkeypatch):
    asked = _host(monkeypatch, [])
    assert await checks_again.workflows_behind("o/r", "main", HEAD) == (False, None)
    assert asked == ["workflow_commits"]


async def test_a_read_that_fails_cannot_tell(monkeypatch):
    refused = CodeHostError("GitHub answered 502", status=502)
    _host(monkeypatch, refused)
    assert await checks_again.workflows_behind("o/r", "main", HEAD) == (None, refused)

    _host(monkeypatch, ["w2"], stands_on="")
    behind, err = await checks_again.workflows_behind("o/r", "main", HEAD)
    assert behind is None and isinstance(err, CodeHostError) and "which commit of main" in str(err)


# --- The wait: a restart in place of the re-run ---


async def test_a_stopped_check_on_a_branch_behind_the_bases_workflows_is_restarted_once_and_counts_as_its_start(
    monkeypatch,
):
    seen = _checks(monkeypatch, [[STOP], [RUNNING], [STOP]], {7: 1})
    _behind(seen)

    result = await _wait()

    assert seen["restarted"] == [9] and seen["rerun"] == [], "closed and reopened, and nothing else started"
    [row] = seen["ledger"].rows
    assert row["remedy"] == checks_again.RESTART and checks_again.restarted_at(row, HEAD)
    [restart] = _remedies(seen)
    # One said.py kind words both halves, with the host's words for the stop; the commit stays in the finding.
    assert restart["because"] == (
        f"{WEB} stopped before finishing: the run was canceled, and main has workflow changes this branch lacks"
    )
    assert (
        restart["did"] == "Muxxy closed and reopened pull request #9, so its checks start from the new workflow files"
    )
    assert restart["situation"] == "checks_stopped" and restart["checks"] == [WEB]
    # The restart was its start at this commit: the second stop goes to its owner.
    assert result.state == "stopped" and result.cause == "check_stopped" and result.stopped[0].started

    # A later wait at the same head reads the restart from the ledger: no start, and no second restart.
    seen.update(reads=0, restarted=[], rerun=[], emitted=[])
    monkeypatch.setattr(code_hosts.GitHub, "check_runs", staticmethod(_answers(seen, [[STOP]])))
    again = await _wait()
    assert again.state == "stopped" and again.stopped[0].started
    assert seen["restarted"] == [] and seen["rerun"] == [] and _remedies(seen) == []


def _answers(seen: dict, answers: list[list[CheckRun]]):
    async def check_runs(repo, sha):
        found = answers[min(seen["reads"], len(answers) - 1)]
        seen["reads"] += 1
        return found

    return check_runs


async def test_a_failed_check_is_restarted_as_its_one_re_run_for_the_task(monkeypatch):
    seen = _checks(monkeypatch, [[FAIL], [RUNNING], [FAIL]], {7: 1})
    _behind(seen)

    result = await _wait()

    assert seen["restarted"] == [9] and seen["rerun"] == []
    assert result.state == "failed" and [f.name for f in result.failed] == [WEB], "failed again: a fix run takes it"
    [restart] = _remedies(seen)
    assert restart["situation"] == "checks_failed"
    assert restart["because"] == f"{WEB} failed, and main has workflow changes this branch lacks"

    # The fix run's push: the check fails at the new commit. Its re-run for the task is used, so it goes straight to
    # a fix run, and the pull request is not closed and reopened again.
    seen.update(reads=0, restarted=[], rerun=[], emitted=[])
    _behind(seen, "c1c1c1c")
    monkeypatch.setattr(code_hosts.GitHub, "check_runs", staticmethod(_answers(seen, [[FAIL]])))
    later = await _wait("c1c1c1c")
    assert later.state == "failed" and seen["restarted"] == [] and seen["rerun"] == []


async def test_with_the_remedy_off_failed_jobs_are_re_run_as_before(monkeypatch):
    monkeypatch.setattr(activities.routing, "task_policy", lambda: {"remedies": {"restart_checks": 0}})
    for first in (STOP, FAIL):
        seen = _checks(monkeypatch, [[first], [RUNNING], [PASS]], {7: 1})
        _behind(seen)

        assert (await _wait()).state == "passed"
        assert seen["restarted"] == [] and seen["rerun"] == [7]


async def test_a_branch_that_stands_on_the_bases_workflows_re_runs_failed_jobs(monkeypatch):
    seen = _checks(monkeypatch, [[FAIL], [RUNNING], [PASS]], {7: 1})
    seen.update(workflows=["w1w1w1w"], holds={"w1w1w1w"}, head=HEAD)

    assert (await _wait()).state == "passed"
    assert seen["restarted"] == [] and seen["rerun"] == [7]
    assert [r["remedy"] for r in _remedies(seen)] == [checks_again.RERUN]


async def test_a_read_that_fails_logs_what_to_do_and_re_runs_failed_jobs(monkeypatch, caplog):
    seen = _checks(monkeypatch, [[FAIL], [RUNNING], [PASS]], {7: 1})
    seen.update(workflows=CodeHostError("GitHub answered 502", status=502), head=HEAD)

    with caplog.at_level(logging.WARNING):
        assert (await _wait()).state == "passed"

    assert seen["restarted"] == [] and seen["rerun"] == [7]
    [warned] = [r for r in caplog.records if "could not tell whether main has workflow changes" in r.getMessage()]
    assert warned.levelno == logging.WARNING and "check its status page" in warned.getMessage()


async def test_a_restart_github_refuses_re_runs_failed_jobs_instead(monkeypatch, caplog):
    seen = _checks(monkeypatch, [[FAIL], [RUNNING], [PASS]], {7: 1})
    _behind(seen)
    seen["restart_refuses"] = True

    with caplog.at_level(logging.WARNING):
        assert (await _wait()).state == "passed"

    assert seen["restarted"] == [] and seen["rerun"] == [7]
    assert seen["ledger"].rows[0]["remedy"] == checks_again.RERUN, "a restart that did not happen is not recorded"
    assert any("could not close and reopen" in r.getMessage() for r in caplog.records)


async def test_a_head_restarted_before_by_anyone_or_one_a_newer_commit_holds_is_not_restarted(monkeypatch):
    # The Task Manager restarted the checks at this head: its row keeps the head itself as its finding.
    seen = _checks(monkeypatch, [[FAIL], [RUNNING], [PASS]], {7: 1})
    _behind(seen)
    seen["ledger"].rows.append({"remedy": checks_again.RESTART, "finding": HEAD, "outcome": "started"})
    assert (await _wait()).state == "passed"
    assert seen["restarted"] == [] and seen["rerun"] == [7]

    # The pull request's head moved: closing and reopening it would start the newer commit's checks.
    seen = _checks(monkeypatch, [[FAIL], [RUNNING], [PASS]], {7: 1})
    _behind(seen, "c9c9c9c")
    assert (await _wait()).state == "passed"
    assert seen["restarted"] == [] and seen["rerun"] == [7]


async def test_a_persons_retry_gives_a_restarted_check_a_fresh_start_by_a_re_run(monkeypatch):
    seen = _checks(monkeypatch, [[STOP], [RUNNING], [PASS]], {7: 1})
    _behind(seen)
    finding = {"commit": HEAD, "rerun": [], "started": [WEB], "retries": 0}
    seen["ledger"].rows.append({"remedy": checks_again.RESTART, "finding": json.dumps(finding), "outcome": "started"})
    seen["ledger"].retries = 1

    assert (await _wait()).state == "passed"
    assert seen["restarted"] == [] and seen["rerun"] == [7], "started again, and never restarted twice at one head"


async def test_the_wait_reads_a_pull_request_closed_for_a_moment_as_open_work(monkeypatch):
    """A pull request is closed between the close and the reopen of a restart. The wait reads its head then, and the
    head is still its commit: nothing in the wait reads it as ended."""
    seen = _checks(monkeypatch, [[STOP], [RUNNING], [STOP]], {7: 1})
    _behind(seen)

    async def restart_checks(repo, number):
        seen["restarted"].append(number)
        seen["pull_state"] = "closed"

    monkeypatch.setattr(code_hosts.GitHub, "restart_checks", staticmethod(restart_checks))

    result = await _wait()

    assert seen["restarted"] == [9]
    assert result.state == "stopped" and result.cause == "check_stopped", "the checks decide, not the close"


# --- What a restart leaves on the commit, and what a reopen starts ---

LINT = "lint"
# A check of a workflow a push started (run 8), beside the pull request's (run 7).
PUSH_FAIL = CheckRun(LINT, "completed", FAILED, "1 failed", actions_run=8)
PUSH_RUNNING = CheckRun(LINT, "in_progress", None, "", actions_run=8)
PUSH_PASS = CheckRun(LINT, "completed", PASSED, "", actions_run=8)
AT_LIMIT = CheckRun(WEB, "completed", STOPPED, "", actions_run=7, stop=TIME_LIMIT, reason=LIMIT, limit_seconds=600)


async def test_after_a_restart_an_old_failure_and_a_new_pass_on_the_commit_come_to_passed_with_no_fix_run(monkeypatch):
    # Until GitHub makes the new runs, the old failure is all the commit shows; then the new run, alone.
    seen = _checks(monkeypatch, [[FAIL], [FAIL], [FAIL], [RUNNING], [PASS]], {7: 1})
    _behind(seen)

    result = await _wait()

    assert result.state == "passed" and not result.failed
    assert seen["restarted"] == [9] and seen["rerun"] == []


async def test_after_a_restart_an_old_stop_at_the_limit_and_a_new_pass_come_to_passed(monkeypatch):
    seen = _checks(monkeypatch, [[AT_LIMIT], [AT_LIMIT], [RUNNING], [PASS]], {7: 1})
    _behind(seen)
    seen["usual"] = {WEB: 300}

    result = await _wait()

    assert result.state == "passed" and not result.stopped
    assert seen["restarted"] == [9] and seen["rerun"] == []
    [restart] = _remedies(seen)
    assert restart["because"].startswith(f"{WEB} stopped at its 10-minute time limit, and main has workflow")


async def test_a_pull_request_check_is_restarted_and_a_push_check_beside_it_re_run_each_recorded_by_its_names(
    monkeypatch,
):
    seen = _checks(monkeypatch, [[FAIL, PUSH_FAIL], [RUNNING, PUSH_RUNNING], [PASS, PUSH_PASS]], {7: 1, 8: 1})
    _behind(seen)
    seen["workflow_runs"] = [WorkflowRun(7, 1, "pull_request", 4), WorkflowRun(8, 1, "push", 3)]

    assert (await _wait()).state == "passed"

    assert seen["restarted"] == [9] and seen["rerun"] == [8], "the reopen runs the pull request's; the push's re-runs"
    rows = {row["remedy"]: json.loads(row["finding"]) for row in seen["ledger"].rows}
    assert rows[checks_again.RESTART]["rerun"] == [WEB] and rows[checks_again.RERUN]["checks"] == [LINT]
    assert [r["checks"] for r in _remedies(seen)] == [[WEB], [LINT]]


async def test_only_push_checks_to_run_again_are_re_run_with_no_restart(monkeypatch):
    seen = _checks(monkeypatch, [[FAIL], [RUNNING], [PASS]], {7: 1})
    _behind(seen)
    seen["workflow_runs"] = [WorkflowRun(7, 1, "push", 1)]

    assert (await _wait()).state == "passed"
    assert seen["restarted"] == [] and seen["rerun"] == [7]
    assert [row["remedy"] for row in seen["ledger"].rows] == [checks_again.RERUN]


async def test_when_the_workflow_runs_cannot_be_read_failed_jobs_are_re_run(monkeypatch, caplog):
    seen = _checks(monkeypatch, [[FAIL], [RUNNING], [PASS]], {7: 1})
    _behind(seen)
    seen["workflow_runs"] = CodeHostError("GitHub answered 502", status=502)

    with caplog.at_level(logging.WARNING):
        assert (await _wait()).state == "passed"

    assert seen["restarted"] == [] and seen["rerun"] == [7]
    assert any("which workflows a reopen of" in r.getMessage() for r in caplog.records)


# --- One row for every restart ---


async def test_the_persons_button_and_the_wait_write_the_same_row(monkeypatch):
    seen = _checks(monkeypatch, [[STOP], [RUNNING], [PASS]], {7: 1})
    _behind(seen)
    await _wait()
    [waited] = seen["ledger"].rows

    pressed: list[dict] = []
    monkeypatch.setattr(ledger, "write", pressed.append)

    class Host:
        async def read_pull_request(self, repo, number):
            return SimpleNamespace(state="open", head_sha=HEAD)

        async def restart_checks(self, repo, number):
            return None

    async def task_pull(task_id):
        return {"id": task_id, "goal_id": "g-1", "standing": {}}, "o/r", 9

    app = FastAPI()
    events = SimpleNamespace(emit=lambda *a, **k: None)
    restart_checks_api.register(app, lambda: "dave@example.com", task_pull, events, Host())
    assert TestClient(app).post("/v1/tasks/t-1/restart-checks").status_code == 202

    [button] = pressed
    assert set(button) == set(waited)
    assert (
        (button["remedy"], button["outcome"]) == (waited["remedy"], waited["outcome"]) == ("restart_checks", "started")
    )
    assert checks_again.restart_head(button["finding"]) == checks_again.restart_head(waited["finding"]) == HEAD


def test_the_task_manager_counts_a_restart_whoever_made_it_once_per_head(monkeypatch):
    finding = json.dumps({"commit": HEAD, "rerun": [], "started": [WEB], "retries": 0})
    rows = [
        {"remedy": "restart_checks", "outcome": "started", "finding": finding},
        {"remedy": "merge", "outcome": "started", "finding": None, "situation": "merge_due", "because": ""},
    ]
    monkeypatch.setattr(loop.ledger, "read", lambda **_: rows)

    assert loop._restarted_at({"id": "t-1"}, HEAD), "the wait's restart counts for the Task Manager's once per head"
    assert not loop._restarted_at({"id": "t-1"}, "c1c1c1c")
    # The Task Manager's own row keeps the head itself, and a person's the head in its finding: both count.
    rows[0]["finding"] = HEAD
    assert loop._restarted_at({"id": "t-1"}, HEAD)
    rows[0]["outcome"] = "failed"
    assert not loop._restarted_at({"id": "t-1"}, HEAD), "a restart that could not be made counts for nothing"


# --- A check whose time limit is too low, once the base changed a workflow file ---


async def test_a_check_whose_limit_is_too_low_is_restarted_once_for_each_change_to_the_bases_workflow_files(
    monkeypatch,
):
    """A task waits for its repo's time limit (planner/check_limits.py), and the Task Manager sends it back once the
    base changed a workflow file (supervisor/rules.py check_limit_raised). Its review may still stand at the head, so
    no base comes in and no commit is made: the wait restarts the check, which reads the base's files, even though a
    restart was made at this head before. One restart for each set of workflow commits: a further stop at a limit
    still too low waits again."""
    seen = _checks(monkeypatch, [[AT_LIMIT], [AT_LIMIT], [RUNNING], [PASS]], {7: 1})
    seen["usual"] = {WEB: 480}
    # Its start at this head was the restart for the base's workflow files of then.
    finding = {"commit": HEAD, "rerun": [], "started": [WEB], "retries": 0, "workflows": "w1w1w1w"}
    seen["ledger"].rows.append({"remedy": checks_again.RESTART, "finding": json.dumps(finding), "outcome": "started"})
    _behind(seen)

    result = await _wait()

    assert result.state == "passed" and seen["restarted"] == [9] and seen["rerun"] == []
    restart = json.loads(seen["ledger"].rows[-1]["finding"])
    assert restart["workflows"] == checks_again.workflow_key(["w2w2w2w"]) and restart["started"] == [WEB]

    # It stops again at a limit still too low: no second restart for the same workflow commits.
    seen.update(reads=0, restarted=[], rerun=[], emitted=[])
    monkeypatch.setattr(code_hosts.GitHub, "check_runs", staticmethod(_answers(seen, [[AT_LIMIT]])))
    again = await _wait()
    assert again.state == "stopped" and again.cause == "check_limit_low"
    assert seen["restarted"] == [] and seen["rerun"] == [] and _remedies(seen) == []

    # A later change to the base's workflow files gets its own restart.
    seen.update(reads=0, workflows=["w3w3w3w"])
    monkeypatch.setattr(code_hosts.GitHub, "check_runs", staticmethod(_answers(seen, [[AT_LIMIT], [RUNNING], [PASS]])))
    assert (await _wait()).state == "passed" and seen["restarted"] == [9]


async def test_a_check_whose_limit_is_too_low_on_a_branch_that_has_the_bases_workflow_files_is_not_restarted(
    monkeypatch,
):
    seen = _checks(monkeypatch, [[AT_LIMIT]], {7: 1})
    seen["usual"] = {WEB: 480}
    seen["ledger"].started(HEAD, WEB)
    seen.update(workflows=["w1w1w1w"], holds={"w1w1w1w"}, head=HEAD)

    result = await _wait()

    assert result.state == "stopped" and result.cause == "check_limit_low"
    assert seen["restarted"] == [] and seen["rerun"] == []


def test_a_restart_names_the_workflow_commits_it_ran_with_and_the_task_manager_reads_them(monkeypatch):
    """The Task Manager sends a waiting task back only for workflow commits its checks have not run with
    (supervisor/loop.py _ran_with): the wait's restart at the head for them counts, and so does its own send-back."""
    key = checks_again.workflow_key(["w2w2w2w", "a1a1a1a"])
    assert key == checks_again.workflow_key(["a1a1a1a", "w2w2w2w", "w2w2w2w"]), "one value for one set of commits"
    finding = json.dumps({"commit": HEAD, "rerun": [], "started": [WEB], "retries": 0, "workflows": key})
    rows = [{"remedy": "restart_checks", "outcome": "started", "finding": finding, "situation": "checks_stopped"}]
    monkeypatch.setattr(loop.ledger, "read", lambda **_: rows)

    assert loop._ran_with("t-1", HEAD, key)
    assert not loop._ran_with("t-1", "c1c1c1c", key), "at another head the checks ran with other files"
    assert not loop._ran_with("t-1", HEAD, checks_again.workflow_key(["w3w3w3w"]))
    rows[:] = [{"remedy": "review", "outcome": "started", "finding": key, "situation": "check_limit_raised"}]
    assert loop._ran_with("t-1", "c1c1c1c", key), "sent back for them once, at any head"
    # The Task Manager's and a person's restarts name no workflow commits.
    assert checks_again.restarted_for(HEAD) == "" and checks_again.restarted_for(None) == ""


async def test_with_restarts_off_a_task_sent_back_for_a_workflow_change_waits_again_and_is_not_sent_back_twice(
    monkeypatch,
):
    """With its review standing at the head, no base comes in (test_resume.py), so the check runs again only through
    the wait's restart. With the Restart a pull request's checks setting off, the wait restarts nothing: the check
    stops at its old limit again, and the task ends on the same cause at the same head. The Task Manager sent it back
    once for those workflow commits, so it does not send it back a second time (supervisor/loop.py _ran_with)."""
    monkeypatch.setattr(activities.routing, "task_policy", lambda: {"remedies": {"restart_checks": 0}})
    seen = _checks(monkeypatch, [[AT_LIMIT]], {7: 1})
    seen["usual"] = {WEB: 480}
    seen["ledger"].started(HEAD, WEB)
    _behind(seen)
    key = checks_again.workflow_key(["w2w2w2w"])
    # The Task Manager's send-back for those commits (supervisor/rules.py check_limit_raised).
    sent = {"remedy": "review", "situation": "check_limit_raised", "finding": key, "outcome": "started"}

    result = await _wait()

    assert result.state == "stopped" and result.cause == "check_limit_low"
    assert seen["restarted"] == [] and seen["rerun"] == [] and _remedies(seen) == []
    # The ledger's rows as supervisor/ledger.py reads them, with every column.
    rows = [{"situation": "checks_stopped", "outcome": "started", **row} for row in seen["ledger"].rows]
    monkeypatch.setattr(loop.ledger, "read", lambda **_: rows)
    assert not loop._ran_with("t-1", HEAD, key), "the wait made no restart with those commits"
    monkeypatch.setattr(loop.ledger, "read", lambda **_: [*rows, sent])
    assert loop._ran_with("t-1", HEAD, key), "not sent back a second time for the same workflow commits"
