"""What Muxxy knows of each installed tool, from config/local_tools.json, and whether it may use them.

A tool is named in a model pair by its engine: `cli-claude:sonnet` is the Sonnet model of Claude Code. Code names
no model: each tool's own are in the config file, or asked of the tool (`models.py`).

`MH_LOCAL_TOOLS` turns the tools on. It is off unless set to `on`, and any other value stops the service: a tool
runs as the person signed in to it, with their files and logins, so no deployment uses one by mistake.
"""

import json
from dataclasses import dataclass
from functools import cache
from pathlib import Path
from typing import Any

from meta_harness import environment, errors

CONFIG = Path(__file__).resolve().parents[3] / "config" / "local_tools.json"
ON, OFF = "on", "off"
# Every engine of an installed tool starts so, and no gateway engine does.
ENGINE_START = "cli-"


# The model that leaves the choice to the tool: a session started with it names no model, so it runs on
# whatever the person set the tool to. Every tool offers it, so a pair can be written for a tool whose own
# models this machine cannot list.
OWN_CHOICE = "default"
OWN_CHOICE_LABEL = "The tool's own choice"


class ToolsOff(errors.SettingError):
    """A model pair names an installed tool, and this deployment does not use them."""

    fix_at = "environment:MH_LOCAL_TOOLS"


class NoSuchTool(errors.SettingError):
    """A model pair names an engine that is no installed tool's."""


@dataclass(frozen=True)
class Tool:
    """One installed tool: its name here, what people call it, and how it is found and signed in to."""

    name: str
    label: str
    engine: str
    # The program's names, in the order looked for.
    programs: tuple[str, ...]
    min_version: str
    # What to do when it is missing, and the command that signs it in.
    install: str
    sign_in: str
    # The models offered when the tool cannot list its own, as {"id", "label"}.
    models: tuple[dict[str, str], ...]


@cache
def _read(path: Path) -> dict[str, Tool]:
    held = json.loads(path.read_text(encoding="utf-8"))["tools"]
    return {
        name: Tool(
            name=name,
            label=str(entry["label"]),
            engine=str(entry["engine"]),
            programs=tuple(entry["programs"]),
            min_version=str(entry["min_version"]),
            install=str(entry["install"]),
            sign_in=str(entry["sign_in"]),
            models=(
                {"id": OWN_CHOICE, "label": OWN_CHOICE_LABEL},
                *({"id": str(m["id"]), "label": str(m["label"])} for m in entry.get("models") or []),
            ),
        )
        for name, entry in held.items()
    }


def every() -> dict[str, Tool]:
    """Each tool by its name, in the order the config file lists them."""
    return dict(_read(CONFIG))


def is_local(engine: str) -> bool:
    """Whether an engine is an installed tool's, not the HTTP Gateway's."""
    return engine.startswith(ENGINE_START)


def of_engine(engine: str) -> Tool:
    """The tool an engine names.

    Raises:
        NoSuchTool: No tool has that engine.
    """
    found = next((tool for tool in every().values() if tool.engine == engine), None)
    if found is None:
        known = ", ".join(tool.engine for tool in every().values())
        raise NoSuchTool(f"No installed tool has the engine {engine}.", f"Name one of {known} in the model's pair.")
    return found


def check_setting() -> str:
    """MH_LOCAL_TOOLS as `on` or `off`. A service calls this at startup.

    Raises:
        RuntimeError: The setting is neither, so the service stops and names it.
    """
    value = environment.MH_LOCAL_TOOLS().strip().lower() or OFF
    if value not in (ON, OFF):
        raise RuntimeError(
            f"MH_LOCAL_TOOLS is {environment.MH_LOCAL_TOOLS()!r}: set it to on, to run tasks on the coding tools "
            "installed on this machine, or to off"
        )
    return value


def enabled() -> bool:
    """Whether this deployment runs work on installed tools."""
    return check_setting() == ON


def allowed(engine: str) -> Tool:
    """The tool an engine names, when this deployment may use it.

    Raises:
        ToolsOff: The deployment does not use installed tools.
        NoSuchTool: No tool has that engine.
    """
    if not enabled():
        raise ToolsOff(
            f"A model is set to {engine}, a coding tool installed on this machine, and this deployment does not "
            "use those.",
            "A sysadmin sets MH_LOCAL_TOOLS=on and restarts the services, or picks a model of the HTTP Gateway.",
        )
    return of_engine(engine)


def as_data(tool: Tool) -> dict[str, Any]:
    """A tool as an API answers it."""
    return {"name": tool.name, "label": tool.label, "engine": tool.engine}
