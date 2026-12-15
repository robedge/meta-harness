"""Which of a change's failed checks the change caused, and which it found failing on its base.

A pull request merges when main is better with it than without it, and the base's own failing checks are separate
work (first principle 2, docs/technical-design.md "Failures on the base"). So a failure the base shares is not the
change's: no fix run is spent on it, and it does not keep the pull request from its review. Every reader of a
change's checks asks this module which failures are the change's own: the wait for a pull request's checks
(`activities.wait_checks`), the wait for a merge commit's (`activities._not_this_merges`), and, through `state_of`,
a merge GitHub refused (`activities._refused_checks`), the Task Manager's read of a parked pull request
(`supervisor/loop.py`) and the goal sweep's record of one (`planner/sweep.py`).

A check is the base's when it failed on a commit of the base the change stands on:

- for a pull request's head, the base's newest commit, and the commit of the base the head was built on. That one
  is older once the base has moved on, and it keeps a failure the base has fixed since the base's: bringing the
  base in clears it, and a fix run would only repeat the base's fix.
- for a merge commit, the commit before it.

A check that has not ended on the base says nothing, and neither does one that stopped there: a stop is no failure
of the base's code, so it cannot be the cause of the change's failure (base_repair.py has it). When the base cannot be
read, every failure is the change's, as it was before the base was looked at.
"""

import logging
from collections.abc import Collection, Iterable
from dataclasses import dataclass, field

from meta_harness import code_hosts
from meta_harness.supervisor import failures, pulls

log = logging.getLogger("meta_harness.run_service")


def failing(runs: Iterable[code_hosts.CheckRun]) -> set[str]:
    """The checks that failed: one of their own steps failed. A check that stopped (canceled, at its time limit, a
    lost runner) did not finish, so it says nothing about a change's failure."""
    return {r.name for r in runs if r.status == "completed" and r.ended == code_hosts.FAILED}


async def shared(
    repo: str, failed: Collection[str], commits: Iterable[str], host: code_hosts.CodeHost | None = None
) -> list[str]:
    """Of the failed checks, the ones that fail on one of these commits of the base too: the base's own, which the
    change did not cause. Raises what the code host raises."""
    host = host or code_hosts.of()
    names, found = set(failed), set()
    for commit in dict.fromkeys(c for c in commits if c):
        if not names - found:
            break
        found |= names & failing(await host.check_runs(repo, commit))
    return sorted(found)


@dataclass
class Whose:
    """Whose a pull request head's failed checks are. caused: the change's, which a fix run fixes. inherited: the
    base's. unfixed: those of inherited that the base's newest commit has not passed yet, so a merge waits for
    them; once none is left, bringing the base in clears the rest."""

    caused: list[str] = field(default_factory=list)
    inherited: list[str] = field(default_factory=list)
    unfixed: list[str] = field(default_factory=list)


async def of_head(
    repo: str, base: str, head: str, failed: Collection[str], host: code_hosts.CodeHost | None = None
) -> Whose:
    """Whose the failed checks on a pull request's head are, against base, the branch it merges into. With no base
    named, or a base that cannot be read, every one is the change's."""
    names = sorted(set(failed))
    if not names or not base or code_hosts.is_local(repo):
        return Whose(caused=names)
    host = host or code_hosts.of()
    try:
        newest = await host.branch_head(repo, base)
        newest_runs = await host.check_runs(repo, newest) if newest else []
        inherited = set(names) & failing(newest_runs)
        if set(names) - inherited:
            sits_on = await host.merge_base(repo, base, head)
            if sits_on and sits_on != newest:
                inherited |= set(await shared(repo, set(names) - inherited, [sits_on], host))
    except Exception as err:  # noqa: BLE001 - the failures are then the change's, as before the base was read
        # These reads ask the code host only, so what fails them is the code host.
        log.warning(
            "could not tell which failed checks at %s fail on the base too: %s",
            head[:12],
            err,
            extra={"problem": "outside"},
        )
        return Whose(caused=names)
    # Passed there, or replaced there by a newer run that is there too, which is nobody's (failures.unpassed). One
    # that failed or stopped there, or still runs, has not passed yet: base repair runs it again first.
    left = {r.name for r in failures.unpassed(newest_runs)}
    passed = {r.name for r in newest_runs if r.status == "completed" and r.name not in left}
    return Whose(
        caused=[name for name in names if name not in inherited],
        inherited=sorted(inherited),
        unfixed=sorted(inherited - passed),
    )


async def state_of(
    repo: str, base: str, head: str, checks: code_hosts.ChecksState, host: code_hosts.CodeHost | None = None
) -> tuple[str, Whose]:
    """How a pull request's head's checks stand once each failure the base has too is the base's (of_head), with
    whose the failures are. The state is code_hosts.checks_state's, unless every failure is the base's: then a check
    that stopped beside them makes it stopped, since a stop holds the merge until the check runs again, and else it
    is pulls.INHERITED (whose.unfixed says whether the base still fails one). The Task Manager's read of a parked
    pull request, a merge GitHub refused and the goal sweep's record all read this one answer."""
    if checks.state != "failed":
        return checks.state, Whose()
    whose = await of_head(repo, base, head, checks.failed, host=host)
    return state_with(checks, whose), whose


def state_with(checks: code_hosts.ChecksState, whose: Whose) -> str:
    """How a head's checks stand once `whose` says which of its failures are the base's: state_of's answer, for a
    reader that already knows whose they are, such as the Checks tab, which keeps that answer between its reads
    (planner/service.py pull_checks). Failed while any failure is the change's. With every one the base's, stopped when
    a check stopped beside them, else pulls.INHERITED. Any other state is checks_state's own."""
    if checks.state != "failed" or whose.caused:
        return checks.state
    return "stopped" if checks.stopped else pulls.INHERITED
