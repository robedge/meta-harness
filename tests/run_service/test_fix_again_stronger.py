"""A task the Task Manager sends back for a stronger model's fix rounds (fix_again) has its fix runs written by a pair
routed at its raised floor (run_service/workflows.py RunTask._fix_author).

fix_again raises the task's complexity, so its floor becomes the complex tier. Only a first run was routed at the floor:
a sent-back task's fix runs stayed with the pair that wrote it, so the stronger model the remedy promised never ran.
The RunTask workflow runs against the review loop's scripted activities, with stand-ins for the task service, the
router and resume_state. No model, gateway or GitHub is called.
"""

import os
from dataclasses import replace

import pytest
from temporalio import activity
from temporalio.exceptions import ApplicationError

from meta_harness import said
from meta_harness.run_service import workflows
from meta_harness.run_service.shared import Candidate, RouteRequest, RouteResult

from .test_replay import HISTORIES
from .test_resume import _open, _resume, _routes
from .test_review_loop import AUTHOR, CHANGES, CLEAN, REVIEWER_A, REVIEWER_B, Script, _pair, env  # noqa: F401 - env

TIERS = ["easy", "standard", "complex"]
# The complex tier's first pair: the model of the first reviewer, under the careful harness profile.
STRONG = _pair("pi-careful", REVIEWER_A.engine, REVIEWER_A.model)


def _state(author_tier: str = "standard"):
    """The open pull request a sent-back task picks up at: written by AUTHOR on the standard tier."""
    return replace(_open(), author_tier=author_tier, tiers=list(TIERS), route_no=1)


def _router(tier: str = "complex", candidates: list[Candidate] | None = None, fails: str = ""):
    """The router as the run loop asks it, which answers tier with its candidates, or fails with an error of that
    type. Returns what it was asked, and the activity."""
    asked: list[RouteRequest] = []

    @activity.defn(name="route")
    async def route(request: RouteRequest) -> RouteResult:
        asked.append(request)
        if fails:
            raise ApplicationError("no key for the tier's models", type=fails, non_retryable=True)
        return RouteResult(
            tier=tier,
            method="floor",
            confidence=None,
            candidates=[STRONG] if candidates is None else candidates,
            tiers=list(TIERS),
            on_exhausted="escalate",
            classifier_usd="0",
            config_id="c",
            thinking="high",
        )

    return asked, route


def _back_to_review(statuses) -> dict:
    """The facts of the status that sent the task back to its checks and review."""
    return next(s.reason_facts for s in statuses if s.reason_kind == "back_to_review")


def _fixes(script: Script) -> list:
    return [r for r in script.runs if r.prompt == "fix"]


async def test_a_task_sent_back_for_a_stronger_models_fix_rounds_has_its_fixes_written_by_the_pair_routed_there(env):  # noqa: F811
    asked, route = _router()
    routes, record_route = _routes()
    script = Script(verdicts=[CHANGES, CLEAN], fix_commits=["c6"])

    result, statuses = await _resume(
        env, script, "review", _state(), extra=[route, record_route], floor="complex", ceiling=""
    )

    assert result.outcome == "clean"
    assert [(a.prompt, a.floor) for a in asked] == [("task", "complex")], "the router the run loop asks, at the floor"
    assert [(r.route_no, r.floor, r.route.tier) for r in routes] == [(2, "complex", "complex")], "the route is recorded"
    assert [(r.candidate.label, r.thinking) for r in _fixes(script)] == [(STRONG.label, "high")]
    fixed = [a for a in result.attempts if a.tier == "fix"][-1]
    assert fixed.candidate == STRONG.label, "its attempt names the pair that ran it"
    facts = _back_to_review(statuses)
    assert (facts["fixes"], facts["fixer"], facts["tier"]) == ("stronger", STRONG.label, "complex")
    assert "a stronger model makes its fixes" in said.kind_text("back_to_review", facts)
    assert result.route is not None and result.route.tier == "complex"


async def test_the_model_that_wrote_the_pull_request_never_reviews_it_and_the_new_fix_author_reviews_only_last(env):  # noqa: F811
    """The reviewers are read once for the loop, before the stronger model's fix lands. Read with the first author
    only, the stronger model would review the fixes it made itself."""
    _, route = _router()
    script = Script(verdicts=[CHANGES, CLEAN], fix_commits=["c6"])

    await _resume(env, script, "review", _state(), extra=[route], floor="complex")

    assert set(script.policy_asked_for) == {f"{AUTHOR.engine}:{AUTHOR.model}"}, "the first author is left out"
    assert set(script.policy_fixers) == {f"{STRONG.engine}:{STRONG.model}"}
    assert {p.reviewer for p in script.posted} == {REVIEWER_B.label}, "never the fix author while another can review"

    alone = Script(verdicts=[CHANGES, CLEAN], fix_commits=["c6"], reviewers=[REVIEWER_A])
    await _resume(env, alone, "review", _state(), extra=[route], floor="complex")
    assert {p.reviewer for p in alone.posted} == {REVIEWER_A.label}, "a review by a fix's author is better than none"


@pytest.mark.parametrize(
    "router,why",
    [
        (dict(tier="standard", candidates=[AUTHOR]), "a ceiling below the floor"),
        (dict(candidates=[]), "no candidate at the floor"),
        (dict(fails="HarnessConfigError"), "no key for the tier's models"),
    ],
    ids=["ceiling", "no candidate", "no key"],
)
async def test_when_routing_gives_nothing_stronger_the_pair_that_wrote_it_goes_on_and_the_record_says_so(
    env,  # noqa: F811
    router: dict,
    why: str,
):
    asked, route = _router(**router)
    routes, record_route = _routes()
    script = Script(verdicts=[CHANGES, CLEAN], fix_commits=["c6"])

    result, statuses = await _resume(env, script, "review", _state(), extra=[route, record_route], floor="complex")

    assert result.outcome == "clean", f"{why}: the task never fails for it"
    assert len(asked) == 1
    assert {r.candidate.label for r in _fixes(script)} == {AUTHOR.label}
    assert set(script.policy_fixers) == set(), "the pair that wrote it is the one author"
    facts = _back_to_review(statuses)
    assert (facts["fixes"], facts["fixer"], facts["floor"]) == ("same", AUTHOR.label, "complex"), why
    assert "no stronger model could take them" in said.kind_text("back_to_review", facts)
    reason = next(s.reason for s in statuses if s.reason_kind == "back_to_review")
    assert AUTHOR.label in reason, "the reason names the model that makes the fixes"
    assert len(routes) == (0 if "fails" in router else 1), "a route the router gave is recorded as any other"


@pytest.mark.parametrize(
    "floor,author_tier",
    [("", "standard"), ("standard", "standard"), ("standard", "complex"), ("complex", "")],
    ids=["no floor", "the floor it had", "a floor below its tier", "a pinned author"],
)
async def test_a_task_sent_back_for_another_reason_keeps_its_author_and_asks_no_route(env, floor, author_tier):  # noqa: F811
    asked, route = _router()
    routes, record_route = _routes()
    script = Script(verdicts=[CHANGES, CLEAN], fix_commits=["c6"])

    result, statuses = await _resume(
        env, script, "review", _state(author_tier), extra=[route, record_route], floor=floor
    )

    assert result.outcome == "clean"
    assert not asked and not routes, "no route is asked"
    assert {r.candidate.label for r in _fixes(script)} == {AUTHOR.label}
    assert _back_to_review(statuses) == {"number": 7}, "it says nothing of who fixes it, as before"
    assert result.route is None


def test_each_way_the_fixes_are_made_has_its_words():
    assert set(said.FIXES_BY) == {workflows.FIXES_STRONGER, workflows.FIXES_SAME}
    assert said.kind_text("back_to_review", {"number": 7}) == (
        "Pull request #7 is open again. Its checks and a review come next."
    ), "a task sent back with its floor where it was reads as it did"


@pytest.mark.skipif(not os.environ.get("MH_RECORD_HISTORIES"), reason="records histories only when asked")
async def test_record_the_resumed_fixes_at_floor_history(env):  # noqa: F811
    # After the resumed-fixes-at-floor patch: a task sent back with its floor above its author's tier routes its fix
    # runs there, and a stronger pair fixes the review's findings.
    if (HISTORIES / "patched-resumed-fixes-at-floor.json").exists():
        pytest.skip("recorded already: an old history is what a deploy finds running, so it stays as it is")
    _, route = _router()
    script = Script(verdicts=[CHANGES, CLEAN], fix_commits=["c6"])
    await _resume(
        env, script, "review", _state(), extra=[route], floor="complex", record="patched-resumed-fixes-at-floor"
    )
