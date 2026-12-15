"""A goal uses one issue tracker: the default when it is created unless it names another, and keeps it."""

import uuid

import pytest
from fastapi.testclient import TestClient

from meta_harness.planner import sweep
from meta_harness.planner.service import create_app
from meta_harness.run_service import provenance
from meta_harness import code_hosts
from meta_harness.trackers import Issue, TrackerError, Trackers
from meta_harness.trackers import jira as jira_tracker
from meta_harness.trackers import registry as tracker_registry

from .test_planner import OPERATOR, Events, FakeTasks, FakeTracker, _no_title, migrated, registry, spied  # noqa: F401

pytestmark = pytest.mark.db

REPO = "davecthomas/meta-harness"


class FakeJira(FakeTracker):
    """Jira as the planner sees it: refs are jira:<KEY>, and a project's issues go to one repo."""

    scheme = "jira"
    writes_progress = True

    def __init__(self) -> None:
        super().__init__()
        self.told: list[tuple] = []
        self.refuse_comments = False
        # The refs assigned to the meta-harness's Jira account.
        self.assigned: set[str] = set()

    async def set_status(self, ref: str, status: str) -> bool:
        self.told.append(("status", ref, status))
        if status == "done":
            self.issues[ref].state = "closed"
        return True

    async def link_pull_request(self, ref: str, pr_url: str, title: str) -> None:
        self.told.append(("link", ref, pr_url))

    async def link_branch(self, ref: str, url: str, branch: str) -> None:
        self.told.append(("branch", ref, url))

    async def comment(self, ref: str, body: str) -> str:
        if self.refuse_comments:
            raise TrackerError("Jira refused POST /issue/comment (403): no permission", retryable=False, status=403)
        self.told.append(("comment", ref, body))
        return ""

    def add_key(self, key: str, labels: list[str], title: str = "From Jira") -> str:
        ref = f"jira:{key}"
        self.issues[ref] = Issue(
            ref=ref, repo=REPO, number=int(key.split("-")[1]), title=title, body="", labels=labels, state="open",
            checks=["make test"],
        )  # fmt: skip
        return ref

    async def list_open(self, repo, label):
        # As the adapter does: an issue that names none of the goal's repos comes with the first repo's.
        first = repo == self.source.repos[0]
        return [
            i
            for i in self.issues.values()
            if (i.repo == repo or (first and not i.repo)) and i.state == "open" and (label is None or label in i.labels)
        ]

    async def list_assigned(self, repo):
        # As the adapter does: only for a goal that asked, and whatever the issues' labels.
        if self.source.settings.get("assigned") != "yes":
            return []
        return [i for i in self.issues.values() if i.repo == repo and i.state == "open" and i.ref in self.assigned]

    def bound(self, source):
        self.source = source
        return self

    def repo_of(self, ref: str) -> str:
        if not ref.startswith(f"jira:{self.source.settings['project']}-"):
            raise ValueError(f"{ref} is not in {self.source.settings['project']}, the goal's Jira project")
        return self.source.repos[0]


class FakeGitHub(FakeTracker):
    scheme = "github"

    async def set_status(self, ref: str, status: str) -> bool:
        # As the adapter does: done closes the issue.
        self.statuses = [*getattr(self, "statuses", []), (ref, status)]
        if status == "done":
            self.issues[ref].state = "closed"
        return True

    def bound(self, source):
        return self

    def repo_of(self, ref: str) -> str:
        from meta_harness.trackers.github import parse_ref

        return parse_ref(ref)[0]


@pytest.fixture
def world(monkeypatch):
    """A planner with GitHub and Jira, both set up, and Jira the default."""
    document = {
        "default": "jira",
        "trackers": {"github": {}, "jira": {"site": "https://example.atlassian.net"}},
    }  # fmt: skip
    monkeypatch.setattr(tracker_registry, "document", lambda: document)
    # No branch from before the Jira key was put in a branch name exists.
    monkeypatch.setattr(code_hosts.GitHub, "branch_head", staticmethod(_no_branch))
    github, jira, tasks = FakeGitHub(), FakeJira(), FakeTasks()
    trackers = Trackers([github, jira])
    events = Events()
    app = create_app(
        events, trackers, tasks, operator_keys={"op-key": "dave@example.com"}, service_keys={}, sweep_seconds=0,
        titler=_no_title,
    )  # fmt: skip
    # For a test that ends a planning task itself.
    app.state.test_events = events
    with TestClient(app) as client:
        yield client, github, jira, tasks, document


def _goal(client, **fields) -> dict:
    label = f"mh:{uuid.uuid4().hex[:8]}"
    body = {"statement": "Fix bugs", "repos": [REPO], "label": label, "start": False, **fields}
    if body.get("tracker", "jira") == "jira":
        # A goal that uses Jira says which of the site's projects its issues are in.
        body.setdefault("tracker_settings", {"project": "VL"})
    made = client.post("/v1/goals", json=body, headers=OPERATOR)
    assert made.status_code == 201, made.text
    return made.json()


def test_a_goal_starts_with_jiras_default_project_and_names_only_a_listed_one(world):
    client, _, _, _, document = world
    document["trackers"]["jira"] = {
        "site": "https://example.atlassian.net",
        "default_project": "VL",
        "projects": {"VL": {"issue_type": "Story"}, "OPS": {}},
    }
    listed = {t["scheme"]: t for t in client.get("/v1/trackers", headers=OPERATOR).json()["trackers"]}
    assert listed["jira"]["goal_defaults"] == {"project": "VL"} and listed["github"]["goal_defaults"] == {}
    projects = listed["jira"]["settings"][1]
    assert (projects["kind"], projects["entry"]) == ("entries", "project")
    assert [s["name"] for s in projects["settings"]] == ["issue_type", "statuses", "pickup_status", "unplanned_status"]

    # A goal that names no project takes the default; one may name another listed project.
    assert _goal(client, tracker_settings={})["tracker_settings"] == {"project": "VL"}
    assert _goal(client, tracker_settings={"project": "OPS"})["tracker_settings"] == {"project": "OPS"}
    body = {
        "statement": "Fix bugs",
        "repos": [REPO],
        "label": "mh:x",
        "start": False,
        "tracker_settings": {"project": "AB"},
    }
    refused = client.post("/v1/goals", json=body, headers=OPERATOR)
    assert refused.status_code == 422
    assert "AB is not one of the Jira projects Muxxy works in (OPS, VL)" in refused.json()["detail"]


def test_a_users_own_jira_project_is_where_their_new_goal_starts_and_another_users_is_not(world):
    client, _, _, _, document = world
    document["trackers"]["jira"] = {
        "site": "https://example.atlassian.net",
        "default_project": "VL",
        "projects": {"VL": {}, "OPS": {}},
    }

    def starts() -> dict:
        listed = {t["scheme"]: t for t in client.get("/v1/trackers", headers=OPERATOR).json()["trackers"]}
        return listed["jira"]["goal_defaults"]

    mine = client.get("/v1/me/settings", headers=OPERATOR).json()
    before = mine["planner"].get("tracker_settings") or {}
    try:
        mine["planner"]["tracker_settings"] = {"jira": {"project": "OPS"}}
        assert client.put("/v1/me/settings", json=mine, headers=OPERATOR).status_code == 200
        assert starts() == {"project": "OPS"}, "every user shares the site, each with a project of their own"
        assert _goal(client, tracker_settings={})["tracker_settings"] == {"project": "OPS"}
        assert _goal(client, tracker_settings={"project": "VL"})["tracker_settings"] == {"project": "VL"}

        # A project the sysadmin stopped listing is not where a goal starts: the site's default is.
        mine["planner"]["tracker_settings"] = {"jira": {"project": "GONE"}}
        assert client.put("/v1/me/settings", json=mine, headers=OPERATOR).status_code == 200
        assert starts() == {"project": "VL"}
    finally:
        mine["planner"]["tracker_settings"] = before
        client.put("/v1/me/settings", json=mine, headers=OPERATOR)


def test_a_project_an_open_goal_uses_cannot_leave_the_trackers_configuration(world):
    client, _, _, _, document = world
    jira_settings = {
        "site": "https://example.atlassian.net",
        "default_project": "VL",
        "projects": {"VL": {}, "OPS": {}},
    }
    document["trackers"]["jira"] = jira_settings
    goal = _goal(client, tracker_settings={"project": "OPS"})

    without = {**document, "trackers": {"github": {}, "jira": {**jira_settings, "projects": {"VL": {}}}}}
    refused = client.put("/v1/config/trackers", json={"document": without}, headers=OPERATOR)

    assert refused.status_code == 422
    [reason] = [r for r in refused.json()["detail"]["reasons"] if goal["id"] in r]
    assert reason.startswith("jira: OPS is not one of the Jira projects Muxxy works in (VL)")
    assert reason.endswith("uses it")
    client.post(f"/v1/goals/{goal['id']}/cancel", headers=OPERATOR)


def test_a_new_goal_takes_the_default_tracker_and_reads_its_issues_from_it(world):
    client, github, jira, tasks, _ = world
    goal = _goal(client)
    assert (goal["tracker"], goal["tracker_settings"]) == ("jira", {"project": "VL"})
    key = f"VL-{1_000_000 + uuid.uuid4().int % 10**12}"
    ref = jira.add_key(key, [goal["label"]])
    github.add(REPO, 1_000_000 + uuid.uuid4().int % 10**12, labels=[goal["label"]])

    assert client.post(f"/v1/goals/{goal['id']}/resume", headers=OPERATOR).status_code == 200
    swept = client.post(f"/v1/goals/{goal['id']}/sweep", headers=OPERATOR).json()

    held = [i["ref"] for i in client.get(f"/v1/goals/{goal['id']}", headers=OPERATOR).json()["issues"]]
    assert held == [ref], f"only the Jira issue joins a Jira goal: {swept}"
    assert [t["external_ref"] for t in tasks.tasks.values() if t["goal_id"] == goal["id"]] == [ref]
    assert client.get(f"/v1/goals/{goal['id']}", headers=OPERATOR).json()["tracker"] == "jira"


def test_a_goal_may_name_another_tracker_that_is_set_up_and_holds_only_its_issues(world):
    client, _, _, _, document = world
    goal = _goal(client, tracker="github")
    assert goal["tracker"] == "github"

    wrong = client.post(f"/v1/goals/{goal['id']}/issues", json={"refs": ["jira:VL-5"]}, headers=OPERATOR)
    assert wrong.status_code == 422 and "is not a github issue, and the goal's tracker is github" in wrong.text
    jira_goal = {"statement": "Mixed", "repos": [REPO], "tracker_settings": {"project": "VL"}, "start": False}
    mixed = client.post("/v1/goals", json={**jira_goal, "refs": [f"github:{REPO}#5"]}, headers=OPERATOR)
    assert mixed.status_code == 422 and "is not a jira issue, and the goal's tracker is jira" in mixed.text
    other = client.post("/v1/goals", json={**jira_goal, "refs": ["jira:OPS-5"]}, headers=OPERATOR)
    assert other.status_code == 422 and "is not in VL, the goal's Jira project" in other.text
    # What the tracker asks of a goal is asked before the goal exists.
    unnamed = client.post(
        "/v1/goals", json={"statement": "x", "repos": [REPO], "label": "mh:x", "start": False}, headers=OPERATOR
    )
    assert unnamed.status_code == 422 and "a goal that uses Jira names its project by its key" in unnamed.text

    del document["trackers"]["github"]
    refused = client.post(
        "/v1/goals",
        json={"statement": "x", "repos": [REPO], "label": "mh:x", "tracker": "github", "start": False},
        headers=OPERATOR,
    )
    assert refused.status_code == 422
    assert "the tracker 'github' is not set up (set up: jira). Set it up under Configuration" in refused.text
    unknown = client.post(
        "/v1/goals",
        json={"statement": "x", "repos": [REPO], "label": "mh:x", "tracker": "linear", "start": False},
        headers=OPERATOR,
    )
    assert unknown.status_code == 422 and "is not set up" in unknown.text


def test_a_draft_refuses_a_jira_ref_the_goal_could_not_hold_before_any_tracker_read(world):
    """A Jira ref is checked before Jira is read: one of another project than the goal's, or of a project the
    sysadmin did not list, is refused with no read."""
    client, _, jira, _, document = world
    document["trackers"]["jira"] = {"site": "https://example.atlassian.net", "projects": {"VL": {}}}
    jira.add_key("OPS-5", [])
    asked = spied(jira)
    body = {"repos": [REPO], "tracker": "jira", "refs": ["jira:OPS-5"]}

    other = client.post("/v1/goals/draft", json={**body, "tracker_settings": {"project": "VL"}}, headers=OPERATOR)
    unlisted = client.post("/v1/goals/draft", json={**body, "tracker_settings": {"project": "OPS"}}, headers=OPERATOR)

    assert other.status_code == 422 and "OPS-5 is not in VL, the goal's Jira project" in other.json()["detail"]
    assert unlisted.status_code == 422
    assert "OPS is not one of the Jira projects Muxxy works in (VL)" in unlisted.json()["detail"]
    assert asked == []


def test_the_trackers_are_listed_as_their_adapters_describe_them_and_issue_lists_name_one(world, monkeypatch):
    client, github, jira, _, _ = world
    monkeypatch.delenv("MH_JIRA_TOKEN", raising=False)
    monkeypatch.setenv("MH_JIRA_EMAIL", "bot@example.com")

    listed = client.get("/v1/trackers", headers=OPERATOR).json()

    assert listed["default"] == "jira"
    by = {t["scheme"]: t for t in listed["trackers"]}
    assert list(by) == ["github", "jira", "mh"]
    # The meta-harness's own tracker is the choice of no tracker: always there, with nothing to set up.
    assert (by["mh"]["built_in"], by["mh"]["configured"], by["mh"]["settings"]) == (True, True, [])
    assert by["mh"]["title"] == "None: no issue tracking" and not by["github"]["built_in"]
    assert by["github"]["configured"] and by["github"]["signed_in"] and not by["github"]["writes_progress"]
    assert [s["name"] for s in by["jira"]["settings"]] == ["site", "projects", "default_project"]
    assert by["jira"]["configured"] and not by["jira"]["signed_in"]
    assert by["jira"]["missing_credentials"] == ["MH_JIRA_TOKEN"] and by["jira"]["writes_progress"]

    label = f"mh:{uuid.uuid4().hex[:8]}"
    jira.add_key("VL-77", [label])
    github.add(REPO, 78, labels=[label])
    assert [s["name"] for s in by["jira"]["goal_settings"]] == [
        "project",
        "assigned",
        "find_repo",
        "assignee",
        "parent",
    ]
    assert [s["name"] for s in by["github"]["goal_settings"]] == ["assignee"]
    asking = {"label": label, "settings": '{"project": "VL"}'}
    default = client.get(f"/v1/repos/{REPO}/issues", params=asking, headers=OPERATOR).json()
    assert [i["ref"] for i in default["issues"]] == ["jira:VL-77"], "the default tracker's, when none is named"
    named = client.get(f"/v1/repos/{REPO}/issues", params={"label": label, "tracker": "github"}, headers=OPERATOR)
    assert [i["ref"] for i in named.json()["issues"]] == [f"github:{REPO}#78"]


async def _no_branch(repo: str, branch: str) -> str:
    return ""


def _unsigned(told: list[tuple]) -> list[tuple]:
    """What the tracker was told, each comment without the provenance line it ends with."""
    plain = []
    for kind, ref, value in told:
        if kind == "comment":
            value, _, signed = value.rpartition("\n\n")
            assert provenance.parse(signed), f"a comment with no provenance: {value!r}"
        plain.append((kind, ref, value))
    return plain


def test_a_jira_issue_is_told_how_its_task_goes_once_per_change_and_done_closes_it(world):
    """Nothing in Jira shows a task's progress, or closes its issue, unless the planner says: each change is
    written once, a write that failed is tried again, and done is what lets the goal be met."""
    client, github, jira, tasks, _ = world
    goal = _goal(client, start=True)
    ref = jira.add_key(f"VL-{1_000_000 + uuid.uuid4().int % 10**12}", [goal["label"]])
    sweep = lambda: client.post(f"/v1/goals/{goal['id']}/sweep", headers=OPERATOR).json()  # noqa: E731

    assert sweep()["told"] == [] and jira.told == [], "a task that has not started says nothing"
    [task] = [t for t in tasks.tasks.values() if t["goal_id"] == goal["id"]]

    task["status"] = "running"
    assert sweep()["told"] == [ref]
    [said] = provenance.parse(jira.told[1][2])
    assert (said["kind"], said["goal"], said["task"]) == ("comment", goal["id"], task["id"]), "it names its task"
    assert _unsigned(jira.told) == [
        ("status", ref, "in_progress"),
        ("comment", ref, f"Muxxy started work on this issue (task {task['id']})."),
    ]
    assert sweep()["told"] == [] and len(jira.told) == 2, "nothing new, nothing written"

    # The pull request opens while the task works: the issue links its branch and its pull request and says so,
    # and stays In Progress.
    pr = "https://github.com/davecthomas/meta-harness/pull/9"
    branch = f"mh/{ref.removeprefix('jira:')}-{task['id']}"
    tree = f"https://github.com/{task['repo']}/tree/{branch}"
    where = f"Branch: {branch}. Pull request: {pr}"
    task.update(pr_url=pr)
    jira.told.clear()
    assert sweep()["told"] == [ref]
    assert _unsigned(jira.told) == [
        ("branch", ref, tree),
        ("link", ref, pr),
        ("comment", ref, f"A pull request is open: {pr}. Muxxy is reviewing it."),
    ]
    assert sweep()["told"] == [] and len(jira.told) == 3, "told once"

    task.update(status="ready")
    jira.refuse_comments = True
    failed = sweep()
    assert failed["told"] == [] and any("could not tell its tracker in_review" in e for e in failed["errors"])
    jira.refuse_comments = False
    jira.told.clear()
    assert sweep()["told"] == [ref], "the write that failed is made again"
    assert _unsigned(jira.told) == [
        ("status", ref, "in_review"),
        ("branch", ref, tree),
        ("link", ref, pr),
        ("comment", ref, f"A pull request is open, and it is ready to merge. {where}"),
    ]

    task["status"] = "closed"
    jira.told.clear()
    done = sweep()
    assert jira.told[0] == ("status", ref, "done") and _unsigned(jira.told)[-1] == (
        "comment",
        ref,
        f"Done: the pull request merged. {where}",
    )
    assert jira.issues[ref].state == "closed"
    assert client.get(f"/v1/goals/{goal['id']}", headers=OPERATOR).json()["status"] in ("met", "active"), done

    # A GitHub goal's issues are told nothing: the pull request's Closes line does it.
    other = _goal(client, tracker="github", start=True)
    github.add(REPO, 1_000_000 + uuid.uuid4().int % 10**12, labels=[other["label"]])
    client.post(f"/v1/goals/{other['id']}/sweep", headers=OPERATOR)
    [started] = [t for t in tasks.tasks.values() if t["goal_id"] == other["id"]]
    started["status"] = "running"
    assert client.post(f"/v1/goals/{other['id']}/sweep", headers=OPERATOR).json()["told"] == []


def test_a_task_closed_as_already_done_closes_its_issue_on_any_tracker_saying_where_the_work_is(world):
    """No pull request closes the issue of a task whose run changed nothing, so the planner does, once, with
    what the check of the base branch found. On GitHub too, which is told nothing else about a task."""
    client, github, jira, tasks, _ = world
    goal = _goal(client, tracker="github", start=True)
    ref = github.add(REPO, 1_000_000 + uuid.uuid4().int % 10**12, labels=[goal["label"]])
    sweep = lambda: client.post(f"/v1/goals/{goal['id']}/sweep", headers=OPERATOR).json()  # noqa: E731
    sweep()
    [task] = [t for t in tasks.tasks.values() if t["goal_id"] == goal["id"]]

    task.update(
        status="closed",
        status_reason="the work is already on the base branch: app.py has the fix, from pull request #5.",
    )
    assert sweep()["told"] == [ref]

    assert github.statuses == [(ref, "done")] and github.issues[ref].state == "closed"
    [(to, body)] = github.comments
    assert to == ref and body.startswith(
        "Already done: app.py has the fix, from pull request #5. No change was needed, so the task opened no pull request."
    )
    # Its only issue is closed, so the goal is met: the work being there already counts as done.
    assert client.get(f"/v1/goals/{goal['id']}", headers=OPERATOR).json()["status"] == "met"


@pytest.mark.parametrize("labeled", [True, False], ids=["by-label", "by-ref"])
def test_a_task_closed_because_only_a_person_can_do_the_work_holds_its_issue_for_them(world, labeled):
    """A run found that no change to the repository can do the work: the issue stays open and is held for a person
    with the step, as a plan's leaving it for one does, and the goal waits for it. A goal with no label, as System
    health's are, holds it too."""
    client, github, jira, tasks, _ = world
    number = 1_000_000 + uuid.uuid4().int % 10**12
    if labeled:
        goal = _goal(client, tracker="github", start=True)
        ref = github.add(REPO, number, labels=[goal["label"]])
    else:
        ref = github.add(REPO, number, labels=[])
        goal = _goal(client, tracker="github", start=True, label=None, refs=[ref])
    sweep = lambda: client.post(f"/v1/goals/{goal['id']}/sweep", headers=OPERATOR).json()  # noqa: E731
    sweep()
    [task] = [t for t in tasks.tasks.values() if t["goal_id"] == goal["id"]]

    task.update(status="closed", status_reason="Needs a person: grant the GitHub App the code scanning permission.")
    sweep()
    sweep()

    assert getattr(github, "statuses", []) == [] and github.issues[ref].state == "open", "the issue is not done"
    told = [body for to, body in github.comments if to == ref and "code scanning permission" in body]
    assert len(told) == 1 and told[0].startswith("No code change can do this. Grant the GitHub App"), told
    card = next(i for i in client.get(f"/v1/goals/{goal['id']}/issues", headers=OPERATOR).json()["issues"])
    assert (card["held_kind"], card["lifted_by"], card["task_id"]) == ("person", "do_step", None)
    assert len([t for t in tasks.tasks.values() if t["goal_id"] == goal["id"]]) == 1, "nothing runs it again"
    assert client.get(f"/v1/goals/{goal['id']}", headers=OPERATOR).json()["status"] == "active"


def test_what_a_task_tells_its_issue():
    from meta_harness import said
    from meta_harness.planner.tracker_progress import told_for

    assert told_for({"id": "t-1", "status": "queued"}) is None
    assert told_for({"id": "t-1", "status": "ready"}) is None, "ready with no pull request has nothing to show"
    failed = told_for({"id": "t-1", "status": "failed", "status_reason": "its checks never passed"})
    assert (failed.key, failed.status) == ("failed", None)
    cause, step = said.failure({"id": "t-1", "status": "failed", "status_reason": "its checks never passed"})
    assert failed.comment == f"The task failed: {cause} {step}"
    assert "An operator can retry it" not in failed.comment
    pr = "https://github.com/o/r/pull/9"
    working = {"id": "t-1", "status": "running", "pr_url": pr}
    assert told_for(working).key == "in_progress", "the first word is that work started, pull request or not"
    opened = told_for(working, "in_progress")
    assert (opened.key, opened.status) == (f"pr_open:{pr}", None), "a new pull request is said, and In Progress stays"
    assert opened.comment == f"A pull request is open: {pr}. Muxxy is reviewing it."
    assert told_for(working, opened.key) is None, "said once"
    merged = told_for({**working, "status": "closed"}, opened.key)
    assert (merged.status, merged.comment.split(".")[0]) == ("done", "Done: the pull request merged"), (
        "merged by Muxxy: the open comment, then Done, no In Review between"
    )
    restarted = told_for({**working, "pr_url": "https://github.com/o/r/pull/10"}, opened.key)
    assert restarted.key == "pr_open:https://github.com/o/r/pull/10", "a new pull request after a restart is said too"
    again = told_for(working, f"in_review:ready:{pr}")
    assert again.status == "in_progress" and again.key != "in_progress", "back at work after a person's review"
    assert told_for({**working, "resume": "merge"}, f"in_review:ready:{pr}") is None, (
        "a merge asked for is not new work"
    )
    assert told_for(working, again.key) is None
    assert told_for(working, "canceled").key == "in_progress", "taken up again after it ended"
    done = told_for(
        {"id": "t-1", "status": "closed", "status_reason": "the work is already on the base branch: x.py has it"}
    )
    assert (done.key, done.status, done.every_tracker) == ("already_done", "done", True)
    unresolved = told_for({"id": "t-1", "status": "review_unresolved", "pr_url": "https://github.com/o/r/pull/9"})
    assert "its review left findings for a person to settle" in unresolved.comment


def test_a_goal_with_several_repos_holds_a_jira_issue_until_it_names_its_repo(world):
    """One Jira project can hold work for several repos, so the issue says which one; until it does it waits."""
    client, _, jira, tasks, _ = world
    other = "davecthomas/ai-api-unified"
    goal = _goal(client, repos=[REPO, other], start=True)
    ref = jira.add_key(f"VL-{1_000_000 + uuid.uuid4().int % 10**12}", [goal["label"]])
    jira.issues[ref].repo = ""

    swept = client.post(f"/v1/goals/{goal['id']}/sweep", headers=OPERATOR).json()

    assert swept["held"] == [ref] and not [t for t in tasks.tasks.values() if t["goal_id"] == goal["id"]]
    [card] = client.get(f"/v1/goals/{goal['id']}/issues", headers=OPERATOR).json()["issues"]
    assert card["held_reason"].startswith(f"it names none of the goal's repos ({REPO}, {other})")
    assert "add a line `Repo: <owner/name>`" in card["held_reason"]

    # As the adapter reads it: the line names the repo, and so the issue is in it (jira.repo_for).
    jira.issues[ref].body, jira.issues[ref].repo = f"Repo: {other}\n", other
    client.post(f"/v1/goals/{goal['id']}/sweep", headers=OPERATOR)
    [task] = [t for t in tasks.tasks.values() if t["goal_id"] == goal["id"]]
    assert (task["external_ref"], task["repo"]) == (ref, other)
    link = client.get(f"/v1/goals/{goal['id']}/issues", headers=OPERATOR).json()["issues"][0]
    assert (link["repo"], link["held_reason"]) == (other, None), "its link leaves the stand-in for the repo it names"


def test_a_goal_that_has_muxxy_find_repos_places_an_unnamed_jira_issue_and_says_why(world, monkeypatch):
    """The goal's setting: an issue that names no repo goes to the one of the goal's repos a model chooses."""
    from meta_harness.planner import repo_pick

    client, _, jira, tasks, _ = world
    other = "davecthomas/ai-api-unified"
    asked: list[tuple[str, list[str]]] = []

    async def place(goal, issue, repos):
        asked.append((issue.ref, [r["name"] for r in repos]))
        return other, "Its text is about the API client."

    monkeypatch.setattr(repo_pick, "place", place)
    settings = {"project": "VL", "find_repo": "yes"}
    goal = _goal(client, repos=[REPO, other], start=True, tracker_settings=settings)
    ref = jira.add_key(f"VL-{1_000_000 + uuid.uuid4().int % 10**12}", [goal["label"]])
    jira.issues[ref].repo = ""

    swept = client.post(f"/v1/goals/{goal['id']}/sweep", headers=OPERATOR).json()

    assert asked and asked[0][0] == ref
    assert asked[0][1][:2] == [REPO, other], "the goal's own repos are offered first, then the registry's others"
    assert ref not in swept["held"]
    [card] = client.get(f"/v1/goals/{goal['id']}/issues", headers=OPERATOR).json()["issues"]
    assert (card["repo"], card["held_reason"]) == (other, None)
    from meta_harness import db
    from meta_harness.planner import store

    with db.session(autocommit=True) as conn:
        assert store.link(conn, ref)["repo_reason"] == "Its text is about the API client."
    # It is not asked again: the repo is on the issue's link.
    count = len(asked)
    client.post(f"/v1/goals/{goal['id']}/sweep", headers=OPERATOR)
    assert len(asked) == count


def test_an_issue_muxxy_finds_no_repo_for_is_held_and_never_asked_about_again(world, monkeypatch):
    from meta_harness.planner import repo_pick

    client, _, jira, tasks, _ = world
    other = "davecthomas/ai-api-unified"
    asked: list[str] = []

    async def place(goal, issue, repos):
        asked.append(issue.ref)
        return None

    monkeypatch.setattr(repo_pick, "place", place)
    goal = _goal(client, repos=[REPO, other], start=True, tracker_settings={"project": "VL", "find_repo": "yes"})
    ref = jira.add_key(f"VL-{1_000_000 + uuid.uuid4().int % 10**12}", [goal["label"]])
    jira.issues[ref].repo = ""

    swept = client.post(f"/v1/goals/{goal['id']}/sweep", headers=OPERATOR).json()
    client.post(f"/v1/goals/{goal['id']}/sweep", headers=OPERATOR)

    assert swept["held"] == [ref] and asked.count(ref) == 1
    [card] = client.get(f"/v1/goals/{goal['id']}/issues", headers=OPERATOR).json()["issues"]
    assert card["held_reason"].startswith("Muxxy found no repository that fits it")
    assert not [t for t in tasks.tasks.values() if t["goal_id"] == goal["id"]]


def test_a_goal_starts_in_one_repo_and_gains_the_repo_an_issue_needs(world, monkeypatch):
    """With the setting on, the goal's one repo is where it starts, not every issue's default: an issue whose
    work is in another registered repo goes there, and that repo joins the goal."""
    from meta_harness.planner import repo_pick, repos as repo_registry

    client, _, jira, tasks, _ = world
    other = next(name for name in repo_registry.registry() if name != REPO)

    async def place(goal, issue, repos):
        assert [r["name"] for r in repos][0] == REPO and other in [r["name"] for r in repos]
        return other, "Its work is in the other repo."

    monkeypatch.setattr(repo_pick, "place", place)
    goal = _goal(client, start=True, tracker_settings={"project": "VL", "find_repo": "yes"})
    ref = jira.add_key(f"VL-{1_000_000 + uuid.uuid4().int % 10**12}", [goal["label"]])
    jira.issues[ref].repo = ""

    swept = client.post(f"/v1/goals/{goal['id']}/sweep", headers=OPERATOR).json()

    assert ref not in swept["held"]
    assert client.get(f"/v1/goals/{goal['id']}", headers=OPERATOR).json()["repos"] == [REPO, other]
    [card] = client.get(f"/v1/goals/{goal['id']}/issues", headers=OPERATOR).json()["issues"]
    assert (card["repo"], card["held_reason"]) == (other, None)


def _plan_names(client, goal_id: str, events, tasks, needs: list[str]) -> None:
    """The goal's planning task ends, its summary naming these repos as holding part of the work."""
    task = next(t for t in tasks.tasks.values() if t.get("goal_id") == goal_id and t["status"] == "queued")
    events.emit(
        "plan_summarized", {"summary": "Half is elsewhere.", "gaps": [], "needs_repos": needs}, task_id=task["id"]
    )
    task["status"] = "closed"
    client.portal.call(client.app.state.plans_turn)


def test_a_plan_that_finds_work_in_another_repo_gains_it_and_plans_again_only_with_the_setting_on(world, monkeypatch):
    from meta_harness.planner import repos as repo_registry

    monkeypatch.setenv("MH_LOCAL_TOOLS", "on")
    client, _, _, tasks, _ = world
    events = client.app.state.test_events
    other = next(name for name in repo_registry.registry() if name != REPO)
    on = _goal(client, start=True, modality="feature", tracker_settings={"project": "VL", "find_repo": "yes"})
    off = _goal(client, start=True, modality="feature")

    _plan_names(client, on["id"], events, tasks, [other, "made/up"])
    _plan_names(client, off["id"], events, tasks, [other])

    assert client.get(f"/v1/goals/{on['id']}", headers=OPERATOR).json()["repos"] == [REPO, other]
    again = [t for t in tasks.tasks.values() if t.get("goal_id") == on["id"] and t["status"] == "queued"]
    assert len(again) == 1 and other in [again[0]["repo"], *again[0]["reads"]], "it is planned again, reading the repo"
    assert client.get(f"/v1/goals/{off['id']}", headers=OPERATOR).json()["repos"] == [REPO]
    assert not [t for t in tasks.tasks.values() if t.get("goal_id") == off["id"] and t["status"] == "queued"]


def test_a_goal_without_the_setting_never_asks_a_model_for_an_issues_repo(world, monkeypatch):
    from meta_harness.planner import repo_pick

    async def place(goal, issue, repos):
        raise AssertionError("no model is asked")

    monkeypatch.setattr(repo_pick, "place", place)
    client, _, jira, _, _ = world
    goal = _goal(client, repos=[REPO, "davecthomas/ai-api-unified"], start=True)
    ref = jira.add_key(f"VL-{1_000_000 + uuid.uuid4().int % 10**12}", [goal["label"]])
    jira.issues[ref].repo = ""

    assert client.post(f"/v1/goals/{goal['id']}/sweep", headers=OPERATOR).json()["held"] == [ref]


def test_a_one_repo_goal_holds_a_jira_issue_that_names_another_repo_and_says_which(world):
    """A goal's one repo is a default only for an issue that names none. An issue that names another repo waits,
    and its reason names that repo, so its owner knows to add the repo or fix the line. Muxxy never guesses."""
    client, _, jira, tasks, _ = world
    goal = _goal(client, start=True)
    ref = jira.add_key(f"VL-{1_000_000 + uuid.uuid4().int % 10**12}", [goal["label"]])

    def reads(body: str) -> None:
        # As the adapter reads it (jira.repo_for).
        issue = jira.issues[ref]
        issue.body, issue.repo = body, jira_tracker.repo_for(tuple(goal["repos"]), body, issue.labels)

    reads("Fix it.\n\nRepo: other/service\n")
    swept = client.post(f"/v1/goals/{goal['id']}/sweep", headers=OPERATOR).json()

    assert swept["held"] == [ref] and not [t for t in tasks.tasks.values() if t["goal_id"] == goal["id"]]
    [card] = client.get(f"/v1/goals/{goal['id']}/issues", headers=OPERATOR).json()["issues"]
    assert card["held_kind"] == "no_repo"
    named = f"it names the repo other/service, which is not one of the goal's repos ({REPO})"
    assert card["held_reason"].startswith(named), card["held_reason"]

    reads(f"Fix it.\n\nRepo: {REPO}\n")
    client.post(f"/v1/goals/{goal['id']}/sweep", headers=OPERATOR)
    [task] = [t for t in tasks.tasks.values() if t["goal_id"] == goal["id"]]
    assert (task["external_ref"], task["repo"]) == (ref, REPO)


def test_a_hold_for_an_issues_repo_says_what_it_named_and_what_to_do():
    def held(body: str, labels: list[str] = []) -> str:
        issue = Issue(ref="jira:VL-1", repo="", number=1, title="Fix it", body=body, labels=labels, state="open")
        return sweep._no_repo_reason(["o/api", "x/api"], issue)

    assert held("Fix it.").startswith("it names none of the goal's repos (o/api, x/api): add a line `Repo: ")
    assert held("Repo: o/web") == (
        "it names the repo o/web, which is not one of the goal's repos (o/api, x/api): add it to the goal, or fix the "
        "name"
    )
    assert held("", ["repo:api"]) == (
        "it names the repo api, which fits more than one of the goal's repos (o/api, x/api): write it as owner/name"
    )


def test_an_issue_a_canceled_goal_still_holds_is_taken_by_a_new_goal_with_its_label(world):
    """Nothing moves an issue held by a goal that has ended, so a new goal with its label takes it."""
    client, _, jira, tasks, _ = world
    first = _goal(client, start=True)
    ref = jira.add_key(f"VL-{1_000_000 + uuid.uuid4().int % 10**12}", [first["label"]])
    client.post(f"/v1/goals/{first['id']}/sweep", headers=OPERATOR)
    assert client.post(f"/v1/goals/{first['id']}/cancel", headers=OPERATOR).status_code == 200

    held = lambda goal: [i["ref"] for i in client.get(f"/v1/goals/{goal['id']}", headers=OPERATOR).json()["issues"]]  # noqa: E731
    # Creating a started goal sweeps it; the sweep asked for here waits that one out.
    second = _goal(client, label=first["label"], start=True)
    swept = client.post(f"/v1/goals/{second['id']}/sweep", headers=OPERATOR).json()
    assert held(second) == [ref], swept

    # An open goal's issue stays that goal's.
    third = _goal(client, label=first["label"], start=True)
    client.post(f"/v1/goals/{third['id']}/sweep", headers=OPERATOR)
    assert held(third) == [] and held(second) == [ref]


def test_a_goal_that_asks_takes_an_issue_assigned_to_the_meta_harness_with_no_label(world):
    """Assigning an issue to the meta-harness in Jira hands it over: a goal that asked takes it, label or none."""
    client, _, jira, tasks, _ = world
    asks = {"project": "VL", "assigned": "yes"}
    goal = _goal(client, label=None, tracker_settings=asks, start=True)
    ref = jira.add_key(f"VL-{1_000_000 + uuid.uuid4().int % 10**12}", [])
    other = jira.add_key(f"VL-{1_000_000 + uuid.uuid4().int % 10**12}", [])
    jira.assigned.add(ref)

    client.post(f"/v1/goals/{goal['id']}/sweep", headers=OPERATOR)

    # Only the assigned one: the other issue of the project is no one's.
    assert other in jira.issues
    assert [t["external_ref"] for t in tasks.tasks.values() if t["goal_id"] == goal["id"]] == [ref]
    # With neither a label, picked issues nor assigned ones, a goal has nothing to take in.
    refused = client.post(
        "/v1/goals",
        json={"statement": "Fix bugs", "repos": [REPO], "tracker_settings": {"project": "VL"}},
        headers=OPERATOR,
    )
    assert refused.status_code == 422 and "assigned to Muxxy" in refused.json()["detail"]


def test_an_issue_that_is_not_started_is_told_why_in_its_tracker_once_for_each_reason(world):
    """A person who handed an issue over reads in the tracker why no work started, and is not told twice."""
    client, _, jira, _, _ = world
    other = "davecthomas/ai-api-unified"
    goal = _goal(client, repos=[REPO, other], start=True)
    ref = jira.add_key(f"VL-{1_000_000 + uuid.uuid4().int % 10**12}", [goal["label"]])
    jira.issues[ref].repo = ""

    jira.refuse_comments = True
    failed = client.post(f"/v1/goals/{goal['id']}/sweep", headers=OPERATOR).json()
    assert failed["replied"] == [] and "could not tell its tracker why it is not started" in failed["errors"][0]

    jira.refuse_comments = False
    first = client.post(f"/v1/goals/{goal['id']}/sweep", headers=OPERATOR).json()
    again = client.post(f"/v1/goals/{goal['id']}/sweep", headers=OPERATOR).json()

    assert first["replied"] == [ref] and again["replied"] == []
    [(_, _, said)] = [told for told in jira.told if told[0] == "comment" and told[1] == ref]
    assert said.startswith("Muxxy has not started work on this issue: it names none of the goal's repos")
    assert "add a line `Repo: <owner/name>`" in said and "its goal's page in Muxxy" in said


def test_a_specification_is_an_issue_of_the_goals_own_project_and_no_other_is_read(world):
    client, _, jira, _, document = world
    document["trackers"]["jira"] = {
        "site": "https://example.atlassian.net",
        "default_project": "VL",
        "projects": {"VL": {}, "OPS": {}},
    }
    jira.issues["jira:SECRET-1"] = Issue(
        ref="jira:SECRET-1", repo=REPO, number=1, title="Payroll", body="Everyone's pay.", labels=[], state="open"
    )
    read_before = len(getattr(jira, "read_refs", []))
    body = {
        "statement": "Build it",
        "repos": [REPO],
        "label": "mh:spec",
        "start": False,
        "tracker_settings": {"project": "VL"},
        "spec": {"ref": "jira:SECRET-1"},
    }

    refused = client.post("/v1/goals", json=body, headers=OPERATOR)

    assert refused.status_code == 422, refused.text
    assert "Everyone's pay" not in refused.text and "Payroll" not in refused.text
    assert len(getattr(jira, "read_refs", [])) == read_before


def test_a_jira_task_with_a_branch_from_before_the_key_is_linked_at_that_branch(world, monkeypatch):
    """A pull request pushed to mh/<task ref> keeps that name in the link and the comment."""
    client, _, jira, tasks, _ = world
    old = {}

    async def had_old(repo: str, branch: str) -> str:
        return "abc" if branch == old["name"] else ""

    monkeypatch.setattr(code_hosts.GitHub, "branch_head", staticmethod(had_old))
    goal = _goal(client, start=True)
    ref = jira.add_key(f"VL-{1_000_000 + uuid.uuid4().int % 10**12}", [goal["label"]])
    client.post(f"/v1/goals/{goal['id']}/sweep", headers=OPERATOR)
    [task] = [t for t in tasks.tasks.values() if t["goal_id"] == goal["id"]]
    old["name"] = f"mh/{task['id']}"
    pr = "https://github.com/davecthomas/meta-harness/pull/9"
    task.update(status="running", pr_url=pr)
    client.post(f"/v1/goals/{goal['id']}/sweep", headers=OPERATOR)
    assert ("branch", ref, f"https://github.com/{task['repo']}/tree/{old['name']}") in _unsigned(jira.told)
