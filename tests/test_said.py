"""What Muxxy says to a person (said.py): plain words at the owner's voice, and nothing written for the log."""

import json
import re
from pathlib import Path

import pytest

from meta_harness import said

CASES = json.loads((Path(__file__).parent / "said_cases.json").read_text())


@pytest.mark.parametrize("case", CASES, ids=[c["raw"][:40] or "empty" for c in CASES])
def test_a_log_reason_becomes_plain_words_at_the_voice_asked_for(case: dict) -> None:
    """The console's copy (console/src/said.ts) is held to the same cases, so the two say the same words."""
    result = said.say(case["raw"], case["voice"])
    assert result.text == case["text"]
    assert result.raw == case["raw"]
    assert said.leaks(result.text) == []


RAW = [
    'GitHub PUT /repos/o/r/pulls/9/merge answered 405: {"message":"nope"} (mergeable_state blocked)',
    "run 3 on harness:pi/claude:claude-sonnet-5-5 ended for good at 0123456789ab",
    'RuntimeError: Task API 500: {"detail": "boom"}',
    "its checks passed at eaa81f1b623e; merged as 0123456789abcdef",
    "the supervisor read mergeable_state unknown from GET /repos/o/r/pulls/1",
]


@pytest.mark.parametrize("raw", RAW)
@pytest.mark.parametrize("detail", ["low", "medium", "high"])
@pytest.mark.parametrize("tone", ["casual", "balanced", "formal"])
def test_no_voice_shows_a_person_what_was_written_for_the_log(raw: str, detail: str, tone: str) -> None:
    """A commit hash, a model's id, an API path, JSON, a field name and an exception's name stay under Details."""
    result = said.say(raw, {"tone": tone, "detail": detail})
    assert said.leaks(result.text) == [], result.text
    assert result.raw == raw


def test_low_detail_is_shorter_than_high() -> None:
    raw = "; ".join(f"step {n} finished and the next one began" for n in range(1, 6))
    low = said.say(raw, {"detail": "low"}).text
    high = said.say(raw, {"detail": "high"}).text
    assert len(low.split()) < len(high.split())
    assert len(low.split()) <= said.WORDS["low"]


def test_every_outside_sentence_is_said_as_written_by_both_writers() -> None:
    """outside.says writes for a person already; said.ts keeps the same shape (tests/said_cases.json)."""
    from meta_harness import outside

    for system in outside.SYSTEMS:
        sentence = outside.says(system)
        assert said.say(sentence, {"tone": "casual", "detail": "low"}).text == sentence
        assert said.leaks(sentence) == []


def test_breaks_refuses_each_prediction_and_each_time_promise_that_names_no_time():
    for phrase in said.REFUSED:
        assert said.refused(f"Muxxy retries it {phrase}.") != [], phrase
        assert said.breaks(f"Muxxy retries it {phrase.upper()}.") != [], phrase


def test_breaks_passes_a_condition_and_a_named_time():
    assert said.breaks("Muxxy starts it as soon as there is room.") == []
    assert said.breaks("Muxxy sends it back to review at 1:41 PM.") == []


def test_breaks_returns_what_leaks_too():
    assert said.breaks("GitHub answered at /repos/o/r, and it reads it again shortly.") == ["/repos/", "shortly"]


def test_install_scrubber_handles_every_http_error_and_marks_the_app():
    from fastapi import FastAPI
    from starlette.exceptions import HTTPException as StarletteHTTPException

    app = FastAPI()
    said.install_scrubber(app)
    assert StarletteHTTPException in app.exception_handlers
    assert app.state.scrubs_details is True


def _service_apps(tmp_path: Path) -> dict:
    """Each service's app as its factory builds it, with stand-ins for what it calls. No lifespan runs, so no
    database is reached."""
    from meta_harness.edge.app import create_app as edge
    from meta_harness.events.service import create_app as events
    from meta_harness.planner.service import create_app as planner
    from meta_harness.scheduler.service import create_app as scheduler
    from meta_harness.tasks.service import create_app as tasks

    keys = {"op-key": "op@example.com"}
    return {
        "edge": edge(dist=tmp_path, operators=set(), service_key="svc-key"),
        "tasks": tasks(None, caller_keys=keys, service_keys={}),
        "planner": planner(None, None, None, operator_keys=keys, service_keys={}, sweep_seconds=0),
        "scheduler": scheduler(None, interval=0, operator_keys=keys, service_keys={}),
        "events": events(database_url="postgresql://unused/unused", service_keys={"svc-key": "planner"}),
    }


def test_every_service_app_has_the_scrubbing_handler(tmp_path):
    """The flag install_scrubber sets, read from each app its factory builds: the call is live, not just in the
    source, and tests/conftest.py reads the same flag."""
    from starlette.exceptions import HTTPException as StarletteHTTPException

    for name, app in _service_apps(tmp_path).items():
        assert getattr(app.state, "scrubs_details", False), name
        assert StarletteHTTPException in app.exception_handlers, name


@pytest.mark.parametrize(
    "detail",
    [
        "Could not merge. ConnectionError: refused",
        'Could not merge. GitHub PUT /repos/o/r/pulls/3/merge answered 405: {"message": "Base branch was modified. '
        'Review and try again.", "documentation_url": "https://docs.github.com/rest"}',
        "Could not merge. Try again. PUT /repos/o/r/pulls/3/merge answered 405",
    ],
)
def test_a_raw_error_placed_last_is_scrubbed_like_the_rest(detail: str) -> None:
    """The last sentence stays whole only when it holds no internals: a raw error is not a remedy."""
    scrubbed = said.scrub_detail(detail)
    assert said.leaks(scrubbed) == [], scrubbed
    assert scrubbed.startswith("Could not merge.")


def test_a_plain_remedy_stays_whole_and_the_rest_is_scrubbed() -> None:
    assert said.scrub_detail("Could not merge at 0123456789abcdef. Try again.") == "Could not merge. Try again."
    assert said.scrub_detail("Could not save. Open {goal} and try e.g. a smaller budget.") == (
        "Could not save. Open {goal} and try e.g. a smaller budget."
    )


def test_a_value_in_a_code_span_is_no_internal_and_stays_whole() -> None:
    """A remedy that names the call to make, in a code span, is what the caller needs (as tests/conftest.py and
    said.checked read it), and a code span in the rest is held out of the scrub."""
    detail = (
        "retry is a person's move, and 'supervisor' is a service. Send the task back with `POST /v1/tasks/{id}/drive`"
    )
    assert said.scrub_detail(detail) == detail
    scrubbed = said.scrub_detail("Could not merge with `GET /repos/o/r`. ConnectionError: refused")
    assert "`GET /repos/o/r`" in scrubbed and "ConnectionError" not in scrubbed


def test_a_uuid_in_an_error_stays_whole() -> None:
    detail = "no run 3f2b8c1a-1234-4abc-9def-0123456789ab. Try again."
    assert said.scrub_detail(detail) == detail


def test_an_error_that_is_all_internals_answers_the_plain_fallback_not_the_raw_text() -> None:
    from meta_harness import errors

    assert said.scrub_detail('{"message": "boom"}') == errors.NO_TEXT
    assert said.scrub_detail("GET /repos/o/r/pulls/1") == errors.NO_TEXT


def test_a_request_line_goes_with_the_status_it_answered_whatever_the_system() -> None:
    """A scrub takes a request line and its "answered 405" together, so no status is left behind for a fragment."""
    assert said.scrub_detail("the tracker refused: PUT /rest/api/2/issue/X-1 answered 405") == "the tracker refused"
    assert said.scrub_detail('the tracker refused: PUT /rest/api/2/issue/X-1 answered 405: {"errors": {}}. Retry.') == (
        "the tracker refused. Retry."
    )
    assert "answered" not in said.say("the tracker refused: GET /rest/api/2/issue/X-1 answered 404").text


# One piece of each kind `leaks` finds, in a reason, by the LEAKS pattern that finds it.
LEAKED = {
    r"[{}]": 'the store answered {"detail": "boom"}',
    r"\b(?:GET|PUT|POST|PATCH|DELETE) /": "the tracker refused PUT /rest/api/2/issue/X-1 answered 405",
    r"\b[\w.-]+:[\w.-]+/[\w.-]+:": "run 3 on harness:pi/claude:claude-sonnet-5-5 ended",
    r"\b[0-9a-f]{12,40}\b": "its checks passed at 0123456789abcdef",
    r"/repos/": "the supervisor read /repos/o/r/pulls/1",
    r"Error\b|Exception\b|Traceback": "Traceback (most recent call last): RuntimeError: the run stopped",
    r"\b[a-z]+_[a-z_]+\b": "the supervisor read mergeable_state",
}


def test_every_kind_leaks_finds_is_one_a_scrub_takes_out() -> None:
    """One list of internals: LEAKS is read from it, so what a person may never be shown is what a scrub takes."""
    assert said.LEAKS == [internal.shows for internal in said.INTERNALS if internal.shows]
    assert sorted(LEAKED) == sorted(pattern.pattern for pattern in said.LEAKS)
    for pattern, raw in LEAKED.items():
        assert re.search(pattern, raw), pattern
        assert said.leaks(said.say(raw, {"detail": "high"}).text) == [], raw
    # An error's text keeps a field name, since a 422 names the request's own fields.
    for pattern, raw in LEAKED.items():
        kept = said.leaks(said.scrub_detail(raw))
        assert kept == (["mergeable_state"] if "_" in pattern else []), raw


def test_detail_with_exception_class_answers_without_it_and_keeps_remedy():
    from fastapi import FastAPI, HTTPException
    from fastapi.testclient import TestClient

    from meta_harness import said

    app = FastAPI()
    said.install_scrubber(app)

    @app.get("/x")
    def x():
        raise HTTPException(409, "Could not save: KeyError: 'a'. Try again in a minute.")

    r = TestClient(app).get("/x")
    assert r.status_code == 409
    assert "KeyError" not in r.json()["detail"]
    assert r.json()["detail"].endswith("Try again in a minute.")


def test_checked_leaves_out_sentences_that_break_the_rule_and_keeps_the_rest() -> None:
    text = "Fixed in 0123456789abcdef0123. The save works. It lands shortly.\n\n```\nsoon_x = {}\n```\nUse `a_b` here."

    assert said.checked(text) == "The save works.\n\n```\nsoon_x = {}\n```\nUse `a_b` here."


def test_checked_counted_says_how_many_sentences_checked_left_out() -> None:
    text = "Fixed in 0123456789abcdef0123. The save works. It lands shortly.\n\n- Uses max_tokens.\n- Kept."

    assert said.checked_counted(text) == (said.checked(text), 3)
    assert said.checked_counted("The save works.") == ("The save works.", 0)


def test_sentences_keeps_a_list_marker_and_an_abbreviation_with_their_sentence() -> None:
    assert said.sentences("1. Call plan_task_id here. Then go on.") == ["1. Call plan_task_id here.", "Then go on."]
    assert said.sentences("  - First. Second.") == ["- First.", "Second."]
    assert said.sentences("See e.g. plan_task_id. Then go on.") == ["See e.g. plan_task_id.", "Then go on."]
    assert said.sentences("E.g. this, i.e. that, A vs. B, and so on etc. All one.") == [
        "E.g. this, i.e. that, A vs. B, and so on etc. All one."
    ]
    # A stop inside a code span, or inside a number, ends no sentence; an ellipsis, a question and a shout do.
    assert said.sentences("Run `a. b` now. It costs 1.25 more… Why? Because!") == [
        "Run `a. b` now.",
        "It costs 1.25 more…",
        "Why?",
        "Because!",
    ]


def test_sentences_drops_a_line_left_with_only_its_marker() -> None:
    assert said.sentences("1.") == []
    assert said.sentences("- ") == []
    assert said.sentences("   ") == []


def test_checked_leaves_no_lone_list_marker() -> None:
    assert said.checked("1. Call plan_task_id here.\n2. Then go on.") == "2. Then go on."
    # The marker stays with what is left of its line, so the list still numbers it.
    assert said.checked("1. Call plan_task_id here. Then go on.") == "1. Then go on."
    assert said.checked("  - Uses max_tokens. Kept.") == "  - Kept."


def test_checked_leaves_out_a_sentence_with_an_abbreviation_whole() -> None:
    assert said.checked("See e.g. plan_task_id. Then go on.") == "Then go on."


def test_checked_does_not_read_indented_code() -> None:
    text = "Run this:\n\n    indented_code = 1\n\tmore_code = 2\n\n    after_a_gap = 3\n\nDone."
    assert said.checked(text) == text
    # An indented line straight after prose goes on with that paragraph, so it is read.
    assert said.checked("Some prose.\n    then plan_task_id here.") == "Some prose."


def test_checked_does_not_read_a_table() -> None:
    text = "The columns:\n\n| col_a | col_b |\n| --- | --- |\n| 1 | 2 |\n\nDone."
    assert said.checked(text) == text


def test_checked_keeps_a_line_it_drops_nothing_from_as_written() -> None:
    """A hard line break (two trailing spaces) and the spacing between sentences stay."""
    text = "First line.  \nSecond.  Third."
    assert said.checked(text) == text


def test_capped_reason_under_cap_comes_back_whole():
    reason = "It stopped. Retry it."
    assert said.capped(reason) == reason
    assert said.capped("a" * said.REASON_CAP) == "a" * said.REASON_CAP


def test_capped_reason_over_cap_is_cut_at_a_sentence_end():
    reason = "First one. Second one. Third one runs on past the cap."
    cut = said.capped(reason, 30)
    assert cut == "First one. Second one."
    assert len(cut) <= 30


def test_capped_reason_with_no_sentence_end_is_cut_at_the_cap():
    assert said.capped("a" * (said.REASON_CAP + 5)) == "a" * said.REASON_CAP


def test_an_abbreviation_s_stop_ends_no_sentence_a_cut_or_a_brief_reads() -> None:
    """capped and brief find a sentence's end where said.sentences does."""
    assert said.capped("First one. Use e.g. a cache for more.", 30) == "First one."
    assert said.brief("The run used e.g. a cache. It stopped there.", {"detail": "high"}) == (
        "The run used e.g. a cache."
    )


def test_every_kind_that_names_a_pull_request_an_issue_or_a_task_serves_it_in_refs() -> None:
    """The sentence's pull request, issue and task are each in `refs`, with type, label and address."""
    facts = {
        "number": 12,
        "pr_url": "https://github.com/o/r/pull/12",
        "key": "github:o/r#7",
        "task_id": "t-abc",
        "task_name": "Hint text contrast",
        "goal_id": "g-1",
        "goal_name": "Dim help text",
    }
    named = 0
    for kind, known in said.KINDS.items():
        template = " ".join((known.what, known.next, known.more))
        refs = said.served(None, kind, facts)["refs"]
        by_type = {r["type"]: r for r in refs}
        if "{pr}" in template or "{Pr}" in template:
            named += 1
            assert by_type["pull_request"] == {"type": "pull_request", "label": "#12", "address": facts["pr_url"]}, kind
        if "{key}" in template:
            named += 1
            assert by_type["issue"] == {"type": "issue", "label": "github:o/r#7", "address": "github:o/r#7"}, kind
        for ref in refs:
            assert ref["label"] in said.served(None, kind, facts)["text"], kind
    assert named
    task = said.refs("working", {"task_id": "t-abc", "task_name": "Hint"}, "Hint is running.")
    assert task == [{"type": "task", "label": "Hint", "address": "/tasks/t-abc"}]


def test_a_sentence_with_no_kind_or_no_facts_has_no_refs() -> None:
    assert said.served("a raw reason")["refs"] == []
    assert said.served(None, "merged", {})["refs"] == []


def test_a_failed_supervisor_pass_serves_the_time_of_the_next_one() -> None:
    out = said.supervisor_failed("TaskApiError: 503", "2026-11-12T09:59:30+00:00", 60)
    assert out is not None
    assert out["kind"] == "supervisor_check_failed"
    assert out["until"] == "2026-11-12T10:00:30+00:00"
    assert out["text"] == "The Task Manager's last check of the tasks failed. It checks again at 10:00 UTC."
    assert out["raw"] == "TaskApiError: 503"
    assert said.breaks(out["text"]) == []
    assert said.supervisor_failed("boom", None, 60) is None
    assert said.supervisor_failed("boom", "2026-11-12T09:59:30+00:00", 0) is None


def test_a_goal_is_served_the_sentences_for_its_wait_with_the_next_sweep_as_until() -> None:
    from datetime import UTC, datetime, timedelta

    from meta_harness import said as s

    swept = datetime.now(UTC).isoformat()
    waits = s.awaited(swept, 3600)
    assert waits["tasks"]["kind"] == "goal_tasks_awaited"
    assert waits["issues"]["kind"] == "goal_issues_awaited"
    due = datetime.fromisoformat(waits["tasks"]["until"])
    assert abs(due - (datetime.fromisoformat(swept) + timedelta(hours=1))) < timedelta(seconds=1)
    assert f"{due:%H:%M} UTC" in waits["tasks"]["text"]
    for found in waits.values():
        assert s.refused(found["text"]) == []
        assert s.leaks(found["text"]) == []
    # Only a goal whose plan waits for approval is told to approve it (VL-15336).
    assert "approve the plan" not in waits["tasks"]["text"]
    planning = s.awaited(swept, 3600, planning=True)["tasks"]
    assert planning["kind"] == "goal_plan_awaited" and "once you approve the plan" in planning["text"]
    # A YOLO goal's plan is approved by Muxxy, and a goal that only plans gets issues and builds nothing.
    yolo = s.awaited(swept, 3600, planning=True, approves_itself=True)["tasks"]
    assert yolo["kind"] == "goal_plan_awaited_yolo" and "you approve" not in yolo["text"]
    only = s.awaited(swept, 3600, planning=True, plan_only=True, approves_itself=True)["tasks"]
    assert only["kind"] == "goal_plan_only_awaited" and "Build this plan" in only["text"]
    for told in (yolo, only):
        assert s.refused(told["text"]) == [] and s.leaks(told["text"]) == [] and told.get("until") is None
    # Approving the plan sweeps the goal at once: no sweep's time is promised for its tasks (VL-15420).
    assert "UTC" not in planning["text"] and planning.get("until") is None
    assert all("UTC" not in text for text in (planning.get("wordings") or {}).values())


def test_a_goal_with_no_sweep_time_promises_no_time() -> None:
    from meta_harness import said as s

    for waits in (s.awaited(None, 60), s.awaited("not a time", 60), s.awaited("2020-01-01T00:00:00+00:00", 60)):
        assert waits["tasks"]["until"] is None
        assert "its next check for new issues" in waits["tasks"]["text"]


def _waits_cases() -> dict:
    """Every wait as the Task API serves it, with no reason: the console's tests draw these (holdFixture.ts)."""
    details = {
        "goal_status": {"status": "paused"},
        "goal_restarting": {"status": "active"},
        "system_lane_none": {"slots": 0},
    }
    kinds = {"goal_restarting": "goal_status", "system_lane_none": "system_lane"}
    return {
        name: said.waits_served("", kinds.get(name, name), details.get(name, {}), name == "goal_restarting")
        for name in said.WAITS
    }


def test_every_wait_has_its_sentence_and_its_few_words_and_the_consoles_cases_are_the_servers():
    """tests/waits_cases.json is what the server serves for each wait, so the console's tests draw the server's
    words. Rewrite it when a sentence changes: the assertion's message says how."""
    assert set(said.WAITS) == set(said.WAITS_SHORT)
    served = _waits_cases()
    for name, one in served.items():
        assert said.breaks(one["text"]) == [], name
        assert len(said.sentences(one["text"])) <= 2, name
        assert one["kind"] == f"waits_{name}" and one["short"]
    listed = json.loads((Path(__file__).parent / "waits_cases.json").read_text())
    assert listed == served, "rewrite tests/waits_cases.json from said.waits_served (tests/test_said.py _waits_cases)"


def test_a_hold_is_served_by_its_kind_with_the_schedulers_reason_as_its_raw():
    paused = said.waits_served("goal g-1 is paused", "goal_status", {"status": "paused"})
    assert paused["text"] == "Its goal is paused. Resume the goal to start it."
    assert paused["raw"] == "goal g-1 is paused" and paused["short"] == "goal is paused"
    again = said.waits_served("goal g-1 is active", "goal_status", {"status": "active"}, restarting=True)
    assert again["kind"] == "waits_goal_restarting" and said.refused(again["text"]) == []
    assert said.waits_served("r", "system_lane", {"slots": 0})["kind"] == "waits_system_lane_none"
    # A kind the table lacks is the scheduler's reason, cleaned.
    unknown = said.waits_served("the lane is closed", "some_new_kind")
    assert unknown["kind"] is None and unknown["text"] == "The lane is closed." and unknown["short"] == "waiting"


def test_the_planner_panels_sentences_are_served_and_the_consoles_cases_are_the_servers():
    """tests/updates_cases.json is what the planner serves with a goal's updates, for versions 1 and 2 and 60
    updates, so the console's tests draw the server's words. Rewrite it when a sentence changes."""
    served = said.updates_served({"then": 1, "now": 2, "most": 60})
    assert set(served) == set(said.UPDATES)
    for name, one in served.items():
        assert said.breaks(one["text"]) == [], name
        assert len(said.sentences(one["text"])) <= 2, name
        assert (
            "I am" in one["wordings"]["formal.low"]
            or "I " not in one["text"]
            or name in ("replaced", "capped", "paused", "planned")
        )
    assert "version 1" in served["replaced"]["text"] and "version 2" in served["replaced"]["text"]
    assert "60 updates" in served["capped"]["text"] and "writing" not in served["capped"]["text"]
    listed = json.loads((Path(__file__).parent / "updates_cases.json").read_text())
    assert listed == served, (
        "rewrite tests/updates_cases.json from said.updates_served({'then': 1, 'now': 2, 'most': 60})"
    )


def _answers(detail: str, handled: bool = True):
    from fastapi import FastAPI, HTTPException
    from fastapi.testclient import TestClient

    app = FastAPI()
    if handled:
        said.install_scrubber(app)

    @app.get("/x")
    def x():
        raise HTTPException(409, detail)

    return TestClient(app).get("/x")


def test_the_test_client_fails_an_error_answer_that_breaks_the_text_rule():
    """tests/conftest.py checks every error a test client is answered with, wherever the client is built."""
    assert _answers("The goal is paused. Resume it to carry on.").status_code == 409
    # An id a caller needs and a value in a code span are not sentences.
    assert _answers("goal g-0123456789ab is paused, so `max_parallel` stays. Resume it.").status_code == 409
    with pytest.raises(AssertionError, match="breaks the rule"):
        _answers("Muxxy retries it shortly. Reload the page.")
    with pytest.raises(AssertionError, match="breaks the rule"):
        _answers("the limit is max_goal_usd. Raise it.")


def test_the_test_client_fails_an_app_with_no_error_handler():
    with pytest.raises(AssertionError, match="no error handler"):
        _answers("The goal is paused. Resume it to carry on.", handled=False)


def test_the_task_manager_panel_fits_one_voice_budget_whatever_it_joins():
    """The panel's opening, its sentence and the count of tries together run to no more words than the detail
    allows, for every kind a decision is recorded with and for a long reason with none."""
    long = "the review loop ended without a clean review and " * 12
    bodies = [said.served(None, kind, {}) for kind in said.KINDS] + [said.served(long)]
    for body in bodies:
        for owner in said.PANEL_OPENS:
            for over, aside in ((False, False), (True, False), (False, True)):
                made = said.panel(body, owner, attempts=12, over=over, set_aside=aside)
                for key, text in made["said"]["wordings"].items():
                    most = said.WORDS[key.rsplit(".", 1)[-1]]
                    words = len(made["opening"].split()) + len(text.split())
                    assert words <= most, (body["kind"], owner, key, words, made["opening"], text)
    low = said.panel(said.served(long), "supervisor", attempts=2)
    assert low["opening"] == "I have this one."
    assert low["said"]["wordings"]["casual.low"].endswith("I have acted on it 2 times.")
    assert "acted" not in said.panel(said.served(long), "operator", attempts=2)["said"]["text"]


def test_the_panels_openings_are_the_ones_the_consoles_tests_draw():
    cases = json.loads((Path(__file__).parent / "panel_cases.json").read_text())
    assert cases == {
        "opens": said.PANEL_OPENS,
        "over": said.PANEL_OVER,
        "set_aside": said.PANEL_SET_ASIDE,
        "set_aside_asked": said.PANEL_SET_ASIDE_ASKED,
    }


def test_text_left_with_no_plain_sentence_serves_a_sentence_that_says_so():
    """A page's text whose every sentence breaks the rule is served as a kind saying so, with the text as written
    in `raw` for Details."""
    written = "Muxxy retries it shortly. It will merge soon."
    assert said.checked(written).strip() == ""
    served = said.not_plain(written)
    assert served["kind"] == "not_plain" and served["raw"] == written
    assert served["text"] == said.NOT_PLAIN and not said.breaks(served["text"])
    assert all(not said.breaks(text) for text in served["wordings"].values())


def test_a_cap_never_ends_on_a_period_the_reason_goes_on_from():
    assert said.capped("It stopped. Version 1.25 failed", 22) == "It stopped."
    assert said.capped("It stopped. It failed. More", 22) == "It stopped. It failed."


def test_a_pull_request_a_sentence_names_links_to_the_tasks_own():
    kind = next(k for k, known in said.KINDS.items() if "{pr}" in f"{known.what} {known.next}".lower())
    served = said.served(None, kind, {"number": 7})
    pulls = [r for r in served["refs"] if r["type"] == "pull_request"]
    assert pulls and pulls[0]["address"] == ""
    said.link_pull(served, "https://github.com/o/r/pull/7")
    assert pulls[0]["address"] == "https://github.com/o/r/pull/7"


def test_raw_by_marks_who_wrote_the_raw_in_every_served_shape() -> None:
    assert said.served("a reason")["raw_by"] == "muxxy"
    assert said.served("HTTP 500 from the API", raw_by="outside")["raw_by"] == "outside"
    assert said.served("please stop", raw_by="person")["raw_by"] == "person"
    assert said.served("x", raw_by="nobody")["raw_by"] == "muxxy"

    assert said.held_served("too big", "size")["raw_by"] == "muxxy"
    assert said.held_served("they wrote it", "size", "person")["raw_by"] == "person"
    assert said.held_served("odd", "unknown", "outside")["raw_by"] == "outside"

    assert said.waits_served("busy", "repo_area")["raw_by"] == "muxxy"
    assert said.waits_served("they wrote it", "repo_area", raw_by="person")["raw_by"] == "person"
    assert said.waits_served("odd", "unknown", raw_by="outside")["raw_by"] == "outside"

    assert said.fixed("Done.", "why")["raw_by"] == "muxxy"
    assert said.fixed("Done.", "their words", raw_by="person")["raw_by"] == "person"
    assert said.fixed("Done.", "503", raw_by="outside")["raw_by"] == "outside"


def test_the_cut_off_stop_has_its_sentence_and_next_step() -> None:
    sentence, step = said.STOPS["cut_off"]
    assert sentence == "The task's run was cut off: the model's reply hit its output limit before it made the change."
    assert step == "Retry it. If it is cut off again, split the issue."


# A run stopped for its disk use, recorded as a workflow records it. No diagnosis rule writes it, so its card's
# cause and fix are the diagnosis's own (supervisor/explain.py `_unmatched`).
DISK_LIMIT = {
    "id": "t-1",
    "name": "Settings data",
    "status": "failed",
    "status_reason": "DiskLimit: Muxxy stopped the run because its files held 11.0 GB",
    "reason_kind": "run_disk_limit",
    "reason_facts": {"cause": "DiskLimit"},
}
DISK_CAUSE = "Muxxy stopped the task's run because it wrote more to disk than one run may."


def test_a_failure_no_rule_writes_has_its_cards_cause_and_fix():
    from meta_harness.supervisor import explain

    found = explain.diagnose(DISK_LIMIT)
    assert found["kind"].startswith("other:"), "a rule writes the disk limit now: pick another failure"
    assert said.failure(DISK_LIMIT) == (found["cause"], found["fix"])
    assert said.failure(DISK_LIMIT)[0] == DISK_CAUSE
    # A kind STOPS has keeps its own sentence, and only a task with no diagnosis gets STOPS[""].
    assert said.stop({"kind": "limit", "cause": "x", "fix": "y"}) == said.STOPS["limit"]
    assert said.stop(None) == said.stop({"kind": "other:x"}) == said.STOPS[""]


def test_the_needs_list_and_the_task_manager_say_the_cards_cause():
    from meta_harness.planner import actions
    from meta_harness.supervisor import explain, failures, moves, rules

    found = explain.diagnose(DISK_LIMIT)
    cause, step = said.failure(DISK_LIMIT)
    # The Task Manager's decision, from the facts its pass reads (supervisor/loop.py), and its panel on the page.
    facts = rules.Facts(
        "failed",
        goal="active",
        failure=failures.PERMANENT,
        lift=failures.of(DISK_LIMIT).lift,
        diagnosis="other",
        diagnosis_cause=found["cause"],
        diagnosis_fix=found["fix"],
    )
    decision = rules.decide(facts)
    standing = {
        "owner": decision.owner,
        "situation": decision.situation,
        "reason": decision.reason,
        "moves": list(decision.moves),
        "said": said.served(decision.reason, decision.kind, decision.facts),
    }
    panel = moves.served(standing, DISK_LIMIT)["panel"]["said"]["text"]
    assert panel.startswith(cause) and "could not tell why" not in panel, panel
    goal = {"id": "g-1", "label": "mh:x", "status": "active", "autonomy": "standard"}
    link = {"ref": "mh:i-1", "state": "open", "task_id": "t-1"}
    [need] = actions.for_goal(goal, [link], [{**DISK_LIMIT, "standing": standing}])
    assert need["what"] == f"Settings data failed. {cause} {step}"


def test_a_stop_with_no_sentence_of_its_own_is_said_in_its_diagnosis_words():
    """The Task Manager's sentences for a failed task (`failed`, `set_aside`, `yolo_first_move`) take a stop STOPS
    lacks from `stop`, with the diagnosis's cause and fix the Task Manager recorded beside it."""
    words = {"stop": "other", "stop_cause": DISK_CAUSE, "stop_fix": "Edit the issue, then retry the task."}
    cause, step = said.stop({"kind": "other", "cause": words["stop_cause"], "fix": words["stop_fix"]})
    assert said.kind_text("failed", words) == f"{cause} {step}"
    for kind in ("set_aside", "yolo_first_move"):
        assert said.kind_text(kind, {**words, "cause": "failed"}).startswith(cause), kind
    # A stop recorded before its words were: the sentence for a task with no diagnosis, and no other fallback.
    assert said.kind_text("failed", {"stop": "other"}) == " ".join(said.STOPS[""])


def test_a_failed_record_no_rule_reads_names_its_line_as_its_card_does():
    """A record from before kinds that no rule reads: its cause is the line Muxxy recorded, in plain words, on the
    card and everywhere else."""
    from meta_harness.supervisor import explain

    reason = 'merge refused: GET /repos/o/r/pulls/12 {"mergeable_state": "dirty"} at 3f9a2c1d8e7b'
    task = {"id": "t-1", "status": "failed", "status_reason": reason}
    cause, step = said.failure(task)
    assert cause == "Muxxy recorded: merge refused." and said.leaks(cause) == []
    assert explain.diagnose(task)["cause"] == "Muxxy recorded: merge refused"
    assert step == explain.RETRY


def test_a_set_aside_task_opens_by_whether_it_asks_the_person_to_act():
    from meta_harness.supervisor import moves

    task = {"id": "t-1", "status": "review_unresolved"}
    standing = {"owner": "planner", "situation": "set_aside"}
    assert moves.asks("planner", "set_aside", standing, task)
    asked = said.panel({}, "planner", set_aside=True, asked=True)["opening"]
    assert asked == said.PANEL_SET_ASIDE_ASKED
    assert "needs you" in asked
    behind = {**task, "status_changed_at": "2030-01-02T00:00:00+00:00"}
    old = {**standing, "checked_at": "2030-01-01T00:00:00+00:00"}
    assert not moves.asks("planner", "set_aside", old, behind)
    assert said.panel({}, "planner", set_aside=True)["opening"] == "The goal goes on without it."


def test_a_set_aside_review_says_how_many_findings_are_open():
    one = said.kind_text("set_aside", {"cause": "review_unresolved", "findings_open": 1})
    assert "The review left one finding open" in one and "Retry" in one and "could not tell why" not in one
    none = said.kind_text("set_aside", {"cause": "review_unresolved_conflict"})
    assert "left findings open" in none and "could not tell why" not in none
    assert "could not tell why" in said.kind_text("set_aside", {"cause": "unknown"})


def test_a_run_of_checks_again_is_worded_by_one_kind_with_its_checks_named_and_no_commit():
    """The wait for a pull request's checks and the default branch's repair record why, what Muxxy did and what comes
    next from one said.py kind (remedy_words): the checks by name, how they stopped, and "them" for several."""
    from types import SimpleNamespace

    web = SimpleNamespace(name="Console web app", stop="time_limit", reason="exceeded 10m0s", limit_seconds=600)
    lost = SimpleNamespace(name="deploy", stop="lost_runner", reason="", limit_seconds=None)
    assert said.remedy_words("checks_started", said.started_facts([web]))[:2] == (
        "Console web app stopped at its 10-minute time limit",
        "Muxxy started it again",
    )
    api = SimpleNamespace(**{**vars(web), "name": "api"})
    assert said.remedy_words("checks_started", said.started_facts([web, api]))[:2] == (
        "Console web app, api stopped at their 10-minute time limit",
        "Muxxy started them again",
    )
    assert said.remedy_words("base_checks_started", said.started_facts([lost]))[0] == (
        "deploy stopped on the default branch before finishing: the machine running it stopped answering"
    )
    assert said.remedy_words("checks_rerun", said.named(["tests", "lint"]))[:2] == (
        "tests, lint failed",
        "Muxxy ran them again, since a check can fail by chance",
    )
    restarted = {"failed": ["lint"], **said.started_facts([web]), "number": 9, "base": "main"}
    assert said.remedy_words("checks_restarted", restarted)[0] == (
        "lint failed and Console web app stopped at its 10-minute time limit, and main has workflow changes this "
        "branch lacks"
    )
    for kind in ("checks_started", "checks_rerun", "checks_once_more", "checks_restarted", "base_checks_rerun"):
        words = said.remedy_words(kind, said.named(["tests"]))
        assert all(part and not part.endswith(".") and not said.leaks(part) for part in words), (kind, words)
