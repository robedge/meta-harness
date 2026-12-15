"""Muxxy's own tools for a run on an installed tool: a review's verdict, a plan's drafts, blocked and needs_work.

The harness image gives these to pi as tools it calls (images/harness-pi/extension/owned-tools.ts). An installed
tool is given none, so the run's prompt asks the agent to write each call as a block in its reply, and this module
reads the blocks and checks each as the harness image's tool would. A block that does not pass is a refusal with
its reason. The run then fails, and the task's next model tries.
"""

import json
import re
from dataclasses import dataclass
from typing import Any

from meta_harness import prompts

BLOCK = re.compile(r'<muxxy-tool\s+name="(?P<name>[a-z_]+)"\s*>(?P<body>.*?)</muxxy-tool>', re.DOTALL)
DRAFT_ID = re.compile(r"^[a-z0-9][a-z0-9-]{0,39}$")
# How many answers a gap may offer, and how long one may be: they are buttons.
MAX_OPTIONS = 4
MAX_OPTION_CHARS = 60
# The tools whose call ends the run.
ENDING = ("blocked", "needs_work", "submit_review")
# The run event each tool's call is recorded as.
EVENTS = {
    "blocked": "run_blocked",
    "needs_work": "run_needs_work",
    "submit_review": "review_submitted",
    "create_issue": "issue_drafted",
    "plan_issue": "issue_planned",
    "plan_summary": "plan_summarized",
}


@dataclass(frozen=True)
class Call:
    """One call the agent wrote: the tool, its checked input, or why it was refused."""

    name: str
    data: dict[str, Any]
    refused: str = ""


def offered(profile_tools: list[str], needs_work: bool) -> list[str]:
    """The tools a run is offered, from the tools its harness profile names: blocked comes with write, as on pi,
    needs_work when the run's caller reads it, and a plan's three tools with create_issue."""
    names = []
    if "write" in profile_tools:
        names.append("blocked")
        if needs_work:
            names.append("needs_work")
    if "submit_review" in profile_tools:
        names.append("submit_review")
    if "create_issue" in profile_tools:
        names += ["create_issue", "plan_issue", "plan_summary"]
    return names


def said(names: list[str]) -> prompts.Prompt | str:
    """What the run's prompt says of the tools it is offered; "" when it is offered none."""
    parts: list[prompts.Piece] = []
    if "blocked" in names:
        parts.append(prompts.render("local-tool-blocked"))
    if "needs_work" in names:
        parts.append(prompts.render("local-tool-needs-work"))
    if "submit_review" in names:
        parts.append(prompts.render("local-tool-submit-review"))
    if "create_issue" in names:
        parts.append(prompts.render("local-tool-plan"))
    if not parts:
        return ""
    return prompts.render("local-run-tools", tools=prompts.joined("\n\n", parts))


def _text(value: Any) -> str:
    return value.strip() if isinstance(value, str) else ""


def _texts(value: Any) -> list[str]:
    """A list of strings with the empty ones and the repeats left out, in the order given."""
    if not isinstance(value, list):
        return []
    return list(dict.fromkeys(t for t in (_text(v) for v in value) if t))


def _blocked(given: dict[str, Any]) -> tuple[dict[str, Any], str]:
    what, needs = _text(given.get("what")), _text(given.get("needs"))
    if not what or not needs:
        return {}, "blocked needs what stops the work and what it needs, each in a few words"
    return {"what": what, "needs": needs}, ""


def _needs_work(given: dict[str, Any]) -> tuple[dict[str, Any], str]:
    what = _text(given.get("what"))
    return ({"what": what}, "") if what else ({}, "needs_work needs what, the change that is missing")


def _review(given: dict[str, Any]) -> tuple[dict[str, Any], str]:
    verdict, summary = given.get("verdict"), _text(given.get("summary"))
    if verdict not in ("clean", "changes"):
        return {}, "a review's verdict is clean or changes"
    if not summary:
        return {}, "a review needs a summary"
    findings = []
    for entry in given.get("findings") or []:
        if not isinstance(entry, dict) or not _text(entry.get("body")):
            return {}, "each finding needs a body: what is wrong and what to change"
        line = entry.get("line")
        findings.append(
            {
                "path": _text(entry.get("path")) or None,
                "line": line if isinstance(line, int) and not isinstance(line, bool) and line >= 1 else None,
                "body": _text(entry["body"]),
                "blocking": entry.get("blocking") is not False,
            }
        )
    if verdict == "changes" and not any(f["blocking"] for f in findings):
        return {}, "a changes verdict needs at least one blocking finding"
    previous = [
        {"id": _text(p.get("id")), "fixed": p.get("fixed") is True}
        for p in given.get("previous") or []
        if isinstance(p, dict) and _text(p.get("id"))
    ]
    return {"verdict": verdict, "summary": summary, "findings": findings, "previous": previous}, ""


def _draft(given: dict[str, Any]) -> tuple[dict[str, Any], str]:
    draft_id = _text(given.get("draft_id"))
    if not DRAFT_ID.match(draft_id):
        return {}, "a draft_id is lowercase letters, digits and hyphens, at most 40 characters"
    repo, title, body = _text(given.get("repo")), _text(given.get("title")), given.get("body")
    if not repo or not title or not isinstance(body, str) or not body.strip():
        return {}, f"draft {draft_id} needs a repo, a title and a body"
    if len(title) > 200:
        return {}, f"draft {draft_id}'s title is over 200 characters"
    depends_on = _texts(given.get("depends_on"))
    if draft_id in depends_on:
        return {}, f"draft {draft_id} cannot depend on itself"
    return {
        "draft_id": draft_id,
        "repo": repo,
        "title": title,
        "body": body,
        "labels": _texts(given.get("labels")),
        "depends_on": depends_on,
    }, ""


def _decision(given: dict[str, Any]) -> tuple[dict[str, Any], str]:
    ref, decision, reason = _text(given.get("ref")), given.get("decision"), _text(given.get("reason"))
    if not ref or decision not in ("keep", "split", "leave_out") or not reason:
        return {}, "a decision needs the issue's ref, keep, split or leave_out, and a reason"
    depends_on, replaced_by = _texts(given.get("depends_on")), _texts(given.get("replaced_by"))
    if decision == "split" and not replaced_by:
        return {}, f"a split names the drafts that replace {ref} in replaced_by"
    if ref in depends_on:
        return {}, f"{ref} cannot depend on itself"
    if any(not DRAFT_ID.match(draft) for draft in replaced_by):
        return {}, f"replaced_by for {ref} names something that is not a draft_id"
    return {
        "ref": ref,
        "decision": decision,
        "reason": reason,
        "depends_on": depends_on,
        "replaced_by": replaced_by,
    }, ""


def _summary(given: dict[str, Any]) -> tuple[dict[str, Any], str]:
    summary = _text(given.get("summary"))
    if not summary:
        return {}, "plan_summary needs a summary"
    gaps = _texts(given.get("gaps"))
    choices = []
    for entry in given.get("choices") or []:
        if not isinstance(entry, dict):
            continue
        options = list(dict.fromkeys(o[:MAX_OPTION_CHARS] for o in _texts(entry.get("options"))))[:MAX_OPTIONS]
        # Only for a gap the summary has, with at least two answers that differ: one answer is no choice.
        if _text(entry.get("gap")) in gaps and len(options) >= 2:
            choices.append({"gap": _text(entry.get("gap")), "options": options})
    # The repos the run could not read and found part of the goal's work in (planner/planning.py, needed_repos).
    needs = _texts(given.get("needs_repos"))
    return {"summary": summary, "gaps": gaps, "choices": choices, **({"needs_repos": needs} if needs else {})}, ""


CHECKS = {
    "blocked": _blocked,
    "needs_work": _needs_work,
    "submit_review": _review,
    "create_issue": _draft,
    "plan_issue": _decision,
    "plan_summary": _summary,
}


def read(text: str, names: list[str]) -> list[Call]:
    """The calls in one reply, in the order written, each checked. A block for a tool the run was not offered, or
    whose input is not a JSON object, is a refusal too."""
    calls = []
    for match in BLOCK.finditer(text):
        name = match["name"]
        if name not in names:
            calls.append(Call(name, {}, f"this run has no {name} tool"))
            continue
        try:
            given = json.loads(match["body"])
        except ValueError as err:
            calls.append(Call(name, {}, f"its input is not JSON: {err}"))
            continue
        if not isinstance(given, dict):
            calls.append(Call(name, {}, "its input is not a JSON object"))
            continue
        data, refused = CHECKS[name](given)
        calls.append(Call(name, data, refused))
    return calls


def without(text: str) -> str:
    """A reply with its blocks taken out: what a person reads of it."""
    return BLOCK.sub("", text).strip()
