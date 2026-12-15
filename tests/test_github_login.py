"""GitHub as the person at the machine: a run on one machine with no GitHub App uses the sign-in `gh` holds.

A stand-in `gh` answers here, and GitHub is a mock transport: no test asks the real program or GitHub.
"""

import asyncio
import stat
from pathlib import Path

import httpx
import pytest

from meta_harness import github_app
from meta_harness.github_app import GitHubApps, NoLogin, PersonLogin

GH = """#!/bin/sh
echo "$@" >> "$FAKE_GH_LOG"
[ -f "$FAKE_GH_OUT" ] || exit 1
case "$1 $2" in
  "auth token") echo "person-token" ;;
  "auth status") cat "$FAKE_GH_OUT" ;;
esac
"""


@pytest.fixture
def gh(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """A `gh` on PATH that is signed in while its status file is there. Returns that file."""
    program = tmp_path / "bin" / "gh"
    program.parent.mkdir()
    program.write_text(GH)
    program.chmod(program.stat().st_mode | stat.S_IXUSR)
    status = tmp_path / "status"
    status.write_text("  - Token scopes: 'gist', 'read:org', 'repo', 'workflow'\n")
    monkeypatch.setenv("PATH", f"{program.parent}:/usr/bin:/bin")
    monkeypatch.setenv("FAKE_GH_OUT", str(status))
    monkeypatch.setenv("FAKE_GH_LOG", str(tmp_path / "log"))
    return status


def test_one_machine_with_no_app_reaches_github_as_the_person(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv("MH_LOCAL_TOOLS", "on")
    monkeypatch.delenv("MH_GITHUB_APPS", raising=False)
    assert isinstance(github_app.access(), PersonLogin)


def test_an_app_that_is_set_is_used_and_so_is_one_everywhere_else(monkeypatch: pytest.MonkeyPatch, tmp_path: Path):
    monkeypatch.setenv("MH_LOCAL_TOOLS", "on")
    monkeypatch.setenv("MH_GITHUB_APPS", f"acme=1:{tmp_path / 'key.pem'}")
    assert type(github_app.access()) is GitHubApps
    monkeypatch.setenv("MH_LOCAL_TOOLS", "off")
    monkeypatch.delenv("MH_GITHUB_APPS")
    assert type(github_app.access()) is GitHubApps


def test_every_call_uses_the_persons_token_which_is_read_once(gh: Path, tmp_path: Path):
    seen: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request.headers["Authorization"])
        return httpx.Response(200, json={"default_branch": "main"})

    login = PersonLogin(httpx.MockTransport(handler))
    assert asyncio.run(login.token("acme/app", {"contents": "write"})) == "person-token"
    assert asyncio.run(login.call("acme/app", {"contents": "read"}, "GET", "/repos/acme/app")) == {
        "default_branch": "main"
    }
    assert seen == ["token person-token"]
    assert (tmp_path / "log").read_text().splitlines() == ["auth token"]
    # No owner needs an App.
    assert login.app_for("Other/repo").owner == "other"


def test_add_repository_offers_what_the_person_can_push_to(gh: Path):
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.path == "/user/repos"
        return httpx.Response(
            200,
            json=[
                {"full_name": "acme/app", "private": True, "permissions": {"push": True}},
                {"full_name": "acme/read-only", "permissions": {"push": False}},
                {"full_name": "acme/old", "permissions": {"push": True}, "archived": True},
            ],
        )

    found = asyncio.run(PersonLogin(httpx.MockTransport(handler)).installed())
    assert found == [{"name": "acme/app", "private": True, "install_url": ""}]


def test_a_workflow_file_needs_the_sign_ins_workflow_scope(gh: Path):
    login = PersonLogin()
    assert asyncio.run(login.may("acme/app", "workflows")) is True
    gh.write_text("  - Token scopes: 'gist', 'read:org', 'repo'\n")
    assert asyncio.run(login.may("acme/app", "workflows")) is False


def test_no_sign_in_says_what_to_run(gh: Path, monkeypatch: pytest.MonkeyPatch):
    gh.unlink()
    with pytest.raises(NoLogin, match="gh auth login"):
        asyncio.run(PersonLogin().token("acme/app", {}))
    monkeypatch.setenv("PATH", "/nonexistent")
    with pytest.raises(NoLogin, match="is not installed"):
        github_app.check_login()
