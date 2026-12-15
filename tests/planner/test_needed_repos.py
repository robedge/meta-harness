"""A planning run may name registered repos the goal lacks, when it finds part of the goal's work there. Only a
goal that has Muxxy find its issues' repos is told of them, on a deployment whose runs can name one."""

import pytest

from meta_harness.local_clis import own_tools
from meta_harness.planner import planning, repos


class _Repo:
    def __init__(self, name: str) -> None:
        self.name = name


class _Events:
    def __init__(self, payloads: list[dict]) -> None:
        self.payloads = payloads

    def read(self, start: int, most: int, **asked: str) -> dict:
        assert asked == {"task_id": "t-1", "event_type": "plan_summarized"}
        return {"events": [{"position": n, "payload": p} for n, p in enumerate(self.payloads)]}


GOAL = {
    "id": "g-1",
    "repos": ["acme/api"],
    "tracker": "jira",
    "tracker_settings": {"project": "VL", "find_repo": "yes"},
}


@pytest.fixture
def listed(monkeypatch: pytest.MonkeyPatch) -> None:
    names = ["acme/api", "acme/data-code", "acme/ui"]
    monkeypatch.setattr(repos, "registry", lambda: {name: _Repo(name) for name in names})
    monkeypatch.setenv("MH_LOCAL_TOOLS", "on")


def test_a_goal_that_finds_repos_is_told_of_the_registered_ones_it_lacks(listed):
    assert planning.other_repos(GOAL) == ["acme/data-code", "acme/ui"]


def test_no_other_goal_is_told_of_any(listed, monkeypatch: pytest.MonkeyPatch):
    assert planning.other_repos({**GOAL, "tracker_settings": {"project": "VL"}}) == []
    assert planning.other_repos({**GOAL, "tracker": "github"}) == []
    monkeypatch.setenv("MH_LOCAL_TOOLS", "off")
    assert planning.other_repos(GOAL) == []


def test_the_repos_a_run_named_are_the_listed_ones_spelled_as_listed(listed):
    events = _Events(
        [{"summary": "old", "needs_repos": ["acme/ui"]}, {"needs_repos": ["ACME/Data-Code", "made/up", "acme/api"]}]
    )
    assert planning.needed_repos(GOAL, events, "t-1") == ["acme/data-code"]


def test_a_run_that_named_none_needs_none(listed):
    assert planning.needed_repos(GOAL, _Events([{"summary": "all here"}]), "t-1") == []
    assert planning.needed_repos(GOAL, _Events([]), "t-1") == []


def test_the_planning_prompt_lists_the_other_repos_only_for_such_a_goal(listed):
    settings = planning.settings() if hasattr(planning, "settings") else {}
    goal = {**GOAL, "statement": "Fix the deploy.", "title": "Deploy"}
    said = planning.filled(settings, "block", goal, None, None)
    assert "acme/data-code, acme/ui" in said and "needs_repos" in said
    plain = planning.filled(settings, "block", {**goal, "tracker_settings": {"project": "VL"}}, None, None)
    assert "needs_repos" not in plain


def test_the_local_plan_summary_carries_the_repos_it_names():
    text = '<muxxy-tool name="plan_summary">{"summary": "Half is elsewhere.", "needs_repos": ["acme/data-code", ""]}</muxxy-tool>'
    [call] = own_tools.read(text, ["plan_summary"])
    assert call.data["needs_repos"] == ["acme/data-code"] and not call.refused
    [bare] = own_tools.read('<muxxy-tool name="plan_summary">{"summary": "All here."}</muxxy-tool>', ["plan_summary"])
    assert "needs_repos" not in bare.data
