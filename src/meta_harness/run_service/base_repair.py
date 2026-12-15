"""A base branch whose own checks do not pass on the code host is repaired: run again first, then each check that
still does not pass goes to its owner.

Once nothing repaired one: a download that failed by chance held every merge until someone reran it by hand.
A failing base holds no merge now. A pull request merges when main is better with it than without it, and the
base's own failure is separate work. So whoever looks at the base (a merge, a task's first run, a task waiting
on its own merge's checks, and the goal's sweep while it fails) calls `look`, which asks failures.of_check of each
check that did not pass on the base's newest commit, as the wait for a pull request's checks does:

    healthy     every check on the base's newest commit passed, or it runs none. A check the code host says a
                newer run replaced is nobody's, and is not counted, when its newer run is on the commit too. One
                whose newer run is not there counts as canceled (failures.unpassed)
    running     a check has not finished, or GitHub Actions is down (the hold below)
    rerunning   a check failed or stopped, and its GitHub Actions jobs are running again (checks_again.run_again)
    failed      it failed or stopped again, or could not run again. Each check on the row keeps what of_check said
                of it. The planner starts one task to fix the base only for a failure of the code, and asks the
                goal's operator about a stop that is not the code's (planner/base_fix.py)

One row for each commit (`run_service.base_repair`) is what keeps two tasks from rerunning the same jobs. The base
has no task, so no ledger counts its re-runs and starts: the code host's attempts of a workflow run do
(checks_again.attempts). A commit a task merged is that task's to fix, as it always was: `watch` says so before its
checks end, so the planner does not start a second fix beside it.
"""

import asyncio
import logging
from collections.abc import Collection
from dataclasses import dataclass, field
from typing import Any

from psycopg.rows import dict_row
from psycopg.types.json import Jsonb

from meta_harness import db, outside
from meta_harness import code_hosts
from meta_harness import errors
from meta_harness.run_service import checks_again
from meta_harness.supervisor import failures

log = logging.getLogger("meta_harness.run_service")

HEALTHY, RUNNING, RERUNNING, FAILED = "healthy", "running", "rerunning", "failed"
# How long a rerun's jobs may take to appear before the old failures are taken as its result. Also how long one
# caller has to ask for a rerun before another may.
RERUN_SHOWS_SECONDS = 180


class RepairError(errors.OutsideError, RuntimeError):
    """A rerun an operator asked for could not be started. The message says what to do."""


def for_fix_run(check: dict[str, Any]) -> bool:
    """Whether a check the repair row keeps (_evidence) is a failure of the code, which a fix task fixes: what
    failures.of_check said of it (`next`). A row kept before that was recorded lacks it, and reads as the failure it
    was then."""
    return str(check.get("next") or failures.FIX_RUN) == failures.FIX_RUN


def failed_and_stopped(checks: list[dict[str, Any]]) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """The code host's checks a repair row keeps, as the ones that failed and the ones that stopped. The one rule for
    both: what needs the operator (planner/actions.py base_said) and Repo health (planner/repo_health.py), so the
    needs list, the Repos page and its marker never disagree. A check failed when its failure is the code's
    (for_fix_run), which a fix task fixes. That includes one that stopped at a time limit of twice its usual time or
    more: the code most likely makes it hang (failures.of_check). Every other check stopped where the code is not to
    blame, such as on a lost runner or at a time limit that is too low, and no change to the code fixes it. Each keeps
    its order."""
    failed = [check for check in checks if for_fix_run(check)]
    return failed, [check for check in checks if not for_fix_run(check)]


@dataclass
class Base:
    """How a base branch's newest commit stands. checks: the names that did not pass or are still running. reran: the
    failed checks this look asked the code host to run again. started: the stopped checks it started again."""

    state: str
    sha: str = ""
    checks: list[str] = field(default_factory=list)
    reran: list[str] = field(default_factory=list)
    started: list[code_hosts.CheckRun] = field(default_factory=list)


def most_reruns() -> int:
    """How many times a failed job is run again before its failure stands (the task policy's rerun_checks). 0 runs
    nothing again, a stopped job included."""
    from meta_harness.config.kinds import remedy_tries
    from meta_harness.run_service import routing

    return remedy_tries(routing.task_policy(), "rerun_checks")


def watch(repo: str, base: str, sha: str, task_id: str, goal_id: str) -> None:
    """Records that this task merged the commit, so what its checks find is this task's to fix."""
    with db.session(autocommit=True) as conn:
        conn.execute(
            "INSERT INTO run_service.base_repair (repo, commit_sha, base, task_id, goal_id) "
            "VALUES (%s, %s, %s, %s, %s) ON CONFLICT (repo, commit_sha) DO UPDATE "
            "SET task_id = EXCLUDED.task_id, goal_id = EXCLUDED.goal_id",
            (repo.lower(), sha, base, task_id, goal_id),
        )


def merged_by(repo: str, sha: str) -> str:
    """The task that merged the commit, as `watch` recorded it; "" when no task did."""
    with db.session(autocommit=True) as conn:
        row = conn.execute(
            "SELECT task_id FROM run_service.base_repair WHERE repo = %s AND commit_sha = %s", (repo.lower(), sha)
        ).fetchone()
    return str(row[0]) if row else ""


def current(repo: str) -> dict[str, Any] | None:
    """The repo's base at its newest commit anyone looked at; None when nobody has."""
    with db.session(autocommit=True) as conn, conn.cursor(row_factory=dict_row) as cur:
        cur.execute(
            "SELECT *, coalesce(looked_at < now() - interval '1 minute', true) AS old "
            "FROM run_service.base_repair WHERE repo = %s AND looked_at IS NOT NULL ORDER BY looked_at DESC LIMIT 1",
            (repo.lower(),),
        )
        return cur.fetchone()


def _seen(repo: str, base: str, sha: str, state: str, goal_id: str, checks: list[dict] | None = None) -> str:
    """Records how the commit stands, and returns the state kept. While a rerun is under way its running checks
    are the rerun's, so a commit that is rerunning stays so until they end."""
    with db.session(autocommit=True) as conn:
        row = conn.execute(
            "INSERT INTO run_service.base_repair AS kept (repo, commit_sha, base, state, checks, goal_id, looked_at) "
            "VALUES (%(repo)s, %(sha)s, %(base)s, %(state)s, %(checks)s, %(goal)s, now()) "
            "ON CONFLICT (repo, commit_sha) DO UPDATE SET looked_at = now(), checks = EXCLUDED.checks, "
            "goal_id = CASE WHEN kept.goal_id = '' THEN EXCLUDED.goal_id ELSE kept.goal_id END, "
            "state = CASE WHEN EXCLUDED.state = 'running' AND kept.state = 'rerunning' THEN kept.state "
            "ELSE EXCLUDED.state END RETURNING state",
            {
                "repo": repo.lower(),
                "sha": sha,
                "base": base,
                "state": state,
                "checks": Jsonb(checks or []),
                "goal": goal_id,
            },
        ).fetchone()
    return str(row[0]) if row else state


def _claim(repo: str, base: str, sha: str, goal_id: str) -> bool:
    """Takes the next step for a failed commit, for this caller alone. Refused while another caller holds it or
    its rerun has not had time to show, and once its failure stands. A caller that died gives it up in time."""
    with db.session(autocommit=True) as conn:
        row = conn.execute(
            "INSERT INTO run_service.base_repair AS kept "
            "(repo, commit_sha, base, state, goal_id, rerun_at, looked_at) "
            "VALUES (%(repo)s, %(sha)s, %(base)s, 'rerunning', %(goal)s, now(), now()) "
            "ON CONFLICT (repo, commit_sha) DO UPDATE SET state = 'rerunning', rerun_at = now(), looked_at = now(), "
            "goal_id = CASE WHEN kept.goal_id = '' THEN EXCLUDED.goal_id ELSE kept.goal_id END "
            "WHERE kept.state <> 'failed' AND (kept.rerun_at IS NULL "
            "OR kept.rerun_at < now() - make_interval(secs => %(shows)s)) RETURNING 1",
            {"repo": repo.lower(), "sha": sha, "base": base, "goal": goal_id, "shows": RERUN_SHOWS_SECONDS},
        ).fetchone()
    return row is not None


class _Moved(Exception):
    """The base has a newer commit, so nothing is rerun on this one."""


@dataclass
class _Judged:
    """What one look found of the checks that did not pass: what failures.of_check said of each, each workflow run's
    attempt (how often its jobs ran at this commit), how long each check usually takes, the checks it ran again, and
    why the code host would not run one again."""

    answers: list[tuple[code_hosts.CheckRun, failures.CheckFailure]]
    attempts: dict[int, int]
    usual: dict[str, int]
    again: checks_again.Again
    why: str = ""


def _answers(
    runs: list[code_hosts.CheckRun],
    attempts: dict[int, int],
    most: int | None,
    usual: dict[str, int],
    refused: Collection[str] = (),
) -> list[tuple[code_hosts.CheckRun, failures.CheckFailure]]:
    """What failures.of_check says of each check that did not pass on the base's newest commit. Its commit is the
    newest, so no newer commit holds it. A stop the host says a newer run replaced was left out, or reads as
    canceled when its newer run is not there (failures.unpassed).

    most: the attempt a workflow run may be at for its failed checks to run again (most_reruns), or None when an
    operator asked or an outage's hold ended: those run again however often they ran, and a stopped check is started
    again as if it had not been. Otherwise a stopped check was started again as often as its workflow run's attempt
    is past the first. A check whose workflow run's attempt is not known, that is no GitHub Actions job, or that the
    code host refused (refused) cannot run again. usual: how long each check usually takes."""
    found = []
    for run in runs:
        # A workflow run whose attempt could not be read is not run again: nothing would bound how often.
        can = (run.actions_run or 0) in attempts and run.name not in refused and most != 0
        if run.ended == code_hosts.FAILED:
            left = can and (most is None or attempts[run.actions_run or 0] <= most)
            found.append((run, checks_again.of_run(run, rerun_left=left)))
            continue
        starts = 0 if most is None else checks_again.starts(run, attempts)
        found.append((run, checks_again.of_run(run, starts=starts, startable=can, usual_seconds=usual.get(run.name))))
    return found


def _refused(repo: str, refused: list[tuple[int, list[code_hosts.CheckRun], code_hosts.CodeHostError]]) -> str:
    """Logs each workflow run the code host would not run again, or whose attempt it would not say, and returns the
    last error's words."""
    why = ""
    for run_id, mine, err in refused:
        why = str(err)
        if any(run.ended == code_hosts.FAILED for run in mine):
            log.warning(
                "%s: could not rerun workflow run %s: %s; its failure stands",
                repo,
                run_id,
                err,
                extra={"problem": "outside"},
            )
        else:
            log.warning(
                "%s: could not start workflow run %s again: %s; its stopped checks go to their owner",
                repo,
                run_id,
                err,
                extra={"problem": "outside"},
            )
    return why


async def _usual(repo: str, runs: list[code_hosts.CheckRun]) -> dict[str, int]:
    """How long the repo's checks usually take, by name (checks_again.usual_seconds), read only when a check stopped
    at its time limit. None known when it cannot be read: such a check then goes to a person, never to a fix task."""
    if not any(checks_again.at_limit(run) for run in runs):
        return {}
    found, err = await checks_again.usual_seconds(repo)
    if err is not None:
        log.warning(
            "%s: could not read how long the default branch's checks usually take: %s",
            repo,
            err,
            extra={"problem": "outside"},
        )
    return found


async def _judge(repo: str, base: str, sha: str, runs: list[code_hosts.CheckRun], most: int | None) -> _Judged:
    """Asks failures.of_check of each check that did not pass, and runs again each it says to (a failed check's
    re-run, a stopped check's start) through the one loop that does (checks_again.run_again). The base's newest
    commit is read again right before each workflow run is run again: a job may be a deploy, and one run again on an
    older commit would put old code over new. A check that could not run again is asked again, and goes to its row
    for a check that cannot.

    Raises:
        _Moved: The base has a newer commit.
    """
    attempts, unread = await checks_again.attempts(repo, runs)
    why = _refused(repo, unread)
    usual = await _usual(repo, runs)
    answers = _answers(runs, attempts, most, usual)
    again = [run for run, found in answers if found.step in (failures.RERUN, failures.START_AGAIN)]

    async def newest() -> None:
        if await code_hosts.of().branch_head(repo, base) != sha:
            raise _Moved

    # Each was judged on the attempts just read, so the loop asks no attempt again.
    done = await checks_again.run_again(repo, again, lambda run: None, before=newest) if again else None
    done = done or checks_again.Again()
    why = _refused(repo, done.refused) or why
    if done.refused:
        refused = {run.name for _, mine, _ in done.refused for run in mine}
        answers = _answers(runs, attempts, most, usual, refused)
    return _Judged(answers, attempts, usual, done, why)


def _ran_again(state: str, sha: str, names: list[str], judged: _Judged) -> Base:
    """The base while what this look ran again runs: the failed checks re-run and the stopped ones started."""
    reran = sorted({run.name for run in judged.again.ran if run.ended == code_hosts.FAILED})
    started = [run for run in judged.again.ran if run.ended != code_hosts.FAILED]
    return Base(state, sha, names, reran=reran, started=started)


async def _evidence(repo: str, judged: _Judged) -> list[dict]:
    """What each check that did not pass says, for the row: its job's log up to where it ended, else its summary, its
    run's page, and what failures.of_check said of it: whose it is, the next step (`next`) and the cause a person is
    asked about. A stopped one also keeps why it stopped, the host's words, its time limit and usual time in seconds,
    the step that was running when its limit stopped it, and how often it was started again at this commit. The
    planner reads them (planner/base_fix.py, planner/actions.py base_said), and said.py words them. The row's checks
    are JSON: code from before these were kept ignores them, and reads a row without them as a failure of the code
    (for_fix_run). The needs list and Repo health tell its failed checks from its stopped ones the same way
    (failed_and_stopped)."""
    found = []
    for run, answer in judged.answers:
        output = ""
        if run.actions_run and len(found) < code_hosts.JOB_LOGS_MOST:
            try:
                output = await code_hosts.of().failed_job_log(repo, run.actions_run, run.name)
            except code_hosts.CodeHostError as err:
                log.warning(
                    "%s: the log of the failed check %s could not be read: %s",
                    repo,
                    run.name,
                    err,
                    extra={"problem": "outside"},
                )
        url = f"https://github.com/{repo}/actions/runs/{run.actions_run}" if run.actions_run else ""
        entry: dict[str, Any] = {
            "name": run.name,
            "output": output or run.summary,
            "url": url,
            "whose": answer.whose,
            "next": answer.step,
            "cause": answer.cause,
        }
        if run.ended != code_hosts.FAILED:
            entry |= {
                "stop": run.stop,
                "reason": run.reason,
                "limit_seconds": run.limit_seconds,
                "usual_seconds": judged.usual.get(run.name),
                "step": await _stopped_step(repo, run),
                "started": checks_again.starts(run, judged.attempts),
            }
        found.append(entry)
    return found


async def _stopped_step(repo: str, run: code_hosts.CheckRun) -> str:
    """The step a check's job was running when its time limit stopped it (checks_again.stopped_step). "" for another
    stop, and when it cannot be told: a read that fails is logged, and the row is kept without it."""
    step, err = await checks_again.stopped_step(repo, run)
    if err is not None:
        log.warning(
            "%s: could not read the step %s stopped in on the default branch: %s",
            repo,
            run.name,
            err,
            extra={"problem": "outside"},
        )
    return step


async def look(repo: str, base: str, goal_id: str = "") -> Base:
    """How the base's newest commit stands now, after taking the next step for each check there that did not pass.
    Calling it again, from anywhere, repeats nothing. A local repo has no checks, and is healthy.

    Raises:
        CodeHostError: The code host could not be asked.
    """
    if code_hosts.is_local(repo):
        return Base(HEALTHY)
    sha = await code_hosts.of().branch_head(repo, base)
    runs = await code_hosts.of().check_runs(repo, sha)
    found = failures.unpassed(runs)
    running = sorted({r.name for r in runs if r.status != "completed"})
    if not runs and await code_hosts.of().pending_suites(repo, sha):
        # A commit pushed a moment ago: its workflows are queued and none of their jobs is a check yet.
        running = ["checks that have not started"]
    if running:
        # GitHub reruns a workflow run's failed jobs only once the whole run has ended, so a failure waits too.
        state = await asyncio.to_thread(_seen, repo, base, sha, RUNNING, goal_id)
        return Base(state, sha, sorted({r.name for r in found}) or running)
    if not found:
        await asyncio.to_thread(_seen, repo, base, sha, HEALTHY, goal_id)
        return Base(HEALTHY, sha)
    names = sorted({r.name for r in found})
    if (await outside.health()).is_down(HELD_BY):
        # A check that stopped while GitHub Actions is down is the outage's (failures.of_check waits for Actions), and
        # one that failed then says nothing about the branch either: a rerun now starts nothing or fails the same way.
        # They are held: not rerun, not counted as failing, and no fix task is started for them until they have run
        # again after Actions is back.
        await asyncio.to_thread(_seen, repo, base, sha, RUNNING, goal_id)
        await asyncio.to_thread(_hold, repo, sha, HELD_BY)
        return Base(RUNNING, sha, names)
    if await asyncio.to_thread(_release, repo, sha):
        # Held through an outage that is over: what did not pass runs once more, however often it ran before, and
        # what it says then is the first that counts.
        try:
            judged = await _judge(repo, base, sha, found, None)
        except _Moved:
            return Base(RUNNING, sha, names)
        if judged.again.ran:
            await asyncio.to_thread(_rerunning, repo, sha)
            return _ran_again(RERUNNING, sha, names, judged)
    if not await asyncio.to_thread(_claim, repo, base, sha, goal_id):
        kept = await asyncio.to_thread(_touch, repo, sha)
        return Base(kept, sha, names)
    try:
        judged = await _judge(repo, base, sha, found, await asyncio.to_thread(most_reruns))
    except _Moved:
        # The newer commit's own checks decide, at the next look.
        return Base(RUNNING, sha, names)
    if judged.again.ran:
        return _ran_again(RERUNNING, sha, names, judged)
    # Each check is the code's to fix (a fix task), or is a stop a person is asked about: the row says which.
    evidence = await _evidence(repo, judged)
    await asyncio.to_thread(_seen, repo, base, sha, FAILED, goal_id, evidence)
    return Base(FAILED, sha, names)


# The outside system whose outage holds a base's failed checks.
HELD_BY = "github_actions"


def _hold(repo: str, sha: str, system: str) -> None:
    """Marks the commit's failed checks as held by an outside system's outage."""
    with db.session(autocommit=True) as conn:
        conn.execute(
            "UPDATE run_service.base_repair SET held_by = %s WHERE repo = %s AND commit_sha = %s",
            (system, repo.lower(), sha),
        )


def _release(repo: str, sha: str) -> bool:
    """Ends the hold on the commit's failed checks. True for the one caller that ended it."""
    with db.session(autocommit=True) as conn:
        row = conn.execute(
            "UPDATE run_service.base_repair SET held_by = NULL WHERE repo = %s AND commit_sha = %s "
            "AND held_by IS NOT NULL RETURNING 1",
            (repo.lower(), sha),
        ).fetchone()
    return row is not None


def _rerunning(repo: str, sha: str) -> None:
    with db.session(autocommit=True) as conn:
        conn.execute(
            "UPDATE run_service.base_repair SET state = 'rerunning', rerun_at = now(), looked_at = now() "
            "WHERE repo = %s AND commit_sha = %s",
            (repo.lower(), sha),
        )


def held_by(repo: str) -> str:
    """The outside system the base's failed checks are held by, or "" when they are not held."""
    row = current(repo)
    return str((row or {}).get("held_by") or "")


def _touch(repo: str, sha: str) -> str:
    """Marks the commit as looked at, and returns its state."""
    with db.session(autocommit=True) as conn:
        row = conn.execute(
            "UPDATE run_service.base_repair SET looked_at = now() WHERE repo = %s AND commit_sha = %s RETURNING state",
            (repo.lower(), sha),
        ).fetchone()
    return str(row[0]) if row else FAILED


async def rerun(repo: str) -> list[str]:
    """Runs the base's checks that did not pass again because an operator asked, however often they ran: a failed
    check's jobs, and a stopped check's. Returns their names.

    Raises:
        RepairError: There is nothing to rerun, or the code host refused.
        CodeHostError: The code host could not be asked.
    """
    row = await asyncio.to_thread(current, repo)
    if row is None or row["state"] != FAILED:
        raise RepairError("the default branch has no failed check waiting to be rerun. Reload the page")
    sha, base = row["commit_sha"], row["base"]
    newer = RepairError(
        "the default branch has a newer commit, and its checks are the ones that count now. Muxxy reads them "
        "within a few minutes"
    )
    if await code_hosts.of().branch_head(repo, base) != sha:
        raise newer
    found = failures.unpassed(await code_hosts.of().check_runs(repo, sha))
    # A fix task is offered only when what of_check said of a check that did not pass is a fix run: one for a stop that
    # is not the code's would send a model at a failure no change to the code can fix.
    fixable = bool(failed_and_stopped(row["checks"] or [])[0])
    if not any(r.actions_run for r in found):
        if fixable:
            raise RepairError(
                "the failed checks are not GitHub Actions jobs, so Muxxy cannot rerun them. Start a fix task, or "
                "rerun them where they run"
            )
        raise RepairError(
            "the checks that stopped are not GitHub Actions jobs, so Muxxy cannot run them again. Run them again "
            "where they run"
        )

    def take(state: str, held: str) -> bool:
        with db.session(autocommit=True) as conn:
            done = conn.execute(
                "UPDATE run_service.base_repair SET state = %s, rerun_at = now() "
                "WHERE repo = %s AND commit_sha = %s AND state = %s RETURNING 1",
                (state, repo.lower(), sha, held),
            ).fetchone()
        return done is not None

    if not await asyncio.to_thread(take, RERUNNING, FAILED):
        raise RepairError("the checks are being rerun already. Reload the page")
    try:
        judged = await _judge(repo, base, sha, found, None)
    except _Moved:
        await asyncio.to_thread(take, FAILED, RERUNNING)
        raise newer from None
    if not judged.again.ran:
        await asyncio.to_thread(take, FAILED, RERUNNING)
        if fixable:
            raise RepairError(f"GitHub would not rerun the checks: {judged.why}. Start a fix task instead")
        raise RepairError(f"GitHub would not run the checks again: {judged.why}. Run them again on GitHub")
    return sorted({run.name for run in judged.again.ran})
