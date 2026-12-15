"""Whether a task's failure was the task's or the system's, from the reason its workflow recorded.

A task fails for one of two kinds of reason. The work could not be done: the run changed nothing, hit its
turn limit, a setting is wrong, the review never came clean. Or the system let it down while the work was
fine: a worker restarted under it, a sandbox did not start, every model was unavailable, the code host did
not answer. The first kind needs a person. The second needs only another try, and nothing used to give it
one: a task that failed in an outage stayed failed after the outage ended.

The code that records a stop records its cause beside the reason: the type of the error an activity raised, the
reason a run ended, or the kind of stop the workflow decided (run_service/workflows.py, `cause` in a task's
`reason_facts`, else its `reason_kind`). `CAUSES` says what each cause comes to, and `of` reads a task by it. A
record with no cause in the table is read by its words (`from_words`), as every record was before causes were
recorded: one from before the change, one the earlier code writes while a deploy restarts the services, or a
cause the table does not know yet. Only such a record is sent to the model that reads failures (diagnose.py).

Every kind a run ends with is in one of three places. A stop that means the same for every record is a row of
`CAUSES`. A stop that says where a run stopped, while the real cause differs from record to record, records that
cause as its `cause` fact and has no row (`RECORDS_CAUSE`). An ending that is no stop is in `NOT_STOPS`.
tests/supervisor/test_every_ending.py reads the run workflow to hold every kind it writes to that.

`kind` reads the recorded reason and answers transient or permanent. It answers transient only for the
errors named here, each one a failure of the control plane or of something it depends on; anything it does
not recognize is permanent, so an unknown failure waits for a person rather than being run again and again.

Two more readings tell the kinds of system failure apart, since they are handled differently. `outside` names
the outside system the reason points to (meta_harness/outside.py): while that system is down the task waits for
it, asks nobody and is not retried into it. `permission` names what only a person can give (a GitHub
connection, a model key, the GitHub App's access): no model and no retry supplies it, so the person is asked
for it at every level of autonomy.

Each reading also says what lifts the failure (`lift`): a new run, a wait for what Muxxy watches, or a person's step.
The moves a person is offered and the needs list both take a failed task's action from it, never from its status
alone, so Retry is offered only when a new run can pass now.

Whose a failure is also says where a retry starts (`goes_on`). After a failure that was not the work's, every retry
goes on from the work the last run kept: the Task Manager's, after Muxxy's own failure or an outside system that came
back, and a person's. After the work's own failure, a retry starts from the base.
"""

import re
import dataclasses
from collections.abc import Collection, Iterable
from dataclasses import dataclass
from typing import Any, ClassVar, Protocol, TypeVar

from meta_harness.check_endings import CANCELED, FAILED, PASSED, REPLACED, TIME_LIMIT


TRANSIENT = "transient"
PERMANENT = "permanent"

# Each names a way the system, not the task, failed. They are the error types and end reasons the run service
# records (run_service/workflows.py, activities.py), and the words of the code host's and Temporal's errors.
_TRANSIENT = re.compile(
    "|".join(
        [
            # The worker stopped under the run: a deploy restarts it on every merge.
            r"WorkerShutdown",
            r"worker shutdown",
            # The per-run sandbox, the harness server in it, or the HTTP Gateway did not answer.
            r"SandboxUnavailable",
            r"HarnessUnavailable",
            r"GatewayUnavailable",
            r"PlannerUnavailable",
            r"BudgetUnavailable",
            # A run that ended on the model provider's, the harness's or the server's error.
            r"\((?:model_error|harness_error|server_shutdown)\)",
            r"every candidate failed",
            r"none of the \d+ attempts finished",
            # An activity that timed out or lost its heartbeat, which a restart or an outage does.
            r"TimeoutError",
            r"heartbeat timeout",
            r"activity (?:task )?timed out",
            # The code host or another service answering 5xx, limiting the rate, or not answering.
            r"answered 5\d\d",
            r"\b50[0234]\b.*(?:GitHub|Gateway|code host)",
            r"(?:GitHub|code host).*\b50[0234]\b",
            r"rate limit",
            r"is unreachable",
            r"Connection (?:refused|reset)",
            r"timed out",
        ]
    ),
    re.IGNORECASE,
)
# A reason that names one of these is the task's own, whatever else it says: retrying spends and changes nothing.
_PERMANENT = re.compile(
    "|".join(
        [
            r"HarnessConfigError",
            r"ImageMissing",
            r"spend limit",
            r"\((?:max_turns|turn_limit|max_minutes|time_limit|spend_limit)\)",
            r"pi changed nothing",
            r"fix rounds",
            # The code host refuses a workflow file pushed by the App, every time.
            r"may not change a workflow file",
            r"nobody approved its change",
            r"too long for a person to approve",
            r"nobody to ask, so nothing was pushed",
            r"without `workflows` permission",
        ]
    ),
    re.IGNORECASE,
)


# A review loop that ended with its review clean and only a conflict with its base in the way, which the
# workflow records as "review round N ... came back clean ..., but the pull request conflicts with its base".
_CLEAN_BLOCKED = re.compile(r"came back clean.*conflicts with its base", re.IGNORECASE | re.DOTALL)


# A run that stopped at its harness profile's turn or time limit before it finished: the work was larger than one
# run, which a stronger model does not change once the strongest has tried.
_OUT_OF_RUN = re.compile(r"\((?:max_turns|turn_limit|max_minutes|time_limit)\)", re.IGNORECASE)


# A merge the code host refused only because a required check on the head had not finished: the merge was asked
# for a moment too early, usually just after the base was brought in and the checks started over.
# The workflow's own words for it (run_service/workflows.py, _refused) come second, and the words for required
# checks that never started third: the Task Manager judges those by its own read of the checks.
_CHECK_RUNNING = re.compile(
    r"Required status check .{0,200}? is (?:in progress|expected|queued|pending)"
    r"|once its required checks finish"
    r"|once GitHub runs its required checks",
    re.IGNORECASE,
)


# A run the worker's own restart interrupted: a deploy restarts the worker on every merge.
_RESTART = re.compile(r"WorkerShutdown|worker shutdown", re.IGNORECASE)


# What only a person can give, by the words of the failure that lacked it (acting.py, github_app.py,
# run_service/activities.py NoModelKey, planner/user_keys_api.py).
PERMISSIONS = ("github_connection", "model_key", "github_app", "sandbox")
_PERMISSION: tuple[tuple[str, re.Pattern[str]], ...] = (
    (
        "github_connection",
        re.compile(
            r"no longer accepts .{0,120}?connection|no working GitHub connection|Connect GitHub again"
            r"|has not connected GitHub",
            re.IGNORECASE,
        ),
    ),
    ("model_key", re.compile(r"NoModelKey|has set no model key|Add a model key|NoKeys", re.IGNORECASE)),
    # The agent's blocked tool ended the run (run_service/workflows.py: "run N ended blocked: ...").
    ("sandbox", re.compile(r"\bended blocked: ")),
    (
        "github_app",
        re.compile(
            r"no GitHub App for|cannot read the GitHub App key|GitHub App .{0,80}?is not installed"
            r"|Resource not accessible by integration|installation .{0,80}?(?:not found|suspended)"
            r"|/installation answered 40[34]",
            re.IGNORECASE,
        ),
    ),
)


# A run the agent ended with its needs_work tool: the work needs a change that is not on the base branch yet, such
# as another task's change that has not merged (run_service/workflows.py: "run N needs work that is not on the base
# branch yet: ..."). The agent's words after it are its own, and decide nothing.
_UNMERGED = re.compile(r"\bneeds work that is not on the base branch yet\b")


# What a cause comes to. retry_free: Muxxy's own restart stopped the task, so another try is none of its tries.
# retry: the system let it down, and another try is one of its tries. wait: the task waits for what it names: an
# outside system (`system`), while that system is down, or a change that has not merged yet (`unmerged`). ask: only
# a person can give what it lacked (`permission`). none: the stop was the task's own.
DECISIONS = ("retry_free", "retry", "wait", "ask", "none")

# What lifts a cause (Cause.lift, Read.lift), which the moves a person is offered (moves.ranked) and the needs list
# (planner/actions.py) both read. RUN: a new run can pass now, so Retry is the move. WAIT: Muxxy waits for what it
# watches, the outside system or the unmerged change the cause names, or the repo's time limit for a check, and asks
# nobody; once that system is back, that change has merged or the default branch changed a workflow file, a new run
# can pass. PERSON: only a person's step lifts it, and no button does that step,
# such as fixing a setting or raising a spend limit: the task's page says it. Any other value is the move whose
# button does a person's step (moves.MOVES), such as editing the issue or adding a model key, after which a new run
# can pass.
RUN = "retry"
WAIT = "wait"
PERSON = "person"
# The move that gives what only a person can give (PERMISSIONS): the first move of its situation (moves.ranked).
PERMISSION_LIFTS = {
    "github_connection": "reconnect_github",
    "model_key": "add_model_key",
    "github_app": "install_app",
    "sandbox": "edit_issue",
}


@dataclass(frozen=True)
class Cause:
    """What one recorded cause comes to: the decision, and what a page says of it."""

    decision: str
    # The diagnosis kind supervisor/explain.py writes for it; empty where the words still choose it.
    diagnosis: str = ""
    # The outside system a `wait` names (meta_harness/outside.py).
    system: str = ""
    # A `wait` for a change the run needs that is not on the base branch yet, such as another task's.
    unmerged: bool = False
    # What only a person gives, for an `ask` (PERMISSIONS).
    permission: str = ""
    # The run stopped at its turn or time limit before it finished.
    out_of_run: bool = False
    # The review ended clean, and only a conflict with the base kept the merge.
    clean_blocked: bool = False
    # What lifts it: RUN, WAIT, PERSON or a person's move (moves.MOVES).
    lift: str = RUN
    # The stop counted a run's whole spend limit, since no one learned what the run spent. Every send-back of the
    # Task Manager's carries what the task spent (remedies/drive.py), the guess with it, so its next run would stop
    # for budget: the Task Manager sends it back on no model. A person's Retry gives the task its limit again.
    guessed: bool = False
    # The run's own work ended it before it made the change: it ran out of turns or time, or changed nothing. A person's
    # step lifts it, and a stronger model may get past it first (stronger_serves).
    stronger_helps: bool = False


CAUSES: dict[str, Cause] = {
    # --- the type of the error an activity raised ---
    "WorkerShutdown": Cause("retry_free", "infrastructure", lift=RUN),
    # An activity that timed out or lost its heartbeat: Muxxy's side, never the run's turn or time limit.
    "TimeoutError": Cause("retry", "infrastructure", lift=RUN),
    "SandboxUnavailable": Cause("wait", "infrastructure", system="sandbox_host", lift=WAIT),
    "HarnessUnavailable": Cause("wait", "infrastructure", system="sandbox_host", lift=WAIT),
    "ServiceLost": Cause("wait", "infrastructure", system="sandbox_host", lift=WAIT),
    # A run stopped for its disk use: a stronger model or a retry writes as much, so nothing is tried again. The
    # issue is changed to need less.
    "DiskLimit": Cause("none", lift="edit_issue"),
    "GatewayUnavailable": Cause("wait", "infrastructure", system="model_gateway", lift=WAIT),
    "PlannerUnavailable": Cause("retry", lift=RUN),
    "BudgetUnavailable": Cause("retry", lift=RUN),
    "NoModelKey": Cause("ask", permission="model_key", lift=PERMISSION_LIFTS["model_key"]),
    # A person fixes the setting, then retries: a profile's tier or model, or an image the machine lacks.
    "HarnessConfigError": Cause("none", "config", lift=PERSON),
    "ImageMissing": Cause("none", "config", lift=PERSON),
    # --- the reason a run ended (the harness server's end_reason) ---
    # Muxxy tries a stronger model and a split first. After those, a person makes the issue smaller.
    "max_turns": Cause("none", "limit", out_of_run=True, lift="edit_issue", stronger_helps=True),
    "turn_limit": Cause("none", "limit", out_of_run=True, lift="edit_issue", stronger_helps=True),
    "max_minutes": Cause("none", "limit", out_of_run=True, lift="edit_issue", stronger_helps=True),
    "time_limit": Cause("none", "limit", out_of_run=True, lift="edit_issue", stronger_helps=True),
    # A new run with the same limit stops at it again: a person raises the limit.
    "spend_limit": Cause("none", "spend_limit", lift=PERSON),
    "model_error": Cause("wait", "model", system="model_provider", lift=WAIT),
    "harness_error": Cause("wait", "infrastructure", system="sandbox_host", lift=WAIT),
    "server_shutdown": Cause("wait", "infrastructure", system="sandbox_host", lift=WAIT),
    # --- the kind of stop the workflow decided (said.py KINDS) ---
    "every_candidate_failed": Cause("wait", "model", system="model_provider", lift=WAIT),
    "no_attempt_finished": Cause("wait", "model", system="model_provider", lift=WAIT),
    # A run failed and its cleanup failed too, so it counts its whole spend limit (run_service/workflows.py
    # _unclosed_end). A person retries it, and Muxxy does not: its retry would start into a limit the guess used up.
    "run_cleanup_failed": Cause("none", "infrastructure", lift=PERSON, guessed=True),
    # A person says in the issue what to change, and a new run can make the change. Muxxy tries a stronger model first.
    "nothing_changed": Cause("none", "no_change", lift="edit_issue", stronger_helps=True),
    # The model's replies hit the output limit before it made the change. Another try may do the same, so Muxxy
    # does not retry it by itself, but a new run a person starts can pass.
    "cut_off": Cause("none", "cut_off", lift=RUN),
    # The agent's blocked tool ended the run: the sandbox, its profile or a missing permission stopped the work.
    # A stronger model or a split meets the same wall, so a person is asked at every level of autonomy.
    "sandbox_blocked": Cause("ask", permission="sandbox", lift=PERMISSION_LIFTS["sandbox"]),
    # The agent's needs_work tool ended the run: the work needs a change that has not merged yet. A new run stops the
    # same way until it merges, and a person has nothing to give, so Muxxy waits for it and asks nobody.
    "needs_work": Cause("wait", unmerged=True, lift=WAIT),
    "spend_limit_used": Cause("none", "spend_limit", lift=PERSON),
    # The goal had no budget left for the task's runs, and no one raised it within the hold, or an operator ended the
    # hold: only a person raising the goal's budget lifts it.
    "goal_budget_ended": Cause("none", lift=PERSON),
    # A security review did not pass the task's change to a workflow file, so nothing was pushed: a new run writes the
    # change again.
    "workflow_change_insecure": Cause("none", lift=RUN),
    # Nobody approved the task's change to a workflow file within a day: a retry asks again.
    "workflow_change_not_approved": Cause("none", lift=RUN),
    # The merge commit's checks did not finish, or failed with no output a fix run could act on: GitHub Actions'.
    "merge_checks_pending": Cause("wait", system="github_actions", lift=WAIT),
    "merge_checks_no_output": Cause("wait", system="github_actions", lift=WAIT),
    # A check failed on the merge commit, and its fix changed nothing or used the fix rounds.
    "merge_checks_fix_nothing": Cause("none", lift=RUN),
    "merge_checks_rounds_used": Cause("none", lift=RUN),
    # Or found the task's spend limit used: a new run with the same limit stops at it again, so a person raises it.
    "merge_checks_spend_used": Cause("none", "spend_limit", lift=PERSON),
    # Another set of fix rounds can settle the review.
    "fix_rounds_used": Cause("none", "fix_rounds", lift=RUN),
    # A security review did not pass the pull request, and no fix round was left for it.
    "insecure_no_round": Cause("none", "fix_rounds", lift=RUN),
    # The conflict fix runs did not resolve the pull request's conflict with its base. One that kept a clean review from
    # merging records clean_conflict_no_round as its cause (run_service/workflows.py _conflict_cause).
    "conflict_unresolved": Cause("none", lift=RUN),
    # A fix round changed nothing, so the review's findings stand.
    "fix_changed_nothing": Cause("none", lift=RUN),
    # A fix round asked only for failed checks changed nothing, and those checks failed the same way when run once more
    # at the same commit (run_service/workflows.py _review_loop). No review found anything. A fix run that finds
    # nothing to change has usually found that the check fails for a reason outside the change, so its answer says
    # why. A stronger model tries once, then a person decides with that answer, and nothing starts the task over
    # (KEEPS_WORK).
    "checks_still_fail": Cause("none", lift="retry_stronger"),
    # The task's spend limit was used before its next fix round: a new run with the same limit stops at it again.
    "fix_spend_used": Cause("none", "spend_limit", lift=PERSON),
    "clean_conflict_no_round": Cause("none", "clean_conflict", clean_blocked=True, lift="resolve_and_merge"),
    # --- a pull request's check that stopped, where no failure was the work's (of_check, CHECK_CAUSES) ---
    # supervisor/explain.py words each from its cause and facts, so none names a diagnosis its words choose.
    # It stopped while GitHub Actions was down, or failed then with its run again still due (of_check): the task waits
    # for Actions, and goes back to its review once it is back, whose wait runs the check again.
    "checks_stopped_outside": Cause("wait", system="github_actions", lift=WAIT),
    # It stopped again at a time limit under twice its usual time: the limit is the repo's. The task waits for it,
    # and the Task Manager sends it back once the default branch changes a workflow file (supervisor/rules.py
    # _limit_low). What needs the operator lists the repo's limit once (planner/check_limits.py), not the task.
    "check_limit_low": Cause("none", lift=WAIT),
    # It stopped again at its time limit, with no usual time to judge it by: a person's retry starts it again.
    "check_limit_unknown": Cause("none", lift=RUN),
    # It stopped again for a reason of the code host's, such as a cancel or a lost runner: a person's retry starts
    # it again.
    "check_stopped": Cause("none", lift=RUN),
    # GitHub refused the merge of a reviewed pull request while a check on its head had stopped (run_service/
    # workflows.py _merge). The task is ready again, and the Task Manager sends it back through its review loop, whose
    # wait starts the check again (supervisor/rules.py _stopped_check). A person's retry does the same.
    "merge_refused_check_stopped": Cause("none", lift=RUN),
    # --- a review or security review run that gave no verdict, for a reason of its own (reviewer_cause) ---
    # The reviewer is not the task's work: its turn or time limit, a full disk or a reply cut off says nothing of the
    # change, so no issue is split or edited for it. A new review can pass, so Muxxy retries it as it retries a run
    # that timed out: a review loop goes back to review, and a failed task runs again, each one of the task's tries,
    # with the retry waits (supervisor/rules.py). Once those are used, a person is asked, with Retry first.
    "reviewer_limit": Cause("retry", "no_verdict", lift=RUN),
    "reviewer_disk_limit": Cause("retry", "no_verdict", lift=RUN),
    "reviewer_cut_off": Cause("retry", "no_verdict", lift=RUN),
    # Its run finished and gave no verdict.
    "reviewer_no_verdict": Cause("retry", "no_verdict", lift=RUN),
}

# The cause a run records when it got no grant to start with: the task's spend limit is used.
NO_GRANT = "spend_limit_used"
# The cause a run records when its goal had no budget left for it, and the hold for more ended.
GOAL_BUDGET_ENDED = "goal_budget_ended"
# The causes only a person lifts: a spend limit or a goal's budget that is used, a setting. A new run stops the same
# way until they act, so the Task Manager starts none for a task stopped on one, on any model (supervisor/rules.py).
PERSON_LIFTS = tuple(name for name, cause in CAUSES.items() if cause.lift == PERSON)


def stronger_serves(cause: str) -> bool:
    """Whether the Task Manager may send a stronger model for a failed task that stopped on this cause
    (supervisor/rules.py _failed). A model is sent only a failure that is the work's: a cause a new run or a stronger
    model lifts, and the work's own end that a stronger model may get past (Cause.stronger_helps). A cause only a person
    lifts, a wait, what only a person gives, a full disk and a conflict to resolve get none, since a stronger model
    stops the same way. A cause the table lacks is decided as before causes were recorded, so it may have one."""
    found = CAUSES.get(cause)
    return found is None or found.lift in (RUN, "retry_stronger") or found.stronger_helps


# The ends of a run that speak of the task's own work: it ran out of room (out_of_run, which splits an issue as too
# large for one run), it filled its disk (the issue must need less), or its reply was cut off before the change. A
# review or security review run is not that work, so its stop records the reviewer's own cause for each
# (reviewer_cause).
WORK_ENDS = (*(name for name, cause in CAUSES.items() if cause.out_of_run), "DiskLimit", "cut_off")
# A reviewer's end, as the cause its stop records: each end that speaks of the task's own work, and a run that finished
# with no verdict ("completed", the harness's end reason for a run that ended on its own).
REVIEWER_CAUSES = {
    **{end: "reviewer_limit" for end in WORK_ENDS if CAUSES[end].out_of_run},
    "DiskLimit": "reviewer_disk_limit",
    "cut_off": "reviewer_cut_off",
    "completed": "reviewer_no_verdict",
}
# Those causes, once each.
REVIEWER_STOPS = tuple(dict.fromkeys(REVIEWER_CAUSES.values()))

# The kinds a review loop stops at in a fix round for a review's findings, each its own cause: its fix rounds were
# used, a security review refused the change with no fix round left, or a fix round changed nothing. A fix round whose
# run did not finish (fix_unfinished) records the run's own end as its cause instead, and a merge commit's fix whose
# loop stopped at any of them records the same cause (wrapped_cause).
FINDINGS = ("fix_rounds_used", "insecure_no_round", "fix_changed_nothing")

# The stops that say where a run stopped while the real cause differs from record to record, such as a fix run that
# did not finish: on its turn limit, on the model provider's error or for want of a grant. Each records that cause as
# its `cause` fact (run_service/workflows.py): the type of the error its run raised, the run's end reason, NO_GRANT,
# or the cause an inner review loop ended on. None has a row of its own, since a fixed row cannot be right for every
# record, and a wrong one can send a task into a run it cannot pay for. cause_of reads the fact. A record without
# one, or with one the table lacks, is read by its words, and then by the model (diagnose.py).
RECORDS_CAUSE = (
    # An error the workflow did not decide itself, by its type (run_service/workflows.py _error_kind).
    "run_error",
    "run_code_host_error",
    "run_no_model_key",
    "run_config_error",
    "run_system_down",
    "run_disk_limit",
    # A run that ended for good, by its end reason or its error's type.
    "run_ended_for_good",
    # A review loop an error stopped, by the error's type.
    "review_loop_stopped",
    # A fix or review run that did not finish or gave no verdict, by its run's end. A review run's end that speaks of
    # the task's own work records the reviewer's own cause instead (reviewer_cause).
    "fix_unfinished",
    "merge_checks_fix_unfinished",
    "review_no_verdict",
    "security_no_verdict",
    "workflow_change_no_verdict",
    # A fix for checks that failed after the merge that did not merge, by the cause its own review loop ended on.
    "merge_fix_unresolved",
)

# The endings a run records that are no stop (run_service/workflows.py): nothing stopped the work, so no cause is read
# for them.
NOT_STOPS = (
    # Parked as ready: the pull request waits for its merge, by a person or by the Task Manager.
    "unreviewed",
    "base_pending",
    "base_failing",
    "ready_off_hours",
    "ready_for_merge",
    "ready_no_goal",
    "security_refused",
    "held_for_operator",
    "merge_refused_by_github",
    # Closed: the work merged or was done already, the run had nothing more to do, or the issue waits for a person.
    "smoke_finished",
    "planned",
    "needs_person",
    "already_done",
    "merged_before",
    "merged",
    "run_finished",
    "pull_merged_outside",
    # Canceled: a person canceled the task, or closed its pull request without merging.
    "run_canceled",
    "pull_closed_outside",
)


# What held an issue, recorded as `held_kind` on its link beside the reason (planner/sweep.py, planner/store.py).
HOLDS = (
    "reread", "no_repo", "outsider", "access", "outside", "copy", "after_plan", "size", "gaps", "split", "by_plan",
    # Work only a person can do, which the plan left for them (planner/person_steps.py).
    "person",
)  # fmt: skip
# The words each hold's reason starts with, for a link held before its kind was recorded. Two are found anywhere in
# the reason: a hold for workflow access starts with the files, and one for an edit with the author's name.
_HELD_STARTS = (
    ("sized large", "size"),
    ("the goal is strict", "gaps"),
    ("opened by", "outsider"),
    ("it names none of the goal's repos", "no_repo"),
    ("it is the same work as", "copy"),
    ("it joined the goal after", "after_plan"),
    ("split into", "split"),
    ("the plan split it", "by_plan"),
    ("Needs a person:", "person"),
)
_HELD_WITHIN = (("Muxxy may not change a workflow file", "access"), ("changed it after an operator read it", "reread"))
# The task's own kinds (said.py KINDS) that each say one thing a page or a rule reads, and the words that said it
# before kinds were recorded (run_service/shared.py NO_REVIEWER, run_service/activities.py HELD_FOR_OPERATOR,
# run_service/shared.py ALREADY_DONE_REASON).
_SAID = {
    "unreviewed": ("unreviewed", "the pull request has no reviewer", "start"),
    "held_for_operator": ("held_for_operator", "held for an operator", "within"),
    "already_done": ("already_done", "the work is already on the base branch: ", "start"),
    "waits_for_base": ("base_failing", "its merge waits for the default branch", "within"),
}
# The kinds a task records while its merge waits for the default branch's checks.
BASE_KINDS = ("base_failing", "base_pending")


# The diagnosis a failure's words name (supervisor/explain.py writes each), checked in order: the first that matches
# wins. Read only for a record with no cause the table knows (CAUSES), in from_words.
DIAGNOSES: tuple[tuple[str, re.Pattern[str]], ...] = (
    (
        "grant_spend_limit",
        re.compile(r"refused the run grant \(422\).*spend_limit_usd.*'input': '([0-9.]+)'", re.DOTALL),
    ),
    ("grant_refused", re.compile(r"refused the run grant \((\d+)\)")),
    ("config", re.compile(r"HarnessConfigError|ImageMissing")),
    ("spend_limit", re.compile(r"spent its (\$[0-9.,]+) spend limit|spend_limit")),
    ("cut_off", re.compile(r"\(cut_off\)")),
    ("no_change", re.compile(r"pi changed nothing")),
    (
        "limit",
        re.compile(r"\((turn_limit|time_limit|max_turns|max_minutes|timeout)\)|timed out", re.IGNORECASE),
    ),
    ("model", re.compile(r"every candidate failed|model_error|none of the \d+ attempts finished")),
    # A lost heartbeat or an activity's timeout (TimeoutError) is Muxxy's side, never the run's limit.
    (
        "infrastructure",
        re.compile(r"harness_error|server_shutdown|sandbox|worker|container|TimeoutError|heartbeat", re.IGNORECASE),
    ),
    ("clean_conflict", re.compile(r"came back clean.*conflicts with its base", re.DOTALL)),
    ("fix_rounds", re.compile(r"used its (\d+) fix rounds")),
    ("no_verdict", re.compile(r"got no verdict|the review loop stopped")),
)
# What lifts a failure the task's own work caused, by the diagnosis its words name, for a record with no cause the
# table knows (as CAUSES says it for the causes that name each diagnosis). A diagnosis not here is lifted by a new
# run, and so is a failure no rule reads: nothing says a new run cannot pass.
DIAGNOSIS_LIFTS = {
    "grant_refused": PERSON,
    "config": PERSON,
    "spend_limit": PERSON,
    "no_change": "edit_issue",
    "limit": "edit_issue",
    "clean_conflict": "resolve_and_merge",
}
# What a second model found missing after a run changed nothing, and an issue refused for having no checks.
_MISSING = re.compile(r"the base branch does not have the work yet: (.+)$", re.DOTALL)
_NO_CHECKS = re.compile(r"no ## Acceptance checks")


@dataclass(frozen=True)
class Read:
    """What a task's failure comes to, by its recorded cause or by its reason's words."""

    # transient or permanent.
    kind: str
    # Whether the rules could tell: False sends the reason to a model once (diagnose.py).
    known: bool = True
    # Muxxy's own worker restarted under the task: a retry after it is none of the task's tries.
    restart: bool = False
    # What only a person can give that the failure lacked (PERMISSIONS), or None.
    permission: str | None = None
    # The id of the outside system the failure names (meta_harness/outside.py), or None.
    outside: str | None = None
    # The run needs a change that is not on the base branch yet: Muxxy waits for it to merge (Cause.unmerged).
    unmerged: bool = False
    out_of_run: bool = False
    clean_blocked: bool = False
    # The merge was refused because a required check was still running.
    merge_waits_on_checks: bool = False
    # The diagnosis kind the cause names (supervisor/explain.py), or empty.
    diagnosis: str = ""
    # The cause the record named, when the table knows it.
    cause: str = ""
    # No model could review the pull request (said.py `unreviewed`).
    unreviewed: bool = False
    # The merge was held for an operator, for files that run with Muxxy's own access (`held_for_operator`).
    held_for_operator: bool = False
    # A security review refused the pull request after the one fix run a refusal gets (`security_refused`): a
    # person decides, and nothing sends the task back.
    security_refused: bool = False
    # The default branch already had the work (`already_done`).
    already_done: bool = False
    # The merge waits for the default branch's checks, read from words (`waits_for_base` reads a kind first).
    waits_for_base: bool = False
    # What held an issue (HOLDS), read from a link's held reason; empty for none.
    hold: str = ""
    # What the words carried for the diagnosis: an amount, a status, a count (explain.py reads them).
    found: tuple[str | None, ...] = ()
    # What a second model found missing after a run changed nothing.
    missing: str = ""
    # The issue was refused for having no acceptance checks.
    no_checks: bool = False
    # What lifts the failure: RUN, WAIT, PERSON or a person's move (Cause.lift).
    lift: str = RUN
    # The stop counted a run's whole spend limit, so the Task Manager sends it back on no model (Cause.guessed).
    guessed: bool = False


def cause_of(reason_kind: str | None, facts: dict[str, Any] | None) -> str:
    """The cause a record names that the table knows: its `cause` fact, else its kind. Empty for neither."""
    for name in (str((facts or {}).get("cause") or ""), str(reason_kind or "")):
        if name in CAUSES:
            return name
    return ""


def wrapped_cause(reason_kind: str, facts: dict[str, Any]) -> str:
    """The cause a stop that wraps an inner review loop's end records (merge_fix_unresolved): the cause that loop ended
    on, its `cause` fact when the table knows it, else its kind. Not a check that stopped (CHECK_CAUSES): the Task
    Manager decides one by the check's own data (check_stop), which the wrapping record does not carry, so that record
    is read by its words."""
    cause = cause_of(reason_kind, facts) or reason_kind
    return "" if cause in CHECK_CAUSES else cause


def reviewer_cause(end: str) -> str:
    """The cause a review or security review run's end records for the stop it leads to (review_no_verdict,
    security_no_verdict, workflow_change_no_verdict). Such a run is not the task's own work, so an end that speaks of
    that work (WORK_ENDS), and a run that finished with no verdict, records the reviewer's own cause (REVIEWER_CAUSES),
    whose row says a new review can pass: no issue is split or edited for a reviewer's limit. Any other end, such as a
    system that stopped answering, a setting or the task's spend limit, says the same of a reviewer's run as of the
    task's own."""
    return REVIEWER_CAUSES.get(end, end)


def read(reason: str | None, reason_kind: str | None = None, facts: dict[str, Any] | None = None) -> Read:
    """What a failure comes to: by its recorded cause when the table knows it, else by its reason's words."""
    name = cause_of(reason_kind, facts)
    if not name:
        found = from_words(reason)
        if not reason_kind:
            return found
        return dataclasses.replace(
            found,
            unreviewed=reason_kind == _SAID["unreviewed"][0],
            held_for_operator=reason_kind == _SAID["held_for_operator"][0],
            security_refused=reason_kind == "security_refused",
            already_done=reason_kind == _SAID["already_done"][0],
        )
    cause = CAUSES[name]
    return Read(
        kind=TRANSIENT if cause.decision in ("retry_free", "retry", "wait") else PERMANENT,
        restart=cause.decision == "retry_free",
        permission=cause.permission or None,
        outside=cause.system or None,
        unmerged=cause.unmerged,
        out_of_run=cause.out_of_run,
        clean_blocked=cause.clean_blocked,
        diagnosis=cause.diagnosis,
        cause=name,
        lift=cause.lift,
        guessed=cause.guessed,
    )


def waits_for_base(task: dict[str, Any]) -> bool:
    """Whether the task's merge waits for the default branch's checks: by its recorded kind, and by its reason's
    words for a record from before kinds."""
    kind = task.get("reason_kind")
    return kind in BASE_KINDS if kind else from_words(task.get("status_reason")).waits_for_base


def of(task: dict[str, Any]) -> Read:
    """What a task's failure comes to, from its recorded reason, kind and facts."""
    return read(task.get("status_reason"), task.get("reason_kind"), task.get("reason_facts"))


# The `resume` of a task sent back after a failure that was not its work's (goes_on): its next workflow goes on from
# the work its last coding run kept, on the same model, rather than from the base (run_service/workflows.py).
GOES_ON = "go_on"


def goes_on(task: dict[str, Any]) -> bool:
    """Whether a retry of the task goes on from the work its last run kept: yes when it failed and the failure was
    not the work's. The system let the work down (a transient failure), so what the run did is still good, and a
    retry that started from the base would throw it away (first principle 3, progress is kept). No for a failure
    of the work, and for a run that needs a change not merged yet: that work was done on a base without it."""
    if task.get("status") != "failed":
        return False
    found = of(task)
    return found.kind == TRANSIENT and not found.unmerged


def lift_of(task: dict[str, Any], permission: str | None = None) -> str:
    """What lifts a stopped task's cause (Read.lift). permission: what only a person can give that a model's
    reading of the failure found, such as a missing model key: the move that gives it lifts the cause."""
    return PERMISSION_LIFTS[permission] if permission else of(task).lift


def from_words(reason: str | None) -> Read:
    """What a failure comes to by the words of its reason: the one place that matches a reason's words, for a
    record with no cause the table knows. Anything it does not recognize is permanent, so an unknown failure
    waits for a person rather than being run again and again."""
    text = reason or ""
    unmerged = _UNMERGED.search(text)
    if unmerged:
        # The agent's own words follow, naming the missing change: they decide nothing.
        text = text[: unmerged.end()]
    permission = next((name for name, pattern in _PERMISSION if pattern.search(text)), None)
    permanent = bool(_PERMANENT.search(text))
    outside = None
    if text and not permission:
        from meta_harness import outside as systems  # not at module level: of_run runs in the workflow sandbox

        found = systems.classify(text)
        if found is not None and ("(outside_system " in text or not permanent):
            outside = found.id
    transient = bool(_TRANSIENT.search(text))
    said = {
        flag: (text.startswith(words) if where == "start" else words in text)
        for flag, (_, words, where) in _SAID.items()
    }
    named = next(((kind, match) for kind, pattern in DIAGNOSES if (match := pattern.search(text))), None)
    missing = _MISSING.search(text)
    hold = next((kind for start, kind in _HELD_STARTS if text.startswith(start)), "")
    hold = hold or next((kind for words, kind in _HELD_WITHIN if words in text), "")
    if "(outside_system " in text:
        hold = "outside"
    if not text or permission:
        kind = PERMANENT
    elif outside or unmerged:
        kind = TRANSIENT
    elif permanent:
        kind = PERMANENT
    else:
        kind = TRANSIENT if transient else PERMANENT
    diagnosis = named[0] if named else ""
    if permission:
        lift = PERMISSION_LIFTS[permission]
    elif outside or unmerged:
        lift = WAIT
    else:
        lift = RUN if kind == TRANSIENT else DIAGNOSIS_LIFTS.get(diagnosis, RUN)
    return Read(
        kind=kind,
        lift=lift,
        known=bool(permission or outside or unmerged or permanent or transient),
        restart=bool(_RESTART.search(text)) and not permanent,
        permission=permission,
        outside=outside,
        unmerged=bool(unmerged),
        out_of_run=bool(_OUT_OF_RUN.search(text)),
        clean_blocked=bool(_CLEAN_BLOCKED.search(text)),
        merge_waits_on_checks=bool(_CHECK_RUNNING.search(text)),
        hold=hold,
        diagnosis=diagnosis,
        found=named[1].groups() if named else (),
        missing=missing[1].strip() if missing else "",
        no_checks=bool(_NO_CHECKS.search(text)),
        unreviewed=said["unreviewed"],
        held_for_operator=said["held_for_operator"],
        already_done=said["already_done"],
        waits_for_base=said["waits_for_base"],
    )


def hold_of(link: dict[str, Any]) -> str:
    """What holds an issue (HOLDS): its link's recorded `held_kind`, else read from its held reason's words.
    Empty when nothing holds it."""
    if not link.get("held_reason"):
        return ""
    return str(link.get("held_kind") or "") or from_words(link.get("held_reason")).hold


def system_of(link: dict[str, Any]) -> str:
    """The id of the outside system an issue's hold waits on (outside.py IDS): its link's recorded `held_system`,
    else read from the words of a hold recorded before that. Empty when it waits on none."""
    if hold_of(link) != "outside":
        return ""
    return str(link.get("held_system") or "") or (from_words(link.get("held_reason")).outside or "")


def kind(reason: str | None) -> str:
    """transient when the reason's words name a failure of the system, else permanent: for a reason with no
    record beside it, such as one a model is asked about (diagnose.py)."""
    return from_words(reason).kind


# --- One answer for a run's failure: whose it is and what the workflow does next (of_run). ---
# This part uses only the standard library, since the workflow imports this module inside the Temporal sandbox.
MUXXY = "muxxy"
PROVIDER = "provider"
WORK = "work"
TAKE_UP_AGAIN = "take_up_again"
NEXT_CANDIDATE = "next_candidate"
FINAL = "final"

# Error types an activity raised when Muxxy's side failed: the worker stopped, a timeout or lost heartbeat, or the
# sandbox, the harness server or the HTTP Gateway did not answer.
MUXXY_ERROR_TYPES = frozenset(
    {
        "WorkerShutdown",
        "TimeoutError",
        "SandboxUnavailable",
        "HarnessUnavailable",
        "GatewayUnavailable",
    }
)
# Error types on Muxxy's side that the same run cannot get past, so the next candidate starts with a sandbox of its
# own: a service the run was given (its database, the egress proxy) stopped under it and the run was stopped at once
# (run_service/activities.py _watch_services), or the candidate's harness profile names an image this machine does
# not have (run_service/sandbox.py ImageMissing), which another candidate's profile may have.
NEW_SANDBOX_ERROR_TYPES = frozenset({"ServiceLost", "ImageMissing"})
# Run end reasons that are Muxxy's: the harness or its server failed, not the model.
MUXXY_END_REASONS = frozenset({"harness_error", "server_shutdown"})
# Run end reasons that are the model provider's.
PROVIDER_END_REASONS = frozenset({"model_error"})
# Words of a detail that name the model provider's failure, for a record with no end reason.
_PROVIDER_WORDS = re.compile(r"model_error|every candidate failed|none of the \d+ attempts finished", re.IGNORECASE)


@dataclass(frozen=True)
class RunFailure:
    """What a run's failure comes to: whose it is, the next step, and the cause to log and show."""

    # MUXXY, PROVIDER or WORK.
    whose: str
    # TAKE_UP_AGAIN, NEXT_CANDIDATE or FINAL.
    step: str
    # The error type or end reason that decided it; the detail when neither was given.
    cause: str


def of_run(error_type: str, end_reason: str, detail: str) -> RunFailure:
    """Whose a run's failure is and what to do next, from the error type an activity raised, the reason the run
    ended and the detail. Muxxy's own failures take the run up again, whatever the model; the provider's move to
    the next candidate; a failure of the work ends the task, as the workflow does today."""
    if error_type in NEW_SANDBOX_ERROR_TYPES:
        return RunFailure(MUXXY, NEXT_CANDIDATE, error_type)
    if error_type in MUXXY_ERROR_TYPES:
        return RunFailure(MUXXY, TAKE_UP_AGAIN, error_type)
    if end_reason in MUXXY_END_REASONS:
        return RunFailure(MUXXY, TAKE_UP_AGAIN, end_reason)
    if end_reason in PROVIDER_END_REASONS or (not end_reason and _PROVIDER_WORDS.search(detail or "")):
        return RunFailure(PROVIDER, NEXT_CANDIDATE, end_reason or detail)
    return RunFailure(WORK, FINAL, error_type or end_reason or detail)


# --- One answer for a pull request's check that did not pass: whose it is and what comes next (of_check). ---
# The wait for a pull request's checks asks it (run_service/activities.py wait_checks), and the review loop acts on
# the answer (run_service/workflows.py). Standard library only, as of_run above, and check_endings.py, which is too.

# How a check ended and why a stopped one stopped are check_endings.py's words (CheckRun.ended, CheckRun.stop).

# Whose a check that did not pass is (CheckFailure.whose), beside WORK above: the base's, nobody's yet, nobody's at
# all (a newer commit holds it), an outside system's, or a setting's.
BASE = "base"
NOT_KNOWN = "not_known"
NOBODY = "nobody"
OUTSIDE = "outside"
SETTING = "setting"
# What comes next for it (CheckFailure.step).
# The base's repair has it, and the change goes on as if it passed (base_failures.py).
BASE_REPAIR = "base_repair"
# Its jobs run once more: its one re-run for the task.
RERUN = "rerun"
# A fix run, told what is known of it.
FIX_RUN = "fix_run"
# Nothing starts and nobody is asked: the newer commit's checks decide.
NOTHING = "nothing"
# The task waits for GitHub Actions.
WAIT_FOR_ACTIONS = "wait_for_actions"
# Its jobs start again: its start for this commit.
START_AGAIN = "start_again"
# The repo's time limit for it is too low: the task that raises it is the repo's (planner/check_limits.py).
LIMIT_TOO_LOW = "limit_too_low"
# A person is asked, with what is known.
ASK_PERSON = "ask_person"
# The causes a step records when it ends the task's review loop (CheckFailure.cause): each is in CAUSES.
CHECKS_STOPPED_OUTSIDE = "checks_stopped_outside"
CHECK_LIMIT_LOW = "check_limit_low"
CHECK_LIMIT_UNKNOWN = "check_limit_unknown"
CHECK_STOPPED = "check_stopped"
# In the order that decides for several checks at once, after any failure of the work's: an outage first, then a
# limit that is too low, then what a person is asked.
CHECK_CAUSES = (CHECKS_STOPPED_OUTSIDE, CHECK_LIMIT_LOW, CHECK_LIMIT_UNKNOWN, CHECK_STOPPED)
# A fix round asked only for failed checks changed nothing, and the checks failed the same way when run once more.
CHECKS_STILL_FAIL = "checks_still_fail"
# The causes no step starts over (supervisor/rules.py _parked, moves.ranked): the work may be right, and a start over
# throws it away for a check that fails for a reason outside the change.
KEEPS_WORK = (CHECKS_STILL_FAIL,)
# The causes a person is asked about, at every level of autonomy (supervisor/rules.py): no model is sent. A limit
# that is too low is not among them: the task waits for the repo's limit, which is asked about once for the repo.
CHECK_ASKS = (CHECK_LIMIT_UNKNOWN, CHECK_STOPPED)
# A time limit this many times a check's usual time or more leaves room enough: a check that still stops at it is
# the change's to fix. Under it, the limit is too low. Exactly twice is the change's.
ROOM = 2


@dataclass(frozen=True)
class CheckFailure:
    """What a pull request's check that did not pass comes to: whose it is, the next step, and the cause to record
    when that step ends the task's review loop."""

    # WORK, BASE, NOT_KNOWN, NOBODY, OUTSIDE or SETTING.
    whose: str
    # BASE_REPAIR, RERUN, FIX_RUN, NOTHING, WAIT_FOR_ACTIONS, START_AGAIN, LIMIT_TOO_LOW or ASK_PERSON.
    step: str
    # One of CHECK_CAUSES when the step ends the loop; empty when the loop goes on.
    cause: str = ""


def of_check(
    ended: str | None,
    stop: str = "",
    *,
    on_base: bool = False,
    actions_down: bool = False,
    newer_commit: bool = False,
    rerun_left: bool = False,
    starts: int = 0,
    startable: bool = True,
    limit_seconds: int | None = None,
    usual_seconds: int | None = None,
    again: bool = False,
) -> CheckFailure:
    """Whose a pull request's check that did not pass is, and what comes next, from what the wait knows of it.

    ended and stop: how it ended and why it stopped (FAILED or STOPPED, and TIME_LIMIT, REPLACED and the rest). An
    ending the host did not name (None) did not finish, so it is a stop.
    on_base: the base fails it too. actions_down: GitHub Actions is down now. newer_commit: a newer commit holds the
    check, as the host said (REPLACED) or because the pull request's head moved. rerun_left: for a failed check, its
    one re-run for the task is not used and the code host can make it, whether or not Actions is down now. starts: for
    a stopped check, how often it was started again at this commit; startable: whether it can be started at all.
    limit_seconds and usual_seconds: its time limit and how long it usually takes, when known. again: for a failed
    check, a fix run that changed nothing asked for it to run once more at this commit, and it has not yet
    (run_service/shared.py ChecksRequest.again).

    A failed check that is due to run again (its re-run for the task, or once more after a fix run that changed
    nothing) waits for GitHub Actions while it is down, as a check that stopped does: a re-run then starts nothing or
    fails as the first did, and the failure may be the outage's. Once Actions is back it runs again, and what it does
    then decides. One whose re-run is used failed for a reason on that re-run, and goes to a fix run during an outage
    too.

    A model is sent only a failure that is the work's: a stop goes to its owner, and only one at a time limit of
    twice its usual time or more is the work's."""
    if ended == FAILED:
        if on_base:
            return CheckFailure(BASE, BASE_REPAIR)
        if actions_down and (again or rerun_left):
            return CheckFailure(OUTSIDE, WAIT_FOR_ACTIONS, CHECKS_STOPPED_OUTSIDE)
        if rerun_left:
            return CheckFailure(NOT_KNOWN, RERUN)
        return CheckFailure(WORK, FIX_RUN)
    # A stop, or an ending the host gave that Muxxy does not know: the check did not finish.
    if stop == REPLACED or newer_commit:
        return CheckFailure(NOBODY, NOTHING)
    if actions_down:
        return CheckFailure(OUTSIDE, WAIT_FOR_ACTIONS, CHECKS_STOPPED_OUTSIDE)
    if not starts and startable:
        return CheckFailure(NOT_KNOWN, START_AGAIN)
    if stop == TIME_LIMIT:
        if not limit_seconds or not usual_seconds:
            return CheckFailure(NOT_KNOWN, ASK_PERSON, CHECK_LIMIT_UNKNOWN)
        if limit_seconds < ROOM * usual_seconds:
            return CheckFailure(SETTING, LIMIT_TOO_LOW, CHECK_LIMIT_LOW)
        return CheckFailure(WORK, FIX_RUN)
    return CheckFailure(OUTSIDE, ASK_PERSON, CHECK_STOPPED)


def newer_holds(ended: str | None, stop: str = "") -> bool:
    """Whether a merge commit's check that did not pass is nobody's once the base has moved past that commit: of_check
    with a newer commit holding it. A stop is, and the same check on the newer commit decides it. A failure is not:
    it stands when the newer commit ran no such check. The wait for a merge commit's checks (activities._merge_runs)
    and what a person is shown of them (planner/merge_checks.py) both ask this, so they never disagree."""
    return of_check(ended, stop, newer_commit=True).step == NOTHING


class _Run(Protocol):
    """A check on a commit as unpassed reads it: code_hosts.CheckRun, named here by what it has, since this module
    imports only the standard library."""

    __dataclass_fields__: ClassVar[dict[str, Any]]
    name: str
    status: str
    ended: str | None
    stop: str


Run = TypeVar("Run", bound=_Run)


def unpassed(runs: Collection[Run]) -> list[Run]:
    """The completed checks on one commit that did not pass and count. The readers of a commit's own checks take them
    from here: code_hosts.checks_state and so the Task Manager, the goal's sweep and a refused merge, the wait for a
    pull request's checks (run_service/activities.py _settle), the wait for a merge commit's checks once they are
    judged (wait_merge_checks, _merge_answer), the base's repair (run_service/base_repair.py) and base_failures. So
    none counts a check another reads as nobody's. Two readers judge a merge commit's check that did not pass by the
    same check on a newer commit of the base first, and so read every one that did not pass, a replaced one too:
    run_service/activities.py _merge_runs and planner/merge_checks.py, which both ask newer_holds.

    A check the code host says a newer run replaced is nobody's (of_check) when its newer run is among the runs: that
    run says how the check stands. With none among them (replaced_without_newer), the check has not run to its end on
    this commit: its newer run has not shown yet, or is on a newer commit. It counts then, as a check that was
    canceled, which of_check starts again; its reason keeps the code host's own words. A reader that knows a newer
    commit holds it says so to of_check (newer_commit), which then calls it nobody's whatever its stop reads."""
    alone = replaced_without_newer(runs)
    found = []
    for run in runs:
        if run.status != "completed" or run.ended == PASSED:
            continue
        if any(run is other for other in alone):
            found.append(dataclasses.replace(run, stop=CANCELED))
        elif not _nobodys(run):
            found.append(run)
    return found


def replaced_without_newer(runs: Collection[Run]) -> list[Run]:
    """The checks on one commit the code host says a newer run replaced, whose newer run is not among the runs: no
    run of the same check stands beside them that no newer run replaced. unpassed counts them as canceled, and the
    wait for a pull request's checks first gives their newer run a while to show (run_service/activities.py
    _settle)."""
    return [
        run
        for run in runs
        if run.status == "completed"
        and _nobodys(run)
        and not any(other.name == run.name and not _nobodys(other) for other in runs if other is not run)
    ]


def _nobodys(run: _Run) -> bool:
    """Whether of_check says a check is nobody's from how it ended alone: a stop the code host says a newer run
    replaced."""
    return of_check(run.ended, run.stop).step == NOTHING


# What a wait does next for several checks at once (of_checks): run checks again first, so a fix run is told every
# failure that stands; then the ChecksResult states.
AGAIN = "again"


def of_checks(answers: Iterable[CheckFailure]) -> tuple[str, str]:
    """What the answers of_check gave for a commit's checks come to together: the wait's next state, and the cause
    when that state ends the task's review loop.

    Any check to run again comes first (AGAIN): what it then says joins the rest. Then any failure that is the work's
    makes the state failed, since the fix run's push starts every check again. Otherwise the first of CHECK_CAUSES
    that a check has makes it stopped: an outage, then a limit that is too low, then what a person is asked. Then a
    newer commit that holds a check makes it replaced. Only the base's failures left, or none: passed."""
    found = list(answers)
    steps = {answer.step for answer in found}
    if steps & {RERUN, START_AGAIN}:
        return AGAIN, ""
    if FIX_RUN in steps:
        return "failed", ""
    causes = {answer.cause for answer in found}
    cause = next((cause for cause in CHECK_CAUSES if cause in causes), "")
    if cause:
        return "stopped", cause
    if NOTHING in steps:
        return "replaced", ""
    return "passed", ""


def review_stop(task: dict[str, Any]) -> str:
    """Why a review_unresolved task's review loop stopped: the cause its record names that the table knows (`of`). The
    one read of it: the Task Manager (supervisor/loop.py), what needs a person (planner/actions.py), the tracker's
    progress line and the plan board all take the cause from here, and decide and word the task from it. "" for any
    other task, and for a record whose cause the table lacks, which is read as every record was before causes were
    recorded (findings_left)."""
    if task.get("status") != "review_unresolved":
        return ""
    return of(task).cause


def findings_left(cause: str) -> bool:
    """Whether a review loop that stopped on this cause (review_stop) left a review's findings standing, so the task is
    decided and worded as one with findings: more fix rounds on a stronger model, a start over, Merge as it is.

    That is where the loop stopped, a fix round for a review's findings, read with the cause, which says what lifts
    it. A fix round that used the rounds, met a security refusal with none left or changed nothing records its kind as
    its cause (FINDINGS). One whose run did not finish (fix_unfinished, or the inner loop of merge_fix_unresolved)
    records the run's own end: a turn or time limit, a full disk or a reply cut off (WORK_ENDS) leaves the findings
    standing, and only a fix run records such an end at a review loop, since a reviewer's records its own cause
    (REVIEWER_CAUSES). Any other end of a fix run decides first, whatever step the loop stopped at: a cause only a
    person lifts (a spend limit, a setting), a permission, or an outside system's or a transient error's, which the
    Task Manager sends back to review (supervisor/rules.py _parked). More fix rounds on a stronger model help none of
    them. A cause the table lacks ("") is read as it was before causes were recorded, as findings."""
    return not cause or cause in FINDINGS or cause in WORK_ENDS


def left_findings(task: dict[str, Any]) -> bool:
    """Whether the task is a review_unresolved one whose review loop stopped with a review's findings standing
    (findings_left of its review_stop). Only such a task is said to have findings, or is offered their steps."""
    return task.get("status") == "review_unresolved" and findings_left(review_stop(task))


def review_passed(task: dict[str, Any]) -> bool:
    """Whether the Task Manager found the review_unresolved task's last review passed at its pull request's current
    commit, whatever its loop stopped on after (its standing, supervisor/standing.py for_tasks). The needs list, the
    tracker and the plan board then ask for the merge, as the Task Manager does (rules._parked), never for a stopped
    review's step, such as a higher limit or a split, which would drop work that passed."""
    return task.get("status") == "review_unresolved" and bool((task.get("standing") or {}).get("review_passed"))


def review_conflicts(task: dict[str, Any]) -> bool:
    """Whether the Task Manager found the review_unresolved task's last review passed (review_passed) and its pull
    request conflicting with its base (standing.review_conflicts): only then does its card speak of a conflict."""
    return review_passed(task) and bool((task.get("standing") or {}).get("review_conflicts"))


def check_stop(task: dict[str, Any]) -> str:
    """The cause a review_unresolved task's loop ended on when that was a pull request's check that stopped, where no
    failure was the work's (CHECK_CAUSES): review_stop, for those causes. "" for any other task."""
    cause = review_stop(task)
    return cause if cause in CHECK_CAUSES else ""


# The steps the run workflow took before it asked of_run, which its workflows from before that change still take,
# so they replay as they ran (run_service/workflows.py, patch run-failure-owner). They go with that patch's old branch.
# ImageMissing was a SandboxUnavailable then, so it moves on there too.
_EARLIER_NEXT_ERROR_TYPES = frozenset(
    {"SandboxUnavailable", "HarnessUnavailable", "GatewayUnavailable", "ServiceLost", "TimeoutError", "ImageMissing"}
)
_EARLIER_NEXT_END_REASONS = frozenset({"model_error", "harness_error", "server_shutdown"})


def earlier_step(error_type: str, end_reason: str) -> str:
    """The step the run workflow took for a failure before it asked of_run: the next candidate for Muxxy's side
    and the provider's, final for the rest, a worker's stop included."""
    if error_type:
        return NEXT_CANDIDATE if error_type in _EARLIER_NEXT_ERROR_TYPES else FINAL
    return NEXT_CANDIDATE if end_reason in _EARLIER_NEXT_END_REASONS else FINAL
