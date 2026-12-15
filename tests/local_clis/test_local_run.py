"""A run on an installed tool, start to end, against a fake program: the events it records, how it ends, and
what stops it."""

import asyncio
import json

import pytest
from temporalio.exceptions import ApplicationError
from temporalio.testing import ActivityEnvironment

from meta_harness import ai
from meta_harness.local_clis import ask
from meta_harness.run_service import activities, local_run, routing, sandbox
from meta_harness.run_service.shared import Candidate, HarnessRequest
from meta_harness.work import Work

REF, RUN = "MH-1", "MH-1:run-1"


def candidate(engine: str = "cli-claude", tools: tuple[str, ...] = ("read", "write", "edit", "bash")) -> Candidate:
    profile = {"name": "local-lean", "runner": "local", "tools": list(tools), "max_turns": 5, "max_minutes": 1}
    return Candidate(
        label=f"harness:local-lean/{engine}:m-1", profile_name="local-lean", engine=engine, model="m-1", profile=profile
    )


@pytest.fixture
def runs(tmp_path, monkeypatch, fakes):
    monkeypatch.setattr(sandbox, "RUNS_DIR", tmp_path / "runs")
    sandbox.workspace_for(REF, RUN).mkdir(parents=True)
    recorded: list[dict] = []
    monkeypatch.setattr(activities, "_forward", lambda task_id, event: recorded.append(event))
    return recorded


async def run(request: HarnessRequest):
    progress = {"last_event_id": 0, "files_changed": [], "answer": None}
    return await ActivityEnvironment().run(local_run.run, request, 1, "wf-1", REF, progress, "")


def said(text: str, reply: str = "msg_1") -> dict:
    usage = {"input_tokens": 5, "output_tokens": 2}
    return {"type": "assistant", "message": {"id": reply, "content": [{"type": "text", "text": text}], "usage": usage}}


DONE = {"type": "result", "subtype": "success", "is_error": False, "result": "Done.", "total_cost_usd": 0.5}


async def test_a_run_records_its_turns_and_finishes_at_no_cost(runs, fakes):
    fakes.install("claude")
    fakes.prints([said("I changed the file."), DONE])

    result = await run(HarnessRequest(run_id=RUN, prompt="Do the task.", candidate=candidate(), task_id="t-1"))

    assert (result.status, result.end_reason) == ("FINISHED", "completed")
    assert result.usd == 0.0 and result.grant_spent_usd == "0" and result.tokens_in == 5
    kinds = [event["type"] for event in runs]
    assert kinds[0] == "turn_started" and kinds[-1] == "run_finished"
    assert [event["id"] for event in runs] == list(range(1, len(runs) + 1))
    assert runs[-1]["data"]["usage"]["reported_usd"] == 0.5 and runs[-1]["data"]["usage"]["usd"] == 0
    sent = fakes.sent()
    assert sent["stdin"] == "Do the task." and sent["cwd"] == str(sandbox.workspace_for(REF, RUN))
    assert not local_run.stop(REF, RUN), "the run's tool has ended, so there is nothing to stop"


async def test_a_reviews_verdict_ends_the_run_with_its_review(runs, fakes):
    fakes.install("claude")
    review = {"verdict": "clean", "summary": "It does what the task asks."}
    fakes.prints([said(f'Read it.\n<muxxy-tool name="submit_review">{json.dumps(review)}</muxxy-tool>'), DONE])

    result = await run(
        HarnessRequest(run_id=RUN, prompt="Review.", candidate=candidate(tools=("read", "submit_review")), task_id="t")
    )

    assert result.end_reason == "completed" and result.review["verdict"] == "clean"
    assert "review_submitted" in [event["type"] for event in runs]
    assert "muxxy-tool" not in json.dumps([e["data"] for e in runs if e["type"] == "model_text"])
    assert "--disallowedTools" in fakes.sent()["args"]


async def test_a_blocked_run_ends_blocked(runs, fakes):
    fakes.install("claude")
    blocked = {"what": "The checks need a database this machine lacks.", "needs": "Postgres on port 5432"}
    fakes.prints([said(f'<muxxy-tool name="blocked">{json.dumps(blocked)}</muxxy-tool>'), DONE])

    result = await run(HarnessRequest(run_id=RUN, prompt="Do it.", candidate=candidate()))

    assert (result.status, result.end_reason) == ("FINISHED", "blocked") and result.blocked[
        "needs"
    ] == "Postgres on port 5432"


async def test_a_refused_call_of_muxxys_tools_fails_the_run(runs, fakes):
    fakes.install("claude")
    fakes.prints([said('<muxxy-tool name="submit_review">{"verdict": "maybe"}</muxxy-tool>'), DONE])

    result = await run(
        HarnessRequest(run_id=RUN, prompt="Review.", candidate=candidate(tools=("read", "submit_review")))
    )

    assert (result.status, result.end_reason) == ("ERROR", "harness_error") and "clean or changes" in result.error


async def test_a_tool_that_ends_without_an_answer_is_a_model_error(runs, fakes, monkeypatch):
    fakes.install("codex")
    monkeypatch.setenv("FAKE_EXIT", "3")
    fakes.prints([{"type": "turn.failed", "error": {"message": "You have hit your usage limit."}}])

    result = await run(HarnessRequest(run_id=RUN, prompt="Do it.", candidate=candidate("cli-codex")))

    assert (result.status, result.end_reason) == ("ERROR", "model_error") and "usage limit" in result.error


async def test_a_run_past_its_turns_is_stopped(runs, fakes, monkeypatch):
    fakes.install("claude")
    monkeypatch.setenv("FAKE_HANGS", "1")
    monkeypatch.setattr(local_run, "BEAT_SECONDS", 0.2)
    lines = []
    for n in range(8):
        lines.append(said(f"Step {n}.", f"msg_{n}"))
        lines.append({"type": "user", "message": {"content": [{"type": "tool_result", "tool_use_id": "x"}]}})
    fakes.prints(lines)

    result = await asyncio.wait_for(run(HarnessRequest(run_id=RUN, prompt="Do it.", candidate=candidate())), 30)

    assert (result.status, result.end_reason) == ("ERROR", "max_turns")
    assert not local_run.stop(REF, RUN)


async def test_an_operators_stop_ends_the_run_as_stopped(runs, fakes, monkeypatch):
    fakes.install("claude")
    monkeypatch.setenv("FAKE_HANGS", "1")
    monkeypatch.setattr(local_run, "BEAT_SECONDS", 0.2)
    fakes.prints([said("Working.")])
    task = asyncio.create_task(run(HarnessRequest(run_id=RUN, prompt="Do it.", candidate=candidate())))  # noqa: RUF006
    for _ in range(100):
        await asyncio.sleep(0.1)
        if local_run.state_path(REF, RUN).is_file() and fakes.args.is_file():
            break

    local_run.stop_path(REF, RUN).touch()
    assert local_run.stop(REF, RUN)
    result = await asyncio.wait_for(task, 30)

    assert (result.status, result.end_reason) == ("FINISHED", "stopped_by_operator")


async def test_a_tool_that_is_not_ready_sends_the_task_to_its_next_model(runs, fakes):
    with pytest.raises(ApplicationError) as raised:
        await run(HarnessRequest(run_id=RUN, prompt="Do it.", candidate=candidate("cli-cursor")))

    assert raised.value.type == local_run.NOT_READY and raised.value.non_retryable
    assert "Cursor is not installed" in str(raised.value)


async def test_a_run_on_a_tool_is_refused_while_tools_are_off(runs, fakes, monkeypatch):
    fakes.install("claude")
    monkeypatch.setenv("MH_LOCAL_TOOLS", "off")

    with pytest.raises(ApplicationError) as raised:
        await run(HarnessRequest(run_id=RUN, prompt="Do it.", candidate=candidate()))

    assert raised.value.type == "HarnessConfigError"


def test_a_tools_engine_and_a_local_profile_go_together():
    sandboxed = Candidate("harness:pi-lean/cli-claude:m", "pi-lean", "cli-claude", "m", {"name": "pi-lean"})
    mixed = Candidate("harness:local-lean/claude:m", "local-lean", "claude", "m", {"runner": "local"})

    assert routing.runner_error(candidate()) is None
    assert "installed on this machine" in routing.runner_error(sandboxed)
    assert "sandbox profile" in routing.runner_error(mixed)
    assert local_run.is_local(candidate()) and not local_run.is_local(mixed)


SCHEMA = {"type": "object", "properties": {"size": {"enum": ["small", "large"]}}, "required": ["size"]}


def test_a_single_call_reads_the_tools_json_answer(fakes):
    fakes.install("claude")
    fakes.prints([said('```json\n{"size": "small"}\n```'), {**DONE, "result": '```json\n{"size": "small"}\n```'}])

    assert ask.ask("cli-claude", "m-1", "You size issues.", "Size this.", SCHEMA, 20)["data"] == {"size": "small"}
    sent = fakes.sent()
    assert "You size issues." in sent["args"][sent["args"].index("--append-system-prompt") + 1]


def test_an_answer_that_is_not_the_object_asked_for_fails(fakes):
    fakes.install("claude")
    fakes.prints([{**DONE, "result": '{"size": "enormous"}'}])

    with pytest.raises(ask.Failed, match="not the JSON object"):
        ask.ask("cli-claude", "m-1", "s", "p", SCHEMA, 20)


async def test_ai_ask_goes_to_the_tool_and_records_no_cost(fakes, monkeypatch):
    fakes.install("claude")
    fakes.prints([{**DONE, "result": '{"size": "large"}'}])
    recorded = []
    monkeypatch.setattr(ai.spend, "allow", lambda work, job: None)
    monkeypatch.setattr(ai.spend, "record", lambda work, job, cost, model, uses: recorded.append((job, cost, model)))

    answer = await ai.ask(Work.for_deployment("a test"), "size", "cli-claude:m-1", "s", "p", SCHEMA, max_tokens=100)

    assert answer.data == {"size": "large"} and answer.usd == "0"
    # Each feature reads the gateway's fields from the raw answer, and takes one that did not finish as a failure.
    assert answer.raw["finish_reason"] == "complete" and answer.raw["usd_cost"] == "0"
    assert recorded == [("size", "0", "cli-claude:m-1")]


async def test_ai_ask_says_what_a_tool_needs_when_it_is_not_ready(fakes, monkeypatch):
    monkeypatch.setattr(ai.spend, "allow", lambda work, job: None)

    with pytest.raises(ai.NoModel, match="Codex is not installed"):
        await ai.ask(Work.for_deployment("a test"), "size", "cli-codex:default", "s", "p", SCHEMA, max_tokens=100)
