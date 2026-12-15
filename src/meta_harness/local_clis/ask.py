"""One structured answer from an installed tool, for `ai.ask`.

The tool is started in an empty folder with no right to write, asked for one JSON object that fits the call's
schema, and its last reply is read as that object. `ai.ask` is the only caller: it has checked who pays and the
spend limits before, and records the call after.
"""

import json
import re
import subprocess
import tempfile
from pathlib import Path
from typing import Any

import jsonschema

from meta_harness import errors, prompts
from meta_harness.local_clis import detect, session, tools

FENCE = re.compile(r"^```[a-zA-Z]*\s*\n(?P<body>.*)\n```\s*$", re.DOTALL)


class NotReady(errors.SettingError):
    """The tool a model pair names is not installed, too old or signed out."""


class Failed(errors.OutsideError):
    """The tool did not answer, or its answer does not fit what was asked."""


def _object(text: str) -> Any:
    """The JSON a reply holds: the reply itself, the inside of its code fence, or its outermost braces."""
    text = text.strip()
    fenced = FENCE.match(text)
    if fenced:
        text = fenced["body"].strip()
    try:
        return json.loads(text)
    except ValueError:
        start, end = text.find("{"), text.rfind("}")
        if start == -1 or end <= start:
            raise
        return json.loads(text[start : end + 1])


def ask(
    engine: str, model: str, system: prompts.Piece, prompt: prompts.Piece, schema: dict[str, Any], seconds: float
) -> dict[str, Any]:
    """The tool's answer as `{"data": the object, "usd": the cost it reports or "0"}`.

    Raises:
        tools.ToolsOff, tools.NoSuchTool: The deployment uses no installed tools, or none has the engine.
        NotReady: The tool is not ready, with what to do.
        Failed: It did not end in time, ended with an error, or its answer is not the object asked for.
    """
    tool = tools.allowed(engine)
    status = detect.status_of(tool.name)
    if status.state != detect.READY:
        raise NotReady(f"A model is set to {tool.label}, which is not ready.", status.said)
    framed = prompts.render("local-ask", system=system, schema=json.dumps(schema, indent=1))
    with tempfile.TemporaryDirectory(prefix="muxxy-ask-") as folder:
        asked = session.Asked(
            tool=tool,
            program=status.program,
            model=model,
            system=str(framed),
            prompt=prompts.text_of(prompt),
            folder=Path(folder),
            writes=False,
        )
        argv, stdin = session.command(asked)
        try:
            done = subprocess.run(
                argv,
                input=stdin,
                stdin=None if stdin is not None else subprocess.DEVNULL,
                capture_output=True,
                text=True,
                timeout=seconds,
                cwd=folder,
                env=detect.child_env(),
            )
        except subprocess.TimeoutExpired as err:
            raise Failed(f"{tool.label} did not answer within {int(seconds)} seconds.") from err
        except OSError as err:
            raise Failed(f"{tool.label} could not be started: {err}") from err
    read = session.reader(tool)
    said, ended = "", None
    for line in done.stdout.splitlines():
        for item in read(line):
            if isinstance(item, session.Said):
                said = item.text
            elif isinstance(item, session.Ended):
                ended = item
    if ended is None or not ended.ok:
        why = (ended.error if ended else "") or done.stderr.strip()[-300:] or f"it ended with code {done.returncode}"
        raise Failed(f"{tool.label} did not finish its answer: {why}")
    try:
        data = _object(ended.text or said)
        jsonschema.validate(data, schema)
    except (ValueError, jsonschema.ValidationError) as err:
        why = err.message if isinstance(err, jsonschema.ValidationError) else str(err)
        raise Failed(f"{tool.label}'s answer is not the JSON object asked for: {why}") from err
    return {"data": data, "usd": str(ended.usd) if ended.usd is not None else "0"}
