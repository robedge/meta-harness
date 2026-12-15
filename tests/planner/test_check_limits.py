"""A check whose time limit is too low is its repo's (planner/check_limits.py): one need for the repo, under one goal,
worded the same wherever it is shown, and an issue whose acceptance checks a run can prove."""

import shlex
import subprocess
import sys
from pathlib import Path

import pytest

from meta_harness import issue_text, said
from meta_harness.planner import check_limits
from meta_harness.supervisor import explain, failures

ROOT = Path(__file__).resolve().parents[2]
REPO = "o/r"
FACTS = {
    "cause": failures.CHECK_LIMIT_LOW,
    "check": ["console web app"],
    "check_stop": "time_limit",
    "limit_seconds": 600,
    "usual_seconds": 480,
    "started": True,
}
LOW = said.limit_too_low("console web app", 600, 480)


def _task(task_id: str, goal_id: str, goal_status: str = "active", **facts) -> dict:
    return {
        "id": task_id,
        "goal_id": goal_id,
        "repo": REPO,
        "status": "review_unresolved",
        "reason_kind": failures.CHECK_LIMIT_LOW,
        "reason_facts": {**FACTS, **facts},
        "goal_status": goal_status,
    }


def _base(goal_id: str, *checks: dict, goal_status: str = "active") -> dict:
    return {"repo": REPO, "goal_id": goal_id, "goal_status": goal_status, "checks": list(checks)}


def _base_check(name: str, limit: int, usual: int) -> dict:
    return {
        "command": name,
        "host": True,
        "next": failures.LIMIT_TOO_LOW,
        "limit_seconds": limit,
        "usual_seconds": usual,
    }


@pytest.fixture
def records(monkeypatch):
    """What check_limits reads, kept here: the waiting tasks, longest waiting first, the base's repair rows, and the
    open issue that raises each check's limit."""
    kept: dict = {"tasks": [], "bases": [], "raising": {}}
    monkeypatch.setattr(check_limits, "_waiting", lambda repos: kept["tasks"])
    monkeypatch.setattr(check_limits, "_bases", lambda repos: kept["bases"])
    monkeypatch.setattr(check_limits, "raising", lambda checks: kept["raising"])
    return kept


def test_a_tasks_record_names_the_check_its_limit_and_its_usual_time():
    assert check_limits.of_task(_task("t-1", "g-1")) == check_limits.Check("console web app", 600, 480)
    assert check_limits.of_task({**_task("t-1", "g-1"), "status": "failed"}) is None
    assert check_limits.of_task(_task("t-1", "g-1", usual_seconds=None)) is None, "no sentence could name it"
    other = {**_task("t-1", "g-1"), "reason_kind": failures.CHECK_STOPPED, "reason_facts": {"cause": "check_stopped"}}
    assert check_limits.of_task(other) is None


def test_three_tasks_of_two_goals_and_the_base_are_one_need_under_the_goal_whose_task_waited_longest(records):
    """The same check at the same limit is one line, whether tasks or the base's repair found it."""
    records["tasks"] = [
        _task("t-1", "g-newer"),
        _task("t-2", "g-older"),
        _task("t-3", "g-older", usual_seconds=500),
    ]
    records["bases"] = [_base("g-base", _base_check("console web app", 600, 450), _base_check("lint", 300, 200))]

    [entry] = check_limits.of_repos([REPO]).values()

    assert entry.goal_id == "g-newer", "the task that waited longest names the goal"
    assert entry.checks == [check_limits.Check("console web app", 600, 500), check_limits.Check("lint", 300, 200)]
    assert entry.waiting(entry.checks) == ["t-1", "t-2", "t-3"]
    assert [e.repo for e in check_limits.needs_of({"id": "g-newer", "status": "active", "repos": [REPO]})] == [REPO]
    assert check_limits.needs_of({"id": "g-older", "status": "active", "repos": [REPO]}) == []
    [need] = check_limits.for_goal({"id": "g-newer", "status": "active", "repos": [REPO]})
    assert (need["action"], need["repo"], need["task_id"]) == (check_limits.ACTION, REPO, "")
    assert need["what"] == (
        "In o/r, console web app stopped at its 10-minute time limit, and it usually takes 8 minutes, so the limit is "
        "too low; lint stopped at its 5-minute time limit, and it usually takes 3 minutes, so the limit is too low. 3 "
        "tasks wait for them to be raised."
    )


def test_a_task_of_a_goal_whose_needs_are_not_listed_waits_but_names_no_goal(records):
    records["tasks"] = [_task("t-1", "g-paused", goal_status="paused"), _task("t-2", "g-active")]

    [entry] = check_limits.of_repos([REPO]).values()

    assert entry.goal_id == "g-active" and entry.waiting(entry.checks) == ["t-1", "t-2"]


def test_a_base_check_with_no_waiting_task_is_listed_under_the_goal_that_holds_the_bases_repair(records):
    records["bases"] = [_base("g-base", _base_check("console web app", 600, 480))]

    [need] = check_limits.for_goal({"id": "g-base", "status": "active", "repos": [REPO]})

    assert need["what"] == f"In o/r, {LOW}."
    assert check_limits.for_goal({"id": "g-base", "status": "met", "repos": [REPO]}) == []


def test_while_an_issue_raises_the_limit_no_goal_is_asked(records):
    records["tasks"] = [_task("t-1", "g-1")]
    records["raising"] = {REPO.lower(): {("console web app", 600): "github:o/r#9"}}

    [entry] = check_limits.of_repos([REPO]).values()

    assert entry.unraised == [] and check_limits.needs_of({"id": "g-1", "status": "active", "repos": [REPO]}) == []


def test_a_base_row_without_its_limits_keeps_its_other_findings():
    row = {"repo": REPO, "checks": [_base_check("web", 600, 480), {"command": "tests", "host": True, "next": "x"}]}
    assert [c["command"] for c in check_limits.apart(row)["checks"]] == ["tests"]


def test_the_limit_reads_the_same_on_every_surface(records):
    """The need, the waiting task's card and its Task Manager's wait, and the issue all say it with
    said.limit_too_low."""
    records["tasks"] = [_task("t-1", "g-1")]
    [entry] = check_limits.of_repos([REPO]).values()
    sentence = f"{LOW[:1].upper()}{LOW[1:]}"

    assert LOW in check_limits.said_of(entry)
    assert check_limits.title(REPO, entry.checks) == sentence
    assert f"- {LOW}. Raise its limit to at least 16 minutes" in check_limits.body(REPO, entry.checks, 1)
    assert said.kind_text("check_limit_low", FACTS, None).startswith(f"{sentence}. ")
    assert said.kind_text("check_limit_raising", {**FACTS, "key": "o/r#9"}, None).startswith(f"{sentence}. ")
    card = explain.diagnose({**_task("t-1", "g-1"), "status_reason": "x"})
    assert card["cause"].startswith(sentence)
    assert card["fix"] == "Muxxy waits for the repo's time limit to be raised, then runs the check again."
    # Nobody is asked about the task, yet its page keeps Retry: a person who raised the limit by hand or updated the
    # branch sends it through its checks.
    assert card["remedies"] == ["task", "retry"]


# --- The issue that raises the limit ---


def _run(check: check_limits.Check, where: Path = ROOT) -> subprocess.CompletedProcess:
    """The issue's acceptance check for one check, as a run's shell splits it, with this Python."""
    argv = shlex.split(check_limits.acceptance(check))
    assert argv[0] == "python3"
    return subprocess.run([sys.executable, *argv[1:]], cwd=where, capture_output=True, text=True, check=False)


def _minutes(check: str, minutes: int) -> check_limits.Check:
    """A check whose least limit (twice its usual time) is minutes."""
    return check_limits.Check(check, 60, minutes * 30)


@pytest.mark.parametrize(
    ("check", "minutes", "where"),
    [
        # Found by its name: the job is `console` in control-plane.yml.
        ("console web app", 5, "control-plane.yml: job console has a timeout-minutes of 5"),
        # Found by its id: the job `test`, named "control plane tests".
        ("test", 5, "control-plane.yml: job test has a timeout-minutes of 5"),
        # A part, found by its name and not its result job's.
        ("control plane tests part (the rest)", 10, "control-plane.yml: job test-parts has a timeout-minutes of 10"),
        # A matrix job, found by its name with the values GitHub adds.
        ("sandbox check part (unit)", 30, "e2e.yml: job image-check-parts has a timeout-minutes of 30"),
    ],
)
def test_the_acceptance_check_passes_at_the_limit_this_repos_workflow_file_has_and_fails_above_it(
    check: str, minutes: int, where: str
):
    assert _run(_minutes(check, minutes)).returncode == 0
    above = _run(_minutes(check, minutes + 1))
    assert above.returncode == 1 and where in above.stdout and f"Raise it to {minutes + 1} or more" in above.stdout


def test_the_acceptance_check_finds_a_reusable_workflows_job_and_says_to_add_a_limit_a_job_lacks(tmp_path: Path):
    flows = tmp_path / ".github" / "workflows"
    flows.mkdir(parents=True)
    (flows / "ci.yml").write_text("on: pull_request\njobs:\n  ci:\n    uses: ./.github/workflows/build.yml\n")
    (flows / "build.yml").write_text(
        "on: workflow_call\njobs:\n  build:\n    runs-on: ubuntu-24.04\n    timeout-minutes: 30\n"
        "    steps:\n      - run: make\n  lint:\n    name: lint the code\n    runs-on: ubuntu-24.04\n"
        "    steps:\n      - run: make lint\n"
    )

    assert _run(_minutes("ci / build", 30), tmp_path).returncode == 0
    lacking = _run(_minutes("ci / lint the code", 5), tmp_path)
    assert lacking.returncode == 1
    assert (
        lacking.stdout.strip() == ".github/workflows/build.yml: job lint has no timeout-minutes. Add one of 5 or more"
    )
    missing = _run(_minutes("nowhere", 5), tmp_path)
    assert missing.returncode == 1 and "no job in .github/workflows is named nowhere" in missing.stdout


def test_the_issue_names_each_check_how_many_wait_where_the_limit_is_and_commands_a_run_proves():
    checks = [check_limits.Check("console web app", 600, 480), check_limits.Check("lint", 300, 400)]

    body = check_limits.body(REPO, checks, 3)

    assert body.startswith(
        "These checks of o/r stop at a time limit that is too low. A pull request whose check stops there waits "
        "until the limit is raised. 3 wait now."
    )
    assert "every task" not in body
    assert issue_text.issue_paths(body) == [".github/workflows"]
    assert issue_text.acceptance_checks(body) == [check_limits.acceptance(c) for c in checks]
    assert all(issue_text.is_command(c) for c in issue_text.checks_as_written(body))
    assert "Each command finds the job that runs one check" in body.split("## Acceptance checks")[1]
    assert "'" not in check_limits.ACCEPTANCE, "the shell takes the program as one word"
    assert check_limits.filing_key(REPO, checks[:1]) == check_limits.check_key(REPO, checks[0])
    assert check_limits.filing_key("O/R", list(reversed(checks))) == check_limits.filing_key(REPO, checks)
