"""failures.of_check: whose a pull request's check that did not pass is, and what comes next (docs/technical-design.md,
Failures). One test for each row of its table, in its order."""

import dataclasses

import pytest

from meta_harness import check_endings as ends, said
from meta_harness.supervisor import failures
from meta_harness.supervisor.failures import CheckFailure, of_check
from meta_harness.supervisor.rules import Facts, decide

MINUTE = 60


def test_a_failed_check_the_base_fails_too_is_the_bases():
    found = of_check(ends.FAILED, on_base=True, rerun_left=True)
    assert found == CheckFailure(failures.BASE, failures.BASE_REPAIR)
    during = of_check(ends.FAILED, on_base=True, actions_down=True, rerun_left=True, again=True)
    assert during == found, "during an outage too: the base's repair holds it"


def test_a_failed_check_due_to_run_again_waits_for_github_actions_while_it_is_down():
    """A re-run during an outage starts nothing or fails as the first run did: no fix run is paid for a failure that
    may be the outage's. Its re-run for the task, or its run once more after a fix that changed nothing, waits."""
    outage = CheckFailure(failures.OUTSIDE, failures.WAIT_FOR_ACTIONS, failures.CHECKS_STOPPED_OUTSIDE)
    assert of_check(ends.FAILED, actions_down=True, rerun_left=True) == outage
    assert of_check(ends.FAILED, actions_down=True, again=True) == outage
    assert of_check(ends.FAILED, actions_down=True, rerun_left=True, again=True) == outage


def test_a_failed_check_whose_re_run_is_used_gets_a_fix_run_during_an_outage_too():
    """It failed for a reason on its re-run, before the outage."""
    assert of_check(ends.FAILED, actions_down=True) == CheckFailure(failures.WORK, failures.FIX_RUN)


def test_a_failed_check_with_its_re_run_left_is_re_run_once():
    assert of_check(ends.FAILED, rerun_left=True) == CheckFailure(failures.NOT_KNOWN, failures.RERUN)


def test_a_failed_check_past_its_re_run_is_the_works_and_gets_a_fix_run():
    assert of_check(ends.FAILED) == CheckFailure(failures.WORK, failures.FIX_RUN)


def test_a_check_a_newer_commit_holds_is_nobodys():
    for stop, moved in ((ends.REPLACED, False), (ends.TIME_LIMIT, True), (ends.CANCELED, True)):
        found = of_check(ends.STOPPED, stop, newer_commit=moved, actions_down=True, starts=1)
        assert found == CheckFailure(failures.NOBODY, failures.NOTHING), (stop, moved)


def test_a_check_stopped_while_github_actions_is_down_waits_for_it():
    for starts in (0, 1):
        found = of_check(ends.STOPPED, ends.TIME_LIMIT, actions_down=True, starts=starts)
        assert found == CheckFailure(failures.OUTSIDE, failures.WAIT_FOR_ACTIONS, failures.CHECKS_STOPPED_OUTSIDE)


def test_a_check_not_yet_started_again_at_this_commit_is_started_again():
    for stop in (ends.TIME_LIMIT, ends.CANCELED, ends.LOST_RUNNER, ""):
        found = of_check(ends.STOPPED, stop, limit_seconds=10 * MINUTE, usual_seconds=8 * MINUTE)
        assert found == CheckFailure(failures.NOT_KNOWN, failures.START_AGAIN), stop


def test_a_check_stopped_again_at_a_limit_under_twice_its_usual_time_has_a_limit_too_low():
    found = of_check(ends.STOPPED, ends.TIME_LIMIT, starts=1, limit_seconds=600, usual_seconds=480)
    assert found == CheckFailure(failures.SETTING, failures.LIMIT_TOO_LOW, failures.CHECK_LIMIT_LOW)
    one_under = of_check(ends.STOPPED, ends.TIME_LIMIT, starts=1, limit_seconds=1199, usual_seconds=600)
    assert one_under.cause == failures.CHECK_LIMIT_LOW


def test_a_check_stopped_again_at_twice_its_usual_time_or_more_is_the_works():
    for limit in (20 * MINUTE, 30 * MINUTE):
        found = of_check(ends.STOPPED, ends.TIME_LIMIT, starts=1, limit_seconds=limit, usual_seconds=600)
        assert found == CheckFailure(failures.WORK, failures.FIX_RUN), limit


def test_exactly_twice_its_usual_time_is_the_works():
    """A limit of 20 minutes on a check that usually takes 10 leaves room enough: the change runs too long."""
    found = of_check(ends.STOPPED, ends.TIME_LIMIT, starts=1, limit_seconds=20 * MINUTE, usual_seconds=600)
    assert found.whose == failures.WORK and found.step == failures.FIX_RUN


def test_a_check_stopped_again_at_its_limit_with_no_usual_time_asks_a_person_and_sends_no_fix_run():
    for limit, usual in ((600, None), (None, 300), (600, 0)):
        found = of_check(ends.STOPPED, ends.TIME_LIMIT, starts=1, limit_seconds=limit, usual_seconds=usual)
        assert found == CheckFailure(failures.NOT_KNOWN, failures.ASK_PERSON, failures.CHECK_LIMIT_UNKNOWN)


def test_a_check_stopped_again_for_another_reason_asks_a_person():
    stops = (ends.CANCELED, ends.LOST_RUNNER, ends.STALE, ends.NOT_STARTED, ends.NEEDS_ACTION, ends.ERRORED, "")
    for stop in stops:
        found = of_check(ends.STOPPED, stop, starts=1)
        assert found == CheckFailure(failures.OUTSIDE, failures.ASK_PERSON, failures.CHECK_STOPPED), stop


def test_a_check_that_cannot_be_started_goes_to_its_stopped_again_row():
    found = of_check(ends.STOPPED, ends.TIME_LIMIT, startable=False, limit_seconds=600, usual_seconds=480)
    assert found.cause == failures.CHECK_LIMIT_LOW
    assert of_check(ends.STOPPED, ends.CANCELED, startable=False).cause == failures.CHECK_STOPPED
    # A commit status that errored: no GitHub Actions run stands behind it, so a person is asked at once.
    errored = of_check(ends.STOPPED, ends.ERRORED, startable=False)
    assert errored == CheckFailure(failures.OUTSIDE, failures.ASK_PERSON, failures.CHECK_STOPPED)


def test_every_cause_it_records_is_one_the_task_manager_knows():
    for cause in failures.CHECK_CAUSES:
        assert cause in failures.CAUSES, cause
    assert failures.CAUSES[failures.CHECKS_STOPPED_OUTSIDE].system == "github_actions"
    # A stop during an outage waits for GitHub Actions, and a limit that is too low waits for the repo's limit.
    waited = {failures.CHECKS_STOPPED_OUTSIDE, failures.CHECK_LIMIT_LOW}
    assert set(failures.CHECK_ASKS) == set(failures.CHECK_CAUSES) - waited


def test_a_limit_and_a_usual_time_are_said_in_minutes():
    assert said.duration(600, before_noun=True) == "10-minute"
    assert said.duration(480) == "8 minutes"
    assert said.duration(60) == "1 minute"
    assert said.duration(45) == "45 seconds"


def test_why_a_check_stopped_reads_inside_a_sentence():
    assert said.stop_said(ends.CANCELED, "The operation was canceled.") == "the operation was canceled"
    assert said.stop_said(ends.LOST_RUNNER, "GitHub lost the runner.") == "GitHub lost the runner"
    assert said.stop_said(ends.NOT_STARTED) == "it never started"
    assert said.stop_said(ends.ERRORED) == "the system running it reported an error"
    assert said.stop_said("") == ""


# --- What several checks come to together (failures.of_checks), in its order ---

AGAIN = CheckFailure(failures.NOT_KNOWN, failures.START_AGAIN)
RERUN = CheckFailure(failures.NOT_KNOWN, failures.RERUN)
WORK = CheckFailure(failures.WORK, failures.FIX_RUN)
OUTAGE = CheckFailure(failures.OUTSIDE, failures.WAIT_FOR_ACTIONS, failures.CHECKS_STOPPED_OUTSIDE)
LOW = CheckFailure(failures.SETTING, failures.LIMIT_TOO_LOW, failures.CHECK_LIMIT_LOW)
UNKNOWN = CheckFailure(failures.NOT_KNOWN, failures.ASK_PERSON, failures.CHECK_LIMIT_UNKNOWN)
STOPPED = CheckFailure(failures.OUTSIDE, failures.ASK_PERSON, failures.CHECK_STOPPED)
NEWER = CheckFailure(failures.NOBODY, failures.NOTHING)
BASE = CheckFailure(failures.BASE, failures.BASE_REPAIR)


@pytest.mark.parametrize(
    ("answers", "expected"),
    [
        ((WORK, AGAIN, OUTAGE), (failures.AGAIN, "")),
        ((WORK, RERUN), (failures.AGAIN, "")),
        ((STOPPED, LOW, WORK, OUTAGE, NEWER), ("failed", "")),
        ((STOPPED, UNKNOWN, LOW, OUTAGE, NEWER), ("stopped", failures.CHECKS_STOPPED_OUTSIDE)),
        ((STOPPED, UNKNOWN, LOW, NEWER), ("stopped", failures.CHECK_LIMIT_LOW)),
        ((STOPPED, UNKNOWN, NEWER), ("stopped", failures.CHECK_LIMIT_UNKNOWN)),
        ((STOPPED, NEWER, BASE), ("stopped", failures.CHECK_STOPPED)),
        ((NEWER, BASE), ("replaced", "")),
        ((BASE,), ("passed", "")),
        ((), ("passed", "")),
    ],
)
def test_several_checks_come_to_one_state_in_the_tables_order(answers, expected):
    """A check to run again first, then any failure of the work's, then an outage, a limit too low, what a person is
    asked, a newer commit, and only the base's failures last."""
    assert failures.of_checks(answers) == expected


def test_a_task_stopped_by_a_check_is_known_by_its_cause_only_while_its_review_is_unresolved():
    for cause in failures.CHECK_CAUSES:
        task = {"status": "review_unresolved", "status_reason": "x", "reason_kind": cause, "reason_facts": {}}
        assert failures.check_stop(task) == cause
        assert failures.check_stop({**task, "status": "failed"}) == ""
    unresolved = {"status": "review_unresolved", "status_reason": "x", "reason_kind": "review_unresolved"}
    assert failures.check_stop(unresolved) == ""


# --- The Task Manager: a review loop that ended on a check that stopped (rules._parked) ---

LEVELS = ("ask", "standard", "full", "yolo")
# The check's data as the run records it (workflows._stop_facts): said.py words it.
NAMED = (("check", ("console web app",)), ("check_stop", "time_limit"), ("limit_seconds", 600), ("started", True))
LOW_NAMED = (*NAMED, ("usual_seconds", 480))


def _parked(cause: str, **more) -> Facts:
    """A review_unresolved task whose loop ended on a check that stopped, with every other way on still open: fix
    rounds, a start-over, a clean review and a conflict, which the rules for a review's findings would take."""
    facts = Facts(
        "review_unresolved",
        "ended",
        "open",
        "active",
        failure=failures.PERMANENT,
        lift=failures.CAUSES[cause].lift,
        fix_again_left=True,
        start_over_left=True,
        stronger_left=True,
        clean_review=True,
        mergeable="conflict",
        number=1680,
        cause=cause,
        cause_facts=NAMED,
    )
    return dataclasses.replace(facts, **more)


@pytest.mark.parametrize("cause", sorted(failures.CHECK_ASKS))
def test_a_check_that_stopped_asks_a_person_at_every_level_and_sends_no_model(cause: str):
    """The decision is the cause's own: its situation and kind are the cause, and its ask is the cause's next step."""
    for level in LEVELS:
        decision = decide(_parked(cause, autonomy=level))
        assert decision.owner == "operator", (cause, level)
        assert decision.situation == decision.kind == cause
        assert decision.ask == said.KINDS[cause].next
        assert decision.moves == ("retry", "open_pull_request", "cancel")
        assert "fix_again" not in decision.situation and "start_over" not in decision.situation
        what = said.happened(decision.kind, decision.facts)
        assert "finding" not in what + decision.ask and "review still" not in what, what
        assert len([s for s in what.split(". ") if s]) <= 2


def test_each_cause_says_what_stopped_and_the_step_that_lets_it_go_on():
    def words(facts: Facts) -> str:
        decision = decide(facts)
        return said.happened(decision.kind, decision.facts)

    low = dataclasses.replace(_parked(failures.CHECK_LIMIT_LOW), cause_facts=LOW_NAMED)
    assert words(low) == (
        "Console web app stopped at its 10-minute time limit, and it usually takes 8 minutes, so the limit is too low."
    )
    assert (decide(low).owner, decide(low).ask) == ("planner", ""), "the repo's limit is asked about once, for the repo"
    unknown = dataclasses.replace(_parked(failures.CHECK_LIMIT_UNKNOWN), cause_facts=(*NAMED, ("step", "Run tests")))
    assert words(unknown) == (
        'Console web app stopped twice at its 10-minute time limit, in the step "Run tests", and Muxxy has no usual '
        "time to judge the limit by."
    )
    canceled = (("check", ("console web app",)), ("check_stop", "canceled"), ("started", True))
    assert words(dataclasses.replace(_parked(failures.CHECK_STOPPED), cause_facts=canceled)) == (
        "Console web app stopped twice before it finished: it was canceled."
    )
    host = (*canceled, ("reason", "The operation was canceled."))
    assert words(dataclasses.replace(_parked(failures.CHECK_STOPPED), cause_facts=host)) == (
        "Console web app stopped twice before it finished: the operation was canceled."
    )


def test_a_check_stopped_while_github_actions_is_down_waits_for_it_and_goes_back_to_its_review_after():
    down = _parked(
        failures.CHECKS_STOPPED_OUTSIDE,
        failure=failures.TRANSIENT,
        outside="github_actions",
        retry_due=True,
        lift=failures.WAIT,
    )
    for level in LEVELS:
        decision = decide(dataclasses.replace(down, autonomy=level))
        assert (decision.owner, decision.system, decision.moves) == ("outside", "github_actions", ()), level
    back = decide(dataclasses.replace(down, outside="", after_outside=True))
    assert (back.owner, back.action, back.kind) == ("supervisor", "review", "retry_after_outside_review")


def test_the_model_that_reads_an_unknown_failure_is_never_asked_about_a_check_that_stopped():
    for cause in failures.CHECK_CAUSES:
        task = {"status": "review_unresolved", "status_reason": "x", "reason_kind": cause, "reason_facts": {}}
        assert failures.of(task).known and failures.of(task).cause == cause
