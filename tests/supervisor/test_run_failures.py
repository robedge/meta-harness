# Created by the meta-harness in run t-4fc20f05bf0c:run-1 on harness:pi-lean/claude:claude-sonnet-5-5.

"""of_run: one answer for a run's failure, and the module's imports stay standard-library for the workflow sandbox."""

import ast
import sys
import types
from dataclasses import replace
from pathlib import Path

import pytest

from meta_harness.supervisor import failures, loop, rules


@pytest.mark.parametrize(
    ("error_type", "end_reason"),
    [
        ("TimeoutError", ""),
        ("WorkerShutdown", ""),
        ("SandboxUnavailable", ""),
        ("HarnessUnavailable", ""),
        ("GatewayUnavailable", ""),
        ("", "harness_error"),
        ("", "server_shutdown"),
    ],
)
def test_muxxy_failures_are_taken_up_again(error_type: str, end_reason: str) -> None:
    got = failures.of_run(error_type, end_reason, "x")
    assert (got.whose, got.step) == ("muxxy", "take_up_again")


def test_provider_failure_goes_to_the_next_candidate() -> None:
    got = failures.of_run("", "model_error", "ended FAILED (model_error)")
    assert (got.whose, got.step) == ("provider", "next_candidate")


@pytest.mark.parametrize("end_reason", ["max_turns", "cut_off", "spend_limit", "blocked", "needs_work", ""])
def test_work_failure_is_final_as_the_workflow_gives_it(end_reason: str) -> None:
    got = failures.of_run("", end_reason, "x")
    assert (got.whose, got.step) == ("work", "final")


def test_unknown_error_type_is_final() -> None:
    assert failures.of_run("CodeHostError", "", "clone failed").step == "final"


@pytest.mark.parametrize("error_type", ["ServiceLost", "ImageMissing"])
def test_a_run_the_same_sandbox_cannot_carry_starts_on_the_next_candidate_with_its_own(error_type: str) -> None:
    got = failures.of_run(error_type, "", "its database stopped, or its image is not here")
    assert (got.whose, got.step) == ("muxxy", "next_candidate")


@pytest.mark.parametrize(
    ("error_type", "end_reason", "step"),
    [
        ("TimeoutError", "", "next_candidate"),
        ("HarnessUnavailable", "", "next_candidate"),
        ("ServiceLost", "", "next_candidate"),
        ("ImageMissing", "", "next_candidate"),
        ("WorkerShutdown", "", "final"),
        ("CodeHostError", "", "final"),
        ("", "harness_error", "next_candidate"),
        ("", "model_error", "next_candidate"),
        ("", "max_turns", "final"),
        ("", "needs_work", "final"),
        ("", "", "final"),
    ],
)
def test_the_earlier_step_is_the_one_the_workflow_took_before_it_asked(error_type: str, end_reason: str, step: str):
    """A workflow from before patch run-failure-owner replays as it ran, so it must take the step it took then."""
    assert failures.earlier_step(error_type, end_reason) == step


CLEANUP_FAILED = {
    "id": "t-1",
    "status": "failed",
    "external_ref": "",
    "status_reason": "run 1 on harness:pi/claude:sonnet failed and its cleanup failed too, so it counts its whole "
    "$5.00 spend limit: run_harness failed (TimeoutError): activity StartToClose timeout",
    "reason_kind": "run_cleanup_failed",
    "reason_facts": {"run": 1, "usd": "$5.00"},
}


def _remedies_left(task: dict, monkeypatch: pytest.MonkeyPatch) -> dict:
    """What the Task Manager finds left for a failed task on the standard tier with every remedy's tries unused."""
    monkeypatch.setattr(loop, "last_tier", lambda events, task_id: "standard")
    monkeypatch.setattr(loop.ledger, "tries", lambda task_id, remedy: 0)
    monkeypatch.setattr(loop.ledger, "gave_way", lambda task_id, remedy: False)
    monkeypatch.setattr(loop, "remedy_tries", lambda policy, remedy: 1)
    monkeypatch.setattr(loop.routing, "task_policy", lambda: {})
    monkeypatch.setattr(loop.too_large, "too_large", lambda task, events: False)
    return loop.Supervisor._remedies_left(types.SimpleNamespace(events=None), task)  # type: ignore[arg-type]


def test_a_run_whose_cleanup_failed_is_a_persons_to_retry(monkeypatch: pytest.MonkeyPatch) -> None:
    """The run counted its whole spend limit, and every send-back of the Task Manager's carries what the task spent.
    So the Task Manager neither retries it nor tries a stronger model, at any level; a person's Retry gives the task
    its limit again."""
    found = failures.of(CLEANUP_FAILED)
    assert (found.kind, found.lift, found.outside, found.guessed) == (failures.PERMANENT, failures.PERSON, None, True)
    left = _remedies_left(CLEANUP_FAILED, monkeypatch)
    assert not left["stronger_left"] and not left["fix_again_left"]
    for autonomy in ("ask", "standard", "full", "yolo"):
        facts = rules.Facts(status="failed", goal="active", failure=found.kind, lift=found.lift, autonomy=autonomy)
        decision = rules.decide(replace(facts, **left))
        assert decision.owner != "supervisor" and decision.action not in ("retry", "retry_stronger"), autonomy


def test_another_stop_of_the_tasks_own_still_gets_a_stronger_model(monkeypatch: pytest.MonkeyPatch) -> None:
    changed_nothing = {**CLEANUP_FAILED, "status_reason": "pi changed nothing", "reason_kind": "nothing_changed"}
    found = failures.of(changed_nothing)
    assert not found.guessed
    left = _remedies_left(changed_nothing, monkeypatch)
    assert left["stronger_left"]
    facts = rules.Facts(status="failed", goal="active", failure=found.kind, lift=found.lift, cause=found.cause)
    assert rules.decide(replace(facts, **left)).action == "retry_stronger"


def _imported(path: str) -> set[str]:
    """The modules a file imports at its top level, as `meta_harness.x` for the package's own and by their first
    name for the rest."""
    tree = ast.parse(Path(path).read_text())
    return {
        (node.module or "") if isinstance(node, ast.ImportFrom) else alias.name
        for top in tree.body
        for node in ast.walk(top)
        if isinstance(node, ast.Import | ast.ImportFrom) and not isinstance(top, ast.FunctionDef)
        for alias in getattr(node, "names", [])[:1]
    }


def test_module_imports_only_the_standard_library() -> None:
    """The standard library, and check_endings.py, how a check ended, which imports only the standard library too."""
    from meta_harness import check_endings

    names = _imported(failures.__file__) - {"meta_harness.check_endings"}
    assert {name.split(".")[0] for name in names} <= set(sys.stdlib_module_names)
    assert {name.split(".")[0] for name in _imported(check_endings.__file__)} <= set(sys.stdlib_module_names)
