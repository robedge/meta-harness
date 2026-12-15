"""A fix round asked only for failed checks that changes nothing runs those checks once more at the same head, and
their result decides: passed, the review runs; stopped, the stop goes to its owner; failed the same way, the loop ends
with a cause of its own (supervisor/failures.py CHECKS_STILL_FAIL). A fix round asked for anything else that changes
nothing ends the loop as before, and records what it was asked for. The RunTask workflow runs against the review
loop's scripted activities; no model, gateway, GitHub or planner is called."""

import json

from temporalio.testing import ActivityEnvironment

from meta_harness import said
from meta_harness.code_hosts import FAILED, PASSED, CheckRun
from meta_harness.run_service import activities, checks_again
from meta_harness.run_service.shared import ChecksRequest, ChecksResult, StoppedCheck
from meta_harness.supervisor import explain, failures

from .test_pr_summary import OWN, _request, _summaries, host  # noqa: F401 - host is a fixture
from .test_review_activities import _checks, _remedies
from .test_review_loop import CHANGES, CLEAN, Script, env  # noqa: F401 - env is a fixture
from .test_stop_causes import Ends, _run, _task

# What says a review left findings (tests/supervisor/test_stopped_review_by_cause.py CLAIMS).
CLAIMS = ("still has findings", "left findings", "findings open", "fix rounds are used up", "review unresolved")


def _again(script: Script) -> list[tuple[str, list[str]]]:
    """Each wait for checks: its head, and the checks it was asked to run once more."""
    return [(asked.head_sha, list(asked.again)) for asked in script.checks_asked]


async def test_a_fix_for_checks_that_changes_nothing_runs_them_again_and_the_review_runs_when_they_pass(env):  # noqa: F811
    """The spec's: the fix run found nothing to change, so the checks run once more, and their pass is a pass."""
    script = Script(checks={"c0": "failed"}, checks_again={"c0": "passed"}, fix_commits=["c0"], verdicts=[CLEAN])
    world = Ends(script, {})

    ended = await _run(env, world, "again-passes")

    assert _again(script) == [("c0", []), ("c0", ["tests"])], "once more at the same head, naming the check"
    assert [run.prompt for run in script.runs] == ["task", "fix", "review"], "the review ran after the pass"
    assert len(script.bases_asked) == 1, "the base is not brought in before the checks run once more"
    assert ended.reason_kind not in ("fix_changed_nothing", failures.CHECKS_STILL_FAIL)
    # The fix round told publish the head it started from, so its summary says it changed nothing.
    assert script.publish_requests[-1].fix_round == 1 and script.publish_requests[-1].head == "c0"


async def test_checks_that_fail_the_same_way_end_the_loop_with_their_own_cause_and_no_findings(env):  # noqa: F811
    script = Script(checks={"c0": "failed"}, checks_again={"c0": "failed"}, fix_commits=["c0"])
    world = Ends(script, {})

    ended = await _run(env, world, "again-fails")

    assert (ended.status, ended.reason_kind) == ("review_unresolved", failures.CHECKS_STILL_FAIL)
    assert ended.reason_facts == {"round": 1, "checks": ["tests"], "asked": "checks", "number": 7}
    assert [run.prompt for run in script.runs] == ["task", "fix"], "no review ran, and no second fix"
    task = _task(ended)
    assert failures.review_stop(task) == failures.CHECKS_STILL_FAIL and not failures.left_findings(task)
    sentence = said.say(ended.reason, {"detail": "high"}, ended.reason_kind, ended.reason_facts).text
    assert sentence.startswith(
        "Fix round 1 of pull request #7 changed nothing, and the checks it was asked to fix still fail: tests."
    )
    assert "The fix run's answer is in the pull request's description." in sentence
    card = explain.diagnose(task)
    words = " ".join([sentence, card["summary"], card["cause"], card["fix"], ended.reason])
    assert [claim for claim in CLAIMS if claim in words.lower()] == [], words
    kinds = [status.reason_kind for status in world.statuses]
    assert "fixing_findings" not in kinds and "reviewing" not in kinds, "no status says a review has findings"


async def test_a_check_that_stops_when_run_once_more_goes_to_its_owner(env):  # noqa: F811
    stopped = ChecksResult(
        state="stopped",
        cause=failures.CHECK_STOPPED,
        stopped=[StoppedCheck("tests", "canceled", "The operation was canceled.", None, None, "", started=True)],
    )
    script = Script(checks={"c0": "failed"}, checks_again={"c0": stopped}, fix_commits=["c0"])
    world = Ends(script, {})

    ended = await _run(env, world, "again-stops")

    assert (ended.status, ended.reason_kind) == ("review_unresolved", failures.CHECK_STOPPED)
    assert ended.reason_facts["check"] == ["tests"]


async def test_a_fix_for_findings_that_changes_nothing_ends_as_before_and_says_what_it_was_asked(env):  # noqa: F811
    script = Script(verdicts=[CHANGES], fix_commits=["c0"])
    world = Ends(script, {})

    ended = await _run(env, world, "findings-nothing")

    assert (ended.status, ended.reason_kind) == ("review_unresolved", "fix_changed_nothing")
    assert ended.reason_facts == {"round": 1, "asked": "findings", "number": 7}
    assert _again(script) == [("c0", [])], "no check runs again"
    assert failures.left_findings(_task(ended)), "the review's findings stand, as before"
    sentence = said.happened(ended.reason_kind, ended.reason_facts)
    assert sentence == "Fix round 1 of pull request #7, asked to fix the review's findings, changed nothing."


def test_a_record_from_before_the_fact_reads_as_it_did():
    assert said.happened("fix_changed_nothing", {"round": 2, "number": 12}) == (
        "Fix round 2 of pull request #12 changed nothing."
    )


# --- The wait (run_service/activities.py _settle) ---


async def _wait_again(head: str = "abc1234", again: tuple[str, ...] = ("tests",)):
    request = ChecksRequest(repo="o/r", head_sha=head, task_id="t-1", again=list(again))
    return await ActivityEnvironment().run(activities.wait_checks, request)


FAILED_RUN = CheckRun("tests", "completed", FAILED, "1 failed: test_app", actions_run=7)
RERUNNING = CheckRun("tests", "in_progress", None, "", actions_run=7)
PASSED_RUN = CheckRun("tests", "completed", PASSED, "", actions_run=7)


async def test_the_wait_runs_a_named_check_once_more_although_its_re_run_is_used_and_says_why(monkeypatch):
    # Its one re-run for the task was made at this commit, before the fix run that changed nothing.
    seen = _checks(monkeypatch, [[FAILED_RUN], [RERUNNING], [FAILED_RUN]], {7: 2})
    seen["ledger"].rerun("tests")

    result = await _wait_again()

    assert seen["rerun"] == [7] and result.state == "failed" and [c.name for c in result.failed] == ["tests"]
    [remedy] = _remedies(seen)
    assert remedy["situation"] == "fix_changed_nothing"
    # The words come from one said.py kind, and the commit stays in the ledger's finding.
    assert remedy["because"] == "tests failed, and the fix run asked to fix it changed nothing"
    assert remedy["did"] == "Muxxy ran it once more, to see whether the failure repeats"
    finding = json.loads(seen["ledger"].rows[-1]["finding"])
    assert finding["commit"] == "abc1234" and finding[checks_again.ONCE_MORE] is True
    assert remedy["checks"] == ["tests"], "repo health counts it under the check's name, read as data"


async def test_a_check_run_once_more_that_passes_is_a_pass(monkeypatch):
    seen = _checks(monkeypatch, [[FAILED_RUN], [RERUNNING], [PASSED_RUN]], {7: 2})
    seen["ledger"].rerun("tests")

    result = await _wait_again()

    assert seen["rerun"] == [7] and result.state == "passed"


async def test_the_wait_runs_a_named_check_once_more_at_a_head_and_not_twice(monkeypatch):
    first = _checks(monkeypatch, [[FAILED_RUN], [RERUNNING], [FAILED_RUN]], {7: 2})
    first["ledger"].rerun("tests")
    await _wait_again()

    second = _checks(monkeypatch, [[FAILED_RUN]], {7: 3})
    second["ledger"].rows = list(first["ledger"].rows)
    result = await _wait_again()

    assert second["rerun"] == [] and result.state == "failed", "asked again at the same head, nothing runs again"


async def test_a_check_named_at_another_head_is_not_run_once_more_there(monkeypatch):
    first = _checks(monkeypatch, [[FAILED_RUN], [RERUNNING], [FAILED_RUN]], {7: 2})
    first["ledger"].rerun("tests")
    await _wait_again()

    other = CheckRun("tests", "completed", FAILED, "1 failed: test_app", actions_run=8)
    later = _checks(monkeypatch, [[other], [RERUNNING], [other]], {8: 1})
    later["ledger"].rows = list(first["ledger"].rows)
    result = await _wait_again(head="def5678", again=())

    assert later["rerun"] == [] and result.state == "failed", "the re-run for the task is used, as before"


async def test_during_an_outage_nothing_runs_once_more_and_the_stop_is_the_outages(monkeypatch):
    from meta_harness import outside

    async def page() -> dict[str, str]:
        return {"Actions": "major_outage"}

    monkeypatch.setattr(outside, "_status_page", page)
    seen = _checks(monkeypatch, [[FAILED_RUN]], {7: 2})
    seen["ledger"].rerun("tests")

    result = await _wait_again()

    assert seen["rerun"] == [] and _remedies(seen) == []
    assert (result.state, result.cause, result.system) == ("stopped", failures.CHECKS_STOPPED_OUTSIDE, "github_actions")


async def test_with_re_runs_turned_off_nothing_runs_once_more_and_the_failure_stands(monkeypatch):
    monkeypatch.setattr(activities.routing, "task_policy", lambda: {"remedies": {"rerun_checks": 0}})
    seen = _checks(monkeypatch, [[FAILED_RUN]], {7: 1})

    result = await _wait_again()

    assert seen["rerun"] == [] and result.state == "failed"


# --- The fix run's answer (run_service/activities.py _record_summary) ---


async def test_a_fix_round_that_changed_nothing_keeps_its_answer_and_says_so(host):  # noqa: F811
    host["created"] = False

    await ActivityEnvironment().run(activities.publish, _request(OWN, fix_round=1, head="c1"))

    [summary] = _summaries(host)
    assert summary["changed"] is False and summary["text"] == OWN, "the fix run's answer, marked"
    [(heading, _)] = host["added"]
    assert heading == "Fix round 1 (run-task-t-1:run-1)", "and it is in the pull request's description"


async def test_a_fix_round_that_pushed_says_it_changed_something_and_a_request_from_before_says_nothing(host):  # noqa: F811
    host["created"] = False
    await ActivityEnvironment().run(activities.publish, _request(OWN, fix_round=1, head="c0"))
    await ActivityEnvironment().run(activities.publish, _request(OWN, fix_round=2))

    pushed, old = _summaries(host)
    assert pushed["changed"] is True
    assert "changed" not in old, "a workflow from before the deploy names no head: the record is as before"


async def test_only_a_summary_that_says_changed_needs_the_second_version(host, monkeypatch):  # noqa: F811
    """An event service rolled back under a newer worker knows only the first, so only a fix round's needs the second."""
    versions: list[tuple[int, bool]] = []
    monkeypatch.setattr(
        activities.events,
        "append",
        lambda event_type, payload, **fields: versions.append((fields["schema_version"], "changed" in payload)),
    )
    await ActivityEnvironment().run(activities.publish, _request(OWN))
    host["created"] = False
    await ActivityEnvironment().run(activities.publish, _request(OWN, fix_round=1, head="c1"))
    await ActivityEnvironment().run(activities.publish, _request(OWN, fix_round=2))

    assert versions == [(1, False), (2, True), (1, False)]


def test_the_summary_event_has_a_second_version_that_adds_changed():
    from meta_harness.events.types import by_key

    first, second = by_key()[("pull_request_summary", 1)], by_key()[("pull_request_summary", 2)]
    assert "changed" not in first.json_schema["properties"]
    assert second.json_schema["properties"]["changed"] == {"type": "boolean"}
    assert {k: v for k, v in second.json_schema["properties"].items() if k != "changed"} == (
        first.json_schema["properties"]
    )


def test_a_fix_round_that_changed_nothing_is_no_contribution_to_its_repo():
    from meta_harness.planner.activity import contributed_at

    def summary(time: str, **payload: object) -> dict:
        return {"event_type": "pull_request_summary", "time_utc": time, "payload": {"fix_round": 1, **payload}}

    opened = "2026-12-14T10:00:00+00:00"
    assert contributed_at(opened, [summary("2026-12-14T11:00:00+00:00", changed=False)]) == opened
    assert contributed_at(opened, [summary("2026-12-14T11:00:00+00:00", changed=True)]) == "2026-12-14T11:00:00+00:00"
    assert contributed_at(opened, [summary("2026-12-14T11:00:00+00:00")]) == "2026-12-14T11:00:00+00:00", (
        "a record from before the mark reads as it did"
    )
