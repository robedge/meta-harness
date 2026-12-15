"""Muxxy on one machine, from one command: `mh local`.

It starts what the services need (Postgres and the Temporal dev server, each in a Docker container it makes on
the first launch and starts on every later one), applies the migrations, builds the
console when it has no build, then starts the five services and one worker, and stays in the foreground until
Ctrl-C, which stops what it started. Runs and model calls go to the coding tools installed on this machine
(local_clis/), signed in as the person at it, so nothing here needs a model provider's key. The
two containers and their data stay when the command stops.

Every setting it gives the services is a default: one already in the environment, or in the repo's `.env`,
wins. A Postgres the person names with MH_DATABASE_URL is used as it is and never started or stopped here.
"""

import contextlib
import glob
import os
import shutil
import signal
import socket
import subprocess
import sys
import time
import webbrowser
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path

from meta_harness import environment, errors, github_app
from meta_harness.local_clis import detect
from meta_harness.run_service.paths import REPO_ROOT

STACK = REPO_ROOT / "stack"
HOST = "127.0.0.1"
POSTGRES_PORT = 5444
# In the console's build: the source it was built from, so a pull is seen (build_console).
BUILT_FROM = ".built-from"
TEMPORAL_PORT = 7233
# Each service and its port, in the order started: the edge last, since it forwards to the others.
SERVICES = (("events", 8301), ("tasks", 8302), ("planner", 8303), ("scheduler", 8304), ("edge", 8300))
START_SECONDS = 90.0
STOP_SECONDS = 10.0
# Where Postgres's programs are when they are not on the PATH: Debian's and Ubuntu's packages, Homebrew's kegs
# and Postgres.app.
POSTGRES_DIRS = (
    "/usr/lib/postgresql/*/bin",
    "/opt/homebrew/opt/postgresql@*/bin",
    "/usr/local/opt/postgresql@*/bin",
    "/Applications/Postgres.app/Contents/Versions/latest/bin",
)
# Who is signed in to the console, when the person named nobody: one operator, who is also the admin.
LOCAL_IDENTITY = "you@muxxy.local"


class CannotStart(errors.SettingError):
    """Something `mh local` needs is missing from this machine, or did not start."""


def _say(text: str) -> None:
    print(f"[local] {text}", flush=True)


def dot_env(path: Path) -> dict[str, str]:
    """The settings in a `.env` file: `NAME=value` lines, with comments, blank lines and `export` left out."""
    found: dict[str, str] = {}
    if not path.is_file():
        return found
    for raw in path.read_text(encoding="utf-8").splitlines():
        line = raw.strip().removeprefix("export ").strip()
        name, equals, value = line.partition("=")
        if not equals or not name or line.startswith("#"):
            continue
        value = value.strip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in "\"'":
            value = value[1:-1]
        found[name.strip()] = value
    return found


def settings(given: dict[str, str]) -> dict[str, str]:
    """What the services are started with, beside this process's environment: `given` (the environment and the
    `.env` file) over the defaults of a deployment on one machine."""
    defaults = {
        "MH_LOCAL_TOOLS": "on",
        # The models are picked in the console, so they are read from the database.
        "MH_CONFIG_SOURCE": "db",
        "TEMPORAL_ADDRESS": f"localhost:{TEMPORAL_PORT}",
        "RUNS_DIR": str(STACK / "runs"),
        "MH_LOCAL_REPO_ROOTS": str(STACK / "repos"),
        "MH_TASK_API_KEYS": "local:local-task-key",
        "MH_TASK_API_KEY": "local-task-key",
        "MH_SERVICE_KEYS": "local-service:local-service-key",
        "MH_SERVICE_KEY": "local-service-key",
        "MH_OPERATOR_KEYS": "local-operator:local-operator-key",
        "MH_OPERATOR_KEY": "local-operator-key",
        "MH_CONSOLE_DEV_IDENTITY": LOCAL_IDENTITY,
        "MH_EVENTS_URL": f"http://{HOST}:8301",
        "MH_TASKS_URL": f"http://{HOST}:8302",
        "MH_PLANNER_URL": f"http://{HOST}:8303",
    }
    merged = {**defaults, **{name: value for name, value in given.items() if value}}
    identity = merged["MH_CONSOLE_DEV_IDENTITY"]
    merged.setdefault("MH_CONSOLE_OPERATORS", identity)
    merged.setdefault("MH_CONSOLE_ADMINS", identity)
    return merged


def listening(port: int) -> bool:
    """Whether something on this machine takes connections on the port."""
    with contextlib.suppress(OSError), socket.create_connection((HOST, port), timeout=0.5):
        return True
    return False


def program(name: str, more: tuple[str, ...] = ()) -> str | None:
    """A program's path: on the PATH the coding tools are found on, or in one of the folders `more` names."""
    found = shutil.which(name, path=detect.search_path())
    if found:
        return found
    for pattern in more:
        for folder in sorted(glob.glob(pattern), reverse=True):
            if os.access(Path(folder) / name, os.X_OK):
                return str(Path(folder) / name)
    return None


@dataclass
class Stack:
    """What this command started, so it can stop each."""

    env: dict[str, str]
    children: list[tuple[str, subprocess.Popen]] = field(default_factory=list)
    # The folder of the Postgres this command started, to stop it, and pg_ctl's path.
    postgres: tuple[str, str] | None = None

    def start(self, name: str, argv: list[str], cwd: Path = REPO_ROOT) -> subprocess.Popen:
        """Starts one long-running child, in a process group of its own, with its output in stack/<name>.log."""
        log = open(STACK / f"{name}.log", "ab")  # noqa: SIM115 - the child keeps it; it closes with the child
        child = subprocess.Popen(  # noqa: S603 - the arguments are this module's own
            argv, cwd=cwd, env=self.env, stdin=subprocess.DEVNULL, stdout=log, stderr=log, start_new_session=True
        )
        log.close()
        self.children.append((name, child))
        return child

    def wait_for(self, name: str, child: subprocess.Popen, ready: Callable[[], bool]) -> None:
        """Waits until a child is ready.

        Raises:
            CannotStart: It ended, or was not ready in time.
        """
        deadline = time.monotonic() + START_SECONDS
        while time.monotonic() < deadline:
            if ready():
                return
            if child.poll() is not None:
                raise CannotStart(f"{name} stopped while it started.", f"Read {STACK / f'{name}.log'}.")
            time.sleep(0.3)
        raise CannotStart(f"{name} was not ready after {int(START_SECONDS)} seconds.", f"Read {STACK / f'{name}.log'}.")

    def stop(self) -> None:
        """Stops every child, last started first, then the Postgres this command started."""
        for name, child in reversed(self.children):
            if child.poll() is None:
                with contextlib.suppress(ProcessLookupError, PermissionError):
                    os.killpg(child.pid, signal.SIGTERM)
        deadline = time.monotonic() + STOP_SECONDS
        for name, child in reversed(self.children):
            try:
                child.wait(timeout=max(0.1, deadline - time.monotonic()))
            except subprocess.TimeoutExpired:
                with contextlib.suppress(ProcessLookupError, PermissionError):
                    os.killpg(child.pid, signal.SIGKILL)
                _say(f"{name} did not stop when asked, so it was ended")
        self.children.clear()
        if self.postgres:
            pg_ctl, folder = self.postgres
            subprocess.run([pg_ctl, "-D", folder, "-m", "fast", "-w", "stop"], capture_output=True, check=False)  # noqa: S603
            self.postgres = None


def _run(argv: list[str], env: dict[str, str], what: str, cwd: Path = REPO_ROOT) -> None:
    """Runs one command to its end.

    Raises:
        CannotStart: It failed, with the end of what it said.
    """
    done = subprocess.run(argv, cwd=cwd, env=env, capture_output=True, text=True, check=False)  # noqa: S603
    if done.returncode != 0:
        said = (done.stderr or done.stdout).strip()[-600:]
        raise CannotStart(f"Could not {what}: {said or f'it ended with code {done.returncode}'}")


def _docker() -> str | None:
    """Docker's program when Docker is installed and running, else None."""
    docker = program("docker")
    if not docker:
        return None
    done = subprocess.run([docker, "info"], capture_output=True, check=False)  # noqa: S603
    return docker if done.returncode == 0 else None


def container_state(docker: str, env: dict[str, str], service: str) -> str:
    """One of compose.yaml's containers: `none` before the first launch has made it, else `running` or
    `stopped`."""
    listed = subprocess.run(  # noqa: S603
        [docker, "compose", "ps", "--all", "--quiet", service],
        cwd=REPO_ROOT,
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    held = listed.stdout.split()
    if listed.returncode != 0 or not held:
        return "none"
    running = subprocess.run(  # noqa: S603
        [docker, "inspect", "--format", "{{.State.Running}}", held[0]], capture_output=True, text=True, check=False
    )
    return "running" if running.stdout.strip() == "true" else "stopped"


def start_container(docker: str, stack: Stack, service: str, label: str, port: int) -> None:
    """Makes one of compose.yaml's containers on the first launch, and starts it on a later one when it is not
    running. Either way it waits until the container is healthy. The container and its data stay when this
    command stops, so the next launch finds them.

    Raises:
        CannotStart: Docker could not make or start it.
    """
    before = container_state(docker, stack.env, service)
    # One command covers each case: it makes the container, starts a stopped one and leaves a running one.
    _run([docker, "compose", "up", "--detach", "--wait", service], stack.env, f"start the {label} container")
    said = {
        "none": f"made the {label} container and started it",
        "stopped": f"started the {label} container",
        "running": f"the {label} container is already running",
    }[before]
    _say(f"{said}, on port {port}")


def start_postgres(stack: Stack) -> None:
    """Gives the services a database: the one MH_DATABASE_URL names, else a Docker container this command makes
    once and starts on every launch, else, on a machine without Docker, one from Postgres's own programs.

    Raises:
        CannotStart: The machine has neither, or the database did not start.
    """
    if stack.env.get("MH_DATABASE_URL"):
        _say("using the database MH_DATABASE_URL names")
        return
    docker = _docker()
    if docker:
        stack.env["MH_DATABASE_URL"] = f"postgresql://mh:mh@{HOST}:{POSTGRES_PORT}/mh"
        start_container(docker, stack, "postgres", "Postgres", POSTGRES_PORT)
        return
    pg_ctl, initdb = program("pg_ctl", POSTGRES_DIRS), program("initdb", POSTGRES_DIRS)
    # Postgres refuses to run as root.
    if pg_ctl and initdb and os.geteuid() != 0:
        folder = STACK / "postgres"
        stack.env["MH_DATABASE_URL"] = f"postgresql://mh@{HOST}:{POSTGRES_PORT}/postgres"
        if not (folder / "PG_VERSION").is_file():
            _run([initdb, "-D", str(folder), "-U", "mh", "--auth=trust", "-E", "UTF8"], stack.env, "make the database")
        if not listening(POSTGRES_PORT):
            options = f"-p {POSTGRES_PORT} -c listen_addresses={HOST} -c unix_socket_directories="
            start = [pg_ctl, "-D", str(folder), "-l", str(STACK / "postgres.log"), "-o", options, "-w", "start"]
            _run(start, stack.env, "start Postgres")
            stack.postgres = (pg_ctl, str(folder))
        _say(f"Postgres on port {POSTGRES_PORT}, its files in {folder}")
        return
    if program("docker"):
        raise CannotStart("Docker is installed and not running.", "Start Docker, then run mh local again.")
    raise CannotStart(
        "This machine has no Docker for Muxxy to run its database in.",
        "Install Docker and start it, or set MH_DATABASE_URL to a Postgres 16 database of your own. Then run mh "
        "local again.",
    )


def start_temporal(stack: Stack) -> None:
    """Gives the services a Temporal server: one already on the address, else a Docker container this command
    makes once and starts on every launch, else, on a machine without Docker, the `temporal` program's dev
    server. Each keeps its workflows from one start to the next.

    Raises:
        CannotStart: The machine has neither, or the server did not start.
    """
    address = stack.env["TEMPORAL_ADDRESS"]
    port = int(address.rpartition(":")[2] or TEMPORAL_PORT)
    docker = _docker()
    state = container_state(docker, stack.env, "temporal") if docker else "none"
    # A server on the port that is not the container is the person's own, and is used as it is.
    if listening(port) and state != "running":
        _say(f"using the Temporal server already on {address}")
        return
    if docker:
        stack.env.setdefault("MH_TEMPORAL_PORT", str(port))
        start_container(docker, stack, "temporal", "Temporal", port)
        return
    temporal = program("temporal")
    if not temporal:
        if program("docker"):
            raise CannotStart("Docker is installed and not running.", "Start Docker, then run mh local again.")
        raise CannotStart(
            "This machine has no Docker for Muxxy to run Temporal in.",
            "Install Docker and start it, then run mh local again.",
        )
    argv = [temporal, "server", "start-dev", "--port", str(port), "--headless", "--log-level", "warn"]
    child = stack.start("temporal", [*argv, "--db-filename", str(STACK / "temporal.db")])
    stack.wait_for("Temporal", child, lambda: listening(port))
    _say(f"Temporal on {address}")


def console_source() -> str:
    """What names the console's source as it is committed: git's name for the `console` folder. Empty when git
    cannot say, so a build that exists is kept."""
    try:
        ran = subprocess.run(
            ["git", "rev-parse", "HEAD:console"], cwd=REPO_ROOT, capture_output=True, text=True, timeout=10
        )
    except (OSError, subprocess.TimeoutExpired):
        return ""
    return ran.stdout.strip() if ran.returncode == 0 else ""


def build_console(env: dict[str, str]) -> None:
    """Builds the console when it has no build, or its source changed since the build was made: after a pull,
    the page is the new one. A build made another way, with no note of its source, is built again once.

    Raises:
        CannotStart: npm is not installed, or the build failed.
    """
    console = REPO_ROOT / "console"
    built = (console / "dist" / "index.html").is_file()
    note = console / "dist" / BUILT_FROM
    source = console_source()
    if built and (not source or (note.is_file() and note.read_text().strip() == source)):
        return
    npm = program("npm")
    if not npm:
        if built:
            _say("the console's source changed and npm is not installed to build it again, so the page is the old one")
            return
        raise CannotStart(
            "The console is not built, and npm is not installed to build it.",
            "Install Node 22 or newer, then run mh local again.",
        )
    _say(
        "building the console again, since its source changed"
        if built
        else "building the console, which takes a minute the first time"
    )
    _run([npm, "ci", "--no-audit", "--no-fund", "--silent"], env, "install the console's packages", console)
    _run([npm, "run", "build", "--silent"], env, "build the console", console)
    if source:
        note.write_text(source + "\n")


def github_said(env: dict[str, str]) -> str:
    """One line on how Muxxy reaches GitHub here: the App the settings name, or the person's own sign-in."""
    if env.get("MH_GITHUB_APPS", "").strip():
        return "GitHub: the GitHub App in MH_GITHUB_APPS"
    try:
        github_app.check_login()
    except github_app.NoLogin as err:
        return f"GitHub: {err}"
    return "GitHub: your sign-in in gh"


def open_console(address: str) -> bool:
    """Opens the console in the person's browser, so a launch ends on the page and not on an address to copy.
    A machine with no browser to open is not a failure: the address was already said."""
    try:
        return webbrowser.open(address)
    except webbrowser.Error:
        return False


def run(port: int = 8300, show: bool = True) -> int:
    """Starts Muxxy on this machine, opens the console in the browser when `show` is set, and waits. Returns the exit code: 0 after Ctrl-C, 1 when it could not start
    or one of its parts stopped."""
    STACK.mkdir(exist_ok=True)
    given = {**dot_env(REPO_ROOT / ".env"), **environment.for_child()}
    env = environment.for_child({**settings(given), "PATH": detect.search_path()})
    for name in ("RUNS_DIR", "MH_LOCAL_REPO_ROOTS"):
        for folder in env[name].split(os.pathsep):
            Path(folder).mkdir(parents=True, exist_ok=True)
    stack = Stack(env)
    # Ctrl-C and a plain stop both end what was started.
    signal.signal(signal.SIGTERM, lambda *_: (_ for _ in ()).throw(KeyboardInterrupt()))
    try:
        start_postgres(stack)
        start_temporal(stack)
        _run([sys.executable, "-m", "meta_harness.cli", "migrate"], env, "apply the migrations")
        build_console(env)
        for name, at in SERVICES:
            at = port if name == "edge" else at
            child = stack.start(name, [sys.executable, "-m", "meta_harness.cli", name, "serve", "--port", str(at)])
            stack.wait_for(name, child, lambda at=at: listening(at))
        worker_log = STACK / "worker.log"
        seen = worker_log.stat().st_size if worker_log.is_file() else 0
        worker = stack.start("worker", [sys.executable, "-m", "meta_harness.run_service.worker"])
        stack.wait_for("worker", worker, lambda: b"[worker] polling" in worker_log.read_bytes()[seen:])
        for status in detect.check_all(fresh=True):
            _say(f"{status.label}: ready, {status.version}" if status.state == detect.READY else status.said)
        _say(github_said(env))
        _say(f"Muxxy is running at http://{HOST}:{port}. Logs are in {STACK}. Press Ctrl-C to stop it.")
        if show:
            open_console(f"http://{HOST}:{port}")
        while True:
            time.sleep(1)
            ended = next(((name, child) for name, child in stack.children if child.poll() is not None), None)
            if ended:
                _say(f"{ended[0]} stopped with code {ended[1].returncode}. Read {STACK / f'{ended[0]}.log'}.")
                return 1
    except CannotStart as err:
        _say(str(err))
        return 1
    except KeyboardInterrupt:
        return 0
    finally:
        _say("stopping")
        stack.stop()
