"""A task whose check stopped at a time limit that is too low waits for its repo's limit (supervisor/rules.py
_limit_low): the Task Manager asks nobody about it, at every level of autonomy, says what it waits for, and sends it
back through its review loop once the default branch changed a workflow file, once for those commits."""

import uuid

import pytest

from meta_harness import db, said
from meta_harness.check_endings import STOPPED, TIME_LIMIT
from meta_harness.code_hosts import CheckRun
from meta_harness.planner import check_limits
from meta_harness.supervisor import failures, loop

from .test_loop import REPO, Events, Host, Tasks, Workflows, _goal, _standing, clean, migrated  # noqa: F401

pytestmark = pytest.mark.db
# The check's data as the run records it (run_service/workflows.py _stop_facts).
FACTS = {
    "cause": failures.CHECK_LIMIT_LOW,
    "check": ["console web app"],
    "check_stop": "time_limit",
    "limit_seconds": 600,
    "usual_seconds": 480,
    "started": True,
}
LOW = said.limit_too_low("console web app", 600, 480)


class BaseHost(Host):
    """The code host, with the default branch's newest commit and its workflow commits, and what each branch holds."""

    def __init__(self) -> None:
        super().__init__()
        self.base = "b1"
        self.workflows: list[str] = []
        self.holds: set[str] = set()
        self.asked: list[str] = []

    async def base_head(self, repo):
        return self.base

    async def workflow_commits(self, repo, branch):
        self.asked.append("workflow_commits")
        return list(self.workflows)

    async def merge_base(self, repo, base, sha):
        self.asked.append("merge_base")
        return "b0"

    async def contains(self, repo, commit, sha):
        return sha in self.holds


@pytest.fixture
def world(monkeypatch):
    # The default branch is read again at each pass, so a commit pushed between two passes is seen.
    monkeypatch.setattr(loop, "BASE_SECONDS", 0)
    tasks, events, workflows, host = Tasks(), Events(), Workflows(), BaseHost()
    return loop.Supervisor(tasks, events, workflows, host), tasks, host


def _waiting(tasks: Tasks, host: BaseHost, goal_id: str, number: int) -> dict:
    """A task whose review loop ended on a check whose time limit is too low, with its pull request open."""
    host.pulls[number] = "open"
    host.raw[number] = {"mergeable": True, "mergeable_state": "unstable", "base": {"ref": "main"}}
    host.checks[number] = [CheckRun("console web app", "completed", STOPPED, "", stop=TIME_LIMIT, limit_seconds=600)]
    return tasks.add(
        "review_unresolved",
        pr_url=f"https://github.com/{REPO}/pull/{number}",
        goal_id=goal_id,
        reason_kind=failures.CHECK_LIMIT_LOW,
        reason_facts=FACTS,
        status_reason=f"{LOW}.",
    )


def _autonomy(goal_id: str, autonomy: str) -> str:
    with db.connect(autocommit=True) as conn:
        conn.execute("UPDATE planner.goal SET autonomy = %s WHERE id = %s", (autonomy, goal_id))
    return goal_id


def _sent_back(task_id: str) -> list[tuple]:
    with db.connect(autocommit=True) as conn:
        return conn.execute(
            "SELECT remedy, finding, of FROM supervisor.remedy WHERE task_id = %s AND situation = 'check_limit_raised'",
            (task_id,),
        ).fetchall()


@pytest.mark.parametrize("autonomy", ["ask", "standard", "full", "yolo"])
async def test_a_task_whose_limit_is_too_low_waits_for_the_repo_and_asks_nobody(world, autonomy):
    supervisor, tasks, host = world
    task = _waiting(tasks, host, _autonomy(_goal("active"), autonomy), 71)

    await supervisor.pass_once()

    held = _standing(task["id"])
    assert (held["owner"], held["situation"], held["ask"]) == ("planner", failures.CHECK_LIMIT_LOW, None)
    assert held["said"]["kind"] == failures.CHECK_LIMIT_LOW and tasks.driven == []
    assert held["said"]["text"] == (
        f"{LOW[:1].upper()}{LOW[1:]}. Muxxy waits for the repo's time limit to be raised, then runs the check again."
    )


async def test_while_the_issue_that_raises_the_limit_is_open_the_task_says_it_waits_for_it(world):
    supervisor, tasks, host = world
    goal_id = _goal("active")
    task = _waiting(tasks, host, goal_id, 72)
    ref = f"github:{REPO}#{uuid.uuid4().int % 100000}"
    check = check_limits.Check("console web app", 600, 480)
    with db.connect(autocommit=True) as conn:
        conn.execute(
            "INSERT INTO planner.issue_link (ref, goal_id, repo, state) VALUES (%s, %s, %s, 'open')",
            (ref, goal_id, REPO),
        )
        conn.execute(
            "INSERT INTO planner.filing (key, repo, ref, filed_at) VALUES (%s, %s, %s, now()) "
            "ON CONFLICT (key) DO UPDATE SET ref = EXCLUDED.ref",
            (check_limits.check_key(REPO, check), REPO, ref),
        )
    try:
        await supervisor.pass_once()

        held = _standing(task["id"])
        assert (held["owner"], held["said"]["kind"], held["ask"]) == ("planner", "check_limit_raising", None)
        assert f"Muxxy waits for {ref.removeprefix('github:')}, which raises the limit" in held["said"]["text"]
        assert tasks.driven == []
    finally:
        with db.connect(autocommit=True) as conn:
            conn.execute("DELETE FROM planner.filing WHERE ref = %s", (ref,))


async def test_a_workflow_change_on_the_base_sends_each_waiting_task_back_once_for_those_commits(world):
    supervisor, tasks, host = world
    goal_id = _goal("active")
    first, second = _waiting(tasks, host, goal_id, 73), _waiting(tasks, host, goal_id, 74)

    # Nothing changed a workflow file: they wait, and the next pass with no new base commit asks the host nothing.
    await supervisor.pass_once()
    assert tasks.driven == [] and host.asked.count("workflow_commits") == 1, "read once for both tasks"
    host.asked.clear()
    await supervisor.pass_once()
    assert host.asked == []

    # A commit that changed a workflow file lands on the default branch.
    host.base, host.workflows = "b2", ["w2w2w2w"]
    await supervisor.pass_once()

    assert sorted((t, a) for t, a, _, _ in tasks.driven) == sorted([(first["id"], "review"), (second["id"], "review")])
    assert host.asked.count("workflow_commits") == 1
    key = loop.checks_again.workflow_key(["w2w2w2w"])
    for task in (first, second):
        assert _sent_back(task["id"]) == [("review", key, None)], "none of the task's own tries"
        assert _standing(task["id"])["said"]["kind"] == "check_limit_raised"

    # Its check stopped again at a limit still too low: it waits, and is not sent back again for the same commits.
    for task in (first, second):
        task.update(status="review_unresolved")
        supervisor.forget_reads(task["id"])
    tasks.driven.clear()
    host.base = "b3"
    await supervisor.pass_once()
    assert tasks.driven == []
    assert _standing(first["id"])["said"]["kind"] == failures.CHECK_LIMIT_LOW

    # A later change to a workflow file sends each back once more.
    host.base, host.workflows = "b4", ["w3w3w3w"]
    await supervisor.pass_once()
    assert len(tasks.driven) == 2


async def test_a_paused_goals_waiting_task_is_not_sent_back(world):
    supervisor, tasks, host = world
    task = _waiting(tasks, host, _goal("paused"), 75)
    host.workflows = ["w2w2w2w"]

    await supervisor.pass_once()

    assert tasks.driven == [] and _sent_back(task["id"]) == []


async def test_a_goal_that_asks_before_muxxy_acts_is_asked_before_the_send_back(world):
    """At Ask a goal asks before each of the Task Manager's own actions (rules.ASKED_FIRST), and the send-back is
    one. Its first button is Retry, which starts the checks again as the send-back does."""
    supervisor, tasks, host = world
    task = _waiting(tasks, host, _autonomy(_goal("active"), "ask"), 76)
    host.workflows = ["w2w2w2w"]

    await supervisor.pass_once()

    held = _standing(task["id"])
    assert (held["owner"], held["said"]["kind"]) == ("operator", "asked_first") and tasks.driven == []
    assert held["moves"][0] == "retry"
