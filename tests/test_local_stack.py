"""`mh local`: the settings it gives the services, and what it reads from a .env file."""

from meta_harness import local_stack


def test_a_dot_env_file_gives_its_settings_without_comments_quotes_or_export(tmp_path):
    path = tmp_path / ".env"
    path.write_text(
        '# a comment\nMH_GITHUB_APPS=acme=1:~/key.pem\nexport NAME="quoted value"\n\nEMPTY=\nnot a setting\n'
    )

    assert local_stack.dot_env(path) == {"MH_GITHUB_APPS": "acme=1:~/key.pem", "NAME": "quoted value", "EMPTY": ""}
    assert local_stack.dot_env(tmp_path / "none") == {}


def test_the_services_run_on_the_installed_tools_and_read_their_models_from_the_database():
    found = local_stack.settings({})

    assert found["MH_LOCAL_TOOLS"] == "on" and found["MH_CONFIG_SOURCE"] == "db"
    assert found["MH_CONSOLE_OPERATORS"] == found["MH_CONSOLE_ADMINS"] == found["MH_CONSOLE_DEV_IDENTITY"]


def test_a_setting_the_person_gave_wins_and_an_empty_one_does_not():
    found = local_stack.settings({"MH_CONSOLE_DEV_IDENTITY": "ada@example.com", "TEMPORAL_ADDRESS": "", "X": "1"})

    assert found["MH_CONSOLE_DEV_IDENTITY"] == "ada@example.com" and found["MH_CONSOLE_OPERATORS"] == "ada@example.com"
    assert found["TEMPORAL_ADDRESS"] == "localhost:7233" and found["X"] == "1"


def test_a_port_nothing_listens_on_is_not_listening():
    assert not local_stack.listening(1)


FAKE_DOCKER = """#!/bin/sh
echo "$@" >> "$FAKE_DOCKER_LOG"
case "$1 $2" in
  "info ") exit "${FAKE_DOCKER_DOWN:-0}" ;;
  "compose ps") [ -f "$FAKE_DOCKER_STATE.$5" ] && echo "$5"; exit 0 ;;
  "inspect --format") cat "$FAKE_DOCKER_STATE.$4"; exit 0 ;;
  "compose up") echo true > "$FAKE_DOCKER_STATE.$5"; exit 0 ;;
esac
"""


def docker(tmp_path, monkeypatch):
    """A stand-in for Docker that keeps the container's state in a file, and the Stack that would use it."""
    path = tmp_path / "docker"
    path.write_text(FAKE_DOCKER)
    path.chmod(0o755)
    state, log = tmp_path / "state", tmp_path / "docker.log"
    monkeypatch.setenv("FAKE_DOCKER_STATE", str(state))
    monkeypatch.setenv("FAKE_DOCKER_LOG", str(log))
    monkeypatch.setattr(local_stack, "program", lambda name, more=(): str(path) if name == "docker" else None)
    monkeypatch.delenv("MH_DATABASE_URL", raising=False)
    import os

    return local_stack.Stack(dict(os.environ)), state, log


def test_the_first_launch_makes_the_container_and_a_later_one_starts_it_when_it_is_stopped(
    tmp_path, monkeypatch, capsys
):
    stack, state, log = docker(tmp_path, monkeypatch)

    local_stack.start_postgres(stack)
    assert "made the Postgres container and started it" in capsys.readouterr().out
    assert stack.env["MH_DATABASE_URL"].endswith(":5444/mh")

    tmp_path.joinpath("state.postgres").write_text("false\n")
    local_stack.start_postgres(local_stack.Stack({k: v for k, v in stack.env.items() if k != "MH_DATABASE_URL"}))
    assert "started the Postgres container" in capsys.readouterr().out

    local_stack.start_postgres(local_stack.Stack({k: v for k, v in stack.env.items() if k != "MH_DATABASE_URL"}))
    assert "already running" in capsys.readouterr().out
    assert log.read_text().count("compose up --detach --wait postgres") == 3
    assert stack.postgres is None, "the container stays when the command stops"


def test_docker_that_is_not_running_says_to_start_it(tmp_path, monkeypatch):
    import pytest

    stack, _, _ = docker(tmp_path, monkeypatch)
    monkeypatch.setenv("FAKE_DOCKER_DOWN", "1")
    stack.env["FAKE_DOCKER_DOWN"] = "1"

    with pytest.raises(local_stack.CannotStart, match="Start Docker"):
        local_stack.start_postgres(stack)


def test_a_database_the_person_names_is_used_and_docker_is_left_alone(tmp_path, monkeypatch):
    stack, _, log = docker(tmp_path, monkeypatch)
    stack.env["MH_DATABASE_URL"] = "postgresql://me@db.example/mine"

    local_stack.start_postgres(stack)

    assert not log.exists() and stack.env["MH_DATABASE_URL"] == "postgresql://me@db.example/mine"


def test_temporal_runs_in_a_container_made_once_and_started_when_it_is_stopped(tmp_path, monkeypatch, capsys):
    stack, _, log = docker(tmp_path, monkeypatch)
    stack.env["TEMPORAL_ADDRESS"] = "localhost:1"
    monkeypatch.setattr(local_stack, "listening", lambda port: False)

    local_stack.start_temporal(stack)
    assert "made the Temporal container and started it, on port 1" in capsys.readouterr().out

    tmp_path.joinpath("state.temporal").write_text("false\n")
    local_stack.start_temporal(stack)
    assert "started the Temporal container" in capsys.readouterr().out
    assert log.read_text().count("compose up --detach --wait temporal") == 2
    assert not stack.children, "no Temporal program is started beside the container"


def test_a_temporal_server_of_the_persons_own_is_used_as_it_is(tmp_path, monkeypatch, capsys):
    stack, _, log = docker(tmp_path, monkeypatch)
    stack.env["TEMPORAL_ADDRESS"] = "localhost:7233"
    monkeypatch.setattr(local_stack, "listening", lambda port: True)

    local_stack.start_temporal(stack)

    assert "using the Temporal server already on localhost:7233" in capsys.readouterr().out
    assert "compose up" not in log.read_text()


def test_the_compose_file_holds_both_containers_and_temporal_listens_on_this_machine_alone():
    import yaml

    held = yaml.safe_load((local_stack.REPO_ROOT / "compose.yaml").read_text())

    assert {"postgres", "temporal"} <= set(held["services"])
    assert held["services"]["temporal"]["ports"] == ["127.0.0.1:${MH_TEMPORAL_PORT:-7233}:7233"]
    assert "@sha256:" in held["services"]["temporal"]["image"]


def test_the_console_opens_in_the_browser_and_a_machine_without_one_is_no_failure(monkeypatch):
    opened: list[str] = []
    monkeypatch.setattr(local_stack.webbrowser, "open", lambda address: opened.append(address) or True)
    assert local_stack.open_console("http://127.0.0.1:8300") is True
    assert opened == ["http://127.0.0.1:8300"]

    def none(address: str) -> bool:
        raise local_stack.webbrowser.Error("no browser")

    monkeypatch.setattr(local_stack.webbrowser, "open", none)
    assert local_stack.open_console("http://127.0.0.1:8300") is False


def test_the_console_is_built_again_when_its_source_changed_and_not_otherwise(tmp_path, monkeypatch, capsys):
    console = tmp_path / "console"
    (console / "dist").mkdir(parents=True)
    (console / "dist" / "index.html").write_text("old")
    ran: list[str] = []
    monkeypatch.setattr(local_stack, "REPO_ROOT", tmp_path)
    monkeypatch.setattr(local_stack, "program", lambda name, more=(): "npm")
    monkeypatch.setattr(local_stack, "_run", lambda argv, env, what, cwd=None: ran.append(what))
    monkeypatch.setattr(local_stack, "console_source", lambda: "tree-1")

    # A build with no note of its source is built again once, and the note is left.
    local_stack.build_console({})
    assert ran == ["install the console's packages", "build the console"]
    assert (console / "dist" / local_stack.BUILT_FROM).read_text().strip() == "tree-1"

    ran.clear()
    local_stack.build_console({})
    assert ran == []

    monkeypatch.setattr(local_stack, "console_source", lambda: "tree-2")
    local_stack.build_console({})
    assert ran == ["install the console's packages", "build the console"]
    assert "its source changed" in capsys.readouterr().out

    # Git cannot say: the build that is there stays.
    ran.clear()
    monkeypatch.setattr(local_stack, "console_source", lambda: "")
    local_stack.build_console({})
    assert ran == []
