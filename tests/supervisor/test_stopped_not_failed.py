"""A pull request check that stopped before it finished is no failure of the change: the Task Manager sends a ready
task back through its review loop, whose wait starts the check again, and it never says the check failed. These run
without Postgres."""

import pytest

from meta_harness import code_hosts, said
from meta_harness.check_endings import FAILED, PASSED, STOPPED, TIME_LIMIT
from meta_harness.code_hosts import CheckRun
from meta_harness.run_service import base_failures
from meta_harness.supervisor import pulls, rules
from meta_harness.supervisor.rules import Facts, decide

# The data the Task Manager reads of the checks that stopped (loop._named_facts of said.stopped_facts).
STOPPED_FACTS = (("check", ("Console web app",)), ("check_stop", TIME_LIMIT), ("reason", "exceeded 10m0s"))
LEVELS = ("ask", "standard", "full", "yolo")


def _ready(how: str, auto_merge: bool, autonomy: str = "standard", **facts: object) -> Facts:
    return Facts(
        "ready",
        pull="open",
        goal="active",
        auto_merge=auto_merge,
        mergeable=how,
        autonomy=autonomy,
        number=12,
        **facts,
    )


def _words(decision: rules.Decision) -> str:
    """Every sentence a person can read of a decision: its reason and ask, and the kind's sentence at every voice."""
    served = said.served(decision.reason, decision.kind, decision.facts, None)
    return " ".join([decision.reason, decision.ask, served["text"], *served["wordings"].values()])


@pytest.mark.parametrize("auto_merge", [True, False])
@pytest.mark.parametrize("autonomy", ["standard", "full", "yolo"])
def test_a_ready_tasks_stopped_check_sends_it_back_to_review_at_every_level(auto_merge, autonomy):
    decision = decide(_ready("checks_stopped", auto_merge, autonomy, cause_facts=STOPPED_FACTS))

    assert (decision.owner, decision.action, decision.kind) == ("supervisor", "review", "merge_check_stopped")
    assert decision.situation == "merge_check_stopped"
    assert decision.facts["check"] == ("Console web app",) and decision.facts["check_stop"] == TIME_LIMIT
    assert "Console web app" in decision.reason
    assert "fail" not in _words(decision).lower()
    assert "Console web app stopped on pull request #12 after its review: exceeded 10m0s." in _words(decision)


@pytest.mark.parametrize("auto_merge", [True, False])
def test_a_goal_that_asks_first_is_offered_the_send_back_as_its_first_button(auto_merge):
    asked = decide(_ready("checks_stopped", auto_merge, "ask", cause_facts=STOPPED_FACTS))

    assert (asked.owner, asked.kind, asked.moves[0]) == ("operator", "asked_first", "retry")
    assert asked.facts["does"] == "send it back through its review"


@pytest.mark.parametrize("auto_merge", [True, False])
def test_with_no_drives_left_a_person_is_asked_with_retry_first(auto_merge):
    spent = decide(_ready("checks_stopped", auto_merge, drives_left=False, cause_facts=STOPPED_FACTS))

    assert (spent.owner, spent.situation, spent.kind) == (
        "operator",
        "merge_tries_used",
        "merge_check_stopped_tries_used",
    )
    assert spent.moves == ("retry", "merge", "cancel")
    assert "on" not in spent.facts and spent.ask.startswith("Retry the task to run Console web app")
    assert "fail" not in _words(spent).lower()
    assert "Console web app stopped on pull request #12 after its review: exceeded 10m0s." in _words(spent)
    assert (
        "Retry the task to run Console web app again, press Merge, or cancel the task: Muxxy has used its own tries."
        in _words(spent)
    )


def test_a_task_whose_goal_does_not_run_has_a_person_asked_with_retry_first():
    for goal in ("none", "completed"):
        ready = decide(
            Facts("ready", pull="open", goal=goal, mergeable="checks_stopped", number=12, cause_facts=STOPPED_FACTS)
        )
        assert (ready.owner, ready.situation, ready.kind) == ("operator", "ready", "ready_check_stopped")
        assert ready.moves == ("retry", "merge", "open_pull_request")
        assert "fail" not in _words(ready).lower()
        assert "Retry the task to run Console web app again, or press Merge." in _words(ready)


@pytest.mark.parametrize("auto_merge", [True, False])
@pytest.mark.parametrize("autonomy", LEVELS)
def test_a_stopped_check_waits_for_github_actions_while_it_is_down(auto_merge, autonomy):
    down = decide(_ready("checks_stopped", auto_merge, autonomy, actions_down=True, cause_facts=STOPPED_FACTS))

    assert (down.owner, down.situation, down.system) == ("outside", "waits_on_outside", "github_actions")
    assert (down.action, down.ask, down.moves) == ("wait", "", ()), "nothing starts into the outage"


def test_a_failed_check_keeps_its_three_decisions():
    sent = decide(_ready("checks_failed", True))
    assert (sent.owner, sent.situation, sent.action, sent.kind) == (
        "supervisor",
        "merge_checks_failed",
        "review",
        "merge_checks_failed",
    )
    assert sent.reason == "its pull request's checks failed after its review"

    spent = decide(_ready("checks_failed", True, drives_left=False))
    assert (spent.owner, spent.situation, spent.moves) == ("operator", "merge_tries_used", ("merge", "retry", "cancel"))
    assert spent.facts["on"] == "checks_failed"
    assert (
        spent.ask
        == "Muxxy has sent pull request #12 back for fixes as often as it may. Merge it, retry it or cancel the task."
    )
    assert "Merge it, retry it or cancel the task." in _words(spent)

    mine = decide(_ready("checks_failed", False))
    assert (mine.owner, mine.situation, mine.kind, mine.moves) == (
        "operator",
        "ready",
        "ready_checks_failed",
        ("merge", "open_pull_request"),
    )
    assert mine.reason == "its review passed, and its pull request's checks have failed since"


def test_mergeable_names_a_stopped_check_and_refuses_a_state_it_does_not_know():
    raw = {"mergeable": True, "mergeable_state": "unstable"}
    assert pulls.mergeable(raw, "stopped") == "checks_stopped"
    assert pulls.mergeable(raw, "failed") == "checks_failed"
    assert "checks_stopped" in pulls.MERGEABLE and rules.MERGEABLE == pulls.MERGEABLE
    for known in (*code_hosts.CHECKS_STATES, pulls.INHERITED, pulls.FIXED_ON_BASE):
        pulls.mergeable(raw, known)
    with pytest.raises(pulls.UnknownChecks):
        pulls.mergeable(raw, "replaced")


def test_a_rule_for_a_merge_state_it_does_not_know_raises():
    with pytest.raises(rules.UnknownMergeable):
        decide(_ready("made_up", True))


class _Host:
    """The code host's newest commit on the base is base, the head sits on it, and its checks are given."""

    def __init__(self, base_runs: list[CheckRun]):
        self.base_runs = base_runs

    async def branch_head(self, repo: str, branch: str) -> str:
        return "base"

    async def merge_base(self, repo: str, base: str, sha: str) -> str:
        return "base"

    async def check_runs(self, repo: str, sha: str) -> list[CheckRun]:
        return self.base_runs if sha == "base" else []


def _state(*runs: CheckRun) -> code_hosts.ChecksState:
    return code_hosts.checks_state(list(runs))


async def test_state_of_reads_a_stop_beside_failures_the_base_has_too_as_stopped():
    tests_fail = CheckRun("tests", "completed", FAILED, "")
    web_stops = CheckRun("web", "completed", STOPPED, "", stop=TIME_LIMIT, reason="10m0s")
    host = _Host([tests_fail])

    state, whose = await base_failures.state_of("o/r", "main", "head", _state(tests_fail, web_stops), host=host)
    assert (state, whose.inherited, whose.caused) == ("stopped", ["tests"], [])

    state, _ = await base_failures.state_of("o/r", "main", "head", _state(tests_fail), host=host)
    assert state == pulls.INHERITED, "with no stop, every failure the base's"

    host.base_runs = [CheckRun("tests", "completed", PASSED, "")]
    state, whose = await base_failures.state_of("o/r", "main", "head", _state(tests_fail, web_stops), host=host)
    assert (state, whose.caused) == ("failed", ["tests"]), "a failure of the change comes first"

    state, _ = await base_failures.state_of("o/r", "main", "head", _state(web_stops), host=host)
    assert state == "stopped"
