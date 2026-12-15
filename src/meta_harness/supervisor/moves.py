"""The moves an operator is offered for a task, ordered by which is most likely to get it merged.

When the supervisor hands a task to a person, the ask used to be a sentence, and the console worked out its
own buttons from the task's failure message. Those two could disagree, and neither read how the pull
request stood: a pull request that conflicted with its base was offered "Read the last review". So the
supervisor now ranks the moves itself, from the same facts its rules decide on, and saves them with the
task's standing. The console shows them as buttons in this order, the first as the recommended one.

A move is something a button does in full. Reading is never a move. The order follows the design's order of
moves (docs/technical-design.md, Goal seeking): merge, clear what blocks the merge, fix, a stronger model,
then what only a person decides.
"""

from datetime import datetime, timedelta
from typing import TYPE_CHECKING

from meta_harness import shown
from meta_harness.supervisor import failures

if TYPE_CHECKING:
    from meta_harness.supervisor.rules import Facts

# Every move, with what its button does. The console holds each one's label and confirmation.
MOVES = {
    "merge": "Merge the pull request.",
    "resolve_and_merge": (
        "Resolve the conflict with the default branch in a fix run, then run its checks and a review, and merge once "
        "the review passes."
    ),
    "retry_stronger": "Run the review and its fixes again, with a stronger model writing the fixes.",
    "retry": "Send the task back to review, or run it again when it has no pull request.",
    "merge_as_is": "Merge the pull request as it is, with what its fix rounds left unfixed.",
    "restart_checks": (
        "Close and reopen the pull request, so GitHub starts its checks again from nothing, then merge it once they "
        "pass."
    ),
    "open_pull_request": "Open the pull request on the code host, to approve it or lift a rule only a person can.",
    "open_goal": "Open the task's goal, to resume it or approve its plan.",
    "start_over": (
        "Close the pull request, delete its branch, and run the task again from the current default branch, with a "
        "new pull request."
    ),
    "cancel": "Cancel the task. Its pull request stays open on the code host.",
    # What only a person can give. Each button goes to where it is given.
    "reconnect_github": "Open Settings at the GitHub connection, to connect GitHub again.",
    "add_model_key": "Open Settings at Model keys, to add a model key.",
    "edit_issue": "Open the task's issue on the code host, to edit what it asks for.",
    "open_egress_setting": "Ask a sysadmin to allow what the agent needed in the sandbox.",
    "install_app": "Open GitHub at Muxxy's GitHub App, to install it on the repository or give it access.",
    # What a task's own page holds a form for: each is a move like any other, drawn by its own panel.
    # One move for both holds: the page's panel draws the control for the budget the hold names (budget_request).
    "raise_task_budget": "Raise the budget the task's hold names, so the held run starts.",
    "end_task": "End the task held for budget. Its pull request stays open.",
    "proceed_review": "Start the fix run now, for the findings left once wrong ones are dismissed.",
    "give_verdict": "Give the verdict of the review round a person took over.",
    "release_review": "Give the review round back to the agent's verdict.",
    "approve_workflow_change": "Approve the workflow change and push it.",
    "take_over_review": "Take over the running review round, to give its verdict yourself.",
}
# The moves whose form is on the task's page, by the situation that offers them.
ON_THE_PAGE = {
    "budget_hold": ("raise_task_budget", "end_task"),
    "budget_hold_ceiling": ("end_task",),
    "review_hold": ("proceed_review",),
    "operator_review": ("give_verdict", "release_review"),
    "workflow_change": ("approve_workflow_change", "cancel"),
}
# What a running task waits on while each of those moves is still its answer. The supervisor's record is a pass
# behind the task, so such a move is offered only while the task still waits on it.
ON_THE_PAGE_WAIT = {
    "raise_task_budget": "budget",
    "end_task": "budget",
    "proceed_review": "review",
    "give_verdict": "operator_review",
    "approve_workflow_change": "workflow_change",
}
# The task statuses a person may cancel from: work that has not ended. A failed task has ended already.
CANCELABLE = shown.NOT_OVER
# The levels of autonomy whose owner asked not to be asked: Assertive and YOLO (rules.ASKS_NOBODY).
ASKS_NOBODY = ("full", "yolo")
# The moves a person is offered whoever has the task that are a step Muxxy takes itself at those levels: a running
# review is the agent's to finish, so none is taken over there.
MUXXYS_AT_ASKS_NOBODY = ("take_over_review",)
# The move that takes a person to what only they can give, by the situation that asks for it.
PERMISSION_MOVES = {
    "needs_github_connection": "reconnect_github",
    "needs_model_key": "add_model_key",
    "needs_github_app": "install_app",
    "needs_sandbox_change": "open_egress_setting",
}
# How long a step the Task Manager says it is taking may go untaken before a person's moves for it come back. It
# may still take the step later, but the page no longer says it will, and a person may act first.
CLAIMED_FOR = timedelta(minutes=2)
# The steps a task's page says the Task Manager is taking, each with the moves a person gets once CLAIMED_FOR has
# passed with the step untaken: a raise of a held task's own limit (remedies/raise_limit.py for_page), and a retry
# of a task that failed on a problem outside it (rules.retry_coming), which has ended, so it has no Cancel.
CLAIMED = {"raise_limit": ON_THE_PAGE["budget_hold"], "retry": ("retry",)}


def claim_ends(began: datetime | None) -> datetime | None:
    """When the Task Manager's claim on a step that came due at `began` ends: CLAIMED_FOR later. None when the
    start is not known."""
    return began + CLAIMED_FOR if began is not None else None


def claim_holds(began: datetime | None, now: datetime) -> bool:
    """Whether the Task Manager still claims a step that came due at `began`: CLAIMED_FOR has not passed. The one
    rule for every such claim, so the sentence a page shows and the moves it is served change at the same moment. A
    claim with no known start holds: nothing says it has run out."""
    ends = claim_ends(began)
    return ends is None or now < ends


def claim_passed(task: dict) -> str | None:
    """Which of the Task Manager's claims on the task ran out with its step untaken, as the task is served: the
    raise of its limit, once its budget hold says the raise did not come (`budget_request.manager.raising` false),
    or its retry, once its retry says why it did not (`retry.reason`). None while a claim holds, and for a task
    with none. Both are worked out with claim_holds."""
    manager = (task.get("budget_request") or {}).get("manager") or {}
    if manager.get("raising") is False:
        return "raise_limit"
    retry = task.get("retry") or {}
    return "retry" if not retry.get("coming") and retry.get("reason") else None


def claim_says(task: dict, passed: str) -> str:
    """Why a claim that ran out (claim_passed) is a person's now, as the task's page says it: the budget hold's
    sentence for the raise, the retry's reason for the retry."""
    if passed == "raise_limit":
        return str(((task.get("budget_request") or {}).get("manager") or {}).get("says") or "")
    return str((task.get("retry") or {}).get("reason") or "")


def has_it(standing: dict, task: dict) -> str:
    """Who has the task, as its page says: a person once a step the Task Manager claimed ran out untaken
    (claim_passed), whoever its record names, since the page says "it is up to you now". An outside system holds its
    task whatever a claim says. Otherwise the record's owner. The served standing (`_served`) and the Task API's
    lists by owner read this one rule, so Needs you, the goal's standing and the task's page never disagree about who
    has a task."""
    owner = str(standing.get("owner") or "")
    return "operator" if owner != "outside" and claim_passed(task) else owner


def ranked(situation: str, facts: "Facts") -> tuple[str, ...]:
    """The moves for an operator's task in this situation, best first. A budget hold, a review hold, a review a
    person took and a workflow change offer the moves their own panel on the task's page draws (ON_THE_PAGE)."""
    conflict = facts.mergeable == "conflict"
    if situation in ON_THE_PAGE:
        return ON_THE_PAGE[situation]
    if situation == "needs_sandbox_change":
        return ("edit_issue", "open_egress_setting", "retry", "cancel")
    if situation in PERMISSION_MOVES:
        return (PERMISSION_MOVES[situation], "retry", "cancel")
    if situation == "review_clean_conflict":
        return ("resolve_and_merge" if facts.mergeable in ("conflict", "unknown") else "merge", "cancel")
    stronger = ("retry_stronger",) if facts.fix_again_left else ()
    if situation == "review_unresolved_conflict":
        # A cause whose work may be right is never started over (failures.KEEPS_WORK).
        over = () if facts.cause in failures.KEEPS_WORK else ("start_over",)
        return ("resolve_and_merge", *stronger, *over, "cancel")
    if situation == "review_unresolved":
        return (*stronger, "retry", "merge_as_is", "start_over", "cancel")
    if situation == failures.CHECKS_STILL_FAIL:
        # Checks that still fail after a fix round asked only for them changed nothing: a stronger model while one has
        # not tried, then the pull request, where the failing check and the fix run's answer are, Retry, which as a
        # person's re-runs the failed checks first, and Merge as it is. Never a start over (failures.KEEPS_WORK).
        return (*stronger, "open_pull_request", "retry", "merge_as_is", "cancel")
    if situation == "ready":
        if conflict:
            return ("resolve_and_merge", "open_pull_request")
        if facts.mergeable == "checks_stopped":
            # A retry sends it back through its review loop, whose wait starts the check that stopped again.
            return ("retry", "merge", "open_pull_request")
        return ("merge", "open_pull_request") if facts.mergeable == "checks_failed" else ("merge",)
    if situation in ("merge_blocked", "merge_unreviewed"):
        # What GitHub wants, an approval, or a review a person gives, is given on the pull request.
        return ("open_pull_request", "merge")
    if situation in ("merge_held", "merge_refused"):
        return ("merge", "open_pull_request")
    if situation == "security_refused":
        # Reading the change comes first, so no one press merges every such task of a goal (planner/unstick_api.py).
        return ("open_pull_request", "merge", "cancel")
    if situation == "merge_wait_stale":
        return ("restart_checks", "merge", "start_over")
    if situation == "checks_missing_restarted":
        return ("restart_checks", "start_over", "cancel")
    if situation in failures.CHECK_ASKS:
        # A person's retry sends it back through its review loop, which starts its checks again.
        return ("retry", "open_pull_request", "cancel")
    if situation == "merge_tries_used":
        if conflict:
            return ("resolve_and_merge", "start_over", "cancel")
        # A check that stopped is no failure of the change: a retry starts it again, so it comes first.
        return ("retry", "merge", "cancel") if facts.mergeable == "checks_stopped" else ("merge", "retry", "cancel")
    if situation == "parked_no_pull_request":
        return ("start_over", "cancel")
    if situation in ("blocked_on_stuck", "blocked_on_unheld"):
        return ("open_goal", "cancel")
    if situation == "blocked_no_goal":
        return ("cancel",)
    if situation == "stopped_by_switch":
        return ("retry", "open_pull_request") if facts.pull == "open" else ("retry",)
    if situation == "canceled_with_pull_request":
        return ("open_pull_request",)
    if situation == "goal_not_active" or (situation == "failed" and facts.failure == "transient"):
        return ("open_goal",)
    if situation in ("failed_long_ago", "failed_retries_used", "failed_retry_off", "failed_restarts_used"):
        # The system let the task down and is back: a new run can pass now.
        return ("retry", "cancel")
    if situation == "waits_for_work_stale":
        # Its run needs a change that is not on the default branch: a retry passes once a person merges it, and an
        # issue edited to do without it passes now.
        return ("retry", "edit_issue", "cancel")
    if situation == "failed":
        # The task's own work stopped it: the move that lifts its cause comes first, and Retry follows it.
        return after_stop(facts)
    if situation == "review_ended_by_cause":
        # Its review loop stopped on a cause that left no review's findings: the same moves, Retry sending it back to
        # review. A person may still start it over. Neither merge is offered: no review passed, and none left
        # findings to merge with.
        return after_stop(facts, "start_over")
    return ()


def after_stop(facts: "Facts", *more: str) -> tuple[str, ...]:
    """The moves for a task that stopped on a cause Muxxy takes no further step for (rules._ask_after_stop), ranked by
    what lifts the cause (failures.Read.lift): the move that does, when one does, then Retry, which runs it again or
    sends it back to review, then the others, then Cancel."""
    first = (facts.lift,) if facts.lift in MOVES and facts.lift != failures.RUN else ()
    return (*first, "retry", *more, "cancel")


# The moves Muxxy may take itself at YOLO, each with the fact that says its tries are left. Merge and cancel are
# never among them.
TAKEN_AT_YOLO = ("retry_stronger", "retry", "resolve_and_merge")


def _tries(facts: "Facts") -> dict[str, bool]:
    """Whether each move Muxxy may take itself at YOLO has a try left. Each is one of the task's drives, which the Task
    API caps, so a stronger model's fix rounds need drives left as well as their own tries."""
    return {
        "retry_stronger": facts.fix_again_left and facts.drives_left,
        "retry": facts.drives_left,
        "resolve_and_merge": facts.drives_left,
    }


def holds(facts: "Facts") -> bool:
    """Whether the task's cause still holds, so a new run would stop the same way: Muxxy waits for a system that is
    still down or for a change its run needs that has not merged, or only a person's step lifts it
    (failures.Read.lift). A move Muxxy takes itself lifts it too, while that move has a try left. Once it has tried,
    the cause holds: a plain retry of Muxxy's own would stop the same way, as for checks that still fail after a
    stronger model's fix rounds, which no retry of Muxxy's runs again."""
    if facts.lift == failures.WAIT:
        return bool(facts.outside) or facts.unmerged
    if facts.lift == failures.RUN:
        return False
    return facts.lift not in TAKEN_AT_YOLO or not _tries(facts)[facts.lift]


def taken_at_yolo(situation: str, facts: "Facts") -> str | None:
    """The first move offered for this stop that Muxxy may take itself at YOLO: a retry, a run again or a resolve
    and merge. It is named only while the move has tries left and its spend fits the goal's budget, and never while
    the task's cause holds: a new run would stop the same way. Each move needs a try left (_tries). A failed task's
    move runs it again through the retry remedy (rules._first_move), so none is taken while the task policy turns
    that remedy off."""
    if not facts.fits_budget or holds(facts) or (facts.status == "failed" and not facts.retry_left):
        return None
    tries = _tries(facts)
    for move in ranked(situation, facts):
        if move in TAKEN_AT_YOLO and tries[move]:
            return move
    return None


def account(facts: "Facts") -> str:
    """What the task's reviews came to, in a sentence, for a task parked at its pull request: how many
    passed and what the last left open. Empty when it has had no review."""
    if facts.status not in ("ready", "review_unresolved") or not facts.reviews:
        return ""
    passed = (
        f"{facts.clean_reviews} of its {facts.reviews} reviews passed"
        if facts.reviews > 1
        else ("its review passed" if facts.clean_reviews else "its review did not pass")
    )
    parts = [passed]
    if facts.findings_open:
        left = f"left {facts.findings_open} finding{'s' if facts.findings_open != 1 else ''} open"
        parts = [f"its review {left}"] if facts.reviews == 1 else [passed, f"the last {left}"]
    return ", and ".join(parts)


def asks(owner: str, situation: str, standing: dict, task: dict) -> bool:
    """Whether the task asks the person to act: the operator has it, or it was set aside, and the Task Manager's
    record is not a pass behind the task."""
    return (owner == "operator" or situation == "set_aside") and not behind(standing, task)


def behind(standing: dict, task: dict) -> bool:
    """Whether the task's status changed after the Task Manager last looked at it (its standing's checked_at). A
    standing served for a claim that ran out (`claim_passed`) is never behind: who has the task was read from the
    task as it stands, so nothing waits for the Task Manager's next pass, which may never come."""
    if standing.get("claim_passed"):
        return False
    changed, checked = str(task.get("status_changed_at") or ""), str(standing.get("checked_at") or "")
    if not changed or not checked:
        return False
    try:
        return datetime.fromisoformat(changed) > datetime.fromisoformat(checked)
    except ValueError:
        return False


def may_claim_retry(standing: dict | None, task: dict) -> bool:
    """Whether the Task Manager may be about to retry this failed task, by its record: it has the task, has no
    record of it yet, or its record is a pass behind the task. Only such a task's retry claim is worth reading
    (tasks/service.py retry_coming): a record that hands the task to a person, the planner or an outside system
    claims no retry."""
    if task.get("status") != "failed":
        return False
    return standing is None or standing.get("owner") == "supervisor" or behind(standing, task)


# The step a task is at, by the owner of its situation. A situation that names a step of its own is below.
STEP_OF_OWNER = {
    "scheduler": "Waiting to start",
    "workflow": "Running",
    "supervisor": "Supervising",
    "planner": "Planning",
    "operator": "Waiting for a person",
    "outside": "Waiting on an outside system",
}
# The steps of a closed task, in the past tense: it has none left, and nobody owns it.
CLOSED_STEP = "Closed"
STEP_PREFIXES = (("review", "Review"), ("merge", "Merge"), ("checks_", "Checks"), ("failed", "Failed"))


def step_of(owner: str, situation: str) -> dict:
    """The task's current step and the owner of that step, from the owner and situation the rules returned, so the
    step's owner is the owner the Task Manager panel shows."""
    named = next((name for prefix, name in STEP_PREFIXES if situation.startswith(prefix)), "")
    return {"name": named or STEP_OF_OWNER.get(owner, "Waiting"), "owner": owner}


def served(standing: dict | None, task: dict, autonomy: str | None = None) -> dict | None:
    """The task's standing as a page reads it (`_served`), with the Task Manager's panel within its one voice
    budget (said.panel). A running task's panel says the task's own status sentence, as the page always has. A
    claim that ran out says the page's sentence for it, the same words at every level."""
    from meta_harness import said

    out = _served(standing, task, autonomy)
    if out is not None and out.get("claim_passed"):
        out["said"] = said.fixed(str(out.get("reason") or ""))
    if out is None or "said" not in out:
        return out
    owner = str(out.get("owner") or "")
    body = task.get("said") if owner == "workflow" and task.get("status_reason") and task.get("said") else out["said"]
    # A pull request the sentence names links to the task's own, which the record's facts do not hold.
    for part in (out["said"], body or {}):
        said.link_pull(part, task.get("pr_url"))
    out["panel"] = said.panel(
        body,
        owner,
        int(out.get("attempts") or 0),
        bool(out.get("over")),
        out.get("situation") == "set_aside",
        asks(owner, str(out.get("situation") or ""), standing or {}, task),
    )
    return out


def _served(standing: dict | None, task: dict, autonomy: str | None = None) -> dict | None:
    """The task's standing as a page reads it: the moves a person is offered now, best first, the one marked as
    recommended, and what went wrong (explain.diagnose). The console draws these and decides nothing.

    The supervisor's record is a pass behind the task: a move whose form answers a wait is kept only while the
    task still waits on it. A step the Task Manager said it was taking and did not take within CLAIMED_FOR gives a
    person its moves (claim_passed), whoever the record says has the task, and the task is served as the person's
    (has_it), with the page's sentence for the claim as its reason and `claim_passed` naming the step. Work an
    outside system holds offers nothing. A person may always stop work that has not ended (cancel), give back a
    review they took over, and run again a canceled task nothing else runs again: none of those is a step Muxxy
    takes itself, at any autonomy, so each is offered whoever has the task. A person may take over a running review
    too, except at Assertive and YOLO (autonomy: the goal's), whose owner left the review to the agent: there the
    moves hold only the person's."""
    from meta_harness.supervisor import explain

    status = str(task.get("status") or "")
    if status == "closed":
        # A closed task's standing is its last step, in the past tense, with no owner, whatever record it still
        # has: the Task Manager keeps one until its next pass forgets it, and an unreadable table gives every task
        # one. Decided here, so no caller has to leave closed tasks out of the records it reads.
        return {
            "owner": "",
            "situation": "closed",
            "over": True,
            "step": {"name": CLOSED_STEP, "owner": ""},
            "moves": [],
            "recommended": None,
            "diagnosis": explain.diagnose(task, "closed"),
        }
    if standing is None:
        return None
    owner = str(standing.get("owner") or "")
    situation = str(standing.get("situation") or "")
    # A review that passed at the pull request's current commit has the card that asks for the merge, in the ask and
    # once that ask is set aside (standing.for_tasks review_passed).
    diagnosis = explain.diagnose(
        task,
        "review_clean_conflict" if standing.get("review_passed") else situation,
        bool(standing.get("review_conflicts")),
    )
    standing = {**standing, "step": step_of(owner, situation)}
    if owner == "outside" or (status == "queued" and (task.get("held") or {}).get("kind") == "outside"):
        return {**standing, "moves": [], "recommended": None, "diagnosis": diagnosis}
    # The standing is a pass behind a task whose status changed after the Task Manager last looked at it: a retried
    # task is queued again, and its old Retry would be refused. Its ranked moves wait for the next pass; what a
    # person may always do is still offered below.
    asked = asks(owner, situation, standing, task)
    offered = [str(move) for move in standing.get("moves") or []] if asked else []
    # A step the Task Manager said it was taking, untaken once CLAIMED_FOR has passed, is the person's again, as
    # the page's sentence says (claim_passed): its moves come first, though the Task Manager may still take it.
    passed = claim_passed(task)
    if passed:
        offered = [*CLAIMED[passed], *offered]
    waits = str(task.get("waiting_on") or "")
    offered = [
        move
        for move in offered
        if move not in ON_THE_PAGE_WAIT or (status == "running" and waits == ON_THE_PAGE_WAIT[move])
    ]
    # A task that ended cannot be canceled: the Task API refuses it, so no button offers it. A review is given
    # back only while someone holds it, which is read from the task below.
    offered = [move for move in offered if (move != "cancel" or status in CANCELABLE) and move != "release_review"]
    # Only a move the supervisor ranked for a person is recommended: the ones always open to a person are not. A
    # task that failed on its own work, asked of a person or set aside, has none: its sentence says the step that
    # lets it go on (said.py STOPS), so none is marked as the one to press. A claim that ran out marks its first move.
    recommended = offered[0] if (asked or passed) and offered and situation not in ("failed", "set_aside") else None
    if status == "canceled" and situation == "canceled" and task.get("task_type") != "plan":
        offered.append("retry")
    if status == "running" and task.get("pr_url") and not task.get("review_claimed_by") and not waits:
        offered.append("take_over_review")
    if status == "running" and task.get("review_claimed_by"):
        # Whoever took the review over may give it back at any point, before the agent's review ends too.
        offered.append("release_review")
    if status in CANCELABLE and not task.get("cancel_requested") and not standing.get("over"):
        offered.append("cancel")
    if autonomy in ASKS_NOBODY:
        offered = [move for move in offered if move not in MUXXYS_AT_ASKS_NOBODY]
    offered = list(dict.fromkeys(offered))
    out = {**standing, "moves": offered, "recommended": recommended, "diagnosis": diagnosis}
    person = has_it(standing, task)
    if passed and person != owner:
        # Its record still names the Task Manager, or is from a pass before the task changed. Every reader of who has
        # the task reads this owner (Needs you, the goal's standing, the panel, the step), as the page's sentence says.
        step = step_of(person, situation)
        out |= {"owner": person, "step": step, "reason": claim_says(task, passed), "ask": None, "claim_passed": passed}
    return out
