"""Configuration versions: seeded from the files, checked like the services check them, rolled back, read by the worker."""

import copy
import dataclasses
import json

import pytest
from psycopg.types.json import Jsonb
from fastapi import FastAPI
from fastapi.testclient import TestClient

from meta_harness import said as plain_words
from meta_harness import db, migrations
from meta_harness.config import api as config_api
from meta_harness.config import ai_models, kinds, store
from meta_harness.run_service import routing
from meta_harness.run_service.paths import REPO_ROOT

pytestmark = pytest.mark.db

TIERS = json.loads((REPO_ROOT / "config" / "models.json").read_text())["router"]
PROFILES = json.loads((REPO_ROOT / "config" / "harness_profiles.json").read_text())
REPOS = json.loads((REPO_ROOT / "config" / "repos.example.json").read_text())


@pytest.fixture(scope="module", autouse=True)
def migrated():
    try:
        with db.connect() as conn:
            migrations.apply(conn)
    except Exception as err:  # noqa: BLE001
        pytest.skip(f"no Postgres at {db.database_url()}: {err}")


@pytest.fixture(autouse=True)
def fresh(monkeypatch):
    """Each test starts with no versions, and seeds from the shipped files."""
    with db.connect(autocommit=True) as conn:
        conn.execute("TRUNCATE config.active, config.config_version")
    monkeypatch.setitem(
        kinds.KINDS, "repos", dataclasses.replace(kinds.KINDS["repos"], seed=lambda: copy.deepcopy(REPOS))
    )
    store._cache.clear()
    routing._versioned_router.cache_clear()
    yield


class Events:
    def __init__(self):
        self.events = []

    def emit(self, event_type, payload=None, **fields):
        self.events.append((event_type, payload or {}, fields))
        return "id"


@pytest.fixture
def client():
    events = Events()
    app = FastAPI()
    plain_words.install_scrubber(app)  # as every service does, so an error is text a person reads
    app.state.pool = db.pool()
    app.include_router(config_api.router(lambda: app.state.pool, lambda: "op@example.com", events))
    with TestClient(app) as test_client:
        test_client.events = events
        yield test_client
    app.state.pool.close()


def test_every_kind_is_seeded_from_its_file_on_first_read(client):
    listed = client.get("/v1/config").json()["kinds"]

    assert [k["kind"] for k in listed] == [
        "ai_models",
        "tiers",
        "profiles",
        "repos",
        "trackers",
        "skills",
        "planning",
        "task_policy",
        "system_health",
        "other_harnesses",
        "machine_prices",
    ]
    assert all(k["version"] == 1 and k["edited_by"] == "seed" for k in listed)
    assert client.get("/v1/config/tiers").json()["document"] == TIERS
    assert client.get("/v1/config/profiles").json()["document"] == PROFILES


def test_the_planning_configuration_is_seeded_edited_and_checked_against_the_profiles(client):
    seeded = client.get("/v1/config/planning").json()
    assert seeded["version"] == 1 and seeded["document"]["goals"] == "all"

    edited = {**seeded["document"], "goals": "from_description", "track_new_tasks": False, "max_usd": "5.00"}
    saved = client.put("/v1/config/planning", json={"document": edited, "note": "plan only from descriptions"})
    assert saved.status_code == 200, saved.text
    assert client.get("/v1/config/planning").json()["document"]["track_new_tasks"] is False

    # A planning run records its plan with create_issue: a profile without it, or one that does not exist, is refused.
    for candidate, said in (
        ("harness:pi-lean/claude:claude-opus-5-5", "has no create_issue tool"),
        ("harness:pi-none/claude:x", "which does not exist"),
    ):
        refused = client.put("/v1/config/planning", json={"document": {**edited, "candidate": candidate}})
        assert refused.status_code == 422 and said in refused.json()["detail"]["reasons"][0]


def test_a_saved_edit_becomes_the_next_active_version_with_an_audit_event(client):
    edited = copy.deepcopy(PROFILES)
    edited["profiles"]["pi-lean"]["max_turns"] = 120

    saved = client.put("/v1/config/profiles", json={"document": edited, "note": "more turns"})

    assert saved.status_code == 200, saved.text
    assert saved.json()["version"] == 2
    assert client.get("/v1/config/profiles").json()["document"]["profiles"]["pi-lean"]["max_turns"] == 120
    assert [v["version"] for v in client.get("/v1/config/profiles/versions").json()["versions"]] == [2, 1]
    event_type, payload, fields = client.events.events[-1]
    assert (event_type, payload["kind"], payload["version"], fields["actor"]) == (
        "config_changed",
        "profiles",
        2,
        "op@example.com",
    )


@pytest.mark.parametrize(
    ("kind", "change", "reason"),
    [
        ("tiers", lambda d: d.update(default_tier=None), "default_tier is required"),
        ("tiers", lambda d: d["tiers"][0]["models"].append("claude:claude-sonnet-5"), "is not harness:<profile>"),
        ("tiers", lambda d: d["tiers"][0]["models"].append("harness:pi-ghost/claude:x"), "pi-ghost"),
        ("tiers", lambda d: d["tiers"][0].update(thinking="extreme"), "thinking"),
        ("profiles", lambda d: d["profiles"].pop("pi-lean"), "still uses the profile pi-lean"),
        ("profiles", lambda d: d["profiles"]["pi-lean"].update(tools=["read", "teleport"]), "unknown tools teleport"),
        ("profiles", lambda d: d["profiles"]["pi-lean"].update(max_minutes=0), "max_minutes"),
        ("repos", lambda d: d["repos"].update({"not-a-repo": {}}), "owner/name"),
    ],
)
def test_a_document_the_service_would_refuse_is_refused_with_its_reasons(client, kind, change, reason):
    document = copy.deepcopy(client.get(f"/v1/config/{kind}").json()["document"])
    change(document)

    refused = client.put(f"/v1/config/{kind}", json={"document": document})

    assert refused.status_code == 422
    assert any(reason in r for r in refused.json()["detail"]["reasons"]), refused.json()
    assert client.get(f"/v1/config/{kind}").json()["version"] == 1


def test_the_system_health_settings_are_seeded_for_the_deployment_saved_and_checked(client, monkeypatch):
    # Read from the database, as in production: the first version is fitted to the saved trackers.
    monkeypatch.setenv("MH_CONFIG_SOURCE", "db")
    # A first save of another kind seeds every kind it is checked against, this one too, and does not wait on
    # its own seeds.
    planning = client.get("/v1/config/planning").json()["document"]
    assert client.put("/v1/config/planning", json={"document": {**planning, "max_usd": "4.00"}}).status_code == 200
    seeded = client.get("/v1/config/system_health").json()
    assert seeded["version"] == 1 and seeded["edited_by"] == "seed"
    document = seeded["document"]
    # The shipped trackers set up GitHub alone. The repo is not a setting: a fix goes to Muxxy's own.
    assert (document["tracker"], document["project"]) == ("github", "")
    assert "repo" not in document and document["level"] == "standard"

    saved = client.put("/v1/config/system_health", json={"document": {**document, "assignee": "octocat"}})
    assert saved.status_code == 200, saved.text
    from meta_harness.health import settings

    assert settings.current().assignee == "octocat"

    # A key the kind no longer has is ignored; a bad level or monthly budget is refused.
    old = {**document, "assignee": "octocat", "autonomy": "yolo", "goal_budget": "500.00", "repo": "o/gone"}
    assert client.put("/v1/config/system_health", json={"document": old}).status_code == 200
    refused = client.put(
        "/v1/config/system_health", json={"document": {**document, "level": "turbo", "monthly_budget": "0"}}
    )
    assert refused.status_code == 422
    assert [r.split(" ")[0] for r in refused.json()["detail"]["reasons"]] == ["monthly_budget", "level"]


def test_rollback_makes_an_earlier_document_active_as_a_new_version(client):
    edited = copy.deepcopy(PROFILES)
    edited["profiles"]["pi-careful"]["max_minutes"] = 90
    client.put("/v1/config/profiles", json={"document": edited})

    rolled = client.post("/v1/config/profiles/rollback", json={"version": 1})

    assert rolled.status_code == 200, rolled.text
    assert (rolled.json()["version"], rolled.json()["rolled_back_from"], rolled.json()["origin"]) == (3, 1, "rollback")
    assert client.get("/v1/config/profiles").json()["document"] == PROFILES
    assert client.post("/v1/config/profiles/rollback", json={"version": 99}).status_code == 404


def test_an_unknown_kind_is_404(client):
    assert client.get("/v1/config/secrets").status_code == 404


def test_the_worker_routes_with_the_active_versions_when_the_source_is_the_database(client, monkeypatch):
    monkeypatch.setenv(store.SOURCE_ENV, "db")
    profiles = copy.deepcopy(PROFILES)
    profiles["profiles"]["pi-swift"] = copy.deepcopy(profiles["profiles"]["pi-lean"])
    assert client.put("/v1/config/profiles", json={"document": profiles}).status_code == 200
    # The router a service reads is the models document's: the tiers kind is where it came from.
    models = client.get("/v1/config/ai_models").json()["document"]
    # A tier on Claude alone: the other tiers too, so no user with one provider's key is left without one.
    for tier in models["router"]["tiers"]:
        tier["models"] = [m for m in tier["models"] if "/claude:" in m]
    models["router"]["tiers"][0]["models"] = ["harness:pi-swift/claude:claude-sonnet-5"]
    models["router"]["tiers"][0]["allowed"].append("claude:claude-sonnet-5")
    saved = client.put("/v1/config/ai_models", json={"document": models})
    assert saved.status_code == 200, saved.text

    lines = routing.validate()

    assert lines[0] == "tier easy: harness:pi-swift/claude:claude-sonnet-5, thinking medium"
    assert routing.candidate("harness", "pi-swift/claude:claude-sonnet-5").profile["max_turns"] == 80


def test_the_worker_reads_the_files_by_default(monkeypatch):
    monkeypatch.delenv(store.SOURCE_ENV, raising=False)

    assert routing.profiles() == PROFILES["profiles"]


# --- What the shipped files add -----------------------------------------------------------------------


def _ship_profiles_without(monkeypatch, name: str) -> None:
    """Seed as if the deployment first ran code that did not have profile `name` yet."""
    older = copy.deepcopy(PROFILES)
    del older["profiles"][name]
    monkeypatch.setitem(
        kinds.KINDS, "profiles", dataclasses.replace(kinds.KINDS["profiles"], seed=lambda: copy.deepcopy(older))
    )


def _ship_profiles(monkeypatch, document: dict) -> None:
    monkeypatch.setitem(
        kinds.KINDS, "profiles", dataclasses.replace(kinds.KINDS["profiles"], seed=lambda: copy.deepcopy(document))
    )


def test_the_task_policys_merge_wait_is_whole_minutes_or_left_out(monkeypatch):
    monkeypatch.setenv("MH_MAX_SANDBOXES", "8")
    policy = {"max_parallel": 4, "review": {"reviewers": ["harness:pi-review/x:y"], "max_rounds": 3}}
    assert kinds.check_task_policy(policy) == []
    assert kinds.check_task_policy({**policy, "merge_wait_minutes": 0}) == []
    assert kinds.check_task_policy({**policy, "merge_wait_minutes": 90}) == []
    held = {**policy, "review": {**policy["review"], "hold_minutes": 15}}
    assert kinds.check_task_policy(held) == []
    assert kinds.check_task_policy({**policy, "review": {**policy["review"], "hold_minutes": -5}}) == [
        "review.hold_minutes must be a whole number of minutes, 0 or more (0: fix runs start at once)"
    ]
    for bad in (-1, 1.5, "60", True):
        assert kinds.check_task_policy({**policy, "merge_wait_minutes": bad}) == [
            "merge_wait_minutes must be a whole number of minutes, 0 or more (0: the default branch is not repaired)"
        ]


def test_the_planning_profile_can_draft_issues_and_read_but_never_write():
    profiles = json.loads((REPO_ROOT / "config" / "harness_profiles.json").read_text())
    plan = profiles["profiles"]["pi-plan"]

    assert "create_issue" in plan["tools"]
    assert not {"write", "edit", "submit_review"} & set(plan["tools"])
    # Its bash names only programs that read: nothing that writes a file, installs, or runs the repo's code.
    writers = {
        "sed",
        "awk",
        "tee",
        "cp",
        "mv",
        "rm",
        "mkdir",
        "touch",
        "chmod",
        "python",
        "python3",
        "node",
        "npm",
        "uv",
        "make",
    }
    assert not writers & set(plan["bash_allow"])
    assert {"ls", "cat", "grep", "find", "git"} <= set(plan["bash_allow"])
    assert kinds.check_profiles(profiles, {"skills": kinds.KINDS["skills"].seed()}) == []
    assert "create_issue" in kinds.KNOWN_TOOLS


def test_the_run_activity_forwards_a_planning_runs_drafts():
    from meta_harness.events import types

    assert "issue_drafted" in types.HARNESS_EVENT_TYPES
    assert any(t.name == "issue_drafted" and t.schema_version == 1 for t in types.REGISTRY)


def test_a_profile_shipped_after_the_first_seed_is_added_as_a_new_version(monkeypatch):
    _ship_profiles_without(monkeypatch, "pi-review")
    with db.connect(autocommit=True) as conn:
        first = store.active(conn, "profiles")
        assert "pi-review" not in first["document"]["profiles"]
        _ship_profiles(monkeypatch, PROFILES)

        saved = store.add_shipped(conn)

        assert [(s["kind"], s["origin"], s["edited_by"]) for s in saved] == [("profiles", "shipped", "meta-harness")]
        assert saved[0]["note"] == "added from the shipped file: pi-review"
        now = store.active(conn, "profiles")
        assert now["version"] == first["version"] + 1
        assert now["document"]["profiles"]["pi-review"] == PROFILES["profiles"]["pi-review"]
        assert set(now["document"]["profiles"]) == set(PROFILES["profiles"])
        assert store.add_shipped(conn) == [], "a second start adds nothing"


def _seeded_with(conn, limits: dict) -> None:
    """Makes the task policy's first stored version hold these limits by size, as a deployment seeded when they
    shipped does, with no raise recorded yet."""
    store.active(conn, "task_policy")
    conn.execute(
        "DELETE FROM config.config_version WHERE kind = 'task_policy' AND note LIKE %s",
        (store.SIZE_LIMITS_RAISED + "%",),
    )
    conn.execute(
        "UPDATE config.config_version SET document = jsonb_set(document, '{max_usd_by_size}', %s) WHERE kind = "
        "'task_policy' AND version = (SELECT min(version) FROM config.config_version WHERE kind = 'task_policy')",
        (Jsonb(limits),),
    )


def test_a_size_limit_still_at_the_earlier_shipped_one_is_raised_once_and_a_chosen_one_stays():
    """A deployment's stored task policy keeps its limits when the shipped file changes. On 2026-12-05 a medium
    task's $8.00 was the limit a task waited six hours at."""
    with db.connect(autocommit=True) as conn:
        _seeded_with(conn, {"small": "3.00", "medium": "8.00", "large": "20.00"})
        policy = copy.deepcopy(store.active(conn, "task_policy")["document"])
        policy["max_usd_by_size"] = {"small": "3.00", "medium": "8", "large": "12.00"}
        store.save(conn, "task_policy", policy, "op@example.com", "as it shipped, with a large limit of our own")

        [saved] = store.raise_shipped_size_limits(conn)

        assert (saved["origin"], saved["edited_by"]) == ("shipped", "meta-harness")
        assert saved["note"].endswith("medium to $25.00, small to $10.00")
        now = store.active(conn, "task_policy")["document"]["max_usd_by_size"]
        assert now == {"small": "10.00", "medium": "25.00", "large": "12.00"}

        # A sysadmin who sets one back means it: the raise ran once.
        back = copy.deepcopy(store.active(conn, "task_policy")["document"])
        back["max_usd_by_size"]["medium"] = "8.00"
        store.save(conn, "task_policy", back, "op@example.com", "medium tasks stay small here")
        assert store.raise_shipped_size_limits(conn) == []
        assert store.active(conn, "task_policy")["document"]["max_usd_by_size"]["medium"] == "8.00"


def test_a_deployment_seeded_with_other_limits_keeps_a_limit_set_to_the_earlier_shipped_one():
    """Nothing was raised there, so nothing marks the raise as done: a limit a sysadmin sets to $8.00 later is
    their choice, and stays."""
    with db.connect(autocommit=True) as conn:
        _seeded_with(conn, {"small": "10.00", "medium": "25.00", "large": "50.00"})
        chosen = copy.deepcopy(store.active(conn, "task_policy")["document"])
        chosen["max_usd_by_size"]["medium"] = "8.00"
        store.save(conn, "task_policy", chosen, "op@example.com", "medium tasks stay small here")

        assert store.raise_shipped_size_limits(conn) == []
        assert store.active(conn, "task_policy")["document"]["max_usd_by_size"]["medium"] == "8.00"


def test_an_operator_change_is_kept_and_a_removed_profile_stays_removed(monkeypatch):
    with db.connect(autocommit=True) as conn:
        seeded = store.active(conn, "profiles")["document"]
        # A profile can go once no job runs on it: the reviews move to another profile with the review tool.
        spare = copy.deepcopy(seeded)
        spare["profiles"]["pi-second-look"] = copy.deepcopy(spare["profiles"]["pi-review"])
        store.save(conn, "profiles", spare, "op@example.com", "another review profile")
        models = copy.deepcopy(store.active(conn, "ai_models")["document"])
        for job in ("plan_review", "pr_review"):
            models["jobs"][job]["profile"] = "pi-second-look"
        store.save(conn, "ai_models", models, "op@example.com", "reviews on the new profile")
        edited = copy.deepcopy(spare)
        del edited["profiles"]["pi-review"]
        edited["profiles"]["pi-lean"]["max_turns"] = 12
        store.save(conn, "profiles", edited, "op@example.com", "no reviews here")

        assert store.add_shipped(conn) == []

        now = store.active(conn, "profiles")["document"]["profiles"]
        assert "pi-review" not in now and now["pi-lean"]["max_turns"] == 12


def test_a_shipped_profile_the_check_would_refuse_is_not_added(monkeypatch):
    with db.connect(autocommit=True) as conn:
        before = store.active(conn, "profiles")
        broken = copy.deepcopy(PROFILES)
        broken["profiles"]["pi-broken"] = {"tools": ["teleport"], "max_turns": 5, "max_minutes": 5}
        _ship_profiles(monkeypatch, broken)

        assert store.add_shipped(conn) == []
        assert store.active(conn, "profiles")["version"] == before["version"]


def test_a_deploy_sets_a_locked_skill_to_its_shipped_files_and_leaves_the_others():
    from meta_harness.config import skills

    shipped = skills.seed_skills()["skills"]
    with db.connect(autocommit=True) as conn:
        assert store.sync_locked(conn) == [], "the seeded version already holds the shipped files"
        # A version from before the lock: the scanner changed, and a skill imported beside it.
        old = copy.deepcopy(shipped)
        old["no-ai-slop2"]["files"]["no-ai-slop-scan.py"] = "print('changed')"
        old["no-ai-slop2"]["source"] = {"kind": "shipped"}
        head = "---\nname: tidy-notes\ndescription: Tidy the notes.\n---\n"
        old["tidy-notes"] = {
            "description": "Tidy the notes.",
            "source": {"kind": "upload"},
            "files": {"SKILL.md": head},
        }
        store._insert(conn, "skills", {"skills": old}, "op@example.com", "before the lock", "edit", None)

        [saved] = store.sync_locked(conn)

        assert (saved["kind"], saved["origin"], saved["edited_by"]) == ("skills", "shipped", "meta-harness")
        assert saved["note"] == "locked skills set to the shipped files: no-ai-slop2"
        now = store.active(conn, "skills")["document"]["skills"]
        assert now["no-ai-slop2"] == shipped["no-ai-slop2"] and now["tidy-notes"] == old["tidy-notes"]
        assert store.sync_locked(conn) == [], "a second start changes nothing"

        with pytest.raises(store.ConfigError) as refused:
            store.save(conn, "skills", {"skills": old}, "op@example.com", "change the scanner")
        assert refused.value.reasons[0].startswith("no-ai-slop2 is locked and cannot be changed here")


def test_an_import_under_a_locked_skills_name_is_refused(client):
    files = {"SKILL.md": "---\nname: no-ai-slop2\ndescription: Another one.\n---\n"}
    response = client.post("/v1/config/skills/read", json={"files": files})
    assert response.status_code == 422
    assert response.json()["detail"].startswith("no-ai-slop2 is locked")


def test_the_planner_adds_shipped_profiles_at_startup_and_records_it(monkeypatch):
    from meta_harness.planner.service import add_shipped_configuration

    _ship_profiles_without(monkeypatch, "pi-review")
    with db.connect(autocommit=True) as conn:
        store.active(conn, "profiles")
    _ship_profiles(monkeypatch, PROFILES)
    events = Events()

    with db.pool() as pool:
        add_shipped_configuration(pool, events)

    assert [(t, p["kind"], p["origin"], f["actor"]) for t, p, f in events.events] == [
        ("config_changed", "profiles", "shipped", "meta-harness")
    ]


def test_a_tier_candidate_on_the_openai_engine_is_refused_with_the_engine_to_use(client):
    tiers = copy.deepcopy(TIERS)
    tiers["tiers"][1]["models"][1] = "harness:pi-careful/openai:gpt-6-sol"

    response = client.put("/v1/config/tiers", json={"document": tiers, "note": "chat completions"})

    assert response.status_code == 422
    assert any("name openai-responses" in reason for reason in response.json()["detail"]["reasons"])


def test_the_active_tiers_move_off_the_openai_engine_once_and_keep_everything_else(monkeypatch):
    old = copy.deepcopy(TIERS)
    old["tiers"][1]["models"][1] = "harness:pi-careful/openai:gpt-6-sol"
    monkeypatch.setitem(
        kinds.KINDS, "tiers", dataclasses.replace(kinds.KINDS["tiers"], seed=lambda: copy.deepcopy(old))
    )
    with db.connect(autocommit=True) as conn:
        first = store.active(conn, "tiers")

        saved = store.replace_engines(conn)

        assert [(s["origin"], s["edited_by"]) for s in saved] == [("shipped", "meta-harness")]
        assert (
            "harness:pi-careful/openai:gpt-6-sol to harness:pi-careful/openai-responses:gpt-6-sol" in saved[0]["note"]
        )
        now = store.active(conn, "tiers")
        assert now["version"] == first["version"] + 1
        assert now["document"]["tiers"][1]["models"][1] == "harness:pi-careful/openai-responses:gpt-6-sol"
        assert now["document"]["tiers"][0] == old["tiers"][0]
        assert store.replace_engines(conn) == [], "a second start changes nothing"


def test_a_renamed_skill_moves_every_profile_to_its_new_name_once_and_then_goes():
    from meta_harness.config import skills

    old, new = "architectural-coherence", "design-and-scope"
    assert skills.renamed() == {old: new}
    with db.connect(autocommit=True) as conn:
        store.sync_locked(conn)
        held = copy.deepcopy(store.active(conn, "skills")["document"])
        held["skills"][old] = {
            "description": "x",
            "source": {"kind": "shipped", "locked": True},
            "files": {"SKILL.md": f"---\nname: {old}\ndescription: x\n---\n"},
        }
        store.save(conn, "skills", held, "op@example.com", "the release before kept the old skill")
        profiles = copy.deepcopy(store.active(conn, "profiles")["document"])
        profiles["profiles"]["pi-lean"]["skills"] = ["no-ai-slop2", old]
        profiles["profiles"]["pi-review"]["skills"] = ["no-ai-slop2", old, new]
        store.save(conn, "profiles", profiles, "op@example.com", "the release before named it")

        saved = store.rename_skills(conn)

        assert [(s["kind"], s["origin"]) for s in saved] == [("profiles", "shipped"), ("skills", "shipped")]
        now = store.active(conn, "profiles")["document"]["profiles"]
        assert now["pi-lean"]["skills"] == ["no-ai-slop2", new], "the new name takes the old one's place"
        assert now["pi-review"]["skills"] == ["no-ai-slop2", new], "a profile with both keeps the new one once"
        assert old not in store.active(conn, "skills")["document"]["skills"]
        assert store.rename_skills(conn) == [], "a second start changes nothing"


def test_a_deployment_on_a_skills_old_name_starts_on_the_new_one_and_a_profile_an_operator_took_it_off_stays_off(
    monkeypatch,
):
    from meta_harness.config import skills

    old, new = "architectural-coherence", "design-and-scope"
    before = copy.deepcopy(PROFILES)
    for profile in before["profiles"].values():
        profile["skills"] = [old if name == new else name for name in profile.get("skills") or []]
    _ship_profiles(monkeypatch, before)
    with db.connect(autocommit=True) as conn:
        held = copy.deepcopy(store.active(conn, "skills")["document"])
        held["skills"].pop(new, None)
        held["skills"][old] = {
            "description": "x",
            "source": {"kind": "shipped", "locked": True},
            "files": {"SKILL.md": f"---\nname: {old}\ndescription: x\n---\n"},
        }
        conn.execute("UPDATE config.config_version SET document = %s WHERE kind = 'skills'", (Jsonb(held),))
        profiles = copy.deepcopy(store.active(conn, "profiles")["document"])
        assert profiles["profiles"]["pi-lean"]["skills"] == ["no-ai-slop2", "speak-simply", old], (
            "the release before named it"
        )
        profiles["profiles"]["pi-careful"]["skills"] = ["no-ai-slop2"]
        store.save(conn, "profiles", profiles, "op@example.com", "the old skill off pi-careful")
        _ship_profiles(monkeypatch, PROFILES)

        # The planner's startup steps, in order (planner/service.py add_shipped_configuration).
        store.sync_locked(conn)
        store.add_shipped_to_profiles(conn)
        store.rename_skills(conn)

        now = store.active(conn, "profiles")["document"]["profiles"]
        assert now["pi-lean"]["skills"] == ["no-ai-slop2", "speak-simply", new], "the new name in the old one's place"
        assert now["pi-careful"]["skills"] == ["no-ai-slop2"], "a profile an operator took the skill off stays off"
        stored = store.active(conn, "skills")["document"]["skills"]
        assert new in stored and old not in stored
        assert [s["name"] for s in skills.for_run(stored, ["no-ai-slop2", old])] == ["no-ai-slop2", new], (
            "a task routed before the rename keeps its profile, and loads the new skill"
        )


def test_profiles_stay_on_a_skills_old_name_while_the_stored_skills_lack_the_new_one(monkeypatch, caplog):
    from meta_harness.config import skills

    monkeypatch.setattr(skills, "renamed", lambda: {"no-ai-slop2": "a-skill-not-stored"})
    with db.connect(autocommit=True) as conn, caplog.at_level("ERROR", logger="meta_harness.settings"):
        assert store.rename_skills(conn) == []
        assert "no-ai-slop2" in store.active(conn, "skills")["document"]["skills"]
    assert "a-skill-not-stored" in caplog.text and "Skills page" in caplog.text


def test_the_model_catalog_offers_priced_chat_models_on_the_engines_a_harness_uses(client):
    names = {m["name"] for m in client.get("/v1/config/models").json()["models"]}
    assert "claude:claude-sonnet-5" in names and "openai-responses:gpt-6-sol" in names
    assert not any(n.startswith("openai:") for n in names), "OpenAI is reached through openai-responses"
    assert not any("embedding" in n or "/" in n.split(":", 1)[1] for n in names)


def test_the_task_policy_is_a_kind_whose_parallel_limit_the_vm_caps(client, monkeypatch):
    monkeypatch.setenv("MH_MAX_SANDBOXES", "12")
    policy = client.get("/v1/config/task_policy").json()["document"]
    assert policy["max_parallel"] == 10
    assert client.get("/v1/config").json()["max_sandboxes"] == 12
    # What a policy that names no system_parallel keeps, by the scheduler's rule: the console shows it, so it
    # keeps no default of its own.
    assert client.get("/v1/config").json()["default_system_parallel"] == kinds.system_parallel({}) == 2

    too_many = {**policy, "max_parallel": 13}
    refused = client.put("/v1/config/task_policy", json={"document": too_many})
    assert refused.status_code == 422
    assert refused.json()["detail"]["reasons"] == [
        "max_parallel 13 is more than the 12 sandboxes this deployment's VM holds. Set it to 12 or fewer"
    ]

    gone = {**policy, "review": {**policy["review"], "reviewers": ["harness:pi-gone/claude:claude-opus-5-5"]}}
    reasons = client.put("/v1/config/task_policy", json={"document": gone}).json()["detail"]["reasons"]
    assert reasons == [
        "reviewer harness:pi-gone/claude:claude-opus-5-5 names the profile pi-gone, which does not exist. Pick a saved profile"
    ]

    assert client.put("/v1/config/task_policy", json={"document": {**policy, "max_parallel": 3}}).status_code == 200


def test_the_task_policy_keeps_system_slots_that_with_max_parallel_fit_the_vm(client, monkeypatch):
    monkeypatch.setenv("MH_MAX_SANDBOXES", "12")
    policy = client.get("/v1/config/task_policy").json()["document"]
    assert policy["max_parallel"] == 10 and kinds.system_parallel(policy) == 2

    over = client.put("/v1/config/task_policy", json={"document": {**policy, "system_parallel": 3}})
    assert over.status_code == 422
    assert over.json()["detail"]["reasons"] == [
        "max_parallel 10 plus system_parallel 3 is more than the 12 sandboxes this deployment's VM holds. Lower one "
        "so the two add up to 12 or fewer"
    ]
    for bad in (-1, 1.5, "2", True):
        reasons = kinds.check_task_policy({**policy, "system_parallel": bad})
        assert reasons == [
            "system_parallel must be a whole number, 0 or more: the task slots kept for system health's goals "
            "(0 turns them off)"
        ], bad
    left_out = {k: v for k, v in policy.items() if k != "system_parallel"}
    assert kinds.check_task_policy(left_out) == [] and kinds.system_parallel(left_out) == 2
    assert client.put("/v1/config/task_policy", json={"document": {**policy, "system_parallel": 0}}).status_code == 200


def test_a_policy_the_vm_outgrew_runs_on_the_room_left_and_says_so_until_it_fits(client, monkeypatch):
    """The VM shrank under a saved policy: the scheduler keeps running, on the room the VM has beside the System
    health slots, and lists the setting in what needs the operator until it fits, sending its report on each
    change. Other readers, such as the planner's goal limits, read the same number and record nothing."""
    from meta_harness import fallback

    sent = []
    monkeypatch.setenv("MH_CONFIG_SOURCE", "db")
    monkeypatch.setenv("MH_MAX_SANDBOXES", "14")
    monkeypatch.setattr(fallback, "DEFAULTED", {})
    monkeypatch.setattr(fallback, "_resend", lambda: sent.append(dict(fallback.DEFAULTED)))
    policy = client.get("/v1/config/task_policy").json()["document"]
    client.put("/v1/config/task_policy", json={"document": {**policy, "max_parallel": 12, "system_parallel": 2}})
    assert (store.max_parallel(report=True), store.system_parallel()) == (12, 2)

    monkeypatch.setenv("MH_MAX_SANDBOXES", "12")
    assert store.max_parallel() == 10
    assert fallback.DEFAULTED == {} and sent == []
    assert store.max_parallel(report=True) == 10
    assert store.max_parallel(report=True) == 10
    assert fallback.DEFAULTED["task_policy.max_parallel"] == {
        "setting": "task_policy.max_parallel",
        "value": "12",
        "default": "10",
        "fix": "Set Parallel tasks in the task policy (Configuration) to 10 or fewer",
    }
    assert len(sent) == 1

    monkeypatch.setenv("MH_MAX_SANDBOXES", "1")
    assert (store.max_parallel(report=True), store.system_parallel()) == (0, 1)
    assert fallback.DEFAULTED["task_policy.max_parallel"]["fix"] == (
        "Lower System health tasks in the task policy (Configuration), or give the VM more memory"
    )

    monkeypatch.setenv("MH_MAX_SANDBOXES", "12")
    assert client.put("/v1/config/task_policy", json={"document": {**policy, "max_parallel": 10}}).status_code == 200
    assert store.max_parallel(report=True) == 10
    assert fallback.DEFAULTED == {} and sent[-1] == {} and len(sent) == 3


def test_a_policy_saved_before_system_parallel_keeps_the_system_health_slots(client, monkeypatch):
    """A policy that names no system_parallel keeps 2 slots for System health. A save leaves room for them, and
    after the VM shrinks users' tasks run on the room left."""
    from meta_harness import fallback

    monkeypatch.setenv("MH_CONFIG_SOURCE", "db")
    monkeypatch.setenv("MH_MAX_SANDBOXES", "14")
    monkeypatch.setattr(fallback, "DEFAULTED", {})
    policy = client.get("/v1/config/task_policy").json()["document"]
    before = {k: v for k, v in policy.items() if k != "system_parallel"}
    assert client.put("/v1/config/task_policy", json={"document": {**before, "max_parallel": 12}}).status_code == 200
    assert (store.max_parallel(), store.system_parallel()) == (12, 2)

    monkeypatch.setenv("MH_MAX_SANDBOXES", "12")
    assert (store.max_parallel(report=True), store.system_parallel()) == (10, 2)
    assert fallback.DEFAULTED["task_policy.max_parallel"]["default"] == "10"
    refused = client.put("/v1/config/task_policy", json={"document": {**before, "max_parallel": 12}})
    assert refused.json()["detail"]["reasons"] == [
        "max_parallel 12 plus system_parallel 2 is more than the 12 sandboxes this deployment's VM holds. Lower one "
        "so the two add up to 12 or fewer"
    ]


def test_the_scheduler_reads_max_parallel_from_the_active_version(client, monkeypatch):
    monkeypatch.setenv("MH_CONFIG_SOURCE", "db")
    monkeypatch.delenv("MH_MAX_SANDBOXES", raising=False)
    policy = client.get("/v1/config/task_policy").json()["document"]
    client.put("/v1/config/task_policy", json={"document": {**policy, "max_parallel": 5}})

    assert store.max_parallel() == 5
    monkeypatch.setenv("MH_MAX_SANDBOXES", "lots")
    with pytest.raises(kinds.ConfigError, match="MH_MAX_SANDBOXES must be a positive whole number"):
        store.max_parallel()


def test_the_budget_policy_blocks_unless_it_is_set_to_track(monkeypatch):
    monkeypatch.setenv("MH_MAX_SANDBOXES", "8")
    policy = {"max_parallel": 4, "review": {"reviewers": ["harness:pi-review/x:y"], "max_rounds": 3}}
    for ok in ("block", "track"):
        assert kinds.check_task_policy({**policy, "budget_policy": ok}) == []
    [reason] = kinds.check_task_policy({**policy, "budget_policy": "off"})
    assert reason.startswith("budget_policy must be one of block, track")

    from meta_harness.config import store

    document = dict(policy)
    monkeypatch.setattr(store, "current_document", lambda kind: document)
    assert store.budget_policy(fresh=True) == "block", "left out, budgets stop work as each says"
    document["budget_policy"] = "track"
    assert store.budget_policy() == "block", "a save reaches a service within a few seconds, not at once"
    assert store.budget_policy(fresh=True) == "track"

    def unreadable(kind):
        raise RuntimeError("no database")

    monkeypatch.setattr(store, "current_document", unreadable)
    assert store.budget_policy(fresh=True) == "block", "a policy that cannot be read unbounds nothing"


def test_the_task_policys_writing_pass_is_a_switch_or_left_out(monkeypatch):
    monkeypatch.setenv("MH_MAX_SANDBOXES", "8")
    policy = {"max_parallel": 4, "review": {"reviewers": ["harness:pi-review/x:y"], "max_rounds": 3}}
    assert kinds.check_task_policy({**policy, "writing_pass": False}) == []
    assert kinds.check_task_policy({**policy, "writing_pass": True}) == []
    for bad in ("off", 0, []):
        [reason] = kinds.check_task_policy({**policy, "writing_pass": bad})
        assert reason.startswith("writing_pass must be true or false")


def test_the_task_policys_credential_redaction_is_a_switch_or_left_out(monkeypatch):
    monkeypatch.setenv("MH_MAX_SANDBOXES", "8")
    policy = {"max_parallel": 4, "review": {"reviewers": ["harness:pi-review/x:y"], "max_rounds": 3}}
    assert kinds.check_task_policy({**policy, "credential_redaction": True}) == []
    assert kinds.check_task_policy({**policy, "credential_redaction": False}) == []
    for bad in ("on", 1, []):
        [reason] = kinds.check_task_policy({**policy, "credential_redaction": bad})
        assert reason.startswith("credential_redaction must be true or false.")


def test_every_profile_that_writes_for_people_names_the_writing_skill():
    from meta_harness.run_service import writing

    profiles = json.loads((REPO_ROOT / "config" / "harness_profiles.json").read_text())["profiles"]
    skill = writing.settings()["skill"]
    for name in ("pi-lean", "pi-careful", "pi-review", "pi-plan"):
        assert skill in profiles[name]["skills"], name
    # A run that can run the skill's scanner has python3; the planning profile reads only, and applies the
    # skill's rules by reading them.
    for name in ("pi-lean", "pi-careful", "pi-review"):
        assert "python3" in profiles[name]["bash_allow"], name


def test_a_skill_a_shipped_profile_starts_to_name_reaches_the_deployments_profile_once(monkeypatch):
    older = copy.deepcopy(PROFILES)
    for profile in older["profiles"].values():
        profile.pop("skills", None)
    older["profiles"]["pi-review"]["bash_allow"] = [
        c for c in older["profiles"]["pi-review"]["bash_allow"] if c != "python3"
    ]
    _ship_profiles(monkeypatch, older)
    with db.connect(autocommit=True) as conn:
        first = store.active(conn, "profiles")
        assert "skills" not in first["document"]["profiles"]["pi-review"]
        _ship_profiles(monkeypatch, PROFILES)

        [saved] = store.add_shipped_to_profiles(conn)

        assert (saved["kind"], saved["origin"], saved["edited_by"]) == ("profiles", "shipped", "meta-harness")
        assert "pi-review skills: no-ai-slop2" in saved["note"] and "pi-review bash_allow: python3" in saved["note"]
        now = store.active(conn, "profiles")["document"]["profiles"]
        coding = ["no-ai-slop2", "speak-simply", "design-and-scope"]
        assert now["pi-review"]["skills"] == coding and "python3" in now["pi-review"]["bash_allow"]
        assert now["pi-lean"]["skills"] == coding and now["pi-plan"]["skills"] == ["no-ai-slop2"]
        assert store.add_shipped_to_profiles(conn) == [], "a second start adds nothing"

        # An operator who takes the skill off a profile keeps it off.
        edited = copy.deepcopy(store.active(conn, "profiles")["document"])
        edited["profiles"]["pi-lean"]["skills"] = []
        store.save(conn, "profiles", edited, "op@example.com", "no skill on pi-lean")
        assert store.add_shipped_to_profiles(conn) == []
        assert store.active(conn, "profiles")["document"]["profiles"]["pi-lean"]["skills"] == []


def test_the_task_policys_ceiling_on_one_tasks_spend_is_an_amount_within_reach(monkeypatch):
    monkeypatch.setenv("MH_MAX_SANDBOXES", "8")
    policy = {"max_parallel": 4, "review": {"reviewers": ["harness:pi-review/x:y"], "max_rounds": 3}}
    for good in ("100.00", "25", 250, "1000"):
        assert kinds.check_task_policy({**policy, "max_task_usd": good}) == [], good
    for bad in ("0", "-1", "1000.01", "999999", "lots", True, "Infinity"):
        [reason] = kinds.check_task_policy({**policy, "max_task_usd": bad})
        assert reason.startswith("max_task_usd must be an amount above 0 and at most 1000"), bad
    shipped = json.loads((REPO_ROOT / "config" / "task_policy.json").read_text())
    assert shipped["max_task_usd"] == "100.00"


def test_the_task_policys_ceiling_on_one_goals_spend_is_an_amount_within_reach(monkeypatch):
    """Every goal's budget is a hard cap at or below max_goal_usd, so a policy that names an unusable one is
    refused, and the service stops at startup with its name."""
    monkeypatch.setenv("MH_MAX_SANDBOXES", "8")
    policy = {"max_parallel": 4, "review": {"reviewers": ["harness:pi-review/x:y"], "max_rounds": 3}}
    for good in ("100.00", "25", 250, "1000"):
        assert kinds.check_task_policy({**policy, "max_goal_usd": good}) == [], good
    for bad in ("0", "-1", "1000.01", "lots", True, "Infinity"):
        [reason] = kinds.check_task_policy({**policy, "max_goal_usd": bad})
        assert reason.startswith("max_goal_usd must be an amount above 0 and at most 1000"), bad
    shipped = json.loads((REPO_ROOT / "config" / "task_policy.json").read_text())
    assert shipped["max_goal_usd"] == "100.00"


def test_the_task_policys_remedy_tries_are_0_to_3_and_name_a_remedy(monkeypatch):
    monkeypatch.setenv("MH_MAX_SANDBOXES", "8")
    policy = {"max_parallel": 4, "review": {"reviewers": ["harness:pi-review/x:y"], "max_rounds": 3}}
    assert kinds.check_task_policy({**policy, "remedies": {"retry_stronger": 0, "fix_again": 2}}) == []
    assert kinds.remedy_tries(policy, "fix_again") == 1, "a policy that sets none gets the default"
    assert kinds.remedy_tries({"remedies": {"fix_again": 0}}, "fix_again") == 0
    [unknown] = kinds.check_task_policy({**policy, "remedies": {"pray": 1}})
    assert "remedies.pray is no remedy" in unknown
    [many] = kinds.check_task_policy({**policy, "remedies": {"fix_again": 9}})
    assert "from 0 to 3" in many


def test_restart_checks_is_on_or_off_and_a_policy_stored_with_more_still_reads_as_on(client, monkeypatch):
    """Muxxy restarts a pull request's checks once for each commit, whatever the number, so a save takes
    only 0 or 1. A policy an earlier save took with more reads as on: it stops no service, its restart's ledger row
    says "of 1", and what needs the operator names the setting until it is fixed."""
    from meta_harness import fallback
    from meta_harness.supervisor.remedies.restart_checks import RestartChecks

    sent = []
    monkeypatch.setenv("MH_CONFIG_SOURCE", "db")
    monkeypatch.setenv("MH_MAX_SANDBOXES", "14")
    monkeypatch.setattr(fallback, "DEFAULTED", {})
    monkeypatch.setattr(fallback, "_resend", lambda: sent.append(dict(fallback.DEFAULTED)))
    policy = client.get("/v1/config/task_policy").json()["document"]
    for tries in (0, 1):
        on_or_off = {**policy, "remedies": {**policy.get("remedies", {}), "restart_checks": tries}}
        assert client.put("/v1/config/task_policy", json={"document": on_or_off}).status_code == 200
        assert RestartChecks().of({}) == tries
    assert fallback.DEFAULTED == {} and sent == []

    refused = client.put("/v1/config/task_policy", json={"document": {**policy, "remedies": {"restart_checks": 2}}})
    assert refused.status_code == 422
    assert refused.json()["detail"]["reasons"] == [
        "remedies.restart_checks must be 0 or 1: Muxxy restarts a pull request's checks once for each commit, or "
        "not at all (0)"
    ]

    stored = {**policy, "remedies": {"restart_checks": 3}}
    with db.connect(autocommit=True) as conn:
        store._insert(conn, "task_policy", stored, "op@example.com", "before the rule", "edit", None)
    store._cache.clear()
    assert store.max_parallel() == policy["max_parallel"], "the scheduler still reads the policy"
    assert routing.review_policy_lines()[0] == f"tasks: up to {policy['max_parallel']} at once", "so does the worker"
    assert RestartChecks().of({}) == 1
    assert RestartChecks().of({}) == 1
    assert fallback.DEFAULTED["task_policy.remedies.restart_checks"] == {
        "setting": "task_policy.remedies.restart_checks",
        "value": "3",
        "default": "1",
        "fix": "Set remedies.restart_checks in the task policy (Configuration) to 1, or to 0 to turn it off",
    }
    assert len(sent) == 1, "the report goes once, not on each read"

    fixed = {**policy, "remedies": {"restart_checks": 1}}
    assert client.put("/v1/config/task_policy", json={"document": fixed}).status_code == 200
    assert RestartChecks().of({}) == 1
    assert fallback.DEFAULTED == {} and sent[-1] == {}


def test_only_a_sysadmin_reads_configuration_or_its_history(client):
    """Configuration names every repo, the trackers' site and who saved each version: a user reads none of it."""
    user, admin = {"X-MH-Role": "user"}, {"X-MH-Role": "admin"}
    for path in ("/v1/config", "/v1/config/repos", "/v1/config/task_policy/versions"):
        refused = client.get(path, headers=user)
        assert refused.status_code == 403, path
        assert "only an admin may do this" in refused.json()["detail"]
        assert client.get(path, headers=admin).status_code == 200, path
        # A service or an operator key acting for itself names no role, and reads as before.
        assert client.get(path).status_code == 200, path


# --- The models document ------------------------------------------------------------------------------


def test_the_models_document_starts_as_what_each_service_read_and_changes_nothing(client, monkeypatch):
    monkeypatch.setenv(store.SOURCE_ENV, "db")
    before = {
        kind: client.get(f"/v1/config/{kind}").json()["document"] for kind in ("tiers", "planning", "task_policy")
    }

    seeded = client.get("/v1/config/ai_models").json()

    assert seeded["version"] == 1 and seeded["note"] == "from the models each service was reading"
    router = seeded["document"]["router"]
    assert router["allowed"] and all(t["allowed"] for t in router["tiers"])
    assert ai_models.overlay("tiers", before["tiers"], seeded["document"]) == before["tiers"]
    assert store.current_document("tiers") == before["tiers"]
    assert store.current_document("task_policy") == before["task_policy"]
    now = store.current_document("planning")
    # The first model of each job is what the service used; the shipped second model follows it.
    assert now["candidate"] == before["planning"]["candidate"] and now["candidates"][0] == now["candidate"]
    assert now["candidates"][1:] == ["harness:pi-plan/openai-responses:gpt-6-sol"]
    for section in ("updates", "overview", "narratives", "similar_goals"):
        assert now[section]["model"] == before["planning"][section]["model"]
    # Every model named is allowed, so the first save is not refused for what was already running.
    assert client.put("/v1/config/ai_models", json={"document": seeded["document"]}).status_code == 200


def test_a_job_reads_its_models_from_the_models_document_once_saved(client, monkeypatch):
    monkeypatch.setenv(store.SOURCE_ENV, "db")
    from meta_harness.planner import sizing
    from meta_harness.run_service import writing

    document = client.get("/v1/config/ai_models").json()["document"]
    for key, model in (
        ("report", "claude:claude-haiku-5-5"),
        ("clean_up", "claude:claude-haiku-5-5"),
        ("plan", "openai-responses:gpt-6-sol"),
        ("pr_review", "openai-responses:gpt-6-sol"),
    ):
        document["jobs"][key]["allowed"].append(model)
    document["jobs"]["report"]["models"] = ["claude:claude-haiku-5-5"]
    document["jobs"]["clean_up"]["models"] = ["claude:claude-haiku-5-5"]
    document["jobs"]["size"]["models"] = []
    document["jobs"]["plan"]["models"] = ["openai-responses:gpt-6-sol", "claude:claude-opus-5-5"]
    # Sol first; each provider keeps a second model, so a user with one key still gets a review.
    reviewers = ["openai-responses:gpt-6-sol", "openai-responses:gpt-5.6-luna", "claude:claude-opus-5-5"]
    document["jobs"]["pr_review"]["models"] = [*reviewers, "claude:claude-sonnet-5-5"]
    document["jobs"]["pr_review"]["allowed"] = list(
        dict.fromkeys([*document["jobs"]["pr_review"]["allowed"], *document["jobs"]["pr_review"]["models"]])
    )
    saved = client.put("/v1/config/ai_models", json={"document": document})
    assert saved.status_code == 200, saved.text

    planning = store.current_document("planning")
    assert planning["updates"]["model"] == planning["overview"]["model"] == "claude:claude-haiku-5-5"
    assert planning["candidate"] == "harness:pi-plan/openai-responses:gpt-6-sol"
    # Every planning model, in order: a planning task is pinned to them all and tries the next when it must.
    assert planning["candidates"] == [
        "harness:pi-plan/openai-responses:gpt-6-sol",
        "harness:pi-plan/claude:claude-opus-5-5",
    ]
    assert store.current_document("task_policy")["review"]["reviewers"] == [
        f"harness:pi-review/{model}" for model in document["jobs"]["pr_review"]["models"]
    ]
    assert (writing.settings()["engine"], writing.settings()["model"]) == ("claude", "claude-haiku-5-5")
    assert writing.settings()["max_response_tokens"] == 8000, "the file's other settings stay"
    assert not sizing.enabled(), "a size job with no model turns sizing off"


@pytest.mark.parametrize(
    "change, reason",
    [
        (lambda d: d["jobs"]["report"]["models"].append("claude:claude-fable-5"), "is not in its allowed models"),
        (
            lambda d: d["jobs"]["report"]["allowed"].append("claude:no-such-model"),
            "the library does not know claude:no-such-model",
        ),
        (lambda d: d["jobs"]["plan"].update(models=[]), "Plan a goal has no model"),
        (lambda d: d["jobs"]["plan"].update(profile="pi-review"), "lacks the create_issue tool"),
        (lambda d: d["jobs"]["pr_review"].update(profile="pi-gone"), "which does not exist"),
        (
            lambda d: (
                d["jobs"]["similar_goals"]["allowed"].append("openai:text-embedding-3-large"),
                d["jobs"]["similar_goals"]["models"].append("openai:text-embedding-3-large"),
            ),
            "Find similar goals takes one model",
        ),
        (
            lambda d: d["jobs"]["plan"]["allowed"].remove("claude:claude-opus-5-5"),
            "Plan a goal uses claude:claude-opus-5-5, which is not in its allowed models",
        ),
        (lambda d: d["jobs"].update(dance={"models": ["claude:claude-opus-5-5"]}), "jobs.dance is not a job"),
    ],
)
def test_a_models_document_is_refused_with_what_to_do(client, change, reason):
    document = client.get("/v1/config/ai_models").json()["document"]
    change(document)

    refused = client.put("/v1/config/ai_models", json={"document": document})

    assert refused.status_code == 422
    assert any(reason in r for r in refused.json()["detail"]["reasons"]), refused.json()


def test_a_profile_a_job_runs_on_cannot_be_removed(client):
    profiles = client.get("/v1/config/profiles").json()["document"]
    del profiles["profiles"]["pi-plan"]

    refused = client.put("/v1/config/profiles", json={"document": profiles})

    assert refused.status_code == 422
    assert any("plan still runs on the profile pi-plan" in r for r in refused.json()["detail"]["reasons"])


def test_the_planner_starts_when_the_saved_planning_names_no_embedding_model(client, monkeypatch):
    """Production's case: a planning configuration saved before the embedding setting uses the file's model.
    The models document made from it has none for that job, and must not blank the file's: the planner
    refused to start."""
    from meta_harness.planner import drafting, fix_issue, planning, similar_goals, sizing

    monkeypatch.setenv(store.SOURCE_ENV, "db")
    saved = client.get("/v1/config/planning").json()["document"]
    saved.pop("similar_goals", None)
    for section in ("overview", "narratives"):
        saved.pop(section, None)
    assert client.put("/v1/config/planning", json={"document": saved}).status_code == 200
    with db.connect(autocommit=True) as conn:
        conn.execute("DELETE FROM config.active WHERE kind = 'ai_models'")
        conn.execute("DELETE FROM config.config_version WHERE kind = 'ai_models'")
    store._cache.clear()
    # The document as the first deploy made it, before the file's embedding model was read into it.
    made = client.get("/v1/config/ai_models").json()["document"]
    made["jobs"]["similar_goals"]["models"] = []
    with db.connect(autocommit=True) as conn:
        conn.execute("UPDATE config.config_version SET document = %s WHERE kind = 'ai_models'", (json.dumps(made),))
    store._cache.clear()

    for module in (drafting, sizing, fix_issue, planning, similar_goals):
        module.check_settings()
    assert similar_goals.settings()["model"] == "openai:text-embedding-3-small"
    # And the document can be saved as it is.
    assert client.put("/v1/config/ai_models", json={"document": made}).status_code == 200


def test_the_turns_a_task_may_use_by_size_are_checked_on_save_and_default_when_left_out():
    from meta_harness.config import kinds

    assert kinds.check_turn_limits(None) == [] and kinds.check_turn_limits({"medium": 150}) == []
    reasons = kinds.check_turn_limits({"medium": 0, "huge": 5, "small": True})
    assert len(reasons) == 3 and all(r.startswith("max_turns_by_size") for r in reasons)
    assert kinds.check_turn_limits([1]) != []
    assert kinds.max_turns_for({}, "medium") == 200, "a policy from before the setting reads the default"
    assert kinds.max_turns_for({"max_turns_by_size": {"medium": 150}}, "medium") == 150
    assert kinds.max_turns_for({"max_turns_by_size": {"medium": "lots"}}, "medium") == 200
    assert kinds.max_turns_for({}, None) is None, "a task with no sized issue has no turn limit"
    shipped = kinds.KINDS["task_policy"].seed()
    assert shipped["max_turns_by_size"] == kinds.DEFAULT_MAX_TURNS and kinds.check_task_policy(shipped) == []


def test_a_tiers_save_is_refused_while_services_read_the_tiers_from_ai_models(client):
    """2026-12-06: the easy tier was saved to tiers v4, and production kept routing on two tiers, since services
    read the AI models router. A save nobody reads is refused, with where to save instead."""
    document = copy.deepcopy(client.get("/v1/config/tiers").json()["document"])
    document["tiers"][0]["thinking"] = "high"

    refused = client.put("/v1/config/tiers", json={"document": document})

    assert refused.status_code == 409
    assert "Configuration, AI models" in str(refused.json()["detail"])
    assert client.get("/v1/config/tiers").json()["version"] == 1
    assert client.post("/v1/config/tiers/rollback", json={"version": 1}).status_code == 409
