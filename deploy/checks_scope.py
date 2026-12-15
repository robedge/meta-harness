"""Says which checks a commit can skip: the one place both check workflows ask (control-plane.yml and e2e.yml).

A pull request skips a check its change cannot alter:

- `docs`: every changed file is documentation that no test, build or image reads. It skips every check.
- `console`: every one is the console's source or such documentation. Only the console's own check runs. It then also
  runs every Python test that reads the console's source, the files marked console_source, such as the slop scan of
  its strings (tests/outbound/test_fixed_strings.py) and the rule that no page decides from a record's raw fields
  (tests/planner/test_needs.py).
- `skip`: every one is the console's source or prose a check reads, such as AGENTS.md. It skips the two slow checks,
  the zero-cost end-to-end check and the sandbox's run of this repo's checks. Both prove the run path: the RunTask
  workflow, the sandbox image, the egress proxy and the services under them, which such a change cannot alter. They
  cost four to six minutes that a task's review then waits on.
- `run`: anything else, and a change with no files listed. Every check runs, except the sandbox's run of this
  repo's checks when the change touches none of the files that check is about (`touches_the_sandbox`).

A push to main skips the same ones, and each check that passed on the pull request on the same files. main_checks.py
says when: never one that main itself may not pass.

`python3 deploy/checks_scope.py <event> <commit>` prints the scope, and the names of the jobs to skip as a JSON list,
as the two outputs of a workflow's scope job. Each job's condition looks for its own name in that list. When this
fails there is no list, and every job runs: when in doubt, the checks run.
"""

import json
import os
import subprocess
import sys

import main_checks

# The jobs each scope skips, by name.
SLOW = ("zero-cost end-to-end check", "sandbox runs this repo's checks")
NOT_THE_CONSOLES = (
    *SLOW,
    "harness server tests",
    "control plane tests",
    "type errors this change adds",
    "what this change adds unchecked",
)
SKIPS = {"docs": (*NOT_THE_CONSOLES, "console web app"), "console": NOT_THE_CONSOLES, "skip": SLOW, "run": ()}

# The console's source, and prose. Not the console's package files or build settings: a dependency or a build
# change is one the sandbox can meet differently.
SAFE_PREFIXES = ("console/src/", "docs/")
SAFE_FILES = ("README.md", "AGENTS.md")
# Prose no check reads. Not AGENTS.md: tests/planner/test_needs.py reads it.
DOCS_PREFIXES = ("docs/",)
DOCS_FILES = ("README.md",)


def needs_slow_checks(paths: list[str]) -> bool:
    """False only for a change that touches nothing but the console's source and the docs."""
    changed = [path.strip() for path in paths if path.strip()]
    return not changed or not all(path.startswith(SAFE_PREFIXES) or path in SAFE_FILES for path in changed)


def only_docs(paths: list[str]) -> bool:
    """True only for a change that touches nothing but documentation no check reads."""
    changed = [path.strip() for path in paths if path.strip()]
    return bool(changed) and all(path.startswith(DOCS_PREFIXES) or path in DOCS_FILES for path in changed)


CONSOLE_PREFIXES = ("console/src/", *DOCS_PREFIXES)


def only_console(paths: list[str]) -> bool:
    """True only for a change that touches nothing but the console's source and documentation no check reads."""
    changed = [path.strip() for path in paths if path.strip()]
    return bool(changed) and all(path.startswith(CONSOLE_PREFIXES) or path in DOCS_FILES for path in changed)


# What the sandbox's run of this repo's checks proves: that the image and the sandbox can run them. Only these files
# change that: the image and the stack around it, the run service's sandbox and egress rules, the workflow, and what
# installs or runs the repo's tools (dependency, build and test-setup files, and the console's files outside its
# source). A change to no such file skips the check. We take that risk on purpose: the check took 9 to 12 minutes,
# the longest wait on a pull request (Dec 15, 2026). The next change that runs the check, or a task's agent that
# runs the test, finds a new test that fails only in the sandbox.
SANDBOX_PREFIXES = (
    "images/",
    "samples/temporal-run-task/",
    "console/",
    ".github/workflows/e2e.yml",
    "deploy/checks_scope.py",
)
SANDBOX_FILES = (
    "pyproject.toml",
    "uv.lock",
    "Makefile",
    "compose.yaml",
    "tests/conftest.py",
    "src/meta_harness/run_service/sandbox.py",
    "src/meta_harness/run_service/egress_check.py",
)
SANDBOX_CHECK = "sandbox runs this repo's checks"


def touches_the_sandbox(paths: list[str]) -> bool:
    """True for a change to a file the sandbox check is about, and for a change with no files listed."""
    changed = [path.strip() for path in paths if path.strip()]
    return not changed or any(
        (path.startswith(SANDBOX_PREFIXES) and not path.startswith("console/src/")) or path in SANDBOX_FILES
        for path in changed
    )


def skips(paths: list[str]) -> list[str]:
    """The jobs a change skips: its scope's, and the sandbox check when the change cannot alter what it proves."""
    skip = list(SKIPS[scope(paths)])
    if SANDBOX_CHECK not in skip and not touches_the_sandbox(paths):
        skip.append(SANDBOX_CHECK)
    return skip


def scope(paths: list[str]) -> str:
    """`docs`, `console`, `skip` or `run`, as the module docstring says."""
    if only_docs(paths):
        return "docs"
    if only_console(paths):
        return "console"
    return "run" if needs_slow_checks(paths) else "skip"


def git(*args: str) -> str:
    """What a git command prints in the checkout."""
    return subprocess.run(["git", *args], capture_output=True, text=True, check=True).stdout


def outputs(event: str, commit: str) -> str:
    """The scope job's outputs for a run of a workflow: the scope, and the jobs to skip. Its checkout is a pull
    request's merge with its base, or main's newest commit: either way the change is what the first parent lacks."""
    paths = git("diff", "--name-only", "--no-renames", "HEAD^1", "HEAD").splitlines()
    its = scope(paths)
    skip = skips(paths)
    if event == "push":
        before = git("rev-parse", "HEAD^1").strip()
        skip = main_checks.settled(os.environ["GITHUB_REPOSITORY"], commit, before, skip)
    return f"scope={its}\nskip={json.dumps(skip)}"


if __name__ == "__main__":
    answer = outputs(*sys.argv[1:])
    main_checks.say(answer)
    print(answer)
