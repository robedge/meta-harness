"""A failed task that no diagnosis rule writes still names its recorded cause and the move that lifts it
(supervisor/explain.py `_unmatched`): the cause in said.py's sentence for the record's kind, and the fix from
failures.Read.lift, the same move a failed task's buttons offer first (moves.ranked)."""

from pathlib import Path

import pytest

from meta_harness import outside, said
from meta_harness.supervisor import explain, failures, moves
from meta_harness.supervisor.rules import Facts

from .test_causes import _task

# The words the fallback used to end on, which named no cause and no step.
VAGUE = "once the cause is fixed"


def _unmatched_causes() -> list[str]:
    """The causes whose recorded example no rule writes, so the fallback says them."""
    return sorted(name for name in failures.CAUSES if explain.diagnose(_task(name))["kind"].startswith("other:"))


def test_some_recorded_causes_reach_the_fallback():
    assert {"DiskLimit", "NoModelKey", "PlannerUnavailable"} <= set(_unmatched_causes())


@pytest.mark.parametrize("cause", _unmatched_causes())
def test_a_cause_no_rule_writes_names_its_sentence_and_its_move(cause: str):
    task = _task(cause)
    found = explain.diagnose(task)
    lift = failures.of(task).lift
    assert found["summary"] == "The task failed"
    assert found["cause"] == said.happened(task["reason_kind"], task["reason_facts"])
    if lift == failures.RUN:
        assert found["fix"] == explain.RETRY
    elif lift == failures.WAIT and failures.of(task).outside:
        # Muxxy waits for the system it names, and the card says to retry once that system answers.
        system = outside.get(failures.of(task).outside)
        assert found["fix"] == f"Retry the task once {system.called} answers again."
    elif lift == failures.PERSON:
        # A person's step no button takes, and no diagnosis to name it: the cause's own sentence says it when it has
        # one, such as raising the goal's budget, else the card says it in general words.
        own = said.KINDS[cause].next if cause in said.KINDS else explain.PERSONS_STEP
        assert found["fix"] == own
    elif failures.of(task).unmerged:
        # Muxxy waits for the change the run needs, as the Task Manager's standing says: no step is a person's.
        assert found["fix"] == said.KINDS["waits_for_work"].next
        assert "retry" not in found["fix"].lower()
    else:
        # The move that lifts it, as its button says it, then the retry its buttons offer next.
        assert found["fix"] == f"{moves.MOVES[lift]} Then retry the task."
        first = moves.ranked("failed", Facts("failed", goal="active", failure=failures.PERMANENT, lift=lift))
        assert first[:2] == (lift, "retry")


def test_a_disk_limit_names_the_disk_and_the_issue_to_edit():
    found = explain.diagnose(_task("DiskLimit"))
    assert found["cause"] == "Muxxy stopped the task's run because it wrote more to disk than one run may."
    assert found["fix"].startswith("Open the task's issue on the code host, to edit what it asks for.")
    assert found["remedies"] == ["issue", "task", "retry"]


def test_a_missing_model_key_names_the_setting_that_adds_one():
    found = explain.diagnose(_task("NoModelKey"))
    assert found["cause"] == "The task has no model key to run with."
    assert found["fix"] == "Open Settings at Model keys, to add a model key. Then retry the task."


def test_a_spend_limit_recorded_with_words_no_rule_matches_gets_the_spend_limits_card():
    """A spend limit used up, recorded with words no rule matches: the cause names its diagnosis whatever the words
    say (explain.WORDLESS), so the card is the one a record whose words name the spend limit gets, with Retry at a
    higher limit as its step."""
    task = {
        "status": "failed",
        "status_reason": "the task stopped",
        "reason_kind": "spend_limit_used",
        "reason_facts": {"usd": "$5.00", "runs": 3},
    }
    assert failures.of(task).lift == failures.PERSON
    found = explain.diagnose(task)
    named = explain.diagnose({**task, "status_reason": "the task spent its spend limit"})
    assert (found["kind"], found["summary"]) == ("spend_limit", "The task used up its spend limit")
    assert (found["fix"], found["remedies"]) == (named["fix"], named["remedies"])
    assert "retry_more" in found["remedies"]


def test_a_failure_that_waits_on_an_outside_system_names_it():
    reason = "GitHub API error: 502 bad gateway, GitHub is down"
    assert failures.from_words(reason).lift == failures.WAIT
    found = explain.of_reason(reason)
    assert found["fix"] == "Retry the task once GitHub answers again."
    assert found["cause"] == f"Muxxy recorded: {reason}"


def test_a_failure_with_no_record_says_its_line_and_the_retry():
    found = explain.diagnose({"status": "failed", "status_reason": "something odd"})
    assert (found["cause"], found["fix"]) == ("Muxxy recorded: something odd", explain.RETRY)


def _every_diagnosis() -> list[dict]:
    """A diagnosis of every recorded cause, an unknown failure, an unresolved review and the records above."""
    found = [explain.diagnose(_task(name)) for name in failures.CAUSES]
    found += [explain.of_reason("an unexpected stop"), explain.of_reason("an unexpected stop", unresolved=True)]
    found += [explain.of_reason(""), explain.of_reason("GitHub API error: 502 bad gateway, GitHub is down")]
    found.append(
        explain.diagnose(
            {"status": "failed", "status_reason": "x", "reason_kind": "spend_limit_used", "reason_facts": {}}
        )
    )
    return found


def test_no_diagnosis_tells_a_person_to_wait_for_an_unnamed_fix():
    for diagnosis in _every_diagnosis():
        for part in ("summary", "cause", "fix"):
            assert VAGUE not in diagnosis[part], diagnosis
            assert said.breaks(diagnosis[part]) == [], (part, diagnosis[part])
    assert VAGUE not in Path(explain.__file__).read_text()
