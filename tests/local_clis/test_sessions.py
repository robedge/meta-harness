"""What each tool's session is started with, and what its output lines become."""

import json
from pathlib import Path

import pytest

from meta_harness.local_clis import own_tools, session, tools


def asked(name: str, writes: bool, model: str = "m-1", thinking: str | None = None) -> session.Asked:
    return session.Asked(
        tool=tools.every()[name],
        program=f"/bin/{name}",
        model=model,
        system="SYSTEM",
        prompt="PROMPT",
        folder=Path("/work"),
        writes=writes,
        thinking=thinking,
    )


def test_claude_code_may_edit_only_in_a_run_that_writes_and_never_pushes():
    coding, stdin = session.command(asked("claude", writes=True, thinking="high"))
    review, _ = session.command(asked("claude", writes=False))

    assert stdin == "PROMPT" and coding[coding.index("--append-system-prompt") + 1] == "SYSTEM"
    assert coding[coding.index("--permission-mode") + 1] == "acceptEdits"
    assert "Edit" in coding[coding.index("--allowedTools") + 1]
    assert coding[coding.index("--effort") + 1] == "high"
    assert "Edit" in review[review.index("--disallowedTools") + 1]
    for argv in (coding, review):
        assert "Bash(git push:*)" in argv[argv.index("--disallowedTools") + 1]


def test_codex_is_held_to_its_workspace_or_to_reading():
    coding, stdin = session.command(asked("codex", writes=True))
    review, _ = session.command(asked("codex", writes=False))

    assert coding[:3] == ["/bin/codex", "exec", "--json"] and coding[-1] == "-"
    assert stdin == "SYSTEM\n\nPROMPT"
    assert coding[coding.index("-s") + 1] == "workspace-write" and review[review.index("-s") + 1] == "read-only"
    assert coding[coding.index("-C") + 1] == "/work"


def test_cursor_applies_changes_only_in_a_run_that_writes():
    coding, stdin = session.command(asked("cursor", writes=True))
    review, _ = session.command(asked("cursor", writes=False))

    assert stdin is None and coding[-1] == "SYSTEM\n\nPROMPT"
    assert "--force" in coding and "--force" not in review


@pytest.mark.parametrize("name", ["claude", "codex", "cursor"])
def test_the_tools_own_choice_of_model_names_none(name):
    argv, _ = session.command(asked(name, writes=True, model=tools.OWN_CHOICE))
    named, _ = session.command(asked(name, writes=True))

    assert "--model" not in argv and "-m" not in argv
    assert "m-1" in named


def events(name: str, lines: list[dict]) -> list[tuple[str, dict]]:
    read = session.reader(tools.every()[name])
    turns = session.Turns(engine=f"cli-{name}", model="m-1", folder=Path("/work"))
    out = []
    for line in lines:
        for item in read(json.dumps(line)):
            out += turns.take(item)
    return out + turns.finish()


CLAUDE = [
    {"type": "system", "subtype": "init"},
    {
        "type": "assistant",
        "message": {
            "id": "msg_1",
            "content": [{"type": "text", "text": "I read the file."}],
            "usage": {"input_tokens": 10, "output_tokens": 4, "cache_read_input_tokens": 100},
        },
    },
    {
        "type": "assistant",
        "message": {
            "id": "msg_1",
            "content": [{"type": "tool_use", "id": "t1", "name": "Edit", "input": {"file_path": "/work/a.py"}}],
            "usage": {"input_tokens": 10, "output_tokens": 4, "cache_read_input_tokens": 100},
        },
    },
    {"type": "user", "message": {"content": [{"type": "tool_result", "tool_use_id": "t1", "content": "ok"}]}},
    {
        "type": "assistant",
        "message": {
            "id": "msg_2",
            "content": [{"type": "text", "text": "Done."}],
            "usage": {"input_tokens": 20, "output_tokens": 2},
        },
    },
    {"type": "result", "subtype": "success", "is_error": False, "result": "Done.", "total_cost_usd": 0.12},
]


def test_claude_codes_lines_become_turns_calls_and_files():
    found = events("claude", CLAUDE)
    kinds = [kind for kind, _ in found]

    assert kinds.count("turn_started") == 2 and kinds.count("turn_finished") == 2
    call = next(data for kind, data in found if kind == "tool_call")
    assert call["tool"] == "edit"
    changed = next(data for kind, data in found if kind == "file_changed")
    assert changed["path"] == "a.py"
    # One reply in two lines carries its usage twice, and is counted once.
    counted = [data for kind, data in found if kind == "model_call"]
    assert sum(c["input_tokens"] for c in counted) == 30
    assert [data["text"] for kind, data in found if kind == "model_text"] == ["I read the file.", "Done."]


def test_codexs_lines_become_the_same_events():
    found = events(
        "codex",
        [
            {"type": "thread.started", "thread_id": "x"},
            {"type": "turn.started"},
            {"type": "item.started", "item": {"id": "i1", "type": "command_execution", "command": "ls"}},
            {
                "type": "item.completed",
                "item": {"id": "i1", "type": "command_execution", "exit_code": 0, "aggregated_output": "a.py"},
            },
            {
                "type": "item.completed",
                "item": {"id": "i2", "type": "file_change", "changes": [{"path": "/work/b.py", "kind": "update"}]},
            },
            {"type": "item.completed", "item": {"id": "i3", "type": "agent_message", "text": "Done."}},
            {"type": "turn.completed", "usage": {"input_tokens": 7, "output_tokens": 3, "cached_input_tokens": 5}},
        ],
    )

    assert [data["tool"] for kind, data in found if kind == "tool_call"] == ["bash", "edit"]
    assert [data["path"] for kind, data in found if kind == "file_changed"] == ["b.py"]
    assert [data["text"] for kind, data in found if kind == "model_text"] == ["Done."]


def test_cursors_lines_become_the_same_events():
    found = events(
        "cursor",
        [
            {"type": "assistant", "message": {"content": [{"type": "text", "text": "Looking."}]}},
            {
                "type": "tool_call",
                "subtype": "started",
                "call_id": "c1",
                "tool_call": {"shellToolCall": {"args": {"command": "ls"}}},
            },
            {
                "type": "tool_call",
                "subtype": "completed",
                "call_id": "c1",
                "tool_call": {"shellToolCall": {"args": {"command": "ls"}, "result": {"success": {"stdout": "a"}}}},
            },
            {"type": "result", "subtype": "success", "is_error": False, "result": "Looking."},
        ],
    )

    assert [data["tool"] for kind, data in found if kind == "tool_call"] == ["bash"]
    assert [data["is_error"] for kind, data in found if kind == "tool_result"] == [False]


def test_a_line_that_is_not_json_says_nothing():
    assert session.reader(tools.every()["claude"])("Warning: something on stdout") == []


REVIEW = {
    "verdict": "changes",
    "summary": "One problem.",
    "findings": [{"path": "a.py", "line": 3, "body": "This divides by zero. Check the divisor first."}],
}


def test_a_review_is_read_from_its_block_and_checked():
    text = f'I am done.\n<muxxy-tool name="submit_review">{json.dumps(REVIEW)}</muxxy-tool>'

    (call,) = own_tools.read(text, ["submit_review"])

    assert call.name == "submit_review" and not call.refused
    assert call.data["findings"][0] == {
        "path": "a.py",
        "line": 3,
        "body": REVIEW["findings"][0]["body"],
        "blocking": True,
    }
    assert own_tools.without(text) == "I am done."


@pytest.mark.parametrize(
    "body, names, why",
    [
        (json.dumps({**REVIEW, "findings": []}), ["submit_review"], "blocking finding"),
        (json.dumps({**REVIEW, "verdict": "fine"}), ["submit_review"], "clean or changes"),
        ("not json", ["submit_review"], "not JSON"),
        (json.dumps(REVIEW), ["blocked"], "no submit_review tool"),
    ],
)
def test_a_call_that_breaks_a_tools_rules_is_refused_with_the_reason(body, names, why):
    (call,) = own_tools.read(f'<muxxy-tool name="submit_review">{body}</muxxy-tool>', names)

    assert why in call.refused


def test_a_run_is_offered_only_its_profiles_tools():
    assert own_tools.offered(["read", "bash", "submit_review"], needs_work=False) == ["submit_review"]
    assert own_tools.offered(["read", "write"], needs_work=True) == ["blocked", "needs_work"]
    assert own_tools.offered(["read", "write"], needs_work=False) == ["blocked"]
    assert "create_issue" in own_tools.offered(["read", "create_issue"], needs_work=False)
