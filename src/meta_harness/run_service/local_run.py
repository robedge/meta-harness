"""A run on a coding tool installed on this machine, in place of pi in a per-run sandbox.

run_harness calls `run` for a candidate whose engine is an installed tool's (`cli-claude`, `cli-codex`,
`cli-cursor`). The repo is cloned as for any run. The tool is then started in the run's workspace as a child of
this worker, signed in as the person at the machine, and its output is recorded as the same run events a pi run
sends (local_clis/session.py). The run has no sandbox and no grant: its limits are the profile's turns and
minutes and the disk limit, and the worker still makes every commit, push and pull request after it.

What differs from a sandbox run, and why:

- The tool's process dies with the worker, so a later attempt starts the session again in the same workspace,
  on the files the earlier one left. Its events go on from the last number the earlier attempt recorded.
- Muxxy's own tools (a review's verdict, a plan's drafts) are blocks the agent writes in its reply
  (local_clis/own_tools.py). A block that is refused fails the run, and the task's next model tries.
- No dollar cost is recorded: the tool is paid for by the person's own plan. The figure a tool reports is kept
  in the run's record as `reported_usd`.
"""

import asyncio
import contextlib
import json
import os
import signal
import time
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from temporalio import activity
from temporalio.exceptions import ApplicationError

from meta_harness import environment, errors, prompts
from meta_harness.local_clis import detect, own_tools, session, tools
from meta_harness.run_service import disk_watch, harness_client, run_folders, sandbox, summaries
from meta_harness.run_service.shared import Candidate, HarnessRequest, HarnessResult

# How long a read of the tool's output waits before the run says it is alive and looks at its limits.
BEAT_SECONDS = 3.0
# How long a tool has to end by itself after its agent ended the run, or after it is asked to stop.
END_SECONDS = 30.0
# The longest line of output read whole: a tool writes a file's whole text on one line.
LINE_BYTES = 64 * 1024 * 1024
# The failure a run ends with when its tool is not installed, too old or signed out. The workflow reads it as it
# reads a harness image this machine lacks: this candidate cannot start, and another's tool may be ready.
NOT_READY = "ImageMissing"


def is_local(candidate: Candidate) -> bool:
    """Whether a candidate runs on an installed tool."""
    return tools.is_local(candidate.engine)


def _folder(ref: str, run_id: str) -> Path:
    return sandbox.workspace_for(ref, run_id).parent


def state_path(ref: str, run_id: str) -> Path:
    """Where the worker keeps what it knows of the run's tool: its process, beside the workspace."""
    return _folder(ref, run_id) / "local-run.json"


def stop_path(ref: str, run_id: str) -> Path:
    """The mark an operator's stop leaves, so the run ends as stopped and not as failed."""
    return _folder(ref, run_id) / "local-run.stop"


def was_local(ref: str, run_id: str) -> bool:
    """Whether the run was started on an installed tool, by the record its start left."""
    return state_path(ref, run_id).is_file()


def _signal(pid: int, how: signal.Signals) -> bool:
    """Signals the tool and everything it started. False when it is already gone."""
    # 0 and 1 name this worker's own group and every process: a run that has ended is recorded as 0.
    if pid <= 1 or pid == os.getpgrp():
        return False
    try:
        os.killpg(pid, how)
    except (ProcessLookupError, PermissionError):
        return False
    return True


def stop(ref: str, run_id: str, how: signal.Signals = signal.SIGTERM) -> bool:
    """Stops the run's tool, when one is recorded and still running. Returns whether one was signaled."""
    try:
        pid = int(json.loads(state_path(ref, run_id).read_text(encoding="utf-8"))["pid"])
    except (OSError, ValueError, KeyError, TypeError):
        return False
    return _signal(pid, how)


def _system(request: HarnessRequest, names: list[str], guidance: str, skills_dir: Path | None, reads: Path) -> str:
    """The session's system text: the frame every local run gets, Muxxy's tools it is offered, the skills its
    profile names, the repos it may read, and the repository's guidance."""
    parts: list[prompts.Piece] = [prompts.render("local-run-frame", tools=own_tools.said(names))]
    if skills_dir is not None:
        files = sorted(str(p) for p in skills_dir.glob("*/SKILL.md"))
        if files:
            parts.append(prompts.render("local-run-skills", skills=", ".join(files)))
    if request.reads and reads.is_dir():
        parts.append(prompts.render("local-run-reads", folder=str(reads)))
    if guidance:
        parts.append(guidance)
    return prompts.joined("\n\n", parts).text


def _write_skills(folder: Path, skills: list[dict[str, Any]]) -> Path | None:
    """Writes the profile's skills beside the workspace, where the session reads them and the repo never gets
    them. None when the profile names none."""
    if not skills:
        return None
    root = folder / "skills"
    for skill in skills:
        for path, text in dict(skill["files"]).items():
            file = root / str(skill["name"]) / path
            file.parent.mkdir(parents=True, exist_ok=True)
            file.write_text(text, encoding="utf-8")
    return root


async def _changed(workspace: Path) -> list[str]:
    """The files the workspace's git says changed, for a tool that edits through its shell and names no file."""
    try:
        process = await asyncio.create_subprocess_exec(
            "git", "status", "--porcelain", "--untracked-files=all",
            cwd=workspace, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL,
        )  # fmt: skip
        out, _ = await asyncio.wait_for(process.communicate(), timeout=30)
    except (OSError, TimeoutError):
        return []
    if process.returncode != 0:
        return []
    return [line[3:].split(" -> ")[-1].strip('"') for line in out.decode(errors="replace").splitlines() if line[3:]]


async def run(
    request: HarnessRequest, attempt: int, workflow_id: str, ref: str, progress: dict[str, Any], guidance: str
) -> HarnessResult:
    """Runs the candidate's tool in the run's workspace and follows it to its end.

    Raises:
        ApplicationError: The deployment uses no installed tools (HarnessConfigError), the tool is not ready
            (NOT_READY), or the run passed its disk limit (DiskLimit). None is tried again as it is.
    """
    from meta_harness.run_service import activities

    run_id, candidate = request.run_id, request.candidate
    profile = candidate.profile
    tag = f"[{run_id} attempt {attempt}]"
    try:
        tool = tools.allowed(candidate.engine)
    except errors.SettingError as err:
        raise ApplicationError(str(err), type="HarnessConfigError", non_retryable=True) from err
    status = await asyncio.to_thread(detect.status_of, tool.name, True)
    if status.state != detect.READY:
        raise ApplicationError(
            f"{candidate.label} runs on {tool.label}, which is not ready on this machine. {status.said}",
            type=NOT_READY,
            non_retryable=True,
        )
    workspace = sandbox.workspace_for(ref, run_id)
    workspace.mkdir(parents=True, exist_ok=True)
    folder = _folder(ref, run_id)
    # A session an earlier attempt left running, when the worker stopped without ending it, is ended first.
    if stop(ref, run_id, signal.SIGKILL):
        print(f"{tag} ended the {tool.label} session an earlier attempt left running", flush=True)
    stop_path(ref, run_id).unlink(missing_ok=True)
    profile_tools = [str(name) for name in profile.get("tools") or []]
    names = own_tools.offered(profile_tools, request.needs_work)
    reads = sandbox.reads_dir_for(ref, run_id)
    skills_dir = _write_skills(folder, activities.run_skills(profile))
    asked = session.Asked(
        tool=tool,
        program=status.program,
        model=candidate.model,
        system=_system(request, names, guidance, skills_dir, reads),
        prompt=request.prompt,
        folder=workspace,
        writes=any(name in profile_tools for name in session.WRITING),
        thinking=request.thinking,
        read_dirs=tuple(p for p in (reads if request.reads else None, skills_dir) if p is not None and p.is_dir()),
    )
    argv, stdin = session.command(asked)
    log_path = sandbox.log_path_for(ref, run_id)
    with open(log_path, "ab") as log:
        try:
            process = await asyncio.create_subprocess_exec(
                *argv,
                cwd=workspace,
                env=detect.child_env({"GIT_TERMINAL_PROMPT": "0"}),
                stdin=asyncio.subprocess.PIPE if stdin is not None else asyncio.subprocess.DEVNULL,
                stdout=asyncio.subprocess.PIPE,
                stderr=log,
                limit=LINE_BYTES,
                # A group of its own, so a stop reaches everything the tool started.
                start_new_session=True,
            )
        except OSError as err:
            raise ApplicationError(
                f"{tool.label} could not be started at {status.program}: {err}", type=NOT_READY, non_retryable=True
            ) from err
    state_path(ref, run_id).write_text(json.dumps({"pid": process.pid, "tool": tool.name}), encoding="utf-8")
    print(f"{tag} started {tool.label} {status.version} on {candidate.model} in {workspace}", flush=True)
    progress["started"] = True
    activity.heartbeat(progress)
    if stdin is not None and process.stdin is not None:
        process.stdin.write(stdin.encode())
        with contextlib.suppress(ConnectionError):
            await process.stdin.drain()
        process.stdin.close()

    read = session.reader(tool)
    turns = session.Turns(engine=candidate.engine, model=candidate.model, folder=workspace)
    started = time.monotonic()
    limit_seconds = int(profile["max_minutes"]) * 60
    max_turns = int(profile["max_turns"])
    disk_limit = disk_watch.limit_bytes()
    # What ended the run before the tool did: a limit, or a refused call of one of Muxxy's own tools.
    why, refused = "", ""
    outcome: dict[str, Any] = {"review": None, "blocked": None, "needs_work": None}
    ending_at: float | None = None
    stopping_at = 0.0

    def emit(kind: str, data: dict[str, Any]) -> None:
        progress["last_event_id"] += 1
        event = {
            "id": progress["last_event_id"],
            "type": kind,
            "run_id": run_id,
            "time": datetime.now(UTC).isoformat(),
            "data": data,
        }
        activities._record(progress, event)
        if request.task_id:
            activities._forward(request.task_id, event)
        line = harness_client.describe(event)
        if line:
            print(f"{tag} #{event['id']} {line}", flush=True)

    def take(item: session.Item) -> None:
        nonlocal refused, ending_at
        if isinstance(item, session.Said):
            calls = own_tools.read(item.text, names)
            shown = own_tools.without(item.text)
            for kind, data in turns.take(session.Said(shown)) if shown or calls else []:
                emit(kind, data)
            for call in calls:
                if call.refused:
                    refused = refused or f"the agent's {call.name} was refused: {call.refused}"
                    continue
                emit(own_tools.EVENTS[call.name], call.data)
                if call.name == "submit_review":
                    outcome["review"] = call.data
                elif call.name in ("blocked", "needs_work"):
                    outcome[call.name] = call.data
                if call.name in own_tools.ENDING:
                    ending_at = ending_at or time.monotonic()
            return
        for kind, data in turns.take(item):
            emit(kind, data)

    assert process.stdout is not None
    try:
        while True:
            try:
                line = await asyncio.wait_for(process.stdout.readline(), timeout=BEAT_SECONDS)
            except TimeoutError:
                line = None
            if line == b"":
                break
            if line:
                for item in read(line.decode(errors="replace")):
                    take(item)
            activity.heartbeat(progress)
            if why:
                # Asked to stop and still there after END_SECONDS: ended without asking.
                if time.monotonic() - stopping_at > END_SECONDS:
                    _signal(process.pid, signal.SIGKILL)
                continue
            if refused:
                why = "refused"
            elif turns.turn > max_turns:
                why = "max_turns"
            elif time.monotonic() - started > limit_seconds:
                why = "max_minutes"
            elif ending_at is not None and time.monotonic() - ending_at > END_SECONDS:
                why = "ended"
            elif line is None:
                files = sum(
                    await asyncio.gather(*(asyncio.to_thread(run_folders.size_of, f) for f in (workspace, reads)))
                )
                if disk_watch.over(files, 0, disk_limit):
                    why = "disk"
            if why:
                print(f"{tag} stopping {tool.label}: {why}", flush=True)
                _signal(process.pid, signal.SIGTERM)
                stopping_at = time.monotonic()
    except asyncio.CancelledError:
        # The tool cannot outlive this worker's read of it, so a cancel and a worker that stops both end it.
        _signal(process.pid, signal.SIGKILL)
        print(f"{tag} canceled: ended the {tool.label} session", flush=True)
        raise
    code = await process.wait()
    for kind, data in turns.finish():
        emit(kind, data)
    state_path(ref, run_id).write_text(json.dumps({"pid": 0, "tool": tool.name}), encoding="utf-8")

    if why == "disk":
        freed = disk_watch.free(ref, run_id)
        over = f"its files and the repos it reads are over the limit of {disk_limit / disk_watch.GB:g} GB"
        print(f"{tag} {over}. Removed {freed} bytes of its folders", flush=True)
        raise ApplicationError(
            f"Muxxy stopped the run because {over}. It removed the run's folders and starts no other model. Make "
            "the task write less, or raise RUN_DISK_LIMIT_GB",
            type=disk_watch.DISK_LIMIT,
            non_retryable=True,
        )
    ended = turns.ended
    stopped = stop_path(ref, run_id).is_file()
    error: str | None = None
    if refused:
        status_, reason, error = "ERROR", "harness_error", refused
    elif why == "max_turns":
        status_, reason, error = "ERROR", "max_turns", f"The run passed its {max_turns} turn limit."
    elif why == "max_minutes":
        status_, reason, error = "EXPIRED", "max_minutes", f"The run passed its {profile['max_minutes']} minute limit."
    elif outcome["blocked"]:
        status_, reason = "FINISHED", "blocked"
    elif outcome["needs_work"]:
        status_, reason = "FINISHED", "needs_work"
    elif stopped:
        # Stopped on an operator's word: the work so far is the run's work, and it publishes.
        status_, reason = "FINISHED", "stopped_by_operator"
    elif outcome["review"] or (ended is not None and ended.ok):
        status_, reason = "FINISHED", "completed"
    else:
        said = (ended.error if ended else "") or _tail(log_path) or f"{tool.label} ended with code {code}"
        status_, reason, error = "ERROR", "model_error", said
    usage = {
        "input_tokens": turns.input_tokens,
        "output_tokens": turns.output_tokens,
        "cached_input_tokens": turns.cached_input_tokens,
        "calls": turns.calls,
        "failed_calls": 0 if status_ != "ERROR" or reason != "model_error" else 1,
        "usd": 0,
        "reported_usd": ended.usd if ended else None,
    }
    emit(
        "run_finished",
        {
            "status": status_,
            "end_reason": reason,
            "error": error,
            "turns": turns.turn,
            "elapsed_ms": int((time.monotonic() - started) * 1000),
            "usage": usage,
            **outcome,
        },
    )
    activity.heartbeat(progress)
    if request.repo:
        for path in await _changed(workspace):
            if path not in progress["files_changed"]:
                progress["files_changed"].append(path)
    answer, source = summaries.choose(progress["answer"], None, progress["files_changed"])
    activity.logger.info(
        "run_harness attempt %d: run %s on %s ended %s (%s)", attempt, run_id, tool.label, status_, reason
    )
    return HarnessResult(
        attempt=attempt,
        run_id=run_id,
        status=status_,
        end_reason=reason,
        reattached=False,
        turns=turns.turn,
        failed_calls=int(usage["failed_calls"]),
        tokens_in=turns.input_tokens,
        tokens_out=turns.output_tokens,
        usd=0.0,
        files_changed=progress["files_changed"],
        answer=answer,
        answer_source=source,
        spend_limit_usd=request.spend_limit_usd,
        # Known, and nothing: the run had no grant, so the workflow counts no spend for it.
        grant_spent_usd="0",
        error=error,
        review=outcome["review"],
        blocked=outcome["blocked"],
        needs_work=outcome["needs_work"],
    )


def _tail(path: Path, chars: int = 600) -> str:
    """The end of what the tool wrote to its error output, for a run that ended with no word of its own."""
    try:
        return path.read_text(encoding="utf-8", errors="replace").strip()[-chars:]
    except OSError:
        return ""


async def check(workspace: Path, command: str, seconds: float) -> tuple[int, str]:
    """Runs one shell command in a folder on this machine, as a local run's own shell would. Returns its exit
    code and its output, standard error with it. One that outlasts `seconds` is stopped and counts as failed
    (124), saying so."""
    process = await asyncio.create_subprocess_exec(
        environment.SHELL() or "/bin/sh", "-c", command,
        cwd=workspace,
        env=detect.child_env({"GIT_TERMINAL_PROMPT": "0"}),
        stdin=asyncio.subprocess.DEVNULL,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.STDOUT,
        start_new_session=True,
    )  # fmt: skip
    try:
        out, _ = await asyncio.wait_for(process.communicate(), timeout=seconds)
    except TimeoutError:
        _signal(process.pid, signal.SIGKILL)
        await process.wait()
        return 124, f"the check did not end within {int(seconds)} seconds, so it was stopped"
    return process.returncode or 0, out.decode(errors="replace")
