"""A goal's plan: what it holds, whether it holds together, and the versions the planner keeps.

A planning task reads the goal and the issues it already has, and records a plan with its tools. A plan holds:

- drafts: the new tasks the planner wrote (create_issue). They exist only in the plan until it is approved.
- items: the planner's decision on each issue the goal already had (plan_issue): keep it, split it into
  drafts that replace it, or leave it out, with the reason, and what it waits on. An issue left out for a
  reason code acts on also has that reason's kind (a person's step, work already done, the same work as
  another issue, or work in a repo the goal lacks). The kind is read once from the reason's fixed opening, so
  the writing pass may reword the rest.
- summary and gaps: how the plan reaches the goal, and what it does not cover (plan_summary).
- later: the work it leaves for a plan made once its tasks have ended, one line each (later_work.py).
- issues: the issues it was made over, as they were then, so the plan reads the same later.

A task names what it waits on by a draft's id or an existing issue's ref (owner/repo#number is also read, for
a GitHub issue). An operator reads, edits and approves a plan before anything is created or run. This module
checks a plan and stores its versions; it calls nothing outside the database.
"""

import re
from datetime import datetime
from typing import Any

import psycopg
from psycopg.rows import dict_row
from psycopg.types.json import Jsonb

from meta_harness.planner import person_steps, split_rule
from meta_harness.trackers import registry as tracker_registry
from meta_harness.issue_text import checks_as_written, is_command, issue_paths

DRAFT_ID = re.compile(r"^[a-z0-9][a-z0-9-]{0,39}$")
EXISTING_REF = re.compile(r"^(?P<repo>[\w.-]+/[\w.-]+)#(?P<number>\d+)$")
CHECKS_HEADING = re.compile(r"^##\s+acceptance checks\s*$", re.IGNORECASE | re.MULTILINE)
PLAN_COLUMNS = (
    "goal_id, version, drafts, invalid, source, task_id, note, created, created_by, created_at, items, summary, "
    "gaps, issues, tracked, stopped_at, dismissed_gaps, gap_choices, invalid_facts, later"
)
# A check only a person can do: looking at a page in a browser, trying it by hand, approving or signing off.
# Read only from a check in words: a command (issue_text.is_command) runs whatever words it holds.
MANUAL_CHECK = re.compile(
    r"\b(manual(ly)?|by hand|visual(ly)?|eyeball\w*|sign[- ]?off|approv\w+|"
    r"(check|checked|verify|verified|test|tested|open|opened|look|looked|view|viewed)\b.{0,40}"
    r"\b(in|on|with)\s+(a\s+|the\s+)?(chrome|firefox|safari|edge|browser|phone|device|simulator))\b",
    re.IGNORECASE,
)
MANUAL_ONLY = "This task asks for a step only a person can do. Leave it out of the tasks."
# What a plan decides for an issue the goal already had.
KEEP, SPLIT, LEAVE_OUT = "keep", "split", "leave_out"
DECISIONS = (KEEP, SPLIT, LEAVE_OUT)
# The kinds of reason code acts on, each with the opening the planning prompt tells the model to start it with
# (config/prompts/plan-goal-v2.txt): a step only a person can take (person_steps.py), work the repository already
# has, the same work as another of the goal's issues, and work whose code is in a repo the goal does not have
# (issue_repo.py). An item keeps its kind in a field of its own and the rest of the reason as its words, so the
# writing pass can reword them and nothing that reads the kind breaks.
PERSON_STEP, ALREADY_DONE, SAME_WORK, OTHER_REPO = "person", "already_done", "same_work", "other_repo"
OPENINGS = {
    PERSON_STEP: person_steps.PREFIX,
    ALREADY_DONE: "Already done:",
    SAME_WORK: "Same work as",
    OTHER_REPO: "In another repo:",
}


# The sizes a plan's task may have been given (sizing.py); any other value is dropped.
SIZES = ("small", "medium", "large")


def clean(draft: dict[str, Any]) -> dict[str, Any]:
    """A draft with exactly the fields a plan keeps, each of the right kind. `size` is kept when the task has
    been sized: the plan says what it may spend from it."""
    size = str(draft.get("size") or "")
    return {
        **({"size": size} if size in SIZES else {}),
        "draft_id": str(draft.get("draft_id") or "").strip(),
        "repo": str(draft.get("repo") or "").strip(),
        "title": str(draft.get("title") or "").strip(),
        "body": str(draft.get("body") or ""),
        "labels": [str(label) for label in draft.get("labels") or [] if str(label).strip()],
        "depends_on": list(
            dict.fromkeys(str(dep).strip() for dep in draft.get("depends_on") or [] if str(dep).strip())
        ),
    }


def _names(values: Any) -> list[str]:
    return list(dict.fromkeys(str(v).strip() for v in values or [] if str(v).strip()))


def opening(text: str | None) -> tuple[str, str]:
    """The kind a text's fixed opening names (OPENINGS), however it was cased, and the words after it. An empty
    kind and the whole text when it starts with none."""
    said = (text or "").strip()
    for kind, words in OPENINGS.items():
        if said.lower().startswith(words.lower()):
            return kind, said[len(words) :].strip()
    return "", said


def kind_of(item: dict[str, Any]) -> str:
    """The kind of an item's reason: its own field, or the opening of its reason for a decision that has no field.
    A saved plan's decisions all have it (_plan), so this is the one place a reader falls back to the words."""
    if "kind" in item:
        given = str(item["kind"] or "")
        return given if given in OPENINGS else ""
    return opening(item.get("reason"))[0]


def left_for_person(item: dict[str, Any]) -> bool:
    """Whether the plan leaves the issue out because only a person can take its step (person_steps.py)."""
    return item.get("decision") == LEAVE_OUT and kind_of(item) == PERSON_STEP


def left_for_repo(item: dict[str, Any]) -> bool:
    """Whether the plan leaves the issue out because its code is in a repo the goal does not have, and the issue
    waits for that repo: it stays the goal's, held for its repo (issue_repo.py). Only an issue whose repo comes
    from its goal can wait so (trackers/registry.py, repo_from_goal). A GitHub issue is in a repo, where its
    work is done, so one whose code is elsewhere is left out as any other issue is, with the reason."""
    elsewhere = item.get("decision") == LEAVE_OUT and kind_of(item) == OTHER_REPO
    return elsewhere and tracker_registry.repo_from_goal(item["ref"])


def clean_item(item: dict[str, Any]) -> dict[str, Any]:
    """A decision on an existing issue with exactly the fields a plan keeps. An unknown decision is kept as
    given, for validate to name. kind: the one given, or else the one the reason's opening names, with the
    opening taken off the reason. That reason may be a planning run's, an older plan's, or one a person typed."""
    given = str(item.get("kind") or "")
    reason = str(item.get("reason") or "").strip()
    kind, reason = (given, reason) if given in OPENINGS else opening(reason)
    return {
        "ref": str(item.get("ref") or "").strip(),
        "decision": str(item.get("decision") or KEEP).strip(),
        "kind": kind,
        "reason": reason,
        "depends_on": _names(item.get("depends_on")),
        "replaced_by": _names(item.get("replaced_by")),
    }


def clean_issue(issue: dict[str, Any]) -> dict[str, str]:
    """An existing issue as a plan remembers it."""
    return {
        "ref": str(issue.get("ref") or ""),
        "repo": str(issue.get("repo") or ""),
        "title": str(issue.get("title") or ""),
    }


def latest_items(events: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """A planning run's decisions from its issue_planned events: the last call for each ref."""
    items: dict[str, dict[str, Any]] = {}
    for event in sorted(events, key=lambda e: e["position"]):
        item = clean_item(event.get("payload") or {})
        items[item["ref"]] = item
    return list(items.values())


def latest_summary(events: list[dict[str, Any]]) -> tuple[str, list[str]]:
    """A planning run's summary and gaps from its last plan_summarized event; empty when it recorded none."""
    last = max(events, key=lambda e: e["position"], default=None)
    payload = (last or {}).get("payload") or {}
    return str(payload.get("summary") or "").strip(), _names(payload.get("gaps"))


def latest_needs_repos(events: list[dict[str, Any]]) -> list[str]:
    """The repos a planning run's last plan_summarized event says the goal's code links to, each once; empty when
    it named none (linked_repos.py)."""
    last = max(events, key=lambda e: e["position"], default=None)
    named = ((last or {}).get("payload") or {}).get("needs_repos")
    return _names(named) if isinstance(named, list) else []


# How many answers a gap may offer, and how long one may be: the plan's page draws each as a button.
MAX_GAP_OPTIONS = 4
MAX_OPTION_CHARS = 60


def options(answers: list[str]) -> list[str]:
    """A gap's answers as the plan's page can draw them: each cut to a button's length, once each, four at most.
    The first is what the plan does now."""
    return list(dict.fromkeys(a[:MAX_OPTION_CHARS] for a in _names(answers)))[:MAX_GAP_OPTIONS]


def latest_choices(events: list[dict[str, Any]], gaps: list[str]) -> dict[str, list[str]]:
    """The answers a planning run offered for its gaps, from its last plan_summarized event, by the gap's text:
    only for a gap the plan has, with two to four answers that differ. The first is what the plan does now."""
    last = max(events, key=lambda e: e["position"], default=None)
    found: dict[str, list[str]] = {}
    for choice in ((last or {}).get("payload") or {}).get("choices") or []:
        if not isinstance(choice, dict):
            continue
        gap = str(choice.get("gap") or "").strip()
        offered = options(choice.get("options") or [])
        if gap in gaps and len(offered) >= 2:
            found[gap] = offered
    return found


def complete(items: list[dict[str, Any]], issues: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """One decision for each issue the plan was made over, in their order: the planner's, or keep for one it
    said nothing of, since an issue the operator gave the goal runs unless a plan says why not. A decision on
    anything else is kept after them, for validate to refuse."""
    by_ref = {item["ref"]: item for item in items}
    known = [issue["ref"] for issue in issues]
    made = [by_ref.get(ref) or clean_item({"ref": ref}) for ref in known]
    return made + [item for item in items if item["ref"] not in known]


def merge(
    previous: list[dict[str, Any]], changed: list[dict[str, Any]], decisions: list[dict[str, Any]]
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """A revising run's result: the plan it started from, with the run's changes over it. Returns the tasks, and
    the decisions that were about the goal's own issues.

    A task the run did not name is the previous one, unchanged, in its place. A task the run recorded again
    (create_issue with its draft_id) is the run's. A new one follows the rest. A decision the run recorded on
    a previous task's id (plan_issue: leave_out, or split with what replaces it) removes that task; what waited
    for it then waits for its replacements, or for nothing.

    A revising run once had to record every task again to keep it, so a fix for two gaps rewrote forty tasks,
    and the operator was shown forty changes.
    """
    was = {d["draft_id"] for d in previous}
    by_id = {d["draft_id"]: d for d in changed}
    removed = replaced(previous, changed, decisions)
    kept = [by_id.get(d["draft_id"], d) for d in previous if d["draft_id"] not in removed]
    merged = kept + [d for d in changed if d["draft_id"] not in was]
    out = []
    for draft in merged:
        if any(dep in removed for dep in draft["depends_on"]):
            waits = [x for dep in draft["depends_on"] for x in (removed[dep] if dep in removed else [dep])]
            draft = {**draft, "depends_on": [x for x in dict.fromkeys(waits) if x != draft["draft_id"]]}
        out.append(draft)
    return out, [i for i in decisions if i["ref"] not in was]


def replaced(
    previous: list[dict[str, Any]], changed: list[dict[str, Any]], decisions: list[dict[str, Any]]
) -> dict[str, list[str]]:
    """The previous plan's tasks a revising run removed, each with the tasks that replace it: its parts for a
    task it split, none for one it left out."""
    was = {d["draft_id"] for d in previous}
    by_id = {d["draft_id"] for d in changed}
    return {
        i["ref"]: list(i.get("replaced_by") or []) if i["decision"] == SPLIT else []
        for i in decisions
        if i["ref"] in was and i["ref"] not in by_id and i["decision"] in (SPLIT, LEAVE_OUT)
    }


def renamed(items: list[dict[str, Any]], removed: dict[str, list[str]]) -> list[dict[str, Any]]:
    """The goal's issues' decisions with each task a revision removed named by the tasks that replace it, through
    any number of rounds. A split issue named its tasks by id: a revision that splits one of those tasks again,
    or leaves it out, must not leave the issue naming a task the plan no longer has."""

    def follow(name: str, seen: frozenset[str]) -> list[str]:
        if name not in removed or name in seen:
            return [name] if name not in removed else []
        return [part for new in removed[name] for part in follow(new, seen | {name})]

    out = []
    for item in items:
        names = list(item.get("replaced_by") or [])
        if item.get("decision") == SPLIT and any(name in removed for name in names):
            item = {**item, "replaced_by": list(dict.fromkeys(p for name in names for p in follow(name, frozenset())))}
        out.append(item)
    return out


# The kinds of change to a plan's tasks, in the order they matter to someone deciding on it.
KINDS = ("added", "removed", "reordered", "changed", "reworded")
_KIND_WORDS = {
    "added": "added",
    "removed": "removed",
    "reordered": "reordered",
    "changed": "changed",
    "reworded": "reworded",
}


def _checks(body: str) -> str:
    """A task's acceptance checks: its body from that heading to the next, without the spacing."""
    found = CHECKS_HEADING.search(body or "")
    if not found:
        return ""
    rest = body[found.end() :]
    return " ".join(re.split(r"^##\s", rest, maxsplit=1, flags=re.MULTILINE)[0].split())


def diff(before: dict, after: dict) -> dict[str, list[dict[str, str]]]:
    """What one plan changes about another, counted by kind, for a person deciding on it: each kind holds the
    tasks of that kind, by id and title. A task is in one kind, the first that fits.

    added, removed: the task is in one plan only. reordered: it waits for a different set of tasks. changed:
    its repo or its acceptance checks differ. reworded: only its title or description differ. `decisions`
    holds the goal's own issues whose decision differs.

    A person shown a line for every changed task, forty of them, cannot tell what the change is. Shown that
    two were added and thirty-eight reworded, they can.
    """
    old = {d["draft_id"]: d for d in before.get("drafts") or []}
    new = {d["draft_id"]: d for d in after.get("drafts") or []}
    found: dict[str, list[dict[str, str]]] = {kind: [] for kind in KINDS}
    found["added"] = [{"id": k, "title": d["title"]} for k, d in new.items() if k not in old]
    found["removed"] = [{"id": k, "title": d["title"]} for k, d in old.items() if k not in new]
    for key, draft in new.items():
        was = old.get(key)
        if was is None:
            continue
        entry = {"id": key, "title": draft["title"]}
        if set(draft.get("depends_on") or []) != set(was.get("depends_on") or []):
            found["reordered"].append(entry)
        elif draft["repo"] != was["repo"] or _checks(draft["body"]) != _checks(was["body"]):
            found["changed"].append(entry)
        elif draft["title"] != was["title"] or draft["body"] != was["body"]:
            found["reworded"].append(entry)
    titles = {i["ref"]: i.get("title") or i["ref"] for i in before.get("issues") or after.get("issues") or []}
    decided = {i["ref"]: i for i in before.get("items") or []}
    found["decisions"] = [
        {"id": item["ref"], "title": titles.get(item["ref"], item["ref"]), "decision": str(item.get("decision"))}
        for item in after.get("items") or []
        if item["ref"] in decided
        and (
            item.get("decision") != decided[item["ref"]].get("decision")
            or set(item.get("depends_on") or []) != set(decided[item["ref"]].get("depends_on") or [])
        )
    ]
    return found


def diff_lines(found: dict[str, list[dict[str, str]]]) -> list[str]:
    """A diff as a few short lines, a count for each kind that has any: "2 tasks added", "38 tasks reworded"."""
    lines = []
    for kind in KINDS:
        n = len(found.get(kind) or [])
        if n:
            lines.append(f"{n} task{'' if n == 1 else 's'} {_KIND_WORDS[kind]}")
    n = len(found.get("decisions") or [])
    if n:
        lines.append(f"{n} existing issue{'' if n == 1 else 's'} decided differently")
    return lines or ["No task changes"]


def at(conn: psycopg.Connection, goal_id: str, version: int) -> dict | None:
    """The goal's plan at that version, or None."""
    with conn.cursor(row_factory=dict_row) as cur:
        cur.execute(f"SELECT {PLAN_COLUMNS} FROM planner.plan WHERE goal_id = %s AND version = %s", (goal_id, version))
        row = cur.fetchone()
    return _plan(row) if row else None


def latest_drafts(events: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """A planning run's drafts from its issue_drafted events, oldest first: the last call for each draft_id is
    the draft, in the order the ids first appeared."""
    drafts: dict[str, dict[str, Any]] = {}
    for event in sorted(events, key=lambda e: e["position"]):
        draft = clean(event.get("payload") or {})
        drafts[draft["draft_id"]] = draft
    return list(drafts.values())


# How a plan's question about a task that removes or loosens a check, a limit or a guard starts (planning.py).
# Such a question holds the plan at every autonomy: no task starts until a person answers it (guard_gaps).
GUARD_GAP = "Loosens a guard:"


def guard_gaps(plan: dict[str, Any] | None) -> list[str]:
    """The plan's open questions about a task that loosens a guard. A person answers each: Fine as planned
    (do it as asked), or one of its choices, which plans again with that answer. Both are on the record."""
    return [g for g in (plan or {}).get("gaps") or [] if str(g).startswith(GUARD_GAP)]


def broad_paths(body: str) -> list[str]:
    """The paths a body names that are a whole top-level directory (one part, no file extension): `tests`,
    `src`. A task that names one locks everything under it."""
    return [p for p in issue_paths(body) if "/" not in p and "." not in p]


def broad_path_gaps(drafts: list[dict[str, Any]]) -> list[str]:
    """A gap for each draft that names a whole top-level directory, saying what it costs and how to fix it."""
    return [
        f"{d['title'] or d['draft_id']} names the whole {', '.join(found)} "
        f"{'directory' if len(found) == 1 else 'directories'} as its paths, so every other task that touches "
        f"{'it' if len(found) == 1 else 'them'} waits for this one. Name the files it changes instead"
        for d in drafts
        if (found := broad_paths(d.get("body") or ""))
    ]


def validate(
    drafts: list[dict[str, Any]],
    repos: list[str],
    items: list[dict[str, Any]] | None = None,
    issues: list[dict[str, Any]] | None = None,
    max_parts: int = split_rule.DEFAULT_MAX_PARTS,
    intake: bool = False,
    may_be_empty: bool = False,
) -> list[str]:
    """Why the plan cannot be approved; empty when it can. repos: the goal's. items and issues: its decisions
    on the issues the goal already had, and those issues. intake: the plan is a watching goal's intake
    (intake.py), whose goal works on under the plans before it. may_be_empty: the plan is of a run that plans
    a goal's later work (later_work.py), which writes no task when nothing is left to build.

    A plan runs something: at least one draft, or one issue it keeps. An intake's may leave out every issue it
    was made over, which decides them all. Each draft has its own draft_id, a title,
    a body that states its acceptance checks, and a repo of the goal. Each decision is on an issue the plan was
    made over; a split names the drafts that replace the issue, at most max_parts of them. Whatever a task waits on is a draft or an issue
    of the plan that it does not leave out, and nothing waits on itself, directly or around a cycle.

    The reasons are written for the planning model, which is sent back with them: they name its draft ids
    and the exact form it got wrong. A person reads `said` instead.
    """
    return [model for model, _ in problems(drafts, repos, items, issues, max_parts, intake, may_be_empty)]


# What a plan is told that leaves out every issue and adds no task (the planner cancels a System health goal for it).
DOES_NOTHING = "the plan runs nothing: it has no new task and keeps no issue"


def issue_name(ref: str, issues: list[dict[str, Any]] | None = None) -> str:
    """An issue as a person names it: its key in its tracker (VL-12, owner/repo#3), or for a task kept in
    Muxxy alone, which has no key anywhere else, its title."""
    scheme, colon, key = ref.partition(":")
    if not colon:
        return ref or "an issue"
    if scheme == "mh" or not key:
        title = next((str(i.get("title") or "") for i in issues or [] if i.get("ref") == ref), "")
        return f'"{title}"' if title else "one of Muxxy's tasks"
    return key


def _draft_name(draft: dict[str, Any]) -> str:
    """A new task as a person names it: its title."""
    return f'"{draft["title"]}"' if draft.get("title") else "a new task with no title"


def listed(names: list[str]) -> str:
    """Names as a person lists them: a, b and c."""
    return names[0] if len(names) == 1 else f"{', '.join(names[:-1])} and {names[-1]}"


def problems(
    drafts: list[dict[str, Any]],
    repos: list[str],
    items: list[dict[str, Any]] | None = None,
    issues: list[dict[str, Any]] | None = None,
    max_parts: int = split_rule.DEFAULT_MAX_PARTS,
    intake: bool = False,
    may_be_empty: bool = False,
) -> list[tuple[str, str]]:
    """Why the plan cannot be approved, each as (what the planning model is told, what a person reads). The
    person's reason names a new task by its title and an issue by its key, never an internal id, and says
    what went wrong in plain words. One fact is told once to a person, however many ids it touched."""
    items, issues = items or [], issues or []
    refs = {issue["ref"] for issue in issues}
    kept = [item for item in items if item["decision"] == KEEP and item["ref"] in refs]
    # An issue left for a person, or for its repo, stays the goal's and asks its owner: the plan does that much.
    stays = [i for i in items if i["ref"] in refs and (left_for_person(i) or left_for_repo(i))]
    if not drafts and not kept and not stays and not (intake and issues) and not may_be_empty:
        if issues:
            return [
                (
                    DOES_NOTHING,
                    "The plan leaves out every issue and adds no new task, so it would do nothing.",
                )
            ]
        return [("the plan has no drafts", "The plan has no tasks.")]
    found: list[tuple[str, str]] = []
    for item in items:
        if left_for_person(item) and not person_steps.step(item["reason"])[0]:
            found.append(
                (
                    f"{item['ref']}: its reason says a person does its work but not the step: say the step",
                    f"The plan leaves {item['ref']} for a person without saying what they do.",
                )
            )
    allowed = {name.lower() for name in repos}
    ids = [d["draft_id"] for d in drafts]
    by_id = {d["draft_id"]: d for d in drafts}
    for draft_id in sorted({i for i in ids if ids.count(i) > 1}):
        found.append(
            (
                f"draft id {draft_id!r} is used by {ids.count(draft_id)} drafts",
                f"The planner wrote {ids.count(draft_id)} tasks under one name, so Muxxy can't tell them apart.",
            )
        )
    known = set(ids)
    out = {item["ref"]: item["decision"] for item in items if item["decision"] in (SPLIT, LEAVE_OUT)}

    def named(ref: str) -> str:
        """Whatever a task names: a new task by its title, an issue by its key."""
        return _draft_name(by_id[ref]) if ref in by_id else issue_name(ref, issues)

    def waits_on(name: str, said: str, dep: str) -> None:
        if dep in out:
            how = "leaves out" if out[dep] == LEAVE_OUT else "splits: wait on the tasks that replace it"
            plainly = "leaves out" if out[dep] == LEAVE_OUT else "splits into other tasks"
            found.append(
                (
                    f"{name}: waits on {dep}, which the plan {how}",
                    f"{said} waits on {named(dep)}, which the plan {plainly}.",
                )
            )
        elif dep not in known and dep not in refs and not EXISTING_REF.match(dep):
            found.append(
                (
                    f"{name}: depends on {dep}, which is no draft and no issue (owner/repo#number)",
                    f"{said} waits on something that isn't in the plan.",
                )
            )

    for draft in drafts:
        name = draft["draft_id"] or "(no id)"
        said = _draft_name(draft)
        if not DRAFT_ID.match(draft["draft_id"]):
            found.append(
                (
                    f"{name}: a draft id is lowercase letters, digits and hyphens, at most 40",
                    f"The planner wrote {said} in a form Muxxy can't read.",
                )
            )
        if not draft["title"]:
            found.append((f"{name}: needs a title", "A new task has no title."))
        if not CHECKS_HEADING.search(draft["body"]):
            found.append(
                (
                    f"{name}: its body needs a '## Acceptance checks' section",
                    f"{said} doesn't say how to check it's done.",
                )
            )
        checks = checks_as_written(draft["body"])
        if checks and all(not is_command(c) and MANUAL_CHECK.search(c) for c in checks):
            found.append((f"{name}: {MANUAL_ONLY}", MANUAL_ONLY))
        if draft["repo"].lower() not in allowed:
            where = (
                f"is for {draft['repo']}, which isn't one of this goal's repos" if draft["repo"] else "names no repo"
            )
            found.append(
                (
                    f"{name}: repo {draft['repo'] or '(none)'} is not one of the goal's ({', '.join(repos)})",
                    f"{said} {where}.",
                )
            )
        for dep in draft["depends_on"]:
            if dep == draft["draft_id"]:
                found.append((f"{name}: depends on itself", f"{said} waits on itself."))
            else:
                waits_on(name, said, dep)
    seen: set[str] = set()
    for item in items:
        ref = item["ref"] or "(no ref)"
        said = issue_name(item["ref"], issues) if item["ref"] else "an issue"
        if item["ref"] not in refs:
            found.append(
                (
                    f"{ref}: is not one of the goal's issues, so the plan cannot decide on it",
                    f"The plan decides on {said}, which isn't one of this goal's issues.",
                )
            )
            continue
        if item["ref"] in seen:
            found.append((f"{ref}: has more than one decision", f"The plan decides on {said} more than once."))
        seen.add(item["ref"])
        if item["decision"] not in DECISIONS:
            found.append(
                (
                    f"{ref}: its decision is {item['decision']!r}, not one of {', '.join(DECISIONS)}",
                    f"The plan doesn't say whether to keep {said}, split it or leave it out.",
                )
            )
        if item["decision"] == SPLIT:
            if not item["replaced_by"]:
                found.append(
                    (
                        f"{ref}: is split, so name the new tasks that replace it",
                        f"The planner split {said} but didn't say which tasks replace it.",
                    )
                )
            if len(item["replaced_by"]) > max_parts:
                found.append(
                    (
                        f"{ref}: is split into {len(item['replaced_by'])} tasks, and an issue becomes at most "
                        f"{max_parts}. Merge its tasks into {max_parts} or fewer, each the largest change one run "
                        "can finish",
                        f"The plan splits {said} into {len(item['replaced_by'])} tasks, more than the {max_parts} "
                        "one issue may become.",
                    )
                )
            missing = [d for d in item["replaced_by"] if d not in known]
            found += [
                (
                    f"{ref}: is replaced by {d}, which is no draft of the plan",
                    f"The plan splits {said} into tasks it doesn't have. Plan again to fix it.",
                )
                for d in missing
            ]
        if item["decision"] != KEEP:
            continue
        for dep in item["depends_on"]:
            if dep == item["ref"]:
                found.append((f"{ref}: depends on itself", f"{said} waits on itself."))
            else:
                waits_on(ref, said, dep)
    if cycle := _cycle(drafts, kept):
        loop = list(dict.fromkeys(named(node) for node in cycle))
        found.append(
            (
                f"the plan's tasks depend on each other in a cycle: {' -> '.join(cycle)}",
                f"{listed(loop)} wait on each other in a loop, so none of them can start.",
            )
        )
    return [(model, plain[:1].upper() + plain[1:]) for model, plain in found]


# The reasons a plan is saved with that do not come from `problems`, each saved with its kind and facts beside
# it (the plan's `invalid_facts`, by the reason): a planning run that stopped at a limit (`stopped`: limit,
# tasks) or ended otherwise (`ended`: status), and a task sized too large or missing parts (`sized`: draft_id,
# large, missing; draft_sizes.facts).
_LACKS_SAID = {
    "acceptance_checks": "doesn't say how to check it's done",
    "paths": "doesn't name the files it changes",
    "testable_outcome": "doesn't say what a test can prove",
}
# What a person reads for a reason no rule here knows, such as one an older planner saved.
UNKNOWN = "The planner left a problem in the plan that it has to fix."


def _said_other(facts: dict[str, Any] | None, drafts: list[dict[str, Any]]) -> str:
    """A person's reason for one the plan was saved with that `problems` did not make, from its recorded facts."""
    facts = facts or {}
    kind = facts.get("kind")
    if kind == "stopped":
        n = int(facts.get("tasks") or 0)
        return (
            f"Planning hit its {facts.get('limit')} limit after writing {n} task{'' if n == 1 else 's'}, "
            "so the plan isn't finished."
        )
    if kind == "ended":
        how = {"failed": "failed", "canceled": "was canceled"}.get(str(facts.get("status")), "stopped")
        return f"The planning run {how} before it finished the plan."
    if kind == "sized":
        draft = next((d for d in drafts if d["draft_id"] == facts.get("draft_id")), None)
        name = _draft_name(draft) if draft else "A new task"
        parts = ["is too big for one pull request"] if facts.get("large") else []
        parts += [plain for what, plain in _LACKS_SAID.items() if what in (facts.get("missing") or [])]
        return f"{name} {listed(parts) if parts else 'needs another look'}."
    return UNKNOWN


def said(plan: dict[str, Any] | None, repos: list[str]) -> list[str]:
    """Why the plan cannot be approved, for a person: each reason it was saved with (`invalid`, written for
    the planning model) in plain words, naming tasks by title and issues by key, each fact once. Empty when
    it can be approved. repos: the goal's."""
    if not plan or not plan.get("invalid"):
        return []
    drafts = [clean(d) for d in plan.get("drafts") or []]
    items = [clean_item(i) for i in plan.get("items") or []]
    issues = [clean_issue(i) for i in plan.get("issues") or []]
    plain = dict(problems(drafts, repos, items, issues))
    facts = plan.get("invalid_facts") or {}
    # A plan saved before reasons had facts still records the limit its planning run stopped at.
    stopped = {"kind": "stopped", "limit": plan["stopped_at"], "tasks": len(drafts)} if plan.get("stopped_at") else None
    return list(
        dict.fromkeys(
            plain.get(reason) or _said_other(facts.get(str(reason)) or stopped, drafts) for reason in plan["invalid"]
        )
    )


def _cycle(drafts: list[dict[str, Any]], kept: list[dict[str, Any]] | None = None) -> list[str] | None:
    """One cycle among the dependencies of the drafts and the kept issues, as the names along it, or None."""
    deps = {d["draft_id"]: [x for x in d["depends_on"] if x != d["draft_id"]] for d in drafts}
    deps.update({i["ref"]: [x for x in i["depends_on"] if x != i["ref"]] for i in kept or []})
    done: set[str] = set()

    def visit(node: str, path: list[str]) -> list[str] | None:
        if node in path:
            return [*path[path.index(node) :], node]
        if node in done or node not in deps:
            return None
        for dep in deps[node]:
            if found := visit(dep, [*path, node]):
                return found
        done.add(node)
        return None

    for draft_id in deps:
        if found := visit(draft_id, []):
            return found
    return None


def ordered(drafts: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """The drafts with each one after the drafts it depends on, otherwise in the order given. For a valid plan."""
    by_id = {d["draft_id"]: d for d in drafts}
    placed: list[dict[str, Any]] = []
    seen: set[str] = set()

    def place(draft: dict[str, Any]) -> None:
        if draft["draft_id"] in seen:
            return
        seen.add(draft["draft_id"])
        for dep in draft["depends_on"]:
            if dep in by_id:
                place(by_id[dep])
        placed.append(draft)

    for draft in drafts:
        place(draft)
    return placed


def _plan(row: dict) -> dict:
    row["created_at"] = row["created_at"].isoformat()
    # Every decision as a plan holds one now, whenever it was saved: one saved before items had a kind gets it
    # from its reason's opening here, so no reader, the console's included, reads the words for it.
    row["items"] = [clean_item(i) for i in row.get("items") or []]
    # A plan saved before plans named later work has none.
    row["later"] = [str(line) for line in row.get("later") or []]
    return row


def save(
    conn: psycopg.Connection,
    goal_id: str,
    drafts: list[dict[str, Any]],
    invalid: list[str],
    source: str,
    created_by: str,
    task_id: str | None = None,
    note: str | None = None,
    items: list[dict[str, Any]] | None = None,
    summary: str = "",
    gaps: list[str] | None = None,
    gap_choices: dict[str, list[str]] | None = None,
    issues: list[dict[str, Any]] | None = None,
    stopped_at: str | None = None,
    invalid_facts: dict[str, dict[str, Any]] | None = None,
    later: list[str] | None = None,
) -> dict:
    """Saves the plan as the goal's next version. source: planned (from a planning task) or edited.
    stopped_at: the limit its planning run ended at, when it ended at one. invalid_facts: the kind and facts of
    each reason in `invalid` that the plan's own validation did not make, by the reason (`said` reads them).
    later: the work the plan leaves for later (later_work.py). None keeps what the version before named, so an
    edit, a fix or a revision that says nothing of it never ends the goal with that work unplanned."""
    with conn.transaction(), conn.cursor(row_factory=dict_row) as cur:
        cur.execute("SELECT id FROM planner.goal WHERE id = %s FOR UPDATE", (goal_id,))
        cur.execute("SELECT coalesce(max(version), 0) AS v FROM planner.plan WHERE goal_id = %s", (goal_id,))
        version = cur.fetchone()["v"] + 1
        # A question about a task that loosens a guard is a person's to answer: a planner fix or a revision that
        # leaves it out does not answer it. It goes on into each new version until a person dismisses or answers
        # it, which takes it out of the version it was asked on (dismiss_gap).
        cur.execute("SELECT gaps, later FROM planner.plan WHERE goal_id = %s AND version = %s", (goal_id, version - 1))
        before = cur.fetchone()
        carried = [g for g in guard_gaps(before) if g not in (gaps or [])]
        gaps = [*(gaps or []), *carried]
        if later is None:
            later = list((before or {}).get("later") or [])
        cur.execute(
            "INSERT INTO planner.plan (goal_id, version, drafts, invalid, source, task_id, note, created_by, items, "
            "summary, gaps, issues, stopped_at, gap_choices, invalid_facts, later) "
            "VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s) "
            f"RETURNING {PLAN_COLUMNS}",
            (
                goal_id,
                version,
                Jsonb(drafts),
                Jsonb(invalid),
                source,
                task_id,
                note,
                created_by,
                Jsonb(items or []),
                summary,
                Jsonb(gaps or []),
                Jsonb(issues or []),
                stopped_at,
                # Only for the gaps this version has: an answer to a question that is gone is no button.
                Jsonb({gap: options for gap, options in (gap_choices or {}).items() if gap in (gaps or [])}),
                Jsonb({reason: facts for reason, facts in (invalid_facts or {}).items() if reason in invalid}),
                Jsonb([str(line).strip() for line in later if str(line).strip()]),
            ),
        )
        return _plan(cur.fetchone())


# The source of a watching goal's first plan (save_watching).
WATCHING = "watch"


def save_watching(conn: psycopg.Connection, goal_id: str, who: str) -> dict:
    """Saves a watching goal's first plan, empty and approved by `who`, the person who started the goal. Its
    issues come as the label watch adds them, so no planning run spends on a goal with none yet. `problems`
    refuses an empty plan from any planning run but the one that found a goal's later work built
    (later_work.py)."""
    with conn.transaction():
        plan = save(conn, goal_id, [], [], WATCHING, who)
        set_approved(conn, goal_id)
    return plan


def latest(conn: psycopg.Connection, goal_id: str) -> dict | None:
    with conn.cursor(row_factory=dict_row) as cur:
        cur.execute(
            f"SELECT {PLAN_COLUMNS} FROM planner.plan WHERE goal_id = %s ORDER BY version DESC LIMIT 1", (goal_id,)
        )
        row = cur.fetchone()
    return _plan(row) if row else None


def dismiss_gap(conn: psycopg.Connection, goal_id: str, version: int, gap: str, who: str) -> bool:
    """Takes one gap out of that plan version's gaps and records who dismissed it, and when, in its
    dismissed_gaps. The version is changed in place. False when that version has no such gap."""
    with conn.transaction(), conn.cursor(row_factory=dict_row) as cur:
        cur.execute("SELECT gaps FROM planner.plan WHERE goal_id = %s AND version = %s FOR UPDATE", (goal_id, version))
        row = cur.fetchone()
        gaps = list((row or {}).get("gaps") or [])
        if gap not in gaps:
            return False
        cur.execute(
            "UPDATE planner.plan SET gaps = %s, dismissed_gaps = dismissed_gaps || "
            "jsonb_build_array(jsonb_build_object('gap', %s::text, 'by', %s::text, 'at', now())) "
            "WHERE goal_id = %s AND version = %s",
            (Jsonb([g for g in gaps if g != gap]), gap, who, goal_id, version),
        )
        return True


def from_task(conn: psycopg.Connection, goal_id: str, task_id: str) -> dict | None:
    """The plan version a planning task's drafts were saved as, if they have been."""
    with conn.cursor(row_factory=dict_row) as cur:
        cur.execute(f"SELECT {PLAN_COLUMNS} FROM planner.plan WHERE goal_id = %s AND task_id = %s", (goal_id, task_id))
        row = cur.fetchone()
    return _plan(row) if row else None


def record_created(conn: psycopg.Connection, goal_id: str, version: int, draft_id: str, ref: str) -> None:
    """Notes the issue created for a draft, as soon as it exists, so an interrupted approval does not make it twice."""
    with conn.transaction():
        conn.execute(
            "UPDATE planner.plan SET created = created || %s WHERE goal_id = %s AND version = %s",
            (Jsonb({draft_id: ref}), goal_id, version),
        )


def created_refs(conn: psycopg.Connection, goal_id: str) -> set[str]:
    """Every issue the goal's plans created, by ref, across all their versions."""
    rows = conn.execute("SELECT created FROM planner.plan WHERE goal_id = %s", (goal_id,)).fetchall()
    return {str(ref) for (created,) in rows for ref in (created or {}).values()}


def set_tracked(conn: psycopg.Connection, goal_id: str, version: int, tracked: bool) -> None:
    """Notes where an approval put the plan's new tasks: the goal's tracker, or the meta-harness alone."""
    with conn.transaction():
        conn.execute(
            "UPDATE planner.plan SET tracked = %s WHERE goal_id = %s AND version = %s", (tracked, goal_id, version)
        )


def set_plan_task(
    conn: psycopg.Connection,
    goal_id: str,
    task_id: str | None,
    issues: list[dict[str, Any]] | None = None,
    base_version: int | None = None,
) -> None:
    """Records the goal's planning task in flight, with the issues it was given and the plan version it revises
    (base_version; None for one that plans afresh); None when it has none. When one is set, the time is kept
    as when planning was asked for, and stays after the task ends."""
    with conn.transaction():
        conn.execute(
            "UPDATE planner.goal SET plan_task_id = %s, plan_issues = %s, plan_base_version = %s, "
            "updated_at = now(), "
            "plan_asked_at = CASE WHEN %s::text IS NULL THEN plan_asked_at ELSE now() END WHERE id = %s",
            (
                task_id,
                Jsonb(issues) if task_id and issues is not None else None,
                base_version if task_id else None,
                task_id,
                goal_id,
            ),
        )


def asked_at(conn: psycopg.Connection, goal_id: str) -> datetime | None:
    """When the goal's planning task in flight, or its last one, was asked for; None when it never had one."""
    row = conn.execute("SELECT plan_asked_at FROM planner.goal WHERE id = %s", (goal_id,)).fetchone()
    return row[0] if row else None


def plan_issues(conn: psycopg.Connection, goal_id: str) -> list[dict[str, Any]]:
    """The issues the goal's planning task in flight was given."""
    row = conn.execute("SELECT plan_issues FROM planner.goal WHERE id = %s", (goal_id,)).fetchone()
    return list(row[0] or []) if row else []


# How long an approval's claim stands with nothing heard from it. An approval that long is taken for dead (the
# planner restarted under it), so the plan can be approved again; what it created is on the plan, and is not
# made twice.
APPROVAL_CLAIM_MINUTES = 15


def claim_approval(
    conn: psycopg.Connection, goal_id: str, by: str | None = None, track: bool = True, version: int | None = None
) -> bool:
    """Claim the goal's plan for one approval, so two never both create its issues. False while another
    approval holds the claim. The claim keeps who approved, whether into the goal's tracker (track) and the plan
    version they approved, so a planner that restarts under the approval carries it on as they asked
    (resumable_approvals)."""
    with conn.transaction():
        claimed = conn.execute(
            "UPDATE planner.goal SET approving_at = now(), approve_error = NULL, approving_by = %s, "
            "approving_track = %s, approving_version = %s WHERE id = %s "
            "AND (status = 'planning' OR intake_at IS NOT NULL) "
            "AND (approving_at IS NULL OR approving_at < now() - make_interval(mins => %s))",
            (by, track, version, goal_id, APPROVAL_CLAIM_MINUTES),
        )
        return claimed.rowcount == 1


# A claim a planner carries on after a restart: it names who approved, its goal is still planning or its intake is
# open (intake.py), it is fresh, and the plan version it approved is still the newest. Any other claim a stopped planner left is let go.
_RESUMABLE = (
    "SELECT g.id FROM planner.goal g WHERE g.approving_by IS NOT NULL "
    "AND (g.status = 'planning' OR g.intake_at IS NOT NULL) "
    "AND g.approving_at >= now() - make_interval(mins => %s) "
    "AND g.approving_version = (SELECT max(p.version) FROM planner.plan p WHERE p.goal_id = g.id)"
)


def resumable_approvals(conn: psycopg.Connection) -> list[tuple[str, str, bool]]:
    """The approvals a stopped planner left that name who approved: the goal, the person and whether into the
    goal's tracker. Each claim is renewed, so it holds while the planner starting now carries it on."""
    with conn.transaction():
        rows = conn.execute(
            "UPDATE planner.goal SET approving_at = now() WHERE approving_at IS NOT NULL AND id IN ("
            + _RESUMABLE
            + ") "
            "RETURNING id, approving_by, COALESCE(approving_track, true)",
            (APPROVAL_CLAIM_MINUTES,),
        ).fetchall()
    return [(row[0], row[1], bool(row[2])) for row in rows]


# How often a running approval says it is still alive, well inside APPROVAL_CLAIM_MINUTES: an approval of a large
# plan can run longer than the claim, and must not be taken for dead while it is still creating issues.
APPROVAL_REFRESH_SECONDS = 60.0


def end_orphaned_approvals(conn: psycopg.Connection) -> list[str]:
    """Lets go of every approval claim a planner left when it stopped that the planner starting now does not carry
    on (_RESUMABLE): one planner runs, so a claim found as it starts is held by nothing.
    Without this a plan could not be approved, by its owner or by YOLO, until the claim aged out
    (APPROVAL_CLAIM_MINUTES). What the stopped approval created is on the plan, so approving again carries on
    from it. Returns the goals whose claim was let go."""
    with conn.transaction():
        rows = conn.execute(
            "UPDATE planner.goal SET approving_at = NULL, approve_error = %s WHERE approving_at IS NOT NULL "
            "AND id NOT IN (" + _RESUMABLE + ") RETURNING id",
            (
                "the planner restarted while approving this plan. Approve it again to finish: the tasks already "
                "created are kept",
                APPROVAL_CLAIM_MINUTES,
            ),
        ).fetchall()
    return [row[0] for row in rows]


def keep_approval(conn: psycopg.Connection, goal_id: str) -> None:
    """Renew a running approval's claim, so a second approval cannot join it however long it runs."""
    with conn.transaction():
        conn.execute(
            "UPDATE planner.goal SET approving_at = now() WHERE id = %s AND approving_at IS NOT NULL", (goal_id,)
        )


def end_approval(conn: psycopg.Connection, goal_id: str, error: str | None = None) -> None:
    """Let the approval's claim go, keeping why it stopped when it did not finish."""
    with conn.transaction():
        conn.execute(
            "UPDATE planner.goal SET approving_at = NULL, approve_error = %s, approving_by = NULL, "
            "approving_track = NULL, approving_version = NULL WHERE id = %s",
            (error, goal_id),
        )


def approval(conn: psycopg.Connection, goal_id: str) -> dict:
    """Whether an approval of the goal's plan is running now, and why the last one stopped, if it did."""
    row = conn.execute(
        "SELECT approving_at IS NOT NULL AND approving_at >= now() - make_interval(mins => %s), approve_error "
        "FROM planner.goal WHERE id = %s",
        (APPROVAL_CLAIM_MINUTES, goal_id),
    ).fetchone()
    return {"approving": bool(row and row[0]), "approve_error": row[1] if row else None}


def set_approved(conn: psycopg.Connection, goal_id: str) -> None:
    with conn.transaction():
        conn.execute(
            "UPDATE planner.goal SET plan_approved_at = now(), plan_task_id = NULL, updated_at = now() WHERE id = %s",
            (goal_id,),
        )
