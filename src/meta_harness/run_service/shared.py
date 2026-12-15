"""Names and payload types shared by the workflow, the activities, the worker and the starter.

Payloads are dataclasses. The SDK's default data converter turns them into JSON
and back, using the type hints on the workflow and activity signatures.
"""

from dataclasses import dataclass, field
from typing import Any
from meta_harness import environment

TASK_QUEUE = "run-task"
TEMPORAL_ADDRESS = environment.TEMPORAL_ADDRESS()
TEMPORAL_NAMESPACE = environment.TEMPORAL_NAMESPACE()
DEFAULT_TEMPLATE = "hello-v1"
# The template name a run reports when the caller gave the task text itself.
INLINE_TEMPLATE = "inline"
# How the reason of a task whose pull request no model could review starts. The supervisor and the planner know
# such a task by it, so it must stay as it is: tasks are waiting with it.
NO_REVIEWER = "the pull request has no reviewer"
# Most a task may spend on model calls across all its runs, in USD, when the task names no max_usd.
# Each run's grant gets what is left. A standard-tier run on these repos costs a few dollars.
DEFAULT_SPEND_LIMIT_USD = "10.00"
# The most any one task may spend, whatever its own limit, its goal's budget or the budget policy says, when
# the task policy's max_task_usd names no other. No task is ever without a spend limit: under the `track`
# budget policy, where budgets only record spend, this is the limit a task gets.
TASK_SPEND_CEILING_USD = "100.00"


# The kinds of run whose agent does the task's work: the coding run and a fix run. A message steers only these, and a
# paused goal stops only these. A review's agent checks the work and does not change it, so a message sent to it
# would change nothing, and a review goes on through a pause. The console's Steer box keeps a copy (STEERED in
# console/src/features/tasks/SteerBox.tsx), and tests/tasks/test_steered_kinds.py keeps the two the same.
WORK_RUNS = ("task", "fix")

WORKFLOW_ID_PREFIX = "run-task-"


def workflow_id_for(ref: str) -> str:
    """The caller's task reference becomes the workflow id, so a REF names one task."""
    return f"{WORKFLOW_ID_PREFIX}{ref}"


def ref_for(workflow_id: str) -> str:
    """The REF back from a workflow id. It names the task's directory under runs/."""
    return workflow_id.removeprefix(WORKFLOW_ID_PREFIX)


def run_id_for(workflow_id: str, attempt: int) -> str:
    """One run per tier candidate tried: the workflow id and the attempt number.

    The workflow passes it to run_harness, so every Temporal retry of one
    attempt uses the same run id and re-attaches to the same run.
    """
    return f"{workflow_id}:run-{attempt}"


@dataclass
class RunTaskInput:
    """What the starter asks for. Secrets stay out: workflow history is visible in the web UI."""

    # The task text. When empty, prepare reads prompts/<template>.txt instead.
    task: str = ""
    template: str = DEFAULT_TEMPLATE
    spend_limit_usd: str = DEFAULT_SPEND_LIMIT_USD
    # A harness-profile-and-model pair, harness:<profile>/<engine>:<model>, run with no routing.
    pin: str = ""
    # Router tiers the task may not route below or above.
    floor: str = ""
    ceiling: str = ""
    # The repo pi works in: owner/name on GitHub, or the path of a local bare git repo. Empty: an empty workspace.
    repo: str = ""
    # A GitHub issue, owner/name#number: the task text and checks come from it, and the pull request closes it.
    ticket: str = ""
    # Acceptance checks, when the ticket names none or there is no ticket.
    checks: list[str] = field(default_factory=list)
    # Set when the task came through the Task API: the workflow loads the rest from the task service,
    # moves the task's status, and records its routing and runs.
    task_id: str = ""
    # A Task API task's own title, so prepare reads no ticket, and the issue its pull request closes.
    title: str = ""
    closes: str = ""
    # Whether an opened pull request goes through the review loop: checks, review, fixes.
    review: bool = True
    # The task's goal, whose auto_merge decides whether a clean pull request merges.
    goal_id: str = ""
    # Attempts made at once on the first tier's candidates, for an operator to pick one. 1: the usual run loop.
    attempts: int = 1
    # Where a task an operator sent back to the queue picks up: review, merge, or "" for a first run.
    resume: str = ""
    # Who sent the task back with that resume: "operator", "supervisor", or "" for neither.
    resume_by: str = ""
    # How many times the task has been sent back to the queue. Above 0, its runs are numbered after the earlier ones.
    retries: int = 0
    # The Task API task's type. plan: a goal's planning task, whose run drafts issues and changes no file.
    task_type: str = ""


@dataclass
class Candidate:
    """One harness-profile-and-model pair, with its harness profile read from harness_profiles.json."""

    label: str
    profile_name: str
    engine: str
    model: str
    profile: dict[str, Any] = field(default_factory=dict)


@dataclass
class PreparedRun:
    """The prepare activity's output: the prompt pi will run, and the pinned pair if any."""

    template: str
    prompt: str
    pinned: Candidate | None = None
    # The pairs a pinned task tries after `pinned`, in order, when a run on the one before cannot go on. A
    # workflow started before this field has none, and runs as it did.
    pinned_more: list[Candidate] = field(default_factory=list)
    # Set for a repo task: where pi works, the ticket it closes, and the pull request's title.
    repo: str = ""
    ticket: str = ""
    title: str = ""
    # The task's own text and acceptance checks, for the review loop's prompts.
    description: str = ""
    checks: list[str] = field(default_factory=list)


@dataclass
class RouteRequest:
    prompt: str
    floor: str = ""
    ceiling: str = ""
    # The task being routed, so its goal's owner's own models and keys decide its candidates. Empty in a
    # workflow started before the field: the deployment's tiers then apply, as they did.
    task_id: str = ""


@dataclass
class RouteResult:
    """The route activity's output, from the ai-api-unified router."""

    tier: str
    method: str
    confidence: float | None
    candidates: list[Candidate]
    # Every tier, lowest first, and what to do when a tier's candidates are used up.
    tiers: list[str]
    on_exhausted: str
    classifier_usd: str
    config_id: str | None
    # The tier's thinking level, else the router's; None when neither sets one.
    thinking: str | None = None
    # The classifier that picked the tier, as "engine:model": the main one, or a fallback when it could not
    # answer. None when no classifier picked it, as on the default tier. A history from before this field reads
    # back with None.
    classifier: str | None = None


@dataclass
class HarnessRequest:
    run_id: str
    prompt: str
    # The run grant pins the candidate's engine and model. The harness server never sees them.
    candidate: Candidate
    spend_limit_usd: str = DEFAULT_SPEND_LIMIT_USD
    # The repo the Lease step clones into the run's workspace before pi starts. Empty: an empty workspace.
    repo: str = ""
    # Set for a Task API task: the Wait step forwards the run's events to the event service.
    task_id: str = ""
    # The routing tier's thinking level, sent on every turn. None: the HTTP Gateway's default.
    thinking: str | None = None
    # The branch to clone, for a review or fix run on a pull request. Empty: the repo's default branch.
    branch: str = ""
    # For a fix run on a merge conflict: the base branch the host merges into the clone first, leaving
    # the conflict markers for the run to resolve.
    merge_base: str = ""
    # For a fix run on work that was never pushed: the run whose commit it goes on from.
    from_run: str = ""
    # Whether the run gets the repository's guidance, its AGENTS.md files, in its system prompt. Every run on a repo
    # does but the security review: the change's author controls those files (run_service/guidance.py).
    guidance: bool = False
    # Whether the run adds an AGENTS.md to a repo that has none: a coding run, when its task holds the claim.
    adds_guidance: bool = False
    # The repos the run reads besides its own: the Lease step clones each read-only at /repos/<owner>/<name>.
    reads: list[str] = field(default_factory=list)
    # Whether the run is offered the needs_work tool, which ends it when the work needs a change that is not on the
    # base branch yet: a coding task's run, whose end the workflow reads before it publishes (workflows.py _finish).
    needs_work: bool = False


@dataclass
class PublishRequest:
    run_id: str
    repo: str
    ticket: str
    title: str
    candidate: str
    summary: str | None
    spent_usd: str
    # The branch to push, for a fix after a merge. Empty: mh/<REF>.
    branch: str = ""
    # A paragraph that opens the pull request's description, such as which merge it fixes.
    note: str = ""
    # The task the pull request is for, so the writing pass on its description is recorded on it.
    task_id: str = ""
    # A fix run's round: its summary is added to the open pull request's description, which is where a review
    # looks for what the change owes an explanation for, such as a file outside the task's paths.
    fix_round: int = 0
    # Where summary came from: HarnessResult.answer_source. Only a summary marked recorded is handled as the run
    # service's fallback, whatever its words say.
    summary_source: str = ""
    # The run's provenance (run_service/run_provenance.py), written into the description and the commit message.
    # None for a run outside the Task API.
    provenance: dict[str, Any] | None = None
    # The task's goal, whose provenance setting outranks the configuration's for the files the run created.
    goal_id: str = ""
    # Whether the caller can wait for a person to approve a change to a workflow file. One that cannot, such as a
    # workflow from before they were asked, is refused: it would read the missing pull request as no change.
    can_wait: bool = False
    # A fix round's: the commit the pull request's branch stood at before its fix run, so the round's summary records
    # whether the run changed anything. Empty from a workflow that started before the publish took it: the summary is
    # recorded as before, saying neither.
    head: str = ""
    # A fix round's: what it was asked to fix (ASKS), with the failed checks by name when it was asked for them and the
    # review's round when it was asked for its findings. Its summary records them, so the next fix run is told this
    # round even when it stored no new checks event (earlier_rounds.py). Empty from a workflow from before the publish
    # took them: the summary is recorded as before.
    asked: str = ""
    checks: list[str] = field(default_factory=list)
    review_round: int = 0


@dataclass
class PublishResult:
    """The branch and pull request the publish activity made. pr_url is empty when pi changed nothing."""

    branch: str
    base: str
    commit: str
    files: list[str]
    pr_url: str
    created: bool
    # What the pull request's description says it came from (provenance.payload). None when there is none.
    provenance: dict[str, Any] | None = None
    # Nothing was pushed: a person must first approve the change to these workflow files (files). Its digest.
    approval: str = ""


@dataclass
class HarnessResult:
    """What the harness server reported for the run: its run_finished event and GET /usage."""

    attempt: int
    run_id: str
    status: str
    end_reason: str
    reattached: bool
    turns: int
    failed_calls: int
    tokens_in: int
    tokens_out: int
    usd: float
    files_changed: list[str]
    answer: str | None
    # Where answer came from (summaries.choose): run (the run's marked summary), recorded (a fallback the run
    # service wrote from its record of the run) or none. Empty in a result from before the source was carried.
    answer_source: str = ""
    # The run grant's limit, and what the HTTP Gateway counted against it when the grant was revoked.
    spend_limit_usd: str = DEFAULT_SPEND_LIMIT_USD
    grant_spent_usd: str | None = None
    error: str | None = None
    # A review run's verdict, from submit_review: {"verdict", "summary", "findings"}. None for any other run.
    review: dict[str, Any] | None = None
    # What the agent's blocked tool reported when the run ended `blocked`: {"what", "needs"}. None for any other run.
    blocked: dict[str, Any] | None = None
    # What the agent's needs_work tool reported when the run ended `needs_work`: {"what"}, the change the work needs
    # that is not on the base branch yet. None for any other run.
    needs_work: dict[str, Any] | None = None


@dataclass
class CleanupResult:
    """What the cleanup activity found when it closed a run that run_harness could not finish."""

    grant_spent_usd: str | None
    # Why the run's per-run sandbox was left in place; "" once it is removed. The grant is revoked first, so a
    # sandbox left behind spends nothing more on models, and the cost read stands.
    sandbox_left: str = ""


@dataclass
class Attempt:
    """One tier candidate the workflow tried, and how the Decide step read the outcome."""

    attempt: int
    tier: str | None
    candidate: str
    run_id: str
    # finished, next_candidate (an infrastructure failure), or final (a limit, or a refused config)
    decision: str
    detail: str
    spent_usd: str
    # Whether the run reviewed the pull request. False for a review-tier run that did not: the check that a
    # run which changed nothing is already on the base, and a security review. Those count toward the task's
    # limits as review runs but take no review round number. True for every run from before the field.
    pr_review: bool = True


@dataclass
class RunTaskResult:
    template: str
    prompt: str
    route: RouteResult | None
    attempts: list[Attempt]
    # The run whose work was published. None when the workflow resumed at an open pull request and made none.
    harness: HarnessResult | None
    spent_usd: str
    published: PublishResult | None = None
    # How the review loop ended: clean, unreviewed or review_unresolved, and why. Empty when it did not run.
    outcome: str = ""
    outcome_reason: str = ""


@dataclass
class TaskSpec:
    """A task from the task service, as the RunTask workflow needs it."""

    task_id: str
    status: str
    repo: str
    title: str
    description: str
    checks: list[str]
    pin: str
    floor: str
    ceiling: str
    spend_limit_usd: str
    # The issue the pull request closes, owner/name#number, from a github: external_ref.
    closes: str
    goal_id: str = ""
    attempts: int = 1
    # Set when an operator sent the task back to the queue: review (its open pull request goes back through
    # the review loop) or merge (the operator asked for the merge). Empty: a first run.
    resume: str = ""
    # Who sent the task back with that resume: "operator", "supervisor", or "" for neither.
    resume_by: str = ""
    # How many times the task was sent back: its workflows after the first say so in what they record.
    retries: int = 0
    task_type: str = ""
    # Where the task came from, for each run's provenance: its tracker issue and the task that made it.
    external_ref: str = ""
    parent_task_id: str = ""
    # The repos its runs read besides their own. A history from before this field reads back with none.
    reads: list[str] = field(default_factory=list)


@dataclass
class TaskStatusRequest:
    task_id: str
    status: str
    reason: str = ""
    pr_url: str = ""
    # The kind of change and its facts (said.py KINDS): what a person reads. Defaults keep the inputs of
    # histories from before them decoding.
    reason_kind: str = ""
    reason_facts: dict[str, Any] = field(default_factory=dict)


@dataclass
class RouteRecord:
    """One routing decision, for the run service's routing_decision table and a task_routed event."""

    task_id: str
    route_no: int
    floor: str
    ceiling: str
    route: RouteResult


@dataclass
class AttemptRecord:
    """One run, for the run service's run table and an attempt_finished event."""

    task_id: str
    attempt: Attempt
    candidate: Candidate
    harness: HarnessResult | None = None


@dataclass
class PublishedRecord:
    task_id: str
    published: PublishResult


# --- The review loop --------------------------------------------------------------------------------


@dataclass
class ChecksRequest:
    repo: str
    head_sha: str
    task_id: str = ""
    # The branch the pull request merges into, whose required checks the wait looks for. Empty: none are.
    base: str = ""
    # The pull request, whose head tells the wait that a newer commit holds a stopped check. Empty from a workflow
    # that started before the wait read it: the head is then not read.
    pr_url: str = ""
    # The failed checks a fix round asked only for them left unchanged: the wait runs each once more at this commit,
    # although its one re-run for the task is used, to see whether it fails the same way (activities._settle). Empty
    # from every other wait, and from a workflow that started before the wait took it.
    again: list[str] = field(default_factory=list)


@dataclass
class FailedCheck:
    name: str
    summary: str
    # The end of the failed job's own log, up to where it failed, when the code host has one: what a fix run
    # reads in place of the summary (docs/technical-design.md).
    log: str = ""
    # For a check that stopped at its time limit twice, where the limit is twice its usual time or more, so the
    # change is what to fix (failures.of_check): why it stopped, its limit and usual time in seconds, and the step
    # its job was running. Empty for a check that failed.
    stop: str = ""
    limit_seconds: int | None = None
    usual_seconds: int | None = None
    step: str = ""


@dataclass
class StoppedCheck:
    """A pull request's check that stopped where no failure was the work's, as the wait for checks found it: why it
    stopped (code_hosts' stop), the host's own words, its time limit and usual time in seconds, and the step its job
    was running. What the review loop records, so a person is told what happened."""

    name: str
    stop: str = ""
    reason: str = ""
    limit_seconds: int | None = None
    usual_seconds: int | None = None
    step: str = ""
    # Whether Muxxy had started it again at this commit before this stop, so it stopped twice.
    started: bool = False


@dataclass
class MergeChecksRequest:
    """The checks on a merge commit to wait for. base: the branch it merged into, whose newer commits stand in for
    a check a later merge canceled."""

    repo: str
    merge_sha: str
    base: str
    task_id: str = ""
    round_no: int = 0


@dataclass
class ChecksResult:
    """How the code host's checks on a commit ended: passed, failed, none (the repo runs no checks), pending (a
    merge commit's checks still running when the wait gave up), stopped (a check stopped and no failure is the
    work's: it goes to its owner) or replaced (a newer commit holds the checks). failed holds only the change's own
    failures, and inherited the base's beside them, so a commit whose every failure is the base's has passed."""

    state: str
    failed: list[FailedCheck] = field(default_factory=list)
    # The names of the checks that passed, so a review of this commit need not run them again.
    passed: list[str] = field(default_factory=list)
    # The failed checks the base fails too, which the change did not break, so they are not this task's to fix
    # (base_failures.py). A review is told of them, and a fix run is not spent on them.
    inherited: list[str] = field(default_factory=list)
    # For stopped: the cause the review loop records (one of failures.CHECK_CAUSES), the outside system when it is
    # one, and the checks that stopped.
    cause: str = ""
    system: str = ""
    stopped: list[StoppedCheck] = field(default_factory=list)
    # For replaced: the pull request's head now, which the review loop goes on at.
    head: str = ""


# How a task ends when its run changed nothing because the base branch already has the work: its outcome, and
# what its reason starts with. The planner reads the reason to tell the issue's people (planner/already_done.py).
ALREADY_DONE = "already_done"
ALREADY_DONE_REASON = "the work is already on the base branch: "
# How a task ends when its run changed nothing because no change to the repository can do the work: a person takes
# a step. Its reason is the check's, which starts with this; the planner holds the issue for that person
# (planner/person_steps.py).
NEEDS_PERSON = "needs_person"
NEEDS_PERSON_REASON = "Needs a person:"


def needs_person(text: str | None) -> bool:
    """Whether a model's words say a person takes the step (NEEDS_PERSON_REASON), however it cased them."""
    return (text or "").strip().lower().startswith(NEEDS_PERSON_REASON.lower())


# What a fix round was asked to fix: failed checks, a review's findings, a security review's findings, or a conflict
# with the base. The record of a round that changed nothing names it with these, and said.py ASKED_FOR words each. A
# fix round's summary records it too (pull_request_summary v3, whose schema lists ASKS), so a fix run is told every
# earlier round, of every kind, in one list (earlier_rounds.py).
ASKED_CHECKS = "checks"
ASKED_FINDINGS = "findings"
ASKED_SECURITY = "security"
ASKED_CONFLICT = "conflict"
ASKS = (ASKED_CHECKS, ASKED_FINDINGS, ASKED_SECURITY, ASKED_CONFLICT)


@dataclass
class LoopPromptRequest:
    """What a review or fix run's prompt is built from. kind: review, fix, or already_done (a check of the base
    branch for a task whose run changed nothing)."""

    kind: str
    repo: str
    title: str
    description: str
    checks: list[str]
    base: str
    branch: str
    round_no: int = 0
    # What the fix run answers: the review's findings and summary, or the checks that failed.
    findings: list[dict[str, Any]] = field(default_factory=list)
    summary: str = ""
    failed_checks: list[FailedCheck] = field(default_factory=list)
    # The branch conflicts with its base: the fix run resolves the merge the host started.
    conflict: bool = False
    # A fix after a merge: the merged pull request whose merge commit failed failed_checks.
    merged_pr: str = ""
    # An already_done check: what the run that changed nothing said, which the check tests.
    answer: str = ""
    # A review after the first: the round before's findings and summary, which this round judges first.
    previous_findings: list[dict[str, Any]] = field(default_factory=list)
    previous_summary: str = ""
    # A review: the code host's checks that passed at the reviewed commit, which the reviewer does not rerun.
    passed_checks: list[str] = field(default_factory=list)
    # The pull request under review, whose description the review prompt shows as it stands on the code host.
    pr_url: str = ""
    # A review: the repo's standing checks that fail on the base branch too (run_service/base_checks.py).
    base_failing: list[str] = field(default_factory=list)
    # The task, whose earlier rounds a fix run is told of (run_service/earlier_rounds.py). Empty from a workflow
    # from before it, and for a run outside the Task API.
    task_id: str = ""


@dataclass
class ReviewPolicy:
    """The task policy's review rules, with each reviewer pair resolved against the active harness profiles."""

    reviewers: list[Candidate]
    max_rounds: int
    # Reviewer pairs that could not be resolved, and why: shown when no reviewer is left.
    unresolved: list[str] = field(default_factory=list)
    # How long a merge waits for the base's own checks to pass before it gives up; 0: it does not wait.
    merge_wait_minutes: int = 0
    # How long a review that asks for changes waits for an operator to dismiss findings before its fix run
    # starts; 0: the fix run starts at once.
    hold_minutes: int = 0


@dataclass
class CommentRequest:
    """A comment for the task's pull request, such as which findings an operator dismissed."""

    repo: str
    pr_url: str
    body: str
    # The task the comment is for, so the writing pass on it is recorded on it.
    task_id: str = ""


@dataclass
class BaseHealthRequest:
    repo: str
    base: str


@dataclass
class BaseHealth:
    """The checks on a base branch's newest commit: healthy (all passed, or it runs none), running, or failed,
    with the commit and the checks that are running or failed."""

    state: str
    sha: str = ""
    checks: list[str] = field(default_factory=list)


@dataclass
class SecurityRequest:
    """A change another model is to review for its security: a workflow change by its digest (subject), or,
    with pr_url, the pull request at head_sha."""

    task_id: str
    goal_id: str
    repo: str
    title: str
    description: str
    subject: str = ""
    pr_url: str = ""
    head_sha: str = ""


@dataclass
class SecurityResult:
    """asked: the goal's level leaves the change to the review, so no person is asked. With prompt, a review
    run is needed, and its verdict is kept for subject. why: there can be no verdict, which is no pass."""

    asked: bool
    passed: bool = False
    summary: str = ""
    findings: list[dict[str, Any]] = field(default_factory=list)
    why: str = ""
    subject: str = ""
    prompt: str = ""
    # For a change that did not pass: whether the task had a fix run left for it, now taken
    # (security_review.take_fix). False: it is a person's to decide. None on a result from before this was kept.
    fix: bool | None = None
    # With why: the cause the review's last run stopped on, as data the task's record keeps (failures.RECORDS_CAUSE).
    # "" when nothing names one, for a cause that speaks of the task's own work (failures.reviewer_cause), and on a
    # result from before this was kept.
    cause: str = ""


@dataclass
class SecurityVerdict:
    """A security review run's verdict (submit_review's), to keep for exactly the subject its prompt showed."""

    task_id: str
    goal_id: str
    subject: str
    reviewer: str
    run_id: str
    review: dict[str, Any]


# How the reason starts of a merge that waits for the base branch's own checks. The task then holds no place, and
# the Task Manager sees the merge through once they pass, whoever asked for it.
WAITS_FOR_BASE = "its merge waits for the default branch"


@dataclass
class BaseRepairRequest:
    """The base branch a task is about to merge into. issue: the task's own issue, since the task that repairs
    the base merges while the base still fails."""

    repo: str
    base: str
    task_id: str = ""
    goal_id: str = ""
    issue: str = ""


@dataclass
class BaseRepair:
    """How the base stands for a merge: healthy, running, rerunning or failed (base_repair.py), with the commit
    and its checks. wait_minutes: how long a merge waits for them before its task gives up its place."""

    state: str
    sha: str = ""
    checks: list[str] = field(default_factory=list)
    wait_minutes: int = 0


@dataclass
class PostReviewRequest:
    task_id: str
    repo: str
    pr_url: str
    head_sha: str
    reviewer: str
    review: dict[str, Any]
    round_no: int
    # The findings (by index) on code the last review passed and no fix touched since: posted as follow-ups,
    # which do not hold the merge.
    follow_ups: list[int] = field(default_factory=list)


@dataclass
class FollowUpsRequest:
    """A review's findings, to tell the new ones on code an earlier review already passed from the rest."""

    repo: str
    # The head the round before reviewed, and the head this round reviewed.
    since: str
    head_sha: str
    findings: list[dict[str, Any]]
    # The round before's findings: one this round raises again holds the merge wherever it is.
    previous: list[dict[str, Any]] = field(default_factory=list)


@dataclass
class MergeRequest:
    task_id: str
    repo: str
    pr_url: str
    branch: str
    base: str
    # The reviewed head commit: GitHub merges only if the pull request's head is still this commit.
    head_sha: str
    # What kind of change the merge is, for a version worked out from history: fix, feature, none, or "" to
    # leave the merge commit's message as the code host writes it.
    kind: str = ""
    # The merge was asked for, by an operator or by the supervisor seeing an auto-merge goal's merge through:
    # the goal's auto_merge is not asked again.
    asked_for: bool = False
    # An operator asked for it. Only that lifts the hold on a pull request that changes a path only an operator
    # merges (activities.OPERATOR_MERGE_PATHS), or a security review's pass at Assertive and YOLO: the
    # supervisor's merge never does.
    by_operator: bool = False
    # The task's goal, whose level says whether a security review may stand in for the operator.
    goal_id: str = ""


@dataclass
class BaseRequest:
    """Bring the base's newest commits into the pull request's branch before its next review."""

    task_id: str
    repo: str
    pr_url: str
    base: str
    head_sha: str


@dataclass
class MergeResult:
    """merged, head_changed (a commit landed after the review), conflict, blocked (GitHub refused), insecure
    (a security review did not pass it) or unchecked (that review gave no verdict). Neither of those merges."""

    state: str
    merge_sha: str = ""
    # The pull request's head now: a new commit when the state is head_changed.
    head_sha: str = ""
    detail: str = ""
    # With head_changed: the pull request's own diff against its base is what it was at the reviewed head,
    # as when the base was brought in and touched none of its files. The clean review still stands.
    same_diff: bool = False
    # With head_changed after the base was brought in: the pull request's files whose change the base moved, so
    # it is reviewed again. Empty when same_diff, or when the head changed some other way.
    moved: list[str] = field(default_factory=list)
    # With insecure: what a security review found in the pull request, for a fix run.
    findings: list[dict] = field(default_factory=list)
    # With blocked: how the head's checks stood against what the base requires when GitHub refused the merge
    # (base_failures.state_of): missing when a required check never started, pending while one still runs,
    # stopped when a check stopped before it finished and none failed that is the change's, inherited when every
    # failed check fails on the base too (base_failures.py). Empty when they could not be read. Data only: the
    # workflow words its reason from it, and old code reads a value it does not know as a rule not met.
    checks: str = ""
    # With checks missing: the required checks that have no run on the head.
    missing: list[str] = field(default_factory=list)
    # With checks stopped: the checks that stopped. Old code ignores it, and new code reads none from old code.
    stopped: list[str] = field(default_factory=list)


@dataclass
class OperatorMessage:
    """An operator's word to a running task: a message for its next turn, one for after it stops, or stop."""

    message_id: int
    text: str
    # next_turn, after_stop, or stop (end the run after the turn in progress, keeping its work).
    when: str


@dataclass
class DeliverRequest:
    run_id: str
    message: OperatorMessage
