"""Whether each installed tool is ready: found, new enough and signed in. No check calls a model.

A tool is looked for on the person's own PATH, the one their login shell builds, since a service started by a
launcher often has a shorter one. Each check has a time limit and is tried twice before it says it could not
check, so one slow start is not reported as a failure.
"""

import json
import logging
import re
import shutil
import subprocess
import time
from dataclasses import asdict, dataclass
from functools import cache
from pathlib import Path
from typing import Any

from meta_harness import environment
from meta_harness.local_clis import tools
from meta_harness.local_clis.tools import Tool

log = logging.getLogger("meta_harness.local_clis")

READY, MISSING, SIGNED_OUT, TOO_OLD, UNCHECKED = "ready", "missing", "signed_out", "too_old", "unchecked"
SHELL_SECONDS = 3.0
VERSION_SECONDS = 5.0
SIGNED_IN_SECONDS = 10.0
TRIES = 2
# How long an answer is kept: a page that lists the tools does not start nine programs on every read.
KEPT_SECONDS = 30.0
PATH_START, PATH_END = "__MUXXY_PATH_START__", "__MUXXY_PATH_END__"
# Where tools are often installed, looked in after the person's own PATH.
MORE_DIRS = ("/opt/homebrew/bin", "/usr/local/bin", str(Path.home() / ".local" / "bin"))
VERSION = re.compile(r"\d+\.\d+\.\d+")


@dataclass(frozen=True)
class Status:
    """What one tool's check found. `said` is what to do, empty when the tool is ready."""

    tool: str
    label: str
    engine: str
    state: str
    version: str = ""
    program: str = ""
    said: str = ""

    def as_data(self) -> dict[str, Any]:
        return asdict(self)


class _Failed(Exception):
    """A program could not be run, or did not end in time."""


@cache
def search_path() -> str:
    """The PATH tools are looked for on: the login shell's, then this process's, then the usual install folders."""
    found = ""
    shell = environment.SHELL() or "/bin/sh"
    script = f"printf '%s%s%s' '{PATH_START}' \"$PATH\" '{PATH_END}'"
    try:
        out = subprocess.run(
            [shell, "-ilc", script], capture_output=True, text=True, timeout=SHELL_SECONDS, stdin=subprocess.DEVNULL
        ).stdout
        start = out.rfind(PATH_START)
        end = out.find(PATH_END, start)
        if start != -1 and end != -1:
            found = out[start + len(PATH_START) : end].strip()
    except (OSError, subprocess.SubprocessError) as err:
        log.warning(
            "could not read the login shell's PATH, so tools are looked for on this process's: %s",
            err,
            extra={"problem": "outside"},
        )
    seen: list[str] = []
    for part in (*found.split(":"), *environment.PATH().split(":"), *MORE_DIRS):
        if part and part not in seen:
            seen.append(part)
    return ":".join(seen)


def child_env(extra: dict[str, str] | None = None) -> dict[str, str]:
    """The environment a tool is started with: this process's, with the PATH tools are found on."""
    return environment.for_child({"PATH": search_path(), **(extra or {})})


def _run(argv: list[str], seconds: float) -> subprocess.CompletedProcess[str]:
    """Runs one short command of a tool, twice when the first try does not end.

    Raises:
        _Failed: Both tries failed to start or to end in time.
    """
    last: Exception | None = None
    for _ in range(TRIES):
        try:
            return subprocess.run(
                argv, capture_output=True, text=True, timeout=seconds, env=child_env(), stdin=subprocess.DEVNULL
            )
        except (OSError, subprocess.SubprocessError) as err:
            last = err
    raise _Failed(str(last))


def older(version: str, least: str) -> bool:
    """Whether a version is older than the least one, comparing their first three numbers."""

    def numbers(text: str) -> list[int]:
        return [int(n) for n in re.findall(r"\d+", text.split("-")[0])[:3]] + [0, 0, 0]

    return numbers(version)[:3] < numbers(least)[:3]


def program_of(tool: Tool) -> tuple[str, str] | None:
    """The tool's program on this machine and the version it reports, or None when it is not installed. A program
    of one of its names that reports no version is somebody else's, and is passed over.

    Raises:
        _Failed: A program is there and could not be asked its version.
    """
    for name in tool.programs:
        path = shutil.which(name, path=search_path())
        if not path:
            continue
        found = VERSION.search(_run([path, "--version"], VERSION_SECONDS).stdout)
        if found:
            return path, found.group(0)
    return None


def _claude_signed_in(program: str) -> bool:
    out = _run([program, "auth", "status", "--json"], SIGNED_IN_SECONDS).stdout
    try:
        return json.loads(out).get("loggedIn") is True
    except (ValueError, AttributeError) as err:
        raise _Failed(f"its sign-in answer was not readable: {out[:200]!r}") from err


def _codex_signed_in(program: str) -> bool:
    done = _run([program, "login", "status"], SIGNED_IN_SECONDS)
    if done.returncode not in (0, 1):
        raise _Failed(f"its sign-in check ended with code {done.returncode}")
    return done.returncode == 0


def _cursor_signed_in(program: str) -> bool:
    done = _run([program, "status", "--format", "json"], SIGNED_IN_SECONDS)
    try:
        held = json.loads(done.stdout)
        if isinstance(held.get("isAuthenticated"), bool):
            return bool(held["isAuthenticated"])
        if isinstance(held.get("status"), str):
            return bool(held["status"] == "authenticated")
    except (ValueError, AttributeError):
        pass
    text = f"{done.stdout}\n{done.stderr}".lower()
    if "not logged in" in text:
        return False
    if "logged in as" in text:
        return True
    raise _Failed("its sign-in answer was not readable")


SIGNED_IN = {"claude": _claude_signed_in, "codex": _codex_signed_in, "cursor": _cursor_signed_in}


def check(tool: Tool) -> Status:
    """One tool's state now, with what to do when it is not ready."""

    def status(state: str, said: str = "", version: str = "", program: str = "") -> Status:
        return Status(tool.name, tool.label, tool.engine, state, version, program, said)

    could_not = f"Muxxy could not check {tool.label}. Check again, and read the planner's log if it happens twice."
    try:
        found = program_of(tool)
    except _Failed as err:
        log.warning("could not ask %s its version: %s", tool.label, err, extra={"problem": "outside"})
        return status(UNCHECKED, could_not)
    if found is None:
        return status(MISSING, f"{tool.label} is not installed. {tool.install}, then check again.")
    program, version = found
    if older(version, tool.min_version):
        return status(
            TOO_OLD,
            f"{tool.label} {version} is too old. Update it to {tool.min_version} or newer, then check again.",
            version,
            program,
        )
    try:
        signed_in = SIGNED_IN[tool.name](program)
    except _Failed as err:
        log.warning("could not ask %s whether it is signed in: %s", tool.label, err, extra={"problem": "outside"})
        return status(UNCHECKED, could_not, version, program)
    if not signed_in:
        return status(
            SIGNED_OUT,
            f"{tool.label} is not signed in. Run {tool.sign_in} in a terminal and sign in, then check again.",
            version,
            program,
        )
    return status(READY, "", version, program)


_kept: dict[str, tuple[float, Status]] = {}


def status_of(name: str, fresh: bool = False) -> Status:
    """A tool's state, at most KEPT_SECONDS old unless `fresh`."""
    held = _kept.get(name)
    if held and not fresh and time.monotonic() - held[0] < KEPT_SECONDS:
        return held[1]
    found = check(tools.every()[name])
    _kept[name] = (time.monotonic(), found)
    return found


def check_all(fresh: bool = False) -> list[Status]:
    """Every tool's state, in the config file's order."""
    return [status_of(name, fresh) for name in tools.every()]


def forget() -> None:
    """Drops what was kept, so the next read checks again and finds the PATH again."""
    _kept.clear()
    search_path.cache_clear()
