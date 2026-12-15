"""The parts of a run's prompt that moved to config/prompts render the text the code built before the move
(docs/technical-design.md, "Prompts in one folder"): the paths and version rules (issue_text.py), the repository's
guidance and what a run is asked to write into it (guidance.py), the review and fix parts (activities.py), the
earlier rounds and the last try (earlier_rounds.py), and the base's failing checks (base_checks.py).
run_prompt_parts_before.json holds that text, written from the old code with the cases below."""

import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from meta_harness import issue_text
from meta_harness import prompts
from meta_harness.run_service import activities, base_checks, earlier_rounds, guidance
from meta_harness.run_service.shared import FailedCheck

BEFORE = json.loads(Path(__file__).with_name("run_prompt_parts_before.json").read_text(encoding="utf-8"))
FINDINGS = [{"id": "1.1", "path": "a.py", "line": 3, "body": "wrong"}, {"id": "1.2", "body": "missing test"}]
ROUNDS = [
    {
        "round": 1,
        "answered": True,
        "summary": "two things",
        "findings": [{"path": "a.py", "body": "wrong"}, {"body": "no test"}],
        "fixed": "fixed both",
    },
    {"round": 2, "answered": True, "summary": "", "findings": [{"path": "b.py", "body": ""}], "fixed": ""},
    {"round": 3, "answered": False, "summary": "", "findings": [], "fixed": ""},
]


def _request(**given: object) -> SimpleNamespace:
    """A review or fix run's request, with only what the parts read."""
    request = {
        "previous_findings": [],
        "previous_summary": "",
        "round_no": 2,
        "passed_checks": [],
        "base_failing": [],
        "merged_pr": "",
        "failed_checks": [],
        "conflict": False,
        "summary": "",
        "findings": [],
        "base": "main",
        "pr_url": "",
    }
    return SimpleNamespace(**(request | given))


def _cases(monkeypatch: pytest.MonkeyPatch) -> dict[str, str]:
    """Each case's text as the code renders it now, by the name its text from before has. A block's marker code
    is MARK, as it was when the text from before was written."""
    monkeypatch.setattr(earlier_rounds.secrets, "token_hex", lambda n=None: "MARK")
    found = {}
    for kind in ("task", "review", "fix"):
        for description in ("no paths here", "Paths: a/b, `c/`"):
            found[f"paths:{kind}:{description}"] = issue_text.paths_rule(description, kind)
    for missing in (True, False):
        for rules in ([], ["Run make lint.", "Keep it short."]):
            found[f"ask:{missing}:{len(rules)}"] = guidance.write_ask(missing, rules)
    texts = {"AGENTS.md": "root rules\n", "x/CLAUDE.md": "x rules"}
    for cut, left in (([], []), (["AGENTS.md"], ["x/CLAUDE.md"])):
        found[f"framed:{len(cut)}"] = guidance._framed(["AGENTS.md", "x/CLAUDE.md"], texts, left, cut)
    failed = [FailedCheck(name="ci", summary="boom"), FailedCheck(name="lint", summary="", log="E1\nE2")]
    parts = {
        "previous:first": (activities._previous, _request()),
        "previous:later": (activities._previous, _request(previous_findings=FINDINGS, previous_summary="two things")),
        "previous:noids": (activities._previous, _request(previous_findings=[{"body": "x"}])),
        "checks:none": (activities._checks_rule, _request()),
        "checks:passed": (activities._checks_rule, _request(passed_checks=["ci", "lint"])),
        "checks:base": (activities._checks_rule, _request(passed_checks=["ci"], base_failing=["e2e"])),
        "requested:findings": (activities._requested, _request(findings=FINDINGS, summary="fix these")),
        "requested:nosummary": (activities._requested, _request(findings=FINDINGS)),
        "requested:conflict": (activities._requested, _request(conflict=True)),
        "requested:failed": (activities._requested, _request(failed_checks=failed)),
        "requested:merged": (
            activities._requested,
            _request(merged_pr="#12", failed_checks=[FailedCheck(name="ci", summary="")]),
        ),
    }
    for name, (part, request) in parts.items():
        found[name] = part(request)
    found["earlier:none"] = earlier_rounds.said([ROUNDS[2]])
    found["earlier:two"] = earlier_rounds.said(ROUNDS)
    long = dict(ROUNDS[0], summary="x" * (earlier_rounds.MOST_CHARS + 50))
    found["earlier:long"] = earlier_rounds.said([long])
    found["base:none"] = base_checks.said_to_review([])
    found["base:two"] = base_checks.said_to_review(["e2e", "lint"])
    opened = [{"event_type": "pull_request_opened", "payload": {}}]
    monkeypatch.setattr(earlier_rounds, "rounds", lambda events: ROUNDS[:2] if events else [])
    found["last:none"] = earlier_rounds.last_try([], [])
    found["last:review"] = earlier_rounds.last_try(opened, [])
    found["last:refused"] = earlier_rounds.last_try(opened, [".github/workflows/ci.yml", "a.sh", "a.sh"])
    monkeypatch.setattr(earlier_rounds, "rounds", lambda events: [])
    found["last:only-refused"] = earlier_rounds.last_try(opened, ["a.sh"])
    found["last:nothing"] = earlier_rounds.last_try(opened, [])
    found["ticket:no-description"] = prompts.render("ticket-no-description").text
    return found


@pytest.mark.parametrize("name", sorted(BEFORE))
def test_each_moved_part_of_a_run_prompt_says_what_it_said_before(name, monkeypatch):
    assert _cases(monkeypatch)[name] == BEFORE[name]


def test_every_case_has_its_text_from_before(monkeypatch):
    assert sorted(_cases(monkeypatch)) == sorted(BEFORE)
