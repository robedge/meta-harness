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
