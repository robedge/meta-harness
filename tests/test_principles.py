"""The first principles (docs/technical-design.md, How Muxxy decides), held over every situation Muxxy can be in.

Nothing here is a hand-picked sample. The Task Manager's situations are walked from the code: every combination
of the facts a task has (tests/supervisor/test_rules.py `_base`), then every fact changed one at a time from
each distinct decision until no change reaches a new one, at every level of autonomy. The kinds a workflow
records are read from run_service/workflows.py itself, and the needs from planner/actions.py. A new situation
added without an owner, a sentence, a next step or a button fails one of these tests.
"""

import ast
import dataclasses
import functools
import itertools
import re
from pathlib import Path

import pytest
from source_strings import strings

from meta_harness import outside, said
from meta_harness.planner import actions
from meta_harness.supervisor import failures, moves, rules
from meta_harness.supervisor.rules import Facts, decide

# The walk (_walk) takes about 45s on a free core, and the first test in each worker pays for it. Under
# `pytest -n auto` on a busy runner it passed the 120s limit in pyproject.toml; the job's own limit still holds.
pytestmark = pytest.mark.timeout(360)

ROOT = Path(__file__).resolve().parents[1]
WORKFLOWS = ROOT / "src/meta_harness/run_service/workflows.py"
RULES = ROOT / "src/meta_harness/supervisor/rules.py"
# An activity records a few kinds on an event of their own, such as the base brought into a reviewed pull request.
ACTIVITIES = ROOT / "src/meta_harness/run_service/activities.py"
TONE_DETAILS = [
    {"tone": tone, "detail": detail} for tone in said.voice_settings.TONES for detail in said.voice_settings.DETAILS
]
FLAGS = (False, True)
# Every fact the rules read, with every value it takes: what one change at a time walks over.
FLIPS: dict[str, tuple] = {
    "status": rules.OPEN_STATUSES,
    "workflow": rules.WORKFLOWS,
    "pull": rules.PULLS,
    "goal": rules.GOALS,
    "waiting_on": rules.WAITING_ON,
    "autonomy": ("ask", "standard", "full", "yolo"),
    "failure": (*rules.FAILURES, "unread"),
    "mergeable": rules.MERGEABLE,
    "dependency": rules.DEPENDENCIES,
    "permission": ("", *rules.PERMISSIONS),
    # What lifts a stopped task's cause: one of each kind (failures.CAUSES lift).
    "lift": (failures.RUN, failures.WAIT, failures.PERSON, "edit_issue", "resolve_and_merge"),
    "outside": ("", "github_actions", "temporal", "model_gateway"),
    "needs_down": ((), ("temporal",), ("github_git",), (outside.RUN_NEEDS[-1],)),
    "number": (0, 903),
    "blocker": ("", "o/r#7"),
    "blocked_by": ("", "github_actions"),
    "missing_checks": ((), ("lint", "test")),
    "restart_retries": (0, 2),
    "head": ("", "0123456789abcdef"),
    # The cause a failed task or a review loop stopped on: every cause the table knows, and none it knows.
    "cause": ("", *failures.CAUSES),
    # What its card diagnosed, which a stop's sentence says: none, and one with a sentence of its own (said.py STOPS).
    "diagnosis": ("", "spend_limit"),
    # For one whose check's time limit is too low: the open issue that raises the repo's limit, and the default
    # branch's workflow commits its pull request does not stand on.
    "limit_issue": ("", "o/r#9"),
    "workflows_behind": ("", "0123abc"),
    **{
        name: FLAGS
        for name in (
            "cancel_requested",
            "admitted",
            "auto_merge",
            "held_for_operator",
            "unreviewed",
            "merge_asked",
            "stopped_by_switch",
            "drives_left",
            "restarted",
            "merge_refused_at_head",
            "stale",
            "after_outside",
            "unmerged",
            "base_moved",
            "retry_due",
            "failed_long_ago",
            "stronger_left",
            "fix_again_left",
            "retry_left",
            "start_over_left",
            "clean_review",
            "raise_left",
            "over_ceiling",
            "ended_outside",
            "security_refused",
            "own_limit",
            "split_left",
            "actions_down",
            "missing_long",
            "checks_restarted",
        )
    },
}


def _base():
    """Every combination of the facts every task has, as tests/supervisor/test_rules.py walks them."""
    for status, workflow, pull, goal, waiting_on, cancel, admitted, auto_merge in itertools.product(
        rules.OPEN_STATUSES, rules.WORKFLOWS, rules.PULLS, rules.GOALS, rules.WAITING_ON, FLAGS, FLAGS, FLAGS
    ):
        base = Facts(status, workflow, pull, goal, waiting_on, cancel, admitted, auto_merge)
        if status in ("ready", "review_unresolved") and pull == "open":
            for how, left, stale in itertools.product(rules.MERGEABLE, FLAGS, FLAGS):
                yield dataclasses.replace(base, mergeable=how, drives_left=left, stale=stale)
        else:
            yield base


def _key(facts: Facts, decision: rules.Decision) -> tuple:
    """What makes a decision new to the walk: who has the task, what is done and said, and the facts the
    principles read around it."""
    return (
        decision.owner,
        decision.situation,
        decision.kind,
        decision.action,
        decision.moves,
        facts.autonomy,
        facts.status,
        facts.goal,
        _obvious(facts),
        bool(facts.outside),
        bool(facts.needs_down),
        facts.waiting_on,
    )


@functools.cache
def _walk() -> tuple[tuple[Facts, rules.Decision], ...]:
    """Every distinct decision, with facts that reach it."""
    seen: dict[tuple, Facts] = {}
    found: list[tuple[Facts, rules.Decision]] = []
    todo: list[Facts] = []
    for facts in _base():
        decision = decide(facts)
        key = _key(facts, decision)
        if key not in seen:
            seen[key] = facts
            found.append((facts, decision))
            todo.append(facts)
    while todo:
        facts = todo.pop()
        for name, values in FLIPS.items():
            for value in values:
                if getattr(facts, name) == value:
                    continue
                changed = dataclasses.replace(facts, **{name: value})
                decision = decide(changed)
                key = _key(changed, decision)
                if key not in seen:
                    seen[key] = changed
                    found.append((changed, decision))
                    todo.append(changed)
    return tuple(found)


def _walked(owner: str | None = None) -> list[tuple[Facts, rules.Decision]]:
    return [(f, d) for f, d in _walk() if owner is None or d.owner == owner]


# --- Every kind has words, and every record has a kind ---


def _kinds_in(path: Path, call: str) -> set[str]:
    """The kinds a file records, read from its source: every string in a `kind=` argument of `call`, and in
    the first argument of `_because`."""
    found: set[str] = set()
    tree = ast.parse(path.read_text())
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call):
            continue
        name = getattr(node.func, "attr", None) or getattr(node.func, "id", None)
        kinds_at = (call, "replace", "_start_over", "_ask_after_stop")
        args = [k.value for k in node.keywords if k.arg == "kind"] if name in kinds_at else []
        if name == "_because" and node.args:
            args.append(node.args[0])
        if name == "_start_over" and len(node.args) > 2:
            args.append(node.args[2])
        for arg in args:
            found |= strings(arg)
    return found


def test_every_status_a_workflow_writes_and_every_decision_names_its_kind():
    """A reason recorded without a kind is read by the cleaner only, which removes just what it knows of."""
    for path, call in ((WORKFLOWS, "_task_status"), (RULES, "Decision")):
        for node in ast.walk(ast.parse(path.read_text())):
            name = getattr(getattr(node, "func", None), "attr", None) or getattr(
                getattr(node, "func", None), "id", None
            )
            if isinstance(node, ast.Call) and name == call:
                assert any(k.arg == "kind" for k in node.keywords), f"{path.name}:{node.lineno}: {call} with no kind"


def test_every_kind_recorded_has_its_sentence_and_every_sentence_is_recorded():
    from meta_harness.run_service import workflows

    # Named by a constant rather than written out: the set-aside, the outside wait, what only a person gives, the
    # stop each wait becomes once it goes stale, and the cause a review loop that ended on a check that stopped
    # records, which the Task Manager decides by.
    named = {
        rules.SET_ASIDE,
        rules.WAITS_ON_OUTSIDE,
        *(p[0] for p in rules.PERMISSIONS.values()),
        *rules.GOES_STALE.values(),
        *failures.CHECK_CAUSES,
    }
    run = _kinds_in(WORKFLOWS, "_task_status") | set(workflows.ERROR_KINDS.values()) | {workflows.UNKNOWN_ERROR}
    run |= set(failures.CHECK_CAUSES)
    decided = _kinds_in(RULES, "Decision") | named
    assert run - set(said.KINDS) == set(), "kinds a workflow records with no sentence"
    assert decided - set(said.KINDS) == set(), "kinds the Task Manager records with no sentence"
    on_events = {kind for kind in said.RUN_KINDS if f'"{kind}"' in ACTIVITIES.read_text(encoding="utf-8")}
    assert said.RUN_KINDS - run - on_events == set(), "sentences no workflow records"
    assert said.DECISION_KINDS - decided == set(), "sentences no rule records"
    assert set(rules.RULES) == set(said.DECISION_KINDS), "every decision's kind is in rules.RULES"


@pytest.mark.parametrize("kind", sorted(said.KINDS))
def test_every_kind_says_what_happened_and_what_comes_next_at_every_voice(kind: str):
    """Principle 10: two sentences at most at low detail. Nothing written for the log shows at any voice."""
    facts = {"number": 903, "checks": ["lint", "test"], "round": 2, "key": "VL-7", "files": ["ci.yml"]}
    assert said.KINDS[kind].what, kind
    assert said.KINDS[kind].next or kind == rules.WAITS_ON_OUTSIDE, f"{kind}: nothing says what comes next"
    for voice in TONE_DETAILS:
        for given in (facts, {}):
            text = said.say("raw words for the log", voice, kind, given).text
            assert text and "{" not in text, (kind, voice, text)
            assert said.leaks(text) == [], (kind, voice, text)
            if voice["detail"] == "low":
                assert len(said.sentences(text)) <= 2, (kind, text)
    low = said.say("", {"detail": "low"}, kind, facts).text
    high = said.say("", {"detail": "high"}, kind, facts).text
    assert len(low) <= len(high)


def test_a_record_with_no_kind_is_still_cleaned():
    old = "run 2 on harness:pi/claude:claude-sonnet-5-5 ended for good at 0123456789ab"
    assert said.served(old)["kind"] is None
    assert all(said.leaks(text) == [] for text in said.served(old)["wordings"].values())


# --- P1: every situation has an owner and a next step ---


def test_p1_every_situation_has_an_owner_and_a_next_step():
    reached: set[str] = set()
    for facts, decision in _walk():
        reached.add(decision.kind)
        rule = rules.RULES.get(decision.kind)
        assert rule, f"{decision.kind}: a decision with no entry in rules.RULES"
        assert decision.owner in rule.owners, (decision.kind, decision.owner)
        assert "*" in rule.situations or decision.situation in rule.situations, (decision.kind, decision.situation)
        if decision.owner == "operator":
            assert decision.ask, f"{decision.kind}: a person has it and is not told what to do"
        elif decision.owner in ("supervisor", "outside"):
            assert decision.action in rules.ACTIONS, f"{decision.kind}: the Task Manager has it and does nothing"
        else:
            assert said.KINDS[decision.kind].next, f"{decision.kind}: nobody says what comes next"
    assert set(rules.RULES) - reached == set(), "kinds in rules.RULES that no facts reach"


def test_p1_every_wait_of_the_task_managers_has_an_end():
    """A wait that nothing ends is a stop with no owner. One no outside system ends goes stale and asks a person
    (rules.GOES_STALE), and every other one ends by itself (rules.ENDS_ITSELF)."""
    waits = {d.situation for _, d in _walked("supervisor") if d.action == "wait"}
    assert waits == set(rules.GOES_STALE) | set(rules.ENDS_ITSELF), "a wait of the Task Manager's with no end"
    assert not set(rules.GOES_STALE) & set(rules.ENDS_ITSELF)
    for facts, decision in _walked("supervisor"):
        if decision.action == "wait" and decision.situation in rules.GOES_STALE:
            stale = decide(dataclasses.replace(facts, stale=True))
            assert stale.owner != "supervisor" or stale.action != "wait", f"{decision.kind}: stale and still a wait"


def test_p1_with_the_retry_remedy_off_no_retry_of_the_tasks_own_is_left_to_the_task_manager():
    """The task policy's `remedies.retry` at 0 turns the retry remedy off. A retry the Task Manager decided anyway
    would do nothing, and the task would sit with nobody. Only a try that is none of the task's own runs: after the
    outside system it waited on is back (principle 12), or after Muxxy's own service restarted (principle 13)."""
    for facts, _ in _walk():
        if facts.status != "failed":
            continue
        off = decide(dataclasses.replace(facts, retry_left=False))
        if off.owner == "supervisor" and off.action == "retry":
            assert off.situation == "retry_after_outside" or facts.restarted, f"{off.kind}: a retry with it off"


def test_p1_every_run_status_says_what_comes_next():
    for kind in said.RUN_KINDS:
        assert said.KINDS[kind].next, f"{kind}: a status change that says nothing of what comes next"


# --- P4: the obvious next step is taken without asking ---


def _obvious(facts: Facts) -> str:
    """The obvious step principle 4 names that these facts call for, with its tries left; empty for none."""
    parked = facts.status in ("ready", "review_unresolved") and facts.pull == "open"
    # A review loop that ended on a check that stopped, or on a cause only a person lifts, is decided by its cause
    # before a conflict (rules._parked): no model is sent for a failure that is not the work's, nor a run that would
    # stop the same way.
    by_cause = facts.cause in (*failures.CHECK_CAUSES, *failures.PERSON_LIFTS)
    parked = parked and not (facts.status == "review_unresolved" and by_cause)
    clear = not (facts.permission or facts.held_for_operator or facts.unreviewed or facts.security_refused)
    if parked and clear and facts.goal in rules.SWEPT and facts.drives_left:
        merges = facts.auto_merge or facts.status == "review_unresolved"
        if facts.mergeable == "conflict" and merges:
            return "conflict"
        if facts.status == "ready" and facts.auto_merge and facts.mergeable == "checks_failed":
            return "flaky_check"
        if facts.status == "ready" and facts.mergeable == "checks_stopped" and not facts.actions_down:
            # A check that stopped is started again whoever merges it, through the task's review loop.
            return "flaky_check"
        if facts.status == "ready" and facts.auto_merge and facts.mergeable == "clean":
            return "" if facts.merge_refused_at_head else "merge"
    failed = facts.status == "failed" and facts.goal in rules.RUNNABLE and not facts.permission
    # The task policy may turn the task's own retries off. One after Muxxy's own restart is none of its tries.
    retries = facts.retry_left or facts.restarted
    if failed and facts.unmerged:
        # A run that needs a change not merged yet: a new run stops the same way until the default branch moves.
        return "system_retry" if facts.base_moved and facts.drives_left and facts.retry_left else ""
    if failed and facts.after_outside:
        return "system_retry"
    # A failed task's cause the table knows decides first (rules._failed). One that is not the work's, and no wait's,
    # is asked of a person, and a wait for the repo's time limit is the planner's: no obvious step is Muxxy's. A
    # stronger model is sent only a failure that is the work's.
    serves = failures.stronger_serves(facts.cause)
    if facts.cause == failures.CHECK_LIMIT_LOW or not (serves or failures.CAUSES[facts.cause].lift == failures.WAIT):
        failed = False
    if failed and facts.failure == "transient" and facts.drives_left and not facts.failed_long_ago and retries:
        return "system_retry"
    stronger = facts.stronger_left and serves
    if failed and facts.failure == "permanent" and stronger and not facts.failed_long_ago:
        return "stronger"
    return ""


def test_p4_the_obvious_step_is_muxxys_at_every_level_that_does_not_ask():
    for facts, decision in _walk():
        step = _obvious(facts)
        if step and facts.autonomy != "ask":
            assert decision.owner != "operator", f"{step} asked of a person: {decision.kind} {facts}"
        if decision.owner == "operator" and facts.autonomy != "ask":
            assert not rules.RULES[decision.kind].obvious, decision.kind


def test_p4_each_obvious_step_principle_4_names_has_a_rule_that_takes_it():
    taken = {rule.obvious for rule in rules.RULES.values() if rule.obvious}
    assert taken == set(rules.OBVIOUS)
    for kind, rule in rules.RULES.items():
        if rule.obvious:
            assert rule.owners == ("supervisor",), kind


# --- P5: a failing step is not repeated without limit ---


def test_p5_every_step_that_repeats_has_a_limit_and_stops_at_it():
    for facts, decision in _walked("supervisor"):
        if decision.action not in rules.REPEATS:
            continue
        limit = rules.RULES[decision.kind].limit
        assert limit in rules.LIMITS, f"{decision.kind}: {decision.action} with no limit"
        used = decide(dataclasses.replace(facts, **{limit: rules.LIMITS[limit]}))
        assert (used.kind, used.action) != (decision.kind, decision.action), (
            f"{decision.kind}: {decision.action} is taken again once {limit} is used up"
        )


# --- P6: a person is asked only for what is theirs, with a button ---


READING = ("Open", "Read", "Look", "Check the")


def test_p6_every_ask_is_a_persons_with_a_button_and_never_reading():
    for facts, decision in _walked("operator"):
        assert not decision.ask.startswith(READING), f"{decision.kind}: {decision.ask}"
        assert decision.moves or decision.situation in rules.ON_THE_PAGE, f"{decision.kind}: an ask with no button"
        assert set(decision.moves) <= set(moves.MOVES), decision.moves
        if decision.kind != "asked_first":
            assert not rules.RULES[decision.kind].obvious, f"{decision.kind}: Muxxy's step asked of a person"
        text = said.say(decision.reason, {"detail": "low"}, decision.kind, decision.facts).text
        assert not re.search(r"(?:^|\. )(?:Open|Read|Look at|Check the)\b", text), (decision.kind, text)


def test_p6_every_need_has_a_button():
    for action in (*actions.ACTIONS, *actions.STATE_ACTIONS):
        assert actions.ASKS.get(action), f"{action}: a need with no button"


# --- P9: a spend limit is never passed ---


def test_p9_no_step_spends_past_a_limit_and_a_budget_goes_to_its_owner():
    for facts, decision in _walk():
        if facts.waiting_on != "budget" or facts.status not in ("running", "taken_over"):
            continue
        assert decision.action not in rules.SPENDS, f"{decision.kind}: spends while held at a limit"
        if decision.action == "raise_limit":
            assert facts.raise_left, "a raise past what the rules allow"
        if decision.owner == "operator":
            # The task's page holds the button that raises the limit or the budget.
            # A paused goal's task asks only for the goal's Resume, which its page also holds (VL-15209).
            assert decision.situation in rules.ON_THE_PAGE or decision.kind in ("asked_first", rules.PAUSED_WAITS), (
                decision.kind
            )
    assert actions.ASKS["raise_budget"], "a goal's budget is raised with a button"


# --- P10: two sentences at most ---


def test_p10_what_every_decision_says_fits_two_sentences():
    for _, decision in _walk():
        text = said.say(decision.reason, {"detail": "low"}, decision.kind, decision.facts).text
        assert len(said.sentences(text)) <= 2, (decision.kind, text)
        assert said.leaks(text) == [], (decision.kind, text)


# --- P12: a stop an outside system caused waits for it ---


def test_p12_a_stop_an_outside_system_caused_waits_for_it_asks_nobody_and_spends_nothing():
    for facts, decision in _walk():
        if decision.owner == "outside":
            assert decision.action == "wait" and decision.system in outside.IDS, decision
            assert not decision.ask and not decision.moves, decision
            continue
        if not facts.outside:
            continue
        before = decide(dataclasses.replace(facts, outside="", needs_down=()))
        if before.owner in ("workflow", "planner", "outside") or before.situation in rules.NOT_OUTSIDE:
            continue
        assert False, f"{before.kind}: caused by {facts.outside}, which is down, and not left to wait for it"


def test_p12_nothing_that_spends_starts_while_a_system_a_run_needs_is_down():
    for facts, decision in _walk():
        if facts.needs_down and decision.owner == "supervisor":
            spends = decision.action in rules.SPENDS and decision.action not in rules.HOST_ONLY
            assert not spends, f"{decision.kind}: {decision.action} while {facts.needs_down} is down"


# --- What Muxxy says: every channel that serves text for people, held to one rule (said.breaks) ---

AUTONOMIES = ("ask", "standard", "full", "yolo")
# Facts a sentence may name, and none: a sentence must read plainly with either.
NAMED = ({"number": 903, "checks": ["lint", "test"], "round": 2, "key": "VL-7", "files": ["ci.yml"]}, {})
# A recorded reason for each rule supervisor/explain.py matches, so the diagnosis each writes can be read.
DIAGNOSED = {
    "grant_spend_limit": "refused the run grant (422): spend_limit_usd 'input': '1000000.00'",
    "grant_refused": "refused the run grant (403)",
    "config": "HarnessConfigError: the profile names no model",
    "spend_limit": "the task spent its $5.00 spend limit after 3 runs",
    "cut_off": "run 1 on a candidate ended for good: ended ERROR (cut_off): the reply hit its limit",
    "no_change": "pi changed nothing",
    "limit": "the run ended (max_turns)",
    "model": "every candidate failed after 3 runs",
    "infrastructure": "the run ended (harness_error)",
    "clean_conflict": "review round 2 came back clean, and it conflicts with its base",
    "fix_rounds": "the review used its 3 fix rounds",
    "no_verdict": "the review got no verdict",
}


def _said_texts():
    """A task's served sentence: every kind, at every voice, with its facts named and without."""
    for kind in said.KINDS:
        for voice in TONE_DETAILS:
            for facts in NAMED:
                yield kind, said.say("", voice, kind, facts).text


def _standing_texts():
    """A standing's reason, ask and account, as a page cleans them (said.say), for every decision the rules
    reach at every autonomy."""
    for _, decision in _walk():
        for text in (decision.reason, decision.ask, decision.saw):
            if text:
                yield decision.kind, said.say(text).text


def _diagnosis_texts():
    """A failure's diagnosis (supervisor/explain.py): what each rule writes, what an unmatched reason gets,
    a budget hold, and an issue the planner refused."""
    from meta_harness.supervisor import explain

    assert {kind for kind, _ in explain.RULES} == set(DIAGNOSED), "a diagnosis rule with no sample reason here"
    found = [explain.of_reason(reason) for reason in DIAGNOSED.values()]
    found += [explain.of_reason("an unexpected stop"), explain.of_reason("an unexpected stop", unresolved=True)]
    found += [
        explain.of_reason(""),
        explain.refused("the issue has no ## Acceptance checks"),
        explain.refused("too vague"),
    ]
    found.append(explain.diagnose({"status": "running", "waiting_on": "budget", "status_reason": ""}))
    for diagnosis in found:
        kind = str(diagnosis["kind"]).split(":")[0]
        for part in ("summary", "cause", "fix"):
            yield kind, str(diagnosis[part])


def _need_texts():
    """A need's label and its sentence (planner/actions.py), for every action, wait and autonomy."""
    waits = ("", "budget", "operator_review", "review", "workflow_change", "other")
    link = {"ref": "o/r#7", "title": "Add a cache", "held_reason": "sized large: 14 files"}
    plan = {"version": 2, "drafts": [{}, {}], "invalid": True, "invalid_said": ["A task names no repo."]}
    for action in sorted({*actions.ASKS, *actions.ACTIONS, *actions.STATE_ACTIONS}):
        for autonomy in AUTONOMIES:
            goal = {"id": "g-1", "status": "active", "autonomy": autonomy, "max_usd": "10.00", "repos": []}
            for waiting in waits:
                task = {
                    "id": "t-1",
                    "name": "Add a cache",
                    "status": "failed",
                    "waiting_on": waiting,
                    "pr_url": "https://github.com/o/r/pull/9",
                    "status_reason": "the run ended (harness_error)",
                    "standing": {"reason": "the task waits on its goal", "ask": "Resume the goal."},
                }
                need = {"action": action}
                yield action, actions.asks(need, goal, task)
                yield action, actions.said(need, goal, link, task, plan)
            yield action, actions.said({"action": action}, goal, link, None, plan)


def _hold_texts():
    """Why an issue has not started, as a need says it (planner/actions.py `_held_said`): each known kind of
    hold, the two it finds by a word, and one it does not know."""
    reasons = [start for start, _ in actions._HELD]
    reasons += ["Muxxy may not change a workflow file here", "its author changed it after an operator read it", "?"]
    for reason in reasons:
        yield reason, actions._held_said(reason)


def _board_texts():
    """A card's line on a goal's Board (planner/board.py `says`), over where an issue stands, how its task
    ended, whether the goal ended, and what it waits on."""
    from meta_harness.planner import board

    wheres = ("queued", "running", "review", "stopped", "done")
    statuses = ("", "failed", "canceled", "review_unresolved")
    for where, status, ended, has_task in itertools.product(wheres, statuses, FLAGS, FLAGS):
        row = {"ref": "o/r#7", "task_status": status, "task_id": "t-1" if has_task else "", "state": "open"}
        yield where, board.says(row, where, {}, None, None, ended, None, set())
    row = {"ref": "o/r#7", "state": "open", "pr_url": "https://github.com/o/r/pull/9", "depends_on": ["o/r#8"]}
    others = {"o/r#8": {"state": "open"}}
    yield "review", board.says(row, "review", {}, None, None, False, None, set())
    yield "queued", board.says(row, "queued", others, None, None, False, None, set())
    yield "queued", board.says(row, "queued", others, None, None, False, None, {"o/r#8"})
    yield "need", board.says(row, "queued", {}, {"asks": "Merge"}, None, False, None, set())
    yield "refused", board.says({**row, "refused_reason": "too vague"}, "stopped", {}, None, None, False, None, set())
    yield (
        "split",
        board.says({**row, "split_into": ["o/r#9"], "replaced": True}, "done", {}, None, None, False, None, set()),
    )
    failed = {**row, "checks": {"state": "failed"}}
    yield "checks", board.says(failed, "running", {}, None, None, False, None, set())


def _goal_texts():
    """A goal's budget alert (planner/goal_moves.py), in each state and under each way a budget stops."""
    from meta_harness.planner import goal_moves

    statuses = ("active", "budget_exhausted")
    for spent, line, policy, status in itertools.product(
        ("10.50", "12.00"), (None, "11.00"), ("enforce", "track"), statuses
    ):
        goal = {
            "max_usd": "10.00",
            "cost_usd": spent,
            "budget_block_at": line,
            "budget_policy": policy,
            "status": status,
        }
        alert = goal_moves.budget_alert(goal)
        for part in ("words", "title", "says"):
            if alert[part]:
                yield alert["state"], str(alert[part])


def _outside_texts():
    """The one sentence about each outside system that is down (outside.py)."""
    for system in outside.SYSTEMS:
        yield system.id, outside.says(system)


def _remedy_texts():
    """What each remedy says it did and what comes next (supervisor/remedies), as a page cleans it."""
    from meta_harness.supervisor.remedies.registry import REMEDIES

    for remedy_id, remedy in REMEDIES.items():
        for text in (getattr(remedy, "did", ""), getattr(remedy, "next", "")):
            if text:
                yield remedy_id, said.say(text).text


# Every channel whose texts the code can list, with the function that yields each as (what it is of, text).
CHANNELS = {
    "said": _said_texts,
    "standing": _standing_texts,
    "diagnosis": _diagnosis_texts,
    "need": _need_texts,
    "hold": _hold_texts,
    "board": _board_texts,
    "goal": _goal_texts,
    "outside": _outside_texts,
    "remedy": _remedy_texts,
}
# The channels no test can list, each with why, and where its check runs instead (docs/technical-design.md, "What Muxxy says").
UNLISTED = {
    "held and refused reasons as recorded": "written by the sweep from an issue's own words; a page shows them under Details",
    "an API error's detail": "most are f-strings over the request; checked as served, by the services' error handler",
    "model-written text": "differs each time; checked in the writing pass before it is stored or served",
    "posts to a tracker or a code host": "go through outbound.prepare, which runs the writing pass",
}
# The texts that break the rule today, by channel and by what each is of. An issue that fixes one deletes its
# line. Nothing is added here: a new text that breaks the rule is fixed, not listed.
BREAKS_TODAY: set[tuple[str, str]] = set()


@functools.cache
def _channel_breaks() -> dict[tuple[str, str], str]:
    """Every (channel, what it is of) with a text that breaks the rule, and one such text."""
    found: dict[tuple[str, str], str] = {}
    for channel, texts in CHANNELS.items():
        for of, text in texts():
            if said.breaks(text):
                found.setdefault((channel, of), f"{text!r}: {said.breaks(text)}")
    return found


@pytest.mark.parametrize("channel", sorted(CHANNELS))
def test_every_channel_serves_text_and_none_breaks_the_rule(channel: str):
    """What Muxxy says: a sentence a person reads leaks nothing, predicts no outcome and promises no time
    without naming one, on every channel, at every voice and autonomy."""
    assert any(text for _, text in CHANNELS[channel]()), f"{channel}: the channel yields no text"
    new = {key: why for key, why in _channel_breaks().items() if key[0] == channel and key not in BREAKS_TODAY}
    assert new == {}, "a text that breaks the rule; fix its words, do not list it"


def test_a_text_that_no_longer_breaks_the_rule_leaves_the_list():
    gone = BREAKS_TODAY - set(_channel_breaks())
    assert gone == set(), "fixed, so delete its line from BREAKS_TODAY"
