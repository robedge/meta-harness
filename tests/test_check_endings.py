"""The code host says how a check ended, and nothing else reads a conclusion (docs/technical-design.md, GitHub).

`CheckRun.ended` is passed, failed or stopped, and a stopped check carries why (`stop`, `reason`, `limit_seconds`).
The GitHub adapter reads them from GitHub's conclusion and what GitHub wrote on the job. When nine files read the
conclusion themselves, they disagreed about a canceled check: one counted it as no failure, another sent a fix run.

The console reads none either. Its Checks tab drew a check stopped at its time limit as "Failed (timed_out)" from
GitHub's word, while the task's path said it stopped. It reads `ended` and the server's sentence for a stop (`said`),
which the planner serves on each check (GET /v1/pulls/{task_id}/checks).
"""

import re
from pathlib import Path

import pytest

pytestmark = pytest.mark.console_source

ROOT = Path(__file__).resolve().parents[1]
SRC = ROOT / "src" / "meta_harness"
CONSOLE = ROOT / "console" / "src"
# A read of a check's conclusion: an attribute, a key, or a list of conclusions kept by name.
READS_CONCLUSION = re.compile(
    r"\.conclusion\b|\[\s*[\"']conclusion[\"']\s*\]|\.get\(\s*[\"']conclusion[\"']|CONCLUSIONS"
)
# In the console, a field named conclusion too: a type that declares it, an object that sets it, or a destructuring
# that takes it, each of which a read follows.
CONSOLE_CONCLUSION = re.compile(rf"{READS_CONCLUSION.pattern}|\bconclusion\??\s*:|[{{,]\s*conclusion\s*[,}}]")


def _outside_the_code_host() -> dict[str, str]:
    return {
        str(path.relative_to(SRC)): path.read_text()
        for path in SRC.rglob("*.py")
        if not path.relative_to(SRC).as_posix().startswith("code_hosts/")
    }


def _console() -> dict[str, str]:
    return {
        str(path.relative_to(CONSOLE)): path.read_text() for path in [*CONSOLE.rglob("*.ts"), *CONSOLE.rglob("*.tsx")]
    }


def test_no_file_outside_the_code_host_reads_a_conclusion() -> None:
    reading = sorted(name for name, text in _outside_the_code_host().items() if READS_CONCLUSION.search(text))
    assert not reading, (
        f"{', '.join(reading)} read a check's conclusion. Read how it ended from CheckRun.ended (passed, failed or "
        "stopped) and why a stopped one stopped from CheckRun.stop, or the same fields of check_details"
    )


def test_no_console_file_reads_a_conclusion() -> None:
    reading = sorted(name for name, text in _console().items() if CONSOLE_CONCLUSION.search(text))
    assert not reading, (
        f"console/src: {', '.join(reading)} read a check's conclusion. Read how it ended from the check's `ended` "
        "(passed, failed or stopped), and say why a stopped one stopped with the server's sentence, its `said`"
    )


def test_the_scan_finds_each_way_of_reading_one() -> None:
    for text in ('run.conclusion == "failure"', 'check["conclusion"]', "c.get('conclusion')", "PASSING_CONCLUSIONS"):
        assert READS_CONCLUSION.search(text), text
    assert not READS_CONCLUSION.search("run.ended == code_hosts.FAILED")
    for text in ("check.conclusion ?? ''", "conclusion: string | null;", "conclusion?: string", "{ name, conclusion }"):
        assert CONSOLE_CONCLUSION.search(text), text
    for text in ('check.ended === "stopped"', "const concluded = true;", "// the conclusion of a review"):
        assert not CONSOLE_CONCLUSION.search(text), text
