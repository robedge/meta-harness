"""One agent session of an installed tool, as the run events Muxxy records.

Each tool is started in the run's folder in its own headless mode and writes one JSON object a line. `command`
builds the tool's arguments, a reader turns its lines into the same few things (the model's words, a tool call,
its result, token counts, the end), and `Turns` turns those into the events the harness image sends for a pi run
(images/harness-pi/README.md, "Events"), so a task's Terminal, its record and its limits read both the same way.

A session is told not to push, and each tool keeps its own permission rules: one that may not write is started
in the tool's read-only mode.
"""

import json
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from meta_harness.local_clis import tools
from meta_harness.local_clis.tools import Tool

# Text, arguments and output longer than this arrive cut, as the harness image cuts them.
PREVIEW_CHARS = 2000
# The harness profile's thinking levels as Claude Code's and Codex's effort levels.
EFFORT = {"off": "low", "minimal": "low", "low": "low", "medium": "medium", "high": "high", "max": "high"}
# Each tool's own names for what it does, as the names pi's tools have, which the console and the record read.
TOOL_NAMES = {
    "Bash": "bash",
    "Read": "read",
    "Write": "write",
    "Edit": "edit",
    "MultiEdit": "edit",
    "NotebookEdit": "edit",
    "Grep": "grep",
    "Glob": "find",
    "LS": "ls",
    "shell": "bash",
    "delete": "edit",
    "glob": "find",
}
WRITING = ("write", "edit")
# What Claude Code may do with no one to ask: read and search always, edit only in a run that writes.
CLAUDE_READS = ("Read", "Glob", "Grep", "Bash")
CLAUDE_WRITES = ("Edit", "Write", "MultiEdit", "NotebookEdit")
# Never, in any run: the worker publishes a run's work, not its agent.
CLAUDE_NEVER = ("Bash(git push:*)", "Bash(gh:*)")


@dataclass(frozen=True)
class Asked:
    """What one session is started with."""

    tool: Tool
    program: str
    model: str
    system: str
    prompt: str
    folder: Path
    # Whether the run may change files: a coding run does, a review and a plan do not.
    writes: bool
    thinking: str | None = None
    # Folders the session reads besides its own.
    read_dirs: tuple[Path, ...] = ()


@dataclass(frozen=True)
class Said:
    """The model's words in one reply."""

    text: str


@dataclass(frozen=True)
class Called:
    """A tool call the model made."""

    call_id: str
    tool: str
    args: dict[str, Any]


@dataclass(frozen=True)
class Answered:
    """A tool call's result."""

    call_id: str
    is_error: bool
    output: str


@dataclass(frozen=True)
class Counted:
    """Tokens one model call used, where the tool says."""

    input_tokens: int = 0
    output_tokens: int = 0
    cached_input_tokens: int = 0


@dataclass(frozen=True)
class Ended:
    """The session's own account of its end. usd: the cost the tool reports, None when it reports none."""

    ok: bool
    text: str = ""
    error: str = ""
    usd: float | None = None
    # The whole session's tokens, when the tool gives them only at the end.
    total: Counted | None = None


Item = Said | Called | Answered | Counted | Ended


def command(asked: Asked) -> tuple[list[str], str | None]:
    """The program and arguments that start the session, and the text sent on its standard input, if any."""
    build = {"claude": _claude_command, "codex": _codex_command, "cursor": _cursor_command}[asked.tool.name]
    return build(asked)


def _model(flag: str, model: str) -> list[str]:
    """The arguments that name the model: none for a tool's own choice (tools.OWN_CHOICE), so the tool uses
    whatever the person set it to."""
    return [] if model == tools.OWN_CHOICE else [flag, model]


def _claude_command(asked: Asked) -> tuple[list[str], str | None]:
    allowed = [*CLAUDE_READS, *(CLAUDE_WRITES if asked.writes else ())]
    denied = [*CLAUDE_NEVER, *(() if asked.writes else CLAUDE_WRITES)]
    argv = [
        asked.program,
        "-p",
        "--output-format",
        "stream-json",
        "--verbose",
        *_model("--model", asked.model),
        "--permission-mode",
        "acceptEdits" if asked.writes else "default",
        "--allowedTools",
        ",".join(allowed),
        "--disallowedTools",
        ",".join(denied),
        "--append-system-prompt",
        asked.system,
    ]
    if asked.thinking:
        argv += ["--effort", EFFORT.get(asked.thinking, "medium")]
    for folder in asked.read_dirs:
        argv += ["--add-dir", str(folder)]
    return argv, asked.prompt


def _codex_command(asked: Asked) -> tuple[list[str], str | None]:
    argv = [
        asked.program,
        "exec",
        "--json",
        "--skip-git-repo-check",
        "--color",
        "never",
        "-s",
        "workspace-write" if asked.writes else "read-only",
        *_model("-m", asked.model),
        "-C",
        str(asked.folder),
    ]
    if asked.thinking:
        argv += ["-c", f"model_reasoning_effort={EFFORT.get(asked.thinking, 'medium')}"]
    # Codex has no system prompt argument: the frame and the task go in as one text.
    return [*argv, "-"], f"{asked.system}\n\n{asked.prompt}"


def _cursor_command(asked: Asked) -> tuple[list[str], str | None]:
    argv = [
        asked.program,
        "-p",
        "--output-format",
        "stream-json",
        *_model("--model", asked.model),
        "--trust",
        "--workspace",
        str(asked.folder),
    ]
    if asked.writes:
        # Without it Cursor proposes changes and commands in this mode and applies none.
        argv.append("--force")
    return [*argv, f"{asked.system}\n\n{asked.prompt}"], None


def _text_of(content: Any) -> str:
    """The text of a message's content, which is a string or a list of blocks."""
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return "".join(str(b.get("text") or "") for b in content if isinstance(b, dict) and b.get("type") == "text")
    return ""


def _count(usage: Any) -> Counted:
    held = usage if isinstance(usage, dict) else {}

    def number(key: str) -> int:
        value = held.get(key)
        return value if isinstance(value, int) and not isinstance(value, bool) else 0

    cached = number("cache_read_input_tokens") or number("cached_input_tokens")
    return Counted(
        input_tokens=number("input_tokens") + number("cache_creation_input_tokens"),
        output_tokens=number("output_tokens"),
        cached_input_tokens=cached,
    )


def _claude_reader() -> Callable[[dict[str, Any]], list[Item]]:
    """Claude Code's `stream-json` lines: `assistant` messages of text and tool_use blocks, `user` messages of
    tool results, and a last `result` with the cost and the token totals."""
    counted: set[str] = set()

    def read(line: dict[str, Any]) -> list[Item]:
        kind = line.get("type")
        message = line.get("message") if isinstance(line.get("message"), dict) else {}
        blocks = message.get("content") if isinstance(message.get("content"), list) else []
        items: list[Item] = []
        if kind == "assistant":
            for block in blocks:
                if not isinstance(block, dict):
                    continue
                if block.get("type") == "text" and str(block.get("text") or "").strip():
                    items.append(Said(str(block["text"])))
                elif block.get("type") == "tool_use":
                    args = block.get("input") if isinstance(block.get("input"), dict) else {}
                    items.append(Called(str(block.get("id") or ""), str(block.get("name") or ""), args))
            # One reply arrives as several lines with one id, each carrying the same usage: counted once.
            reply = str(message.get("id") or "")
            if message.get("usage") and reply not in counted:
                counted.add(reply)
                items.append(_count(message["usage"]))
        elif kind == "user":
            for block in blocks:
                if isinstance(block, dict) and block.get("type") == "tool_result":
                    items.append(
                        Answered(
                            str(block.get("tool_use_id") or ""),
                            block.get("is_error") is True,
                            _text_of(block.get("content")),
                        )
                    )
        elif kind == "result":
            ok = line.get("subtype") == "success" and line.get("is_error") is not True
            usd = line.get("total_cost_usd")
            text = str(line.get("result") or "")
            items.append(
                Ended(
                    ok=ok,
                    text=text if ok else "",
                    error="" if ok else (text or str(line.get("subtype") or "the session ended with an error")),
                    usd=float(usd) if isinstance(usd, (int, float)) and not isinstance(usd, bool) else None,
                    # The session's totals: a reply's own line counts its output before it is whole.
                    total=_count(line["usage"]) if isinstance(line.get("usage"), dict) else None,
                )
            )
        return items

    return read


def _codex_reader() -> Callable[[dict[str, Any]], list[Item]]:
    """Codex's `exec --json` lines: `item.started` and `item.completed` for each message, command and file
    change, then `turn.completed` with the token counts, or `turn.failed`."""
    last = ""

    def read(line: dict[str, Any]) -> list[Item]:
        nonlocal last
        kind = line.get("type")
        item = line.get("item") if isinstance(line.get("item"), dict) else {}
        what, item_id = item.get("type"), str(item.get("id") or "")
        if kind == "item.started" and what == "command_execution":
            return [Called(item_id, "bash", {"command": str(item.get("command") or "")})]
        if kind == "item.completed":
            if what == "agent_message":
                last = str(item.get("text") or "")
                return [Said(last)] if last.strip() else []
            if what == "command_execution":
                code = item.get("exit_code")
                return [Answered(item_id, code not in (0, None), str(item.get("aggregated_output") or ""))]
            if what == "file_change":
                changes = [c for c in item.get("changes") or [] if isinstance(c, dict) and c.get("path")]
                failed = item.get("status") == "failed"
                out: list[Item] = []
                for n, change in enumerate(changes):
                    call_id = f"{item_id}.{n}"
                    out.append(Called(call_id, "edit", {"path": str(change["path"]), "kind": change.get("kind")}))
                    out.append(Answered(call_id, failed, ""))
                return out
            return []
        if kind == "turn.completed":
            return [Ended(ok=True, text=last, total=_count(line.get("usage")))]
        if kind in ("turn.failed", "error"):
            error = line.get("error") if isinstance(line.get("error"), dict) else {}
            return [Ended(ok=False, error=str(error.get("message") or line.get("message") or "Codex failed"))]
        return []

    return read


def _cursor_call(held: Any) -> tuple[str, dict[str, Any], Any]:
    """A Cursor tool call's name, arguments and result, from its one key, such as `shellToolCall`."""
    if not isinstance(held, dict) or not held:
        return "tool", {}, None
    key, body = next(iter(held.items()))
    body = body if isinstance(body, dict) else {}
    args = body.get("args") if isinstance(body.get("args"), dict) else {}
    return key.removesuffix("ToolCall"), args, body.get("result")


def _cursor_reader() -> Callable[[dict[str, Any]], list[Item]]:
    """Cursor's `stream-json` lines: `assistant` messages, `tool_call` lines that start and complete, and a last
    `result`."""

    def read(line: dict[str, Any]) -> list[Item]:
        kind = line.get("type")
        if kind == "assistant":
            message = line.get("message") if isinstance(line.get("message"), dict) else {}
            text = _text_of(message.get("content"))
            return [Said(text)] if text.strip() else []
        if kind == "tool_call":
            name, args, result = _cursor_call(line.get("tool_call"))
            call_id = str(line.get("call_id") or "")
            if line.get("subtype") == "started":
                return [Called(call_id, name, args)]
            if line.get("subtype") == "completed":
                held = result if isinstance(result, dict) else {}
                failed = "error" in held or "rejected" in held
                body = next(iter(held.values()), "") if held else ""
                return [Answered(call_id, failed, body if isinstance(body, str) else json.dumps(body))]
            return []
        if kind == "result":
            ok = line.get("subtype") == "success" and line.get("is_error") is not True
            text = str(line.get("result") or "")
            return [
                Ended(
                    ok=ok,
                    text=text if ok else "",
                    error="" if ok else (text or "Cursor ended with an error"),
                    total=_count(line.get("usage")) if line.get("usage") else None,
                )
            ]
        return []

    return read


READERS = {"claude": _claude_reader, "codex": _codex_reader, "cursor": _cursor_reader}


def reader(tool: Tool) -> Callable[[str], list[Item]]:
    """What reads one line of the tool's output. A line that is not a JSON object says nothing."""
    read = READERS[tool.name]()

    def of_line(line: str) -> list[Item]:
        try:
            held = json.loads(line)
        except ValueError:
            return []
        return read(held) if isinstance(held, dict) else []

    return of_line


def preview(value: Any) -> Any:
    """Text as it is, or cut to its first PREVIEW_CHARS with how long it was."""
    text = value if isinstance(value, str) else json.dumps(value)
    if len(text) <= PREVIEW_CHARS:
        return value
    return {"truncated": True, "chars": len(text), "preview": text[:PREVIEW_CHARS]}


def named(tool: str) -> str:
    """A tool's name as pi names the same tool."""
    return TOOL_NAMES.get(tool, tool.lower())


def _path_of(args: dict[str, Any]) -> str:
    return str(args.get("file_path") or args.get("path") or args.get("notebook_path") or "")


@dataclass
class Turns:
    """Turns what a session says into run events, counting its turns and tokens.

    A turn is one reply of the model and the tool calls it made. A reply that comes after a tool's result starts
    the next turn. engine, model: what the session runs on, for each turn's `model_call`. folder: the run's
    folder, so a changed file is named by its path in the repository.
    """

    engine: str
    model: str
    folder: Path
    turn: int = 0
    input_tokens: int = 0
    output_tokens: int = 0
    cached_input_tokens: int = 0
    calls: int = 0
    # The last reply's words: the run's answer when it called no tool.
    text: str = ""
    ended: Ended | None = None
    _open: bool = False
    _answered: bool = False
    _texts: list[str] = field(default_factory=list)
    _calls: dict[str, Called] = field(default_factory=dict)
    _turn_calls: list[str] = field(default_factory=list)
    _turn_counted: Counted | None = None

    def take(self, item: Item) -> list[tuple[str, dict[str, Any]]]:
        """The events one thing a session said comes to, each as its type and its data."""
        events: list[tuple[str, dict[str, Any]]] = []
        if isinstance(item, (Said, Called)) and (not self._open or self._answered):
            events += self._close()
            self.turn += 1
            self._open = True
            events.append(("turn_started", {"turn": self.turn}))
        if isinstance(item, Said):
            self._texts.append(item.text)
            events.append(("model_text", {"turn": self.turn, "text": preview(item.text)}))
        elif isinstance(item, Called):
            tool = named(item.tool)
            self._calls[item.call_id] = Called(item.call_id, tool, item.args)
            self._turn_calls.append(tool)
            events.append(("tool_call", {"tool_call_id": item.call_id, "tool": tool, "args": preview(item.args)}))
        elif isinstance(item, Answered):
            self._answered = True
            call = self._calls.pop(item.call_id, None)
            tool = call.tool if call else "tool"
            events.append(
                (
                    "tool_result",
                    {
                        "tool_call_id": item.call_id,
                        "tool": tool,
                        "is_error": item.is_error,
                        "output": preview(item.output),
                        "duration_ms": 0,
                    },
                )
            )
            path = _path_of(call.args) if call and tool in WRITING and not item.is_error else ""
            if path:
                events.append(("file_changed", {"path": self._relative(path), "tool": tool}))
        elif isinstance(item, Counted):
            self._turn_counted = item
        elif isinstance(item, Ended):
            self.ended = item
            events += self._close()
            if item.total:
                # A tool that counts only at the end: its figure is the whole session's.
                self.input_tokens = item.total.input_tokens
                self.output_tokens = item.total.output_tokens
                self.cached_input_tokens = item.total.cached_input_tokens
        return events

    def finish(self) -> list[tuple[str, dict[str, Any]]]:
        """The events that close a session whose output stopped with a turn open."""
        return self._close()

    def _relative(self, path: str) -> str:
        try:
            return str(Path(path).resolve().relative_to(self.folder.resolve()))
        except ValueError:
            return path

    def _close(self) -> list[tuple[str, dict[str, Any]]]:
        if not self._open:
            return []
        text = "\n\n".join(self._texts)
        self.text = text
        counted = self._turn_counted or Counted()
        self.calls += 1
        self.input_tokens += counted.input_tokens
        self.output_tokens += counted.output_tokens
        self.cached_input_tokens += counted.cached_input_tokens
        events = [
            (
                "model_call",
                {
                    "turn": self.turn,
                    "engine": self.engine,
                    "model": self.model,
                    "served_by_fallback": False,
                    "finish_reason": "tool_use" if self._turn_calls else "complete",
                    "tool_calls": list(self._turn_calls),
                    "input_tokens": counted.input_tokens,
                    "output_tokens": counted.output_tokens,
                    "cached_input_tokens": counted.cached_input_tokens,
                    # A signed-in tool is paid for by its own plan: no call has a price of its own.
                    "usd": 0,
                },
            ),
            (
                "turn_finished",
                {
                    "turn": self.turn,
                    "stop_reason": "tool_use" if self._turn_calls else "stop",
                    "text": preview(text),
                    "tool_calls": len(self._turn_calls),
                    "text_shown": bool(text),
                },
            ),
        ]
        self._open, self._answered, self._texts, self._turn_calls, self._turn_counted = False, False, [], [], None
        return events
