"""Each fix round's summary records what it was asked to fix (pull_request_summary v3), so the next fix run is told
every earlier round, even two that failed the same way at one commit and stored one checks event
(run_service/earlier_rounds.py). The workflow passes what the round was asked to Publish, which records it. The
RunTask workflow runs against the review loop's scripted activities; no model, gateway, GitHub or planner is called."""

from temporalio.testing import ActivityEnvironment

from meta_harness.events.types import by_key
from meta_harness.run_service import activities, events
from meta_harness.run_service.shared import ASKS

from .test_pr_summary import OWN, _request, _summaries, host  # noqa: F401 - host is a fixture
from .test_review_loop import CHANGES, CLEAN, Script, _run, env  # noqa: F401 - env is a fixture


def _asked(script: Script) -> list[tuple[int, str, list[str], int]]:
    """What each fix round's publish was told it was asked: its round, the ask, the checks, the review round."""
    return [(p.fix_round, p.asked, list(p.checks), p.review_round) for p in script.publish_requests if p.fix_round]


async def test_a_fix_round_for_findings_names_the_review_round_it_fixes(env):  # noqa: F811
    script = Script(verdicts=[CHANGES, CLEAN], fix_commits=["c1"])

    await _run(env, script)

    assert _asked(script) == [(1, "findings", [], 1)]


async def test_a_fix_round_for_failed_checks_names_them(env):  # noqa: F811
    script = Script(checks={"c0": "failed"}, verdicts=[CLEAN], fix_commits=["c1"])

    await _run(env, script)

    assert _asked(script) == [(1, "checks", ["tests"], 0)]


async def test_a_conflict_fix_says_it_was_asked_to_resolve_a_conflict(env):  # noqa: F811
    script = Script(verdicts=[CHANGES, CLEAN], bases=["conflict"], fix_commits=["c1", "c2"], max_rounds=1)

    await _run(env, script)

    assert _asked(script) == [(1, "conflict", [], 0), (2, "findings", [], 1)]


async def test_a_fix_round_s_summary_records_what_it_was_asked_at_the_third_version(host, monkeypatch):  # noqa: F811
    host["created"] = False
    await ActivityEnvironment().run(
        activities.publish, _request(OWN, fix_round=1, head="c1", asked="checks", checks=["tests", "lint"])
    )
    await ActivityEnvironment().run(
        activities.publish, _request(OWN, fix_round=2, head="c0", asked="findings", review_round=3)
    )

    checks, findings = _summaries(host)
    assert (checks["asked"], checks["checks"], checks["changed"]) == ("checks", ["tests", "lint"], False)
    assert "review_round" not in checks and "checks" not in findings
    assert (findings["asked"], findings["review_round"], findings["changed"]) == ("findings", 3, True)
    v3 = by_key()[("pull_request_summary", 3)].json_schema
    assert set(checks) | set(findings) <= set(v3["properties"]), "v3 declares every field the writer sends"
    assert v3["properties"]["asked"]["enum"] == list(ASKS), "every ask the workflow names is one v3 takes"

    versions: list[int] = []
    monkeypatch.setattr(
        activities.events, "append", lambda _type, _payload, **fields: versions.append(fields["schema_version"])
    )
    await ActivityEnvironment().run(activities.publish, _request(OWN, fix_round=1, head="c1", asked="conflict"))
    await ActivityEnvironment().run(activities.publish, _request(OWN, fix_round=2, head="c1"))
    assert versions == [3, 2], "a request from a workflow from before says nothing of its ask, and stays at v2"


def test_each_summary_is_recorded_at_the_oldest_version_that_holds_its_fields():
    assert events.summary_version({"text": "x"}) == 1
    assert events.summary_version({"changed": False}) == 2
    assert events.summary_version({"asked": "checks"}) == 3
    second, third = by_key()[("pull_request_summary", 2)], by_key()[("pull_request_summary", 3)]
    added = {k: v for k, v in third.json_schema["properties"].items() if k not in second.json_schema["properties"]}
    assert set(added) == {"asked", "checks", "review_round"}
