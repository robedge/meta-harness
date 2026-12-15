"""Jira Cloud as a tracker. One Jira site holds many projects, and a goal says which project its issues are in.

An issue's ref is `jira:<KEY>`, such as `jira:PROJ-123`. The `trackers` configuration holds the site and the
projects the meta-harness works in:

    "jira": {"site": "https://example.atlassian.net", "default_project": "PROJ",
             "projects": {"PROJ": {"issue_type": "Story", "statuses": {"in_review": "In Code Review"}}}}

A workflow belongs to a project, so what depends on one is set for each project: `issue_type` (the type of an
issue the planner creates; Task when unset) and `statuses` (the project's own name for todo, in_progress,
in_review or done, where its workflow's names are not the usual), with `unplanned_status` for an issue closed
without its work done (Won't Do when unset). `default_project` is required and is one of
`projects`: the project a new goal starts with. A goal that uses Jira names one of the listed projects (its
tracker setting `project`), and its repos as every goal does. It may also name a `parent`, one of the project's
open epics by ref: the issues its plan creates go under it.

A configuration saved before projects were listed has `issue_type` and `statuses` for the whole site and no
`projects`. It keeps working as it did, any project allowed, until its next save, which needs the projects.

Which repo an issue's work is done in: the one the issue names, by a `Repo: owner/name` line in its description
or a `repo:<name>` label. An issue that names no repo, in a goal with one, is in that repo. An issue that names
none of the goal's repos is held until it does, in a goal with one repo too.

Calls sign in as one Jira account: MH_JIRA_EMAIL and MH_JIRA_TOKEN, an API token of that account. They use
REST API version 2, whose descriptions and comments are text (wiki markup), which is what the planner reads an
issue's `## Acceptance checks`, `Paths:` and `Depends on:` lines from. Muxxy writes Markdown, so every description
and comment it sends goes through `wiki`, and `markdown` reads it back as the same Markdown. A description Muxxy
wrote in Markdown, before it wrote wiki markup, reads as it always did.

A status name or issue type the site lacks is caught in two places, and saving the configuration is neither: it
makes no call to Jira. The console refuses the name at entry, where it offers `choices`. The adapter reports it
at first use: the first time it moves an issue to a configured status or creates an issue of a configured type,
it checks the name against the same `choices`, and a name the list lacks gets a warning that names the setting,
the value and the names the site has. The issue then fails to move or be created as before; the warning says
why. A check that cannot reach Jira says nothing and is tried again at the next use.
"""

import asyncio
import json
import logging
import re
import time
import weakref
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from typing import Any

import httpx

from meta_harness import goal_repos, passes
from meta_harness import outbound
from meta_harness import remote
from meta_harness.issue_text import acceptance_checks, issue_paths
from meta_harness.trackers.base import (
    CLOSED_DONE,
    CLOSED_WONT_DO,
    ASSIGNEE,
    DONE,
    IN_PROGRESS,
    IN_REVIEW,
    MOVED,
    STATUSES,
    THERE,
    TODO,
    UNSET,
    Issue,
    Listed,
    Listing,
    Marked,
    Ready,
    Setting,
    Source,
    Supported,
    TrackerError,
    TrackerSettingError,
    assignee_setting,
    check_assignee,
    check_section,
    configured_label,
    unknown_person,
    with_section,
)
from meta_harness.said import capped
from meta_harness import environment

log = logging.getLogger(__name__)

SCHEME = "jira"
REF = re.compile(r"^jira:(?P<key>[A-Z][A-Z0-9_]+-\d+)$")
# The goal setting that has Muxxy choose the repo of an issue that names none.
FIND_REPO = "find_repo"
PROJECT = re.compile(r"^[A-Z][A-Z0-9_]+$")
FIELDS = ["summary", "description", "labels", "status", "updated", "reporter", "issuelinks", "parent"]
PAGE = 100
# How long a project's people are kept before they are read again, and how many of their pages are read at once.
PEOPLE_SECONDS = 600.0
# How long a project's open issues' labels are kept before they are read again, in the background.
LABELS_SECONDS = 600.0
# How many projects' open issues are kept, by site, account and project.
LISTINGS_MOST = 50
# What a list to pick from shows of each issue, and how many words of a search are used.
LISTED = ["summary", "labels", "status", "updated"]
SEARCH_WORDS = 8
PAGES_AT_ONCE = 4
# The goal setting that names the issue a plan's issues are created under: one of `choices("parent")`, by ref.
PARENT = "parent"
# "Depends on: PROJ-12, PROJ-13" lines in a description, beside the issue's own "is blocked by" links.
DEPENDS_LINE = re.compile(r"^\s*depends on:\s*(.+)$", re.IGNORECASE | re.MULTILINE)
DEPENDS_KEY = re.compile(r"\b[A-Z][A-Z0-9_]+-\d+\b")
# "Repo: owner/name" in a description, and a "repo:<name>" label: which of the goal's repos the issue is for.
REPO_LINE = re.compile(r"^\s*repo:\s*`?([\w.-]+(?:/[\w.-]+)?)`?\s*$", re.IGNORECASE | re.MULTILINE)
REPO_LABEL = re.compile(r"^repo:([\w.-]+(?:/[\w.-]+)?)$", re.IGNORECASE)
# What a workflow most often calls each status of ours, most usual first. In review is any status with "review"
# in its name.
USUAL = {
    TODO: ("to do", "todo", "open", "backlog"),
    IN_PROGRESS: ("in progress", "in dev", "in development", "doing"),
    DONE: ("done", "closed", "resolved", "complete", "completed"),
}
# Jira's three status categories, which every workflow's statuses belong to, for each status of ours.
CATEGORY = {TODO: "new", IN_PROGRESS: "indeterminate", IN_REVIEW: "indeterminate", DONE: "done"}


# The issue type of an epic in a Jira project that names no other (its `epic_type` in the trackers configuration).
EPIC_TYPE = "Epic"
# A project's setting: the status an issue needs before a goal takes it in.
PICKUP = "pickup_status"
# A project's setting: the status an issue moves to when it closes without its work done.
UNPLANNED = "unplanned_status"


@dataclass(frozen=True)
class Site:
    """The Jira site, as the trackers configuration describes it."""

    site: str
    # For the whole site, from before projects were listed: what a project that sets none of its own uses.
    issue_type: str = "Task"
    statuses: dict[str, str] = field(default_factory=dict)
    # Each listed project's own issue_type and statuses, by its key.
    projects: dict[str, dict[str, Any]] = field(default_factory=dict)

    def issue_type_of(self, project: str) -> str:
        """The type of an issue the planner creates in the project."""
        return str((self.projects.get(project) or {}).get("issue_type") or self.issue_type)

    def epic_type_of(self, project: str) -> str:
        """The type of the issue that stands for a whole plan in the project: its `epic_type`, else Epic."""
        return str((self.projects.get(project) or {}).get("epic_type") or EPIC_TYPE)

    def statuses_of(self, project: str) -> dict[str, str]:
        """The project's own names for our statuses."""
        return dict((self.projects.get(project) or {}).get("statuses") or self.statuses)

    def pickup_status_of(self, project: str) -> str:
        """The status an issue of the project needs before a goal takes it in: empty when any open one will do."""
        return str((self.projects.get(project) or {}).get(PICKUP) or "").strip()

    def unplanned_status_of(self, project: str) -> str:
        """The status an issue of the project moves to when it closes without its work done: empty when the
        project names none, and the workflow's usual name for one is looked for (WONT_DO)."""
        return str((self.projects.get(project) or {}).get(UNPLANNED) or "").strip()


class Connections:
    """The adapter's HTTP client, one per event loop, shared by every copy bound to a goal."""

    def __init__(self) -> None:
        # What was checked against the site's lists, by project, setting and name: once for every copy.
        self.checked: set[tuple[str, str, str]] = set()
        # Each project's people with when they were read, by site, account and project, and the lock its read
        # holds, so requests at the same time share one. A lock belongs to its event loop.
        self.people: dict[tuple[str, str, str], tuple[float, list[dict[str, str]]]] = {}
        self.reading: weakref.WeakKeyDictionary[asyncio.AbstractEventLoop, dict[tuple[str, ...], asyncio.Lock]] = (
            weakref.WeakKeyDictionary()
        )
        # Each project's open issues without their descriptions and when they were read, by site, account and
        # project (open_listing), and the reads under way in the background, which belong to their event loop.
        self.listed: dict[tuple[str, str, str], tuple[float, tuple[Listed, ...]]] = {}
        # Why the newest background read of a project failed, until one works.
        self.failed: dict[tuple[str, str, str], str] = {}
        self.refreshing: weakref.WeakKeyDictionary[
            asyncio.AbstractEventLoop, dict[tuple[str, str, str], asyncio.Task]
        ] = weakref.WeakKeyDictionary()
        self.clients: weakref.WeakKeyDictionary[asyncio.AbstractEventLoop, remote.Remote] = weakref.WeakKeyDictionary()

    def client(self, transport: httpx.AsyncBaseTransport | None) -> remote.Remote:
        """Jira, on connections reused for every call of this event loop: a connection per call, and a labels
        read is one call per hundred issues, runs the VM out of ports to Jira's one address."""
        loop = asyncio.get_running_loop()
        if loop not in self.clients:
            self.clients[loop] = remote.connect("jira", transport=transport, repeat=_only_reads)
        return self.clients[loop]


def _only_reads(request: httpx.Request) -> bool:
    """Jira's issue search is a POST that changes nothing, so it can be repeated like a GET."""
    return request.url.path.endswith("/search/jql")


def ref_for(key: str) -> str:
    return f"jira:{key}"


def parse_ref(ref: str) -> str:
    """The issue key a ref names."""
    match = REF.match(ref)
    if not match:
        raise ValueError(f"{ref!r} is not jira:<PROJECT>-<number>")
    return match["key"]


# A host name, as a site's address holds it and as MH_JIRA_ALLOWED_HOSTS lists it.
HOST = r"[a-z0-9-]+(?:\.[a-z0-9-]+)*"


def allowed_hosts() -> list[str]:
    """The hosts beyond *.atlassian.net that the Jira token may be sent to: MH_JIRA_ALLOWED_HOSTS, comma-separated,
    read from the environment at each call."""
    return [h.strip().lower() for h in environment.MH_JIRA_ALLOWED_HOSTS().split(",") if h.strip()]


def site_allowed(site: str) -> bool:
    """Whether the Jira token may be sent to the site: an https *.atlassian.net host, or one of `allowed_hosts`."""
    match = re.fullmatch(rf"https://({HOST})(?::443)?/?", site or "")
    if not match:
        return False
    host = match[1]
    return (host.endswith(".atlassian.net") and len(host) > len(".atlassian.net")) or host in allowed_hosts()


def check_allowed_hosts() -> None:
    """At planner startup: checks MH_JIRA_ALLOWED_HOSTS, and the stored site against it, so a change to either
    shows before the first Jira call fails.

    A stored site the list does not allow is logged as a setup problem, and the planner starts: the token is
    refused already, which is the safe side, and goals on other trackers still run.

    Raises:
        RuntimeError: An entry is not a host name. It decides where the token goes, and nobody can tell which
            host it meant, so the planner stops, naming the setting (AGENTS.md: when unsure, stop).
    """
    if bad := [host for host in allowed_hosts() if not re.fullmatch(HOST, host)]:
        listed = ", ".join(repr(host) for host in bad)
        raise RuntimeError(
            f"MH_JIRA_ALLOWED_HOSTS holds entries that are not host names: {listed}. List host names only, such as "
            "jira.example.com, separated by commas, then restart the planner"
        )
    try:
        site = configured_site().site
    except Exception:  # noqa: BLE001 - every reader of the configuration reports it; each Jira call checks the site
        return
    if site and not site_allowed(site):
        log.error(
            "the Jira site %s is not an https *.atlassian.net host or one in MH_JIRA_ALLOWED_HOSTS, so every Jira call "
            "fails. Add its host to MH_JIRA_ALLOWED_HOSTS, or set the site under Configuration, Issue trackers, Jira",
            site,
            extra={"problem": "setup", "fix_at": "config:trackers"},
        )


def configured_site() -> Site:
    """The site from the trackers configuration; an empty address when Jira is not set up."""
    from meta_harness.trackers import registry

    jira = registry.settings(SCHEME) or {}
    return Site(
        site=str(jira.get("site", "")).rstrip("/"),
        issue_type=str(jira.get("issue_type") or "Task"),
        statuses=dict(jira.get("statuses") or {}),
        projects={key: dict(spec or {}) for key, spec in (jira.get("projects") or {}).items()},
    )


def repo_for(repos: tuple[str, ...], body: str, labels: list[str], finds: bool = False) -> str:
    """Which of the goal's repos the issue's work is done in: the one its text names (`repo_named`), or the one
    repo of a goal that has one when the text names no repo. "" when the text names none of the goal's repos, so
    the sweep holds the issue: work never runs in a repo the issue did not ask for. finds: the goal has Muxxy
    find its issues' repos (`finds_repo`), so its one repo is where it starts and no issue's default."""
    if len(repos) == 1 and not finds and not repos_named(body, labels):
        return goal_repos.item_repo(repos)
    return repo_named(repos, body, labels)


def repo_named(repos: Sequence[str], body: str, labels: list[str]) -> str:
    """Which of the goal's repos the issue's own text names: the first name it writes that fits exactly one of
    them. "" when it names none of them. Unlike `repo_for`, a goal with one repo gives no default: only this
    lifts a hold for the issue's repo (sweep._take_in_one)."""
    for name in repos_named(body, labels):
        found = repos_matching(name, repos)
        if len(found) == 1:
            return found[0]
    return ""


def repos_named(body: str, labels: Sequence[str]) -> list[str]:
    """The repos an issue's text names, as written: each `Repo:` line of its description, then each `repo:<name>`
    label. The one reader of both, for the adapter and the label watch: each checks the names against its own
    repos (`repos_matching`)."""
    return REPO_LINE.findall(body or "") + [m[1] for label in labels if (m := REPO_LABEL.match(label))]


def repos_matching(name: str, repos: Sequence[str]) -> list[str]:
    """The repos a name an issue wrote stands for, by owner/name or by name alone."""
    wanted = name.lower()
    return [r for r in repos if wanted in (r.lower(), r.lower().split("/")[-1])]


# Muxxy writes Markdown and Jira's REST API v2 takes wiki markup: `wiki` turns the one into the other, and
# `markdown` turns it back, so the planner reads what was written.

# A Markdown fence that opens or closes a code block, with its language.
MD_FENCE = re.compile(r"^[ \t]*(?P<fence>`{3,}|~{3,})[ \t]*(?P<lang>[^`\s]*)[^`]*$")
MD_HEADING = re.compile(r"^(#{1,6})[ \t]+(.*?)[ \t]*$")
MD_ITEM = re.compile(r"^(?P<indent>[ \t]*)(?P<mark>[-*+]|\d+[.)])[ \t]+(?P<text>.*)$")
# Inline code, a link and a bare address: wiki() writes each in wiki markup and escapes nothing inside it.
MD_INLINE = re.compile(
    r"(?<!`)(?P<ticks>`+)(?!`)(?P<code>.+?)(?<!`)(?P=ticks)(?!`)"
    r"|\[(?P<text>[^\]\n]+)\]\((?P<url>[^)\s]+)\)"
    r"|(?P<bare>\bhttps?://[^\s<>]+)"
)
MD_BOLD = re.compile(r"\*\*(?=\S)(.+?)(?<=\S)\*\*")
# What wiki markup reads as formatting wherever it is: a macro, a link or a mention, a table cell.
WIKI_ALWAYS = re.compile(r"(?<!\\)[{\[|]")
# Two or three hyphens are a dash.
WIKI_DASHES = re.compile(r"(?<!\\)-{2,}")
# What starts an effect (bold, italic, struck, underlined, raised, lowered) after no letter or digit.
WIKI_OPENER = re.compile(r"(?<![^\W_])(?<!\\)[-*_+^~](?=\S)")
# What markdown() takes back out: each escape wiki() writes, and the closing brackets.
WIKI_ESCAPE = re.compile(r"\\(\\|[-{}\[\]|*_+^~])")
# A code block's opening tag; one wiki() escaped is text.
WIKI_CODE = re.compile(r"(?<![{\\])\{(code|noformat)(?::([^}\n]*))?\}(?!\})(.*?)(\{\1\}|\Z)", re.DOTALL)
WIKI_HEADING = re.compile(r"^h([1-6])\.[ \t]+(.*)$")
WIKI_ITEM = re.compile(r"^([*#]+)[ \t]+(.*)$")
WIKI_INLINE = re.compile(r"\{\{(?P<code>.+?)\}\}|(?<!\\)\[(?P<text>(?:\\.|[^\]|\\\n])+)\|(?P<url>[^\]\s|]+)\]")
WIKI_BOLD = re.compile(r"(?<![^\W_])(?<!\\)\*(?![\s*])((?:\\.|[^*\\\n])+?)(?<![\s\\])\*(?![^\W_])")
# A line or a span wiki() never writes: a description that has one is in Markdown, as Muxxy wrote before.
MD_ONLY = re.compile(
    r"^[ \t]*(?:```|~~~)"
    r"|`+[^`\n]+`+"
    r"|(?<![\\*])\*\*[^\s*]"
    r"|(?<!\\)\[[^\]\n]+\]\([^)\s]+\)"
    r"|^[ \t]*(?:[-+]|\d+[.)])[ \t]+\S",
    re.MULTILINE,
)
# What only wiki markup has: a heading, code, a link or an escape wiki() writes.
WIKI_SIGN = re.compile(
    r"^h[1-6]\.[ \t]|\{\{.+?\}\}|(?<![{\\])\{(?:code|noformat)[:}]|(?<!\\)\[[^\]\n|]+\|[^\]\s|]+\]|\\[-{}\[\]|*_+^~]",
    re.MULTILINE,
)
# A list item that ties a `#` line beside it to its list: a numbered item, or a nested one.
WIKI_NEAR_ITEM = re.compile(r"(?:#|[*#]{2,})[ \t]")
KEPT = re.compile(r"\x00(\d+)\x00")


def _keep(kept: list[str], text: str) -> str:
    """A placeholder for text that is already converted, so no later step changes it."""
    kept.append(text)
    return f"\x00{len(kept) - 1}\x00"


def _restore(text: str, kept: list[str]) -> str:
    """The text with each placeholder `_keep` made put back."""
    return KEPT.sub(lambda m: kept[int(m[1])] if int(m[1]) < len(kept) else m[0], text)


def _wiki_inline(text: str) -> str:
    """One line of Markdown in wiki markup: code, links and bold converted, and the rest escaped so it shows as
    written."""
    kept: list[str] = []

    def convert(m: re.Match) -> str:
        if m["ticks"]:
            code = m["code"]
            # Markdown pads code that starts or ends with a backtick with one space on each side.
            if len(m["ticks"]) > 1 and len(code) > 2 and code[0] == code[-1] == " " and code.strip():
                code = code[1:-1]
            return _keep(kept, "{{" + code + "}}")
        if m["url"]:
            return _keep(kept, f"[{_wiki_inline(m['text'])}|{m['url']}]")
        return _keep(kept, m["bare"])

    text = MD_INLINE.sub(convert, text)
    # Bold's own stars are kept apart from the stars escaped in its words.
    text = MD_BOLD.sub(lambda m: "\x01" + m[1].replace("*", "\\*") + "\x01", text)
    text = WIKI_ALWAYS.sub(r"\\\g<0>", text)
    text = WIKI_DASHES.sub(lambda m: "\\-" * len(m[0]), text)
    text = WIKI_OPENER.sub(r"\\\g<0>", text)
    return _restore(text.replace("\x01", "*"), kept)


def wiki(text: str) -> str:
    """Muxxy's Markdown in Jira's wiki markup, for a description or a comment, so people see it as written:
    headings, lists, code, bold and links converted, and text that wiki markup would read as formatting escaped.
    `markdown` reads it back as the same Markdown."""
    out: list[str] = []
    fence = ""
    stack: list[tuple[int, str]] = []
    for line in text.split("\n"):
        if fence:
            closing = MD_FENCE.match(line)
            if closing and not closing["lang"] and closing["fence"].startswith(fence):
                fence = ""
                out.append("{code}")
            else:
                out.append(line)
            continue
        opening, heading, item = MD_FENCE.match(line), MD_HEADING.match(line), MD_ITEM.match(line)
        if opening:
            fence, stack = opening["fence"], []
            out.append(f"{{code:{opening['lang']}}}" if opening["lang"] else "{code}")
        elif heading:
            stack = []
            out.append(f"h{len(heading[1])}. {_wiki_inline(heading[2])}")
        elif item:
            indent = len(item["indent"].expandtabs(4))
            kind = "#" if item["mark"][0].isdigit() else "*"
            while stack and stack[-1][0] > indent:
                stack.pop()
            if stack and stack[-1][0] == indent:
                stack[-1] = (indent, kind)
            else:
                stack.append((indent, kind))
            out.append(f"{''.join(k for _, k in stack)} {_wiki_inline(item['text'])}")
        else:
            if line.strip() and not line[0].isspace():
                stack = []
            out.append(_wiki_inline(line))
    if fence:
        # A fence Markdown leaves open is closed at the end of its last line, where `markdown` knows it was open.
        out[max(i for i, line in enumerate(out) if line)] += "{code}"
    return "\n".join(out)


def _in_markdown(text: str) -> bool:
    """Whether a description is in Markdown, as Muxxy wrote before it wrote wiki markup: it has a line or a span
    `wiki` never writes. A `##` heading that starts a block is one; a `##` list item follows its parent. In a
    description with nothing only wiki markup has, a `#` line with no numbered or nested item beside it is a
    Markdown heading, such as `# Acceptance checks`, when it starts its block or a `*` item follows it: `wiki`
    writes one only for a list of one item, and a `*` item after it only for a bullet list that follows a numbered
    one with no line between."""
    # Code is left out, and a mark put in its place keeps the text around it apart.
    plain = re.sub(r"\{\{.+?\}\}", "\x00", WIKI_CODE.sub("\x00", text))
    if MD_ONLY.search(plain):
        return True
    previous = ""
    for line in plain.split("\n"):
        if re.match(r"#{2,6}[ \t]+\S", line) and not WIKI_ITEM.match(previous):
            return True
        previous = line if line.strip() else previous
    if WIKI_SIGN.search(text):
        return False
    rows = plain.split("\n")
    filled = [i for i, line in enumerate(rows) if line.strip()]
    for n, i in enumerate(filled):
        if not re.match(r"#[ \t]+\S", rows[i]):
            continue
        near = [rows[filled[k]] for k in (n - 1, n + 1) if 0 <= k < len(filled)]
        if any(WIKI_NEAR_ITEM.match(line) for line in near):
            continue
        bullet = n + 1 < len(filled) and re.match(r"\*[ \t]", rows[filled[n + 1]])
        if not (i and rows[i - 1].strip()) or bullet:
            return True
    return False


def _code_span(code: str) -> str:
    """Inline code in Markdown, fenced by more backticks than it holds."""
    if "`" not in code:
        return f"`{code}`"
    ticks = "`" * (max(len(run) for run in re.findall("`+", code)) + 1)
    return f"{ticks} {code} {ticks}"


def _md_inline(text: str, kept: list[str]) -> str:
    """One line of wiki markup in Markdown: code, links and bold converted, and wiki()'s escapes taken out."""

    def convert(m: re.Match) -> str:
        if m["code"] is not None:
            return _keep(kept, _code_span(m["code"]))
        return _keep(kept, f"[{_restore(_md_inline(m['text'], kept), kept)}]({m['url']})")

    text = WIKI_INLINE.sub(convert, text)
    text = WIKI_BOLD.sub(r"**\1**", text)
    return WIKI_ESCAPE.sub(lambda m: m[0] if m[1] == "\\" else m[1], text)


def _from_wiki(text: str) -> str:
    """A description in wiki markup as Markdown: what `wiki` writes, and Jira's own headings and code."""
    kept: list[str] = []

    def block(m: re.Match) -> str:
        lang = m[2] if m[2] and re.fullmatch(r"[\w+#.-]+", m[2]) else ""
        # The closing tag `wiki` adds to a fence Markdown left open: on the last line, with only blank lines after.
        opened = (not m[3] or m[3].startswith("\n") and not m[3].endswith("\n")) and not m.string[m.end() :].strip("\n")
        return _keep(kept, f"```{lang}{m[3]}{'```' if m[4] and not opened else ''}")

    out: list[str] = []
    # Each list level's kind and the number its last item had.
    levels: list[tuple[str, int]] = []
    for line in WIKI_CODE.sub(block, text).split("\n"):
        heading, item = WIKI_HEADING.match(line), WIKI_ITEM.match(line)
        if heading:
            levels = []
            line = f"{'#' * int(heading[1])} {_md_inline(heading[2], kept)}"
        elif item:
            depth, kind = len(item[1]), item[1][-1]
            same = len(levels) >= depth and levels[depth - 1][0] == kind
            number = levels[depth - 1][1] + 1 if same else 1
            levels = levels[: depth - 1] + [(k, 1) for k in item[1][len(levels) : depth - 1]] + [(kind, number)]
            # A nested item is indented to its parent's text.
            indent = sum(2 if k == "*" else len(str(n)) + 2 for k, n in levels[:-1])
            mark = "-" if kind == "*" else f"{number}."
            line = f"{' ' * indent}{mark} {_md_inline(item[2], kept)}"
        else:
            if line.strip() and not line[0].isspace():
                levels = []
            line = _md_inline(line, kept)
        out.append(line)
    return _restore("\n".join(out), kept)


def markdown(text: str) -> str:
    """A Jira description as the planner reads issue bodies, in Markdown: what `wiki` wrote reads back as it was
    before. A description Muxxy wrote in Markdown, before it wrote wiki markup, reads as it always did: its
    `h2.` headings as `##` lines and its `{{code}}` in backticks, the rest left alone."""
    text = text or ""
    if not _in_markdown(text):
        return _from_wiki(text)
    text = re.sub(r"^h([1-6])\.\s+", lambda m: "#" * int(m[1]) + " ", text, flags=re.MULTILINE)
    text = re.sub(r"\{\{(.+?)\}\}", r"`\1`", text)
    return re.sub(r"\{(?:code|noformat)(?::[^}]*)?\}", "```", text)


def depends_on(issue: dict[str, Any], body: str) -> list[str]:
    """The issues that block this one: its "is blocked by" links, and the keys its `Depends on:` lines name."""
    keys = [
        link["inwardIssue"]["key"]
        for link in issue["fields"].get("issuelinks") or []
        if "inwardIssue" in link and (link.get("type") or {}).get("inward", "").lower() == "is blocked by"
    ]
    for line in DEPENDS_LINE.findall(body):
        keys += DEPENDS_KEY.findall(line)
    return [ref_for(key) for key in dict.fromkeys(keys) if key != issue["key"]]


# What a workflow calls the status of work that will not be done, the likeliest first.
WONT_DO = ("won't do", "wont do", "won't fix", "wont fix", "canceled", "cancelled", "rejected", "declined", "abandoned")


class JiraTracker:
    scheme = SCHEME
    # Nothing in Jira shows a task's progress, or closes its issue, unless the planner says.
    writes_progress = True

    def __init__(
        self,
        email: str | None = None,
        token: str | None = None,
        site: Callable[[], Site] = configured_site,
        transport: httpx.AsyncBaseTransport | None = None,
        source: Source | None = None,
        label: Callable[[], str] = configured_label,
        marked: Marked | None = None,
        connections: Connections | None = None,
    ) -> None:
        self.email = email if email is not None else environment.MH_JIRA_EMAIL()
        self.token = token if token is not None else environment.MH_JIRA_TOKEN()
        self.site = site
        self.transport = transport
        # The goal this adapter reads for: its project and repos. None: no goal, so only calls that name an
        # issue by its ref can be answered.
        self.source = source
        # One search of the project for each label, shared by the calls that ask for each of the goal's repos.
        self._open: dict[str | None, asyncio.Future[list[Issue]]] = {}
        self._assigned: list[Issue] | None = None
        self.label = label
        self.marked = marked or Marked()
        self.connections = connections or Connections()

    def bound(self, source: Source) -> "JiraTracker":
        return JiraTracker(
            self.email, self.token, self.site, self.transport, source, self.label, self.marked, self.connections
        )

    async def mark(self, ref: str) -> None:
        """Adds the meta-harness's label to the issue. Jira makes a label when an issue first carries it, and
        adding one the issue has changes nothing."""
        label = self.label()
        if (ref, label) in self.marked.refs:
            return
        await self._call("PUT", f"/issue/{parse_ref(ref)}", json={"update": {"labels": [{"add": label}]}})
        self.marked.refs.add((ref, label))

    @property
    def connected(self) -> bool:
        """Whether the Jira account's sign-in is set."""
        return bool(self.email and self.token)

    def _site(self) -> Site:
        site = self.site()
        if not site.site.startswith("https://"):
            raise TrackerSettingError(
                "Jira's site is not set: set it under Configuration, Issue trackers, Jira, as "
                "https://<name>.atlassian.net",
                fix_at="config:trackers",
            )
        if not site_allowed(site.site):
            raise TrackerSettingError(
                "Muxxy sends the Jira sign-in only to https://<name>.atlassian.net or a host in MH_JIRA_ALLOWED_HOSTS. "
                "Set the site under Configuration, Issue trackers, Jira, or have a sysadmin add its host to "
                "MH_JIRA_ALLOWED_HOSTS",
                fix_at="config:trackers",
            )
        return site

    async def _check_name(self, project: str, setting: str, value: str) -> None:
        """Warns, the first time a configured name is used, when the site's `choices` for it lack the name."""
        value = value.strip()
        mark = (project, setting, value.lower())
        if not value or mark in self.connections.checked:
            return
        try:
            names = [c["value"] for c in await self.choices(setting, {"project": project})]
        except TrackerError:
            return
        self.connections.checked.add(mark)
        if names and value.lower() not in {n.lower() for n in names}:
            log.warning(
                "Jira project %s: %s %r is not one the site has (it has: %s). An issue will not %s.",
                project,
                setting,
                value,
                ", ".join(names),
                "be created" if setting == "issue_type" else "move to it",
                extra={"problem": "setup", "fix_at": "config:trackers"},
            )

    def _project(self) -> str:
        """The project of the goal this adapter reads for."""
        project = str((self.source.settings if self.source else {}).get("project") or "")
        if not PROJECT.match(project):
            raise TrackerSettingError(
                "no Jira project is named: a goal that uses Jira names its project, by its key (the capitals "
                "before an issue's number, such as PROJ). Choose it when creating the goal."
            )
        return project

    def repo_of(self, ref: str) -> str:
        """A repo of the goal's to hold the issue under until it is read, which settles the one its work is
        done in.

        Raises:
            ValueError: The ref is not a Jira issue's, or is in another project than the goal's.
        """
        key = parse_ref(ref)
        if self.source is None or not self.source.repos:
            raise ValueError(f"{ref} names no repo: a Jira issue's repo is its goal's")
        try:
            project = self._project()
        except TrackerError as err:
            raise ValueError(str(err)) from err
        if key.rsplit("-", 1)[0] != project:
            raise ValueError(f"{key} is not in {project}, the goal's Jira project")
        return goal_repos.item_repo(self.source.repos)

    async def _call(self, method: str, path: str, **kwargs: Any) -> Any:
        site = self._site()
        if not self.email or not self.token:
            raise TrackerSettingError(
                "Jira is not signed in: add the secrets MH_JIRA_EMAIL (the Jira account) and MH_JIRA_TOKEN (an "
                "API token of that account) to the deployment, then deploy",
                fix_at="environment:MH_JIRA_TOKEN",
            )
        try:
            data = await self.connections.client(self.transport).call(
                method, f"{site.site}/rest/api/2{path}", auth=(self.email, self.token), **kwargs
            )
        except remote.Unreachable as err:
            cause = err.__cause__
            log.warning(
                "Jira did not answer %s %s (%s: %s)",
                method,
                path,
                type(cause).__name__,
                cause or "no reply",
                extra={"problem": "outside"},
            )
            raise TrackerError(
                "Jira did not answer after several tries, so the request may or may not have gone through. "
                "Check in Jira before you try again; Admin, Logs shows each attempt.",
            ) from err
        except remote.Refused as err:
            hint = {
                401: " Check MH_JIRA_EMAIL and MH_JIRA_TOKEN: the token may have expired or been revoked.",
                403: " The Jira account needs that permission in the project.",
                404: " The issue or project may not exist, or the Jira account may not see it.",
            }.get(err.status, "")
            raise TrackerError(
                f"Jira refused the request ({err.status}): {_why(err.body)}.{hint}",
                retryable=err.status >= 500 or err.status == 429,
                status=err.status,
            ) from err
        return {} if data is None else data

    def _issue(self, data: dict[str, Any]) -> Issue:
        fields = data["fields"]
        body = markdown(fields.get("description") or "")
        labels = list(fields.get("labels") or [])
        status = str((fields.get("status") or {}).get("name") or "")
        done = ((fields.get("status") or {}).get("statusCategory") or {}).get("key") == "done"
        wanted = self.site().pickup_status_of(data["key"].rsplit("-", 1)[0])
        return Issue(
            ref=ref_for(data["key"]),
            # Empty with no goal to say, or when the issue names none of the goal's repos (repo_for).
            repo=repo_for(self.source.repos, body, labels, finds_repo(self.source.settings)) if self.source else "",
            number=int(data["key"].rsplit("-", 1)[1]),
            title=fields.get("summary") or "",
            body=body,
            labels=labels,
            state="closed" if done else "open",
            depends_on=depends_on(data, body),
            checks=acceptance_checks(body),
            updated_at=fields.get("updated") or "",
            paths=issue_paths(body),
            author=(fields.get("reporter") or {}).get("displayName") or "",
            parent=ref_for(key) if (key := (fields.get("parent") or {}).get("key")) else None,
            status=status,
            awaits_status=wanted if not done and wanted.lower() != status.strip().lower() else "",
            # A done status with a name for work that will not be done (WONT_DO) was closed undone.
            closed_as=(CLOSED_WONT_DO if status.strip().lower() in WONT_DO else CLOSED_DONE) if done else "",
        )

    async def list_labeled(self, label: str, repos: Sequence[str]) -> list[Issue]:
        """The open issues of the goal's project with the label, in one search. `repos` does not narrow it: a
        Jira issue names its repo in its text, and the label watch places it from there."""
        return await self._search(f" AND labels = {_quoted(label)}")

    async def list_open(self, repo: str, label: str | None) -> list[Issue]:
        """The open issues of the goal's project that are for the repo. One that names none of the goal's
        repos comes with the first repo's, its `repo` empty, so it is seen once and held."""
        # Kept as the search itself, so the calls for each of a goal's repos, made at once, share one.
        search = self._open.get(label)
        if search is None:
            also = "" if label is None else f" AND labels = {_quoted(label)}"
            search = self._open[label] = passes.awaited("Jira open issues", self._search(also))
        try:
            return self._for_repo(await search, repo)
        except BaseException:
            # A search that failed is not kept: the next call makes another.
            if self._open.get(label) is search:
                del self._open[label]
            raise

    async def open_labels(self) -> list[tuple[str, list[str]]]:
        """Each open issue of the goal's project, by ref, with its labels: what a list of the project's labels
        is counted from."""
        return [(issue.ref, list(issue.labels)) for issue in (await self.open_listing()).issues]

    async def open_listing(self) -> Listing:
        """The open issues of the goal's project without their descriptions, to pick from and to count labels.
        Reading every issue in full took 22 seconds for 1,500 issues, on every lookup. So only what a list
        shows is asked for, and it is kept for LABELS_SECONDS, for every copy of this adapter and by account,
        since two accounts may see different issues. Once it is older it is still answered at once, and read
        again in the background. A failed read is not kept: what was kept before it answers, with why."""
        shared, key = self.connections, (self._site().site, self.email, self._project())
        at, kept = shared.listed.get(key, (0.0, None))
        if kept is None:
            locks = shared.reading.setdefault(asyncio.get_running_loop(), {})
            async with locks.setdefault(("labels", *key), asyncio.Lock()):
                # Another request may have read them while this one waited.
                if key not in shared.listed:
                    self._keep(key, await self._read_listing(key[2]))
            at, kept = shared.listed[key]
        elif time.monotonic() - at >= LABELS_SECONDS:
            under_way = shared.refreshing.setdefault(asyncio.get_running_loop(), {})
            if key not in under_way:

                async def refresh() -> None:
                    try:
                        self._keep(key, await self._read_listing(key[2]))
                    except TrackerError as err:
                        # What is kept still answers, and the next lookup tries again.
                        shared.failed[key] = str(err)
                        log.warning(
                            "Jira: the open issues of %s could not be read again: %s",
                            key[2],
                            err,
                            extra={"problem": "outside"},
                        )
                    finally:
                        under_way.pop(key, None)

                under_way[key] = passes.once("Jira listing refresh", refresh())
        return Listing(kept, max(0.0, time.monotonic() - at), shared.failed.get(key, ""))

    def _keep(self, key: tuple[str, str, str], found: tuple[Listed, ...]) -> None:
        """Keeps a project's open issues, and lets the oldest go once LISTINGS_MOST are kept."""
        shared = self.connections
        shared.failed.pop(key, None)
        shared.listed.pop(key, None)
        while len(shared.listed) >= LISTINGS_MOST:
            shared.listed.pop(min(shared.listed, key=lambda k: shared.listed[k][0]))
        shared.listed[key] = (time.monotonic(), found)

    async def _read_listing(self, project: str) -> tuple[Listed, ...]:
        return await self._list(f'project = "{project}" AND statusCategory != Done ORDER BY created ASC')

    async def search_text(self, text: str, most: int) -> tuple[Listed, ...]:
        """The newest open issues of the goal's project whose description has every word of the text, the last
        of which may be unfinished, without their descriptions. Jira searches: nothing is read in full. Only
        letters, digits and underscores are taken from the text, so it cannot change the query."""
        words = re.findall(r"\w+", text)[:SEARCH_WORDS]
        if not words:
            return ()
        each = [*(_quoted(word) for word in words[:-1]), _quoted(words[-1] + "*")]
        having = " ".join(f"AND description ~ {word}" for word in each)
        jql = f'project = "{self._project()}" AND statusCategory != Done {having} ORDER BY updated DESC'
        return await self._list(jql, most)

    async def _list(self, jql: str, most: int | None = None) -> tuple[Listed, ...]:
        """The issues a query finds, as a list shows them: all of them, or the first `most`."""
        found: list[Listed] = []
        token: str | None = None
        while True:
            size = PAGE if most is None else min(PAGE, most - len(found))
            ask = {"jql": jql, "fields": LISTED, "maxResults": size, **({"nextPageToken": token} if token else {})}
            page = await self._call("POST", "/search/jql", json=ask)
            for item in page.get("issues") or []:
                fields = item.get("fields") or {}
                found.append(
                    Listed(
                        ref=ref_for(item["key"]),
                        number=int(item["key"].rsplit("-", 1)[1]),
                        title=fields.get("summary") or "",
                        labels=tuple(fields.get("labels") or ()),
                        status=str((fields.get("status") or {}).get("name") or ""),
                        updated_at=fields.get("updated") or "",
                    )
                )
            token = page.get("nextPageToken")
            if not token or page.get("isLast") or (most is not None and len(found) >= most):
                return tuple(found)

    async def list_assigned(self, repo: str) -> list[Issue]:
        """The open issues of the goal's project assigned to the Jira account the meta-harness signs in as,
        for a goal that asked to take them (its setting `assigned`); none for any other goal."""
        if not takes_assigned(self.source.settings if self.source else {}):
            return []
        if self._assigned is None:
            self._assigned = await self._search(" AND assignee = currentUser()")
        return self._for_repo(self._assigned, repo)

    def _for_repo(self, issues: list[Issue], repo: str) -> list[Issue]:
        first = bool(
            self.source and self.source.repos and goal_repos.item_repo(self.source.repos).lower() == repo.lower()
        )
        return [i for i in issues if i.repo.lower() == repo.lower() or (first and not i.repo)]

    async def _search(self, also: str) -> list[Issue]:
        """The goal's project's issues not in a Done status that also match a JQL clause (" AND ...")."""
        jql = f'project = "{self._project()}" AND statusCategory != Done{also}'
        issues: list[Issue] = []
        token: str | None = None
        while True:
            ask = {"jql": f"{jql} ORDER BY created ASC", "fields": FIELDS, "maxResults": PAGE}
            page = await self._call("POST", "/search/jql", json={**ask, **({"nextPageToken": token} if token else {})})
            # Off the event loop: turning a page of descriptions into Markdown there kept the planner from
            # answering anything else.
            issues += await asyncio.to_thread(lambda items: [self._issue(i) for i in items], page.get("issues") or [])
            token = page.get("nextPageToken")
            if not token or page.get("isLast"):
                return issues

    async def read(self, ref: str) -> Issue:
        key = parse_ref(ref)
        return self._issue(await self._call("GET", f"/issue/{key}", params={"fields": ",".join(FIELDS)}))

    async def ensure_label(self, repo: str, label: str) -> None:
        """Jira makes a label when an issue first carries it, so there is nothing to create; a label Jira could
        not hold is refused here, before any issue is made."""
        if not label or re.search(r"\s", label):
            raise TrackerSettingError(
                f"a Jira label has no spaces, and the goal's label is {label!r}: change the goal's label to one "
                "without spaces"
            )

    async def create_issue(
        self, repo: str, title: str, body: str, labels: list[str], parent: str | None = None
    ) -> Issue:
        """Creates the issue in the goal's project, of the type the bound source names (`issue_type`), else the
        project's. For a goal with several repos its description says which one it is for, the way the planner
        reads it back. With parent, a Jira issue's ref, the issue is created
        under that issue (its `fields.parent`). When Jira refuses the parent (400, naming it), the issue is
        created again without one and a warning is logged: the returned Issue's `parent` is then None, so the
        caller can tell a person to set it."""
        outbound.require(title, "an issue's title", outbound.JIRA, title=True)
        outbound.require(body, "an issue's body", outbound.JIRA)
        several = self.source is not None and len(self.source.repos) > 1
        # The bound source may name the type itself, as System health's issues do (its `issue_type` setting).
        named = str((self.source.settings if self.source else {}).get("issue_type") or "").strip()
        kind = named or self._site().issue_type_of(self._project())
        await self._check_name(self._project(), "issue_type", kind)
        fields = {
            "project": {"key": self._project()},
            "summary": title,
            "description": f"{wiki(body).rstrip()}\n\nRepo: {repo}\n" if several else wiki(body),
            "issuetype": {"name": kind},
            "labels": list(dict.fromkeys([*labels, self.label()])),
        }
        under = REF.match(parent or "")
        if under:
            try:
                made = await self._call("POST", "/issue", json={"fields": {**fields, "parent": {"key": under["key"]}}})
                fields["parent"] = {"key": under["key"]}
            except TrackerError as err:
                # Only a refusal of the parent itself is worth a second try; anything else would fail again.
                if err.status != 400 or "parent" not in str(err).lower():
                    raise
                # The parent is the goal's own, which its owner changes on the goal: no sysadmin page fixes it, so it
                # is the goal's work. Said as text, so no error's kind marks the line.
                log.warning(
                    "%s. It is created without one. Choose another parent for the goal",
                    f"Jira refused {parent} as the parent of a new issue: {err}",
                    extra={"problem": "work"},
                )
                made = await self._call("POST", "/issue", json={"fields": fields})
        else:
            made = await self._call("POST", "/issue", json={"fields": fields})
        return await self._made(made["key"], fields)

    async def create_epic(self, repo: str, title: str, body: str, labels: list[str]) -> Issue:
        """Creates an epic in the goal's project, for the plan's issues to be created under. It carries the
        labels and the meta-harness's own."""
        outbound.require(title, "an epic's title", outbound.JIRA, title=True)
        outbound.require(body, "an epic's body", outbound.JIRA)
        kind = self._site().epic_type_of(self._project())
        fields = {
            "project": {"key": self._project()},
            "summary": title,
            "description": wiki(body),
            "issuetype": {"name": kind},
            "labels": list(dict.fromkeys([*labels, self.label()])),
        }
        try:
            made = await self._call("POST", "/issue", json={"fields": fields})
        except TrackerError as err:
            if err.status != 400:
                raise
            raise TrackerSettingError(
                f"Jira would not create the plan's epic as a {kind} in {self._project()}: {err}. Name the "
                "project's epic issue type as epic_type in the trackers configuration, or set the goal's parent "
                "to an existing issue, then approve again",
                fix_at="config:trackers",
            ) from err
        return await self._made(made["key"], fields)

    async def _made(self, key: str, fields: dict[str, Any]) -> Issue:
        """The issue Jira just created, read back. When the read fails, it is built from the fields that were
        sent: Jira made it, so a failed read must not undo the work, such as the approval that asked for it."""
        self._open.clear()
        self.marked.refs.add((ref_for(key), self.label()))
        try:
            return await self.read(ref_for(key))
        except TrackerError as err:
            log.warning(
                "Jira issue %s was created but not read back, so it is built from the request: %s",
                key,
                err,
                extra={"problem": "outside"},
            )
            return self._issue({"key": key, "fields": fields})

    async def comment(self, ref: str, body: str) -> str:
        outbound.require(body, "a comment on an issue", outbound.JIRA)
        key = parse_ref(ref)
        await self.mark(ref)
        made = await self._call("POST", f"/issue/{key}/comment", json={"body": wiki(body)})
        return f"{self._site().site}/browse/{key}?focusedCommentId={made['id']}" if made.get("id") else ""

    async def add_section(self, ref: str, heading: str, text: str) -> None:
        """Adds an `h2.` section to the end of the issue's description, keeping what the description says. The
        description is read as Jira holds it, in wiki markup, so the earlier text is written back unchanged. The
        text goes in wiki markup, or in Markdown when Muxxy wrote the description in Markdown before, so the
        description stays in one markup. A description whose headings, read back as Markdown, have the heading
        already is refused before anything is written."""
        outbound.require(heading, "a section's heading", outbound.JIRA, title=True)
        outbound.require(text, "a section of an issue's description", outbound.JIRA)
        key = parse_ref(ref)
        now = await self._call("GET", f"/issue/{key}", params={"fields": "description"})
        earlier = (now.get("fields") or {}).get("description") or ""
        # Its headings as the planner reads them (`h2.` as `##`); a heading it has already is refused.
        check_section(ref, markdown(earlier), heading)
        description = with_section(earlier, heading, text if _in_markdown(earlier) else wiki(text), mark="h2.")
        await self.mark(ref)
        await self._call("PUT", f"/issue/{key}", json={"fields": {"description": description}})
        # What was read before holds the old description.
        self._open.clear()

    async def set_status(self, ref: str, status: str) -> bool:
        """Moves the issue through its workflow: to the status the site's settings name for ours; else to one
        with the usual name for it (In Progress, Done, any name with "review"); else to one of the matching
        Jira category. An issue already there stays.

        Raises:
            TrackerError: The issue's workflow has no move to such a status from where it is.
        """
        if status not in STATUSES:
            raise ValueError(f"{status!r} is not one of {', '.join(STATUSES)}")
        key = parse_ref(ref)
        site = self._site()
        now = (await self._call("GET", f"/issue/{key}", params={"fields": "status"}))["fields"]["status"]
        project = key.rsplit("-", 1)[0]
        await self._check_name(project, "statuses", site.statuses_of(project).get(status, ""))
        named = site.statuses_of(project).get(status, "").strip().lower()
        category = (now.get("statusCategory") or {}).get("key")
        here = now.get("name", "").lower()
        if named and here == named:
            return False
        moves = (await self._call("GET", f"/issue/{key}/transitions")).get("transitions") or []

        def to(move: dict) -> tuple[str, str]:
            target = move.get("to") or {}
            return target.get("name", "").lower(), (target.get("statusCategory") or {}).get("key", "")

        if named:
            chosen = [m for m in moves if to(m)[0] == named]
        else:
            # The status's usual name first, then Jira's category. A workflow's categories do not always say
            # what its statuses mean: one may class "Ready for Development" as in progress, and "In Code Review"
            # as not started.
            def is_it(name: str) -> bool:
                return "review" in name if status == IN_REVIEW else name in USUAL[status]

            if is_it(here):
                return False
            order = {name: i for i, name in enumerate(USUAL.get(status, ()))}
            chosen = sorted((m for m in moves if is_it(to(m)[0])), key=lambda m: order.get(to(m)[0], 0))
            if not chosen:
                # No status of the usual names: one of the right category will do, and an issue already in it stays.
                if category == CATEGORY[status] and (status == IN_REVIEW or "review" not in here):
                    return False
                if status != IN_REVIEW:
                    chosen = [m for m in moves if to(m)[1] == CATEGORY[status] and "review" not in to(m)[0]]
                    chosen = chosen or [m for m in moves if to(m)[1] == CATEGORY[status]]
        if not chosen:
            can = ", ".join(sorted(m.get("to", {}).get("name", "?") for m in moves)) or "nowhere"
            raise TrackerSettingError(
                f"{key} is {now.get('name')!r} and its workflow has no move to "
                f"{named or status.replace('_', ' ')!r} from there (it can go to: {can}). Name the site's "
                f"status for {status} under Configuration, Issue trackers, Jira, in the issue's project, or move the "
                "issue in Jira.",
                fix_at="config:trackers",
            )
        await self.mark(ref)
        await self._call("POST", f"/issue/{key}/transitions", json={"transition": {"id": chosen[0]["id"]}})
        # What was read as open may now be done.
        self._open.clear()
        return True

    async def ready_status(self) -> str:
        """The goal's project's pick-up status; "" when it asks for none."""
        return self._site().pickup_status_of(self._project())

    async def make_ready(self, ref: str) -> Ready:
        """Moves an issue to its project's pick-up status, so a goal can take it in. Returns what it did, with
        the setting it read: UNSET when the project names no pick-up status, THERE when the issue is in it
        already.

        Raises:
            TrackerError: The issue's workflow has no move to that status from where it is.
        """
        key = parse_ref(ref)
        project = key.rsplit("-", 1)[0]
        setting = f"trackers.{SCHEME}.projects.{project}.{PICKUP}"
        wanted = self._site().pickup_status_of(project)
        if not wanted:
            said = (
                f"The Jira project {project} has no pick-up status, so issues Muxxy files there on its own stay where "
                f"Jira first puts them. Choose one under Configuration, Issue trackers, Jira, in the project {project}"
            )
            return Ready(UNSET, setting, said)
        await self._check_name(project, PICKUP, wanted)
        now = (await self._call("GET", f"/issue/{key}", params={"fields": "status"}))["fields"]["status"]
        if str(now.get("name") or "").strip().lower() == wanted.lower():
            return Ready(THERE, setting)
        moves = (await self._call("GET", f"/issue/{key}/transitions")).get("transitions") or []
        chosen = [m for m in moves if str((m.get("to") or {}).get("name") or "").strip().lower() == wanted.lower()]
        if not chosen:
            can = ", ".join(sorted((m.get("to") or {}).get("name", "?") for m in moves)) or "nowhere"
            raise TrackerSettingError(
                f"{key} is {now.get('name')!r} and its workflow has no move to {wanted!r}, the project's pick-up "
                f"status, from there (it can go to: {can}). Move the issue in Jira, or choose another pick-up "
                "status under Configuration, Issue trackers, Jira, in the issue's project.",
                fix_at="config:trackers",
            )
        await self.mark(ref)
        await self._call("POST", f"/issue/{key}/transitions", json={"transition": {"id": chosen[0]["id"]}})
        # What was read before holds the old status.
        self._open.clear()
        self._assigned = None
        return Ready(MOVED, setting)

    async def close_unplanned(self, ref: str) -> bool:
        """Moves the issue to its project's status for work that will not be done: the one the project names
        (`unplanned_status`, "When closing without doing it"), else the workflow's usual name for one (WONT_DO).
        An issue already in a done status stays.

        Raises:
            TrackerError: The issue's workflow has no move to such a status from where it is.
        """
        key = parse_ref(ref)
        project = key.rsplit("-", 1)[0]
        named = self._site().unplanned_status_of(project)
        await self._check_name(project, UNPLANNED, named)
        now = (await self._call("GET", f"/issue/{key}", params={"fields": "status"}))["fields"]["status"]
        if (now.get("statusCategory") or {}).get("key") == "done":
            return False
        moves = (await self._call("GET", f"/issue/{key}/transitions")).get("transitions") or []
        order = {name: i for i, name in enumerate((named.lower(),) if named else WONT_DO)}
        chosen = sorted(
            (m for m in moves if str((m.get("to") or {}).get("name") or "").strip().lower() in order),
            key=lambda m: order[str(m["to"]["name"]).strip().lower()],
        )
        if not chosen:
            can = ", ".join(sorted(m.get("to", {}).get("name", "?") for m in moves)) or "nowhere"
            wanted = (
                f"{named!r}, the project's status for closing without doing it,"
                if named
                else "a status for work that will not be done"
            )
            raise TrackerSettingError(
                f"{key} is {now.get('name')!r} and its workflow has no move to {wanted} from there (it can go to: "
                f"{can}). Choose the project's status under Configuration, Issue trackers, Jira, When closing "
                "without doing it, or close the issue in Jira.",
                fix_at="config:trackers",
            )
        await self.mark(ref)
        await self._call("POST", f"/issue/{key}/transitions", json={"transition": {"id": chosen[0]["id"]}})
        self._open.clear()
        return True

    async def link_pull_request(self, ref: str, pr_url: str, title: str) -> None:
        """Adds the pull request to the issue's links. Its address is the link's id, so adding it again
        changes the one link."""
        key = parse_ref(ref)
        link = {"globalId": pr_url, "object": {"url": pr_url, "title": title or pr_url}}
        await self.mark(ref)
        await self._call("POST", f"/issue/{key}/remotelink", json=link)

    async def link_branch(self, ref: str, url: str, branch: str) -> None:
        """Adds the task's branch to the issue's links, named for the branch. Its address is the link's id, so
        adding it again changes the one link."""
        key = parse_ref(ref)
        await self.mark(ref)
        await self._call(
            "POST", f"/issue/{key}/remotelink", json={"globalId": url, "object": {"url": url, "title": branch}}
        )

    async def assignee(self, ref: str) -> str:
        """The account id of the issue's assignee; "" when it has none."""
        key = parse_ref(ref)
        fields = (await self._call("GET", f"/issue/{key}", params={"fields": "assignee"})).get("fields") or {}
        return str((fields.get("assignee") or {}).get("accountId") or "")

    async def assign(self, ref: str, person: str) -> bool:
        """Makes the person the assignee of an issue that has none. person is an account id, or a display name
        that names one person. It is matched among the people Jira says the issue can be assigned to, so one it cannot assign
        is refused before anything is written."""
        key = parse_ref(ref)
        wanted = person.strip()
        match = [p for p in await self._assignable(key, accountId=wanted) if p["accountId"] == wanted] if wanted else []
        if wanted and not match:
            named = await self._assignable(key, query=wanted)
            match = [p for p in named if str(p.get("displayName") or "").strip().lower() == wanted.lower()]
        if len(match) != 1:
            raise unknown_person(ref, person, f"the people {key} can be assigned to in Jira")
        account = match[0]["accountId"]
        if await self.assignee(ref):
            return False
        await self.mark(ref)
        await self._call("PUT", f"/issue/{key}/assignee", json={"accountId": account})
        return True

    async def _assignable(self, key: str, **ask: str) -> list[dict[str, Any]]:
        """The active people the issue can be assigned to that match the ask (accountId, or query: a part of a
        name or an email). Empty when Jira refuses the ask as malformed (400), as it does an unknown id."""
        try:
            found = await self._call(
                "GET", "/user/assignable/search", params={"issueKey": key, **ask, "maxResults": PAGE}
            )
        except TrackerError as err:
            if err.status == 400:
                return []
            raise
        return [p for p in found or [] if p.get("accountId") and p.get("active", True)]

    async def people(self, repo: str) -> list[dict[str, str]]:
        """The people the bound goal's project's issues can be assigned to, by account id. One project holds
        the issues of all the goal's repos, so repo does not narrow them. Empty with no project bound."""
        project = str((self.source.settings if self.source else {}).get("project") or "").strip().upper()
        return await self._people(project) if PROJECT.match(project) else []

    async def _people(self, project: str) -> list[dict[str, str]]:
        """Every active person the project's issues can be assigned to, by account id, named as Jira shows them.
        A project can have hundreds, so they are kept for PEOPLE_SECONDS, for every copy of this adapter. A
        failed read is not kept."""
        shared, key = self.connections, (self._site().site, self.email, project)

        def kept() -> list[dict[str, str]] | None:
            at, people = shared.people.get(key, (0.0, None))
            fresh = people is not None and time.monotonic() - at < PEOPLE_SECONDS
            return [dict(person) for person in people] if people is not None and fresh else None

        if (found := kept()) is not None:
            return found
        locks = shared.reading.setdefault(asyncio.get_running_loop(), {})
        async with locks.setdefault(key, asyncio.Lock()):
            # Another request may have read them while this one waited.
            if (found := kept()) is not None:
                return found
            shared.people[key] = (time.monotonic(), await self._read_people(project))
        return [dict(person) for person in shared.people[key][1]]

    async def account_for(self, email: str, scope: dict[str, str] | None = None) -> str:
        """The account id of the one active person with this email whom the scope's project's issues can be
        assigned to; "" when none or several match. Jira matches the address even where it hides it, so this
        finds an account whose label in `choices("assignee")` shows no email."""
        project = str((scope or {}).get("project") or "").strip().upper()
        if not PROJECT.match(project) or not email:
            return ""
        ask = {"project": project, "query": email, "maxResults": 5}
        found = [
            p
            for p in await self._call("GET", "/user/assignable/search", params=ask) or []
            if p.get("accountId") and p.get("active", True)
        ]
        shown = [p for p in found if str(p.get("emailAddress") or "").lower() == email.lower()]
        if len(shown) == 1:
            return str(shown[0]["accountId"])
        return str(found[0]["accountId"]) if len(found) == 1 else ""

    async def _read_people(self, project: str) -> list[dict[str, str]]:
        """The project's people as Jira has them now: the first page, and then, when that is full, the next
        ones a few at a time."""

        async def page(number: int) -> list[dict[str, Any]]:
            ask = {"project": project, "startAt": number * PAGE, "maxResults": PAGE}
            return await self._call("GET", "/user/assignable/search", params=ask) or []

        pages = [await page(0)]
        while len(pages[-1]) == PAGE:
            # Pages past the end come back empty, so the last of a batch is full only when there may be more.
            pages += await asyncio.gather(*(page(len(pages) + n) for n in range(PAGES_AT_ONCE)))
        people: dict[str, str] = {}
        for p in (person for each in pages for person in each):
            if p.get("accountId") and p.get("active", True):
                name = str(p.get("displayName") or p["accountId"])
                people[p["accountId"]] = f"{name} ({p['emailAddress']})" if p.get("emailAddress") else name
        ordered = sorted(people.items(), key=lambda item: item[1].lower())
        return [{"value": account, "label": label} for account, label in ordered]

    async def _parents(self, project: str) -> list[dict[str, str]]:
        """The project's open issues of a type that can hold others (an epic, or a type above it), by ref, newest
        first. A type's `hierarchyLevel` says it: above 0 holds children. A site that gives no levels has its
        Epic type taken as the one."""
        types = (await self._call("GET", f"/project/{project}")).get("issueTypes") or []
        named = [t for t in types if not t.get("subtask") and str(t.get("name") or "").strip()]
        if any("hierarchyLevel" in t for t in named):
            holders = [t["name"] for t in named if int(t.get("hierarchyLevel") or 0) > 0]
        else:
            holders = [t["name"] for t in named if str(t["name"]).strip().lower() == "epic"]
        if not holders:
            return []
        kinds = ", ".join(_quoted(name) for name in sorted(set(holders)))
        jql = f'project = "{project}" AND issuetype in ({kinds}) AND statusCategory != Done ORDER BY created DESC'
        found: list[dict[str, str]] = []
        token: str | None = None
        while True:
            ask = {"jql": jql, "fields": ["summary"], "maxResults": PAGE, **({"nextPageToken": token} if token else {})}
            page = await self._call("POST", "/search/jql", json=ask)
            for item in page.get("issues") or []:
                summary = str((item.get("fields") or {}).get("summary") or "").strip()
                found.append(
                    {"value": ref_for(item["key"]), "label": f"{item['key']}: {summary}" if summary else item["key"]}
                )
            token = page.get("nextPageToken")
            if not token or page.get("isLast"):
                return found

    async def choices(self, setting: str, scope: dict[str, str] | None = None) -> list[dict[str, str]]:
        """What the console offers for a setting, so a name is picked and not typed.

        - `projects`: every project of the site the Jira account sees, by name, for the list of those the
          meta-harness works in.
        - `project`: the listed projects, for a goal to name one; every project while none is listed.
        - `issue_type`, `statuses`, `pickup_status` and `unplanned_status`, with scope's `project`: that project's own issue types (but the sub-task
          ones, which need a parent) and the status names of its workflows. A workflow belongs to a project, so
          another project's statuses move none of its issues, and they are not offered. Empty with no project.
        - `assignee`, with scope's `project`: the people that project's issues can be assigned to, by account
          id. Empty with no project.
        - `parent`, with scope's `project`: that project's open epics, or issues of another type that can hold
          children, by ref (`jira:PROJ-12`). Empty with no project.
        """
        project = str((scope or {}).get("project") or "").strip().upper()
        if setting == ASSIGNEE:
            return await self._people(project) if PROJECT.match(project) else []
        if setting == PARENT:
            return await self._parents(project) if PROJECT.match(project) else []
        if setting in ("statuses", PICKUP, UNPLANNED, "issue_type"):
            if not PROJECT.match(project):
                return []
            # Each of the project's issue types, with the statuses of that type's workflow.
            types = [t for t in await self._call("GET", f"/project/{project}/statuses") or [] if not t.get("subtask")]
            found = types if setting == "issue_type" else [status for t in types for status in t.get("statuses") or []]
            # Once each, whatever its capitals: two issue types' workflows share most of their statuses.
            names: dict[str, str] = {}
            for name in sorted({str(entry.get("name") or "").strip() for entry in found} - {""}):
                names.setdefault(name.lower(), name)
            return [{"value": name, "label": name} for _, name in sorted(names.items())]
        if setting not in ("project", "projects"):
            return []
        listed = set(self.site().projects) if setting == "project" else set()
        found: list[dict[str, str]] = []
        start = 0
        while True:
            try:
                page = await self._call("GET", "/project/search", params={"startAt": start, "maxResults": PAGE})
            except TrackerError:
                if not listed:
                    raise
                # Jira gives the projects' names. Their keys are the configuration's, so a goal can still be made.
                return [{"value": key, "label": key} for key in sorted(listed)]
            values = page.get("values") or []
            found += [{"value": p["key"], "label": f"{p.get('name') or p['key']} ({p['key']})"} for p in values]
            start += len(values)
            if page.get("isLast", True) or not values:
                found = [choice for choice in found if not listed or choice["value"] in listed]
                return sorted(found, key=lambda choice: choice["label"].lower())

    def issue_url_prefix(self) -> str | None:
        """The start of every issue's address, which its key follows; None until the site is set."""
        site = self.site().site
        return f"{site}/browse/" if site.startswith("https://") else None

    def url(self, ref: str) -> str | None:
        match = REF.match(ref)
        prefix = self.issue_url_prefix()
        return f"{prefix}{match['key']}" if match and prefix else None


def _quoted(text: str) -> str:
    """A string as JQL takes one."""
    return '"' + text.replace("\\", "\\\\").replace('"', '\\"') + '"'


def _why(text: str) -> str:
    """What Jira said was wrong, from its error body."""
    try:
        body = json.loads(text)
    except ValueError:
        body = None
    if not isinstance(body, dict):
        return capped(text or "no reason given")
    said = list(body.get("errorMessages") or []) + [f"{k}: {v}" for k, v in (body.get("errors") or {}).items()]
    return capped("; ".join(said) or body.get("message") or "no reason given")


def _check_names(where: str, spec: dict[str, Any]) -> list[str]:
    """Why an issue type and status names cannot be used, for the site or one of its projects."""
    reasons = []
    if "issue_type" in spec and (not isinstance(spec["issue_type"], str) or not spec["issue_type"].strip()):
        reasons.append(f"{where}issue_type is the name of one of the project's issue types, such as Task")
    statuses = spec.get("statuses", {})
    if not isinstance(statuses, dict) or any(
        k not in STATUSES or not isinstance(v, str) or not v.strip() for k, v in statuses.items()
    ):
        reasons.append(f"{where}statuses names the project's status for any of {', '.join(STATUSES)}")
    if PICKUP in spec and (not isinstance(spec[PICKUP], str) or not spec[PICKUP].strip()):
        reasons.append(f"{where}{PICKUP} is the name of one of the project's statuses, or is left out")
    if UNPLANNED in spec and (not isinstance(spec[UNPLANNED], str) or not spec[UNPLANNED].strip()):
        reasons.append(f"{where}{UNPLANNED} is the name of one of the project's statuses, or is left out")
    return reasons


def check_settings(jira: dict[str, Any], repos: set[str] | None) -> list[str]:
    """Why the site's settings cannot be used; empty when they can."""
    reasons = []
    site = jira.get("site")
    if not isinstance(site, str) or not site_allowed(site):
        reasons.append(
            "site is the Jira site's address, such as https://example.atlassian.net; "
            "another host must be in MH_JIRA_ALLOWED_HOSTS"
        )
    # For the whole site, from before projects were listed; still read, so an earlier version can be rolled back to.
    reasons += _check_names("", jira)
    projects = jira.get("projects", {})
    if not isinstance(projects, dict) or any(
        not isinstance(key, str) or not PROJECT.match(key) or not isinstance(spec, dict)
        for key, spec in projects.items()
    ):
        reasons.append("projects lists the Jira projects Muxxy works in, each by its key, such as PROJ")
        projects = {}
    for key, spec in projects.items():
        reasons += _check_names(f"project {key}: ", spec)
    chosen = jira.get("default_project")
    if not chosen or chosen not in projects:
        listed = ", ".join(sorted(projects)) or "none yet: add one under Projects first"
        reasons.append(
            f"default_project is required: the project a new goal starts with, one of the projects listed ({listed})"
        )
    return reasons


def goal_defaults(jira: dict[str, Any] | None) -> dict[str, str]:
    """What a new goal on Jira starts with: the default project."""
    chosen = (jira or {}).get("default_project")
    return {"project": chosen} if isinstance(chosen, str) and chosen else {}


def takes_assigned(settings: dict[str, Any]) -> bool:
    """Whether a goal with these settings takes the issues assigned to the meta-harness's Jira account."""
    return settings.get("assigned") == "yes"


def finds_repo(settings: dict[str, Any]) -> bool:
    """Whether a goal with these settings has Muxxy choose the repo of an issue that names none
    (planner/sweep.py), where it would otherwise wait for a person to name one. It chooses among the goal's repos
    and the others in the repo registry, and a repo it chooses joins the goal."""
    return settings.get(FIND_REPO) == "yes"


def check_goal(settings: dict[str, Any], site: dict[str, Any] | None = None) -> list[str]:
    """Why a goal's Jira settings cannot be used; empty when they can. site: Jira's own settings to check the
    project against, the active configuration's when None. A goal names one of the projects listed there; a
    configuration from before projects were listed allows any."""
    if site is None:
        from meta_harness.trackers import registry

        site = registry.settings(SCHEME) or {}
    reasons = []
    project = settings.get("project")
    listed = site.get("projects") if isinstance(site.get("projects"), dict) else {}
    if not isinstance(project, str) or not PROJECT.match(project):
        reasons.append(
            "a goal that uses Jira names its project by its key, the capitals before an issue's number, such as PROJ"
        )
    elif listed and project not in listed:
        reasons.append(
            f"{project} is not one of the Jira projects Muxxy works in ({', '.join(sorted(listed))}). "
            "Choose one of those, or add it under Configuration, Issue trackers, Jira, Projects"
        )
    parent = settings.get("parent", "")
    if parent and not (
        isinstance(parent, str) and (match := REF.match(parent)) and match["key"].rsplit("-", 1)[0] == project
    ):
        reasons.append(
            f"parent is an epic of the goal's project, by its ref such as jira:PROJ-12, not {parent!r}: choose "
            "one from the list, or leave it empty"
        )
    if settings.get(FIND_REPO, "") not in ("", "yes"):
        reasons.append(f'{FIND_REPO} is "yes" for a goal whose issues Muxxy finds the repo of, else left out')
    if settings.get("assigned", "") not in ("", "yes"):
        reasons.append('assigned is "yes" for a goal that takes the issues assigned to Muxxy, else left out')
    reasons += check_assignee(settings, bool, "a Jira account id, or the display name of one person, on one line")
    return reasons


SPEC = Supported(
    SCHEME,
    "Jira",
    "Issues are kept in the projects of one Jira Cloud site. For each goal, you pick the project that holds its issues.",
    settings=[
        Setting("site", "Site", required=True, help="The Jira site's address, such as https://example.atlassian.net"),
        Setting(
            "projects",
            "Projects",
            kind="entries",
            entry="project",
            required=True,
            help="The Jira projects Muxxy works in. You pick one for each goal. Each project has its own issue type "
            "and status names, because a Jira workflow belongs to a project.",
            settings=[
                Setting(
                    "issue_type",
                    "Issue type",
                    kind="choice",
                    help="The issue type Muxxy gives the issues it creates in this project. Leave it empty to use Task.",
                ),
                Setting(
                    "statuses",
                    "Status names",
                    kind="statuses",
                    help="This project's name for each status, where its workflow uses different names.",
                ),
                Setting(
                    PICKUP,
                    "Pick-up status",
                    kind="choice",
                    empty="Any open issue",
                    help="The status an issue needs before Muxxy picks it up.",
                ),
                Setting(
                    UNPLANNED,
                    "When closing without doing it",
                    kind="choice",
                    empty="Won't Do, or a status like it",
                    help="The status an issue moves to when Muxxy closes it without doing its work, as when you "
                    "remove it from a goal.",
                ),
            ],
        ),
        Setting(
            "default_project",
            "Default project",
            kind="entry_of",
            of="projects",
            required=True,
            help="The project a new goal starts with. You can pick another listed project for a goal.",
        ),
    ],
    credentials=["MH_JIRA_EMAIL", "MH_JIRA_TOKEN"],
    check=check_settings,
    build=JiraTracker,
    writes_progress=True,
    repo_from_goal=True,
    goal_settings=[
        Setting(
            "project",
            "Jira project",
            kind="choice",
            required=True,
            help="The Jira project that holds this goal's issues.",
        ),
        Setting(
            "assigned",
            "Take issues assigned to Muxxy",
            kind="switch",
            help="Also work on this project's open issues assigned to Muxxy in Jira.",
        ),
        Setting(
            FIND_REPO,
            "Let Muxxy find each issue's repository",
            kind="switch",
            help="For an issue that names no repository, Muxxy reads it and chooses where its work is done. It "
            "starts with the repositories you picked. It may choose another one listed under Repos, which then "
            "joins the goal. A plan that finds work in another listed repository adds it too, and plans again. "
            "The goal's page says why. Off: such an issue waits until you name its repository.",
        ),
        assignee_setting("the people the goal's project's issues can be assigned to"),
        Setting(
            PARENT,
            "Parent",
            kind="choice",
            help="The epic that Muxxy creates this goal's new issues under. Pick one of the project's open epics, or "
            "leave it empty to create them with no parent.",
        ),
    ],
    check_goal=check_goal,
    goal_defaults=goal_defaults,
    takes_assigned=takes_assigned,
)
