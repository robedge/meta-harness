"""The models each signed-in tool offers, for the console's model fields.

Codex and Cursor are asked, since what they offer depends on the account. Neither answer sends a prompt. Claude
Code has no such list, so its models are the config file's. A tool that cannot be asked offers the config file's
models and says why.
"""

import json
import logging
import re
import subprocess
import threading
import time
from dataclasses import dataclass
from typing import Any

from meta_harness.local_clis import detect, tools
from meta_harness.local_clis.tools import Tool

log = logging.getLogger("meta_harness.local_clis")

ASK_SECONDS = 15.0
KEPT_SECONDS = 300.0
PAGES = 10
# One line of Cursor's `models`: `gpt-5.2 - GPT-5.2`, with `(current, default)` after the default's name.
CURSOR_LINE = re.compile(r"^\s*(?P<id>[A-Za-z0-9][\w.\-\[\]=,]*)\s+-\s+(?P<label>.+?)\s*$")


@dataclass(frozen=True)
class Offered:
    """A tool's models as {"id", "label"}, default first, and why the tool could not be asked, when it could not."""

    models: tuple[dict[str, str], ...]
    said: str = ""


class _Failed(Exception):
    """The tool did not list its models."""


def _codex(program: str) -> list[dict[str, str]]:
    """Codex's models, from a short-lived `codex app-server`: `initialize`, then `model/list` page by page."""
    try:
        process = subprocess.Popen(
            [program, "app-server"],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            text=True,
            env=detect.child_env(),
        )
    except OSError as err:
        raise _Failed(str(err)) from err
    # The read blocks, so a timer ends a Codex that never answers.
    timer = threading.Timer(ASK_SECONDS, process.kill)
    timer.start()
    assert process.stdin and process.stdout
    sent = 0

    def ask(method: str, params: dict[str, Any]) -> dict[str, Any]:
        nonlocal sent
        sent += 1
        process.stdin.write(json.dumps({"id": sent, "method": method, "params": params}) + "\n")
        process.stdin.flush()
        for line in process.stdout:
            try:
                answer = json.loads(line)
            except ValueError:
                continue
            if isinstance(answer, dict) and answer.get("id") == sent and "method" not in answer:
                if "error" in answer:
                    raise _Failed(f"Codex answered {method} with an error: {answer['error']}")
                return dict(answer.get("result") or {})
        raise _Failed(f"Codex ended before it answered {method}")

    try:
        ask("initialize", {"clientInfo": {"name": "muxxy", "title": "Muxxy", "version": "0"}, "capabilities": {}})
        process.stdin.write(json.dumps({"method": "initialized"}) + "\n")
        process.stdin.flush()
        found: list[dict[str, str]] = []
        cursor: str | None = None
        for _ in range(PAGES):
            page = ask("model/list", {"limit": 100, "includeHidden": False, **({"cursor": cursor} if cursor else {})})
            for entry in page.get("data") or []:
                name = str(entry.get("model") or entry.get("id") or "")
                if not name or entry.get("hidden") is True:
                    continue
                item = {"id": name, "label": str(entry.get("displayName") or name)}
                found.insert(0, item) if entry.get("isDefault") is True else found.append(item)
            cursor = page.get("nextCursor")
            if not cursor:
                break
        return found
    except (OSError, ValueError) as err:
        raise _Failed(str(err)) from err
    finally:
        timer.cancel()
        process.kill()
        process.wait()


def _cursor(program: str) -> list[dict[str, str]]:
    """Cursor's models, from the lines of `models`."""
    try:
        done = subprocess.run(
            [program, "models"],
            capture_output=True,
            text=True,
            timeout=ASK_SECONDS,
            env=detect.child_env(),
            stdin=subprocess.DEVNULL,
        )
    except (OSError, subprocess.SubprocessError) as err:
        raise _Failed(str(err)) from err
    found: list[dict[str, str]] = []
    for line in done.stdout.splitlines():
        match = CURSOR_LINE.match(line)
        if not match:
            continue
        label = re.sub(r"\s*\((?:current|default|current, default)\)\s*$", "", match["label"])
        item = {"id": match["id"], "label": label}
        found.insert(0, item) if "default" in line.rsplit("(", 1)[-1] and "(" in line else found.append(item)
    if not found:
        raise _Failed("Cursor listed no models")
    return found


def _with_own_choice(models: list[dict[str, str]]) -> tuple[dict[str, str], ...]:
    """A tool's own list with the model that leaves the choice to the tool first, once."""
    own = {"id": tools.OWN_CHOICE, "label": tools.OWN_CHOICE_LABEL}
    return (own, *(m for m in models if m["id"] != tools.OWN_CHOICE))


ASKED = {"codex": _codex, "cursor": _cursor}
_kept: dict[str, tuple[float, Offered]] = {}


def offered(tool: Tool, fresh: bool = False) -> Offered:
    """The models a tool offers now. One that is not ready offers none and says what to do. The last list a tool
    gave is kept when a later ask fails."""
    status = detect.status_of(tool.name, fresh)
    if status.state != detect.READY:
        return Offered((), status.said)
    held = _kept.get(tool.name)
    if held and not fresh and time.monotonic() - held[0] < KEPT_SECONDS:
        return held[1]
    ask = ASKED.get(tool.name)
    if ask is None:
        answer = Offered(tool.models)
    else:
        try:
            answer = Offered(_with_own_choice(ask(status.program)))
        except _Failed as err:
            log.warning("could not ask %s for its models: %s", tool.label, err, extra={"problem": "outside"})
            said = f"{tool.label} did not list its models, so this list may be out of date. Check again."
            answer = Offered(held[1].models if held and held[1].models else tool.models, said)
            if held:
                return answer
    _kept[tool.name] = (time.monotonic(), answer)
    return answer


def listed(fresh: bool = False) -> list[dict[str, Any]]:
    """Every tool with its state and its models, as the planner serves them. A model's `pair` is what a model
    field holds: `<engine>:<id>`."""
    out = []
    for tool in tools.every().values():
        status = detect.status_of(tool.name, fresh)
        answer = offered(tool)
        out.append(
            {
                **status.as_data(),
                "models": [{**m, "pair": f"{tool.engine}:{m['id']}"} for m in answer.models],
                "models_said": answer.said if status.state == detect.READY else "",
            }
        )
    return out
