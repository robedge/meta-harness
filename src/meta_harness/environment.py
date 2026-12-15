"""Every setting Muxxy reads from its environment, declared once (docs/technical-design.md).

A setting has one name and one default, here. Code reads it by calling its declaration, `environment.GATEWAY_URL()`,
at the moment it needs the value, so a test that changes the environment sees the change. No other module reads
the environment: `tests/test_environment.py` fails one that does. A number with a safe default is read through
`fallback.py`, which records a bad value and uses the default.
"""

import os
from dataclasses import dataclass


@dataclass(frozen=True)
class Setting:
    """One setting: its name in the environment and the value it has when it is left out."""

    name: str
    default: str = ""

    def __call__(self) -> str:
        return os.environ.get(self.name, self.default)


def by_name(name: str, default: str = "") -> str:
    """A setting whose name comes from data: a tracker's credential, a key list a caller names."""
    return os.environ.get(name, default)


def for_child(extra: dict[str, str] | None = None) -> dict[str, str]:
    """The environment a child process is started with: this process's, with `extra` over it."""
    return {**os.environ, **(extra or {})}


def everything() -> dict[str, str]:
    """Every variable of this process's environment, for the one reader that scans them all for credentials."""
    return dict(os.environ)


AI_MODELS_CONFIG = Setting("AI_MODELS_CONFIG")
EGRESS_PROXY_CONTAINER = Setting("EGRESS_PROXY_CONTAINER", "mh-egress-proxy")
FAKE_FIRST_REVIEW = Setting("FAKE_FIRST_REVIEW", "clean")
FAKE_GATEWAY_GRANTS = Setting("FAKE_GATEWAY_GRANTS")
FAKE_TURN_SECONDS = Setting("FAKE_TURN_SECONDS", "2")
GATEWAY_API_KEY = Setting("GATEWAY_API_KEY")
# The HTTP Gateway's cost file, its HTTP_COST_LOG_PATH on the VM (deploy/vm/units/mh-gateway@.service): the Costs page
# reads the model calls no event records from it (costs/gateway_source.py). Elsewhere there is no such file.
MH_GATEWAY_COST_LOG = Setting("MH_GATEWAY_COST_LOG", "/var/lib/meta-harness/gateway/cost-events.jsonl")
GATEWAY_URL = Setting("GATEWAY_URL")
HARNESS_DIR = Setting("HARNESS_DIR")
HARNESS_IMAGE = Setting("HARNESS_IMAGE", "harness-pi:dev")
HARNESS_PROFILES = Setting("HARNESS_PROFILES")
JOURNAL_STREAM = Setting("JOURNAL_STREAM")
K_REVISION = Setting("K_REVISION")
# Where the cost service reads the Google Cloud bill: <project>.<dataset>, or a table or view in one. Unset, there is
# no cloud cost to read. A deployment sets it at boot (deploy/vm/boot.sh, deploy/README.md).
MH_BILLING_EXPORT_TABLE = Setting("MH_BILLING_EXPORT_TABLE")
MH_COMMIT = Setting("MH_COMMIT")
MH_CONSOLE_ADMINS = Setting("MH_CONSOLE_ADMINS")
MH_CONSOLE_DEV_IDENTITY = Setting("MH_CONSOLE_DEV_IDENTITY")
MH_CONSOLE_OPERATORS = Setting("MH_CONSOLE_OPERATORS")
MH_CONSOLE_ORIGIN = Setting("MH_CONSOLE_ORIGIN")
MH_DATABASE_URL = Setting("MH_DATABASE_URL")
MH_DEPLOYED_COMMIT = Setting("MH_DEPLOYED_COMMIT")
MH_EVENTS_URL = Setting("MH_EVENTS_URL")
MH_GITHUB_APPS = Setting("MH_GITHUB_APPS")
MH_GOOGLE_CLIENT_ID = Setting("MH_GOOGLE_CLIENT_ID")
MH_GUARDED_PORTS = Setting("MH_GUARDED_PORTS")
MH_JIRA_ALLOWED_HOSTS = Setting("MH_JIRA_ALLOWED_HOSTS")
MH_JIRA_EMAIL = Setting("MH_JIRA_EMAIL")
MH_JIRA_TOKEN = Setting("MH_JIRA_TOKEN")
# How often the label watch looks for new issues of the goals that watch a label (planner/label_watch.py).
MH_LABEL_WATCH_SECONDS = Setting("MH_LABEL_WATCH_SECONDS", "300")
# How long a read through the edge may take before it counts as slow (edge/slow.py).
MH_EDGE_SLOW_READ_SECONDS = Setting("MH_EDGE_SLOW_READ_SECONDS", "0.5")
# on: work runs on the coding tools installed and signed in on this machine (local_clis/). Any value but on or off
# stops the service: a tool runs as the person signed in to it.
MH_LOCAL_TOOLS = Setting("MH_LOCAL_TOOLS", "off")
MH_OPERATOR_KEY = Setting("MH_OPERATOR_KEY")
MH_PLANNER_URL = Setting("MH_PLANNER_URL")
# The deployment's own Google Cloud project. The cost service keeps only its rows of the bill, and queries from it.
MH_PROJECT = Setting("MH_PROJECT")
MH_REGION = Setting("MH_REGION")
MH_REPOS_CONFIG = Setting("MH_REPOS_CONFIG")
MH_SANDBOX_DATABASE_ENV = Setting("MH_SANDBOX_DATABASE_ENV", "DATABASE_URL,MH_DATABASE_URL")
MH_SANDBOX_POSTGRES_IMAGE = Setting(
    "MH_SANDBOX_POSTGRES_IMAGE",
    "postgres:16-alpine@sha256:f2f98726820d0342055351c6e9d36e705f5bfffb3dd53ff556325114b08afb6d",
)
MH_SANDBOX_SERVICES = Setting("MH_SANDBOX_SERVICES")
MH_SERVICE_KEY = Setting("MH_SERVICE_KEY")
MH_SESSION_KEY = Setting("MH_SESSION_KEY")
MH_SKILLS_DIR = Setting("MH_SKILLS_DIR")
MH_STREAM_ORIGIN = Setting("MH_STREAM_ORIGIN")
MH_SYSADMINS = Setting("MH_SYSADMINS")
MH_TASKS_URL = Setting("MH_TASKS_URL")
MH_TASK_API_KEY = Setting("MH_TASK_API_KEY")
MH_VERSION = Setting("MH_VERSION")
MH_ZONE = Setting("MH_ZONE")
# Where this process looks for programs, and the person's shell, whose own PATH an installed tool is found on
# (local_clis/detect.py).
PATH = Setting("PATH")
RUNS_DIR = Setting("RUNS_DIR")
# The most disk, in GB, one run may use: its workspace and reads, and what its container writes (disk_watch.py).
RUN_DISK_LIMIT_GB = Setting("RUN_DISK_LIMIT_GB", "10")
SANDBOX_GATEWAY_URL = Setting("SANDBOX_GATEWAY_URL", "http://host.docker.internal:8080")
SANDBOX_HEARTBEAT_SECONDS = Setting("SANDBOX_HEARTBEAT_SECONDS", "2")
SHELL = Setting("SHELL")
TEMPORAL_ADDRESS = Setting("TEMPORAL_ADDRESS", "localhost:7233")
TEMPORAL_NAMESPACE = Setting("TEMPORAL_NAMESPACE", "default")
TEMPORAL_UI_URL = Setting("TEMPORAL_UI_URL", "http://localhost:8233")
