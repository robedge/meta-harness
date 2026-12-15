"""Finding the installed tools, their sign-in and their models, against fake programs."""

import pytest

from meta_harness.config import models as catalog
from meta_harness.local_clis import detect, models, tools


def state(name: str) -> str:
    return detect.status_of(name, fresh=True).state


def test_a_tool_that_is_not_installed_says_how_to_install_it(fakes):
    status = detect.status_of("codex", fresh=True)

    assert status.state == detect.MISSING
    assert "not installed" in status.said and "npm install -g @openai/codex" in status.said


def test_each_installed_and_signed_in_tool_is_ready(fakes):
    fakes.install("claude", "codex", "cursor-agent")

    assert [s.state for s in detect.check_all(fresh=True)] == [detect.READY] * 3
    assert detect.status_of("claude").version == "2099.1.1"
    assert detect.status_of("cursor").program.endswith("cursor-agent")


def test_cursor_is_found_under_its_second_name(fakes):
    fakes.install("agent")

    assert detect.status_of("cursor", fresh=True).program.endswith("/agent")


@pytest.mark.parametrize("name, program", [("claude", "claude"), ("codex", "codex"), ("cursor", "cursor-agent")])
def test_a_signed_out_tool_says_how_to_sign_in(fakes, monkeypatch, name, program):
    fakes.install(program)
    monkeypatch.setenv("FAKE_SIGNED_IN", "no")

    status = detect.status_of(name, fresh=True)

    assert status.state == detect.SIGNED_OUT
    assert tools.every()[name].sign_in in status.said


def test_an_old_tool_says_which_version_it_needs(fakes, monkeypatch):
    fakes.install("claude")
    monkeypatch.setenv("FAKE_VERSION", "1.0.3")

    status = detect.status_of("claude", fresh=True)

    assert status.state == detect.TOO_OLD and "2.0.0" in status.said


def test_a_state_is_kept_for_a_while_and_read_again_when_asked(fakes, monkeypatch):
    fakes.install("claude")
    assert state("claude") == detect.READY
    monkeypatch.setenv("FAKE_SIGNED_IN", "no")

    assert detect.status_of("claude").state == detect.READY
    assert state("claude") == detect.SIGNED_OUT


def test_codex_and_cursor_list_their_own_models(fakes):
    fakes.install("codex", "cursor-agent")

    listed = {t["tool"]: t for t in models.listed(fresh=True)}

    assert [m["pair"] for m in listed["codex"]["models"]] == ["cli-codex:default", "cli-codex:big", "cli-codex:small"]
    assert [m["id"] for m in listed["cursor"]["models"]] == ["default", "smart", "fast"]
    assert listed["claude"]["models"] == [] and listed["claude"]["state"] == detect.MISSING


def test_claude_code_offers_the_config_files_models(fakes):
    fakes.install("claude")

    assert [m["id"] for m in models.offered(tools.every()["claude"]).models] == ["default", "opus", "sonnet", "haiku"]


def test_the_catalog_holds_the_tools_models_only_when_the_deployment_uses_them(fakes, monkeypatch):
    fakes.install("claude")
    names = {m["name"] for m in catalog.local_catalog()}

    # A tool that is not ready keeps the config file's models, so a saved pair that names it is still known.
    assert {"cli-claude:opus", "cli-claude:default", "cli-codex:default", "cli-cursor:default"} <= names
    assert all(m["input_per_1m"] == "0" for m in catalog.local_catalog())

    monkeypatch.setenv("MH_LOCAL_TOOLS", "off")
    assert catalog.local_catalog() == []


def test_a_bad_setting_stops_the_service(monkeypatch):
    monkeypatch.setenv("MH_LOCAL_TOOLS", "yes please")

    with pytest.raises(RuntimeError, match="MH_LOCAL_TOOLS"):
        tools.check_setting()


def test_a_pair_that_names_a_tool_is_refused_while_tools_are_off(monkeypatch):
    monkeypatch.setenv("MH_LOCAL_TOOLS", "off")

    with pytest.raises(tools.ToolsOff):
        tools.allowed("cli-claude")
    assert tools.is_local("cli-codex") and not tools.is_local("claude")
