"""Each repo's health, as the console's Repos page reads it (planner/repo_health.py)."""

import asyncio
import uuid
from datetime import UTC, datetime, timedelta

import pytest
from psycopg.types.json import Jsonb

from meta_harness import db, kept
import meta_harness.planner.service  # noqa: F401 - loads the planner's modules in an order with no import cycle
from meta_harness.planner import repo_health, repos
from meta_harness import code_hosts
import checks_said

from .test_base_fix_host import LOST, ROOMY
from .test_planner import OPERATOR, migrated  # noqa: F401
from .test_planning import _feature
from .test_planning import world  # noqa: F401

# How a check that passed ends, as check_details says it: only a passing run gives a usual time (usual_seconds).
PASSED = checks_said.of("completed", "success")


@pytest.fixture
def named(monkeypatch):
    """Two repos no other test's goals name, one in the registry with a deploy check, and their usual check
    times. The page lists every open goal's repos, so the tests look only at these."""
    tag = uuid.uuid4().hex[:8]
    red, green = f"acme/red-{tag}", f"acme/green-{tag}"
    registry = {green.lower(): repos.Repo(green, "github", ["uv run pytest -q"], "deploy")}
    monkeypatch.setattr(repos, "registry", lambda: registry)
    monkeypatch.setattr(repos, "get", lambda name: registry.get(name.lower()) or repos.Repo(name, "github", []))

    async def check_details(repo, ref):
        return (
            [{"name": "tests", "seconds": 300, **PASSED}, {"name": "lint", "seconds": 20, **PASSED}]
            if repo == green
            else []
        )

    monkeypatch.setattr(code_hosts.GitHub, "check_details", staticmethod(check_details))
    yield red, green
    with db.connect(autocommit=True) as conn:
        conn.execute("DELETE FROM planner.base_fix WHERE repo = ANY(%s)", ([red.lower(), green.lower()],))
        conn.execute("DELETE FROM run_service.base_repair WHERE repo = ANY(%s)", ([red.lower(), green.lower()],))


def _health(client, *names: str) -> dict[str, dict]:
    found = client.get("/v1/repos/health", headers=OPERATOR).json()
    return {r["repo"]: r for r in found["repos"] if r["repo"] in names}


def _base(events, repo: str, goal: dict, passed: bool, command: str = "npm test", source: str = "") -> None:
    payload = {"repo": repo, "commit": "4c1e9d0", "command": command, "passed": passed, "goal_id": goal["id"]}
    events.emit("base_check_ran", {**payload, **({"source": source} if source else {})}, tags={"goal_id": goal["id"]})


def test_a_repo_says_how_its_base_stands_the_work_there_and_its_settings(world, named):  # noqa: F811
    client, events, _, tasks = world
    red, green = named
    goal = _feature(client, repos=[red], statement="Add CSV export")
    _base(events, red, goal, passed=False)
    _base(events, red, goal, passed=True, command="npm run lint")
    other = _feature(client, repos=[green], statement="Tidy the docs")
    _base(events, green, other, passed=True, command="uv run pytest -q", source="code_host")
    tasks.tasks["t-run"] = {
        "id": "t-run",
        "goal_id": goal["id"],
        "repo": red,
        "status": "running",
        "pr_url": "https://x/pull/1",
    }
    tasks.tasks["t-done"] = {
        "id": "t-done",
        "goal_id": goal["id"],
        "repo": red,
        "status": "closed",
        "pr_url": "https://x/pull/2",
    }

    found = _health(client, red, green)

    failing = found[red]
    assert failing["base"]["state"] == "failing" and failing["base"]["failing"] == ["npm test"]
    assert (failing["base"]["commit"], failing["base"]["found_by"]) == (
        "4c1e9d0",
        goal.get("title") or "Add CSV export",
    )
    assert (failing["registered"], failing["default_checks"], failing["deploy_check"]) == (False, [], "")
    assert [g["id"] for g in failing["goals"]] == [goal["id"]]
    assert (failing["tasks"], failing["pulls"]) == (1, 1), "a closed task is no longer work there"
    passing = found[green]
    assert passing["base"]["state"] == "passing"
    assert passing["base"]["checks"] == [{"command": "uv run pytest -q", "passed": True, "on": "code_host"}]
    assert (passing["registered"], passing["deploy_check"], passing["usual_seconds"]) == (True, "deploy", 300)
    # A failing base comes first, whatever the names.
    listed = [r["repo"] for r in client.get("/v1/repos/health", headers=OPERATOR).json()["repos"]]
    assert listed.index(red) < listed.index(green)


def test_a_repo_in_the_registry_with_no_goal_is_listed_as_not_checked_yet(world, named):  # noqa: F811
    client, _, _, _ = world
    _, green = named

    idle = _health(client, green)[green]

    assert idle["base"] is None and idle["goals"] == [] and idle["tasks"] == 0 and idle["live"] is None
    assert idle["default_checks"] == ["uv run pytest -q"]


def test_checks_rerun_by_chance_and_the_last_change_that_went_live_are_counted_for_their_repo(world, named):  # noqa: F811
    client, events, _, tasks = world
    _, green = named
    goal = _feature(client, repos=[green])
    tasks.tasks["t-1"] = {
        "id": "t-1",
        "goal_id": goal["id"],
        "repo": green,
        "status": "closed",
        "title": "Add the answer field",
    }
    now = datetime.now(UTC)
    rerun = {"remedy": "rerun_checks", "because": "tests, lint failed on 1a2b3c4"}
    events.emit("remedy_applied", rerun, task_id="t-1", time_utc=now.isoformat())
    events.emit(
        "remedy_applied", {**rerun, "because": "tests failed on 5d6e7f8"}, task_id="t-1", time_utc=now.isoformat()
    )
    events.emit("remedy_applied", rerun, task_id="t-1", time_utc=(now - timedelta(days=9)).isoformat())
    events.emit("remedy_applied", {"remedy": "stronger", "because": "tests failed on 0000000"}, task_id="t-1")
    # A re-run recorded since its checks are data (remedy_applied v2): counted by its names, whatever its words say.
    v2 = {"remedy": "rerun_checks", "because": "lint failed", "checks": ["lint"]}
    events.emit("remedy_applied", v2, task_id="t-1", time_utc=now.isoformat())
    events.emit(
        "merge_checks",
        {"state": "passed", "deploy_check": "deploy", "live": True},
        task_id="t-1",
        time_utc=now.isoformat(),
    )
    events.emit("merge_checks", {"state": "passed"}, task_id="t-1")

    found = _health(client, green)[green]

    assert found["reruns"] == [{"check": "lint", "times": 2}, {"check": "tests", "times": 2}], "the last seven days"
    assert (found["live"]["task_id"], found["live"]["title"], found["live"]["deploy_check"]) == (
        "t-1",
        "Add the answer field",
        "deploy",
    )


def test_a_failing_base_says_whether_its_fix_is_asked_about_or_under_way(world, named):  # noqa: F811
    import asyncio

    from meta_harness.planner import base_fix

    client, events, tracker, _ = world
    red, _ = named
    asking = client.get(f"/v1/goals/{_feature(client, repos=[red], autonomy='ask')['id']}", headers=OPERATOR).json()
    _base(events, red, asking, passed=False)
    asyncio.run(base_fix.look(asking, tracker, events, []))

    assert _health(client, red)[red]["fix"] == {
        "asked": True,
        "goal_id": asking["id"],
        "ref": "",
        "task_id": "",
        "open": True,
    }

    started = client.post(f"/v1/goals/{asking['id']}/base-fix", headers=OPERATOR).json()["started"]
    fix = _health(client, red)[red]["fix"]
    assert (fix["asked"], fix["ref"], fix["open"]) == (False, started[0], True)
    assert client.get("/v1/repos/health", headers=OPERATOR).json()["failing"] >= 1


def test_a_repo_that_names_no_deploy_job_shows_the_one_its_github_checks_name_as_a_deploy(world, named, monkeypatch):  # noqa: F811
    client, _, _, _ = world
    red, green = named

    async def check_details(repo, ref):
        if repo == red:
            return [
                {"name": "tests", "seconds": 300, **PASSED},
                {"name": "deploy to Google Cloud", "seconds": 240, **PASSED},
            ]
        return [{"name": "tests", "seconds": 300, **PASSED}]

    monkeypatch.setattr(code_hosts.GitHub, "check_details", staticmethod(check_details))
    _feature(client, repos=[red], statement="Add CSV export")

    found = _health(client, red, green)

    assert (found[red]["deploy_check"], found[red]["deploy_check_found"]) == ("deploy to Google Cloud", True)
    # A repo whose settings name its deploy job keeps it, and it was not found but set.
    assert (found[green]["deploy_check"], found[green]["deploy_check_found"]) == ("deploy", False)


def test_a_skipped_deploy_is_no_failed_one(world, named, monkeypatch):  # noqa: F811
    """A merge of documentation alone deploys nothing. It is no deploy that failed."""
    client, _, _, _ = world
    red, green = named

    async def check_details(repo, ref):
        deploy = {"name": "deploy to Google Cloud", "seconds": 0, **checks_said.of("completed", "skipped")}
        return [{"name": "tests", "seconds": 300, **checks_said.of("completed", "success")}, deploy]

    async def head_commit(repo):
        return {"sha": "8eab9b4c0ffee", "title": "docs: a spec"}

    monkeypatch.setattr(code_hosts.GitHub, "check_details", staticmethod(check_details))
    monkeypatch.setattr(code_hosts.GitHub, "head_commit", staticmethod(head_commit))
    _feature(client, repos=[red], statement="Add CSV export")

    assert _health(client, red, green)[red]["deployed"] is None


def test_the_last_deploy_is_read_from_the_default_branchs_checks_whoever_merged(world, named, monkeypatch):  # noqa: F811
    """No Muxxy task merged here, as when a person merges: the box still says what last deployed."""
    client, _, _, _ = world
    red, green = named

    async def check_details(repo, ref):
        deploy = {"name": "deploy to Google Cloud", "seconds": 240, **checks_said.of("completed", "success"),
                  "started_at": "2026-11-29T16:16:00Z", "completed_at": "2026-11-29T16:20:00Z", "url": "https://run/1"}  # fmt: skip
        return (
            [{"name": "tests", "seconds": 300, **checks_said.of("completed", "success")}, deploy] if repo == red else []
        )

    async def head_commit(repo):
        return {"sha": "8eab9b4c0ffee", "title": "fix/plain-text: every screen says what it shows (#773)"}

    monkeypatch.setattr(code_hosts.GitHub, "check_details", staticmethod(check_details))
    monkeypatch.setattr(code_hosts.GitHub, "head_commit", staticmethod(head_commit))
    _feature(client, repos=[red], statement="Add CSV export")

    found = _health(client, red, green)

    assert found[red]["deployed"] == {
        "check": "deploy to Google Cloud",
        "state": "passed",
        "at": "2026-11-29T16:20:00Z",
        "url": "https://run/1",
        "sha": "8eab9b4c0ffee",
        "title": "fix/plain-text: every screen says what it shows (#773)",
    }
    assert found[green]["deployed"] is None, "its deploy job did not run on the newest commit"


def test_a_deploy_that_stopped_is_no_failed_one(world, named, monkeypatch):  # noqa: F811
    """GitHub stopped the deploy at its time limit: it did not finish, and no step of it failed."""
    client, _, _, _ = world
    red, green = named
    limit = "The job has exceeded the maximum execution time of 10m0s"

    async def check_details(repo, ref):
        deploy = {"name": "deploy to Google Cloud", "seconds": 600, **checks_said.of("completed", "cancelled", [limit])}
        return [{"name": "tests", "seconds": 300, **checks_said.of("completed", "success")}, deploy]

    async def head_commit(repo):
        return {"sha": "8eab9b4c0ffee", "title": "a change"}

    async def ran_before_merging(repo, names, passed=False):
        # Its usual time comes from a run that passed before a merge, and none did.
        return []

    monkeypatch.setattr(code_hosts.GitHub, "check_details", staticmethod(check_details))
    monkeypatch.setattr(code_hosts.GitHub, "head_commit", staticmethod(head_commit))
    monkeypatch.setattr(code_hosts.GitHub, "ran_before_merging", staticmethod(ran_before_merging))
    _feature(client, repos=[red], statement="Add CSV export")

    assert _health(client, red, green)[red]["deployed"]["state"] == "stopped"


def test_a_running_deploy_is_found_by_name_and_shown_running(world, named, monkeypatch):  # noqa: F811
    """A running check has no duration yet. It is still the deploy job: the card asks for no name."""
    client, _, _, _ = world
    red, green = named

    async def check_details(repo, ref):
        deploy = {"name": "deploy to Google Cloud", "seconds": None, **checks_said.of("in_progress", None),
                  "started_at": "2026-12-02T23:45:00Z", "completed_at": None, "url": "https://run/2"}  # fmt: skip
        return (
            [{"name": "tests", "seconds": 300, **checks_said.of("completed", "success")}, deploy] if repo == red else []
        )

    async def head_commit(repo):
        return {"sha": "abc123", "title": "a change"}

    monkeypatch.setattr(code_hosts.GitHub, "check_details", staticmethod(check_details))
    monkeypatch.setattr(code_hosts.GitHub, "head_commit", staticmethod(head_commit))
    _feature(client, repos=[red], statement="Add CSV export")

    found = _health(client, red, green)

    assert (found[red]["deploy_check"], found[red]["deploy_check_found"]) == ("deploy to Google Cloud", True)
    assert (found[red]["deployed"]["state"], found[red]["deployed"]["check"]) == ("running", "deploy to Google Cloud")


def test_gather_looks_for_the_deploy_job_among_all_names_else_among_the_timed_checks(world, named):  # noqa: F811
    """A running deploy is in the names, not in the usual times. With no names, the timed checks are read."""
    client, _, tasks, events = world[0], world[1], world[3], world[1]
    red, _ = named
    _feature(client, repos=[red], statement="Add CSV export")
    key = red.lower()
    timed = {key: {"tests": 300}}
    row = lambda found: next(r for r in found if r["repo"] == red)  # noqa: E731

    running = row(repo_health.gather(tasks, events, timed, None, {key: ["tests", "deploy to Google Cloud"]}))
    assert (running["deploy_check"], running["deploy_check_found"]) == ("deploy to Google Cloud", True)

    timed_only = row(repo_health.gather(tasks, events, {key: {"tests": 300, "deploy prod": 90}}))
    assert (timed_only["deploy_check"], timed_only["deploy_check_found"]) == ("deploy prod", True)

    none = row(repo_health.gather(tasks, events, timed, None, {key: ["tests"]}))
    assert (none["deploy_check"], none["deploy_check_found"]) == ("", False)


def test_a_read_with_a_running_check_is_kept_briefly() -> None:
    """A deploy that has finished is not shown as running for the ten minutes a settled read is kept."""
    from meta_harness.planner import branch_checks

    settled = [{"name": "deploy", "status": "completed"}, {"name": "tests", "status": "completed"}]
    running = [{"name": "deploy", "status": "in_progress"}, {"name": "tests", "status": "completed"}]
    assert branch_checks.checks_kept_for(settled) == branch_checks.USUAL_CHECKS_SECONDS
    assert branch_checks.checks_kept_for(running) == branch_checks.RUNNING_CHECKS_SECONDS < 60


def _kept_world() -> None:
    """The kept answers start empty and the event stream counts as just read."""
    import time

    kept.reset()
    kept._heard = time.monotonic()


def test_an_unreachable_code_host_leaves_the_kept_answer_and_a_change_to_checks_builds_it_again(
    world,  # noqa: F811
    named,
    monkeypatch,
):
    client, _, _, _ = world
    red, green = named
    _kept_world()
    _feature(client, repos=[green], statement="Tidy the docs")
    reads = []
    gather = repo_health.gather

    def counting(*args, **kwargs):
        reads.append(1)
        return gather(*args, **kwargs)

    monkeypatch.setattr(repo_health, "gather", counting)
    first = _health(client, green)[green]
    assert first["usual_seconds"] == 300 and len(reads) == 1

    async def down(repo, ref):
        raise code_hosts.CodeHostError("unreachable")

    monkeypatch.setattr(code_hosts.GitHub, "check_details", staticmethod(down))
    assert _health(client, green)[green] == first and len(reads) == 1, "the page waits on nobody"

    kept.drop("repo")  # what an event that changes a repo's checks does
    again = _health(client, green)[green]
    assert len(reads) == 2, "the next read builds it again"
    assert again["usual_seconds"] == 300, "from the checks read before, with the host unreachable"
    kept.reset()


async def test_the_renew_pass_replaces_a_repos_check_times_and_a_failed_read_leaves_them(
    world,  # noqa: F811
    named,
    monkeypatch,
):
    from meta_harness.work import Work

    client, _, _, _ = world
    _, green = named
    _kept_world()
    _feature(client, repos=[green], statement="Tidy the docs")
    assert _health(client, green)[green]["usual_seconds"] == 300

    async def renew() -> None:
        # The pass runs as the deployment's own work (passes.every), and each turn reads the code host again.
        kept.drop("repo")
        with Work.for_deployment("repo health").run():
            await client.app.state.renew_repo_health()

    async def slower(repo, ref):
        return [{"name": "tests", "seconds": 420, **PASSED}] if repo == green else []

    monkeypatch.setattr(code_hosts.GitHub, "check_details", staticmethod(slower))
    await renew()
    assert _health(client, green)[green]["usual_seconds"] == 420, "the new times replace the old"

    async def broken(repo, ref):
        raise RuntimeError("the code host's answer could not be read")

    monkeypatch.setattr(code_hosts.GitHub, "check_details", staticmethod(broken))
    await renew()
    assert _health(client, green)[green]["usual_seconds"] == 420, "a failed read leaves them in place"

    async def none(repo, ref):
        return []

    monkeypatch.setattr(code_hosts.GitHub, "check_details", staticmethod(none))
    await renew()
    assert _health(client, green)[green]["usual_seconds"] == 420, "and so does a read that finds no checks"
    kept.reset()


def test_an_answer_kept_for_an_admin_is_not_served_to_a_user(named, monkeypatch):
    import time

    from fastapi.testclient import TestClient

    from meta_harness.planner.service import create_app

    from .test_planner import Events, FakeTasks, _no_title
    from .test_planning import WritingTracker

    app = create_app(
        Events(), WritingTracker(), FakeTasks(), operator_keys={}, service_keys={"edge-key": "edge"},
        sweep_seconds=0, titler=_no_title,
    )  # fmt: skip
    kept.reset()
    kept._heard = time.monotonic()
    reads = []
    gather = repo_health.gather

    def counting(*args, **kwargs):
        reads.append(1)
        return gather(*args, **kwargs)

    monkeypatch.setattr(repo_health, "gather", counting)

    def ask(who: str, role: str) -> None:
        headers = {"Authorization": "Bearer edge-key", "X-MH-Actor": who, "X-MH-Role": role}
        assert client.get("/v1/repos/health", headers=headers).status_code == 200

    with TestClient(app) as client:
        ask("root@example.com", "admin")
        ask("root@example.com", "admin")
        assert len(reads) == 1
        ask("ana@example.com", "user")
        assert len(reads) == 2, "the admin's answer is not served to a user"
        ask("ana@example.com", "user")
        assert len(reads) == 2
    kept.reset()


def test_a_repos_checks_and_last_deploy_show_only_to_a_caller_whose_access_reaches_it(named, monkeypatch):
    """The code host is read once for every caller. A user whose own GitHub access does not reach a registry repo
    once saw its check names, check times and last deploy all the same."""
    import time

    from fastapi.testclient import TestClient

    from meta_harness import acting, github_user
    from meta_harness.planner import reach
    from meta_harness.planner.service import create_app

    from .test_planner import Events, FakeTasks, _no_title
    from .test_planning import WritingTracker

    _, green = named
    # A registry entry that names no deploy job: the one shown is found among the code host's check names.
    registry = {green.lower(): repos.Repo(green, "github", ["uv run pytest -q"])}
    monkeypatch.setattr(repos, "registry", lambda: registry)
    monkeypatch.setattr(repos, "get", lambda name: registry.get(name.lower()) or repos.Repo(name, "github", []))
    read: list[str] = []

    async def check_details(repo, ref):
        read.append(repo)
        if repo != green:
            return []
        deploy = {"name": "deploy to Google Cloud", "seconds": 240, **checks_said.of("completed", "success"),
                  "started_at": "2026-11-29T16:16:00Z", "completed_at": "2026-11-29T16:20:00Z", "url": "https://run/1"}  # fmt: skip
        return [{"name": "tests", "seconds": 300, **checks_said.of("completed", "success")}, deploy]

    async def head_commit(repo):
        return {"sha": "8eab9b4c0ffee", "title": "a change"}

    async def offered(who, transport=None):
        # Bo's and Cy's accounts can read the repo. Ana's reaches only her own.
        theirs = [{"name": "ana/her-own", "access": "write"}]
        return {"repos": theirs if who.startswith("ana@") else [*theirs, {"name": green, "access": "read"}]}

    monkeypatch.setattr(code_hosts.GitHub, "check_details", staticmethod(check_details))
    monkeypatch.setattr(code_hosts.GitHub, "head_commit", staticmethod(head_commit))
    monkeypatch.setattr(github_user, "settings", lambda: object())
    # Cy's connection is broken: GitHub refused his token, so his own access reaches nothing now.
    monkeypatch.setattr(acting, "connected", lambda who: not who.startswith("cy@"))
    monkeypatch.setattr(reach, "offered", offered)
    app = create_app(
        Events(), WritingTracker(), FakeTasks(), operator_keys={}, service_keys={"edge-key": "edge"},
        sweep_seconds=0, titler=_no_title,
    )  # fmt: skip
    kept.reset()
    kept._heard = time.monotonic()

    def row(who: str, role: str) -> dict:
        headers = {"Authorization": "Bearer edge-key", "X-MH-Actor": who, "X-MH-Role": role}
        found = client.get("/v1/repos/health", headers=headers)
        assert found.status_code == 200
        return next(r for r in found.json()["repos"] if r["repo"] == green)

    with TestClient(app) as client:
        ana = row("ana@example.com", "user")
        assert green not in read, "the code host is not read for a caller it shows nothing to"
        shown = (ana["usual_seconds"], ana["deploy_check"], ana["deploy_check_found"], ana["deployed"])
        assert shown == (None, "", False, None)
        # What Muxxy itself holds of the repo still shows.
        assert (ana["registered"], ana["default_checks"]) == (True, ["uv run pytest -q"])

        admin = row("root@example.com", "admin")
        shown = (admin["usual_seconds"], admin["deploy_check"], admin["deploy_check_found"])
        assert shown == (300, "deploy to Google Cloud", True)
        assert admin["deployed"]["sha"] == "8eab9b4c0ffee"
        assert read.count(green) == 1

        bo = row("bo@example.com", "user")
        assert (bo["usual_seconds"], bo["deploy_check"], bo["deployed"]) == (
            300,
            "deploy to Google Cloud",
            admin["deployed"],
        )
        assert read.count(green) == 1, "one read of the code host serves every caller it may show"

        cy = row("cy@example.com", "user")
        assert (cy["usual_seconds"], cy["deploy_check"], cy["deployed"]) == (None, "", None)

        # With no GitHub sign-in set up, users read the registry through the GitHub App, so they see it all.
        monkeypatch.setattr(github_user, "settings", lambda: None)
        kept.drop("repo")
        assert row("ana@example.com", "user")["usual_seconds"] == 300
    kept.reset()


# What the default branch's repair keeps of checks that did not pass (base_repair._evidence): a failure of the code, a
# stop on a lost runner that a person is asked about, a stop at a time limit that is too low, and a stop at a time
# limit of four times the usual time, which the code most likely makes hang.
FAILED = {"name": "tests", "output": "boom", "url": "", "whose": "work", "next": "fix_run", "cause": ""}
LOST_E2E = {"name": "e2e", "output": "", "url": "", **LOST}
LOW = {
    **LOST_E2E,
    "name": "console",
    "whose": "setting",
    "next": "limit_too_low",
    "cause": "check_limit_low",
    "stop": "time_limit",
    "reason": "",
    "limit_seconds": 600,
    "usual_seconds": 500,
}
HANG = {"name": "e2e", "output": "", "url": "", **ROOMY}


def _kept(*checks: dict) -> dict:
    """The repair row of a default branch whose checks did not pass, as base_repair.current reads it."""
    return {"state": "failed", "commit_sha": "c1", "goal_id": "", "checks": list(checks)}


def test_a_default_branch_whose_checks_all_stopped_is_not_failing_and_lists_them_as_stopped():
    base = repo_health._with_host(None, _kept(LOST_E2E, LOW))

    assert (base["state"], base["failing"]) == ("stopped", [])
    assert base["stopped"] == [
        {"command": "e2e", "said": "Stopped before finishing: the runner lost communication with the server."},
        {"command": "console", "said": "Stopped at its 10-minute time limit."},
    ]


def test_a_failure_beside_a_stop_fails_the_default_branch_and_each_is_listed_apart():
    sandbox = {"checks": [], "failing": ["npm test"], "stopped": [], "goal_id": "g-1", "state": "failing"}

    base = repo_health._with_host(sandbox, _kept(FAILED, LOST_E2E))

    assert (base["state"], base["failing"]) == ("failing", ["npm test", "tests"])
    assert [check["command"] for check in base["stopped"]] == ["e2e"]
    assert [check["command"] for check in base["checks"]] == ["tests", "e2e"], "each check is still listed"


def test_a_stop_the_code_makes_and_a_row_kept_before_stops_were_told_apart_read_as_failing():
    """A check that stopped at a roomy time limit is the code's to fix, as the needs list says (base_said). A row kept
    before what of_check said was kept reads as the failure it was then (base_repair.for_fix_run)."""
    hang = repo_health._with_host(None, _kept(HANG))
    old = repo_health._with_host(None, _kept({"name": "tests", "output": "boom", "url": ""}))

    assert (hang["state"], hang["failing"], hang["stopped"]) == ("failing", ["e2e"], [])
    assert (old["state"], old["failing"], old["stopped"]) == ("failing", ["tests"], [])


def _repair(repo: str, goal: dict, *checks: dict) -> None:
    """The default branch's repair row: its checks did not pass on its newest commit after Muxxy ran them again."""
    with db.connect(autocommit=True) as conn:
        conn.execute(
            "INSERT INTO run_service.base_repair (repo, commit_sha, base, state, checks, goal_id, looked_at) "
            "VALUES (%s, 'c1', 'main', 'failed', %s, %s, clock_timestamp())",
            (repo.lower(), Jsonb(list(checks)), goal["id"]),
        )


@pytest.mark.parametrize(
    ("checks", "failing", "stopped", "said"),
    [
        (
            (FAILED, LOST_E2E),
            ["tests"],
            ["e2e"],
            "fails 1 GitHub check (tests), and rerunning did not help. E2e stopped",
        ),
        ((LOST_E2E,), [], ["e2e"], "default branch, e2e stopped twice before it finished"),
    ],
)
def test_the_needs_list_and_the_repos_page_read_one_rule_for_which_checks_failed_and_which_stopped(
    world,  # noqa: F811
    named,
    monkeypatch,
    checks,
    failing,
    stopped,
    said,
):
    from meta_harness.planner import actions, base_fix
    from meta_harness.run_service import base_repair

    client, events, tracker, tasks = world
    red, _ = named
    goal = client.get(f"/v1/goals/{_feature(client, repos=[red], autonomy='ask')['id']}", headers=OPERATOR).json()
    before = client.get("/v1/repos/health", headers=OPERATOR).json()["failing"]
    _repair(red, goal, *checks)
    kept.drop("repo")  # what an event that changes a repo's base does
    asked = []
    split = base_repair.failed_and_stopped

    def told(found: list[dict]) -> tuple[list[dict], list[dict]]:
        asked.append([str(check.get("command") or check.get("name")) for check in found])
        return split(found)

    monkeypatch.setattr(base_repair, "failed_and_stopped", told)

    asyncio.run(base_fix.look(goal, tracker, events, [], tasks))
    [need] = actions.for_bases(base_fix.needs_asking(goal))
    found = client.get("/v1/repos/health", headers=OPERATOR).json()
    [repo] = [r for r in found["repos"] if r["repo"] == red]

    names = [check["name"] for check in checks]
    assert asked == [names, names], "the needs list and the Repos page each ask the one rule of the same checks"
    assert said in need["what"]
    assert (repo["base"]["failing"], [check["command"] for check in repo["base"]["stopped"]]) == (failing, stopped)
    assert repo["base"]["state"] == ("failing" if failing else "stopped")
    assert found["failing"] == before + (1 if failing else 0), (
        "a default branch whose checks only stopped is not counted"
    )
    assert (repo["fix"] is None) == (not failing), "only a failure is offered a fix"
