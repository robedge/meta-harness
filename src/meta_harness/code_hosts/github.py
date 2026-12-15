"""GitHub as Muxxy's code host (code_hosts/base.py), and the local bare repos a test or a dry run uses.

`GitHub` holds every call that needs GitHub's access. Made for one piece of work, it uses the access that work acts
as (`Work.acts_as`): the goal's operator's own connection, or the GitHub App's installation. Made with no work, it
reads the work in effect at each call, for a loop that serves many goals. The helpers above the class read text or
run git in a workspace, and call no host.

Code-host access stays outside the per-run sandbox. The run activity clones
the repo into the run's workspace on this machine before the per-run sandbox
starts, and the publish activity commits, pushes and opens the pull request
from this machine after pi finishes.

A repo is `owner/name` on GitHub, reached through the owner's GitHub App
(meta_harness.github_app), or the path of a local bare git repo. The clone
uses an installation token limited to that repo with `contents: read`; a push
uses one with `contents: write`. Each token reaches git through the
environment of that one git command, so neither the git directory's config
nor the command line ever holds it, and the per-run sandbox, which mounts the
workspace, never sees one.

The git directory lives outside the workspace and the sandbox mounts it
read-only (sandbox.git_dir_for). Every host git command names that
directory and the work tree outright. So nothing pi writes in the workspace,
a hook, a `.git` file pointing elsewhere, a `core.fsmonitor` or
`core.hooksPath` setting, runs on the host when the publish activity commits
and pushes. A push to a local repo does run that repo's own hooks on the
host, so a local path is taken only when the deployment vouches for it
(meta_harness.local_repos). A local repo makes the whole path testable with no
code host: the branch is pushed to it, and the pull request is written to
runs/<REF>/pull-request.md instead of opened. `make e2e` uses one.

A ticket is `owner/name#number`, a GitHub issue. Its title and body become the
task, a `## Acceptance checks` list in the body becomes the checks, and the
pull request says `Closes owner/name#number`.
"""

import logging
import asyncio
import hashlib
import json
import os
import posixpath
import re

import httpx
import shutil
import tempfile
import time
from collections.abc import Awaitable, Callable, Collection, Iterable
from datetime import datetime
from functools import cache
from pathlib import Path
from typing import Any
from urllib.parse import quote

from meta_harness import acting, errors, github_app, local_repos, outbound, remote
from meta_harness import work as _work
from meta_harness.github_app import GitHubAppError, GitHubApps, git_auth_env
from meta_harness.said import capped
from meta_harness.run_service.provenance import Provenance, commit_message, stamp
from meta_harness.code_hosts.base import (
    CodeHostError,
    CodeHostSettingError,
    GrantMissing,
    RepoNotInstalled,
    AlertsOff,
    AlertsPartlyRead,
    Ticket,
    Published,
    WorkflowChange,
    ApprovalNeeded,
    CheckRun,
    ChecksState,
    PullRequest,
    Release,
    WorkflowRun,
    app_place,
    PASSED,
    FAILED,
    STOPPED,
    TIME_LIMIT,
    REPLACED,
    CANCELED,
    LOST_RUNNER,
    STALE,
    NOT_STARTED,
    NEEDS_ACTION,
    ERRORED,
)
from meta_harness import environment
from meta_harness import issue_text
from meta_harness.supervisor import failures
from meta_harness.tasks import workflow_changes

log = logging.getLogger("meta_harness.run_service")

PR_LABEL = "ai:meta-harness"
COMMIT_NAME = "meta-harness"
COMMIT_EMAIL = "meta-harness@users.noreply.github.com"
TICKET_PATTERN = re.compile(r"^([A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+)#(\d+)$")
GITHUB_REPO_PATTERN = re.compile(r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$")


def checkout_name(repo: str) -> str | None:
    """Where a repo's checkout sits in a folder of them, such as the /repos a run reads: owner/name, or
    local/<name> for a bare repo on this machine. None for a name that is neither, or that would lead out of the
    folder: GitHub names no owner or repo `.` or `..`."""
    if is_local(repo):
        name = Path(repo).stem
        return None if name in ("", ".", "..") else f"local/{name}"
    if not GITHUB_REPO_PATTERN.match(repo) or any(part in (".", "..") for part in repo.split("/")):
        return None
    return repo


READ_CODE = {"contents": "read"}
WRITE_CODE = {"contents": "write"}
READ_ISSUES = {"issues": "read"}
OPEN_PULL_REQUEST = {"pull_requests": "write", "issues": "write"}
READ_CHECKS = {"checks": "read", "statuses": "read"}
REVIEW = {"pull_requests": "write"}
READ_PULL_REQUEST = {"pull_requests": "read"}
READ_ACTIONS = {"actions": "read"}
# A repo's code scanning alerts, and its dependency (Dependabot) alerts.
READ_CODE_ALERTS = {"security_events": "read"}
READ_DEPENDENCY_ALERTS = {"vulnerability_alerts": "read"}
# How GitHub says an installation lacks a permission, as a 422 to a token or an alerts read.
NOT_GRANTED = re.compile(r"permissions requested are not granted|not accessible by integration", re.I)
# How GitHub says a repo is not among those the App's installation may reach, as a 422 to a token.
NOT_INSTALLED = re.compile(r"not accessible to the parent installation", re.I)
# How GitHub says a kind of security alert is turned off for a repo, as a 403 to an alerts read.
ALERTS_OFF = re.compile(r"disabled|advanced security|not enabled", re.I)
# How GitHub says a 403 is its rate limit: an outage that passes, never a grant to give.
RATE_LIMITED = re.compile(r"rate limit|x-ratelimit-remaining\W+0\b", re.I)
# How a refused POST reads (github_app._call). In an alerts read the only POST is the token request, so a refusal
# there is never alerts turned off: it is a missing grant when GitHub says so, else an outage or a bug.
REFUSED_POST = re.compile(r"^GitHub POST ")
# Each kind of security alert, the permission that reads it, and the grant that fixes a refusal, in the App's words.
ALERT_KINDS = (
    ("code_scanning", READ_CODE_ALERTS, "code-scanning/alerts", "Code scanning alerts: Read-only"),
    ("dependency", READ_DEPENDENCY_ALERTS, "dependabot/alerts", "Dependabot alerts: Read-only"),
)
# A code scanning rule named by its advisory, as an image scan names each CVE it finds.
ADVISORY_ID = re.compile(r"^(CVE-\d{4}-\d+|GHSA(-[0-9a-z]{4}){3})$", re.I)
# Re-running a pull request's failed GitHub Actions jobs, once, before a fix run is sent for them.
WRITE_ACTIONS = {"actions": "write"}
# A check run's GitHub Actions workflow run, from its details link.
ACTIONS_RUN = re.compile(r"/actions/runs/(\d+)")
# How many of the pull requests merged last are read for the newest run of a check the default branch skipped.
MERGED_READ = 8
PR_URL_PATTERN = re.compile(r"^https://github\.com/([A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+)/pull/(\d+)$")
# A check run's summary, in a fix prompt, is cut to this many characters.
CHECK_SUMMARY_CHARS = 2000


def app_failed(err: GitHubAppError, permissions: dict[str, str]) -> CodeHostError:
    """The error for a call the GitHub App made and GitHub refused or failed: GrantMissing when GitHub says the App
    lacks the permission, RepoNotInstalled when its installation lacks the repo, both settings a sysadmin changes;
    else a CodeHostError, an outage or a bug. Each keeps GitHub's status."""
    said = str(err)
    if isinstance(err, errors.SettingError):
        return CodeHostSettingError(said, status=err.status, fix_at=err.fix_at)
    refused = (err.status in (403, 422) or REFUSED_POST.match(said)) and not RATE_LIMITED.search(said)
    if refused and NOT_GRANTED.search(said):
        return GrantMissing(said, permissions, err.status)
    if refused and NOT_INSTALLED.search(said):
        return RepoNotInstalled(said, err.status)
    return CodeHostError(said, retryable=err.retryable, status=err.status)


# Why a push of a workflow file was refused when the access Muxxy has says it may make one.
NO_WORKFLOWS_HERE = "GitHub refused it. Press Reconnect GitHub in Settings, or check the GitHub App's permissions"


async def workflow_change(git_dir: Path, workspace: Path, base: str, commit: str) -> "WorkflowChange | None":
    """The branch's whole change to the repo's workflow files, from where it left the base; None for none.

    git is asked for the directory, so a file name it would print quoted is still found. The digest is made of
    the files' modes and contents as git stores them. The text shown is never left out as binary: a
    `.gitattributes` in the run's own workspace could ask for that, and hide the change it is approved by.

    What the changed files run is part of the change, since it runs with their permissions (`_called_files`).
    The digest holds each such file, changed or not. The text shows its change, or the whole file when the branch
    did not change it, so the approver reads what a new step runs.
    """
    span = f"{base}...{commit}"
    where = [f":(top,literal){d}" for d in WORKFLOW_PATHS]
    raw = await run_git(git_dir, workspace, "diff", "--raw", "--no-abbrev", "--no-renames", span, "--", *where)
    if not raw:
        return None
    shown = ("--text", "--no-ext-diff", "--no-textconv", "--no-renames", "--no-color")
    files = [line.split("\t", 1)[1] for line in raw.splitlines()]
    diff = await run_git(git_dir, workspace, "diff", *shown, span, "--", *where)
    digest = hashlib.sha256(raw.encode())
    # The same paths, unquoted, each after its status: what is read for the files they run.
    status = (
        await run_git(git_dir, workspace, "diff", "--name-status", "-z", "--no-renames", span, "--", *where)
    ).split("\0")
    touched = dict(zip(status[1::2], status[0::2]))
    present = [path for path, how in touched.items() if path and how != "D"]
    called = await _called_files(git_dir, workspace, commit, present, set(touched))
    if called:
        paths = [f":(top,literal){c}" for c in called]
        tree = await run_git(git_dir, workspace, "ls-tree", "-r", "-z", commit, "--", *paths)
        digest.update(b"\0called\0" + tree.encode())
        changed = await run_git(git_dir, workspace, "diff", *shown, span, "--", *paths)
        listed = "\n".join(_named(c) for c in called)
        diff += f"\n\nFiles the changed workflows and actions run:\n{listed}\n\n{changed}"
        names = await run_git(git_dir, workspace, "diff", "--name-only", "-z", "--no-renames", span, "--", *paths)
        edited = set(names.split("\0"))
        diff += await _in_full(git_dir, workspace, commit, [c for c in called if c not in edited], diff)
    return WorkflowChange(digest=digest.hexdigest(), files=files, diff=diff, called=called)


def _named(path: str) -> str:
    """A path as a line of the change shows it: quoted when it holds a character that could break the line, so a
    file's name cannot pass for another line of the text."""
    return path if path.isprintable() else json.dumps(path)


# Heads the files the change runs and the branch did not change, too long to show whole.
NOT_SHOWN = "=== unchanged, and too long to show here ==="


async def _in_full(git_dir: Path, workspace: Path, commit: str, unchanged: list[str], shown: str) -> str:
    """The text that shows whole each file the change runs and the branch did not change, as the commit has it,
    in the room an approval has left after `shown` (workflow_changes.MAX_DIFF_CHARS). A file that does not fit is
    named with its size: a change that only reads a large file, such as a lock file, is still shown, and the
    digest holds that file all the same."""
    if not unchanged:
        return ""
    paths = [f":(top,literal){u}" for u in unchanged]
    listing = await run_git(git_dir, workspace, "ls-tree", "-r", "-z", "-l", commit, "--", *paths)
    sizes: dict[str, str] = {}
    for entry in listing.split("\0"):
        if "\t" in entry:
            meta, path = entry.split("\t", 1)
            sizes[path] = meta.split()[-1]
    # Room is kept for the line that names each file, should none fit.
    kept = len(NOT_SHOWN) + sum(len(workflow_changes.plainly(_named(u))) + 32 for u in unchanged)
    room = workflow_changes.MAX_DIFF_CHARS - len(workflow_changes.plainly(shown)) - kept
    parts: list[str] = []
    left: list[str] = []
    for path in unchanged:
        size = sizes.get(path, "")
        if size.isdigit() and int(size) <= room:
            content, _ = await read_git(git_dir, workspace, "cat-file", "blob", f"{commit}:{path}", limit=room)
            part = f"\n\n=== {_named(path)}: unchanged, in full ===\n{content.decode(errors='replace')}"
            if len(workflow_changes.plainly(part)) <= room:
                parts.append(part)
                room -= len(workflow_changes.plainly(part))
                continue
        left.append(f"{_named(path)} ({int(size):,} bytes)" if size.isdigit() else _named(path))
    if left:
        parts.append(f"\n\n{NOT_SHOWN}\n" + "\n".join(left))
    return "".join(parts)


# What a `uses: ./...` step loads: a path in the repo, with `./` alone meaning the repo's root.
LOCAL_USES = re.compile(r"""\buses:\s*['"]?(\./[^\s'"#]*)""")
# What splits a workflow's text into words, any of which may name a file in the repo.
WORDS = re.compile(r"""[\s'"=;&|()<>`$,{}\[\]]+""")
# The most files one local action adds to a change. A bigger action refuses the push.
MAX_ACTION_FILES = 200


async def _called_files(
    git_dir: Path, workspace: Path, commit: str, changed: list[str], already: set[str]
) -> list[str]:
    """The repo files that the changed workflow and action files still in the commit run, as the commit has them:
    local scripts they name, the files of each local action loaded with `uses: ./`, and the files of each changed
    action, which runs what is in its own folder. Any word that names a file in the repo counts (`_named_files`),
    so a script named in a quoted or chained command is found too. already is every file the change touches,
    which the result leaves out."""
    if not changed:
        return []
    listing = await run_git(git_dir, workspace, "ls-tree", "-r", "-z", "--name-only", commit)
    tree = {name for name in listing.split("\0") if name}
    folders = {name[:i] for name in tree for i, c in enumerate(name) if c == "/"}
    found: set[str] = set()
    for path in changed:
        if action := _action_of(path, tree):
            found.update(_action_files(tree, action, f"./{action}"))
        text = await run_git(git_dir, workspace, "show", f"{commit}:{path}")
        found.update(_named_files(text, tree, folders))
        for used in LOCAL_USES.findall(text):
            folder = posixpath.normpath(used).strip("/")
            found.update(_action_files(tree, "" if folder == "." else folder, used))
    return sorted(found - already)


def _paths_in(word: str) -> list[str]:
    """The repo paths one word may name: the word with `.` and `..` worked out, and what follows each `/` in it.
    A step often writes a path after the root of a checkout, such as `${{ github.workspace }}/tools/x.sh`,
    `$GITHUB_WORKSPACE/tools/x.sh` or `/opt/app/tools/x.sh`, and no path in the repo starts with that root."""
    parts = [part for part in posixpath.normpath(word).split("/") if part not in ("", ".")]
    return ["/".join(parts[i:]) for i in range(len(parts))]


def _named_files(text: str, tree: set[str], folders: set[str]) -> set[str]:
    """The files of the repo a workflow or action names: each word that is a file's path (`_paths_in`), and each
    that is a file's path inside a folder the same text names, as a step's `working-directory` or a `cd` does."""
    paths = [path for word in WORDS.split(text) for path in _paths_in(word)]
    found = {path for path in paths if path in tree}
    named = {path for path in paths if path in folders}
    if named:
        # A file's path as written inside each named folder that holds it.
        inside: dict[str, set[str]] = {}
        for name in tree:
            folder = name
            while "/" in folder:
                folder = folder.rsplit("/", 1)[0]
                if folder in named:
                    inside.setdefault(name[len(folder) + 1 :], set()).add(name)
        found.update(name for path in paths for name in inside.get(path, ()))
    return found


def _action_of(path: str, tree: set[str]) -> str:
    """The folder of the local action under ACTIONS_DIR that holds path: the nearest one above it with an
    action.yml or action.yaml. "" for a path in none."""
    folder = posixpath.dirname(path)
    while folder.startswith(ACTIONS_DIR + "/"):
        if {f"{folder}/action.yml", f"{folder}/action.yaml"} & tree:
            return folder
        folder = posixpath.dirname(folder)
    return ""


def _action_files(tree: set[str], folder: str, used: str) -> list[str]:
    """The files of the local action in folder, which it may run: all of them, or for the repo's root ("") its
    action.yml alone.

    Raises:
        CodeHostError: The action has more files than one approval can cover.
    """
    if not folder:
        return [name for name in ("action.yml", "action.yaml") if name in tree]
    inside = [name for name in tree if name.startswith(f"{folder}/")]
    if len(inside) > MAX_ACTION_FILES:
        raise CodeHostError(
            f"the local action {used} has {len(inside)} files, more than the {MAX_ACTION_FILES} one approval"
            " can cover, so Muxxy did not push the change. Make the change by hand",
            retryable=False,
        )
    return inside


@cache
def apps() -> GitHubApps:
    """One GitHubApps per process, so its installation tokens are cached across activities."""
    return github_app.access()


# Where a repo's workflow files are. GitHub runs a changed one as soon as it is pushed, with the repo's secrets.
WORKFLOWS_DIR = ".github/workflows"
# Local actions a workflow loads with `uses: ./`. A change here runs as a workflow change does.
ACTIONS_DIR = ".github/actions"
# Every place whose files say what a workflow run does: a change to any of them is a workflow change. The approval of
# a run's own change (workflow_change) and the look for one on a base its branch lacks (GitHub.workflow_commits) both
# read this one list. Only the push's need of the workflows permission is WORKFLOWS_DIR's alone (workflow_files).
WORKFLOW_PATHS = (WORKFLOWS_DIR, ACTIONS_DIR)
# What GitHub answers a push that changes one: from an App without the permission, and from a person's
# connection without the scope.
WORKFLOW_PUSH_REFUSED = re.compile(r"without `workflows?` (permission|scope)")


def workflow_files(paths: Iterable[str]) -> list[str]:
    """The paths among these under WORKFLOWS_DIR, or naming it: a push that changes one needs access with the
    workflows permission, and GitHub asks for it for no other file, a local action's included. The push
    (`GitHub.publish`) and the planner, which holds an issue for that permission, ask this one rule, so neither
    asks for a permission the other would not.

    A path may be a file or a folder, as an issue's Paths name one, and may be quoted, as git prints a name with
    an unusual character. The folder's own name has none, so the quote is dropped before the test."""
    found = []
    for path in paths:
        name = path.strip().removeprefix('"').removeprefix("./").rstrip("/")
        if name == WORKFLOWS_DIR or name.startswith(f"{WORKFLOWS_DIR}/"):
            found.append(path)
    return found


# Written into a clone's git directory once the clone, its checkout and its merge are done. The sandbox mounts
# that directory read-only, so only the host writes it.
CLONE_DONE = "mh-clone-done"


def is_local(repo: str) -> bool:
    return local_repos.is_local(repo)


def refuse_unlisted_local(repo: str) -> None:
    """Raises CodeHostError for a local repo the deployment does not vouch for (meta_harness.local_repos).
    Checked again at the clone and at the push, since a push runs the destination repo's hooks on the host."""
    if is_local(repo) and not local_repos.allowed(repo):
        raise CodeHostError(local_repos.refusal(repo), retryable=False)


def reader(workspace: Path, git_dir: Path) -> Callable[..., Awaitable[str]]:
    """A function that runs one git command in a run's clone, as the host does: for reading the clone, such as the
    repository's guidance at the task's base commit."""

    async def git(*args: str) -> str:
        return await run_git(git_dir, workspace, *args)

    return git


async def branch_at(workspace: Path, git_dir: Path) -> str:
    """The branch a run's workspace is on."""
    return await run_git(git_dir, workspace, "rev-parse", "--abbrev-ref", "HEAD")


async def created_files(git_dir: Path, workspace: Path) -> list[str]:
    """The files the run created, from what is staged: added against HEAD, with a file the run only moved left
    out, and, while a merge is in progress, the files the merged branch brought too."""
    staged = await run_git(
        git_dir, workspace, "diff", "--cached", "--name-only", "--diff-filter=A", "--find-renames", "-z", "HEAD"
    )
    added = [name for name in staged.split("\0") if name]
    if added and (git_dir / "MERGE_HEAD").is_file():
        merged = await run_git(git_dir, workspace, "ls-tree", "-r", "-z", "--name-only", "MERGE_HEAD")
        brought = set(merged.split("\0"))
        added = [name for name in added if name not in brought]
    return added


async def committed_files(git_dir: Path, workspace: Path, commit_message: str) -> list[str]:
    """The files an earlier attempt of this publish created, when HEAD is the commit it made (its author and
    message are this publish's); else none. Like `created_files`: added against the first parent, a moved file
    left out, and, for a merge, the files another parent brought too."""
    made = await run_git(git_dir, workspace, "log", "-1", "--format=%an%n%B", "HEAD")
    author, _, message = made.partition("\n")
    if author != COMMIT_NAME or message.strip() != commit_message.strip():
        return []
    parents = (await run_git(git_dir, workspace, "rev-list", "--parents", "-n", "1", "HEAD")).split()[1:]
    if not parents:
        return []
    changed = await run_git(
        git_dir, workspace, "diff", "--name-only", "--diff-filter=A", "--find-renames", "-z", parents[0], "HEAD"
    )
    added = [name for name in changed.split("\0") if name]
    for other in parents[1:]:
        if not added:
            break
        merged = await run_git(git_dir, workspace, "ls-tree", "-r", "-z", "--name-only", other)
        brought = set(merged.split("\0"))
        added = [name for name in added if name not in brought]
    return added


def pr_number(pr_url: str) -> tuple[str, int]:
    """The repo and number of a GitHub pull request URL."""
    match = PR_URL_PATTERN.match(pr_url)
    if not match:
        raise CodeHostError(f"{pr_url!r} is not a GitHub pull request URL", retryable=False)
    return match.group(1), int(match.group(2))


# The app whose check suites say work is coming: a workflow run that is queued has a suite before it has a check
# run. Other apps get a suite on every push whether or not they ever report, so theirs say nothing.
ACTIONS_APP = "github-actions"


# How GitHub reports the jobs Dependabot runs to update dependencies. They are on the base branch's newest commit
# beside its checks, and say nothing about its code: one that cannot find an update fails. Counted as a check, it
# started a fix of a base that was not broken.
DEPENDABOT_JOB = "Dependabot"
DEPENDABOT_EVENT = "dynamic"
DEPENDABOT_PATH = "dynamic/dependabot/"
# What was read of each workflow run, which never changes: by repo and run, whether it is a Dependabot update.
_read_runs: dict[tuple[str, int], bool] = {}
READ_RUNS_MOST = 1000


def _is_dependabots(run: dict[str, Any]) -> bool:
    return run.get("event") == DEPENDABOT_EVENT and str(run.get("path") or "").startswith(DEPENDABOT_PATH)


def _actions_run(url: str) -> int | None:
    found = ACTIONS_RUN.search(url)
    return int(found[1]) if found else None


# GitHub's conclusions for a check run that finished and did not fail.
_PASSED_BY = ("success", "neutral", "skipped")
# GitHub's conclusions for a check run that did not finish, and why each stopped. A time limit or a newer run that
# stopped a job is said only in what GitHub wrote on it (_runner_notes).
_STOPPED_BY = {
    "cancelled": CANCELED,
    "timed_out": TIME_LIMIT,
    "stale": STALE,
    "startup_failure": NOT_STARTED,
    "action_required": NEEDS_ACTION,
}
# The conclusions whose GitHub Actions jobs are read for what GitHub wrote on them: a time limit, a newer run or a
# lost runner each ends a job with one of these.
_NOTED = ("cancelled", "timed_out", "failure")
# Where GitHub files what it writes on a job itself, apart from what a job's steps write on the repo's files.
RUNNER_NOTES_PATH = ".github"
# What GitHub writes on a job it stopped at its time limit: the limit as a Go duration (10m0s, 1h0m0s) or in words
# (360 minutes).
LIMIT_NOTE = re.compile(r"exceeded the maximum execution time of\s+(\d[\d.hms]*)(?:\s*(hour|minute|second)s?\b)?", re.I)
LIMIT_PART = re.compile(r"(\d+(?:\.\d+)?)([hms])")
LIMIT_UNIT_SECONDS = {"h": 3600, "m": 60, "s": 1, "hour": 3600, "minute": 60, "second": 1}
# What GitHub writes on a run a newer one replaced: its concurrency group keeps only the newest waiting run.
REPLACED_NOTE = re.compile(r"higher priority waiting request", re.I)
# What GitHub writes on a job whose runner stopped answering, or was shut down, before the job could end.
LOST_RUNNER_NOTE = re.compile(r"lost communication with the server|received a shutdown signal", re.I)
# What Muxxy read of each completed check run: by repo and check run, what GitHub wrote on it, and until when that
# read stands (a time of _clock), or None for good. A read that found a note of GitHub's stands for good: GitHub does
# not take one back from a completed job. A read that found none stands for NO_NOTES_SECONDS, since GitHub may write
# its note a little after the job completes.
_read_notes: dict[tuple[str, int], tuple[list[str], float | None]] = {}
READ_NOTES_MOST = 1000
# How long a read that found no note of GitHub's on a job stands before the job is read again. The waits for checks
# read a commit's checks every 30 seconds (run_service/activities.py CHECKS_POLL_SECONDS, also the pause of the wait
# for a merge commit's checks). Under that, each read of a wait reads such a job again and sees a note written since.
# The reads one pass makes within seconds share the one call: check_runs and check_details, and the base's failures
# read for each pull request on the same base.
NO_NOTES_SECONDS = 20.0
# The most pages of a job's annotations read, each of PAGE_SIZE. GitHub Actions lets a job's steps write 50 and
# writes up to 50 of its own on a run (actions/toolkit docs/problem-matchers.md, Limitations), so one page holds
# them. A step that writes on its own job through the Checks API can add more. Ten pages, 1,000 notes, read such a
# job too, and one read of a job costs ten calls at most.
NOTES_PAGES_MOST = 10
# The most items GitHub gives on one page of a list (_pages).
PAGE_SIZE = 100
# The clock that times each read of notes: one that only moves forward.
_clock = time.monotonic
# The workflow runs read for a commit, by repo and commit, kept until a check run of a run not among them shows. What a
# run is a run of never changes, so a commit whose checks are read every few seconds is asked for its runs only then.
_kept_runs: dict[tuple[str, str], list[WorkflowRun]] = {}
KEPT_RUNS_MOST = 1000


def _limit_seconds(note: str) -> int | None:
    """The time limit a note of GitHub's names, in seconds; None when it names none Muxxy can read."""
    found = LIMIT_NOTE.search(note)
    if not found:
        return None
    amount, unit = found[1].rstrip("."), found[2]
    if unit:
        try:
            return int(float(amount) * LIMIT_UNIT_SECONDS[unit.lower()])
        except ValueError:
            return None
    parts = LIMIT_PART.findall(amount)
    if not parts or "".join(number + part for number, part in parts) != amount:
        return None
    return int(sum(float(number) * LIMIT_UNIT_SECONDS[part] for number, part in parts))


def _facts(
    ended: str | None,
    stop: str = "",
    reason: str = "",
    limit_seconds: int | None = None,
    skipped: bool = False,
    neutral: bool = False,
) -> dict[str, Any]:
    """How a check ended, as the fields CheckRun and check_details both carry."""
    return {
        "ended": ended,
        "stop": stop,
        "reason": reason,
        "limit_seconds": limit_seconds,
        "skipped": skipped,
        "neutral": neutral,
    }


def _ending(conclusion: str | None, notes: Collection[str] = ()) -> dict[str, Any]:
    """How a completed check run ended, in Muxxy's terms: GitHub's conclusion, read with what GitHub wrote on the job
    (_runner_notes). A canceled job that reached its time limit, or that a newer run replaced, says so only there,
    and so does a failed one whose runner was lost: it did not finish, and no step of its own failed. A conclusion
    GitHub adds later is a stop with no reason Muxxy knows."""
    notes = list(notes)
    if conclusion in _PASSED_BY:
        return _facts(PASSED, skipped=conclusion == "skipped", neutral=conclusion == "neutral")
    if conclusion == "failure":
        lost = next((note for note in notes if LOST_RUNNER_NOTE.search(note)), "")
        return _facts(STOPPED, LOST_RUNNER, lost) if lost else _facts(FAILED)
    limit = next((note for note in notes if LIMIT_NOTE.search(note)), "")
    if conclusion in ("cancelled", "timed_out") and limit:
        return _facts(STOPPED, TIME_LIMIT, limit, _limit_seconds(limit))
    replaced = next((note for note in notes if REPLACED_NOTE.search(note)), "")
    if conclusion == "cancelled" and replaced:
        return _facts(STOPPED, REPLACED, replaced)
    if conclusion in ("cancelled", "timed_out"):
        return _facts(STOPPED, _STOPPED_BY[conclusion], notes[0] if notes else "")
    return _facts(STOPPED, _STOPPED_BY.get(conclusion or "", ""))


def _passed(check: dict[str, Any]) -> bool:
    """Whether a check as check_details gives it ran and passed: completed, ended passed, and neither skipped nor
    neutral. Only such a run says how long the check takes (usual_seconds)."""
    return (
        check.get("status") == "completed"
        and check.get("ended") == PASSED
        and not check.get("skipped")
        and not check.get("neutral")
    )


def _status_ending(state: str, description: str = "") -> dict[str, Any]:
    """How a commit status ended. `failure` fails: the system that posts it failed the change. `error` stops
    (ERRORED): that system reported an error of its own, so the change did not fail it, and no GitHub Actions run
    stands behind it to start again, so failures.of_check sends it to a person in place of a fix run. Its
    description is that system's words for the error. A state GitHub adds later is a stop with no reason Muxxy
    knows, as _ending reads a conclusion it does not know."""
    if state == "pending":
        return _facts(None)
    if state == "success":
        return _facts(PASSED)
    if state == "failure":
        return _facts(FAILED)
    if state == "error":
        return _facts(STOPPED, ERRORED, description)
    return _facts(STOPPED)


def merge_check_as_judged(check: dict[str, Any], merge_sha: str, later: dict[str, Any] | None) -> dict[str, Any]:
    """A merge commit's check that did not pass, as check_details gives it, the way the task's merge wait judges it
    (run_service.activities._merge_runs): the same check on a newer commit of the base, when there is one; one the
    newer commit holds (supervisor/failures.py newer_holds, which the wait asks too) whose newer run has not appeared
    yet, as queued. Either carries `replaced`: the merge commit and how the run it stands in for ended (the fields of
    _facts that say so), which the console reads. `conclusion`, GitHub's own word, stays for a console page loaded
    before it read those; no reader outside code_hosts/ reads it (tests/test_check_endings.py). Any other is left as
    it is."""
    replaced = {
        "sha": merge_sha,
        "conclusion": check.get("conclusion"),
        **{key: check.get(key) for key in ("ended", "stop", "reason", "limit_seconds")},
    }
    if later is not None:
        return {**later, "replaced": replaced}
    if failures.newer_holds(check.get("ended"), check.get("stop") or ""):
        return {**check, "status": "queued", "conclusion": None, **_facts(None), "replaced": replaced}
    return check


# How much of a failed job's log a fix run is given, and how many of a commit's failed checks get theirs.
JOB_LOG_CHARS = 4000
JOB_LOGS_MOST = 5
# Each line of a job's log starts with when it was written, which a fix has no use for.
LOG_STAMP = re.compile(r"^\ufeff?\d{4}-\d{2}-\d{2}T[\d:.]+Z ", re.MULTILINE)
LOG_ERROR = "##[error]"


def log_tail(text: str, most: int = JOB_LOG_CHARS) -> str:
    """The part of a job's log that says why it failed: the text up to the end of its last error line, cut to
    `most` characters, without each line's timestamp. A log with no error line gives its end."""
    plain = LOG_STAMP.sub("", text or "").strip()
    at = plain.rfind(LOG_ERROR)
    if at >= 0:
        end = plain.find("\n", at)
        plain = plain[: end if end >= 0 else len(plain)]
    return plain if len(plain) <= most else "[earlier output cut]\n" + plain[-most:]


def _seconds(started: str | None, completed: str | None) -> int | None:
    """How long a check ran, from the code host's two times; None while it has not finished."""
    if not started or not completed:
        return None
    try:
        took = datetime.fromisoformat(completed.replace("Z", "+00:00")) - datetime.fromisoformat(
            started.replace("Z", "+00:00")
        )
    except ValueError:
        return None
    return max(0, int(took.total_seconds()))


def checks_state(runs: list[CheckRun], required: Collection[str] = ()) -> ChecksState:
    """How a commit's checks stand: pending until every one completes, then failed, stopped, missing or passed.

    Which checks that did not pass count is failures.unpassed's, the one answer every reader of a commit's checks
    takes. A check that ended FAILED is failed, and any other that did not pass stopped before it finished, which
    is no failure of the change. A stop the code host says a newer run replaced is not counted when the same check
    has a newer run among these runs: that run says how the check stands. With none, it counts as stopped, since
    the check has not run to its end on this commit.

    required names the checks the base branch requires (required_checks). A required check with no run is not
    a pass: during a GitHub Actions outage a commit can carry only a third-party app's run, which passes, while
    none of the checks GitHub waits for ever started. A failure says more than a stop, and a stop more than a
    missing check, so they come in that order. Each list names its own checks whatever the state."""
    missing = sorted(set(required) - {r.name for r in runs})
    if not runs:
        return ChecksState("missing" if missing else "none", [], missing)
    if any(r.status != "completed" for r in runs):
        return ChecksState("pending", [], missing)
    unpassed = failures.unpassed(runs)
    failed = list(dict.fromkeys(r.name for r in unpassed if r.ended == FAILED))
    stopped = list(dict.fromkeys(r.name for r in unpassed if r.ended != FAILED))
    if failed:
        return ChecksState("failed", failed, missing, stopped, unpassed)
    if stopped:
        return ChecksState("stopped", [], missing, stopped, unpassed)
    return ChecksState("missing" if missing else "passed", [], missing)


# How often a pull request closed to restart its checks is asked to reopen, and the first wait between tries.
REOPEN_TRIES = 4
REOPEN_WAIT_SECONDS = 2.0


# The first line of the one comment a repo's checks keep on a pull request to say which of its changed lines no
# test runs (this repo's is written by .github/workflows/control-plane.yml).
COVERAGE_MARK = "<!-- changed-lines-coverage -->"
COVERAGE_CHARS = 3000
# The account the repo's CI posts as: the only author whose coverage comment is read. The repo is public, so
# anyone can comment with the mark.
COVERAGE_AUTHOR = "github-actions[bot]"


async def checkout(git_dir: Path, workspace: Path, commit: str) -> None:
    """Puts the clone's work tree at that commit, on no branch."""
    await run_git(git_dir, workspace, "checkout", "--quiet", "--detach", commit)


def _check_summary(output: dict) -> str:
    text = "\n\n".join(part for part in (output.get("title"), output.get("summary"), output.get("text")) if part)
    return text[:CHECK_SUMMARY_CHARS]


MERGE = {"contents": "write", "pull_requests": "write"}


def _when(release: dict[str, Any]) -> datetime | None:
    """When a release was published, None when the code host gives no readable time."""
    try:
        return datetime.fromisoformat(str(release.get("published_at") or "").replace("Z", "+00:00"))
    except ValueError:
        return None


def _merged(pull: dict | None, head_sha: str) -> tuple[str, str, str, str] | None:
    """The answer for a pull request that has already merged, or None when it has not."""
    if not pull or not pull.get("merged"):
        return None
    return "merged", str(pull.get("merge_commit_sha") or ""), head_sha, ""


# GitHub's compare lists at most this many files; a diff that may be cut is never called the same.
COMPARE_FILES = 300


# How a head_changed detail starts when the base was merged into the branch, and not a commit pushed to it.
BROUGHT = "merged the latest"
# How close_pull_request's answer starts when the pull request had merged, so nothing was closed: its end is the merge.
LEFT_MERGED = "the pull request had already merged"
# A hunk's header: where its lines sit in the old and the new file.
_HUNK_HEADER = re.compile(r"^@@ -\d+(?:,\d+)? \+\d+(?:,\d+)? @@", re.MULTILINE)


def _unplaced(patch: str) -> str:
    """A file's patch without where its hunks sit: the lines it changes and their context, wherever they are."""
    return _HUNK_HEADER.sub("@@", patch)


HUNK = re.compile(r"^@@ -\d+(?:,\d+)? \+(\d+)(?:,(\d+))? @@", re.MULTILINE)


def hunk_lines(patch: str) -> list[tuple[int, int]]:
    """The new-side line ranges a unified diff's hunks cover, first and last line, inclusive. A hunk that only
    deletes covers the line it deleted next to, so a finding there still counts as on changed code."""
    ranges = []
    for match in HUNK.finditer(patch):
        start, count = int(match.group(1)), int(match.group(2) if match.group(2) is not None else 1)
        ranges.append((start, start + max(count, 1) - 1))
    return ranges


_HEAD_LINE = re.compile(r"^head: (\S+)(?: at (\S*))?$", re.MULTILINE)


def recorded_head(pr_record: Path) -> str:
    """The branch a local repo's pull request record names as its head, else \"\"."""
    found = _HEAD_LINE.search(pr_record.read_text(encoding="utf-8")) if pr_record.exists() else None
    return found.group(1) if found else ""


async def _merged_into(repo: str, base: str, commit: str | None) -> bool:
    """Whether a local bare repo's base holds commit, so the pull request at that head has merged. A commit
    the repo does not know has not merged."""
    if not commit:
        return False
    found = await _run("git", f"--git-dir={repo}", "merge-base", base, commit, check=False)
    return bool(found) and found == await _run("git", f"--git-dir={repo}", "rev-parse", commit, check=False)


async def merge_local(repo: str, base: str, head_sha: str) -> tuple[str, str, str, str]:
    """A local bare repo's merge: fast-forward its base to head_sha, or a conflict when the base has moved on."""
    tip = await _run("git", f"--git-dir={repo}", "rev-parse", base)
    if await _run("git", f"--git-dir={repo}", "merge-base", base, head_sha) != tip:
        return "conflict", "", head_sha, f"{base} has moved on since the branch left it"
    await _run("git", f"--git-dir={repo}", "update-ref", f"refs/heads/{base}", head_sha, tip)
    return "merged", head_sha, head_sha, ""


async def run_git(git_dir: Path, workspace: Path, *args: str, env: dict[str, str] | None = None) -> str:
    """One git command on the run's repository, with its git directory and work tree named outright.

    Hooks are turned off too. The git directory is outside the sandbox
    mount, so pi cannot write one there; this keeps the host from running a
    hook under any other path into the directory.

    A repository inside the workspace is refused first: git reads a nested
    repository's own configuration when it looks at one (status and diff
    start a git there), so what pi wrote into it would run on the host.
    Submodules are ignored and the file monitor is off as well, should one
    get past the check.
    """
    return await _run(*await _git_command(git_dir, workspace, args), env=env)


async def _git_command(git_dir: Path, workspace: Path, args: tuple[str, ...]) -> tuple[str, ...]:
    """The command line `run_git` and `read_git` run, after the nested repository check."""
    await asyncio.to_thread(refuse_nested_repos, workspace)
    if args and args[0] in ("status", "diff"):
        args = (args[0], "--ignore-submodules=all", *args[1:])
    return (
        "git",
        f"--git-dir={git_dir}",
        f"--work-tree={workspace}",
        "-c",
        "core.hooksPath=/dev/null",
        "-c",
        "core.fsmonitor=false",
        "-c",
        "submodule.recurse=false",
        *args,
    )


# The most of a git command's standard error that its error keeps: its reason, never a flood.
GIT_ERROR_BYTES = 4_096
# How long git has to exit once its output has ended on its own.
GIT_EXIT_SECONDS = 5


async def read_git(
    git_dir: Path, workspace: Path, *args: str, limit: int, env: dict[str, str] | None = None
) -> tuple[bytes, bool]:
    """Like `run_git`, but reads at most `limit` bytes of git's output as it arrives, so a huge diff never sits in
    memory. When there is more, the second value is True. Git is stopped at once when the read ends any way but
    with the end of its output: cut, canceled or failed. A failure says what git wrote to its standard error, as
    `run_git`'s does."""
    command = await _git_command(git_dir, workspace, args)
    process = await asyncio.create_subprocess_exec(
        *command,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
        env=environment.for_child(env) if env else None,
    )
    assert process.stdout is not None and process.stderr is not None
    stdout = process.stdout
    out, told = bytearray(), bytearray()
    killed = False

    def end() -> None:
        """Kills git unless it has exited or was killed already. A second kill could race asyncio for git's exit
        status."""
        nonlocal killed
        if not killed and process.returncode is None:
            killed = True
            process.kill()

    async def read_out() -> bool:
        """Reads git's output up to the limit. True when there was more, and git is killed."""
        while len(out) <= limit:
            chunk = await stdout.read(min(65_536, limit + 1 - len(out)))
            if not chunk:
                # Output ended on its own; give git a moment to exit before ending it.
                try:
                    await asyncio.wait_for(process.wait(), GIT_EXIT_SECONDS)
                except TimeoutError:
                    end()
                return False
            out.extend(chunk)
        end()
        del out[limit:]
        return True

    try:
        # Standard error is read beside the output, so git never blocks on a full pipe there.
        cut, _ = await asyncio.gather(read_out(), _keep_start(process.stderr, told, GIT_ERROR_BYTES))
    finally:
        end()
        await _drained(process)
    if not cut and process.returncode != 0:
        raise _failed(f"{' '.join(command[:2])} {' '.join(args[:2])}", process.returncode, bytes(told))
    return bytes(out), cut


async def _keep_start(stream: asyncio.StreamReader, kept: bytearray, most: int) -> None:
    """Reads the stream to its end, keeping its first `most` bytes."""
    while chunk := await stream.read(65_536):
        kept.extend(chunk[: max(0, most - len(kept))])


async def _drained(process: asyncio.subprocess.Process) -> None:
    """Waits for the process to exit. What it left in its pipes is read and dropped first: asyncio does not see a
    process exit while a pipe it paused still holds output."""
    for stream in (process.stdout, process.stderr):
        while stream is not None and await stream.read(65_536):
            pass
    await process.wait()


def _failed(command: str, status: int | None, stderr: bytes) -> CodeHostError:
    """The error for a git command that failed: the start of what it wrote to its standard error, or its exit
    status when it wrote nothing. `_run` and `read_git` both raise it, so each failure says why."""
    reason = capped(stderr[:GIT_ERROR_BYTES].decode(errors="replace").strip(), GIT_ERROR_BYTES)
    return CodeHostError(f"{command} failed: {reason}" if reason else f"{command} failed with status {status}")


def refuse_nested_repos(workspace: Path) -> None:
    """Raises when the workspace holds a git repository below its top: any `.git` file, directory or link
    other than the workspace's own pointer file."""
    for folder, dirs, files in os.walk(workspace, followlinks=False):
        if Path(folder) != workspace and ".git" in (*dirs, *files):
            where = Path(folder).relative_to(workspace)
            raise CodeHostError(
                f"the run left a git repository inside its workspace, at {where}. Muxxy refuses to run git in a "
                "workspace that holds one, because git would run whatever that repository's settings name. Retry "
                "the task. If the task needs a second repository, clone it outside the workspace.",
                retryable=False,
            )


def _remove_clone(workspace: Path, git_dir: Path) -> None:
    """Removes an unfinished clone's two directories, so the clone can be made again."""
    for directory in (workspace, git_dir):
        shutil.rmtree(directory, ignore_errors=True)


async def _run(*args: str, check: bool = True, env: dict[str, str] | None = None, cwd: Path | None = None) -> str:
    try:
        process = await asyncio.create_subprocess_exec(
            *args,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            env=environment.for_child(env) if env else None,
            cwd=cwd,
        )
    except FileNotFoundError as err:
        raise CodeHostError(
            f"the {args[0]} command is not installed. A sysadmin installs it on the machine that runs Muxxy",
            retryable=False,
        ) from err
    out, err = await process.communicate()
    if check and process.returncode != 0:
        raise _failed(" ".join(args[:3]), process.returncode, err)
    return out.decode(errors="replace").strip()


# A run's diff is cut here for the compare view: a page shows the start of a large one.
DIFF_CHARS = 200_000
# The per file counts are read up to this many bytes and kept for this many files.
NUMSTAT_BYTES = 1_000_000
NUMSTAT_FILES = 2_000


async def workspace_diff(ref: str, run_id: str) -> dict:
    """A run's changes in its workspace against the commit it cloned, new files included: per file counts and the
    patch. Nothing is committed or pushed, and nothing is written to the run's directories: new files are marked
    in a copy of the index, so the planner reads a run's work as a user that may not write there (VL-14400)."""
    from meta_harness.run_service import sandbox

    workspace, git_dir = sandbox.workspace_for(ref, run_id), sandbox.git_dir_for(ref, run_id)
    if not workspace.is_dir() or not git_dir.is_dir():
        return {"files": [], "patch": "", "missing": True, "patch_cut": False, "files_cut": False}
    with tempfile.TemporaryDirectory(prefix="mh-diff-") as folder:
        index = Path(folder) / "index"
        if (git_dir / "index").is_file():
            await asyncio.to_thread(shutil.copyfile, git_dir / "index", index)
        # The directories belong to the worker's user, which git refuses for any other user unless told they
        # are safe. The settings go in the environment: git honors safe.directory only from outside the repo.
        env = {
            "GIT_INDEX_FILE": str(index),
            "GIT_CONFIG_COUNT": "2",
            "GIT_CONFIG_KEY_0": "safe.directory",
            "GIT_CONFIG_VALUE_0": str(git_dir),
            "GIT_CONFIG_KEY_1": "safe.directory",
            "GIT_CONFIG_VALUE_1": str(workspace),
        }
        await run_git(git_dir, workspace, "add", "--all", "--intent-to-add", env=env)
        raw_numstat, numstat_cut = await read_git(
            git_dir, workspace, "diff", "HEAD", "--numstat", limit=NUMSTAT_BYTES, env=env
        )
        raw_patch, patch_cut = await read_git(git_dir, workspace, "diff", "HEAD", limit=DIFF_CHARS, env=env)
    lines = raw_numstat.decode(errors="replace").splitlines()
    if numstat_cut and lines:
        lines.pop()  # the last line may be half read
    files_cut = numstat_cut or len(lines) > NUMSTAT_FILES
    files = []
    for line in lines[:NUMSTAT_FILES]:
        added, removed, path = (line.split("\t", 2) + ["", "", ""])[:3]
        files.append(
            {
                "path": path,
                "additions": int(added) if added.isdigit() else 0,
                "deletions": int(removed) if removed.isdigit() else 0,
            }
        )
    patch = raw_patch.decode(errors="replace")
    return {
        "files": files,
        "patch": patch[:DIFF_CHARS],
        "missing": False,
        "patch_cut": patch_cut,
        "files_cut": files_cut,
    }


class GitHub:
    """GitHub, as the code host of one piece of work (code_hosts/base.py `CodeHost`)."""

    def __init__(self, work: _work.Work | None = None) -> None:
        self.work = work

    @property
    def acts_as(self) -> str:
        """Whose GitHub connection a call uses: the work's operator, or "" for the GitHub App."""
        return (self.work or _work.current()).acts_as

    async def why_no_workflows(self, repo: str) -> str:
        """Why a goal's access may not push a change to the repo's workflow files, and what to do about it. "" when
        it may. A goal acts as its operator, or as the GitHub App when it has none (acting.py).

        Raises:
            CodeHostError: GitHub could not be asked.
        """
        if is_local(repo):
            return ""
        if who := self.acts_as:
            if await asyncio.to_thread(acting.may_change_workflows, who):
                return ""
            return f"{who}'s GitHub connection was made without that permission. Press Reconnect GitHub in Settings"
        try:
            if await apps().may(repo, "workflows"):
                return ""
        except GitHubAppError as err:
            raise CodeHostError(str(err), retryable=err.retryable) from err
        return (
            "the GitHub App is not allowed to. Give it Workflows: read and write on GitHub, and accept it for the repo"
        )

    def check_repo(self, repo: str) -> None:
        """Raises CodeHostError unless repo is owner/name with a GitHub App, or a local bare git repo the
        deployment allows."""
        if is_local(repo):
            refuse_unlisted_local(repo)
            if not (Path(repo) / "HEAD").is_file():
                raise CodeHostError(f"{repo} is not a bare git repo", retryable=False)
            return
        if checkout_name(repo) is None:
            raise CodeHostError(f"REPO {repo!r} must be owner/name on GitHub, or the path of a bare git repo", False)
        if self.acts_as:
            # The goal acts as its operator, whose own access decides; the repo needs no App.
            return
        try:
            apps().app_for(repo)
        except GitHubAppError as err:
            raise CodeHostError(str(err), retryable=False) from err

    async def _github(self, repo: str, permissions: dict[str, str], method: str, path: str, **kwargs):
        """A REST call for the repo: as the operator the running work acts as (meta_harness.acting), else on the
        App's installation token with these permissions."""
        if who := self.acts_as:
            try:
                return await acting.call(who, method, path, **kwargs)
            except acting.ActingError as err:
                raise CodeHostError(str(err), retryable=err.retryable, status=err.status) from err
        try:
            return await apps().call(repo, permissions, method, path, **kwargs)
        except GitHubAppError as err:
            raise app_failed(err, permissions) from err

    async def _pages(
        self, repo: str, permissions: dict[str, str], path: str, most: int | None = None
    ) -> tuple[list[Any], bool]:
        """Every item of a list GitHub gives a page at a time, in GitHub's order, and whether `most` pages cut it
        short. A page shorter than PAGE_SIZE is the last. most: how many pages to read at most, so one list cannot
        cost unbounded calls; None reads to the end. The one pager of this adapter."""
        found: list[Any] = []
        page = 1
        while True:
            batch = await self._github(repo, permissions, "GET", path, params={"per_page": PAGE_SIZE, "page": page})
            batch = batch if isinstance(batch, list) else []
            found += batch
            if len(batch) < PAGE_SIZE:
                return found, False
            if most is not None and page >= most:
                return found, True
            page += 1

    async def _token(self, repo: str, permissions: dict[str, str]) -> str:
        if who := self.acts_as:
            try:
                return await asyncio.to_thread(acting.token, who)
            except acting.ActingError as err:
                raise CodeHostError(str(err), retryable=err.retryable) from err
        try:
            return await apps().token(repo, permissions)
        except GitHubAppError as err:
            raise app_failed(err, permissions) from err

    async def tree(self, repo: str) -> dict[str, Any]:
        """The default branch's files as GitHub lists them: `tree` holds each entry's path and type, and `truncated`
        says GitHub cut the list short."""
        return (
            await self._github(repo, READ_CODE, "GET", f"/repos/{repo}/git/trees/HEAD", params={"recursive": "1"}) or {}
        )

    async def file(self, repo: str, path: str) -> Any:
        """One path on the default branch as GitHub gives it: a file's type, encoding and content, or a folder's
        entries."""
        return await self._github(repo, READ_CODE, "GET", f"/repos/{repo}/contents/{quote(path)}")

    async def read_ticket(self, ref: str) -> Ticket:
        """A GitHub issue's title, body and acceptance checks. Reads only."""
        match = TICKET_PATTERN.match(ref)
        if not match:
            raise CodeHostError(f"TICKET {ref!r} must be owner/name#number", retryable=False)
        repo, number = match.groups()
        issue = await self._github(repo, READ_ISSUES, "GET", f"/repos/{repo}/issues/{number}")
        if issue["state"] != "open":
            raise CodeHostError(f"{ref} is {issue['state']}, so there is nothing to do", retryable=False)
        body = issue["body"] or ""
        return Ticket(ref=ref, repo=repo, title=issue["title"], body=body, checks=issue_text.acceptance_checks(body))

    async def clone(
        self,
        repo: str,
        workspace: Path,
        git_dir: Path,
        branch: str = "",
        merge_base: str = "",
        merge_message: str = "",
        onto: tuple[Path, str] | None = None,
    ) -> str:
        """Clones repo into workspace, unless an earlier attempt did, and checks out branch, else the default
        branch. Returns the branch checked out. merge_message, with merge_base, is the message of the merge
        commit a clean merge makes, with its provenance; empty leaves git's own.

        onto: another run's git directory, and the branch its commit that was not pushed is on. The clone gets that
        commit's work uncommitted, on the commit before it. So the next commit takes its place, and what a review
        did not pass is never pushed, not even as history. When it was a merge, the next commit is that merge. No
        agent can write that directory, so it holds only what the control plane committed.

        The repository's git directory goes to git_dir, outside the workspace
        (`git clone --separate-git-dir`). The per-run sandbox mounts the
        workspace read-write and the git directory read-only, so pi can read
        history and diffs but cannot plant a hook, a `core.fsmonitor` command or
        any other git setting the host would run when it commits and pushes.
        """
        refuse_unlisted_local(repo)
        if git_dir.is_dir():
            if (git_dir / CLONE_DONE).is_file():
                # A retry of the run's activity: the clone an earlier attempt made, with whatever pi changed in it.
                return await run_git(git_dir, workspace, "rev-parse", "--abbrev-ref", "HEAD")
            # That attempt stopped before the clone, its checkout or its merge was finished: a work tree with
            # files missing, or still on the default branch when the run is for a pull request's. Nothing in it
            # is pi's yet, so it is made again.
            await asyncio.to_thread(_remove_clone, workspace, git_dir)
        workspace.parent.mkdir(parents=True, exist_ok=True)
        git_dir.parent.mkdir(parents=True, exist_ok=True)
        clone_args = ["clone", "--quiet", "--separate-git-dir", str(git_dir)]
        if is_local(repo):
            await _run("git", *clone_args, repo, str(workspace))
        else:
            env = git_auth_env(await self._token(repo, READ_CODE))
            await _run("git", *clone_args, f"https://github.com/{repo}.git", str(workspace), env=env)
        if branch:
            # A review or fix run works on the pull request's branch; the clone has it as origin/<branch>.
            await run_git(git_dir, workspace, "checkout", "--quiet", "-B", branch, f"origin/{branch}")
        if onto:
            source, kept = onto
            await run_git(git_dir, workspace, "fetch", "--quiet", "--no-tags", str(source), f"refs/heads/{kept}")
            await run_git(git_dir, workspace, "checkout", "--quiet", "-B", kept, "FETCH_HEAD")
            parents = (await run_git(git_dir, workspace, "rev-parse", "HEAD^@")).split()
            await run_git(git_dir, workspace, "reset", "--quiet", "--soft", parents[0])
            if len(parents) > 1:
                (git_dir / "MERGE_HEAD").write_text("".join(f"{parent}\n" for parent in parents[1:]))
        if merge_base:
            # A conflict fix: merge the base in here, on the host. A clean merge commits; a conflict leaves its
            # markers and MERGE_HEAD, so the run resolves them and the publish's commit completes the merge.
            await _run(
                "git",
                f"--git-dir={git_dir}",
                f"--work-tree={workspace}",
                "-c",
                "core.hooksPath=/dev/null",
                "-c",
                f"user.name={COMMIT_NAME}",
                "-c",
                f"user.email={COMMIT_EMAIL}",
                "merge",
                "--no-edit",
                *(["--message", merge_message] if merge_message else []),
                f"origin/{merge_base}",
                check=False,
                cwd=workspace,
            )
        current = await run_git(git_dir, workspace, "rev-parse", "--abbrev-ref", "HEAD")
        (git_dir / CLONE_DONE).write_text("")
        return current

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
    ) -> Published | None:
        """Commits whatever pi changed onto a new branch, pushes it, and opens the pull request.

        A branch that changes a workflow file or a local action is pushed only when `approved` says a person
        approved exactly that change, read from the commit about to be pushed. With no `approved` there is nobody
        to ask, and it is refused. Only a change to a workflow file needs the workflows permission
        (`workflow_files`), so only such a change asks for it. A local repo runs no workflows, so nothing is asked.

        Raises:
            ApprovalNeeded: It changes workflow or action files and nobody has approved the change. Nothing was
                pushed.

        Returns None when pi changed nothing. A retried attempt finds the branch
        and the pull request the earlier attempt made, and makes neither again.
        body may be a function that writes the description from the files the
        branch changes: it is called only when a pull request is opened, so a
        description that costs something to write is not written for a push to
        a pull request already open.
        headers, when given, is called before the commit with the files the run
        created (`created_files`); it may add a provenance header to them, and
        returns the files that carry one, which the result's `stamped` lists.
        A retried attempt that finds the earlier attempt's commit, and nothing
        left to commit, hands it the files that commit created instead
        (`committed_files`), so `stamped` still lists them.
        Every git command names git_dir and the workspace outright, so the
        `.git` file pi could rewrite in the workspace decides nothing.
        """
        base = await run_git(git_dir, workspace, "rev-parse", "--abbrev-ref", "origin/HEAD")
        base = base.removeprefix("origin/")
        current = await run_git(git_dir, workspace, "rev-parse", "--abbrev-ref", "HEAD")
        if current != branch:
            await run_git(git_dir, workspace, "checkout", "--quiet", "-B", branch)
        await run_git(git_dir, workspace, "add", "--all")
        stamped: list[str] = []
        if headers is not None:
            created = await created_files(git_dir, workspace)
            if not created and not await run_git(git_dir, workspace, "status", "--porcelain"):
                created = await committed_files(git_dir, workspace, commit_message)
            if created:
                stamped = await headers(created)
            if stamped:
                await run_git(git_dir, workspace, "add", "--all")
        if await run_git(git_dir, workspace, "status", "--porcelain"):
            await run_git(
                git_dir,
                workspace,
                "-c",
                f"user.name={COMMIT_NAME}",
                "-c",
                f"user.email={COMMIT_EMAIL}",
                "commit",
                "--quiet",
                "--message",
                commit_message,
            )
        diff = await run_git(git_dir, workspace, "diff", "--name-only", f"origin/{base}...HEAD")
        files = [f for f in diff.splitlines() if f]
        if not files:
            return None
        commit = await run_git(git_dir, workspace, "rev-parse", "HEAD")
        refuse_unlisted_local(repo)
        permissions = WRITE_CODE
        change = None if is_local(repo) else await workflow_change(git_dir, workspace, f"origin/{base}", commit)
        if change is not None:
            # A change to a local action alone waits for its approval like any other, and needs no permission
            # beyond writing code: GitHub asks for the workflows permission only for a workflow file.
            workflows = bool(workflow_files(change.files))
            if approved is None:
                raise CodeHostError(
                    f"the run changed {', '.join(change.files)}, and a person must approve a change to "
                    f"{'a workflow file' if workflows else 'an action file'} before it is pushed. This run has nobody "
                    "to ask, so nothing was pushed. Make the change by hand",
                    retryable=False,
                )
            if workflows and (why := await self.why_no_workflows(repo)):
                # Said before anyone is asked: approving a change that cannot be pushed helps nobody.
                # A permission a person gives: the App's, or their own GitHub connection's.
                raise CodeHostSettingError(
                    f"the run changed {', '.join(change.files)}, and Muxxy may not change a workflow file: {why}. "
                    "Then retry the task",
                    fix_at=None if self.acts_as else "github_app",
                )
            if not await approved(change):
                raise ApprovalNeeded(change, branch, base)
            if workflows:
                permissions = {**WRITE_CODE, "workflows": "write"}
        env = None if is_local(repo) else git_auth_env(await self._token(repo, permissions))
        try:
            await run_git(
                git_dir, workspace, "push", "--quiet", "--force-with-lease", "origin", f"{branch}:{branch}", env=env
            )
        except CodeHostError as err:
            if not WORKFLOW_PUSH_REFUSED.search(str(err)):
                raise
            changed = ", ".join(change.files) if change else "a workflow file"
            raise CodeHostError(
                f"the run changed {changed}, and Muxxy may not change a workflow file: {NO_WORKFLOWS_HERE}. Then retry "
                "the task",
                retryable=False,
            ) from err
        if is_local(repo):
            existing_record = pr_record.read_text(encoding="utf-8") if pr_record.exists() else ""
            # The record is this branch's pull request only when its head names this branch. A merge-check fix
            # publishes on a new branch while the record still holds the merged pull request, so that is a new one.
            # A record whose head commit the base already holds has merged too: a later run on that branch opens
            # a new one, with its own description and provenance.
            head = _HEAD_LINE.search(existing_record)
            created = head is None or head.group(1) != branch or await _merged_into(repo, base, head.group(2))
            if created:
                if not isinstance(body, str):
                    body = await body(files)
                record = f"# {title}\n\nbase: {base}\nhead: {branch} at {commit}\n\n{body}\n"
            else:
                # A push to a pull request already open keeps its description, as GitHub does, and with it the
                # sections earlier runs added; only the head it names moves to the new commit.
                record = _HEAD_LINE.sub(lambda _: f"head: {branch} at {commit}", existing_record, count=1)
            pr_record.write_text(record, encoding="utf-8")
            return Published(branch, base, commit, files, f"file://{pr_record}", created, stamped=stamped)
        owner = repo.split("/", 1)[0]
        existing = await self._github(
            repo,
            OPEN_PULL_REQUEST,
            "GET",
            f"/repos/{repo}/pulls",
            params={"head": f"{owner}:{branch}", "state": "open"},
        )
        if existing:
            return Published(branch, base, commit, files, existing[0]["html_url"], False, stamped=stamped)
        if not isinstance(body, str):
            body = await body(files)
        outbound.require(title, "a pull request's title", outbound.GITHUB, title=True)
        outbound.require(body, "a pull request's description", outbound.GITHUB)
        pull = await self._github(
            repo,
            OPEN_PULL_REQUEST,
            "POST",
            f"/repos/{repo}/pulls",
            json={"title": title, "body": body, "head": branch, "base": base},
        )
        # Adding a label that does not exist yet creates it.
        await self._github(
            repo,
            OPEN_PULL_REQUEST,
            "POST",
            f"/repos/{repo}/issues/{pull['number']}/labels",
            json={"labels": [PR_LABEL]},
        )
        return Published(branch, base, commit, files, pull["html_url"], True, stamped=stamped)

    async def pending_suites(self, repo: str, sha: str) -> int:
        """How many GitHub Actions check suites on a commit have not completed. A workflow that is queued or
        waiting shows here before any of its jobs is a check run, so the check runs listed at one moment are not
        yet all the commit will have. A Dependabot update's is none of them (_dependabots)."""
        found = await self._github(
            repo, READ_CHECKS, "GET", f"/repos/{repo}/commits/{sha}/check-suites", params={"per_page": 100}
        )
        waiting = [
            suite
            for suite in (found or {}).get("check_suites", [])
            if (suite.get("app") or {}).get("slug") == ACTIONS_APP and suite.get("status") != "completed"
        ]
        if not waiting:
            return 0
        try:
            runs = await self._github(
                repo,
                READ_ACTIONS,
                "GET",
                f"/repos/{repo}/actions/runs",
                params={"head_sha": sha, "event": DEPENDABOT_EVENT, "per_page": 100},
            )
        except CodeHostError as err:
            log.warning(
                "%s: which waiting checks are Dependabot's could not be read, so all count: %s",
                repo,
                err,
                extra={"problem": "outside"},
            )
            return len(waiting)
        updates = {run.get("check_suite_id") for run in (runs or {}).get("workflow_runs", []) if _is_dependabots(run)}
        return sum(1 for suite in waiting if suite.get("id") is None or suite["id"] not in updates)

    async def _dependabots(self, repo: str, check: dict[str, Any]) -> bool:
        """Whether a check run is a job of a Dependabot update. Its name only says to look: what decides is the event
        and the workflow GitHub recorded for its run, so a repo's own check of that name counts. So does one whose
        run cannot be read."""
        if check.get("name") != DEPENDABOT_JOB or (check.get("app") or {}).get("slug") != ACTIONS_APP:
            return False
        run_id = _actions_run(check.get("details_url") or check.get("html_url") or "")
        if run_id is None:
            return False
        key = (repo.lower(), run_id)
        if key not in _read_runs:
            try:
                run = await self._github(repo, READ_ACTIONS, "GET", f"/repos/{repo}/actions/runs/{run_id}")
            except CodeHostError as err:
                log.warning(
                    "%s: what started the check %s could not be read, so it counts: %s",
                    repo,
                    check["name"],
                    err,
                    extra={"problem": "outside"},
                )
                return False
            if len(_read_runs) >= READ_RUNS_MOST:
                _read_runs.clear()
            _read_runs[key] = _is_dependabots(run or {})
        return _read_runs[key]

    async def _commit_check_runs(self, repo: str, ref: str) -> list[dict[str, Any]]:
        """The check runs on a commit as they stand now (_standing), without the jobs of Dependabot updates."""
        runs = await self._github(
            repo, READ_CHECKS, "GET", f"/repos/{repo}/commits/{ref}/check-runs", params={"per_page": 100}
        )
        listed = [run for run in (runs or {}).get("check_runs", []) if not await self._dependabots(repo, run)]
        return await self._standing(repo, ref, listed)

    async def _standing(self, repo: str, ref: str, runs: list[dict[str, Any]]) -> list[dict[str, Any]]:
        """A commit's check runs without those of a workflow run a newer run of the same workflow took the place of,
        one started by the same event for the same branch or tag: how the commit's checks stand now, for check_runs
        and check_details alike.

        GitHub lists every workflow run's check runs on a commit, and leaves out only the older attempts of one run.
        A pull request closed and reopened (restart_checks) starts its workflows again as new runs, and the commit
        keeps the old runs' check runs beside the new ones: on pull request #1130 every check showed twice. Newer is by
        run_number: each run of a workflow takes the next number as it is made, and a re-run of its jobs keeps it,
        where created_at, a time to the second, can tie. A run of the same workflow started by another event (a push
        beside a pull_request) stands beside it, as GitHub's merge box shows both. So does one for another branch or
        tag: a tag pushed on a commit, or a second branch at it, runs the workflow for itself, and its jobs may differ
        (a deploy that only the default branch runs). Another app's check is untouched.

        The workflow runs are read only when two GitHub Actions check runs share a name and come from different
        workflow runs, so every other read makes only the calls it made before. They are then kept (_kept_runs), and
        read again only when a check run of a run not among them shows: a repo that runs a workflow on a push and on
        a pull request has such a pair on every commit. When they cannot be read, the runs stand as listed."""
        ids: dict[str, set[int]] = {}
        for run in runs:
            workflow_run = _actions_run(run.get("details_url") or run.get("html_url") or "")
            if workflow_run is not None and (run.get("app") or {}).get("slug") == ACTIONS_APP:
                ids.setdefault(str(run.get("name")), set()).add(workflow_run)
        if all(len(found) < 2 for found in ids.values()):
            return runs
        sha = next((str(run["head_sha"]) for run in runs if run.get("head_sha")), ref)
        kept = (repo.lower(), sha)
        listed = _kept_runs.get(kept)
        if listed is None or not set().union(*ids.values()) <= {found.id for found in listed}:
            try:
                listed = await self.workflow_runs(repo, sha)
            except CodeHostError as err:
                log.warning(
                    "%s: which workflow runs on %s newer runs took the place of could not be read, so every check run "
                    "on it counts: %s. If GitHub keeps failing, check its status page",
                    repo,
                    sha[:7],
                    err,
                    extra={"problem": "outside"},
                )
                return runs
            if len(_kept_runs) >= KEPT_RUNS_MOST:
                _kept_runs.clear()
            _kept_runs[kept] = listed
        newest: dict[tuple[int, str, str], int] = {}
        for found in listed:
            key = (found.workflow, found.event, found.ref)
            newest[key] = max(newest.get(key, 0), found.number)
        older = {found.id for found in listed if found.number < newest[(found.workflow, found.event, found.ref)]}
        return [
            run
            for run in runs
            if (run.get("app") or {}).get("slug") != ACTIONS_APP
            or _actions_run(run.get("details_url") or run.get("html_url") or "") not in older
        ]

    async def workflow_runs(self, repo: str, sha: str) -> list[WorkflowRun]:
        """The GitHub Actions workflow runs on a commit, each once whatever its attempts, with the workflow, the event
        that started it, its number and the branch or tag it ran for (GitHub's head_branch). Read only."""
        listed = await self._github(
            repo, READ_ACTIONS, "GET", f"/repos/{repo}/actions/runs", params={"head_sha": sha, "per_page": 100}
        )
        return [
            WorkflowRun(
                id=int(run["id"]),
                workflow=int(run.get("workflow_id") or 0),
                event=str(run.get("event") or ""),
                number=int(run.get("run_number") or 0),
                ref=str(run.get("head_branch") or ""),
            )
            for run in (listed or {}).get("workflow_runs", [])
            if isinstance(run, dict) and run.get("id") is not None
        ]

    async def _runner_notes(self, repo: str, run: dict[str, Any]) -> list[str]:
        """What GitHub wrote on a completed GitHub Actions job that did not pass: the messages of its annotations
        filed under RUNNER_NOTES_PATH, from every page of them up to NOTES_PAGES_MOST. A job's steps may write many
        notes on the repo's files before GitHub writes its own as the job ends, so GitHub's may be on a later page.
        Nothing for any other check.

        A read that found a note of GitHub's is kept for good (_read_notes). One that found none is kept for
        NO_NOTES_SECONDS and then made again, so a note GitHub writes a little after the job completes is seen. One
        that NOTES_PAGES_MOST cut short is kept for good too: a read again would read the same pages. Nothing, after
        a warning, when they cannot be read: how it ended is then read from its conclusion alone, and the read of the
        commit's checks goes on."""
        if (
            run.get("status") != "completed"
            or run.get("conclusion") not in _NOTED
            or (run.get("app") or {}).get("slug") != ACTIONS_APP
            or run.get("id") is None
        ):
            return []
        key = (repo.lower(), int(run["id"]))
        kept = _read_notes.get(key)
        if kept is not None and (kept[1] is None or _clock() < kept[1]):
            return kept[0]
        try:
            found, cut = await self._pages(
                repo, READ_CHECKS, f"/repos/{repo}/check-runs/{run['id']}/annotations", NOTES_PAGES_MOST
            )
        except CodeHostError as err:
            log.warning(
                "%s: what GitHub wrote on the check %s could not be read, so its conclusion alone says how it "
                "ended: %s",
                repo,
                run.get("name"),
                err,
                extra={"problem": "outside"},
            )
            return []
        notes = [
            str(note.get("message") or "")
            for note in found
            if isinstance(note, dict) and note.get("path") == RUNNER_NOTES_PATH
        ]
        if kept is None and len(_read_notes) >= READ_NOTES_MOST:
            _read_notes.clear()
        _read_notes[key] = (notes, None if notes or cut else _clock() + NO_NOTES_SECONDS)
        return notes

    async def _endings(self, repo: str, runs: list[dict[str, Any]]) -> list[dict[str, Any]]:
        """How each of a commit's check runs ended (_ending), for check_runs and check_details alike.

        A newer run that replaces a GitHub Actions workflow run cancels all of its jobs, and GitHub says why on the
        first only: the others had not started, and carry no word. So a canceled job of a workflow run another of
        whose jobs was replaced was replaced too, for the same reason."""
        found = [
            _ending(run.get("conclusion"), await self._runner_notes(repo, run))
            if run.get("status") == "completed"
            else _facts(None)
            for run in runs
        ]
        workflow_runs = [_actions_run(run.get("details_url") or run.get("html_url") or "") for run in runs]
        replaced: dict[int, str] = {}
        for workflow_run, ending in zip(workflow_runs, found):
            if workflow_run is not None and ending["stop"] == REPLACED:
                replaced.setdefault(workflow_run, ending["reason"])
        for workflow_run, ending in zip(workflow_runs, found):
            if workflow_run in replaced and ending["stop"] == CANCELED:
                ending.update(stop=REPLACED, reason=replaced[workflow_run])
        return found

    async def check_runs(self, repo: str, sha: str) -> list[CheckRun]:
        """Every check on a commit: its check runs, and its commit statuses as runs of their own, each with how it
        ended (_endings). The jobs of Dependabot updates are no checks of it (_dependabots)."""
        runs = await self._commit_check_runs(repo, sha)
        found = [
            CheckRun(
                name=run["name"],
                status=run["status"],
                summary=_check_summary(run.get("output") or {}),
                actions_run=_actions_run(run.get("details_url") or run.get("html_url") or ""),
                completed_at=run.get("completed_at"),
                **ending,
            )
            for run, ending in zip(runs, await self._endings(repo, runs))
        ]
        combined = await self._github(repo, READ_CHECKS, "GET", f"/repos/{repo}/commits/{sha}/status")
        for status in combined.get("statuses", []):
            state = status["state"]
            found.append(
                CheckRun(
                    name=status["context"],
                    status="in_progress" if state == "pending" else "completed",
                    summary=status.get("description") or "",
                    completed_at=None if state == "pending" else status.get("updated_at"),
                    **_status_ending(state, status.get("description") or ""),
                )
            )
        return found

    async def failed_job_log(
        self, repo: str, run_id: int, check: str, transport: httpx.AsyncBaseTransport | None = None
    ) -> str:
        """The log of the failed job behind a check, cut to what says why it failed (log_tail). "" when the
        workflow run has no failed job of that name, or its log is gone."""
        jobs = await self._github(
            repo, READ_ACTIONS, "GET", f"/repos/{repo}/actions/runs/{run_id}/jobs", params={"per_page": 100}
        )
        job = next(
            (j for j in (jobs or {}).get("jobs", []) if j.get("name") == check and j.get("conclusion") == "failure"),
            None,
        )
        if job is None:
            return ""
        token = await self._token(repo, READ_ACTIONS)
        # The log is plain text behind a redirect to where it is stored, which takes no token.
        signed = {"Authorization": f"token {token}", "X-GitHub-Api-Version": "2022-11-28"}
        async with remote.connect("github", github_app.API, signed, transport=transport, follow_redirects=True) as http:
            try:
                log = await http.get(f"/repos/{repo}/actions/jobs/{job['id']}/logs")
            except remote.Unreachable as err:
                raise CodeHostError(f"the log of {check} could not be read: {err.__cause__}") from err
            except remote.Refused as err:
                if err.status in (404, 410):
                    return ""
                raise CodeHostError(
                    f"the log of {check} could not be read: GitHub answered {err.status}",
                    retryable=err.status >= 500,
                    status=err.status,
                ) from err
        return log_tail(log if isinstance(log, str) else str(log or ""))

    async def run_attempt(self, repo: str, run_id: int) -> int:
        """Which attempt a GitHub Actions workflow run is on: 1 until its jobs are re-run."""
        run = await self._github(repo, READ_ACTIONS, "GET", f"/repos/{repo}/actions/runs/{run_id}")
        return int(run.get("run_attempt") or 1)

    async def rerun_failed_jobs(self, repo: str, run_id: int) -> None:
        """Re-run a GitHub Actions workflow run's failed jobs, as Re-run failed jobs on GitHub does. GitHub runs the
        canceled ones too, so this also starts a stopped check again."""
        await self._github(repo, WRITE_ACTIONS, "POST", f"/repos/{repo}/actions/runs/{run_id}/rerun-failed-jobs")

    async def stopped_step(self, repo: str, run_id: int, check: str) -> str:
        """The name of the step a check's job was running when GitHub stopped it: the step of the job's newest
        attempt whose conclusion is cancelled. "" when the job did not stop, or no step says so."""
        jobs = await self._github(
            repo, READ_ACTIONS, "GET", f"/repos/{repo}/actions/runs/{run_id}/jobs", params={"per_page": 100}
        )
        job = next(
            (
                j
                for j in (jobs or {}).get("jobs", [])
                if j.get("name") == check and j.get("conclusion") in ("cancelled", "timed_out")
            ),
            None,
        )
        step = next((s for s in (job or {}).get("steps") or [] if s.get("conclusion") == "cancelled"), None)
        return str((step or {}).get("name") or "")

    async def start_workflow(self, repo: str, workflow: str, branch: str, inputs: dict[str, str]) -> None:
        """Start a GitHub Actions workflow on a branch with its inputs, as Run workflow on GitHub does. The
        workflow is its file's name, such as deploy.yml, and it must take workflow_dispatch."""
        await self._github(
            repo,
            WRITE_ACTIONS,
            "POST",
            f"/repos/{repo}/actions/workflows/{workflow}/dispatches",
            json={"ref": branch, "inputs": inputs},
        )

    async def check_details(self, repo: str, ref: str) -> list[dict[str, Any]]:
        """Every check on a commit (or a branch's newest), for an operator to watch: its name, how it stands, how it
        ended (the fields of CheckRun that say so, as check_runs reads them), when it started and ended, how long it
        ran, and where its log is. `conclusion` is GitHub's own word, kept for a console page loaded before the
        console read `ended`: no reader outside code_hosts/ reads it (tests/test_check_endings.py). Commit statuses are
        included as checks of their own, with no times. The jobs of Dependabot updates are left out, as check_runs
        does. Read only."""
        runs = await self._commit_check_runs(repo, ref)
        found = [
            {
                "name": run["name"],
                "status": run["status"],
                "conclusion": run.get("conclusion"),
                **ending,
                "started_at": run.get("started_at"),
                "completed_at": run.get("completed_at"),
                "seconds": _seconds(run.get("started_at"), run.get("completed_at")),
                "url": run.get("html_url") or run.get("details_url"),
            }
            for run, ending in zip(runs, await self._endings(repo, runs))
        ]
        combined = await self._github(repo, READ_CHECKS, "GET", f"/repos/{repo}/commits/{ref}/status")
        for status in (combined or {}).get("statuses", []):
            pending = status["state"] == "pending"
            found.append(
                {
                    "name": status["context"],
                    "status": "in_progress" if pending else "completed",
                    "conclusion": None if pending else ("success" if status["state"] == "success" else "failure"),
                    **_status_ending(status["state"], status.get("description") or ""),
                    "started_at": None,
                    "completed_at": None,
                    "seconds": None,
                    "url": status.get("target_url"),
                }
            )
        return sorted(found, key=lambda check: check["name"].lower())

    async def ran_before_merging(self, repo: str, names: Collection[str], passed: bool = False) -> list[dict[str, Any]]:
        """The newest run of each of these checks on a merged pull request, as check_details gives it. For a check
        the default branch skips because its pull request had passed it (deploy/main_checks.py). One that none of
        the last MERGED_READ ran is left out. passed: only a run that passed counts (_passed). Read only."""
        if not names:
            return []
        newest = {"state": "closed", "sort": "updated", "direction": "desc", "per_page": 30}
        closed = await self._github(repo, READ_PULL_REQUEST, "GET", f"/repos/{repo}/pulls", params=newest) or []
        merged = sorted((p for p in closed if p.get("merged_at")), key=lambda p: p["merged_at"], reverse=True)
        found: dict[str, dict[str, Any]] = {}
        for pull in merged[:MERGED_READ]:
            for check in await self.check_details(repo, pull["head"]["sha"]):
                ran = check["status"] == "completed" and not check["skipped"]
                if check["name"] in names and ran and (_passed(check) or not passed):
                    found.setdefault(check["name"], check)
            if len(found) == len(set(names)):
                break
        return list(found.values())

    async def usual_seconds(self, repo: str, found: list[dict[str, Any]] | None = None) -> dict[str, int]:
        """How long each of a repo's checks usually takes, in seconds, by name: the time of its newest run that
        passed. That is its run on the default branch's newest commit when it passed there. A check that commit
        skipped, or whose run there failed or stopped, is said by its last passing run before a merge
        (ran_before_merging). A run that failed fast or stopped at its time limit says nothing of how long the check
        takes. A check still running there, or with no passing run in what was read, has no usual time. Repo health
        and the wait for a pull request's checks both read this one function, so both show the same number. found:
        that commit's check_details, when the caller read them already. Read only."""
        found = await self.check_details(repo, "HEAD") if found is None else found
        ran = [check for check in found if _passed(check)]
        ended = {check["name"] for check in found if check.get("status") == "completed"}
        rest = ended - {check["name"] for check in ran}
        ran += await self.ran_before_merging(repo, rest, passed=True)
        return {check["name"]: check["seconds"] for check in ran if check["seconds"] is not None}

    async def check_names(self, repo: str, found: list[dict[str, Any]] | None = None) -> list[str]:
        """The names of a repo's own checks: every check on the default branch's newest commit, running, ended or
        skipped, once each, in order of name. A check the default branch skipped because its pull request passed it
        is still one of them (deploy/main_checks.py). Repo health shows these names, and a run's and a plan's
        prompts name them (run_service/own_checks.py), so both read this one function. A local repo has
        none. found: that commit's check_details, when the caller read them already. Read only."""
        if is_local(repo):
            return []
        found = await self.check_details(repo, "HEAD") if found is None else found
        return sorted({check["name"] for check in found}, key=str.lower)

    async def required_checks(self, repo: str, branch: str) -> list[str]:
        """The checks a branch requires before a pull request into it merges: its branch protection's required
        status checks, and those of the repo's rulesets that apply to it. Reading either needs only the repo's
        contents or metadata. A branch with neither, or whose rules cannot be read, requires none here, so its
        checks are judged by the runs alone, as they were before this was read."""
        if is_local(repo) or not branch:
            return []
        names: set[str] = set()
        try:
            found = await self._github(repo, READ_CODE, "GET", f"/repos/{repo}/branches/{branch}") or {}
            required = ((found.get("protection") or {}).get("required_status_checks")) or {}
            names |= {str(c) for c in required.get("contexts") or [] if c}
            names |= {str(c.get("context")) for c in required.get("checks") or [] if c.get("context")}
        except CodeHostError as err:
            log.warning(
                "%s: the checks %s requires could not be read from its protection: %s",
                repo,
                branch,
                err,
                extra={"problem": "outside"},
            )
        try:
            rules = await self._github(repo, READ_CODE, "GET", f"/repos/{repo}/rules/branches/{branch}") or []
            for rule in rules if isinstance(rules, list) else []:
                if rule.get("type") != "required_status_checks":
                    continue
                for check in (rule.get("parameters") or {}).get("required_status_checks") or []:
                    if check.get("context"):
                        names.add(str(check["context"]))
        except CodeHostError as err:
            log.warning(
                "%s: the checks %s requires could not be read from its rulesets: %s",
                repo,
                branch,
                err,
                extra={"problem": "outside"},
            )
        return sorted(names)

    async def head_checks(self, repo: str, sha: str, base: str) -> ChecksState:
        """How a pull request's head commit's checks stand against what its base branch requires."""
        return checks_state(await self.check_runs(repo, sha), await self.required_checks(repo, base))

    async def restart_checks(self, repo: str, number: int) -> None:
        """Closes and reopens an open pull request, which is GitHub's way to start its workflows again from
        nothing: a reopened pull request runs every workflow that runs on one (REOPEN_EVENTS), where a re-run needs a
        run to exist first and runs the workflow files its run started with. For a pull request whose required checks
        never started, as in a GitHub Actions outage, and one whose base changed a workflow file its runs started
        before (run_service/checks_again.py). Leaves a pull request that is not open alone. The commit keeps the old
        runs' check runs beside the new ones, and the reads of its checks leave them out once the new ones exist
        (_standing). A workflow whose pull_request trigger names its types without reopened starts no new run, so its
        old result stands."""
        pull = await self._github(repo, READ_PULL_REQUEST, "GET", f"/repos/{repo}/pulls/{number}") or {}
        if pull.get("state") != "open" or pull.get("merged"):
            return
        path = f"/repos/{repo}/pulls/{number}"
        await self._github(repo, REVIEW, "PATCH", path, json={"state": "closed"})
        # A pull request left closed would end its task, so the reopen is tried again: repeating it is harmless.
        for attempt in range(REOPEN_TRIES):
            try:
                await self._github(repo, REVIEW, "PATCH", path, json={"state": "open"})
                return
            except CodeHostError as err:
                if not err.retryable or attempt == REOPEN_TRIES - 1:
                    log.error(
                        "%s: pull request %s was closed to restart its checks and could not be reopened: %s. "
                        "Reopen it on GitHub",
                        repo,
                        number,
                        err,
                        extra={"problem": "outside"},
                    )
                    raise
                log.warning(
                    "%s: reopening pull request %s failed, trying again: %s",
                    repo,
                    number,
                    err,
                    extra={"problem": "outside"},
                )
                await asyncio.sleep(REOPEN_WAIT_SECONDS * 2**attempt)

    async def read_pull_request(self, repo: str, number: int) -> PullRequest:
        """A pull request's state, head commit and base branch. Reads only, with `pull_requests: read`."""
        pull = await self._github(repo, READ_PULL_REQUEST, "GET", f"/repos/{repo}/pulls/{number}")
        if pull.get("merged") or pull.get("merged_at"):
            state = "merged"
        elif pull.get("state") == "closed":
            state = "closed"
        else:
            state = "draft" if pull.get("draft") else "open"
        return PullRequest(
            repo=repo,
            number=number,
            url=str(pull.get("html_url") or f"https://github.com/{repo}/pull/{number}"),
            state=state,
            head_sha=str((pull.get("head") or {}).get("sha") or ""),
            merge_sha=str(pull.get("merge_commit_sha") or "") if state == "merged" else "",
            ended_at=str(pull.get("merged_at") or pull.get("closed_at") or "") if state in ("merged", "closed") else "",
            base=str((pull.get("base") or {}).get("ref") or ""),
        )

    async def head_commit(self, repo: str) -> dict[str, str]:
        """The default branch's newest commit: its sha and the first line of its message. Read only."""
        commit = await self._github(repo, READ_CODE, "GET", f"/repos/{repo}/commits/HEAD") or {}
        message = str(((commit.get("commit") or {}).get("message")) or "")
        return {"sha": str(commit.get("sha", "")), "title": message.splitlines()[0] if message else ""}

    async def branch_head(self, repo: str, branch: str) -> str:
        """The branch's newest commit."""
        commit = await self._github(repo, READ_CODE, "GET", f"/repos/{repo}/commits/{branch}") or {}
        return str(commit.get("sha", ""))

    async def workflow_commits(self, repo: str, branch: str) -> list[str]:
        """The newest commit on branch that changed a file in each place of WORKFLOW_PATHS: the first commit GitHub
        lists for that path on the branch. One for each place a commit changed, none for a branch whose history never
        changed one. Read only."""
        found: list[str] = []
        for path in WORKFLOW_PATHS:
            listed = await self._github(
                repo, READ_CODE, "GET", f"/repos/{repo}/commits", params={"sha": branch, "path": path, "per_page": 1}
            )
            first = listed[0] if isinstance(listed, list) and listed else {}
            sha = str((first or {}).get("sha") or "")
            if sha and sha not in found:
                found.append(sha)
        return found

    async def uncovered_lines(self, repo: str, number: int) -> str:
        """What the repo's checks say of the pull request's changed lines that no test runs: the text of their
        marked comment from COVERAGE_AUTHOR, without the mark, cut to COVERAGE_CHARS. "" when there is none."""
        comments = await self._github(
            repo, READ_PULL_REQUEST, "GET", f"/repos/{repo}/issues/{number}/comments", params={"per_page": 100}
        )
        for comment in reversed(comments or []):
            body = str(comment.get("body") or "")
            author = str((comment.get("user") or {}).get("login") or "")
            if author == COVERAGE_AUTHOR and body.startswith(COVERAGE_MARK):
                text = body.removeprefix(COVERAGE_MARK).strip()
                return text if len(text) <= COVERAGE_CHARS else text[:COVERAGE_CHARS] + "\n(cut short)"
        return ""

    async def security_alerts(self, repo: str) -> list[dict[str, Any]]:
        """The repo's open security alerts on the code host, code scanning and dependency alike, each as its kind
        (code_scanning or dependency), number, severity (critical, high, medium or low), a one-line summary, where
        it is, the version that fixes it when one does, and its address. Each also has its advisory, a CVE or GHSA
        id ("" for none), and a code scanning alert its rule: an image scan such as Trivy's names its rule by the
        CVE. A repo with a kind of alert turned off has none of that kind.

        Each kind is read on its own. A kind refused for the setup, a grant the App lacks or alerts turned off, is
        logged with what to do, and the other kind is still read: an installation may hold one grant and not the other.

        Raises:
            AlertsPartlyRead: A kind could not be read for another reason, as an outage. It carries every such error
                and the alerts of the kinds that were read.
        """
        found: list[dict[str, Any]] = []
        failed: list[tuple[str, CodeHostError]] = []
        for kind, permissions, where, grant in ALERT_KINDS:
            try:
                alerts = await self._github(
                    repo, permissions, "GET", f"/repos/{repo}/{where}", params={"state": "open", "per_page": 100}
                )
            except CodeHostError as err:
                # Turned off for the repo, or never set up: the code host answers 404, and there is nothing to file.
                if err.status == 404:
                    continue
                said = str(err)
                if isinstance(err, GrantMissing):
                    err = AlertsOff(
                        err.said,
                        f'Grant the GitHub App "{grant}" in its settings, then accept it on its installation',
                        app_place(permissions),
                    )
                elif err.status == 403 and not RATE_LIMITED.search(said) and not REFUSED_POST.match(said):
                    # Any other refusal of the read itself is the repo's setting or the App's grant. A refused token
                    # request is not: the installation may be suspended, an outage of its own.
                    if ALERTS_OFF.search(said):
                        # Turned on in the repo's own security settings.
                        where_on = f"https://github.com/{repo}/settings/security_analysis"
                        err = AlertsOff(said, "Turn those alerts on for the repo", where_on)
                    else:
                        either = f'Grant the GitHub App "{grant}", or turn those alerts on for the repo'
                        err = AlertsOff(said, either, app_place(permissions))
                if isinstance(err, CodeHostSettingError):
                    # A setting: the error says so, and where it is fixed. The other kind and repos are still read.
                    log.warning(
                        "the %s alerts of %s could not be read: %s",
                        kind.replace("_", " "),
                        repo,
                        err,
                        extra={"problem": "setup", "fix_at": err.fix_at},
                    )
                    continue
                failed.append((kind, err))
                continue
            for alert in alerts or []:
                if kind == "code_scanning":
                    rule = alert.get("rule") or {}
                    place = ((alert.get("most_recent_instance") or {}).get("location") or {}).get("path") or ""
                    severity = str(rule.get("security_severity_level") or rule.get("severity") or "")
                    summary, fix = str(rule.get("description") or rule.get("id") or "a code scanning alert"), ""
                    rule_id = str(rule.get("id") or "")
                    named = rule_id.upper() if ADVISORY_ID.match(rule_id) else ""
                else:
                    advisory = alert.get("security_advisory") or {}
                    vulnerable = alert.get("security_vulnerability") or {}
                    place = str(((alert.get("dependency") or {}).get("package") or {}).get("name") or "")
                    severity = str(advisory.get("severity") or vulnerable.get("severity") or "")
                    summary = str(advisory.get("summary") or "a dependency alert")
                    fix = str((vulnerable.get("first_patched_version") or {}).get("identifier") or "")
                    rule_id, named = "", str(advisory.get("cve_id") or advisory.get("ghsa_id") or "").upper()
                found.append(
                    {
                        "kind": kind,
                        "number": int(alert.get("number") or 0),
                        "severity": severity.lower(),
                        "summary": summary,
                        "where": place,
                        "fix": fix,
                        "url": str(alert.get("html_url") or ""),
                        "advisory": named,
                        "rule": rule_id,
                    }
                )
        if failed:
            raise AlertsPartlyRead(failed, found) from failed[0][1]
        return found

    async def base_head(self, repo: str) -> str:
        """The newest commit of the repo's default branch: the base a task's run starts from."""
        if is_local(repo):
            return await _run("git", "-C", repo, "rev-parse", "HEAD")
        return await self.branch_head(repo, "HEAD")

    async def pull_request(self, repo: str, number: int) -> dict:
        """The pull request as the code host returns it: its state, whether it merged, and its head and base."""
        return await self._github(repo, READ_PULL_REQUEST, "GET", f"/repos/{repo}/pulls/{number}") or {}

    async def post_review(
        self,
        repo: str,
        number: int,
        head_sha: str,
        body: str,
        comments: list[dict],
        provenance: Provenance | None = None,
    ) -> str:
        """Posts a review on the pull request at head_sha, with inline comments, and returns its URL.

        It is a comment review: GitHub refuses an approval or a change request
        from the pull request's own author, and the meta-harness's GitHub App
        opened it. A comment GitHub cannot place on the diff (422) moves into the
        review's body, so the review is never lost to a finding on an unchanged line.
        With provenance, the review's body and each inline comment end with its provenance line, as GitHub shows
        each inline comment on its own. A comment moved into the body goes without its own line, as the body ends
        with one.
        """

        outbound.require(body, "a review's body", outbound.GITHUB)
        for placed_comment in comments:
            outbound.require(placed_comment["body"], "a review's inline comment", outbound.GITHUB)

        def stamped(text: str) -> str:
            return stamp(text, provenance) if provenance else text

        inline = [{**c, "body": stamped(c["body"])} for c in comments]
        payload = {"commit_id": head_sha, "event": "COMMENT", "body": stamped(body), "comments": inline}
        try:
            review = await self._github(repo, REVIEW, "POST", f"/repos/{repo}/pulls/{number}/reviews", json=payload)
        except CodeHostError as err:
            if not comments or err.status != 422:
                raise
            placed = "\n".join(f"- `{c['path']}` line {c['line']}: {c['body']}" for c in comments)
            payload = {
                "commit_id": head_sha,
                "event": "COMMENT",
                "body": stamped(f"{body}\n\n{placed}"),
                "comments": [],
            }
            review = await self._github(repo, REVIEW, "POST", f"/repos/{repo}/pulls/{number}/reviews", json=payload)
        return str(review.get("html_url", ""))

    async def pull_request_files(self, repo: str, number: int) -> list[dict]:
        """Each file the pull request changes: its path, status, added and removed line counts, and patch."""
        listed, _ = await self._pages(repo, READ_PULL_REQUEST, f"/repos/{repo}/pulls/{number}/files")
        return [
            {
                "path": f["filename"],
                # A renamed file's old path: a change that moves a file out of a path still changed that path.
                "previous_path": f.get("previous_filename"),
                "status": f.get("status", "modified"),
                # The file's contents, as git names them.
                "sha": f.get("sha"),
                "additions": f.get("additions", 0),
                "deletions": f.get("deletions", 0),
                "patch": f.get("patch"),
            }
            for f in listed
        ]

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
    ) -> str:
        """Posts a review comment on lines of the pull request's head commit (the new side), and returns its URL.
        With provenance, the comment ends with its provenance line."""
        outbound.require(body, "a comment on a pull request's lines", outbound.GITHUB)
        body = stamp(body, provenance) if provenance else body
        payload: dict = {"commit_id": head_sha, "path": path, "line": line, "side": "RIGHT", "body": body}
        if start_line is not None and start_line < line:
            payload |= {"start_line": start_line, "start_side": "RIGHT"}
        comment = await self._github(repo, REVIEW, "POST", f"/repos/{repo}/pulls/{number}/comments", json=payload)
        return str(comment.get("html_url", ""))

    async def close_pull_request(
        self, repo: str, number: int, body: str, branch: str, provenance: Provenance | None = None
    ) -> str:
        """Closes an open pull request with a comment saying why, and deletes its branch. Returns what was done.
        One already closed gets no second comment, and a branch already gone is no error, so a repeat is harmless.
        A merged pull request is left alone: its work is on the base."""
        outbound.require(body, "a comment on a pull request", outbound.GITHUB)
        pull = await self._github(repo, READ_PULL_REQUEST, "GET", f"/repos/{repo}/pulls/{number}") or {}
        if pull.get("merged") or pull.get("merged_at"):
            return f"{LEFT_MERGED}, so Muxxy left it as it is"
        did = []
        if pull.get("state") == "open":
            await self.comment(repo, number, body, provenance=provenance)
            await self._github(repo, REVIEW, "PATCH", f"/repos/{repo}/pulls/{number}", json={"state": "closed"})
            did.append("closed the pull request")
        try:
            await self._github(repo, WRITE_CODE, "DELETE", f"/repos/{repo}/git/refs/heads/{branch}")
            did.append(f"deleted the branch {branch}")
        except CodeHostError as err:
            # 422 or 404: the branch is already gone.
            if err.status not in (404, 422):
                raise
        return ", and ".join(did) or "the pull request was already closed, and its branch already deleted"

    async def comment(self, repo: str, number: int, body: str, provenance: Provenance | None = None) -> str:
        """Posts a comment on the pull request's conversation, and returns its URL. With provenance, the comment
        ends with its provenance line."""
        outbound.require(body, "a comment on a pull request", outbound.GITHUB)
        body = stamp(body, provenance) if provenance else body
        posted = await self._github(
            repo, REVIEW, "POST", f"/repos/{repo}/issues/{number}/comments", json={"body": body}
        )
        return str((posted or {}).get("html_url", ""))

    async def parent_of(self, repo: str, sha: str) -> str:
        """The commit before this one on its branch: its first parent. "" for a commit with none."""
        commit = await self._github(repo, READ_CODE, "GET", f"/repos/{repo}/commits/{sha}") or {}
        parents = commit.get("parents") or []
        return str(parents[0].get("sha", "")) if parents else ""

    async def newest_containing(self, repo: str, base: str, sha: str) -> str | None:
        """The newest commit on base, when it contains sha; None when base does not hold sha."""
        head = await self._github(repo, READ_CODE, "GET", f"/repos/{repo}/commits/{base}") or {}
        newest = str(head.get("sha", ""))
        if not newest:
            return None
        return newest if await self.contains(repo, newest, sha) else None

    async def contains(self, repo: str, commit: str, sha: str) -> bool:
        """Whether commit is sha or comes after it on its history, so it holds sha's change."""
        if commit == sha:
            return True
        compare = await self._github(repo, READ_CODE, "GET", f"/repos/{repo}/compare/{sha}...{commit}") or {}
        return compare.get("status") in ("ahead", "identical")

    async def merge_base(self, repo: str, base: str, sha: str) -> str:
        """The newest commit of base that sha holds: where a branch's change sits on its base. "" when GitHub does
        not say."""
        compare = await self._github(repo, READ_CODE, "GET", f"/repos/{repo}/compare/{base}...{sha}") or {}
        return str((compare.get("merge_base_commit") or {}).get("sha") or "")

    async def releases(self, repo: str) -> list[Release]:
        """The repo's newest published releases, newest first, drafts and prereleases left out. A repo with no
        releases has an empty list."""
        found = await self._github(repo, READ_CODE, "GET", f"/repos/{repo}/releases", params={"per_page": 100}) or []
        out: list[Release] = []
        for release in found:
            if release.get("draft") or release.get("prerelease") or not release.get("tag_name"):
                continue
            out.append(Release(str(release["tag_name"]), str(release.get("html_url") or ""), _when(release)))
        return out

    async def tag_commit(self, repo: str, tag: str) -> str:
        """The commit a tag points to, through an annotated tag to its commit. "" when the code host names none."""
        commit = await self._github(repo, READ_CODE, "GET", f"/repos/{repo}/commits/{quote(tag)}") or {}
        return str(commit.get("sha") or "")

    async def merge_pull_request(
        self,
        repo: str,
        number: int,
        head_sha: str,
        base: str | None = None,
        kind: str = "",
        provenance: Provenance | None = None,
    ) -> tuple[str, str, str, str]:
        """Squash-merges the pull request if its head is still head_sha. Returns (state, merge sha, head, detail).

        state is merged, head_changed (a commit landed after head_sha, or the base was brought in; head is the
        new one), conflict (the branch conflicts with its base), or blocked (GitHub refused for another reason,
        such as branch protection or a required human review).

        kind (fix, feature or none) goes into the merge commit's message as a `Version:` line, and provenance as
        the trailers after it.

        With base, a branch that lacks the base's newest commits is not merged: the base is merged into it, in a
        merge commit that carries provenance's trailers, and the new head comes back as head_changed, so its checks and review run again before it merges. So no
        pull request merges against a base it was not checked on, though other tasks' pull requests merged
        while it was reviewed.
        """
        # A merge whose answer was lost has still merged. Asked again, it must say so: bringing the base into a
        # merged branch, or calling the pull request blocked, would leave its task open with its work on the base.
        # Both reads of the pull request below look for that: before the base is brought in, and after a refusal.
        if base:
            brought = await self._bring_base_in(repo, number, base, head_sha, provenance)
            if brought is not None:
                return brought
        merge = {"sha": head_sha, "merge_method": "squash"}
        # The merge commit says what kind of change it is, so a repo that works its version out from its
        # history (as this one does) counts it right: a feature, a fix, or a change that ships nothing.
        version = [f"Version: {kind}"] if kind else []
        if provenance:
            merge["commit_message"] = commit_message("", provenance, *version)
        elif version:
            merge["commit_message"] = version[0]
        try:
            merged = await self._github(repo, MERGE, "PUT", f"/repos/{repo}/pulls/{number}/merge", json=merge)
            return "merged", str(merged.get("sha", "")), head_sha, ""
        except CodeHostError as err:
            if err.status not in (405, 409, 422):
                raise
            refused = str(err)
        pull = await self._github(repo, {"pull_requests": "read"}, "GET", f"/repos/{repo}/pulls/{number}")
        done = _merged(pull, head_sha)
        if done is not None:
            return done
        head = str(pull.get("head", {}).get("sha", ""))
        if head and head != head_sha:
            return "head_changed", "", head, refused
        if pull.get("mergeable_state") == "dirty" or pull.get("mergeable") is False:
            return "conflict", "", head_sha, refused
        return "blocked", "", head_sha, f"{refused} (mergeable_state {pull.get('mergeable_state')})"

    async def bring_base_in(
        self, repo: str, number: int, base: str, head_sha: str, provenance: Provenance | None = None
    ) -> tuple[str, str, str, str]:
        """Brings the base's newest commits into the pull request's branch, before a review reads it. Returns
        (state, "", head, detail): current when the branch already holds them, head_changed with the new head, or
        conflict when the base does not merge in cleanly."""
        brought = await self._bring_base_in(repo, number, base, head_sha, provenance)
        # A pull request that merged meanwhile has nothing to bring in: its caller's next read of it says so.
        return brought if brought is not None and brought[0] != "merged" else ("current", "", head_sha, "")

    async def _bring_base_in(
        self, repo: str, number: int, base: str, head_sha: str, provenance: Provenance | None = None
    ) -> tuple[str, str, str, str] | None:
        """None when head_sha holds the base's newest commit. Otherwise merges the base into the branch and returns
        head_changed with the new head, or conflict when the base does not merge in cleanly. A pull request that has
        already merged comes back as merged, and nothing is brought into its branch.

        The merge goes through GitHub's merges endpoint, not update-branch, so its commit message is ours and
        carries provenance's trailers. That endpoint takes no expected head, so the branch's head is read first;
        a commit pushed between that read and the merge only ends up under the merge commit, whose new head
        comes back as head_changed and is checked and reviewed again like any other."""
        compare = await self._github(repo, READ_CODE, "GET", f"/repos/{repo}/compare/{base}...{head_sha}") or {}
        behind = int(compare.get("behind_by") or 0)
        if behind == 0:
            return None
        pull = await self._github(repo, READ_PULL_REQUEST, "GET", f"/repos/{repo}/pulls/{number}") or {}
        done = _merged(pull, head_sha)
        if done is not None:
            return done
        head = str(pull.get("head", {}).get("sha", ""))
        if head and head != head_sha:
            return "head_changed", "", head, f"{head[:12]} was pushed after {head_sha[:12]}"
        branch = str(pull.get("head", {}).get("ref", ""))
        if not branch:
            raise CodeHostError(f"pull request {number} names no branch to merge {base} into")
        subject = f"Merge {base} into {branch}"
        message = commit_message(subject, provenance) if provenance else subject
        try:
            merged = await self._github(
                repo,
                MERGE,
                "POST",
                f"/repos/{repo}/merges",
                json={"base": branch, "head": base, "commit_message": message},
            )
        except CodeHostError as err:
            if err.status != 409:
                raise
            return "conflict", "", head_sha, f"{base} is {behind} commits ahead and does not merge in cleanly: {err}"
        new_head = str((merged or {}).get("sha", ""))
        if not new_head:
            # 204: GitHub found nothing to merge, so the branch already holds the base.
            return None
        return "head_changed", "", new_head, f"{BROUGHT} {base} into the branch: {behind} new commits"

    async def pull_request_diff(self, repo: str, base: str, head_sha: str) -> dict[str, str] | None:
        """The pull request's own change at head_sha: each file it changes against where it left base, with its
        patch. None when it cannot be read whole: too many files, or a file with no patch (binary, or too large)."""
        compare = await self._github(repo, READ_CODE, "GET", f"/repos/{repo}/compare/{base}...{head_sha}") or {}
        files = compare.get("files")
        if files is None or len(files) >= COMPARE_FILES:
            return None
        diff: dict[str, str] = {}
        for changed in files:
            if changed.get("patch") is None:
                return None
            diff[str(changed["filename"])] = f"{changed.get('status')}\n{changed['patch']}"
        return diff

    async def moved_files(self, repo: str, base: str, before: str, after: str) -> list[str] | None:
        """The files whose change differs at after from what it was at before, ignoring where in each file the
        change sits: when the base was brought in and only shifted the lines above a change, it is the same change.
        Empty when the pull request changes the same lines; None when either diff cannot be read whole."""
        old = await self.pull_request_diff(repo, base, before)
        if old is None:
            return None
        new = await self.pull_request_diff(repo, base, after)
        if new is None:
            return None
        return sorted(f for f in old.keys() | new.keys() if _unplaced(old.get(f, "")) != _unplaced(new.get(f, "")))

    async def same_diff(self, repo: str, base: str, before: str, after: str) -> bool:
        """Whether the pull request changes the same lines at after as at before, as it does when the base was
        brought in and touched none of its changes, wherever their line numbers moved. So a review of before still
        holds for after."""
        return await self.moved_files(repo, base, before, after) == []

    async def changed_lines(self, repo: str, since: str, head_sha: str) -> dict[str, list[tuple[int, int]]] | None:
        """Each file changed between two commits of a branch, with the line ranges at head_sha that changed. None
        when the change cannot be read whole (too many files, or a file with no patch), so nothing is taken as
        unchanged that may have changed."""
        if is_local(repo):
            diff = await _run("git", f"--git-dir={repo}", "diff", "--unified=0", "--no-color", since, head_sha)
            found: dict[str, list[tuple[int, int]]] = {}
            for part in re.split(r"^diff --git ", diff, flags=re.MULTILINE)[1:]:
                name = re.search(r"^\+\+\+ (?:b/)?(.+)$", part, re.MULTILINE) or re.search(
                    r"^--- a/(.+)$", part, re.MULTILINE
                )
                if name:
                    found[name.group(1).strip()] = hunk_lines(part)
            return found
        compare = await self._github(repo, READ_CODE, "GET", f"/repos/{repo}/compare/{since}...{head_sha}") or {}
        files = compare.get("files")
        if files is None or len(files) >= COMPARE_FILES:
            return None
        found = {}
        for changed in files:
            if changed.get("patch") is None:
                return None
            found[str(changed["filename"])] = hunk_lines(changed["patch"])
        return found

    async def description(self, repo: str, pr_url: str, pr_record: Path) -> str:
        """The pull request's description as the code host holds it now. A local repo's pull request is its record
        file. Read only."""
        if is_local(repo):
            return pr_record.read_text(encoding="utf-8") if pr_record.exists() else ""
        owner_repo, number = pr_number(pr_url)
        pull = await self._github(owner_repo, READ_PULL_REQUEST, "GET", f"/repos/{owner_repo}/pulls/{number}") or {}
        return str(pull.get("body") or "").replace("\r\n", "\n")

    async def add_to_description(self, repo: str, pr_url: str, heading: str, text: str, pr_record: Path) -> str:
        """Adds a section to the pull request's description, once: a retry finds its heading there and adds
        nothing. Returns the description as it then stands, so a caller can read back the section it holds, which
        is an earlier attempt's when one added it. A local repo's pull request is its record file."""
        outbound.require(text, "a section added to a pull request's description", outbound.GITHUB)
        section = f"\n\n## {heading}\n\n{text.strip()}\n"
        if is_local(repo):
            current = pr_record.read_text(encoding="utf-8") if pr_record.exists() else ""
            if f"## {heading}\n" not in current:
                current = current.rstrip() + section
                pr_record.write_text(current, encoding="utf-8")
            return current
        owner_repo, number = pr_number(pr_url)
        pull = await self._github(owner_repo, READ_PULL_REQUEST, "GET", f"/repos/{owner_repo}/pulls/{number}") or {}
        current = str(pull.get("body") or "")
        if f"## {heading}\n" in current:
            return current.replace("\r\n", "\n")
        current = current.rstrip() + section
        await self._github(
            owner_repo,
            OPEN_PULL_REQUEST,
            "PATCH",
            f"/repos/{owner_repo}/pulls/{number}",
            json={"body": current},
        )
        return current.replace("\r\n", "\n")
