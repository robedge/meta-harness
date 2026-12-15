"""Muxxy's code host: one interface (`base.CodeHost`) and its GitHub adapter (AGENTS.md).

    host = code_hosts.of(work)
    runs = await host.check_runs(repo, sha)

`of()` with no work follows the work in effect at each call. The types every call answers with are named here, and
so are the adapter's helpers that read text or run git in a workspace and call no host, such as `pr_number`.
"""

from typing import TYPE_CHECKING, Any

from meta_harness.code_hosts import github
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
    WorkflowRun,
    REOPEN_EVENTS,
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
    CHECKS_STATES,
    ChecksState,
    PullRequest,
    Release,
    CodeHost,
)
from meta_harness.code_hosts.github import GitHub, checkout_name
from meta_harness.work import Work

if TYPE_CHECKING:
    from meta_harness.code_hosts.github import (
        COMMIT_NAME as COMMIT_NAME,
        COMMIT_EMAIL as COMMIT_EMAIL,
        WORKFLOWS_DIR as WORKFLOWS_DIR,
        workflow_files as workflow_files,
        is_local as is_local,
        reader as reader,
        branch_at as branch_at,
        pr_number as pr_number,
        JOB_LOGS_MOST as JOB_LOGS_MOST,
        checks_state as checks_state,
        merge_check_as_judged as merge_check_as_judged,
        checkout as checkout,
        BROUGHT as BROUGHT,
        LEFT_MERGED as LEFT_MERGED,
        recorded_head as recorded_head,
        merge_local as merge_local,
        run_git as run_git,
        workspace_diff as workspace_diff,
    )


def __getattr__(name: str) -> Any:
    """An adapter helper, read from its module when asked for, so a test that replaces one there replaces it for
    every caller."""
    if not name.startswith("_") and hasattr(github, name):
        return getattr(github, name)
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")


def of(work: Work | None = None) -> GitHub:
    """The code host for this work, or with none, for whatever work is in effect when each call is made."""
    return GitHub(work)


__all__ = [
    "CodeHostError",
    "GrantMissing",
    "app_failed",
    "CodeHostSettingError",
    "RepoNotInstalled",
    "AlertsOff",
    "AlertsPartlyRead",
    "Ticket",
    "Published",
    "WorkflowChange",
    "ApprovalNeeded",
    "CheckRun",
    "WorkflowRun",
    "REOPEN_EVENTS",
    "PASSED",
    "FAILED",
    "STOPPED",
    "TIME_LIMIT",
    "REPLACED",
    "CANCELED",
    "LOST_RUNNER",
    "STALE",
    "NOT_STARTED",
    "NEEDS_ACTION",
    "ERRORED",
    "CHECKS_STATES",
    "ChecksState",
    "PullRequest",
    "Release",
    "CodeHost",
    "GitHub",
    "checkout_name",
    "github",
    "of",
]
