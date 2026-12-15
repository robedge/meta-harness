"""A check as the code host's `check_details` gives it, for a test that fakes that read.

`check_details` carries GitHub's own word for how a check ended (`conclusion`, which the console reads) beside the
fields that say it in Muxxy's terms (`ended`, `stop`, `skipped` and the rest). One place builds both from GitHub's
word, with the adapter's own reading of it, so a fake says what the adapter would.
"""

from collections.abc import Collection
from typing import Any

from meta_harness.code_hosts import github


def of(status: str, conclusion: str | None = None, notes: Collection[str] = ()) -> dict[str, Any]:
    """How `check_details` says a check stands: its status, GitHub's conclusion, and how it ended. notes: what GitHub
    wrote on the job, which says why a canceled one stopped (its time limit, a lost runner)."""
    ended = github._ending(conclusion, notes) if status == "completed" else github._facts(None)
    return {"status": status, "conclusion": conclusion, **ended}
