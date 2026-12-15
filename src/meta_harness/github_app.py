"""GitHub App authentication for every code-host call the control plane makes.

Each repo owner has one GitHub App, which an operator creates and installs on
that owner's repos. MH_GITHUB_APPS lists them as `owner=app_id:key_file`
pairs separated by commas, for example

    MH_GITHUB_APPS=owner=123456:~/.config/meta-harness/github-app.pem

A call asks for an installation token scoped to one repo and the permissions
it needs: a run's clone gets `contents: read` only, and a push gets
`contents: write`. Tokens are cached until five minutes before they expire.
No token is ever written to disk.
"""

import asyncio
import base64
import shutil
import subprocess
import time
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any

import httpx

from meta_harness import remote
from meta_harness.said import capped
import jwt
from meta_harness import errors
from meta_harness import environment
from meta_harness.local_clis import tools as local_tools

API = "https://api.github.com"
# Refresh a cached token this long before GitHub expires it.
TOKEN_MARGIN_SECONDS = 300


class GitHubAppError(errors.OutsideError, RuntimeError):
    """A GitHub App call failed. `retryable` is False when repeating it would fail the same way."""

    def __init__(self, message: str, retryable: bool = True, status: int | None = None) -> None:
        super().__init__(message)
        self.retryable = retryable
        self.status = status


class AppNotSet(errors.SettingError, GitHubAppError):
    """The deployment's GitHub App setting is missing or unreadable: an admin fixes the deployment's settings."""

    fix_at = "environment:MH_GITHUB_APPS"

    def __init__(self, message: str) -> None:
        super().__init__(message, retryable=False)


@dataclass(frozen=True)
class AppConfig:
    owner: str
    app_id: str
    key_file: Path


def permissions_page(app: dict[str, Any]) -> str:
    """The page where an App's permissions are granted, from what `GET /app` answers. An App that an organization
    owns is under that organization's settings, and one a person owns is under their own. "" when the answer
    names no App."""
    slug = str(app.get("slug") or "")
    owner = app.get("owner") or {}
    if not slug:
        return ""
    if owner.get("type") == "Organization" and owner.get("login"):
        return f"https://github.com/organizations/{owner['login']}/settings/apps/{slug}/permissions"
    return f"https://github.com/settings/apps/{slug}/permissions"


def parse_apps(value: str) -> dict[str, AppConfig]:
    """`owner=app_id:key_file,...` to {owner: AppConfig}. A malformed entry raises ValueError."""
    apps: dict[str, AppConfig] = {}
    for entry in filter(None, (part.strip() for part in value.split(","))):
        owner, sep, rest = entry.partition("=")
        app_id, sep2, key_file = rest.partition(":")
        if not (sep and sep2 and owner and app_id.isdigit() and key_file):
            raise ValueError(f"a MH_GITHUB_APPS entry is owner=app_id:key_file, not {entry!r}")
        apps[owner.lower()] = AppConfig(owner, app_id, Path(key_file).expanduser())
    return apps


def apps_from_env() -> dict[str, AppConfig]:
    return parse_apps(environment.MH_GITHUB_APPS())


class GitHubApps:
    """Installation tokens and REST calls for the repos the configured apps are installed on."""

    def __init__(self, apps: dict[str, AppConfig] | None = None, transport: httpx.AsyncBaseTransport | None = None):
        self.apps = apps if apps is not None else apps_from_env()
        self._transport = transport
        self._installations: dict[str, int] = {}
        self._tokens: dict[tuple, tuple[str, float]] = {}
        self._lock = asyncio.Lock()

    def app_for(self, repo: str) -> AppConfig:
        """The App for the repo's owner.

        Raises:
            AppNotSet: The deployment names no App for the owner.
        """
        owner = repo.split("/", 1)[0].lower()
        app = self.apps.get(owner)
        if app is None:
            raise AppNotSet(f"no GitHub App for {owner}: add {owner}=<app id>:<key file> to MH_GITHUB_APPS")
        return app

    def _jwt(self, app: AppConfig) -> str:
        try:
            key = app.key_file.read_text()
        except OSError as err:
            raise AppNotSet(f"cannot read the GitHub App key {app.key_file}: {err}. Restore the key file") from err
        now = int(time.time())
        return jwt.encode({"iat": now - 60, "exp": now + 540, "iss": app.app_id}, key, algorithm="RS256")

    def _client(self, auth: str) -> remote.Remote:
        return client(auth, self._transport)

    async def token(self, repo: str, permissions: dict[str, str]) -> str:
        """An installation token for one repo with exactly these permissions."""
        app = self.app_for(repo)
        key = (repo.lower(), tuple(sorted(permissions.items())))
        async with self._lock:
            cached = self._tokens.get(key)
            if cached and cached[1] - TOKEN_MARGIN_SECONDS > time.time():
                return cached[0]
            async with self._client(f"Bearer {self._jwt(app)}") as http:
                installation = self._installations.get(repo.lower())
                if installation is None:
                    found = await _call(http, "GET", f"/repos/{repo}/installation")
                    installation = int(found["id"])
                    self._installations[repo.lower()] = installation
                name = repo.split("/", 1)[1]
                minted = await _call(
                    http,
                    "POST",
                    f"/app/installations/{installation}/access_tokens",
                    json={"repositories": [name], "permissions": permissions},
                )
            expires = datetime.fromisoformat(minted["expires_at"].replace("Z", "+00:00")).timestamp()
            self._tokens[key] = (minted["token"], expires)
            return minted["token"]

    async def may(self, repo: str, permission: str) -> bool:
        """Whether the App's installation on the repo grants writing this, such as `workflows`."""
        async with self._client(f"Bearer {self._jwt(self.app_for(repo))}") as http:
            found = await _call(http, "GET", f"/repos/{repo}/installation")
        return (found.get("permissions") or {}).get(permission) == "write"

    async def pages(self) -> dict[str, str]:
        """Each configured App's permissions page, by the owner whose repos it is configured for. An App that
        cannot be read is left out, so one broken key does not hide the others' pages."""
        found: dict[str, str] = {}
        for owner, app in self.apps.items():
            try:
                async with self._client(f"Bearer {self._jwt(app)}") as http:
                    page = permissions_page((await _call(http, "GET", "/app")) or {})
            except GitHubAppError:
                continue
            if page:
                found[owner] = page
        return found

    async def granted(self) -> dict[str, dict[str, str]]:
        """What each configured App's installation grants, by the owner whose repos it is configured for: each
        permission with its level, as the installation accepted it. An App that cannot be read, or is not
        installed for its owner, is left out, so System health keeps its last answer for it (health/checks.py)."""
        found: dict[str, dict[str, str]] = {}
        for owner, app in self.apps.items():
            try:
                async with self._client(f"Bearer {self._jwt(app)}") as http:
                    installations = await _call(http, "GET", "/app/installations", params={"per_page": 100})
            except GitHubAppError:
                continue
            for installation in installations or []:
                if str((installation.get("account") or {}).get("login") or "").lower() == owner.lower():
                    found[owner] = {str(k): str(v) for k, v in (installation.get("permissions") or {}).items()}
        return found

    async def installed(self) -> list[dict[str, Any]]:
        """Every repo each configured app is installed on, with the page that installs the app on more.

        Each entry is {name, private, install_url}. An app that cannot be read is skipped, so one
        broken key does not hide the other owners' repos.
        """
        found: list[dict[str, Any]] = []
        for app in self.apps.values():
            try:
                async with self._client(f"Bearer {self._jwt(app)}") as http:
                    install_url = ((await _call(http, "GET", "/app")) or {}).get("html_url", "") + "/installations/new"
                    installations = await _call(http, "GET", "/app/installations", params={"per_page": 100})
                    for installation in installations or []:
                        minted = await _call(
                            http,
                            "POST",
                            f"/app/installations/{installation['id']}/access_tokens",
                            json={"permissions": {"metadata": "read"}},
                        )
                        async with self._client(f"token {minted['token']}") as repos_http:
                            page = 1
                            while True:
                                listed = await _call(
                                    repos_http,
                                    "GET",
                                    "/installation/repositories",
                                    params={"per_page": 100, "page": page},
                                )
                                batch = listed.get("repositories", [])
                                found += [
                                    {
                                        "name": r["full_name"],
                                        "private": r.get("private", False),
                                        "install_url": install_url,
                                    }
                                    for r in batch
                                ]
                                if len(batch) < 100:
                                    break
                                page += 1
            except GitHubAppError:
                continue
        return found

    async def call(self, repo: str, permissions: dict[str, str], method: str, path: str, **kwargs: Any) -> Any:
        """A REST call on the repo's installation token."""
        token = await self.token(repo, permissions)
        async with self._client(f"token {token}") as http:
            return await _call(http, method, path, **kwargs)


class NoLogin(AppNotSet):
    """The person at the machine has no GitHub sign-in Muxxy can use: they sign in, or set a GitHub App."""


# The GitHub command line program, whose sign-in a run on one machine uses.
LOGIN_PROGRAM = "gh"
LOGIN_SECONDS = 20
# How long a sign-in read from the program is used before it is read again.
LOGIN_KEPT_SECONDS = 300
# The most pages of the person's repos listed for Add repository, 100 to a page.
LOGIN_REPO_PAGES = 10
HOW_TO_SIGN_IN = "Run `gh auth login` in a terminal, or set MH_GITHUB_APPS to use a GitHub App"


def _login(argv: list[str]) -> str:
    """What one command of the GitHub program prints, both streams: its sign-in's token or its status.

    Raises:
        NoLogin: The program is not installed, did not answer, or has no sign-in.
    """
    program = shutil.which(LOGIN_PROGRAM, path=environment.PATH() or None)
    if program is None:
        raise NoLogin(f"Muxxy uses your GitHub sign-in on this machine, and `gh` is not installed. {HOW_TO_SIGN_IN}")
    try:
        ran = subprocess.run(
            [program, *argv],
            capture_output=True,
            text=True,
            timeout=LOGIN_SECONDS,
            stdin=subprocess.DEVNULL,
            env=environment.for_child(),
        )
    except (OSError, subprocess.TimeoutExpired) as err:
        raise NoLogin(f"Muxxy could not ask `gh` for your GitHub sign-in: {err}. {HOW_TO_SIGN_IN}") from err
    if ran.returncode != 0:
        raise NoLogin(f"Muxxy uses your GitHub sign-in on this machine, and `gh` has none. {HOW_TO_SIGN_IN}")
    return ran.stdout + ran.stderr


def check_login() -> None:
    """Raises NoLogin, with what to do, unless the GitHub program holds a sign-in."""
    _login(["auth", "token"])


class PersonLogin(GitHubApps):
    """GitHub as the person at the machine, for a run on one machine with no GitHub App set
    (docs/technical-design.md, "Running on one machine").

    Every call uses the sign-in the GitHub command line program holds, so Muxxy reaches the repos the person
    can and asks for no App to be created or installed. The token is read from the program when needed, kept
    in memory for five minutes and never written anywhere. A permission asked of a token is not narrowed: the
    sign-in has the person's whole access.
    """

    def __init__(self, transport: httpx.AsyncBaseTransport | None = None) -> None:
        super().__init__({}, transport)
        self._kept: tuple[str, float] | None = None

    def app_for(self, repo: str) -> AppConfig:
        """Nothing to refuse: the person's sign-in covers every owner, and GitHub says which repos it reaches."""
        return AppConfig(repo.split("/", 1)[0].lower(), "", Path())

    def _token(self) -> str:
        if self._kept and self._kept[1] > time.time():
            return self._kept[0]
        token = _login(["auth", "token"]).strip().splitlines()[0:1]
        if not token:
            raise NoLogin(f"Muxxy uses your GitHub sign-in on this machine, and `gh` has none. {HOW_TO_SIGN_IN}")
        self._kept = (token[0].strip(), time.time() + LOGIN_KEPT_SECONDS)
        return self._kept[0]

    async def token(self, repo: str, permissions: dict[str, str]) -> str:
        """The person's token, whatever the repo and the permissions."""
        return await asyncio.to_thread(self._token)

    async def may(self, repo: str, permission: str) -> bool:
        """Whether the sign-in may write this. Only a workflow file needs a scope of its own, which the program
        asks for when a person signs in; a sign-in that lists no scopes is taken not to have it."""
        if permission != "workflows":
            return True
        said = await asyncio.to_thread(_login, ["auth", "status"])
        return any("scopes" in line.lower() and "workflow" in line for line in said.splitlines())

    async def pages(self) -> dict[str, str]:
        """No App, so no App's page."""
        return {}

    async def granted(self) -> dict[str, dict[str, str]]:
        """No App, so no installation's grants."""
        return {}

    async def installed(self) -> list[dict[str, Any]]:
        """The repos the person can push to, newest work first: what Add repository offers. Each entry is
        {name, private, install_url}, with no page to install anything.

        Raises:
            GitHubAppError: The sign-in is missing or GitHub refused the read, so the page says why.
        """
        found: list[dict[str, Any]] = []
        token = await asyncio.to_thread(self._token)
        async with self._client(f"token {token}") as http:
            for page in range(1, LOGIN_REPO_PAGES + 1):
                batch = await _call(
                    http, "GET", "/user/repos", params={"per_page": 100, "page": page, "sort": "pushed"}
                )
                found += [
                    {"name": r["full_name"], "private": r.get("private", False), "install_url": ""}
                    for r in batch or []
                    if (r.get("permissions") or {}).get("push") and not r.get("archived")
                ]
                if len(batch or []) < 100:
                    break
        return found


def as_person() -> bool:
    """Whether this deployment reaches GitHub as the person at the machine: a run on one machine, no App set."""
    return local_tools.enabled() and not environment.MH_GITHUB_APPS().strip()


def access(transport: httpx.AsyncBaseTransport | None = None) -> GitHubApps:
    """How this deployment reaches GitHub when a goal acts as no person: its GitHub Apps, or on one machine
    with no App set, the sign-in of the person at it."""
    if as_person():
        return PersonLogin(transport)
    return GitHubApps(transport=transport)


def client(auth: str, transport: httpx.AsyncBaseTransport | None = None) -> remote.Remote:
    """GitHub's REST API, signed with `auth`: an App's JWT, an installation's token or a person's."""
    signed = {"Authorization": auth, "Accept": "application/vnd.github+json", "X-GitHub-Api-Version": "2022-11-28"}
    return remote.connect("github", API, signed, transport=transport)


async def _call(http: remote.Remote, method: str, path: str, **kwargs: Any) -> Any:
    try:
        return await http.call(method, path, **kwargs)
    except remote.Unreachable as err:
        raise GitHubAppError(f"GitHub {method} {path}: {err.__cause__}") from err
    except remote.Refused as err:
        rate_limited = err.status in (403, 429) and err.headers.get("x-ratelimit-remaining") == "0"
        raise GitHubAppError(
            f"GitHub {method} {path} answered {err.status}: {capped(err.body)}",
            retryable=err.status >= 500 or rate_limited,
            status=err.status,
        ) from err


def git_auth_env(token: str) -> dict[str, str]:
    """Environment that makes one git command send the token to github.com, without storing it anywhere."""
    basic = base64.b64encode(f"x-access-token:{token}".encode()).decode()
    return {
        "GIT_CONFIG_COUNT": "1",
        "GIT_CONFIG_KEY_0": "http.https://github.com/.extraheader",
        "GIT_CONFIG_VALUE_0": f"AUTHORIZATION: basic {basic}",
        "GIT_TERMINAL_PROMPT": "0",
    }
