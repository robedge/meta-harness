"""What a deployment that runs on the installed tools starts with: its profiles and its models document."""

import json

from meta_harness.config import ai_models, kinds
from meta_harness.config.kinds import KINDS
from meta_harness.local_clis import defaults, tools
from meta_harness.run_service import routing


def others() -> dict:
    return {kind: KINDS[kind].seed() for kind in ("profiles", "skills", "tiers", "planning", "task_policy")}


def test_the_first_models_document_names_only_the_tools_and_passes_the_models_check(fakes):
    fakes.install("claude")

    document = ai_models.seed()

    assert ai_models.check(document, others()) == []
    assert all(tools.is_local(model.partition(":")[0]) for model in ai_models.named(document))
    assert ai_models.classifiers(document["router"]) == []
    for tier in document["router"]["tiers"]:
        for pair in tier["models"]:
            assert routing.runner_error(routing.pinned(pair)) is None, pair


def test_every_job_names_every_tool_so_any_one_of_them_is_enough(fakes):
    held = json.loads(defaults.MODELS_PATH.read_text())
    engines = {tool.engine for tool in tools.every().values()}

    for name, models in held["tiers"].items():
        assert {m.split("/")[1].split(":")[0] for m in models} == engines, name
    for name, job in held["jobs"].items():
        if job["models"]:
            assert {m.split(":")[0] for m in job["models"]} == engines, name


def test_a_review_has_a_second_model_of_the_authors_own_tool(fakes):
    # Muxxy skips a reviewer that is the model that wrote the change, so one tool alone needs two models there.
    reviewers = json.loads(defaults.MODELS_PATH.read_text())["jobs"]["pr_review"]["models"]

    assert len({m for m in reviewers if m.startswith("cli-claude:")}) >= 2


def test_the_local_profiles_join_the_deployments_own_and_pass_the_profiles_check(fakes):
    profiles = kinds.seed_profiles()

    assert {"pi-lean", "local-lean", "local-careful", "local-review", "local-plan"} <= set(profiles["profiles"])
    assert kinds.check_profiles(profiles, others()) == []
    assert "submit_review" in profiles["profiles"]["local-review"]["tools"]
    assert "create_issue" in profiles["profiles"]["local-plan"]["tools"]


def test_a_deployment_that_does_not_use_the_tools_starts_as_before(fakes, monkeypatch):
    monkeypatch.setenv("MH_LOCAL_TOOLS", "off")

    assert not any(name.startswith("local-") for name in kinds.seed_profiles()["profiles"])
    assert not any(tools.is_local(model.partition(":")[0]) for model in ai_models.named(ai_models.seed()))


def test_a_job_asks_the_first_tool_that_is_ready(fakes):
    fakes.install("codex")

    assert ai_models._ready(["cli-claude:haiku", "cli-codex:default", "claude:some-model"]) == [
        "cli-codex:default",
        "claude:some-model",
    ]
    # With no tool ready, the list stays whole: the call then says what its tool needs.
    assert ai_models._ready(["cli-claude:haiku", "cli-cursor:default"]) == ["cli-claude:haiku", "cli-cursor:default"]
