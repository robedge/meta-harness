"""What Muxxy asks of a code host (AGENTS.md).

`CodeHost` is the one interface: repos, branches, pull requests, checks, merges and workflow files. GitHub is its
adapter (code_hosts/github.py). The types a call answers with, and the error every call raises, are here, so a
caller names none of the adapter's own.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable, Collection, Mapping
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import TYPE_CHECKING, Any, Protocol

from meta_harness import errors

# How a check ended (CheckRun.ended) and why a stopped one stopped (CheckRun.stop): one vocabulary, which the rules
# for whose a check is read too (check_endings.py).
from meta_harness.check_endings import (
    CANCELED as CANCELED,
    ERRORED as ERRORED,
    FAILED as FAILED,
    LOST_RUNNER as LOST_RUNNER,
    NEEDS_ACTION as NEEDS_ACTION,
    NOT_STARTED as NOT_STARTED,
    PASSED as PASSED,
    REPLACED as REPLACED,
    STALE as STALE,
    STOPPED as STOPPED,
    TIME_LIMIT as TIME_LIMIT,
)

if TYPE_CHECKING:
    import httpx

    from meta_harness.run_service.provenance import Provenance


class CodeHostError(errors.OutsideError, RuntimeError):
    """A git command or code-host call failed. `retryable` is False when repeating it would fail the same way."""

    def __init__(self, message: str, retryable: bool = True, status: int | None = None) -> None:
        super().__init__(message)
        self.retryable = retryable
        # The code host's HTTP status, when it answered one.
        self.status = status


class CodeHostSettingError(errors.SettingError, CodeHostError):
    """The code host refused for a setting a person changes: an App's permission or repos, a repo's own setting, a
    person's GitHub connection. A setting error, so Muxxy Health shows it as setup with where it is fixed; still a
    CodeHostError, so every caller that goes on past a failed call to the code host goes on past this one
    (docs/technical-design.md, "Creating a goal"). said: what GitHub answered, kept apart from the remedy."""

    def __init__(self, message: str, said: str = "", status: int | None = 403, fix_at: str | None = None) -> None:
        super().__init__(message, retryable=False, status=status)
        self.said = said or message
        if fix_at:
            self.fix_at = fix_at


def app_place(permissions: dict[str, str] | None) -> str:
    """Where a missing permission of the GitHub App is fixed, naming the permissions the call asked for
    (problems.FIX_AT). Every line that met the same missing permission then names the same place, so System
    health shows them as one card (health/causes.py)."""
    named = ",".join(
        f"{name}={level}" for name, level in sorted((permissions or {}).items()) if level in ("read", "write")
    )
    return f"github_app:{named}" if named else "github_app"


class GrantMissing(CodeHostSettingError):
    """The GitHub App lacks a permission the call needs, and a sysadmin grants it. A setting error, so Muxxy Health
    shows it as setup with its place to fix; still a CodeHostError, so every caller that goes on past a failed call
    to the code host goes on past this one (docs/technical-design.md, "Creating a goal")."""

    fix_at = "github_app"

    def __init__(self, said: str, permissions: dict[str, str] | None = None, status: int | None = 403) -> None:
        wanted = ", ".join(f"{name}: {level}" for name, level in (permissions or {}).items())
        super().__init__(
            f"the GitHub App lacks a permission{f' ({wanted})' if wanted else ''}: {said}. A sysadmin grants it in "
            "the GitHub App's settings, then accepts the new permissions on its installation",
            said,
            status,
        )
        self.permissions = dict(permissions or {})
        self.fix_at = app_place(self.permissions)


class RepoNotInstalled(CodeHostSettingError):
    """The GitHub App's installation does not include the repo. A sysadmin adds it to the installation's
    repository access, or removes it from Muxxy's repos."""

    fix_at = "github_app"

    def __init__(self, said: str, status: int | None = 422) -> None:
        super().__init__(
            f"the GitHub App's installation does not include the repo: {said}. A sysadmin adds the repo under the "
            "installation's Repository access on GitHub, or removes it from Muxxy's repos",
            said,
            status,
        )


class AlertsOff(CodeHostSettingError):
    """GitHub refused a read of a kind of security alert for a setting of the repo's or the App's: the alerts are
    turned off, or the App lacks their grant. said: GitHub's answer; remedy: what the sysadmin does; fix_at: where."""

    def __init__(self, said: str, remedy: str, fix_at: str) -> None:
        super().__init__(f"{said}. {remedy}", said, 403, fix_at)


class AlertsPartlyRead(CodeHostError):
    """A kind of security alert could not be read for a reason other than the setup, as an outage. `errors` holds
    each such kind with its error, and `found` the alerts of the kinds that were read, so they are still filed."""

    def __init__(self, errors: list[tuple[str, CodeHostError]], found: list[dict[str, Any]]) -> None:
        first = errors[0][1]
        said = "; ".join(f"{kind.replace('_', ' ')} alerts: {err}" for kind, err in errors)
        super().__init__(said, retryable=any(err.retryable for _, err in errors), status=first.status)
        self.errors = errors
        self.found = found
        # The refs of the issues filed for `found`, once a caller has filed them.
        self.filed: list[str] = []


@dataclass
class Ticket:
    ref: str
    repo: str
    title: str
    body: str
    checks: list[str]


@dataclass
class Published:
    branch: str
    base: str
    commit: str
    files: list[str]
    pr_url: str
    created: bool
    # The files the run created that carry a provenance header (run_service/provenance_headers.py).
    stamped: list[str] = field(default_factory=list)


@dataclass
class WorkflowChange:
    """A change to a repo's workflow files. digest names the files' paths, modes and contents exactly, and those
    of the repo files they run (`called`)."""

    digest: str
    # The workflow and local action files the change touches: what a message about the change names.
    files: list[str]
    diff: str
    # The other repo files those run, changed or not. diff shows each, and a file it cannot show is named there.
    called: list[str] = field(default_factory=list)


class ApprovalNeeded(errors.NotNow):
    """A push changes workflow files, and nobody has approved that change. Nothing was pushed."""

    def __init__(self, change: WorkflowChange, branch: str = "", base: str = "") -> None:
        super().__init__(f"{', '.join(change.files)} changed, and nobody has approved it")
        self.change = change
        # Where the commit that was not pushed is, and what it left: a fix run goes on from it.
        self.branch, self.base = branch, base


@dataclass
class CheckRun:
    name: str
    # queued, in_progress or completed.
    status: str
    # How it ended once completed: PASSED, FAILED or STOPPED. None while it runs.
    ended: str | None
    summary: str
    # The GitHub Actions workflow run behind the check, when it is one: what a re-run of its failed jobs names.
    actions_run: int | None = None
    # When it completed, as the code host says (ISO 8601); None while it runs or when the host does not say.
    completed_at: str | None = None
    # Why a stopped check stopped: TIME_LIMIT, REPLACED, CANCELED, LOST_RUNNER, STALE, NOT_STARTED, NEEDS_ACTION or
    # ERRORED.
    # "" for a check that did not stop, and for one whose host gave a way of ending Muxxy does not know.
    stop: str = ""
    # The host's own words for the stop, such as "The job has exceeded the maximum execution time of 10m0s". "" when
    # the host gave none.
    reason: str = ""
    # The time limit that stopped it, in seconds, when the host said it.
    limit_seconds: int | None = None
    # A passed check the host skipped, or that ended neutral: neither ran its work and succeeded. A skipped deploy
    # deployed nothing.
    skipped: bool = False
    neutral: bool = False

    @property
    def succeeded(self) -> bool:
        """Whether it ran and succeeded: passed, and neither skipped nor neutral. What says a deploy deployed."""
        return self.ended == PASSED and not self.skipped and not self.neutral

    @classmethod
    def of_details(cls, check: Mapping[str, Any]) -> CheckRun:
        """A check as CodeHost.check_details gives it, as check_runs gives the same run. A reader of what an operator
        is shown of a commit's checks sums them with checks_state, so it counts them as every other reader does."""
        return cls(
            name=str(check["name"]),
            status=str(check.get("status") or ""),
            ended=check.get("ended"),
            summary="",
            completed_at=check.get("completed_at"),
            stop=str(check.get("stop") or ""),
            reason=str(check.get("reason") or ""),
            limit_seconds=check.get("limit_seconds"),
            skipped=bool(check.get("skipped")),
            neutral=bool(check.get("neutral")),
        )


@dataclass(frozen=True)
class WorkflowRun:
    """A GitHub Actions workflow run on a commit: its id (what CheckRun.actions_run names), the workflow it is a run
    of, the event that started it (pull_request, push, ...), its number, which orders the runs of one workflow, and
    the branch or tag it ran for ("" when the host names none)."""

    id: int
    workflow: int
    event: str
    number: int
    ref: str = ""


# The events whose workflows a pull request closed and reopened runs again (CodeHost.restart_checks). A run started by
# any other event, such as a push, is not run again by it.
REOPEN_EVENTS = ("pull_request", "pull_request_target")


# How a commit's checks stand together (ChecksState.state), as code_hosts.checks_state says it: pending (a check has
# not completed), failed (a check failed), stopped (none failed, and a check stopped before it finished), missing
# (every check that ran passed, and a check the base branch requires has no run on the commit at all), passed, or
# none (the commit has no checks yet).
CHECKS_STATES = ("pending", "failed", "stopped", "missing", "passed", "none")


@dataclass
class ChecksState:
    # One of CHECKS_STATES.
    state: str
    # The checks that ended FAILED.
    failed: list[str]
    # The checks the base branch requires that have no run on the commit, in any state.
    missing: list[str] = field(default_factory=list)
    # The checks that stopped before they finished, listed beside failed ones too.
    stopped: list[str] = field(default_factory=list)
    # The runs the two lists name, as failures.unpassed gives them, for a reader that says why one stopped. A check the
    # host says a newer run replaced, whose newer run is not on the commit, is here with its stop rewritten as CANCELED
    # and the host's own words kept as its reason.
    unpassed: list[CheckRun] = field(default_factory=list)


@dataclass
class PullRequest:
    repo: str
    number: int
    url: str
    # open, draft, merged or closed (closed without merging).
    state: str
    head_sha: str
    merge_sha: str
    # When it merged or closed, as the code host's ISO time; empty while it is open, or when the host does not say.
    ended_at: str = ""
    # The branch it merges into; empty when the host does not say. Whose a failed check is reads it
    # (run_service/base_failures.py).
    base: str = ""


@dataclass(frozen=True)
class Release:
    """A published release of a repo: its tag, its page and when it was published."""

    tag: str
    url: str
    published_at: datetime | None


class CodeHost(Protocol):
    """A code host, for one piece of work: whose access each call uses is the work's (`Work.acts_as`)."""

    # Why a goal's access may not push a change to the repo's workflow files, and what to do about it. "" when it
    # may. A goal acts as its operator, or as the GitHub App when it has none (acting.py).
    async def why_no_workflows(self, repo: str) -> str: ...

    # Raises CodeHostError unless repo is owner/name with a GitHub App, or a local bare git repo the deployment allows.
    def check_repo(self, repo: str) -> None: ...

    # The default branch's files: `tree` holds each entry's path and type, and `truncated` says the list was cut.
    async def tree(self, repo: str) -> dict[str, Any]: ...

    # One path on the default branch: a file's type, encoding and content, or a folder's entries.
    async def file(self, repo: str, path: str) -> Any: ...

    # A GitHub issue's title, body and acceptance checks. Reads only.
    async def read_ticket(self, ref: str) -> Ticket: ...

    # Clones repo into workspace, unless an earlier attempt did, and checks out branch, else the default branch.
    # Returns the branch checked out. merge_message, with merge_base, is the message of the merge commit a clean
    # merge makes, with its provenance; empty leaves git's own.
    async def clone(
        self,
        repo: str,
        workspace: Path,
        git_dir: Path,
        branch: str = "",
        merge_base: str = "",
        merge_message: str = "",
        onto: tuple[Path, str] | None = None,
    ) -> str: ...

    # Commits whatever pi changed onto a new branch, pushes it, and opens the pull request.
    async def publish(
        self,
        *,
        repo: str,
        workspace: Path,
        git_dir: Path,
        branch: str,
        title: str,
        body: str | Callable[[list[str]], Awaitable[str]],
        commit_message: str,
        pr_record: Path,
        headers: Callable[[list[str]], Awaitable[list[str]]] | None = None,
        approved: Callable[[WorkflowChange], Awaitable[bool]] | None = None,
    ) -> Published | None: ...

    # How many GitHub Actions check suites on a commit have not completed. A workflow that is queued or waiting
    # shows here before any of its jobs is a check run, so the check runs listed at one moment are not yet all the
    # commit will have. A Dependabot update's is none of them (_dependabots).
    async def pending_suites(self, repo: str, sha: str) -> int: ...

    # Every check on a commit: its check runs, and its commit statuses as runs of their own. The jobs of
    # Dependabot updates are no checks of it (_dependabots).
    async def check_runs(self, repo: str, sha: str) -> list[CheckRun]: ...

    # The log of the failed job behind a check, cut to what says why it failed (log_tail). "" when the workflow
    # run has no failed job of that name, or its log is gone.
    async def failed_job_log(
        self, repo: str, run_id: int, check: str, transport: httpx.AsyncBaseTransport | None = None
    ) -> str: ...

    # Which attempt a GitHub Actions workflow run is on: 1 until its jobs are re-run.
    async def run_attempt(self, repo: str, run_id: int) -> int: ...

    # Re-run a GitHub Actions workflow run's failed jobs, as Re-run failed jobs on GitHub does. It runs the jobs that
    # stopped too, so it also starts a stopped check again.
    async def rerun_failed_jobs(self, repo: str, run_id: int) -> None: ...

    # The name of the step a check's GitHub Actions job was running when the host stopped it: the step of the job's
    # newest attempt that ended canceled. "" when the job did not stop, or no step says so.
    async def stopped_step(self, repo: str, run_id: int, check: str) -> str: ...

    # Start a GitHub Actions workflow on a branch with its inputs, as Run workflow on GitHub does.
    async def start_workflow(self, repo: str, workflow: str, branch: str, inputs: dict[str, str]) -> None: ...

    # Every check on a commit (or a branch's newest), for an operator to watch: its name, how it stands, when it
    # started and ended, how long it ran, and where its log is. Commit statuses are included as checks of their
    # own, with no times. The jobs of Dependabot updates are left out, as check_runs does. Read only.
    async def check_details(self, repo: str, ref: str) -> list[dict[str, Any]]: ...

    # The newest run of each of these checks on a merged pull request, as check_details gives it. For a check the
    # default branch skips because its pull request had passed it (deploy/main_checks.py). One that none of the
    # last MERGED_READ ran is left out. passed: only a run that passed counts. Read only.
    async def ran_before_merging(
        self, repo: str, names: Collection[str], passed: bool = False
    ) -> list[dict[str, Any]]: ...

    # How long each of a repo's checks usually takes, in seconds, by name: the time of its newest run that passed,
    # on the default branch's newest commit or, when its run there ended without passing, its last passing run before
    # a merge (ran_before_merging). A check with no passing run in what was read has no usual time. found: that commit's
    # check_details, when the caller read them already. Repo health and the wait for a pull request's checks both
    # read it here, so both show the same number. Read only.
    async def usual_seconds(self, repo: str, found: list[dict[str, Any]] | None = None) -> dict[str, int]: ...

    # The names of a repo's own checks: every check on the default branch's newest commit, running, ended or skipped,
    # once each. Repo health shows them, and a run's and a plan's prompts name them. A local repo has none.
    # found: that commit's check_details, when the caller read them already. Read only.
    async def check_names(self, repo: str, found: list[dict[str, Any]] | None = None) -> list[str]: ...

    # The checks a branch requires before a pull request into it merges: its branch protection's required status
    # checks, and those of the repo's rulesets that apply to it. Reading either needs only the repo's contents or
    # metadata. A branch with neither, or whose rules cannot be read, requires none here, so its checks are judged
    # by the runs alone, as they were before this was read.
    async def required_checks(self, repo: str, branch: str) -> list[str]: ...

    # How a pull request's head commit's checks stand against what its base branch requires.
    async def head_checks(self, repo: str, sha: str, base: str) -> ChecksState: ...

    # Closes and reopens an open pull request, which is GitHub's way to start its workflows again from nothing: a
    # reopened pull request runs every workflow that runs on one (REOPEN_EVENTS), where a re-run needs a run to exist
    # first and runs the workflow files its run started with. For a pull request whose required checks never started,
    # as in a GitHub Actions outage, and one whose base changed a workflow file its runs started before. Leaves a pull
    # request that is not open alone. The commit keeps the old runs beside the new, and check_runs leaves them out
    # once the new ones exist.
    async def restart_checks(self, repo: str, number: int) -> None: ...

    # The newest commit on branch that changed a file in each place a workflow run's files are (WORKFLOW_PATHS): one
    # for each place a commit changed, none for a branch whose history never changed one. Read only.
    async def workflow_commits(self, repo: str, branch: str) -> list[str]: ...

    # The GitHub Actions workflow runs on a commit, each once whatever its attempts: which event started each, for
    # which checks a reopen starts again (REOPEN_EVENTS), and which run of a workflow is its newest for its event and
    # its branch or tag, for which of the commit's check runs stand (check_runs). Read only.
    async def workflow_runs(self, repo: str, sha: str) -> list[WorkflowRun]: ...

    # A pull request's state and head commit. Reads only, with `pull_requests: read`.
    async def read_pull_request(self, repo: str, number: int) -> PullRequest: ...

    # The default branch's newest commit: its sha and the first line of its message. Read only.
    async def head_commit(self, repo: str) -> dict[str, str]: ...

    # The branch's newest commit.
    async def branch_head(self, repo: str, branch: str) -> str: ...

    # What the repo's checks say of the pull request's changed lines that no test runs: the text of their marked
    # comment from COVERAGE_AUTHOR, without the mark, cut to COVERAGE_CHARS. "" when there is none.
    async def uncovered_lines(self, repo: str, number: int) -> str: ...

    # The repo's open security alerts on the code host, code scanning and dependency alike, each as its kind
    # (code_scanning or dependency), number, severity (critical, high, medium or low), a one-line summary, where
    # it is, the version that fixes it when one does, and its address. Each also has its advisory, a CVE or GHSA
    # id ("" for none), and a code scanning alert its rule. A repo with a kind of alert turned off has none of that
    # kind.
    async def security_alerts(self, repo: str) -> list[dict[str, Any]]: ...

    # The newest commit of the repo's default branch: the base a task's run starts from.
    async def base_head(self, repo: str) -> str: ...

    # The pull request as the code host returns it: its state, whether it merged, and its head and base.
    async def pull_request(self, repo: str, number: int) -> dict: ...

    # Posts a review on the pull request at head_sha, with inline comments, and returns its URL.
    async def post_review(
        self,
        repo: str,
        number: int,
        head_sha: str,
        body: str,
        comments: list[dict],
        provenance: Provenance | None = None,
    ) -> str: ...

    # Each file the pull request changes: its path, status, added and removed line counts, and patch.
    async def pull_request_files(self, repo: str, number: int) -> list[dict]: ...

    # Posts a review comment on lines of the pull request's head commit (the new side), and returns its URL. With
    # provenance, the comment ends with its provenance line.
    async def comment_on_lines(
        self,
        repo: str,
        number: int,
        head_sha: str,
        path: str,
        line: int,
        body: str,
        start_line: int | None = None,
        provenance: Provenance | None = None,
    ) -> str: ...

    # Closes an open pull request with a comment saying why, and deletes its branch. Returns what was done. One
    # already closed gets no second comment, and a branch already gone is no error, so a repeat is harmless. A
    # merged pull request is left alone: its work is on the base, and the answer starts with LEFT_MERGED.
    async def close_pull_request(
        self, repo: str, number: int, body: str, branch: str, provenance: Provenance | None = None
    ) -> str: ...

    # Posts a comment on the pull request's conversation, and returns its URL. With provenance, the comment ends
    # with its provenance line.
    async def comment(self, repo: str, number: int, body: str, provenance: Provenance | None = None) -> str: ...

    # The commit before this one on its branch: its first parent. "" for a commit with none.
    async def parent_of(self, repo: str, sha: str) -> str: ...

    # The newest commit on base, when it contains sha; None when base does not hold sha.
    async def newest_containing(self, repo: str, base: str, sha: str) -> str | None: ...

    # Whether commit is sha or comes after it on its history, so it holds sha's change.
    async def contains(self, repo: str, commit: str, sha: str) -> bool: ...

    # The newest commit of base that sha holds: where a branch's change sits on its base. "" when the host does not
    # say.
    async def merge_base(self, repo: str, base: str, sha: str) -> str: ...

    # The repo's newest published releases, newest first, drafts and prereleases left out. A repo with no releases
    # has an empty list.
    async def releases(self, repo: str) -> list[Release]: ...

    # The commit a tag points to, through an annotated tag to its commit. "" when the code host names none.
    async def tag_commit(self, repo: str, tag: str) -> str: ...

    # Squash-merges the pull request if its head is still head_sha. Returns (state, merge sha, head, detail).
    async def merge_pull_request(
        self,
        repo: str,
        number: int,
        head_sha: str,
        base: str | None = None,
        kind: str = "",
        provenance: Provenance | None = None,
    ) -> tuple[str, str, str, str]: ...

    # Brings the base's newest commits into the pull request's branch, before a review reads it. Returns (state,
    # "", head, detail): current when the branch already holds them, head_changed with the new head, or conflict
    # when the base does not merge in cleanly.
    async def bring_base_in(
        self, repo: str, number: int, base: str, head_sha: str, provenance: Provenance | None = None
    ) -> tuple[str, str, str, str]: ...

    # The pull request's own change at head_sha: each file it changes against where it left base, with its patch.
    # None when it cannot be read whole: too many files, or a file with no patch (binary, or too large).
    async def pull_request_diff(self, repo: str, base: str, head_sha: str) -> dict[str, str] | None: ...

    # The files whose change differs at after from what it was at before, ignoring where in each file the change
    # sits: when the base was brought in and only shifted the lines above a change, it is the same change. Empty
    # when the pull request changes the same lines; None when either diff cannot be read whole.
    async def moved_files(self, repo: str, base: str, before: str, after: str) -> list[str] | None: ...

    # Whether the pull request changes the same lines at after as at before, as it does when the base was brought
    # in and touched none of its changes, wherever their line numbers moved. So a review of before still holds for
    # after.
    async def same_diff(self, repo: str, base: str, before: str, after: str) -> bool: ...

    # Each file changed between two commits of a branch, with the line ranges at head_sha that changed. None when
    # the change cannot be read whole (too many files, or a file with no patch), so nothing is taken as unchanged
    # that may have changed.
    async def changed_lines(self, repo: str, since: str, head_sha: str) -> dict[str, list[tuple[int, int]]] | None: ...

    # The pull request's description as the code host holds it now. A local repo's pull request is its record
    # file. Read only.
    async def description(self, repo: str, pr_url: str, pr_record: Path) -> str: ...

    # Adds a section to the pull request's description, once: a retry finds its heading there and adds nothing.
    # Returns the description as it then stands, so a caller can read back the section it holds, which is an
    # earlier attempt's when one added it. A local repo's pull request is its record file.
    async def add_to_description(self, repo: str, pr_url: str, heading: str, text: str, pr_record: Path) -> str: ...
