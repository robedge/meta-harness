"""Rules Muxxy learns about a repo and writes into its AGENTS.md (planner/lessons.py, docs/technical-design.md, "Repository guidance")."""

import uuid
from datetime import UTC, datetime, timedelta
from typing import Any

from types import SimpleNamespace

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from meta_harness import code_hosts, db, migrations, work
from meta_harness.config import skills
from meta_harness.planner import lessons, lessons_api
from meta_harness.planner import store as planner_store
from meta_harness.run_service import guidance

NOW = datetime(2026, 12, 6, 18, 0, tzinfo=UTC)


@pytest.fixture
def database():
    try:
        with db.connect() as conn:
            migrations.apply(conn)
    except Exception as err:  # noqa: BLE001 - no Postgres: these tests skip
        pytest.skip(f"no Postgres at {db.database_url()}: {err}")


@pytest.fixture
def repo(database) -> str:
    return f"o/r-{uuid.uuid4().hex[:8]}"


@pytest.fixture
def goal_id(database, repo) -> str:
    with db.connect(autocommit=True) as conn:
        made = planner_store.create(conn, "dave", planner_store.NewGoal(statement="x", repos=[repo], label=None))
    return made["id"]


class Events:
    """The event service's read: by type and by task, as the real one filters."""

    def __init__(self, events: list[dict[str, Any]]) -> None:
        self.events = events

    def read(self, position: int, limit: int, **filters: str) -> dict:
        types = filters["event_type"].split(",")
        found = [
            e
            for e in self.events
            if e["position"] > position
            and e["event_type"] in types
            and filters.get("task_id", e["task_id"]) == e["task_id"]
        ]
        return {"events": found[:limit]}


def _rounds(task_id: str, start: int, *bodies: str, outcome: str = "fixed") -> list[dict]:
    """A task's review rounds, one finding each, every finding judged by the next round."""
    made: list[dict] = []
    for n, body in enumerate(bodies, 1):
        at = start + 10 * n
        made += [
            {
                "position": at,
                "task_id": task_id,
                "event_type": "review_submitted",
                "payload": {"verdict": "changes", "findings": [{"path": "src/a.py", "body": body}]},
            },
            {
                "position": at + 1,
                "task_id": task_id,
                "event_type": "pull_request_reviewed",
                "payload": {"round": n, "verdict": "changes"},
            },
            {
                "position": at + 2,
                "task_id": task_id,
                "event_type": "finding_resolved",
                "payload": {"round": n, "finding": 1, "outcome": outcome, "judged_in": n + 1},
            },
        ]
    return made


class NoHost:
    """A code host with no checks to read."""

    async def check_runs(self, repo: str, sha: str) -> list:
        return []

    async def failed_job_log(self, repo: str, run_id: int, check: str) -> str:
        return ""


class Tasks:
    def __init__(self, tasks: dict[str, dict]) -> None:
        self.tasks = tasks

    def get(self, task_id: str) -> dict:
        return self.tasks.get(task_id, {})


class Model:
    """The lessons model: answers in turn, keeping each prompt it was sent and who paid."""

    def __init__(self, *answers: dict) -> None:
        self.answers = list(answers)
        self.prompts: list[str] = []
        self.payers: list[Any] = []

    async def __call__(self, asking: work.Work, system: str, prompt: str, schema: dict) -> dict:
        self.prompts.append(prompt.text)
        self.payers.append(asking)
        return self.answers.pop(0)


def _rules(repo: str, origin: str = "learned") -> list[tuple]:
    with db.connect() as conn:
        return conn.execute(
            "SELECT text, status, events, tasks, proposed_task FROM planner.repo_rule WHERE repo = %s AND origin = %s "
            "ORDER BY id",
            (repo, origin),
        ).fetchall()


def _set_status(repo: str, status: str, proposed_task: str | None = None) -> None:
    with db.connect(autocommit=True) as conn:
        conn.execute(
            "UPDATE planner.repo_rule SET status = %s, proposed_task = %s WHERE repo = %s",
            (status, proposed_task, repo),
        )


@pytest.mark.db
async def test_a_rule_seen_in_three_events_across_two_tasks_waits_for_the_next_coding_run(repo, goal_id):
    lessons.seen(repo, "", "")
    events = Events(_rounds("t-1", 0, "unformatted") + _rounds("t-2", 100, "run ruff", "format"))
    tasks = Tasks({t: {"repo": repo, "goal_id": goal_id} for t in ("t-1", "t-2")})
    model = Model({"supports": [], "new": [{"text": "Run `ruff format` before finishing.", "items": [1, 2, 3, 9]}]})

    await lessons.learn(events, tasks, NoHost(), model, now=NOW)

    assert _rules(repo) == [("Run `ruff format` before finishing.", "rule", 3, ["t-1", "t-2"], None)]
    assert "unformatted" in model.prompts[0], "the evidence is sent as data"
    waiting = [r["text"] for r in lessons.seen(repo, "b1", "# Rules")]
    standard = {words for _, words in skills.standard_rules()}
    assert [text for text in waiting if text not in standard] == ["Run `ruff format` before finishing."]
    # Learned once a day: a second pass the same day reads nothing.
    await lessons.learn(events, tasks, NoHost(), Model(), now=NOW + timedelta(hours=1))


@pytest.mark.db
async def test_one_tasks_quirk_stays_a_candidate_and_new_evidence_counts_under_it(repo, goal_id):
    lessons.seen(repo, "", "")
    tasks = Tasks({t: {"repo": repo, "goal_id": goal_id} for t in ("t-1", "t-2")})
    first = Model({"supports": [], "new": [{"text": "Keep routes thin.", "items": [1]}]})
    second_items = Events(_rounds("t-2", 0, "fat route", "fat again") + _rounds("t-1", 100, "x"))
    await lessons.learn(
        Events(_rounds("t-1", 0, "fat route") + _rounds("t-2", 100, "y")), tasks, NoHost(), first, now=NOW
    )
    assert _rules(repo)[0][1:3] == ("candidate", 1)

    second = Model({"supports": [{"id": _ids(repo)[0], "items": [1, 2]}], "new": []})
    await lessons.learn(second_items, tasks, NoHost(), second, now=NOW + timedelta(days=2))

    assert _rules(repo)[0][1:4] == ("rule", 3, ["t-1", "t-2"])


def _ids(repo: str) -> list[int]:
    with db.connect() as conn:
        return [
            row[0]
            for row in conn.execute(
                "SELECT id FROM planner.repo_rule WHERE repo = %s AND origin = 'learned' ORDER BY id", (repo,)
            )
        ]


@pytest.mark.db
async def test_a_removed_rule_is_never_learned_again(repo, goal_id):
    lessons.seen(repo, "", "")
    with db.connect(autocommit=True) as conn:
        conn.execute("INSERT INTO planner.repo_rule (repo, text, status) VALUES (%s, 'Use tabs.', 'removed')", (repo,))
    tasks = Tasks({t: {"repo": repo, "goal_id": goal_id} for t in ("t-1", "t-2")})
    model = Model({"supports": [], "new": [{"text": "use tabs.", "items": [1, 2]}]})
    await lessons.learn(
        Events(_rounds("t-1", 0, "tabs") + _rounds("t-2", 100, "tabs")), tasks, NoHost(), model, now=NOW
    )

    assert _rules(repo) == [("Use tabs.", "removed", 0, [], None)]
    assert "Use tabs." in model.prompts[0].split("Removed by a person")[1], "the model is told it was removed"


def test_the_evidence_is_what_was_judged_fixed_dismissed_repaired_or_said():
    history = (
        _rounds("t-1", 0, "use the logger")
        + _rounds("t-2", 100, "never mind", outcome="not_fixed")
        + _rounds("t-3", 200, "rename it")
        + [
            {
                "position": 250,
                "task_id": "t-3",
                "event_type": "finding_dismissed",
                "payload": {"round": 1, "finding": 1, "reason": "we like the name"},
            },
            {
                "position": 300,
                "task_id": "t-4",
                "event_type": "pull_request_checks",
                "payload": {"state": "failed", "failed": ["lint"]},
            },
            {"position": 301, "task_id": "t-4", "event_type": "pull_request_checks", "payload": {"state": "passed"}},
            {
                "position": 400,
                "task_id": "t-5",
                "event_type": "operator_message",
                "payload": {"text": "keep the old API"},
            },
        ]
    )
    found = lessons._evidence(Events(history), NOW)
    assert [(i["task_id"], i["kind"].split(":")[0], i["text"]) for i in found] == [
        ("t-1", "a review finding the next round judged fixed", "src/a.py: use the logger"),
        ("t-3", "a review finding a person dismissed", "src/a.py: rename it (why: we like the name)"),
        ("t-4", "a check that failed, then passed after a fix run", "lint"),
        ("t-5", "a person's message to the running task", "keep the old API"),
    ]


def test_a_check_that_stopped_then_passed_is_no_repaired_check():
    """A check GitHub stopped, at its time limit or by a cancel, that passed when it ran again was never fixed by a
    fix run: it teaches no rule. A failure beside such a stop still does."""
    stopped = {"state": "stopped", "failed": [], "stopped": [{"name": "web", "stop": "time_limit"}]}
    history = [
        {"position": 1, "task_id": "t-1", "event_type": "pull_request_checks", "payload": stopped},
        {"position": 2, "task_id": "t-1", "event_type": "pull_request_checks", "payload": {"state": "passed"}},
        {
            "position": 3,
            "task_id": "t-2",
            "event_type": "pull_request_checks",
            "payload": {**stopped, "state": "failed", "failed": ["lint"]},
        },
        {"position": 4, "task_id": "t-2", "event_type": "pull_request_checks", "payload": {"state": "passed"}},
    ]
    found = lessons._evidence(Events(history), NOW)
    assert [(i["task_id"], i["text"]) for i in found] == [("t-2", "lint")]


@pytest.mark.db
def test_a_waiting_rule_is_proposed_with_one_task_only(repo):
    with db.connect(autocommit=True) as conn:
        conn.execute(
            "INSERT INTO planner.repo_rule (repo, text, status) VALUES (%s, 'Run make check.', 'rule')", (repo,)
        )
    waiting = lessons.seen(repo, "b1", "# Rules")
    taken = lessons.take(repo, "t-9", [r["id"] for r in waiting])
    assert [r["text"] for r in taken if r["origin"] == "learned"] == ["Run make check."]
    assert lessons.take(repo, "t-10", [r["id"] for r in waiting]) == [], "another task does not take it too"
    assert (_rules(repo)[0][1], _rules(repo)[0][4]) == ("proposed", "t-9")
    assert lessons.seen(repo, "b1", "# Rules") == []


@pytest.mark.db
async def test_the_file_decides_kept_and_removed(repo, goal_id):
    with db.connect(autocommit=True) as conn:
        for text in ("Run make check.", "Never edit VERSION."):
            conn.execute(
                "INSERT INTO planner.repo_rule (repo, text, status, proposed_task, goal_id) "
                "VALUES (%s, %s, 'proposed', 't-9', %s)",
                (repo, text, goal_id),
            )
    merged_at = (datetime.now(UTC) - timedelta(minutes=5)).isoformat()
    tasks = Tasks({"t-9": {"status": "closed", "updated_at": merged_at}})
    lessons.seen(repo, "b2", "- Always run `make check` first.")
    ids = _ids(repo)
    asked: list[str] = []

    async def model(asking: work.Work, system: str, prompt: str, schema: dict) -> dict:
        # The pass checks every repo in the database; this test's file is the one that says a rule.
        asked.append(prompt.text)
        return {"said": [ids[0]] if "Always run `make check` first." in prompt.text else []}

    await lessons.check_kept(tasks, model)

    assert [r[:2] for r in _rules(repo)] == [("Run make check.", "kept"), ("Never edit VERSION.", "rule")]
    ours = [prompt for prompt in asked if "Always run `make check` first." in prompt]
    assert len(ours) == 1
    await lessons.check_kept(tasks, model)
    assert len([prompt for prompt in asked if "Always run `make check` first." in prompt]) == 1, "unchanged: no call"


def _misses(repo: str) -> list[int]:
    with db.connect() as conn:
        rows = conn.execute(
            "SELECT misses FROM planner.repo_rule WHERE repo = %s AND origin = 'learned' ORDER BY id", (repo,)
        ).fetchall()
    return [r[0] for r in rows]


@pytest.mark.db
async def test_a_rule_a_merged_pull_request_lacks_waits_and_is_removed_at_the_second_miss(repo, goal_id):
    with db.connect(autocommit=True) as conn:
        conn.execute(
            "INSERT INTO planner.repo_rule (repo, text, status, proposed_task, goal_id) "
            "VALUES (%s, 'Run make check.', 'proposed', 't-9', %s)",
            (repo, goal_id),
        )
    merged_at = (datetime.now(UTC) - timedelta(minutes=5)).isoformat()
    tasks = Tasks(
        {"t-9": {"status": "closed", "updated_at": merged_at}, "t-10": {"status": "closed", "updated_at": merged_at}}
    )
    lessons.seen(repo, "b2", "# Rules")
    await lessons.check_kept(tasks, Model({"said": []}))
    assert _rules(repo)[0][1::3] == ("rule", None), "it waits for the next coding run"
    assert _misses(repo) == [1]
    waiting = [r["id"] for r in lessons.seen(repo, "b3", "# Rules") if r["id"] in _ids(repo)]
    assert lessons.take(repo, "t-10", waiting)[0]["text"] == "Run make check.", "the next run is asked again"
    lessons.seen(repo, "b4", "# Rules")
    await lessons.check_kept(tasks, Model({"said": []}))
    assert _rules(repo)[0][1] == "removed"
    assert _misses(repo) == [2]


@pytest.mark.db
async def test_a_rule_a_merged_pull_request_has_is_kept_and_its_misses_reset(repo, goal_id):
    with db.connect(autocommit=True) as conn:
        conn.execute(
            "INSERT INTO planner.repo_rule (repo, text, status, proposed_task, goal_id, misses) "
            "VALUES (%s, 'Run make check.', 'proposed', 't-9', %s, 1)",
            (repo, goal_id),
        )
    merged_at = (datetime.now(UTC) - timedelta(minutes=5)).isoformat()
    lessons.seen(repo, "b2", "- Run make check.")
    ids = _ids(repo)

    async def model(asking: work.Work, system: str, prompt: str, schema: dict) -> dict:
        return {"said": [ids[0]] if "- Run make check." in prompt.text else []}

    await lessons.check_kept(Tasks({"t-9": {"status": "closed", "updated_at": merged_at}}), model)
    assert _rules(repo)[0][1] == "kept"
    assert _misses(repo) == [0]


@pytest.mark.db
async def test_a_kept_rule_that_leaves_the_file_is_removed(repo, goal_id):
    with db.connect(autocommit=True) as conn:
        conn.execute(
            "INSERT INTO planner.repo_rule (repo, text, status, goal_id) VALUES (%s, 'Run make check.', 'kept', %s)",
            (repo, goal_id),
        )
    lessons.seen(repo, "b2", "# Rules")
    await lessons.check_kept(Tasks({}), Model({"said": []}))
    assert _rules(repo)[0][1] == "removed"


@pytest.mark.db
async def test_the_goal_of_the_task_that_added_the_standard_rules_pays_to_check_them(repo, goal_id):
    waiting = lessons.seen(repo, "b1", "", "t-9")
    lessons.take(repo, "t-9", [r["id"] for r in waiting])
    merged_at = (datetime.now(UTC) - timedelta(minutes=5)).isoformat()
    tasks = Tasks({"t-9": {"status": "closed", "updated_at": merged_at, "goal_id": goal_id}})
    lessons.seen(repo, "b2", f"# The rules of {repo}")
    payers: list[work.Work] = []

    async def model(asking: work.Work, system: str, prompt: str, schema: dict) -> dict:
        if f"# The rules of {repo}" not in prompt.text:
            return {"said": []}
        payers.append(asking)
        return {"said": [r["id"] for r in waiting]}

    await lessons.check_kept(tasks, model)
    lessons.seen(repo, "b3", f"# The rules of {repo}, changed")
    await lessons.check_kept(tasks, model)

    with db.connect() as conn:
        goal = planner_store.get(conn, goal_id)
    assert payers == [work.Work.for_goal(goal)] * 2, (
        "the merge's check and a later one, both paid by the goal of the task that added the rules"
    )


@pytest.mark.db
async def test_rules_wait_for_a_read_of_the_file_after_their_task_merged(repo, goal_id):
    lessons.seen(repo, "b1", "# Old")
    with db.connect(autocommit=True) as conn:
        conn.execute(
            "INSERT INTO planner.repo_rule (repo, text, status, proposed_task, goal_id) "
            "VALUES (%s, 'Run make check.', 'proposed', 't-9', %s)",
            (repo, goal_id),
        )
    later = (datetime.now(UTC) + timedelta(minutes=5)).isoformat()
    await lessons.check_kept(Tasks({"t-9": {"status": "closed", "updated_at": later}}), Model())
    assert _rules(repo)[0][1] == "proposed", "the copy was read before the merge, so nothing is judged"


@pytest.mark.db
async def test_a_task_that_ends_without_merging_gives_its_rules_back(repo):
    with db.connect(autocommit=True) as conn:
        conn.execute(
            "INSERT INTO planner.repo_rule (repo, text, status, proposed_task) VALUES (%s, 'x', 'proposed', 't-9')",
            (repo,),
        )
    lessons.seen(repo, "b1", "")
    await lessons.check_kept(Tasks({"t-9": {"status": "canceled"}}), Model())
    assert _rules(repo)[0][1::3] == ("rule", None)


@pytest.mark.db
def test_the_run_service_routes_see_and_take(repo):
    with db.connect(autocommit=True) as conn:
        conn.execute(
            "INSERT INTO planner.repo_rule (repo, text, status) VALUES (%s, 'Run make check.', 'rule')", (repo,)
        )
    app = FastAPI()
    lessons_api.register(app, lambda: "the run service")
    client = TestClient(app)
    waiting = client.post("/v1/repo-guidance/seen", json={"repo": repo, "blob": "b", "text": "t"}).json()["rules"]
    taken = client.post("/v1/repo-guidance/take", json={"repo": repo, "task_id": "t-1", "ids": [waiting[0]["id"]]})
    assert taken.json()["rules"] == [{**waiting[0], "tasks": [], "origin": "learned"}]


def test_a_coding_run_is_asked_to_add_the_rules_and_list_them():
    asked = guidance.write_ask(False, ["Run make check."])
    assert asked.startswith("--- rules to add to the repository's AGENTS.md ---")
    assert "- Run make check." in asked and "each with the tasks it came from" in asked
    both = guidance.write_ask(True, ["Run make check."])
    assert "Add a short AGENTS.md" in both and "- Run make check." in both
    assert both.count("--- end of the repository's guidance ---") == 1
    assert guidance.write_ask(True, []) == guidance.add()
    assert guidance.write_ask(False, []) == ""


def test_a_coding_run_is_asked_to_add_the_standard_rules_the_file_lacks():
    asked = guidance.write_ask(False, ["Run make check. (from t-1)"], ["Do the whole task and nothing more."])

    assert "Muxxy's rules for design and scope" in asked and "- Do the whole task and nothing more." in asked
    assert "Leave out a rule the file's own rules contradict" in asked
    assert asked.index("Muxxy's rules") < asked.index("each with the tasks it came from") < asked.index("make check")
    new_file = guidance.write_ask(True, [], ["Do the whole task and nothing more."])
    assert "Add a short AGENTS.md" in new_file and "- Do the whole task and nothing more." in new_file
    assert new_file.count("--- end of the repository's guidance ---") == 1


def test_the_settings_name_a_model():
    lessons.check_settings()


@pytest.mark.db
def test_a_repo_is_offered_each_standard_rule_once_and_the_taking_task_is_given_them_on_each_run(repo):
    standard = [words for _, words in skills.standard_rules()]

    waiting = lessons.seen(repo, "b1", "", "t-1")

    assert [r["text"] for r in waiting] == standard, "every standard rule waits, as rules.md says it"
    assert lessons.seen(repo, "b1", "", "t-1") == waiting, "a second coding run is offered the same rules, not copies"
    taken = lessons.take(repo, "t-1", [r["id"] for r in waiting])
    assert [(r["text"], r["origin"], r["tasks"]) for r in taken] == [(text, "standard", []) for text in standard]
    assert lessons.seen(repo, "b2", "", "t-2") == [], "another task is not given rules one task took"
    again = lessons.seen(repo, "b2", "", "t-1")
    assert again == waiting, "a later run of the taking task, which may start again from the base, is given them"
    assert lessons.take(repo, "t-1", [r["id"] for r in again]) == taken
    assert lessons.take(repo, "t-2", [r["id"] for r in again]) == [], "nor can another task take them"


@pytest.mark.db
def test_a_reworded_standard_rule_is_the_same_rule_and_one_a_person_took_out_never_comes_back(repo, monkeypatch):
    first = [("whole-task", "Do the whole task."), ("no-extras", "Add no extras."), ("dropped", "A rule dropped.")]
    monkeypatch.setattr(skills, "standard_rules", lambda: first)
    ids = {r["text"]: r["id"] for r in lessons.seen(repo, "b1", "")}
    lessons.take(repo, "t-1", [ids["Do the whole task."]])
    with db.connect(autocommit=True) as conn:
        conn.execute("UPDATE planner.repo_rule SET status = 'removed' WHERE id = %s", (ids["Do the whole task."],))
    reworded = [("whole-task", "Do the whole task, and nothing more."), ("no-extras", "Add nothing extra.")]
    monkeypatch.setattr(skills, "standard_rules", lambda: reworded)

    waiting = lessons.seen(repo, "b2", "")

    assert [r["text"] for r in waiting] == ["Add nothing extra."], (
        "a waiting rule takes its new words, a removed one stays removed, and one rules.md dropped is not offered"
    )
    assert _rules(repo, "standard")[0][:2] == ("Do the whole task.", "removed")


def test_the_rules_file_is_the_standard_rules():
    standard = skills.standard_rules()
    text = (skills.skills_dir() / skills.RULES_SKILL / skills.RULES_FILE).read_text(encoding="utf-8")
    keys, rules = [key for key, _ in standard], [words for _, words in standard]

    assert len(standard) == len(set(keys)) == len(set(rules)) == text.count("\n- "), "one rule per line, none twice"
    assert not any("<!--" in rule for rule in rules), "a rule's key is not part of its words"
    assert any("Never copy or extend a weak pattern" in rule for rule in rules)
    assert any("Do the whole task and nothing more" in rule for rule in rules)


@pytest.mark.parametrize(
    ("line", "said"),
    [("- Do the whole task.", "a rule with no key"), ("- One. <!-- a -->\n- Two. <!-- a -->", "names two rules")],
)
def test_a_rules_file_with_a_rule_that_has_no_key_or_shares_one_stops_the_planner(tmp_path, monkeypatch, line, said):
    (tmp_path / skills.RULES_SKILL).mkdir()
    (tmp_path / skills.RULES_SKILL / skills.RULES_FILE).write_text(f"# Rules\n\n{line}\n", encoding="utf-8")
    monkeypatch.setattr(skills, "skills_dir", lambda: tmp_path)

    with pytest.raises(RuntimeError, match=said):
        lessons.check_settings()


async def test_a_repaired_check_carries_the_end_of_its_failed_job_log(monkeypatch):
    class Host:
        async def check_runs(self, repo: str, sha: str) -> list:
            assert (repo, sha) == ("o/r", "abc")
            return [SimpleNamespace(name="lint", actions_run=42, ended=code_hosts.FAILED)]

        async def failed_job_log(self, repo: str, run_id: int, check: str) -> str:
            assert (run_id, check) == (42, "lint")
            return "setup\n" * 50 + "E501 line too long in src/a.py"

    monkeypatch.setattr(lessons.acting, "of_goal", lambda goal_id: "app")
    items = lessons._repaired_checks(
        "t-4",
        [
            {
                "event_type": "pull_request_checks",
                "payload": {"state": "failed", "head_sha": "abc", "failed": ["lint"]},
            },
            {"event_type": "pull_request_checks", "payload": {"state": "passed", "head_sha": "def"}},
        ],
    )
    with work.Work.for_deployment("a test").run():
        await lessons._with_logs(Host(), "o/r", "g-1", items, 60)
    assert "check" not in items[0]
    assert items[0]["text"].startswith("lint, whose log ended:\n")
    assert items[0]["text"].endswith("E501 line too long in src/a.py") and len(items[0]["text"]) < 100
