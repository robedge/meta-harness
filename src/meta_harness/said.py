"""What Muxxy says to a person about its work: one sentence for each situation, in the owner's words.

Workflows and the Task Manager record each status change and each decision with a kind (a stable id) and its
facts (a pull request's number, an issue's key, a round, check names, an amount), beside a reason written for
whoever reads the log. `KINDS` holds what a person reads for each kind: what happened, and what comes next, in
two sentences at low detail. `say` writes it at the length and tone of the reader's voice (planner/voice.py)
and keeps the raw reason, which the console shows one click away under Details.

A record from before kinds, or a reason with no kind, is cleaned instead: the cleaner takes out what it knows
a person never needs (a commit hash, a model's id, an API path, JSON, a field name, an exception's name). The
console keeps the same cleaner in `console/src/said.ts` for such old events, and draws every sentence with a
kind from `served`, which the task read and the status events carry. `tests/said_cases.json` holds the cases
both cleaners must meet, so the two cannot drift apart. tests/test_principles.py holds every kind to the first
principles.
"""

import logging
import re
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any

from fastapi import FastAPI, Request

from meta_harness import errors
from fastapi.exception_handlers import http_exception_handler
from starlette.exceptions import HTTPException as StarletteHTTPException

from meta_harness import check_endings, outside
from meta_harness.planner import voice as voice_settings
from meta_harness.supervisor import failures

# How many words a reason may run to at each level of detail. High keeps every clause, cleaned.
WORDS = {"low": 30, "medium": 50, "high": 120}

# The longest a reason may run, in characters. The only real limit is Temporal's payload (2 MB for one, with the
# rest of the record beside the reason), so the cap leaves a wide margin and cuts only a runaway reason.
REASON_CAP = 20_000

# Words whose own stop ends no sentence (`sentences`, `capped`).
ABBREVIATIONS = ("e.g.", "i.e.", "etc.", "vs.")
# Placed just past a stop, it matches when the stop is no abbreviation's.
_NOT_ABBREVIATION = "".join(rf"(?<!\b{re.escape(word)})" for word in ABBREVIATIONS)
# Where one sentence ends and the next starts: the space after a stop, unless the stop is an abbreviation's.
_SENTENCE_BREAK = re.compile(r"(?<=[.?!…])" + _NOT_ABBREVIATION + r"\s+", re.I)
# The stop that ends a sentence, at a space or the end of the text, by the same rule.
_SENTENCE_END = re.compile(r"[.?!…]" + _NOT_ABBREVIATION + r"(?=\s|$)", re.I)
# What leads a line and is no sentence of its own: its indent, a quote's marks and a list item's marker.
_LINE_MARKER = re.compile(r"^\s*(?:>\s?)*(?:(?:\d{1,9}[.)]|[-*+])(?:\s+|$))?")
_CODE_SPAN = re.compile(r"`[^`\n]+`")


def sentences(line: str) -> list[str]:
    """The sentences of a line, each with its stop: the one place Muxxy splits text into sentences, so a sentence
    left out, kept or counted is a whole one. A stop ends none after a list item's number, in an abbreviation
    (`ABBREVIATIONS`) or in a code span. A marker stays with the sentence after it, and a line with only its
    marker has none."""
    text = line.strip()
    marker = _marker(text)
    body = text[len(marker) :]
    code = [span.span() for span in _CODE_SPAN.finditer(body)]
    parts: list[str] = []
    start = 0
    for gap in _SENTENCE_BREAK.finditer(body):
        if any(begin < gap.start() < end for begin, end in code):
            continue
        parts.append(body[start : gap.start()])
        start = gap.end()
    parts.append(body[start:])
    found = [part for part in parts if part]
    return [marker + found[0], *found[1:]] if found else []


def _marker(line: str) -> str:
    """What leads the line before its first sentence (`_LINE_MARKER`): empty when nothing does."""
    found = _LINE_MARKER.match(line)
    return found.group(0) if found else ""


def capped(reason: str, cap: int = REASON_CAP) -> str:
    """The reason whole when it fits `cap`, else cut at the last sentence end within it (at the cap when none)."""
    if len(reason) <= cap:
        return reason
    head = reason[:cap]
    # Read one character past the cap, so a period at the cap that the reason goes on from (1.25) is no end.
    ends = [m.end() for m in _SENTENCE_END.finditer(reason[: cap + 1]) if m.end() <= cap]
    return head[: ends[-1]] if ends else head.rstrip()


# Reasons whose plain words are known: the first pattern that matches the raw reason gives the words.
KNOWN: list[tuple[re.Pattern[str], Callable[[re.Match[str]], str]]] = [
    (
        re.compile(r"required status checks? (?:is|are) expected", re.I),
        lambda m: (
            "GitHub hasn't run this pull request's required checks yet, so it can't merge. "
            "Muxxy starts them again once GitHub Actions is running."
        ),
    ),
]

_METHOD = r"(?:GET|PUT|POST|PATCH|DELETE)"
_MODEL = r"[\w.-]+:[\w.-]+/[\w.-]+:"
_HASH = r"\b[0-9a-f]{12,40}\b"


@dataclass(frozen=True)
class Internal:
    """A piece of a log reason or an error's text that a person never needs. A scrub finds it with `takes` and puts
    `put` in its place. `shows`, when set, is how `leaks` finds that kind of piece in text written for a person, so
    each kind `leaks` looks for is one a scrub takes out. `in_errors` is False for what an error's text keeps
    (`scrub_detail`): a 422 names the request's own fields."""

    takes: re.Pattern[str]
    put: str | Callable[[re.Match[str]], str] = ""
    shows: re.Pattern[str] | None = None
    in_errors: bool = True


# The one list of internals, in the order a scrub takes them out. LEAKS is read from it.
INTERNALS: list[Internal] = [
    # A code host's answer: "GitHub PUT /repos/o/r/pulls/9/merge answered 405: {...}".
    Internal(re.compile("GitHub " + _METHOD + r" /\S+ answered \d{3}:?\s*(?:\{.*\})?", re.S), "GitHub refused it"),
    # JSON bodies.
    Internal(re.compile(r"\{[^{}]*(?:\{[^{}]*\}[^{}]*)*\}", re.S), shows=re.compile(r"[{}]")),
    # "(mergeable_state blocked)", "(max_tokens)" and the like.
    Internal(re.compile(r"\(\s*[a-z]+(?:_[a-z]+)+(?: [\w-]+)?\s*\)")),
    # A request line, with the status any system answered it with: "PUT /rest/api/2/issue/X-1 answered 405".
    Internal(re.compile(r"\b" + _METHOD + r" /\S+(?: answered \d{3}\b:?)?"), shows=re.compile(r"\b" + _METHOD + " /")),
    # A harness profile and model, with the word that leads to it: "by harness:pi-review/claude:claude-opus-5-5".
    Internal(re.compile(r"\s*\b(?:by|on|with|from) " + _MODEL + r"[\w.:-]+")),
    Internal(re.compile(r"\s*\b" + _MODEL + r"[\w.:-]+"), shows=re.compile(r"\b" + _MODEL)),
    # Commit hashes, with the "at" before them.
    Internal(re.compile(r",?\s*\b(?:at|on|from|to) (?:commit )?[0-9a-f]{7,40}\b")),
    Internal(re.compile(_HASH), shows=re.compile(_HASH)),
    # API paths.
    Internal(re.compile(r"\s/(?:repos|v1|api)/\S+"), shows=re.compile(r"/repos/")),
    # Exception class names, and the line a traceback starts with.
    Internal(
        re.compile(r"\b(?:[A-Z][A-Za-z]+(?:Error|Exception)\b|Traceback\b(?: \(most recent call last\))?):?\s*"),
        shows=re.compile(r"Error\b|Exception\b|Traceback"),
    ),
    # Task ids.
    Internal(re.compile(r"\bt-[0-9a-f]{8,}\b"), "this task"),
    # Field names: "mergeable_state" reads "mergeable state".
    Internal(
        re.compile(r"\b[a-z]+(?:_[a-z]+)+\b"),
        lambda m: m.group(0).replace("_", " "),
        shows=re.compile(r"\b[a-z]+_[a-z_]+\b"),
        in_errors=False,
    ),
]

_CASUAL = [
    ("does not", "doesn't"),
    ("do not", "don't"),
    ("did not", "didn't"),
    ("is not", "isn't"),
    ("are not", "aren't"),
    ("was not", "wasn't"),
    ("has not", "hasn't"),
    ("have not", "haven't"),
    ("cannot", "can't"),
    ("will not", "won't"),
    ("would not", "wouldn't"),
]


@dataclass(frozen=True)
class Said:
    """A reason as a person reads it, and as it was written."""

    text: str
    raw: str

    def as_dict(self) -> dict[str, str]:
        """For an API response."""
        return {"text": self.text, "raw": self.raw}


@dataclass(frozen=True)
class Kind:
    """What a person reads for one kind of status change or decision. `what` says what happened and `next` what
    comes next, together at most two sentences: that is the low detail. `more` is one sentence medium and high
    detail add. Each is a template over the record's facts (`_Facts`)."""

    what: str
    next: str
    more: str = ""


# What a person does about a pull request whose fix rounds did not get it to pass: a review that left findings
# (review_unresolved), and checks that still fail after a fix round that changed nothing (CAUSES, and its card in
# supervisor/explain.py).
RETRY_OR_MERGE = "Retry it, with a stronger model if one has not tried, or merge it as it is."
# What the Task Manager does next for such a pull request while a stronger model has not tried it (fix_again).
STRONGER_ROUNDS = "Muxxy gives it one more set of fix rounds on a stronger model."

# Every kind a workflow or the Task Manager records, with its sentences. Written in full words: a casual voice
# gets contractions, a formal one keeps them out. tests/test_principles.py fails a kind recorded anywhere that is
# missing here, and a sentence that leaks what was written for the log or runs past two sentences at low detail.
KINDS: dict[str, Kind] = {
    # --- The Task Manager's decisions (supervisor/rules.py) ---
    "asked_first": Kind(
        "Muxxy would {does} next.",
        "Its goal asks before Muxxy acts, so the first button does it.",
    ),
    "set_aside": Kind(
        "{stopped}",
        "{goes_on}",
        "The rest of the goal goes on without it.",
    ),
    "yolo_first_move": Kind(
        "{stopped}",
        "Muxxy will {does} now.",
        "Its goal runs at YOLO, so Muxxy presses the task's first button itself.",
    ),
    "waits_on_outside": Kind("{outside}", ""),
    "needs_github_connection": Kind(
        "GitHub no longer accepts the connection this task works through.",
        "Reconnect GitHub, then retry the task.",
    ),
    "needs_model_key": Kind("The task has no model key to run with.", "Add a model key, then retry the task."),
    "needs_github_app": Kind(
        "Muxxy's GitHub App cannot reach this task's repository.",
        "Install the app on the repository, or give it the access it lacks, then retry the task.",
    ),
    "needs_sandbox_change": Kind(
        "The task's run stopped: {what}",
        "It needs {needs}, so edit the issue to do without it, or ask a sysadmin to allow it in the sandbox, then retry "
        "the task.",
    ),
    "canceled_pull_open": Kind(
        "The task and its goal were canceled.", "{Pr} stays open on GitHub, and Muxxy does nothing more for it."
    ),
    "stopped_by_switch": Kind("The kill switch stopped this task.", "Retry it to carry on."),
    "canceled_with_pull_request": Kind(
        "The task was canceled, and {pr} is still open.",
        "Merge it or close it on GitHub: Muxxy does neither for a canceled task.",
    ),
    "canceled": Kind("The task was canceled.", "Nothing is left to do for it."),
    "failed_goal_ended": Kind("The task failed, and its goal {ended}.", "Nothing is left to do for it."),
    "retry_after_outside": Kind(
        "The system this task was waiting on is back.",
        "Muxxy runs it again now, and this try does not count against its retries.",
    ),
    "failure_unread": Kind(
        "Muxxy has not read why the task failed yet.",
        "A model reads it at the Task Manager's next check, and Muxxy acts on what it finds.",
    ),
    "failed_long_ago": Kind(
        "The task failed on a problem outside it, too long ago for Muxxy to retry it by itself.",
        "Retry it if you still want the work, or close its issue.",
    ),
    "failed_restarts_used": Kind(
        "The task failed again because the Muxxy service running it restarted, and Muxxy has retried it {retries} "
        "times for that.",
        "Retry it once that service stays up, or cancel it.",
    ),
    "failed_retries_used": Kind(
        "The task failed again on a problem outside it, and Muxxy has retried it as often as it may.",
        "Retry it, or cancel it if you no longer want the work.",
    ),
    "failed_retry_off": Kind(
        "The task failed on a problem outside it, and the task policy turns off Muxxy's retries.",
        "Retry it, or cancel it if you no longer want the work.",
    ),
    "retry_waiting": Kind(
        "The task failed on a problem outside it.",
        "Muxxy retries it at {at}.",
        "Nothing is needed from you.",
    ),
    "waits_for_work": Kind(
        "The task needs another change merged first: {change}",
        "Muxxy runs it again once the default branch changes.",
        "You do not need to do anything.",
    ),
    "waits_for_work_rerun": Kind(
        "The default branch changed since the task's run started, so the change it needs may be there now.",
        "Muxxy runs the task again from the new default branch.",
    ),
    "waits_for_work_stale": Kind(
        "The task still needs another change merged first: {change}",
        "Retry it once that change is on the default branch, or edit its issue to do without it.",
    ),
    "retry_due": Kind("The task failed on a problem outside it.", "Muxxy retries it now."),
    "failed_too_large": Kind(
        "The task ran out of turns or time.", "Muxxy splits its issue into smaller ones, which run in its place."
    ),
    "failed_try_stronger": Kind("The task failed on its own work.", "Muxxy tries it once more with a stronger model."),
    "failed": Kind("{stopped}", "{goes_on}"),
    "failed_goal_held": Kind(
        "The task failed on a problem outside it, and its goal is {goal}, so a retry would not start.",
        "Resume the goal, then retry the task.",
    ),
    "no_workflow_ended": Kind(
        "The task's run ended without saying how the task ended.", "Muxxy picks it up again where it stopped."
    ),
    "no_workflow_none": Kind(
        "The task is marked running, and nothing is running it.", "Muxxy picks it up again where it stopped."
    ),
    "no_workflow_admitted": Kind(
        "The task was started, and its run stopped before it began.", "Muxxy picks it up again."
    ),
    "stopping": Kind("The task was asked to cancel.", "Its run is stopping."),
    "goal_ended_running": Kind("The task's goal was canceled.", "Muxxy stops its run."),
    "goal_ended_not_started": Kind("The task's goal {ended}.", "Muxxy cancels the task, which never started."),
    "budget_hold_raise": Kind(
        "The task reached its spend limit.",
        "Muxxy raises it enough for the next run, to at most twice the limit and within the goal's budget.",
    ),
    "budget_hold_ceiling_ended": Kind(
        "The task's next run needs more than any one task may spend.",
        "Muxxy ends the wait, and the task goes on from where it stands.",
    ),
    "budget_hold_ended": Kind(
        "The task reached its spend limit, and Muxxy may not raise it further.",
        "Muxxy ends the wait, and the task goes on from where it stands.",
    ),
    "budget_hold_ceiling": Kind(
        "The task is paused: its next run needs more than any one task may spend.",
        "End the task, or first raise the most one task may spend in the task policy.",
    ),
    # A budget hold names the one budget that lifts it (budget_request.held_for): the task's limit, or the goal's.
    "budget_hold": Kind(
        "The task is paused at its spend limit.",
        "Raise its spend limit to carry on, or end the task.",
    ),
    "budget_hold_goal": Kind(
        "The task is paused: its goal has too little budget left for the next run.",
        "Raise the goal's budget to carry on, or end the task.",
    ),
    "review_hold": Kind(
        "The review asks for changes, and the fix run waits for you.",
        "Dismiss findings that are wrong, or let the fix run start now.",
    ),
    "operator_review": Kind(
        "You took over this review round.", "Submit your verdict, or give the review back to the agent."
    ),
    "workflow_change": Kind(
        "The task changed a workflow file, which GitHub runs with the repository's secrets once it is pushed.",
        "Approve and push the change if it is right, or cancel the task.",
    ),
    "working": Kind("The task is running.", "Muxxy says when it needs anything."),
    "starting": Kind("The task was started.", "Its run begins once Muxxy gives it a sandbox."),
    "goal_planning": Kind("The task's goal is still planning.", "Approve the goal's plan to let it start."),
    "goal_not_active": Kind(
        "The task's goal is {goal}, so the task does not start.", "Resume the goal to let it start."
    ),
    "paused_goal_waits": Kind("The task's goal is paused.", "Resume the goal, and Muxxy goes on with it."),
    "queued": Kind("The task is queued.", "Muxxy starts it as soon as there is room."),
    "blocked_on_stuck": Kind(
        "The task waits on {key}, whose task has stopped.",
        "Retry or fix that task from the goal's page, and this one is queued once {key} closes.",
    ),
    "blocked_on_outside": Kind(
        "The task waits on {key}, whose task waits on {system_name}.",
        "Both go on when it recovers, with nothing needed from you.",
    ),
    "blocked_on_unheld": Kind(
        "The task waits on {key}, which is in no goal, so nothing is working on it.",
        "Add {key} to a goal, or close it if it is done.",
    ),
    "blocked": Kind("The task waits on other issues.", "Muxxy queues it once they close."),
    "blocked_no_goal": Kind(
        "The task waits on other issues and has no goal, so nothing will queue it.",
        "Cancel it, and make it again without the dependency once the other issues are done.",
    ),
    "pull_request_ended": Kind("{Pr} was {state}.", "Muxxy ends the task."),
    "pull_request_ended_running": Kind("{Pr} {state} outside Muxxy.", "Muxxy stops the task's run and ends the task."),
    "parked_no_pull_request": Kind(
        "The task's run ended with work to merge, and it has no pull request.",
        "Start it over to open one, or cancel it.",
    ),
    "retry_after_outside_review": Kind(
        "The system the review of {pr} was waiting on is back.", "Muxxy sends it back to review now."
    ),
    "review_stopped": Kind(
        "The review of {pr} stopped on a problem outside the task, not on its findings.",
        "Muxxy sends it back to review now.",
    ),
    # A review run that gave no verdict for a reason of its own run (supervisor/failures.py REVIEWER_STOPS).
    "review_no_verdict_again": Kind(
        "A review run of {pr} ended without a verdict.", "Muxxy sends it back to review now."
    ),
    "review_no_verdict_waiting": Kind(
        "A review run of {pr} ended without a verdict.", "Muxxy sends it back to review at {at}."
    ),
    "retry_waiting_review": Kind(
        "The review of {pr} stopped on a problem outside the task.", "Muxxy sends it back to review at {at}."
    ),
    "review_clean_conflict_resolve": Kind(
        "The review of {pr} passed, and a conflict with the default branch kept it from merging.",
        "Muxxy resolves the conflict, and it merges once a review passes.",
    ),
    "review_clean_unmerged_merge": Kind(
        "The last review of {pr} passed, and it has not merged.", "Muxxy merges it once its checks pass."
    ),
    "review_clean_conflict": Kind(
        "The review of {pr} passed, and a conflict with the default branch kept it from merging.",
        "Resolve the conflict and merge: a fix run resolves it, and it merges once a review passes.",
    ),
    "review_clean_unmerged": Kind("The last review of {pr} passed, and it has not merged.", "Merge it."),
    # A review that passed, whose loop then stopped on a cause of its own, such as a spend limit or an outage: the ask
    # for its merge says that cause too (`why_stopped`, supervisor/rules.py _why_stopped).
    "review_clean_conflict_stopped": Kind(
        "The review of {pr} passed, but it conflicts with the default branch, and {why_stopped}.",
        "Resolve the conflict and merge: a fix run resolves it, and it merges once a review passes.",
    ),
    "review_clean_unmerged_stopped": Kind("The last review of {pr} passed, but {why_stopped}.", "Merge it."),
    "review_unresolved_fix_again": Kind("The review of {pr} still has findings after its fixes.", STRONGER_ROUNDS),
    # A fix round asked only for failed checks changed nothing, and they failed the same way when run once more
    # (supervisor/failures.py CHECKS_STILL_FAIL): no review found anything.
    "checks_still_fail_fix_again": Kind(
        "The checks of {pr} still fail after a fix round that changed nothing.", STRONGER_ROUNDS
    ),
    "review_unresolved_conflict_fix": Kind(
        "The review of {pr} did not pass, and it conflicts with the default branch.",
        "Muxxy resolves the conflict and sends it back to review.",
    ),
    "start_over_conflict": Kind(
        "{Pr} conflicts with the default branch, and its fix runs did not resolve it.",
        "Muxxy closes it and starts the task over from the current default branch.",
    ),
    "review_unresolved_conflict": Kind(
        "The review of {pr} did not pass, and it conflicts with the default branch.",
        "Resolve the conflict and merge: a fix run resolves it, and it merges once a review passes.",
    ),
    "start_over_unresolved": Kind(
        "The review of {pr} did not pass, and its fix rounds are used up.",
        "Muxxy closes it and starts the task over from the current default branch.",
    ),
    "review_unresolved": Kind("The review of {pr} did not pass, and its fix rounds are used up.", RETRY_OR_MERGE),
    # A review loop that stopped on a cause that is not a review's findings (supervisor/failures.py FINDINGS): what
    # stopped it and what lets it go on, as its card says them (`stop`).
    "review_ended_by_cause": Kind("{stopped}", "{goes_on}"),
    # Checks that still fail after a fix round that changed nothing, once a stronger model has tried or may not
    # (supervisor/rules.py _still_fail): the cause and the steps as its card says them, and where the fix run's answer
    # is, which usually says why the check fails.
    "checks_still_fail_ask": Kind(
        "{stopped}", "{goes_on}", "The fix run's answer is in the pull request's description."
    ),
    "merge_held": Kind(
        "The review of {pr} passed, and it changes files that run with Muxxy's own access once merged.",
        "Press Merge if the change to those files is right.",
    ),
    "security_refused": Kind(
        "A security review still refused {pr} after its one fix run.",
        "Press Merge if the change is right, or cancel the task.",
    ),
    "merge_unreviewed": Kind(
        "No model could review {pr}, so you decide whether it merges.",
        "Press Merge if the change is what you want.",
        "A sysadmin can add another model under AI models, Review a pull request.",
    ),
    "ready": Kind("The review of {pr} passed, and its goal leaves merging to you.", "Merge it."),
    "ready_conflict": Kind(
        "The review of {pr} passed, and it conflicts with the default branch now.",
        "Press Resolve and merge: a fix run resolves the conflict, and it merges once a review passes.",
    ),
    "ready_checks_failed": Kind(
        "The review of {pr} passed, and its checks have failed since.",
        "Press Merge to try the merge: if GitHub refuses, the task's page says why.",
    ),
    # A check that stopped is no failure of the change: the words come from the checks' data (_Facts, CHECK_WORDS).
    "ready_check_stopped": Kind(
        "The review of {pr} passed, and then {check} stopped before finishing: {why}.",
        "Retry the task to run {check} again, or press Merge.",
    ),
    "merge_blocked": Kind(
        "Every check {pr} needs passed, and GitHub still refuses the merge.",
        "Give what GitHub wants on the pull request, such as an approval, then press Merge.",
    ),
    "merge_wait_stale": Kind(
        "The merge of {pr} has waited a day on {on}.", "Press Restart checks to run its checks again, or press Merge."
    ),
    "merge_waiting": Kind("The merge of {pr} waits on {on}.", "Muxxy merges it once GitHub says it can."),
    "merge_refused": Kind(
        "GitHub says {pr} can merge, and refused the merge when Muxxy asked.",
        "Press Merge to try again: if GitHub refuses, the task's page says why.",
    ),
    "merge_due": Kind("{Pr} can merge now.", "Muxxy merges it."),
    "merge_tries_used": Kind(
        "{Pr} keeps stopping on {on}, and Muxxy has sent it back for fixes as often as it may.",
        "Merge it, retry it or cancel the task.",
    ),
    # A check stopped, and the Task Manager has no send-back left to run it again with (rules._stopped_check). Retry
    # comes first, as its buttons do (supervisor/moves.py).
    "merge_check_stopped_tries_used": Kind(
        "{check} stopped on {pr} after its review: {why}.",
        "Retry the task to run {check} again, press Merge, or cancel the task: Muxxy has used its own tries.",
    ),
    "merge_conflict": Kind(
        "{Pr} conflicts with the default branch.", "Muxxy resolves the conflict and merges it once a review passes."
    ),
    "merge_checks_failed": Kind(
        "The checks of {pr} failed after its review.", "Muxxy runs them again, and fixes what still fails."
    ),
    "merge_check_stopped": Kind(
        "{check} stopped on {pr} after its review: {why}.",
        "Muxxy runs {check} again, and keeps the review that passed.",
    ),
    "merge_waits_for_base": Kind(
        "The checks that fail on {pr} also fail on the default branch.", "Muxxy merges it once they pass there."
    ),
    "checks_missing_waiting": Kind(
        "GitHub has not started the checks {pr} needs ({checks}) yet.", "The merge waits for them."
    ),
    "checks_missing": Kind(
        "GitHub never started the checks {pr} needs ({checks}).", "Muxxy closes and reopens it to start them."
    ),
    "checks_missing_restarted": Kind(
        "GitHub has not run {checks} on {pr}, even after Muxxy closed and reopened it.",
        "Press Restart checks to try again, or start the task over.",
    ),
    # A review loop that ended on a pull request's check that stopped, where no failure was the work's, and a person
    # is asked (supervisor/failures.py CHECK_ASKS). The run records the cause as its kind, and the Task Manager decides
    # by it, so each has one sentence. The words come from the check's data (_Facts): {times} is "twice" when Muxxy
    # started it again at that commit.
    "check_stopped": Kind(
        "{check} stopped {times} before it finished: {why}.",
        "Retry the task to start the check again and go on to its review, or cancel it.",
    ),
    "check_limit_unknown": Kind(
        "{check} stopped {times} at its {limit} time limit{in_step}, and Muxxy has no usual time to judge the limit by.",
        "Retry the task to start the check again and go on to its review, or cancel it.",
    ),
    # A time limit that is too low is the repo's: the task waits for it, and nobody is asked about the task
    # (supervisor/rules.py _limit_low). What needs the operator lists the repo's limit once (planner/check_limits.py).
    # {limit_low} is the one wording of a limit that is too low (limit_too_low).
    "check_limit_low": Kind(
        "{limit_low}.", "Muxxy waits for the repo's time limit to be raised, then runs the check again."
    ),
    # The same, while the issue that raises the limit is open: {key} names it.
    "check_limit_raising": Kind(
        "{limit_low}.", "Muxxy waits for {key}, which raises the limit, then runs the check again."
    ),
    # The default branch changed a workflow file the task's branch does not have: the Task Manager sends the task back
    # through its review loop, whose wait runs the check again on the new files.
    "check_limit_raised": Kind(
        "The default branch changed a workflow file since {check} stopped at its time limit.",
        "Muxxy sends {pr} back through its checks, so {check} runs again with the new file.",
    ),
    # --- What a task's run says as it moves (run_service/workflows.py) ---
    "run_started": Kind("The task's run started.", "Muxxy says when it needs anything.", "This is try {retries}."),
    "paused_with_goal": Kind("Its goal is paused.", "This task keeps its work and goes on when the goal resumes."),
    "resumed_with_goal": Kind("Its goal resumed.", "This task goes on from where it stopped."),
    "attempts_to_pick": Kind("{count} attempts finished.", "Compare them and pick one to go on with."),
    "security_checking": Kind(
        "The task changed {files}.", "Another model checks the change for security before it is pushed."
    ),
    "security_fixing": Kind(
        "A security review did not pass the change to {files}.", "A fix run is working on what it found."
    ),
    # {fixes_by}: who makes its fixes, when its floor rose above the tier its work was written at (FIXES_BY). A task sent
    # back whose last review passed at its pull request's head keeps that verdict, and only its checks run again
    # (run_service/workflows.py _resume): back_to_checks. back_to_review is for one that will be reviewed.
    "back_to_review": Kind("{Pr} is open again{fixes_by}.", "Its checks and a review come next."),
    "back_to_checks": Kind(
        "{Pr} is open again{fixes_by}.",
        "Its last review passed, and it has not changed since, so only its checks run again.",
    ),
    "waiting_for_checks": Kind("{Pr} is open.", "Muxxy waits for its checks."),
    "reviewing": Kind("The checks of {pr} {checks_found}.", "Review {round} is running."),
    "base_in_review_stands": Kind(
        "Muxxy merged the latest {base} into {pr}, and the pull request's own changes are the same as at its last "
        "review.",
        "That review still holds, so only its checks run again.",
    ),
    "base_in_review_again": Kind(
        "Muxxy merged the latest {base} into {pr}, and {base} had changed lines next to the pull request's own "
        "changes in {files}.",
        "Its checks and a new review run.",
    ),
    "fixing_checks": Kind("Checks failed on {pr}: {checks}.", "A fix run is working on them."),
    # What the wait for a pull request's checks, and the default branch's repair for a task, says when it runs checks
    # again (run_service/activities.py), on the task's path as a remedy_applied event: `what` is its because, `next`
    # its did and `more` its next (remedy_words). The facts are the checks' data (named, started_facts), worded by
    # CHECK_WORDS. The commit stays in the ledger's finding and out of the words.
    "checks_started": Kind(
        "{check} stopped {stopped_how}.",
        "Muxxy started {it} again.",
        "If a check stops again, Muxxy tells you, or sends a fix run when the change makes it run too long.",
    ),
    "checks_rerun": Kind(
        "{check} failed.",
        "Muxxy ran {it} again, since a check can fail by chance.",
        "A check that fails again goes to a fix run.",
    ),
    # Run once more because the fix round asked only for the failed checks changed nothing (checks_again.UNCHANGED).
    "checks_once_more": Kind(
        "{check} failed, and the fix run asked to fix {it} changed nothing.",
        "Muxxy ran {it} once more, to see whether the failure repeats.",
        "If it does, the Task Manager takes the next step.",
    ),
    # Started again by closing and reopening the pull request, since the base has workflow files the branch lacks
    # (checks_again.restart).
    "checks_restarted": Kind(
        "{ended}, and {base} has workflow changes this branch lacks.",
        "Muxxy closed and reopened {pr}, so its checks start from the new workflow files.",
        "A check that fails again goes to a fix run, and one that stops again goes to you.",
    ),
    "base_checks_rerun": Kind(
        "{check} failed on the default branch.",
        "Muxxy ran {it} again, since a check can fail by chance.",
        "If a check fails again, Muxxy starts one task to fix the default branch.",
    ),
    "base_checks_started": Kind(
        "{check} stopped on the default branch {stopped_how}.",
        "Muxxy started {it} again.",
        "If a check stops again, Muxxy tells you, or starts a fix task when the branch's code makes it run too long.",
    ),
    "fixing_findings": Kind("Review {round} of {pr} asked for changes.", "A fix run is making them."),
    "fixing_security": Kind("A security review asked for changes to {pr}.", "A fix run is making them."),
    "merge_checks_waiting": Kind("{Pr} merged.", "Muxxy waits for the checks on the default branch."),
    "merge_checks_fixing": Kind(
        "{Pr} merged, and then {checks} failed on the default branch.", "A fix run is working on it."
    ),
    "waiting_for_base": Kind(
        "The review of {pr} passed, and the default branch's checks {how}.", "Muxxy merges it once they pass."
    ),
    "resolving_conflict": Kind("{Pr} conflicts with the default branch.", "A fix run is resolving the conflict."),
    "conflict_resolved": Kind(
        "The conflict of {pr} with the default branch is resolved.", "Its checks and a review come next."
    ),
    "run_canceled": Kind("The task was canceled.", "Its run stopped."),
    "pull_merged_outside": Kind("{Pr} merged outside Muxxy.", "Muxxy stopped the task's run and closed the task."),
    "pull_closed_outside": Kind(
        "{Pr} closed outside Muxxy without merging.",
        "Muxxy stopped the task's run and canceled the task.",
        "Retry the task to take the work up again.",
    ),
    "run_error": Kind(
        "The task's run stopped on an error Muxxy did not expect.", "The Task Manager reads it and takes the next step."
    ),
    "run_code_host_error": Kind(
        "GitHub refused what the task's run asked of it.", "The Task Manager reads why and takes the next step."
    ),
    "run_no_model_key": Kind("The task has no model key to run with.", "Add a model key, then retry the task."),
    "run_config_error": Kind(
        "The task's run could not start: its harness profile or model is not set up.",
        "Once a sysadmin fixes the setting, retry the task.",
    ),
    "run_system_down": Kind(
        "A system the task's run needs stopped answering.", "The Task Manager retries it once that system is back."
    ),
    "run_cleanup_failed": Kind(
        "Run {run} failed, and its cleanup failed too, so Muxxy counts the run's whole {usd} spend limit as spent.",
        "Retry the task to run it again with its full spend limit.",
        "Muxxy could not learn what the run spent, so the task and its goal count the most it could spend.",
    ),
    "run_disk_limit": Kind(
        "Muxxy stopped the task's run because it wrote more to disk than one run may.",
        "Edit the issue so the task writes less, or ask a sysadmin to raise RUN_DISK_LIMIT_GB, then retry the task.",
    ),
    "goal_budget_ended": Kind(
        "The goal had no budget left for the task's runs, and {ended}.", "Raise the goal's budget, then retry the task."
    ),
    "spend_limit_used": Kind(
        "The task spent its {usd} spend limit after {runs} runs.",
        "The Task Manager raises the limit if its rules allow, or asks you.",
    ),
    "run_ended_for_good": Kind(
        "Run {run} stopped, and the task cannot go on from it.", "The Task Manager takes the next step."
    ),
    "every_candidate_failed": Kind(
        "Every model the task could run on failed, after {runs} runs.",
        "The Task Manager retries it if the cause was outside the task.",
    ),
    "nothing_changed": Kind(
        "Run {run} finished and changed nothing.",
        "The Task Manager takes the next step, starting with a stronger model.",
    ),
    "sandbox_blocked": Kind(
        "The task's run stopped: {what}",
        "It needs {needs}, so edit the issue to do without it, or ask a sysadmin to allow it in the sandbox, then retry "
        "the task.",
    ),
    "needs_work": Kind("The task needs another change merged first: {change}", "Muxxy waits for that change to merge."),
    "no_attempt_finished": Kind(
        "None of the task's {count} attempts finished.", "The Task Manager takes the next step."
    ),
    "workflow_change_insecure": Kind(
        "A security review did not pass the change to {files}, so nothing was pushed.",
        "The Task Manager takes the next step.",
    ),
    "workflow_change_no_verdict": Kind(
        "The security review of the change to {files} {gave_no_verdict}, so nothing was pushed.",
        "The Task Manager takes the next step.",
    ),
    "workflow_change_not_approved": Kind(
        "Nobody approved the change to {files} within a day, so nothing was pushed.",
        "Retry the task to ask again, or cancel it.",
    ),
    "fix_spend_used": Kind(
        "The task used up its spend limit before fix round {round} of {pr}.", "The Task Manager takes the next step."
    ),
    "fix_unfinished": Kind("Fix round {round} of {pr} did not finish.", "The Task Manager takes the next step."),
    # {asked_for}: what the round was asked to fix (ASKED_FOR); a record from before it was kept says nothing of it.
    "fix_changed_nothing": Kind(
        "Fix round {round} of {pr}{asked_for} changed nothing.", "The Task Manager takes the next step."
    ),
    # A fix round asked only for failed checks changed nothing, and they failed the same way when run once more.
    "checks_still_fail": Kind(
        "Fix round {round} of {pr} changed nothing, and the checks it was asked to fix still fail: {checks}.",
        "The Task Manager takes the next step.",
        "The fix run's answer is in the pull request's description.",
    ),
    "conflict_unresolved": Kind(
        "{Pr} conflicts with the default branch, and {rounds} fix runs did not resolve it.",
        "The Task Manager starts it over or asks you.",
    ),
    "security_no_verdict": Kind(
        "The security review of {pr} {gave_no_verdict}, so it did not merge.",
        "The Task Manager takes the next step.",
    ),
    "review_no_verdict": Kind("Review {round} of {pr} {gave_no_verdict}.", "The Task Manager takes the next step."),
    "insecure_no_round": Kind(
        "A security review did not pass {pr}, and no fix round was left.", "The Task Manager takes the next step."
    ),
    "clean_conflict_no_round": Kind(
        "The review of {pr} passed, and it conflicts with the default branch with no fix round left.",
        "The Task Manager resolves the conflict next.",
    ),
    "fix_rounds_used": Kind(
        "The review of {pr} used its {rounds} fix rounds without passing.", "The Task Manager takes the next step."
    ),
    "review_loop_stopped": Kind(
        "The review of {pr} stopped on an error.",
        "The Task Manager sends it back to review if the cause was outside the task.",
    ),
    # The review loop ended on a pull request's check that stopped while GitHub Actions was down, or failed then with
    # its run again still due (supervisor/failures.py of_check): no review ran, and no fix run started.
    "checks_stopped_outside": Kind(
        "{check} stopped while GitHub Actions was down.",
        "The Task Manager sends it back to review once Actions is back.",
    ),
    "unreviewed": Kind("No model could review {pr}.", "Press Merge if the change is what you want."),
    "ready_for_merge": Kind("The review of {pr} passed, and its goal leaves merging to you.", "Press Merge."),
    # Serves runs from before System health fixes stopped waiting for off hours: the RunTask workflow still names
    # it behind its merge-off-hours-said patch, so those runs replay.
    "ready_off_hours": Kind(
        "The review of {pr} passed, and Muxxy merges it at {opens}.",
        "System health fixes merge in off hours, so they deploy outside work hours.",
    ),
    "ready_no_goal": Kind("The review of {pr} passed, and it has no goal that merges it.", "Press Merge."),
    "held_for_operator": Kind(
        "The review of {pr} passed, and it changes files that run with Muxxy's own access once merged.",
        "Press Merge if the change to those files is right.",
    ),
    "merge_refused_by_github": Kind(
        "The review of {pr} passed, and GitHub would not merge it.", "The Task Manager handles the merge next."
    ),
    # GitHub refused the merge while a check on the head had stopped (supervisor/failures.py CAUSES). The run's
    # reason is these words too (run_service/workflows.py _refused).
    "merge_refused_check_stopped": Kind(
        "GitHub would not merge {pr}, because {check} stopped before finishing.", "Muxxy runs {check} again."
    ),
    "base_failing": Kind(
        "The review of {pr} passed, and the default branch's checks fail.",
        "Muxxy is fixing the default branch, and merges this once the branch's checks pass.",
    ),
    "base_pending": Kind(
        "The review of {pr} passed, and the default branch's checks {how} after {minutes} minutes.",
        "The Task Manager merges it once they pass.",
    ),
    "merged": Kind("{Pr} merged.", "Its checks on the default branch {checks_found}."),
    "merged_before": Kind("{Pr} had already merged.", "The task is done."),
    "already_done": Kind("The default branch already has this work.", "The task is done."),
    "needs_person": Kind("No change to the code can do this work.", "Its issue waits for a person to take the step."),
    "planned": Kind("The planning run finished.", "The planner adds its drafts to the goal's plan."),
    "smoke_finished": Kind("The smoke run finished.", "The deploy goes on."),
    "run_finished": Kind("The run finished.", "Nothing more is needed."),
    "merge_checks_pending": Kind(
        "{Pr} merged, and its checks on the default branch did not finish in 120 minutes.",
        "The Task Manager takes the next step.",
    ),
    "merge_checks_fix_nothing": Kind(
        "{Pr} merged, and {checks} failed on the default branch, and its fix changed nothing.",
        "The Task Manager takes the next step.",
    ),
    "merge_checks_no_output": Kind(
        "{Pr} merged, and {checks} failed on the default branch with no output to fix.",
        "The Task Manager runs the checks again.",
    ),
    "merge_checks_rounds_used": Kind(
        "{Pr} merged, and {checks} still fail on the default branch with the fix rounds used up.",
        "The Task Manager takes the next step.",
    ),
    "merge_checks_spend_used": Kind(
        "{Pr} merged, and {checks} failed on the default branch with the spend limit used up.",
        "The Task Manager takes the next step.",
    ),
    "merge_checks_fix_unfinished": Kind(
        "{Pr} merged, and the fix for {checks} on the default branch did not finish.",
        "The Task Manager takes the next step.",
    ),
    "merge_fix_unresolved": Kind(
        "The fix for {checks} after {pr} did not merge.", "The Task Manager takes the next step."
    ),
    # --- What a goal's page says of work it waits for (served with the goal: `awaited`) ---
    "goal_tasks_awaited": Kind("The goal has no tasks yet.", "Muxxy makes its tasks at {sweep}."),
    "goal_plan_awaited": Kind("Muxxy is planning this goal.", "Its tasks appear here once you approve the plan."),
    "goal_plan_awaited_yolo": Kind(
        "Muxxy is planning this goal.", "It approves the plan itself, and then its tasks appear here."
    ),
    "goal_plan_only_awaited": Kind(
        "Muxxy is planning this goal.",
        "Approving the plan writes its issues, and nothing is built until you choose Build this plan.",
    ),
    "goal_issues_awaited": Kind(
        "Muxxy picks up an issue for this goal at {sweep}.",
        "Press Check for new issues now to read the goal's issues right away.",
    ),
}

# The kinds a goal is served with, which no workflow or rule records.
GOAL_KINDS = frozenset(
    {
        "goal_tasks_awaited",
        "goal_plan_awaited",
        "goal_plan_awaited_yolo",
        "goal_plan_only_awaited",
        "goal_issues_awaited",
    }
)

# The kinds the Task Manager records (supervisor/rules.py), and those a task's run records (run_service/workflows.py).
RUN_KINDS = frozenset(list(KINDS)[list(KINDS).index("run_started") :]) - GOAL_KINDS
DECISION_KINDS = frozenset(KINDS) - RUN_KINDS - GOAL_KINDS

# Kinds that no task records: what a page says of the system itself. They are served like the task kinds above.
HEALTH_KINDS: dict[str, Kind] = {
    "supervisor_check_failed": Kind(
        "The Task Manager's last check of the tasks failed.",
        "It checks again at {at}.",
    ),
}
_KNOWN: dict[str, Kind] = {**KINDS, **HEALTH_KINDS}


def _scrub(text: str) -> str:
    """The reason with every piece a person never needs taken out (`INTERNALS`)."""
    for internal in INTERNALS:
        text = internal.takes.sub(internal.put, text)
    text = re.sub(r"\(\s*\)", "", text)
    text = re.sub(r"\s+([,.;:])", r"\1", text)
    text = re.sub(r"\b(?:at|on|by|with|from)\s*(?=[;.,]|$)", "", text)
    text = re.sub(r"[,:]\s*(?=[;.]|$)", "", text)
    return re.sub(r"\s{2,}", " ", text).strip(" ;,:")


_log = logging.getLogger(__name__)


# Ids and issue refs a caller needs, held out of a scrub (`INTERNALS`): a UUID (whose last part the hex pattern would
# take), an issue ref, a one-letter-prefixed id and a template's placeholder.
_KEEP = re.compile(
    r"\b[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}\b"
    r"|\b[a-z]+:[\w.-]+/[\w.-]+#\d+|\b[a-z]-[0-9a-f]{12}\b|\{[\w-]+\}"
)


def _needed_out(text: str) -> str:
    """The text less what a caller needs and is no internal: the ids and refs `_KEEP` holds, and a value in a code
    span, such as the call a remedy names. tests/conftest.py reads an error's text the same way."""
    return _CODE_SPAN.sub("", _KEEP.sub("", text))


def _internals_out(text: str) -> str:
    """The text with the internals an error's text drops taken out (`INTERNALS`), and what a caller needs
    (`_needed_out`) held out of the scrub."""
    kept: list[str] = []

    def hold(m: re.Match[str]) -> str:
        kept.append(m.group(0))
        return f"\x00{len(kept) - 1}\x00"

    text = _KEEP.sub(hold, _CODE_SPAN.sub(hold, text))
    for internal in INTERNALS:
        if internal.in_errors:
            text = internal.takes.sub(internal.put, text)
    text = re.sub(r"\s+([,.;:])", r"\1", text)
    # The colon that led to a request line taken out: "refused: PUT /x answered 405." reads "refused."
    text = re.sub(r"[,:]\s*(?=[;.]|$)", "", text)
    text = re.sub(r"\s{2,}", " ", text).strip(" ;,:")
    return re.sub(r"\x00(\d+)\x00", lambda m: kept[int(m.group(1))], text)


def scrub_detail(detail: str) -> str:
    """An HTTPException's detail with the internals taken out. The last sentence is the remedy, kept whole when it
    holds none (`leaks`, past what a caller needs): many raise sites put the raw error last, and that is scrubbed
    like the rest. A detail that is all internals answers the family's plain words (errors.NO_TEXT), never as it
    was raised."""
    parts = sentences(detail)
    remedy = parts[-1] if len(parts) > 1 and not leaks(_needed_out(parts[-1])) else ""
    head = _internals_out(" ".join(parts[:-1] if remedy else parts))
    if head and head[-1] not in ".!?" and remedy:
        head += "."
    return " ".join(x for x in (head, remedy) if x) or errors.NO_TEXT


def install_scrubber(app: FastAPI) -> None:
    """Install the one HTTPException handler every service shares: it logs the detail as raised and answers
    with it scrubbed."""

    @app.exception_handler(StarletteHTTPException)
    async def scrubbed(request: Request, err: StarletteHTTPException):
        if isinstance(err.detail, str) and err.detail and err.status_code in (502, 503, 504):
            # A route whose own dependency did not answer: Muxxy waits it out.
            _log.warning(
                "%s %s could not answer, with %s: %s",
                request.method,
                request.url.path,
                err.status_code,
                err.detail,
                extra={"problem": "outside"},
            )
        elif isinstance(err.detail, str) and err.detail and err.status_code >= 500:
            # A route that failed and said so: Muxxy's own code did not do what was asked.
            _log.error(
                "%s %s failed with %s: %s",
                request.method,
                request.url.path,
                err.status_code,
                err.detail,
                extra={"problem": "defect"},
            )
        elif isinstance(err.detail, str) and err.detail:
            # A route refusing a request and saying why: the person changes the request.
            _log.warning(
                "%s %s answered %s: %s",
                request.method,
                request.url.path,
                err.status_code,
                err.detail,
                extra={"problem": "person"},
            )
        if isinstance(err.detail, str) and err.detail:
            err = StarletteHTTPException(err.status_code, scrub_detail(err.detail), headers=err.headers)
        return await http_exception_handler(request, err)

    # An error of the one family (meta_harness.errors) that reaches the edge answers by its kind.
    app.add_exception_handler(errors.MuxxyError, errors.answer)
    app.state.scrubs_details = True


def _clauses(text: str, detail: str) -> str:
    """The clauses a person reads at this level of detail: the last says where things stand now, so low keeps
    it alone, medium adds the one before, high keeps them all."""
    parts = [p.strip() for p in re.split(r";\s+", text) if p.strip()]
    keep = {"low": 1, "medium": 2}.get(detail, len(parts))
    return "; ".join(parts[-keep:]) if parts else ""


def _words(text: str, most: int) -> str:
    """At most `most` words, cut at a sentence's end where one falls inside."""
    words = text.split()
    if len(words) <= most:
        return text
    cut = " ".join(words[:most])
    end = max(cut.rfind(". "), cut.rfind("? "))
    # A cut after a sentence's own stop drops the stop, so the text never ends with a period and an ellipsis.
    return cut[: end + 1] if end > len(cut) // 3 else cut.rstrip(",;:.") + "…"


def _tone(text: str, tone: str) -> str:
    """Contractions for a casual voice, none for a formal one."""
    for full, short in _CASUAL:
        if tone == "casual":
            text = re.sub(rf"\b{full}\b", short, text)
            text = re.sub(rf"\b{full.capitalize()}\b", short.capitalize(), text)
        elif tone == "formal":
            text = re.sub(rf"\b{short}\b", full, text)
            text = re.sub(rf"\b{short.capitalize()}\b", full.capitalize(), text)
    return text


def _sentence(text: str) -> str:
    """Capitalized, ending in a stop."""
    if not text:
        return text
    text = text[0].upper() + text[1:]
    return text if text[-1] in ".?!…" else text + "."


_OUTSIDE = frozenset(outside.says(system) for system in outside.SYSTEMS)


# What stopped a failed task, by its diagnosis (supervisor/explain.py), and what would let it go on: its own work,
# a system on Muxxy's side (infrastructure) or the model provider (model). The last is for a task with no diagnosis.
# A diagnosis whose kind is not here says its own cause and fix (`stop`).
STOPS: dict[str, tuple[str, str]] = {
    "cut_off": (
        "The task's run was cut off: the model's reply hit its output limit before it made the change.",
        "Retry it. If it is cut off again, split the issue.",
    ),
    "no_change": (
        "The task's run changed no files.",
        "Say in the issue what to change, with the file when you know it, then retry it.",
    ),
    "limit": (
        "The task's run stopped at its turn or time limit before it finished.",
        "Split the issue, or raise the run's limit, then retry it.",
    ),
    "spend_limit": ("The task used up its spend limit.", "Retry it with a higher limit, or split the issue."),
    "config": (
        "The task's run could not start: a setting is wrong.",
        "Ask a sysadmin to fix the setting, then retry it.",
    ),
    "fix_rounds": (
        "The review still asked for changes after its fix rounds.",
        "Merge it as it is, retry it for more fix rounds, or fix the findings on its branch.",
    ),
    "no_verdict": ("A review run ended without a verdict.", "Retry it to review it again."),
    "grant_refused": (
        "The HTTP Gateway refused the run's request to call a model.",
        "Ask a sysadmin to check the gateway's models, then retry it.",
    ),
    "infrastructure": (
        "A system the task's run needs stopped answering.",
        "Retry the task. If it fails again, its page links the warnings and errors logged for it.",
    ),
    "model": ("Every model tried for the task failed.", "Retry the task once the provider answers again."),
    "": ("The task failed, and Muxxy could not tell why from its record.", "Retry it, or cancel it."),
}


# What stopped a task set aside, by the situation it stopped in (supervisor/rules.py SETS_ASIDE), for a record
# that has a cause and no stop. A review's own sentence also counts its open findings (`_open_findings`).
CAUSES: dict[str, tuple[str, str]] = {
    "failed": ("The task failed.", "Retry it, or cancel it."),
    "failed_long_ago": ("The task failed some time ago and was not retried.", "Retry it, or cancel it."),
    "failed_retries_used": ("The task failed after all its retries.", "Retry it again, or cancel it."),
    "failed_retry_off": ("The task failed, and the task policy turns off Muxxy's retries.", "Retry it, or cancel it."),
    "failed_restarts_used": (
        "The task failed after every restart of the Muxxy service running it.",
        "Retry it, or cancel it.",
    ),
    "review_clean_conflict": (
        # Its review passed at its pull request's current commit, with or without a conflict, and what stopped its loop
        # after, when it was a cause of its own (`passed_but`): a Merge resolves any conflict first.
        "{passed_but}",
        "Merge it: Muxxy resolves any conflict first.",
    ),
    # Its record names what stopped it (`stop`), which says it in place of this.
    "review_ended_by_cause": ("The task's review stopped before a review passed.", "Retry it, or cancel it."),
    "checks_still_fail": ("The task's checks still fail after a fix round that changed nothing.", RETRY_OR_MERGE),
    "merge_held": ("GitHub holds the pull request back from merging.", "Clear what holds it, then retry the task."),
    "merge_refused": ("GitHub refused to merge the pull request.", "Fix what it refused on, then retry the task."),
    "merge_wait_stale": (
        "The pull request waited too long to merge.",
        "Retry the task, or merge the pull request by hand.",
    ),
    "waits_for_work_stale": (
        "The task still needs another change merged first: {change}.",
        "Retry it once that change is on the default branch, or edit its issue to do without it.",
    ),
    "merge_tries_used": ("Muxxy used all its tries to merge the pull request.", "Merge it by hand, or retry the task."),
    "checks_missing_restarted": (
        "The pull request's checks did not appear, even after Muxxy restarted them.",
        "Retry the task, or check the repository's workflows.",
    ),
    "blocked_on_stuck": (
        "The task waits on another task that is stuck.",
        "Fix the other task, or retry this one.",
    ),
    "blocked_on_unheld": (
        "The task waits on another task that is not running.",
        "Retry the other task, or retry this one.",
    ),
}


def _open_findings(cause: str, count: str) -> tuple[str, str]:
    """The sentence for a review that left findings open, with their count when the record has one. A review loop
    that stopped on a cause that left no findings records none open ("0", supervisor/rules.py _stopped): its conflict
    is said alone."""
    if count == "0":
        if cause == "review_unresolved_conflict":
            return (
                "The pull request conflicts with the default branch.",
                "Resolve the conflict and merge, or start the task over.",
            )
        return CAUSES["review_ended_by_cause"]
    if count.isdigit() and int(count) > 0:
        number = int(count)
        found = "one finding" if number == 1 else f"{number} findings"
        text = f"The review left {found} open."
    else:
        text = "The review left findings open."
    if cause == "review_unresolved_conflict":
        text = text[:-1] + ", and the pull request conflicts with the default branch."
    return text, "Retry it first, or merge it as it is, or fix the findings on its branch."


# What a fix round that changed nothing was asked to fix, by the `asked` fact its record keeps (run_service/workflows.py
# _fix), as a clause after the pull request it names. A record from before the fact was kept says nothing of it.
ASKED_FOR = {
    "checks": ", asked to fix its failed checks,",
    "findings": ", asked to fix the review's findings,",
    "security": ", asked to fix the security review's findings,",
    "conflict": ", asked to resolve its conflict with the default branch,",
}


# Who makes a sent-back task's fixes, by the `fixes` fact its record keeps (run_service/workflows.py _fix_author), as a
# clause after the pull request it names: a stronger model routed at the task's floor, or the model that wrote it when
# routing gave none stronger. A task sent back with its floor where it was, and a record from before the fact, say
# nothing of it.
FIXES_BY = {
    "stronger": ", and a stronger model makes its fixes",
    "same": ", and the model that wrote it keeps making its fixes, since no stronger model could take them",
}


# Why a review or security review gave no verdict, by the cause its record names: one that never ran, since the task's
# spend limit or its goal's budget was used before it, says so. Any other cause, and a record from before causes were
# recorded, reads as one that gave none.
_NO_VERDICT = {
    failures.NO_GRANT: "did not run because the task had used up its spend limit",
    failures.GOAL_BUDGET_ENDED: "did not run because the goal had no budget left for it",
}


def stop(diagnosis: dict[str, Any] | None) -> tuple[str, str]:
    """What stopped a task and the step that lets it go on, from its diagnosis (supervisor/explain.py): the STOPS
    entry for its kind, else the diagnosis's own cause and fix, as the task's card says them. A failure no rule
    writes has its cause and fix only there. Every page, event and post that words a failure reads it here, so
    they all say what the card says, and only a task with no diagnosis gets STOPS[""]."""
    found = diagnosis or {}
    kind = str(found.get("kind") or "").split(":")[0]
    if kind in STOPS:
        return STOPS[kind]
    cause, fix = str(found.get("cause") or ""), str(found.get("fix") or "")
    return (_sentence(cause), _sentence(fix)) if cause and fix else STOPS[""]


def failure(task: dict) -> tuple[str, str]:
    """A failed task's cause and next step, from its diagnosis (`stop`): the same words its card shows. A task whose
    review passed at its pull request's current commit (failures.review_passed) has the card that asks for the
    merge."""
    from meta_harness.supervisor import explain, failures

    passed = failures.review_passed(task)
    return stop(explain.diagnose(task, "review_clean_conflict" if passed else "", failures.review_conflicts(task)))


_ON = {
    "checks_pending": "checks that have not finished",
    "unknown": "GitHub, which has not said whether it can merge",
    "conflict": "a conflict with the default branch",
    "checks_failed": "checks that failed",
    "base_failing": "checks that also fail on the default branch",
}
_FOUND = {
    "passed": "passed",
    "none": "had nothing to run",
    "inherited": "passed, apart from checks that were already failing on the default branch",
    # A merge commit's checks that stopped, where no failure was the work's: the default branch's repair has them.
    "stopped": "passed, apart from checks that stopped before they finished",
}


# Why a check stopped, in a person's words, for a stop whose host gave no words of its own (check_endings.py).
STOP_WORDS = {
    check_endings.TIME_LIMIT: "it reached its time limit",
    check_endings.REPLACED: "a newer run took its place",
    check_endings.CANCELED: "it was canceled",
    check_endings.LOST_RUNNER: "the machine running it stopped answering",
    check_endings.STALE: "GitHub gave up on it",
    check_endings.NOT_STARTED: "it never started",
    check_endings.NEEDS_ACTION: "it waits for a person to act on GitHub",
    check_endings.ERRORED: "the system running it reported an error",
}


def stop_said(stop: str, reason: str = "") -> str:
    """Why a check stopped, as a clause inside a sentence: the host's own words when it gave some, else STOP_WORDS.
    "" for a stop Muxxy does not know that came with no words."""
    words = " ".join(reason.split()).rstrip(".!?")
    if not words:
        return STOP_WORDS.get(stop, "")
    first, _, rest = words.partition(" ")
    # "The operation was canceled" reads "the operation was canceled" inside a sentence. A name keeps its capitals.
    if len(first) == 1 or first[1:].islower():
        first = first.lower()
    return f"{first} {rest}" if rest else first


def duration(seconds: int, before_noun: bool = False) -> str:
    """A check's time limit or usual time in words: whole minutes from a minute up, else seconds. before_noun: the
    form that goes before a noun, as in "its 10-minute time limit"."""
    unit, count = ("minute", max(1, round(seconds / 60))) if seconds >= 60 else ("second", max(0, int(seconds)))
    if before_noun:
        return f"{count}-{unit}"
    return f"{count} {unit}{'' if count == 1 else 's'}"


def _seconds(facts: dict[str, Any], key: str) -> int:
    """A number of seconds a record holds, as a sentence's facts carry it (a string); 0 when it holds none."""
    try:
        return int(float(facts.get(key) or 0))
    except (TypeError, ValueError):
        return 0


def times(started: str) -> str:
    """How often a check stopped, after the word "stopped", from how often Muxxy had started it again at its commit, as
    a sentence's facts carry it: text, since _filled makes each fact a string. A pull request's record keeps whether
    it was started (run_service/workflows.py _stop_facts), so True reads "True" and means once. The default branch's
    repair row keeps a count (base_repair._evidence), since an operator's rerun can start a check there more than
    once, so it reads as digits. "" when it stopped once."""
    count = 1 if started == "True" else int(started) if started.isdigit() else 0
    if count <= 0:
        return ""
    return "twice" if count == 1 else f"{count + 1} times"


# The words a sentence about a check that stopped names, from the data its record keeps (run_service/workflows.py
# _stop_facts for a pull request's, planner/actions.py base_said for the default branch's): how it stopped and the
# host's words, its limit and usual time in seconds, the step that was running, and how often Muxxy had started it
# again at that commit (`times`).
CHECK_WORDS: dict[str, Callable[[dict[str, Any]], str]] = {
    "why": lambda f: stop_said(str(f.get("check_stop") or ""), str(f.get("reason") or "")) or "GitHub did not say why",
    "limit": lambda f: duration(_seconds(f, "limit_seconds"), before_noun=True) if _seconds(f, "limit_seconds") else "",
    "usual": lambda f: (
        duration(_seconds(f, "usual_seconds")) if _seconds(f, "usual_seconds") else "more than half that long"
    ),
    "times": lambda f: times(str(f.get("started") or "")),
    "in_step": lambda f: f', in the step "{f["step"]}"' if f.get("step") else "",
    "limit_low": lambda f: _filled(_LIMIT_LOW, f),
    # The checks a sentence names, as one word: "them" for several (`named`).
    "it": lambda f: "them" if f.get("many") else "it",
    "stopped_how": lambda f: _stopped_how(f),
    "ended": lambda f: _ended(f),
}
# The one wording of a check whose time limit is too low (supervisor/failures.py of_check, CHECK_LIMIT_LOW): the
# task's record and the Task Manager's wait ({limit_low}), the repo's need, and the issue that raises the limit all
# say it through limit_too_low, so each says the same thing.
_LIMIT_LOW = "{check} stopped at its {limit} time limit, and it usually takes {usual}, so the limit is too low"


def _stopped_how(facts: dict[str, Any]) -> str:
    """How checks stopped, after the word "stopped": at their time limit, with the limit, when one limit stopped them
    all (started_facts), else before finishing, with why."""
    limit = CHECK_WORDS["limit"](facts)
    if facts.get("check_stop") == check_endings.TIME_LIMIT and limit:
        return f"at {'their' if facts.get('many') else 'its'} {limit} time limit"
    return f"before finishing: {CHECK_WORDS['why'](facts)}"


def _ended(facts: dict[str, Any]) -> str:
    """How a commit's checks ended, when some failed and some stopped (checks_restarted): the failed ones' names
    (`failed`), then the stopped ones' and how they stopped."""
    failed, stopped = facts.get("failed"), facts.get("check")
    parts = [f"{failed} failed" if failed else "", f"{stopped} stopped {_stopped_how(facts)}" if stopped else ""]
    return " and ".join(part for part in parts if part) or "Its checks ended"


def stopped_line(stop: str, reason: str = "", limit_seconds: int | None = None) -> str:
    """How one check stopped, as a sentence beside its name: "Stopped at its 10-minute time limit." when the code host
    named the limit, else "Stopped before finishing:" with why, in the host's words when it gave some. The planner
    serves it on each stopped check of a pull request's or a merge commit's checks (GET /v1/pulls/{task_id}/checks),
    so the console keeps no words for a stop. The same words as every sentence about stopped checks (_stopped_how)."""
    return _sentence(f"Stopped {_stopped_how({'check_stop': stop, 'reason': reason, 'limit_seconds': limit_seconds})}")


def stopped_line_of(check: dict[str, Any]) -> str:
    """stopped_line from what a record keeps of one stopped check: its stop, the host's reason and its time limit. A
    pull request's check as check_details gives it (GET /v1/pulls/{task_id}/checks) and a check the default branch's
    repair row keeps (run_service/base_repair.py _evidence, read by planner/repo_health.py) keep them alike."""
    return stopped_line(str(check.get("stop") or ""), str(check.get("reason") or ""), check.get("limit_seconds"))


def named(names: Sequence[str]) -> dict[str, Any]:
    """The data a sentence about checks Muxxy ran again names (CHECK_WORDS): their names, and whether there are
    several, so the sentence says "them"."""
    return {"check": list(names), **({"many": True} if len(names) > 1 else {})}


def started_facts(stopped: Sequence[Any]) -> dict[str, Any]:
    """The data a sentence about stopped checks Muxxy started again names: stopped_facts, with the time limit when one
    limit stopped them all, and whether there are several (`named`). Each item has a name, a stop, a reason and a
    limit_seconds, as a code host's CheckRun does."""
    facts = {**stopped_facts(list(stopped)), **named([check.name for check in stopped])}
    limits = {check.limit_seconds for check in stopped}
    if len(limits) == 1 and all(check.stop == check_endings.TIME_LIMIT for check in stopped):
        facts["check_stop"], facts["limit_seconds"] = check_endings.TIME_LIMIT, next(iter(limits))
    return facts


def remedy_words(kind: str, facts: dict[str, Any]) -> tuple[str, str, str]:
    """What a run of checks again says in the ledger and on the task's path (remedy_applied): why, what Muxxy did and
    what comes next. They are the kind's what, next and more, with its facts named, each a clause without its stop, as
    every remedy's words are. One kind writes all three, so they cannot disagree."""
    known = KINDS[kind]
    because, did, after = (_filled(part, facts).rstrip(".") for part in (known.what, known.next, known.more))
    return because, did, after


def limit_too_low(check: str, limit_seconds: int, usual_seconds: int) -> str:
    """A check whose time limit is too low, in one clause with no full stop: which check, its limit and its usual
    time."""
    return _filled(_LIMIT_LOW, {"check": check, "limit_seconds": limit_seconds, "usual_seconds": usual_seconds})


def stopped_facts(stopped: list[Any]) -> dict[str, Any]:
    """The data a sentence about checks that stopped names (CHECK_WORDS): their names, and how the first one the code
    host gave words for stopped, with those words. Each item has a name, a stop and a reason, as a code host's
    CheckRun and the run's StoppedCheck do. Every record of stopped checks keeps them alike: the run's
    (run_service/workflows.py _stop_facts) and the Task Manager's read of a pull request (supervisor/loop.py)."""
    first = next((check for check in stopped if check.reason), stopped[0] if stopped else None)
    return {
        "check": [check.name for check in stopped],
        "check_stop": first.stop if first else "",
        "reason": first.reason if first else "",
    }


class _Facts(dict):
    """A record's facts as a sentence names them, with plain words for any the record lacks."""

    def __missing__(self, key: str) -> str:
        number = self.get("number")
        if key == "pr":
            return f"pull request #{number}" if number else "its pull request"
        if key == "Pr":
            return f"Pull request #{number}" if number else "Its pull request"
        if key == "outside":
            return outside.says(str(self.get("system") or "temporal"))
        if key in ("stopped", "goes_on"):
            words = self._stop()
            return words[0] if key == "stopped" else words[1]
        if key == "checks_found":
            return _FOUND.get(str(self.get("found") or "passed"), "passed")
        if key == "on_words":
            return _ON.get(str(self.get("on") or ""), "its checks")
        if key in CHECK_WORDS:
            return CHECK_WORDS[key](self)
        if key == "gave_no_verdict":
            return _NO_VERDICT.get(str(self.get("cause") or ""), "gave no verdict")
        if key == "asked_for":
            return ASKED_FOR.get(str(self.get("asked") or ""), "")
        if key == "fixes_by":
            return FIXES_BY.get(str(self.get("fixes") or ""), "")
        if key == "why_stopped":
            # What stopped a review loop after its review passed, as its card says it, without the card's step: a
            # clause, to follow "but".
            why = {
                "kind": self.get("why_stop") or "",
                "cause": self.get("why_stop_cause"),
                "fix": self.get("why_stop_fix"),
            }
            return _as_clause(stop(why)[0]) if why["kind"] else ""
        if key == "passed_but":
            why = self["why_stopped"]
            return (
                f"The review passed, but {why}." if why else "The review passed, and the pull request has not merged."
            )
        defaults = {
            "checks": "its checks",
            "files": "a workflow file",
            "key": "another issue",
            "round": "",
            "rounds": "all its",
            "runs": "its",
            "run": "the last",
            "usd": "its",
            "minutes": "the policy's",
            "count": "Several",
            "retries": "several",
            "goal": "not running",
            "ended": "ended",
            "state": "closed",
            "does": "take the next step",
            "what": "the sandbox stopped the agent",
            "needs": "something the sandbox does not allow",
            "change": "the run did not say which",
            "how": "have not passed",
            "on": "its checks",
            "system_name": "an outside system",
            "at": "the end of its wait",
            "sweep": "its next check for new issues",
            "check": "a check",
            "base": "the default branch",
        }
        return defaults.get(key, "")

    def _stop(self) -> tuple[str, str]:
        """What stopped the task and what lets it go on. A failed task's record names its diagnosis (`stop`, with
        the diagnosis's own `stop_cause` and `stop_fix`), worded as its card words it. A task set aside for a
        situation with no diagnosis has the sentence for that situation (`cause`)."""
        stop_name = str(self.get("stop") or "")
        cause = str(self.get("cause") or "")
        if stop_name or not cause:
            return stop({"kind": stop_name, "cause": self.get("stop_cause"), "fix": self.get("stop_fix")})
        if cause in ("review_unresolved", "review_unresolved_conflict"):
            return _open_findings(cause, str(self.get("findings_open") or ""))
        found = CAUSES.get(cause)
        # A stop's own facts, such as the change a wait was for, fill its sentence.
        return (found[0].format_map(self).strip(), found[1].format_map(self).strip()) if found else stop(None)


def _filled(template: str, facts: dict[str, Any]) -> str:
    """A template with its facts named in words: lists joined, the merge's wait said plainly."""
    named = _Facts()
    for key, value in (facts or {}).items():
        if isinstance(value, list | tuple):
            value = ", ".join(str(v) for v in value if str(v))
        if key in ("what", "needs", "change"):
            # The agent's own words: a sentence's stop is the template's.
            value = str(value or "").strip().rstrip(".!?")
        if value not in (None, ""):
            named[key] = str(value)
    if "on" in named:
        named["on"] = _ON.get(named["on"], named["on"])
    return re.sub(r"\s{2,}", " ", template.format_map(named)).strip()


def kind_text(kind: str, facts: dict[str, Any] | None, voice: dict[str, Any] | None = None) -> str:
    """The sentence for a kind at this voice: what happened and what comes next, with one sentence more at
    medium and high detail."""
    chosen = voice_settings.of({"voice": voice or {}})
    known = _KNOWN[kind]
    parts = [known.what, known.next]
    if chosen["detail"] != "low" and known.more:
        parts.append(known.more)
    text = " ".join(_sentence(_filled(part, facts or {})) for part in parts if part)
    if kind == "waits_on_outside":
        # The sentence about an outside system that is down is written for a person already, by outside.py: its
        # first two sentences say what waits and that Muxxy picks up, which is all a person needs.
        return " ".join(sentences(text)[:2])
    return _tone(text, chosen["tone"])


def happened(kind: str, facts: dict[str, Any] | None = None) -> str:
    """What a kind says happened, with the record's facts named: a failed task's diagnosis names its recorded
    cause with it (supervisor/explain.py), so the card and the record say the same thing."""
    return _sentence(_filled(KINDS[kind].what, facts or {}))


def say(
    raw: str | None,
    voice: dict[str, Any] | None = None,
    kind: str | None = None,
    facts: dict[str, Any] | None = None,
) -> Said:
    """What a person reads for a status change or decision, at this voice (planner/voice.py `of`): the kind's
    sentence when it has one, and the raw reason, cleaned, for an old record that has none."""
    raw = (raw or "").strip()
    if kind in _KNOWN:
        return Said(kind_text(kind, facts, voice), raw)
    if not raw:
        return Said("", "")
    chosen = voice_settings.of({"voice": voice or {}})
    if raw in _OUTSIDE:
        # The one sentence about an outside system that is down (outside.says) is written for a person already.
        return Said(raw, raw)
    for pattern, words in KNOWN:
        found = pattern.search(raw)
        if found:
            return Said(_sentence(_tone(words(found), chosen["tone"])), raw)
    text = _clauses(_scrub(raw), chosen["detail"])
    text = _words(text, WORDS[chosen["detail"]])
    return Said(_sentence(_tone(text, chosen["tone"])), raw)


# Names that keep their capital inside a sentence.
_NAMES = ("GitHub", "Muxxy", "Jira")


def _as_clause(text: str) -> str:
    """A sentence to go inside another, after "but": its first sentence, with no capital, unless a name, and no
    stop."""
    line = next(iter(sentences(text)), "").rstrip(".…")
    if line[:1].isupper() and (line[1:2].islower() or line[1:2] == " ") and not line.startswith(_NAMES):
        return line[0].lower() + line[1:]
    return line


def inline(raw: str | None, voice: dict[str, Any] | None = None) -> str:
    """The same words to go inside a sentence, after a name or a title: no capital, no stop."""
    line = say(raw, voice).text.rstrip(".…")
    if line[:1].isupper() and line[1:2].islower() and not line.startswith(_NAMES):
        return line[0].lower() + line[1:]
    return line


# What a reason shown to a person may never hold, whatever its voice: the test of `say` and of every path. Read
# from the one list of internals, so each kind is one a scrub takes out.
LEAKS = [internal.shows for internal in INTERNALS if internal.shows]


def leaks(text: str) -> list[str]:
    """The pieces of text a person should never be shown, empty when it is clean."""
    return [m.group(0) for pattern in LEAKS for m in [pattern.search(text)] if m]


# What a sentence for a person may never say, besides what leaks (docs/technical-design.md, What Muxxy says): a
# prediction of an outcome, or a promise of a time that names none. "As soon as" states a condition, so it passes.
# The one list: tests/test_principles.py holds every channel's sentences to it, and tests/test_said_rules.py
# every string in the source.
REFUSED = (
    "would fail",
    "will fail",
    "in a moment",
    "within a minute",
    "in a few minutes",
    "shortly",
    "soon",
    "after a wait",
    "after a short wait",
)
_CONDITION = re.compile(r"\bas soon as\b", re.I)
_REFUSED = [(phrase, re.compile(rf"\b{re.escape(phrase)}\b", re.I)) for phrase in REFUSED]


def refused(text: str) -> list[str]:
    """The predictions and time promises in a text, by the phrase on `REFUSED`; empty when it holds none."""
    plain = _CONDITION.sub("", text)
    return [phrase for phrase, pattern in _REFUSED if pattern.search(plain)]


def breaks(text: str) -> list[str]:
    """Every way a sentence as served breaks the rule for what a person reads: what it leaks, and what it
    predicts or promises without a time. Empty when it breaks nothing."""
    return [*leaks(text), *refused(text)]


_FENCE_LINE = re.compile(r"^\s*(`{3,}|~{3,})")
# A line of an indented code block: four spaces or a tab in, after a blank line or another such line.
_INDENTED = re.compile(r"^(?: {4}| {0,3}\t)")
_TABLE_ROW = re.compile(r"^\s*\|.*\|\s*$")
_URL = re.compile(r"https?://\S+")
_REF = re.compile(r"\b[\w.-]+:[\w.-]+/[\w.-]+#\d+")


def checked(text: str) -> str:
    """The text with each sentence that still breaks the rule (`breaks`) left out whole (`sentences`). Code is not
    read, fenced or indented, and neither are table rows, code spans, links and issue refs. A line left with no
    sentence is dropped, with its list marker; a line that loses nothing stays as written."""
    return checked_counted(text)[0]


def checked_counted(text: str) -> tuple[str, int]:
    """The text as `checked` leaves it, and how many sentences it left out. The writing pass records a sentence
    left out apart from a rewrite its skill made (run_service/writing.py)."""
    lines: list[str] = []
    left_out = 0
    fenced = ""
    # Whether the line before was blank, indented code or a fence, or there was none: where indented code may start.
    after_gap = True
    for line in text.split("\n"):
        fence = _FENCE_LINE.match(line)
        if fenced:
            lines.append(line)
            if fence and fence.group(1)[0] == fenced[0] and len(fence.group(1)) >= len(fenced):
                fenced = ""
            after_gap = True
            continue
        if fence:
            fenced = fence.group(1)
            lines.append(line)
            continue
        code = after_gap and bool(_INDENTED.match(line))
        after_gap = code or not line.strip()
        if after_gap or _TABLE_ROW.match(line):
            lines.append(line)
            continue
        marker = _marker(line)
        parts = sentences(line[len(marker) :])
        kept = [part for part in parts if not breaks(_REF.sub("", _URL.sub("", _CODE_SPAN.sub("", part))))]
        left_out += len(parts) - len(kept)
        if len(kept) == len(parts):
            lines.append(line)
        elif kept:
            lines.append(marker + " ".join(kept))
    return "\n".join(lines), left_out


def refs(kind: str | None, facts: dict[str, Any] | None, text: str) -> list[dict[str, str]]:
    """Each issue, task, pull request or goal the sentence `text` names, built from the kind's facts: its type, the
    label as the sentence writes it, and its address (a pull request's URL, an issue's ref, a console path for a
    task or a goal). A ref whose label the sentence does not hold is left out, so the console can find each."""
    if kind not in _KNOWN:
        return []
    facts = facts or {}
    known = _KNOWN[kind]
    template = " ".join((known.what, known.next, known.more))
    found: list[dict[str, str]] = []
    if re.search(r"\{[pP]r\}", template) and facts.get("number"):
        found.append(
            {"type": "pull_request", "label": f"#{facts['number']}", "address": str(facts.get("pr_url") or "")}
        )
    if "{key}" in template and facts.get("key"):
        found.append({"type": "issue", "label": str(facts["key"]), "address": str(facts["key"])})
    if facts.get("task_id") and facts.get("task_name"):
        found.append({"type": "task", "label": str(facts["task_name"]), "address": f"/tasks/{facts['task_id']}"})
    if facts.get("goal_id") and facts.get("goal_name"):
        found.append({"type": "goal", "label": str(facts["goal_name"]), "address": f"/goals/{facts['goal_id']}"})
    return [ref for ref in found if ref["label"] in text]


def link_pull(served_as: dict[str, Any] | None, pr_url: str | None) -> None:
    """Give each pull request the served sentence names the task's own address, in place: a record's facts hold
    the pull request's number and not its URL, which the task does."""
    for part in (served_as or {}, (served_as or {}).get("details") or {}):
        for ref in part.get("refs") or []:
            if ref.get("type") == "pull_request" and not ref.get("address"):
                ref["address"] = str(pr_url or "")


# The levels of autonomy whose owner asked not to be asked: Assertive and YOLO (supervisor/rules.py ASKS_NOBODY).
# At these a served sentence is one sentence.
BRIEF_AT = ("full", "yolo")

# The kinds whose one sentence at Assertive and YOLO is `what`: their `next` names neither a step Muxxy takes nor
# what is the person's, or reads wrongly alone. Every other kind's one sentence is its `next`.
SAYS_WHAT = frozenset(
    {
        "waits_on_outside",
        "canceled",
        "canceled_pull_open",
        "failed_goal_ended",
        "working",
        "blocked_on_outside",
        "run_started",
        "run_canceled",
        "pull_merged_outside",
        "pull_closed_outside",
        "checks_missing_waiting",
        "ready_off_hours",
        "spend_limit_used",
        "run_ended_for_good",
        "nothing_changed",
        "no_attempt_finished",
        "workflow_change_insecure",
        "workflow_change_no_verdict",
        "fix_spend_used",
        "fix_unfinished",
        "fix_changed_nothing",
        "checks_still_fail",
        "security_no_verdict",
        "review_no_verdict",
        "insecure_no_round",
        "fix_rounds_used",
        "merged",
        "merged_before",
        "already_done",
        "smoke_finished",
        "run_finished",
        "merge_checks_pending",
        "merge_checks_fix_nothing",
        "merge_checks_rounds_used",
        "merge_checks_spend_used",
        "merge_checks_fix_unfinished",
        "merge_fix_unresolved",
    }
)


def _first(text: str) -> str:
    """The first sentence of a text (`sentences`)."""
    return next(iter(sentences(text)), "")


def brief(
    raw: str | None,
    voice: dict[str, Any] | None = None,
    kind: str | None = None,
    facts: dict[str, Any] | None = None,
) -> str:
    """The one sentence a goal at Assertive or YOLO reads: what Muxxy does, or what is the person's, for a kind
    (`SAYS_WHAT` names the kinds whose `what` says it); the first sentence of the cleaned reason for a record with
    none. The voice's detail sets how many words it may run to (`WORDS`), and its tone the contractions."""
    chosen = voice_settings.of({"voice": voice or {}})
    if kind in _KNOWN:
        known = _KNOWN[kind]
        part = known.what if kind in SAYS_WHAT or not known.next else known.next
        text = _first(_sentence(_filled(part, facts or {})))
    else:
        text = _first(say(raw, voice).text)
    return _tone(_sentence(_words(text, WORDS[chosen["detail"]])), chosen["tone"])


# Who wrote a served text's raw (the `raw_by` field): Muxxy, an outside system whose error it is, or a person.
# A record with no mark is read as Muxxy's, which is how it was served before the mark.
RAW_BY = ("muxxy", "outside", "person")


def _author(raw_by: str | None) -> str:
    """The mark for who wrote a raw: a name `RAW_BY` lacks, or none, is Muxxy."""
    return raw_by if raw_by in RAW_BY else "muxxy"


def served(
    raw: str | None,
    kind: str | None = None,
    facts: dict[str, Any] | None = None,
    autonomy: str | None = None,
    raw_by: str | None = None,
) -> dict[str, Any]:
    """What the task read and a status event carry, so the console draws the server's words at its reader's tone
    and detail: the words at the default setting, `wordings` at every setting by "tone.detail", the kind, and the
    raw reason.

    autonomy: the goal's. At Assertive and YOLO (`BRIEF_AT`) the owner asked not to be asked, so the words are one
    sentence (`brief`), and `details` holds the sentences served at the other levels, the cause, for a page to
    show under Details beside the raw reason. At Chill, Standard or none, it is what it was before autonomy.

    raw_by: who wrote the raw, one of `RAW_BY`, so a page hides Muxxy's own reason under Details and shows an
    outside system's error or a person's words. None is Muxxy."""
    every = {
        f"{tone}.{detail}": say(raw, {"tone": tone, "detail": detail}, kind, facts).text
        for tone in voice_settings.TONES
        for detail in voice_settings.DETAILS
    }
    text = say(raw, None, kind, facts).text
    out: dict[str, Any] = {
        "text": text,
        "raw": (raw or "").strip(),
        "raw_by": _author(raw_by),
        "kind": kind if kind in _KNOWN else None,
        "wordings": every,
        # When what the sentence says happens next is due, for a page to show in the reader's own time.
        "until": str((facts or {}).get("until") or "") or None,
        # Each issue, task, pull request or goal the sentence names, for the console to draw as a link.
        # A label only some voices write is still a ref: the page draws the reader's voice.
        "refs": refs(kind, facts, " ".join((text, *every.values()))),
    }
    if autonomy not in BRIEF_AT:
        return out
    short = brief(raw, None, kind, facts)
    briefs = {
        f"{tone}.{detail}": brief(raw, {"tone": tone, "detail": detail}, kind, facts)
        for tone in voice_settings.TONES
        for detail in voice_settings.DETAILS
    }
    return {
        **out,
        "text": short,
        "wordings": briefs,
        "refs": refs(kind, facts, " ".join((short, *briefs.values()))),
        "autonomy": autonomy,
        "details": {"text": text, "wordings": every, "refs": out["refs"]},
    }


# What a person reads for each kind of hold on an issue (supervisor/failures.py HOLDS): why it has not started, and
# what lifts it (planner/actions.py LIFTS). The hold's recorded reason names authors, paths and errors for the log,
# and is served only as `raw`, which a page shows under Details. tests/planner/test_lifts.py fails a hold missing here.
HELD: dict[str, Kind] = {
    "size": Kind("Muxxy judged this issue too large for one pull request.", "Press Split, or Run as one task."),
    "gaps": Kind("This issue lacks parts its goal asks every issue to have.", "Edit the issue to add them."),
    "access": Kind(
        "This issue changes a workflow file, and Muxxy may not change one in its repo.",
        "It starts once Muxxy has the GitHub permission to change workflow files.",
    ),
    "outside": Kind("This issue waits on a system outside Muxxy.", "It starts once that system answers."),
    "reread": Kind(
        "Its author, who has no write access, changed this issue after it was read.",
        "Read it again, then press Run as written.",
    ),
    "outsider": Kind("Someone without write access opened this issue.", "Read it, then press Run as written."),
    "no_repo": Kind(
        "Muxxy does not know which repo this issue's work is in.",
        "Name the repo in the issue, or change the goal's repos when its code is in none of them.",
    ),
    "copy": Kind("This issue is the same work as another issue in its goal.", "Remove the copy, or press Run it too."),
    "after_plan": Kind(
        "This issue joined the goal after its plan was approved.",
        "Press Plan again to take it into the plan.",
    ),
    "split": Kind("This issue was split into smaller issues.", "Its parts do its work, so nothing is needed here."),
    "by_plan": Kind("The plan split this issue into tasks.", "Its parts do its work, so nothing is needed here."),
    "person": Kind("Only a person can do this issue's work.", "Take the step yourself, then press Done."),
}


def held_text(hold: str, voice: dict[str, Any] | None = None) -> str:
    """The sentence for a kind of hold at this voice; empty for a hold `HELD` does not know."""
    known = HELD.get(hold)
    if known is None:
        return ""
    text = " ".join(_sentence(part) for part in (known.what, known.next) if part)
    return _tone(text, voice_settings.of({"voice": voice or {}})["tone"])


def stated(text: str, raw: str | None = None, raw_by: str | None = None) -> dict[str, Any]:
    """A sentence Muxxy already wrote for a person (a need's, an inform's), in `served`'s shape: the text as it is
    at every voice, so nothing cuts or cleans it, and `raw` beside it, marked by `raw_by` (Muxxy's when none). A
    page hides a raw Muxxy wrote and shows an outside system's error under Details. `raw` is the text when none."""
    text = (text or "").strip()
    return {
        "text": text,
        "raw": (raw or text).strip(),
        "raw_by": _author(raw_by),
        "kind": None,
        "wordings": {f"{tone}.{detail}": text for tone in voice_settings.TONES for detail in voice_settings.DETAILS},
        "until": None,
        "refs": [],
    }


def held_served(raw: str | None, hold: str, raw_by: str | None = None) -> dict[str, Any] | None:
    """What an issue's card draws for its hold, in `served`'s shape: the hold's sentence at every voice, and the
    recorded reason whole as `raw`, marked by `raw_by` (Muxxy's when none). A hold `HELD` does not know is the reason
    cleaned. None when nothing holds it."""
    raw = (raw or "").strip()
    if not raw:
        return None
    if hold not in HELD:
        return {**served(raw, raw_by=raw_by), "kind": None}
    every = {
        f"{tone}.{detail}": held_text(hold, {"tone": tone, "detail": detail})
        for tone in voice_settings.TONES
        for detail in voice_settings.DETAILS
    }
    return {
        "text": held_text(hold),
        "raw": raw,
        "raw_by": _author(raw_by),
        "kind": f"held_{hold}",
        "wordings": every,
        "until": None,
        "refs": [],
    }


# Why the scheduler holds a queued task (scheduler/holds.py kinds), and what a queued task nothing holds waits
# for (`next`): what it waits for, then what lifts it. `WAITS_SHORT` is each in a few words, for a list's row.
WAITS: dict[str, Kind] = {
    "next": Kind("This task is next to start.", "Nothing is needed from you."),
    "repo_area": Kind("Another task is changing the same files.", "This one starts when that task finishes."),
    "goal_parallel": Kind(
        "Its goal already has as many tasks running as it allows.", "This one starts when one finishes."
    ),
    "system_parallel": Kind(
        "Muxxy is running as many users' tasks as it allows.", "This one starts when one finishes."
    ),
    "system_lane": Kind("The task slots kept for system health are all in use.", "This one starts when one finishes."),
    "system_lane_none": Kind(
        "No task slots are kept for system health.", "Set System health tasks in the task policy to start it."
    ),
    "goal_unread": Kind("Muxxy could not read its goal, so it waits.", "Muxxy reads the goal again by itself."),
    "goal_budget": Kind("Its goal is out of budget.", "Raise the budget to carry on."),
    "goal_status": Kind("Its goal is {status}.", "Resume the goal to start it."),
    "goal_restarting": Kind("Its goal is starting again.", "This one starts once the goal has."),
    "kill_switch": Kind("All work is stopped.", "The banner at the top says why."),
    "draining": Kind("A deploy is in progress.", "This one starts when it ends."),
    "start_failed": Kind("It failed to start.", "Muxxy starts it again by itself."),
}
WAITS_SHORT: dict[str, str] = {
    "next": "next to start",
    "repo_area": "waiting for a task that changes the same files",
    "goal_parallel": "waiting for a running task to finish",
    "system_parallel": "waiting for a running task to finish",
    "system_lane": "waiting for a system health slot",
    "system_lane_none": "no system health slots",
    "goal_unread": "waiting to read its goal",
    "goal_budget": "goal is out of budget",
    "goal_status": "goal is {status}",
    "goal_restarting": "goal is restarting",
    "kill_switch": "all work is stopped",
    "draining": "waiting for a deploy to finish",
    "start_failed": "failed to start, starting again",
}


def waits_kind(kind: str, detail: dict[str, Any] | None = None, restarting: bool = False) -> str:
    """The sentence a scheduler hold reads by (`WAITS`): its kind, with the two that say more than their kind."""
    if kind == "goal_status" and restarting:
        return "goal_restarting"
    if kind == "system_lane" and (detail or {}).get("slots") == 0:
        return "system_lane_none"
    return kind


def waits_served(
    raw: str | None,
    kind: str,
    detail: dict[str, Any] | None = None,
    restarting: bool = False,
    raw_by: str | None = None,
) -> dict[str, Any]:
    """What a page draws for a queued task's wait, in `served`'s shape with `short` beside it: the sentence for its
    kind at every voice, and the scheduler's reason whole as `raw`. A kind `WAITS` lacks is the reason cleaned."""
    raw = (raw or "").strip()
    name = waits_kind(kind, detail, restarting)
    known = WAITS.get(name)
    if known is None:
        return {**served(raw, raw_by=raw_by), "kind": None, "short": "waiting"}
    status = str((detail or {}).get("status") or "not active")

    def text(tone: str) -> str:
        parts = (known.what.format(status=status), known.next.format(status=status))
        return _tone(" ".join(_sentence(part) for part in parts if part), tone)

    every = {f"{tone}.{detail_}": text(tone) for tone in voice_settings.TONES for detail_ in voice_settings.DETAILS}
    return {
        "text": text(voice_settings.of({"voice": {}})["tone"]),
        "raw": raw,
        "raw_by": _author(raw_by),
        "kind": f"waits_{name}",
        "wordings": every,
        "until": None,
        "refs": [],
        "short": WAITS_SHORT[name].format(status=status),
    }


# What the Goal Planner's panel says about its own updates (planner/updates.py serves these with a goal's
# updates): none yet, the goal moved since the last, the person just acted, the plan is another version, a new
# plan is being written, the goal is paused or only planned, and the goal has had every update the configuration
# allows. The planner speaks as I.
UPDATES: dict[str, Kind] = {
    "first": Kind("Your planner is looking at this goal.", "Its first update comes once it has read the goal."),
    "moved": Kind("This goal just changed.", "I am writing what changed."),
    "acted": Kind("Done.", "I am writing what changed."),
    "replaced": Kind(
        "I wrote this about version {then} of the plan.",
        "The plan is now version {now}, and I am writing what changed.",
    ),
    "replanning": Kind(
        "I am writing a new version of the plan.", "Nothing about the plan needs you until the new one is ready."
    ),
    "paused": Kind("I wrote this before the goal was paused.", "Resume the goal to have it carry on."),
    # A goal that only planned, paused at its approval (goal_moves.planned_only), whose update predates it.
    "planned": Kind("I wrote this before the plan was approved.", "Build this plan starts the work."),
    "capped": Kind(
        "This goal has had its {most} updates, so I write no more for it.",
        "Raise Most updates a goal may have, under Configuration, Planning, to have more written.",
    ),
}


def updates_served(facts: dict[str, Any] | None = None) -> dict[str, dict[str, Any]]:
    """Each sentence of `UPDATES` in `served`'s shape, at every voice, for the panel to draw the one that fits.
    facts: `then` and `now`, the plan's versions, and `most`, the updates a goal may have."""
    known = {"then": "", "now": "", "most": "", **{k: v for k, v in (facts or {}).items() if v is not None}}

    def text(kind: Kind, tone: str) -> str:
        parts = (kind.what.format(**known), kind.next.format(**known))
        said = _tone(" ".join(_sentence(part) for part in parts if part), tone)
        return said if tone == "formal" else said.replace("I am ", "I'm ")

    default = voice_settings.of({"voice": {}})["tone"]
    return {
        name: {
            "text": text(kind, default),
            "raw": "",
            "raw_by": "muxxy",
            "kind": f"updates_{name}",
            "wordings": {
                f"{tone}.{detail}": text(kind, tone)
                for tone in voice_settings.TONES
                for detail in voice_settings.DETAILS
            },
            "until": None,
            "refs": [],
        }
        for name, kind in UPDATES.items()
    }


# What a page says where Muxxy's own text had every sentence left out by the text rule (`checked`).
NOT_PLAIN = "What I wrote here did not come out in plain words, so I left it out."


def fixed(text: str, raw: str | None = "", kind: str | None = None, raw_by: str | None = None) -> dict[str, Any]:
    """A sentence this code wrote whole, in the shape `served` gives: the same words at every detail, each tone's
    contractions, and what the record holds in `raw` for a page to show under Details, marked by `raw_by`."""
    return {
        "text": text,
        "raw": (raw or "").strip(),
        "raw_by": _author(raw_by),
        "kind": kind,
        "wordings": {
            f"{tone}.{detail}": _tone(text, tone) for tone in voice_settings.TONES for detail in voice_settings.DETAILS
        },
        "until": None,
        "refs": [],
    }


def standing_served(reason: str, ask: str = "") -> dict[str, Any]:
    """The sentence for where a goal stands, from the reason and the ask its standing records: one sentence the
    page draws, with the reason as written in `raw` (Muxxy's, so a page hides it) for Details."""
    first = reason.strip()
    first = first[:1].upper() + first[1:]
    if first and first[-1] not in ".!?":
        first += "."
    text = f"{first} {ask.strip()}".strip()
    return fixed(text, reason, "goal_standing", "muxxy")


def not_plain(as_written: str | None = "") -> dict[str, Any]:
    """The served sentence for a page's text that the rule left nothing of: it says so, at every tone, with the
    text as written in `raw`, which a page shows under Details."""
    return fixed(NOT_PLAIN, as_written, "not_plain")


# How the Task Manager's panel on a task opens, by who has the task: said before the standing's own sentence.
PANEL_OPENS = {
    "operator": "I need you on this one.",
    "supervisor": "I have this one.",
    "workflow": "Nothing for you to do: the task is running.",
    "scheduler": "Nothing for you to do: the task is waiting its turn.",
    "planner": "Nothing for you to do: the Goal Planner has it.",
    # Said with the system's name by the page.
    "outside": "",
}
PANEL_OVER = "Nothing for you to do: this task is over."
# A set-aside task opens by whether it asks the person to act (supervisor/moves.py `asks`).
PANEL_SET_ASIDE = "The goal goes on without it."
PANEL_SET_ASIDE_ASKED = "I set this one aside so the rest of the goal can go on. It needs you to bring it back."
# The fewest words the standing's own sentence keeps before the count of tries gives way to it.
_PANEL_LEAST = 12


def panel(
    body: dict[str, Any] | None,
    owner: str,
    attempts: int = 0,
    over: bool = False,
    set_aside: bool = False,
    asked: bool = False,
) -> dict[str, Any]:
    """The Task Manager's panel on a task, within one voice budget: its opening, the standing's sentence (`body`,
    as `served` gave it) and how many times Muxxy has acted, together no more words than the reader's detail
    allows (`WORDS`), whatever the panel joins. The sentence is cut to what the opening leaves, and the count of tries
    ends it only where the sentence keeps `_PANEL_LEAST` words beside it. The page draws these and trims nothing."""
    aside = PANEL_SET_ASIDE_ASKED if asked else PANEL_SET_ASIDE
    opening = PANEL_OVER if over else aside if set_aside else PANEL_OPENS.get(owner, "")
    acted = ""
    if owner == "supervisor" and attempts > 0 and not over and not set_aside:
        acted = f"I have acted on it {attempts} {'time' if attempts == 1 else 'times'}."
    body = body or {}
    used = len(opening.split())
    tries = len(acted.split())

    def fits(text: str, detail: str) -> str:
        left = max(WORDS[detail] - used, 1)
        if acted and min(len(text.split()), _PANEL_LEAST) + tries <= left:
            return f"{_words(text, left - tries)} {acted}".strip()
        return _words(text, left)

    wordings = {key: fits(str(text), key.rsplit(".", 1)[-1]) for key, text in (body.get("wordings") or {}).items()}
    text = fits(str(body.get("text") or ""), voice_settings.of({"voice": {}})["detail"])
    return {"opening": opening, "said": {**body, "text": text, "wordings": wordings}}


def supervisor_failed(raw: str | None, failed_at: str | None, every_seconds: float) -> dict[str, Any] | None:
    """What a person reads when the Task Manager's last pass failed: the sentence for `supervisor_check_failed`,
    with `until` the time of its next pass (when the failed one started, plus the seconds between passes). None
    when the pass has no time to count from, or the Task Manager is off."""
    if not raw or not failed_at or every_seconds <= 0:
        return None
    try:
        started = datetime.fromisoformat(failed_at)
    except ValueError:
        return None
    if started.tzinfo is None:
        started = started.replace(tzinfo=UTC)
    nxt = (started + timedelta(seconds=every_seconds)).astimezone(UTC)
    return served(raw, "supervisor_check_failed", {"at": f"{nxt:%H:%M} UTC", "until": nxt.isoformat()})


def _plan_awaited(plan_only: bool, approves_itself: bool) -> str:
    """The kind a planning goal's page says of its tasks: a goal that only plans gets issues and no tasks, and a
    YOLO goal's plan is approved by Muxxy."""
    if plan_only:
        return "goal_plan_only_awaited"
    return "goal_plan_awaited_yolo" if approves_itself else "goal_plan_awaited"


def awaited(
    swept_at: str | None,
    interval: float,
    planning: bool = False,
    plan_only: bool = False,
    approves_itself: bool = False,
) -> dict[str, Any]:
    """What a goal's page says of the work it waits for: the sentences for a goal with no tasks and for one with
    no issues, each served with `until`, the time of the goal's next sweep. That is the last sweep's time plus the
    planner's interval; with no sweep yet, or no timed sweep, no time is promised. planning: the goal's plan
    waits for approval, which only then its tasks wait on. plan_only: approving it writes issues and builds
    nothing. approves_itself: Muxxy approves the plan (YOLO), not the goal's owner."""
    facts: dict[str, Any] = {}
    try:
        when = datetime.fromisoformat(swept_at).astimezone(UTC) + timedelta(seconds=interval) if swept_at else None
    except ValueError:
        when = None
    if when and interval > 0 and when > datetime.now(UTC):
        facts = {"sweep": f"{when:%H:%M} UTC", "until": when.isoformat()}
    return {
        # Approving the plan sweeps the goal at once (service.activate), so its tasks wait on no sweep's time.
        "tasks": served("", _plan_awaited(plan_only, approves_itself))
        if planning
        else served("", "goal_tasks_awaited", facts),
        "issues": served("", "goal_issues_awaited", facts),
    }
