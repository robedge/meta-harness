"""Running checks again on a commit, and the record of it.

A failed check gets one re-run for a task, until a person retries it (`rerun_checks`): a check that failed by chance
passes it. A stopped check gets one start at each commit, apart from that re-run (`start_checks`). Both ask the code
host to run a GitHub Actions workflow run's failed jobs again, which runs its stopped jobs too (`run_again`), and both
are recorded in the supervisor's ledger and on the task's timeline (`remedy_applied`). The ledger is what counts them
for a pull request. The base's repair runs its newest commit's checks again through the same loop, and counts them by
the code host's attempts (`attempts`, `starts`), since the base has no task of its own (base_repair.py).

GitHub re-runs a workflow run with the workflow files it started with. So when the base has a workflow change the pull
request's branch lacks (`workflows_behind`), the wait for a pull request's checks starts them again by closing and
reopening the pull request (`restart`, `restart_checks`). A reopen starts only the workflows a pull request event runs
(`reopen_starts`), and the restart is the re-run or start of those checks. The commit keeps the old runs beside the
new ones, and the code host's read of its checks leaves the old ones out once the new ones exist. A person's Restart
checks button restarts through the same function, and every restart at a head, the Task Manager's included, is read
by one rule (`restarted_at`). The wait's row also names the base's workflow commits the restart ran with
(`restarted_for`), so a check stopped at a time limit that is too low is restarted once more for a later change to
them (run_service/activities.py _restart), and the Task Manager sends its task back once for them
(supervisor/loop.py _ran_with).

What decides whether a check runs again is failures.of_check, which takes plain values. `of_run` asks it of a check
as the code host reported it, with what the caller counted, and `usual_seconds` and `stopped_step` read what it needs
of a check its time limit stopped (`at_limit`). The waits for a pull request's checks and a merge commit's, and the
base's repair, all ask through these.

These functions log nothing: each caller logs what failed in its own words, under its own name, since System health
knows a problem by the words and the file that logged it.
"""

import asyncio
import json
from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any

from meta_harness import code_hosts, db
from meta_harness.run_service import events
from meta_harness.supervisor import failures

# The remedies the ledger records them under. They are apart, so a start never uses up a failed check's one re-run
# (nor the other way round), and Repo health's count of checks that failed by chance leaves the starts out
# (planner/repo_health.py). The task policy's remedies.rerun_checks turns both on and off.
RERUN = "rerun_checks"
START = "start_checks"
# A pull request closed and reopened to start its checks again, whoever did it (`restart`, and the Task Manager's
# remedy of the same name). The task policy's remedies.restart_checks turns off the wait's and the Task Manager's.
RESTART = "restart_checks"
# The situation of a failed check's re-run made once more at a commit because a fix run asked only for it changed
# nothing (run_service/shared.py ChecksRequest.again). Its row is a re-run (RERUN) whose finding is marked ONCE_MORE.
UNCHANGED = "fix_changed_nothing"
ONCE_MORE = "once_more"
# The version of remedy_applied a run of checks again records: v2 names the checks it ran again (`record`). The Task
# Manager's own remedies record v1.
REMEDY_VERSION = 2


@dataclass
class Earlier:
    """What a task ran again before, from the ledger: the failed checks re-run since a person last retried it
    (rerun), the stopped checks started at this commit since then (started), how often each was started at this
    commit in all (started_ever), and that count of a person's retries (retries, the task's person_retries). A
    restart counts as the re-run of each failed check and the start of each stopped check it names (`restart`), and
    restarted says one was made at this commit, by anyone. restarted_for: the base's workflow commits each restart
    made at this commit started the checks with, as the wait's row names them (`restarted_for`). again: the failed
    checks re-run once more at this commit since a person last retried the task, after a fix run changed nothing
    (UNCHANGED), which each get once. read: whether the ledger was read; error: why it could not be."""

    rerun: set[str] = field(default_factory=set)
    started: set[str] = field(default_factory=set)
    started_ever: dict[str, int] = field(default_factory=dict)
    retries: int = 0
    restarted: bool = False
    restarted_for: set[str] = field(default_factory=set)
    again: set[str] = field(default_factory=set)
    read: bool = False
    error: Exception | None = None


def earlier(task_id: str, sha: str) -> Earlier:
    """What the task ran again before, read in one database session. Nothing for a run outside the Task API, which
    has no ledger rows, and nothing with the error when the ledger cannot be read."""
    if not task_id:
        return Earlier()
    try:
        with db.session(autocommit=True) as conn:
            row = conn.execute("SELECT person_retries FROM tasks.task WHERE id = %s", (task_id,)).fetchone()
            retries = int(row[0]) if row else 0
            rows = conn.execute(
                "SELECT remedy, finding, outcome FROM supervisor.remedy WHERE task_id = %s "
                "AND remedy IN (%s, %s, %s) AND finding IS NOT NULL",
                (task_id, RERUN, START, RESTART),
            ).fetchall()
    except Exception as err:  # noqa: BLE001 - the caller logs it, and goes on as with nothing run again
        return Earlier(error=err)
    found = Earlier(retries=retries, read=True)
    for remedy, finding, outcome in rows:
        if restarted_at({"remedy": remedy, "finding": finding, "outcome": outcome}, sha):
            found.restarted = True
            found.restarted_for.add(restarted_for(finding))
        said = _finding(finding)
        now = said.get("retries") == retries
        if remedy == RERUN and now:
            found.rerun.update(_names(said, "checks"))
            if said.get(ONCE_MORE) and said.get("commit") == sha:
                found.again.update(_names(said, "checks"))
        elif remedy == START and said.get("commit") == sha:
            for name in _names(said, "checks"):
                found.started_ever[name] = found.started_ever.get(name, 0) + 1
            if now:
                found.started.update(_names(said, "checks"))
        elif remedy == RESTART and outcome != "failed" and now:
            # The restart was the re-run of its failed checks for the task, and the start of its stopped ones at its
            # commit. It started new workflow runs and added no attempt to any, so started_ever, which bounds a run's
            # attempts (activities._run_again), leaves it out.
            found.rerun.update(_names(said, "rerun"))
            if said.get("commit") == sha:
                found.started.update(_names(said, "started"))
    return found


def _finding(finding: str | None) -> dict[str, Any]:
    """A ledger row's finding as the object it holds; empty for one that holds no object, such as the plain head
    commit the Task Manager's restart keeps."""
    try:
        said = json.loads(finding or "")
    except (TypeError, ValueError):
        return {}
    return said if isinstance(said, dict) else {}


def _names(said: dict[str, Any], key: str) -> list[str]:
    """The check names a finding lists under key."""
    return [str(name) for name in said.get(key) or []]


def restart_head(finding: str | None) -> str:
    """The head commit a restart_checks row was made at: its finding's commit (`restart`), or the finding itself,
    which is how the Task Manager's remedy keeps it (supervisor/remedies/restart_checks.py), and how every row from
    before a restart named its checks kept it."""
    said = _finding(finding)
    return str(said.get("commit") or "") if said else str(finding or "")


def workflow_key(commits: Sequence[str]) -> str:
    """The base's workflow commits (CodeHost.workflow_commits) as one value: what a restart of a pull request's checks
    started them with (`restart`), and what the Task Manager sends a task back for (supervisor/loop.py _limit_facts).
    Each is made once for one value."""
    return ",".join(sorted(set(commits)))


def restarted_for(finding: str | None) -> str:
    """The base's workflow commits a restart_checks row started the checks with (workflow_key), as the wait's row
    names them (`restart`). "" for a row that names none: the Task Manager's, a person's, and every row from before
    the wait named them."""
    return str(_finding(finding).get("workflows") or "")


def restarted_at(row: Mapping[str, Any], head: str) -> bool:
    """Whether a ledger row is a restart of a pull request's checks at this head commit that was made: the wait's
    for its checks, the Task Manager's or a person's. The one rule for it: the Task Manager restarts checks that
    never started once per head by it (supervisor/loop.py), and the wait never restarts twice at one head
    (earlier)."""
    return (
        bool(head)
        and row.get("remedy") == RESTART
        and row.get("outcome") != "failed"
        and restart_head(row.get("finding")) == head
    )


@dataclass
class Again:
    """What a run of checks again did: the checks it ran again, and each workflow run the code host refused, with
    its checks and the error."""

    ran: list[code_hosts.CheckRun] = field(default_factory=list)
    refused: list[tuple[int, list[code_hosts.CheckRun], code_hosts.CodeHostError]] = field(default_factory=list)


async def attempts(
    repo: str, runs: Sequence[code_hosts.CheckRun]
) -> tuple[dict[int, int], list[tuple[int, list[code_hosts.CheckRun], code_hosts.CodeHostError]]]:
    """The attempt each GitHub Actions workflow run behind these checks is at: the code host's count of how often its
    jobs ran at this commit, which a commit with no ledger of its own (the base's) counts its re-runs and starts by.
    Also each workflow run whose attempt could not be read, with its checks and the error."""
    found: dict[int, int] = {}
    unread: list[tuple[int, list[code_hosts.CheckRun], code_hosts.CodeHostError]] = []
    for run_id in sorted({r.actions_run for r in runs if r.actions_run}):
        try:
            found[run_id] = await code_hosts.of().run_attempt(repo, run_id)
        except code_hosts.CodeHostError as err:
            unread.append((run_id, [r for r in runs if r.actions_run == run_id], err))
    return found, unread


def starts(run: code_hosts.CheckRun, found: dict[int, int]) -> int:
    """How often a check was started again at its commit, from its workflow run's attempt (`attempts`): each attempt
    past the first is one. An attempt that could not be read counts as the first, so no start is known. That is the
    one reading the callers can share: none of them starts a check again on a count it could not read (the base's
    repair takes such a check as not startable), so an unread attempt never starts a check twice, and a person told
    of it is told it stopped, never that it stopped twice."""
    return max(0, found.get(run.actions_run or 0, 1) - 1)


def of_run(
    run: code_hosts.CheckRun,
    *,
    on_base: bool = False,
    actions_down: bool = False,
    newer_commit: bool = False,
    rerun_left: bool = False,
    starts: int = 0,
    startable: bool = True,
    usual_seconds: int | None = None,
    again: bool = False,
) -> failures.CheckFailure:
    """failures.of_check's answer for a check that did not pass, as failures.unpassed or the code host gave it, with
    what the caller counted of it (the keywords are of_check's)."""
    return failures.of_check(
        run.ended,
        run.stop,
        on_base=on_base,
        actions_down=actions_down,
        newer_commit=newer_commit,
        rerun_left=rerun_left,
        starts=starts,
        startable=startable,
        limit_seconds=run.limit_seconds,
        usual_seconds=usual_seconds,
        again=again,
    )


def at_limit(run: code_hosts.CheckRun) -> bool:
    """Whether a check's time limit stopped it: only then do how long it usually takes and the step it was in say
    whether the work makes it run too long."""
    return run.stop == code_hosts.TIME_LIMIT


async def usual_seconds(repo: str) -> tuple[dict[str, int], code_hosts.CodeHostError | None]:
    """How long the repo's checks usually take, by name (code_hosts usual_seconds, as Repo health reads it). None
    known, with the error, when it cannot be read: a check stopped at its limit then goes to a person, never to a fix
    run. A caller reads it only for a check at its limit (`at_limit`)."""
    try:
        return await code_hosts.of().usual_seconds(repo), None
    except code_hosts.CodeHostError as err:
        return {}, err


async def stopped_step(repo: str, run: code_hosts.CheckRun) -> tuple[str, code_hosts.CodeHostError | None]:
    """The step a check's GitHub Actions job was running when its time limit stopped it. "" for another stop and for a
    check that is no GitHub Actions job, and "" with the error when it cannot be read."""
    if not at_limit(run) or not run.actions_run:
        return "", None
    try:
        return await code_hosts.of().stopped_step(repo, run.actions_run, run.name), None
    except code_hosts.CodeHostError as err:
        return "", err


async def run_again(
    repo: str,
    runs: Sequence[code_hosts.CheckRun],
    bound: Callable[[code_hosts.CheckRun], int | None],
    before: Callable[[], Awaitable[None]] | None = None,
) -> Again:
    """Runs checks again: for each GitHub Actions workflow run behind them, its failed jobs, which runs its stopped
    jobs too. bound: for each check, the highest attempt its workflow run may be at for the check to run again, or
    None for no bound; a workflow run whose checks all have none is not asked its attempt. A workflow run none of
    whose checks may run again is left alone. A check that is no GitHub Actions job cannot be run again, and is left
    out. before: awaited right before each workflow run is run again, such as a look that the commit is still the
    newest; what it raises ends the loop and goes to the caller."""
    done = Again()
    for run_id in sorted({r.actions_run for r in runs if r.actions_run}):
        mine = [r for r in runs if r.actions_run == run_id]
        bounds = [bound(r) for r in mine]
        try:
            if all(most is None for most in bounds):
                allowed = mine
            else:
                attempt = await code_hosts.of().run_attempt(repo, run_id)
                allowed = [r for r, most in zip(mine, bounds, strict=True) if most is None or attempt <= most]
            if not allowed:
                continue
            if before is not None:
                await before()
            await code_hosts.of().rerun_failed_jobs(repo, run_id)
        except code_hosts.CodeHostError as err:
            done.refused.append((run_id, mine, err))
            continue
        done.ran += allowed
    return done


async def workflows_behind(
    repo: str,
    base: str,
    head: str,
    read: dict[tuple[str, str], list[str]] | None = None,
    host: code_hosts.CodeHost | None = None,
) -> tuple[bool | None, code_hosts.CodeHostError | None]:
    """Whether base has a commit that changed a workflow file and that the head's branch does not stand on: the newest
    such commit of each place workflow files are (CodeHost.workflow_commits), and whether the commit of base the head
    was built on (CodeHost.merge_base) holds it (CodeHost.contains). True or False, or None with the error when it
    cannot be told.

    read: base's workflow commits already read, by (repo, base), which a caller asking for many heads of one base
    holds for its pass, so they are read once for all of them (supervisor/loop.py _limit_facts). What this reads is
    added to it. host: the code host to ask, as base_failures.state_of takes it; none is code_hosts.of().

    GitHub re-runs a workflow run with the workflow files it started with, so while this is true a check run again by
    a re-run of its failed jobs would stop at a limit the base has since raised (`restart`). The question needs no
    dates: a run's record does not say which commit of the base it ran against, and a commit that reaches the base
    through a merge commit keeps its older date. It answers yes a little more often than "since the run began" would,
    for a change that landed after the branch left the base and before the run started. That is the safe side: a
    restart costs check minutes and no money, while a re-run with old files sends a check to a person for nothing."""
    host = host or code_hosts.of()
    try:
        held = read.get((repo, base)) if read is not None else None
        newest = held if held is not None else await host.workflow_commits(repo, base)
        if read is not None:
            read[(repo, base)] = newest
        if not newest:
            return False, None
        stands_on = await host.merge_base(repo, base, head)
        if not stands_on:
            return None, code_hosts.CodeHostError(f"GitHub did not say which commit of {base} {head[:7]} stands on")
        for sha in newest:
            if not await host.contains(repo, stands_on, sha):
                return True, None
        return False, None
    except code_hosts.CodeHostError as err:
        return None, err


async def reopen_starts(repo: str, sha: str, runs: Sequence[code_hosts.CheckRun]) -> list[code_hosts.CheckRun]:
    """The checks of runs a close and reopen of the pull request would start again: those whose workflow run a pull
    request event started (code_hosts.REOPEN_EVENTS), by one read of the commit's workflow runs. A push run's check is
    not among them, and nor is one whose workflow run the read does not list. Raises what the code host raised.

    A workflow whose pull_request trigger names its types without reopened starts no new run either. This cannot see
    that: its old result then stands, and the restart has used its re-run or start."""
    listed = await code_hosts.of().workflow_runs(repo, sha)
    reopened = {found.id for found in listed if found.event in code_hosts.REOPEN_EVENTS}
    return [run for run in runs if run.actions_run in reopened]


async def restart(
    repo: str,
    number: int,
    head: str,
    *,
    task_id: str,
    situation: str,
    because: str,
    did: str,
    next_step: str,
    most: int | None,
    rerun: Sequence[str] = (),
    started: Sequence[str] = (),
    retries: int | None = None,
    goal_id: str | None = None,
    host: code_hosts.CodeHost | None = None,
    workflows: str = "",
) -> Exception | None:
    """Starts a pull request's checks again from nothing by closing and reopening it (CodeHost.restart_checks), and
    records it once in the ledger (record). The wait for a pull request's checks restarts them when the base has a
    workflow change the branch lacks (workflows_behind), with its remedy_applied event on the task's timeline. A
    person's Restart checks button restarts them (planner/restart_checks_api.py), whose press has an event of its
    own. The Task Manager's remedy for checks that never started calls the same host step, and its registry keeps the
    record, as it does for every remedy.

    The row names the head (restart_head), so the Task Manager restarts once per head whoever restarted, and the wait
    never restarts twice at one head (restarted_at). rerun and started: the failed checks the wait's restart re-runs
    for the task and the stopped checks it starts at this commit, which count against retries, the person's retries,
    as a re-run and a start do (earlier). A restart with no retries is a person's: its row keeps the plain head, as
    every restart's row did before the wait restarted. host: the caller's code host. workflows: the base's workflow
    commits the restart starts the checks with (workflow_key), which the wait's row names (restarted_for). Raises
    what the code host raised, with nothing recorded, and returns why the record could not be written: the restart
    stands."""
    await (host or code_hosts.of()).restart_checks(repo, number)
    finding: dict[str, Any] | str = head
    if retries is not None:
        finding = {"commit": head, "rerun": sorted(set(rerun)), "started": sorted(set(started)), "retries": retries}
        if workflows:
            finding["workflows"] = workflows
    return await record(
        task_id,
        head,
        [*rerun, *started],
        remedy=RESTART,
        situation=situation,
        because=because,
        did=did,
        next_step=next_step,
        most=most,
        finding=finding,
        retries=retries,
        goal_id=goal_id,
        timeline=retries is not None,
    )


async def record(
    task_id: str,
    sha: str,
    names: Sequence[str],
    *,
    remedy: str,
    situation: str,
    because: str,
    did: str,
    next_step: str,
    most: int | None,
    finding: dict[str, Any] | str | None = None,
    retries: int | None = None,
    apart: Sequence[str] = (),
    goal_id: str | None = None,
    timeline: bool = True,
) -> Exception | None:
    """One run of checks again in the ledger and on the task's timeline. names: the checks run again, which the event
    names as data (`checks`, remedy_applied v2): Repo health counts re-runs by them, and the words (because, did,
    next_step, from a said.py kind) never have to be read for them. most: the remedy's tries, None for no limit.
    finding: what the ledger keeps to count it by (earlier), an object, or a plain head commit as a restart's row
    kept it before (restart_head). apart: what else tells this event from another of its remedy at the commit;
    retries, the person's retries it counts against, does too. goal_id: the task's goal. timeline: whether the
    task's timeline gets the remedy_applied event; a person's press has an event of its own. Returns why the ledger
    row could not be written: the run again stands, and the event is still sent. Nothing for a run outside the Task
    API."""
    if not task_id:
        return None
    row = {
        "task_id": task_id,
        "goal_id": goal_id,
        "situation": situation,
        "remedy": remedy,
        "try": 1,
        "of": most,
        "outcome": "started",
        "because": because,
        "did": did,
        "next": next_step,
        "error": None,
        "finding": finding if finding is None or isinstance(finding, str) else json.dumps(finding),
    }
    failed: Exception | None = None
    try:
        from meta_harness.supervisor import ledger

        await asyncio.to_thread(ledger.write, row)
    except Exception as err:  # noqa: BLE001 - the caller logs it; only the record is missing
        failed = err
    if not timeline:
        return failed
    payload = {k: row[k] for k in ("situation", "remedy", "try", "outcome", "because", "did", "next")}
    events.emit(
        "remedy_applied",
        {**payload, "of": most, "checks": list(names)},
        task_id=task_id,
        event_id=events.stable_id(task_id, remedy, sha, *apart, since=retries),
        # The version that names the checks run again (events/types.py).
        schema_version=REMEDY_VERSION,
    )
    return failed
