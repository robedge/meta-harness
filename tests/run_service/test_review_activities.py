"""The review loop's activities: reviewers, prompts, checks, the posted review, and a clone of the PR's branch.

The workflow tests stand these in; here each one runs for real, against a
local bare repo for git and a fake code host for GitHub's API.
"""

import contextlib
import dataclasses
import json
import logging
import subprocess
from pathlib import Path

import pytest
from temporalio.testing import ActivityEnvironment

from meta_harness import errors, outbound, prompts
from meta_harness.run_service import activities, checks_again, routing
from meta_harness import code_hosts
from meta_harness.code_hosts import (
    CANCELED,
    FAILED,
    LOST_RUNNER,
    PASSED,
    REPLACED,
    STOPPED,
    TIME_LIMIT,
    CheckRun,
    CodeHostError,
)
from meta_harness.run_service.shared import ChecksRequest, FailedCheck, LoopPromptRequest, PostReviewRequest


def _git(*args: str, cwd: Path) -> str:
    return subprocess.run(["git", *args], cwd=cwd, check=True, capture_output=True, text=True).stdout.strip()


# --- Reviewers ----------------------------------------------------------------------------------------


def _policy(tmp_path: Path, monkeypatch, reviewers: list[str], max_rounds=3) -> None:
    path = tmp_path / "task_policy.json"
    path.write_text(json.dumps({"max_parallel": 2, "review": {"reviewers": reviewers, "max_rounds": max_rounds}}))
    monkeypatch.setattr(routing, "TASK_POLICY_PATH", path)


async def test_the_model_that_wrote_the_pull_request_never_reviews_it(tmp_path, monkeypatch):
    _policy(
        tmp_path,
        monkeypatch,
        ["harness:pi-review/claude:claude-opus-5-5", "harness:pi-review/openai-responses:gpt-6-sol"],
    )

    policy = await ActivityEnvironment().run(activities.review_policy, "claude:claude-opus-5-5")

    assert [r.label for r in policy.reviewers] == ["harness:pi-review/openai-responses:gpt-6-sol"]
    assert policy.max_rounds == 3 and policy.unresolved == []


async def test_a_model_that_committed_a_fix_reviews_nothing_of_the_task(tmp_path, monkeypatch):
    """After fix_again a stronger model's fix is on the branch: it may not review it either."""
    _policy(
        tmp_path,
        monkeypatch,
        ["harness:pi-review/claude:claude-opus-5-5", "harness:pi-review/openai-responses:gpt-6-sol"],
    )
    monkeypatch.setattr(activities, "_committers", lambda task_id: {"gpt-6-sol"})

    policy = await ActivityEnvironment().run(activities.review_policy, "claude:claude-opus-5-5")
    assert [r.label for r in policy.reviewers] == ["harness:pi-review/openai-responses:gpt-6-sol"], (
        "with no other model left, a fix's author reviews rather than nobody"
    )

    _policy(
        tmp_path,
        monkeypatch,
        [
            "harness:pi-review/claude:claude-opus-5-5",
            "harness:pi-review/openai-responses:gpt-6-sol",
            "harness:pi-review/claude:claude-sonnet-5",
        ],
    )
    policy = await ActivityEnvironment().run(activities.review_policy, "claude:claude-opus-5-5")
    assert [r.label for r in policy.reviewers] == ["harness:pi-review/claude:claude-sonnet-5"]


async def test_a_reviewer_pair_with_no_active_profile_is_skipped_and_named(tmp_path, monkeypatch):
    _policy(
        tmp_path,
        monkeypatch,
        ["harness:pi-gone/claude:claude-opus-5-5", "harness:pi-review/openai-responses:gpt-6-sol"],
    )

    policy = await ActivityEnvironment().run(activities.review_policy, "claude:claude-sonnet-5")

    assert [r.label for r in policy.reviewers] == ["harness:pi-review/openai-responses:gpt-6-sol"]
    assert len(policy.unresolved) == 1 and "pi-gone" in policy.unresolved[0]


def test_a_malformed_task_policy_stops_the_worker_and_a_missing_profile_only_warns(tmp_path, monkeypatch):
    _policy(tmp_path, monkeypatch, [], max_rounds=3)
    with pytest.raises(routing.CandidateError, match="must list one or more reviewers"):
        routing.review_policy_lines()
    _policy(tmp_path, monkeypatch, ["harness:pi-review/claude:x"], max_rounds="3")
    with pytest.raises(routing.CandidateError, match="whole number"):
        routing.review_policy_lines()
    _policy(tmp_path, monkeypatch, ["harness:pi-gone/claude:x"], max_rounds=2)
    lines = routing.review_policy_lines()
    assert lines[:2] == ["tasks: up to 2 at once", "review: up to 2 fix rounds"]
    assert "cannot run, so the review loop skips it" in lines[2]


# --- Prompts ------------------------------------------------------------------------------------------


def _prompt_request(**fields) -> LoopPromptRequest:
    return LoopPromptRequest(
        repo="owner/repo",
        title="Fix the bug",
        description="The bug is in app.py.",
        checks=["pytest -q"],
        base="main",
        branch="mh/t-1",
        **fields,
    )


async def test_the_review_prompt_names_the_branch_the_base_and_the_checks():
    prompt = await ActivityEnvironment().run(activities.loop_prompt, _prompt_request(kind="review"))

    assert "branch mh/t-1" in prompt and "git diff origin/main...HEAD" in prompt
    assert "Fix the bug" in prompt and "The bug is in app.py." in prompt and "- pytest -q" in prompt
    assert "submit_review" in prompt
    assert "$" not in prompt, "every placeholder is filled"


async def test_each_prompt_names_the_issues_paths_and_the_review_flags_a_change_outside_them():
    named = "The bug is in app.py.\n\nPaths: src/app, docs\n"
    review = await ActivityEnvironment().run(
        activities.loop_prompt, dataclasses.replace(_prompt_request(kind="review"), description=named)
    )
    fix = await ActivityEnvironment().run(
        activities.loop_prompt, dataclasses.replace(_prompt_request(kind="fix"), description=named)
    )
    assert "The task names its paths: src/app, docs. A changed file outside them" in review
    assert "Keep to the task's paths: src/app, docs." in fix
    unnamed = await ActivityEnvironment().run(activities.loop_prompt, _prompt_request(kind="review"))
    assert "The task names no paths" in unnamed and "$" not in unnamed


async def test_every_prompt_keeps_the_version_files_in_scope_whatever_the_paths():
    named = "The bug is in app.py.\n\nPaths: src/app\n"
    for description in (named, "The bug is in app.py."):
        review = await ActivityEnvironment().run(
            activities.loop_prompt, dataclasses.replace(_prompt_request(kind="review"), description=description)
        )
        fix = await ActivityEnvironment().run(
            activities.loop_prompt, dataclasses.replace(_prompt_request(kind="fix"), description=description)
        )
        assert "The repository's own versioning rule, in its AGENTS.md, decides about its version files" in review
        assert "one it forbids (as when it says the version is set at merge" in review
        assert "not at all when it says the version is set at merge" in fix


async def test_a_first_review_reads_the_whole_change_and_a_later_one_judges_the_round_befores_findings_first():
    first = await ActivityEnvironment().run(activities.loop_prompt, _prompt_request(kind="review", round_no=1))
    assert "This is the first review of this pull request" in first

    later = await ActivityEnvironment().run(
        activities.loop_prompt,
        _prompt_request(
            kind="review",
            round_no=2,
            previous_summary="One bug.",
            previous_findings=[
                {"path": "app.py", "line": 3, "body": "Off by one.", "id": "1.2"},
                {"path": None, "line": None, "body": "An operator's own finding."},
            ],
        ),
    )
    assert "This is review round 2." in later and "Its summary: One bug." in later
    assert "1. [id 1.2] app.py line 3: Off by one." in later
    assert "2. An operator's own finding." in later
    # The reviewer judges each finding that has an id, in submit_review.
    assert "give previous: each of these ids with fixed true or false: 1.2." in later
    assert "Judge first whether each of those is fixed" in later
    assert "Raise a new finding only for a bug, a failing check, or a part of the task left undone" in later
    assert "$" not in later, "every placeholder is filled"


async def test_a_conflict_fix_prompt_resolves_a_version_conflict_by_the_agents_rule():
    prompt = await ActivityEnvironment().run(activities.loop_prompt, _prompt_request(kind="fix", conflict=True))
    assert "conflict markers" in prompt
    assert "When it says a pull request sets no version, take the base's version files as they are." in prompt
    assert "take the base's version and apply this pull request's bump on top" in prompt and "uv lock" in prompt


async def test_a_fix_prompt_lists_each_finding_with_its_place():
    findings = [
        {"path": "app.py", "line": 3, "body": "Off by one."},
        {"path": None, "line": None, "body": "Add a test."},
    ]
    request = _prompt_request(kind="fix", round_no=2, findings=findings, summary="Two things.")

    prompt = await ActivityEnvironment().run(activities.loop_prompt, request)

    assert "Round 2" in prompt
    assert "1. app.py line 3: Off by one." in prompt
    assert "2. Add a test." in prompt
    assert "The review's summary: Two things." in prompt
    assert "$" not in prompt


async def test_a_fix_prompt_for_failed_checks_carries_their_output():
    request = _prompt_request(kind="fix", round_no=1, failed_checks=[FailedCheck("tests", "1 failed: test_app")])

    prompt = await ActivityEnvironment().run(activities.loop_prompt, request)

    assert "These checks failed" in prompt and "Check tests:\n1 failed: test_app" in prompt


# --- Checks -------------------------------------------------------------------------------------------


def _checks_seq(monkeypatch, answers: list[list[CheckRun]]):
    calls = []

    async def check_runs(repo, sha):
        calls.append(sha)
        return answers[min(len(calls) - 1, len(answers) - 1)]

    async def no_sleep(_seconds):
        return None

    monkeypatch.setattr(code_hosts.GitHub, "check_runs", staticmethod(check_runs))
    monkeypatch.setattr(activities.asyncio, "sleep", no_sleep)
    monkeypatch.setattr(activities.events, "emit", lambda *a, **k: None)
    return calls


async def test_checks_are_waited_on_until_every_one_completes(monkeypatch):
    pending = [CheckRun("tests", "in_progress", None, ""), CheckRun("lint", "completed", PASSED, "")]
    done = [CheckRun("tests", "completed", PASSED, ""), CheckRun("lint", "completed", PASSED, "", skipped=True)]
    calls = _checks_seq(monkeypatch, [pending, pending, done])

    result = await ActivityEnvironment().run(activities.wait_checks, ChecksRequest(repo="owner/repo", head_sha="abc"))

    assert result.state == "passed" and len(calls) == 3


async def test_a_failed_check_is_reported_with_its_summary(monkeypatch):
    runs = [CheckRun("tests", "completed", FAILED, "1 failed"), CheckRun("lint", "completed", PASSED, "")]
    _checks_seq(monkeypatch, [runs])

    result = await ActivityEnvironment().run(activities.wait_checks, ChecksRequest(repo="owner/repo", head_sha="abc"))

    assert result.state == "failed"
    assert [(f.name, f.summary) for f in result.failed] == [("tests", "1 failed")]


async def test_a_repo_with_no_checks_counts_as_none_after_the_wait(monkeypatch):
    calls = _checks_seq(monkeypatch, [[]])

    result = await ActivityEnvironment().run(activities.wait_checks, ChecksRequest(repo="owner/repo", head_sha="abc"))

    assert result.state == "none"
    assert len(calls) == activities.NO_CHECKS_SECONDS // activities.CHECKS_POLL_SECONDS + 1


# --- The posted review --------------------------------------------------------------------------------


def _review_request(review: dict) -> PostReviewRequest:
    return PostReviewRequest(
        task_id="",
        repo="owner/repo",
        pr_url="https://github.com/owner/repo/pull/7",
        head_sha="abc",
        reviewer="harness:pi-review/openai:gpt-6-sol",
        review=review,
        round_no=1,
    )


async def test_a_review_posts_line_findings_inline_and_the_rest_in_its_body(monkeypatch):
    posted = []

    async def github(repo, permissions, method, path, **kwargs):
        posted.append((method, path, kwargs["json"]))
        return {"html_url": "https://github.com/owner/repo/pull/7#pullrequestreview-1"}

    monkeypatch.setattr(code_hosts.GitHub, "_github", staticmethod(github))
    review = {
        "verdict": "changes",
        "summary": "Two things.",
        "findings": [
            {"path": "app.py", "line": 3, "body": "Off by one."},
            {"path": None, "line": None, "body": "Docs."},
        ],
    }

    url = await ActivityEnvironment().run(activities.post_review, _review_request(review))

    assert url.endswith("pullrequestreview-1")
    method, path, body = posted[0]
    assert (method, path) == ("POST", "/repos/owner/repo/pulls/7/reviews")
    assert body["event"] == "COMMENT" and body["commit_id"] == "abc"
    [inline] = body["comments"]
    assert {k: inline[k] for k in ("path", "line", "side")} == {"path": "app.py", "line": 3, "side": "RIGHT"}
    finding, _, signed = inline["body"].partition("\n\n")
    assert finding == "Off by one." and signed.startswith("Provenance: meta-harness ")
    assert "`changes`" in body["body"] and "Two things." in body["body"] and "- Docs." in body["body"]


async def test_a_later_reviews_judgments_of_earlier_findings_are_recorded_by_id(monkeypatch):
    """Nothing measured whether a reviewer's findings were right. The next round's reviewer now judges each by
    its id, and each judgment is a finding_resolved event. Ids are a model's words: a bad one is left out."""
    from dataclasses import replace

    async def github(repo, permissions, method, path, **kwargs):
        return {"html_url": "https://github.com/owner/repo/pull/7#pullrequestreview-3"}

    emitted = []
    monkeypatch.setattr(code_hosts.GitHub, "_github", staticmethod(github))
    monkeypatch.setattr(
        activities.events, "emit", lambda kind, payload, **fields: emitted.append((kind, payload, fields))
    )
    review = {
        "verdict": "clean",
        "summary": "Both fixed but one.",
        "findings": [],
        "previous": [
            {"id": "2.1", "fixed": True},
            {"id": "1.3", "fixed": False},
            {"id": "3.1", "fixed": True},
            {"id": "two", "fixed": True},
            {"id": "2.2", "fixed": "yes"},
        ],
    }

    await ActivityEnvironment().run(activities.post_review, replace(_review_request(review), task_id="t-1", round_no=3))

    judged = [(payload, fields["event_id"]) for kind, payload, fields in emitted if kind == "finding_resolved"]
    reviewer = "harness:pi-review/openai:gpt-6-sol"
    assert [p for p, _ in judged] == [
        {"round": 2, "finding": 1, "outcome": "fixed", "judged_in": 3, "reviewer": reviewer},
        {"round": 1, "finding": 3, "outcome": "not_fixed", "judged_in": 3, "reviewer": reviewer},
    ], "this round's own id, a malformed one and a non-boolean judgment are left out"
    assert len({event_id for _, event_id in judged}) == 2, "one stable id per finding"


async def test_a_finding_github_cannot_place_moves_into_the_body(monkeypatch):
    posted = []

    async def github(repo, permissions, method, path, **kwargs):
        posted.append(kwargs["json"])
        if kwargs["json"]["comments"]:
            raise CodeHostError("GitHub answered 422: line must be part of the diff", retryable=False, status=422)
        return {"html_url": "https://github.com/owner/repo/pull/7#pullrequestreview-2"}

    monkeypatch.setattr(code_hosts.GitHub, "_github", staticmethod(github))
    review = {"verdict": "changes", "summary": "One.", "findings": [{"path": "old.py", "line": 90, "body": "Wrong."}]}

    await ActivityEnvironment().run(activities.post_review, _review_request(review))

    assert len(posted) == 2 and posted[1]["comments"] == []
    assert "`old.py` line 90: Wrong." in posted[1]["body"]


# --- A clone of the pull request's branch -------------------------------------------------------------


async def test_a_review_or_fix_run_clones_the_pull_requests_branch(tmp_path: Path):
    seed = tmp_path / "seed"
    seed.mkdir()
    _git("init", "--quiet", "--initial-branch=main", cwd=seed)
    (seed / "app.py").write_text("x = 1\n")
    _git("add", ".", cwd=seed)
    _git("-c", "user.name=t", "-c", "user.email=t@example.com", "commit", "--quiet", "-m", "seed", cwd=seed)
    _git("checkout", "--quiet", "-b", "mh/t-1", cwd=seed)
    (seed / "app.py").write_text("x = 2\n")
    _git("-c", "user.name=t", "-c", "user.email=t@example.com", "commit", "--quiet", "-am", "the fix", cwd=seed)
    bare = tmp_path / "origin.git"
    _git("clone", "--quiet", "--bare", str(seed), str(bare), cwd=tmp_path)
    _git("symbolic-ref", "HEAD", "refs/heads/main", cwd=bare)

    workspace, git_dir = tmp_path / "run" / "workspace", tmp_path / "run" / "git"
    branch = await code_hosts.of().clone(str(bare), workspace, git_dir, branch="mh/t-1")

    assert branch == "mh/t-1"
    assert (workspace / "app.py").read_text() == "x = 2\n", "the branch's work is checked out"


async def test_a_local_repo_runs_no_checks_and_its_result_is_still_recorded(monkeypatch):
    emitted = []
    monkeypatch.setattr(activities.events, "emit", lambda kind, payload, **fields: emitted.append((kind, payload)))

    request = ChecksRequest(repo="/tmp/origin.git", head_sha="abc", task_id="t-1")
    result = await ActivityEnvironment().run(activities.wait_checks, request)

    assert result.state == "none"
    assert emitted == [("pull_request_checks", {"head_sha": "abc", "state": "none", "failed": []})]


async def test_a_reviewer_on_the_openai_engine_runs_on_openai_responses(tmp_path, monkeypatch):
    _policy(tmp_path, monkeypatch, ["harness:pi-review/openai:gpt-6-sol"])

    policy = await ActivityEnvironment().run(activities.review_policy, "claude:claude-opus-5-5")

    assert [r.label for r in policy.reviewers] == ["harness:pi-review/openai-responses:gpt-6-sol"]


async def test_the_author_is_matched_by_model_whatever_engine_reached_it(tmp_path, monkeypatch):
    _policy(tmp_path, monkeypatch, ["harness:pi-review/openai-responses:gpt-6-sol"])

    policy = await ActivityEnvironment().run(activities.review_policy, "openai:gpt-6-sol")

    assert policy.reviewers == []


def test_no_shipped_candidate_or_reviewer_names_an_engine_a_harness_cannot_use():
    from meta_harness.run_service.paths import REPO_ROOT

    router = json.loads((REPO_ROOT / "config" / "models.json").read_text())["router"]
    pairs = [m for tier in router["tiers"] for m in tier["models"]]
    pairs += json.loads((REPO_ROOT / "config" / "task_policy.json").read_text())["review"]["reviewers"]
    assert pairs and all(routing.replace_engine(p) == p for p in pairs), pairs


async def test_a_review_is_told_which_checks_passed_and_not_to_run_them_again():
    told = await ActivityEnvironment().run(
        activities.loop_prompt, _prompt_request(kind="review", passed_checks=["control plane tests", "console web app"])
    )
    assert (
        "These checks passed on the code host at the commit you are reviewing: control plane tests, console web app."
        in told
    )
    assert "Do not run them again" in told and "Run each acceptance check with the bash tool" not in told
    assert "- pytest -q" in told, "the task's acceptance checks are still named"

    alone = await ActivityEnvironment().run(activities.loop_prompt, _prompt_request(kind="review"))
    assert "Run each acceptance check with the bash tool." in alone and "$" not in alone


async def test_wait_checks_names_the_checks_that_passed(monkeypatch):
    from meta_harness.code_hosts import CheckRun
    from meta_harness.run_service.shared import ChecksRequest

    async def check_runs(repo, sha):
        return [
            CheckRun("tests", "completed", PASSED, ""),
            CheckRun("lint", "completed", PASSED, "", skipped=True),
            CheckRun("deploy", "completed", FAILED, "x"),
        ]

    monkeypatch.setattr(code_hosts.GitHub, "check_runs", staticmethod(check_runs))
    monkeypatch.setattr(activities.events, "emit", lambda *a, **k: None)
    result = await ActivityEnvironment().run(
        activities.wait_checks, ChecksRequest(repo="o/r", head_sha="abc", task_id="t-1")
    )
    assert result.state == "failed" and [f.name for f in result.failed] == ["deploy"]
    assert "tests" in result.passed and "deploy" not in result.passed


async def test_a_review_prompt_shows_the_pull_requests_description_as_it_stands(monkeypatch):
    # #258: the reviewer was told a change outside the paths needs its reason in the description, and never
    # shown the description, so an operator's explanation there could not clear the finding.
    asked: list[tuple[str, int]] = []

    async def pull_request(repo: str, number: int) -> dict:
        asked.append((repo, number))
        return {"body": "## Changes outside the issue's Paths\n\nThe cost harvester reads issue_sized."}

    monkeypatch.setattr(code_hosts.GitHub, "pull_request", staticmethod(pull_request))
    request = _prompt_request(kind="review", pr_url="https://github.com/owner/repo/pull/258")
    prompt = await ActivityEnvironment().run(activities.loop_prompt, request)

    assert asked == [("owner/repo", 258)]
    assert "--- pull request description ---" in prompt and "The cost harvester reads issue_sized." in prompt
    assert "$" not in prompt


async def test_a_fix_prompt_does_not_read_the_description_and_a_review_says_when_there_is_none(monkeypatch):
    async def pull_request(repo: str, number: int) -> dict:
        raise AssertionError("a fix run's prompt does not read the pull request")

    monkeypatch.setattr(code_hosts.GitHub, "pull_request", staticmethod(pull_request))
    await ActivityEnvironment().run(
        activities.loop_prompt, _prompt_request(kind="fix", pr_url="https://github.com/o/r/pull/1")
    )
    review = await ActivityEnvironment().run(activities.loop_prompt, _prompt_request(kind="review"))
    assert "(no pull request yet)" in review


async def test_a_local_pull_requests_description_is_its_record_file(tmp_path):
    record = tmp_path / "pr.md"
    record.write_text("# Fix the bug\n\nWhy tests/ changed: the fixture moved.\n", encoding="utf-8")
    prompt = await ActivityEnvironment().run(
        activities.loop_prompt, _prompt_request(kind="review", pr_url=f"file://{record}")
    )
    assert "Why tests/ changed: the fixture moved." in prompt


def test_a_new_finding_on_code_nothing_changed_since_the_round_before_is_a_follow_up():
    changed = {"app.py": [(10, 14)]}
    findings = [
        {"path": "app.py", "line": 12, "body": "On the fix's change."},
        {"path": "app.py", "line": 16, "body": "Beside it."},
        {"path": "app.py", "line": 80, "body": "Old code in a changed file."},
        {"path": "lib.py", "line": 5, "body": "A file no fix touched."},
        {"path": None, "line": None, "body": "About the whole change."},
        {"path": "store.py", "line": 101, "body": "Raised again."},
    ]
    previous = [{"path": "store.py", "line": 95, "body": "Not fixed."}]

    assert activities.follow_ups(findings, previous, changed) == [2, 3]
    assert activities.follow_ups(findings, previous, None) == [], "an unreadable change holds every finding"


def test_hunk_headers_give_the_new_sides_line_ranges():
    from meta_harness import code_hosts

    patch = "@@ -1,3 +1,4 @@\n a\n+b\n@@ -20 +21 @@\n-x\n+y\n@@ -40,2 +42,0 @@\n-gone\n-gone\n"
    assert code_hosts.github.hunk_lines(patch) == [(1, 4), (21, 21), (42, 42)]


async def test_a_fix_runs_summary_is_added_to_a_local_pull_requests_description_once(tmp_path):
    from meta_harness import code_hosts

    record = tmp_path / "pull-request.md"
    record.write_text("# Fix the bug\n\nThe first run's summary.\n", encoding="utf-8")
    for words in ("Why lib.py changed.", "Why lib.py was changed."):
        returned = await code_hosts.of().add_to_description(
            str(tmp_path / "repo.git"), "", "Fix round 1 (t:run-3)", outbound.trusted(words), record
        )
    text = record.read_text(encoding="utf-8")
    assert text.count("## Fix round 1 (t:run-3)") == 1 and "Why lib.py changed." in text
    assert returned == text, "a retry gets back the description holding the first attempt's section"


async def test_a_local_repos_changed_lines_between_two_commits(tmp_path):
    import subprocess

    from meta_harness import code_hosts

    work = tmp_path / "work"
    work.mkdir()

    def git(*args: str) -> str:
        return subprocess.run(
            ["git", "-c", "user.name=t", "-c", "user.email=t@t", *args],
            cwd=work,
            check=True,
            capture_output=True,
            text=True,
        ).stdout.strip()

    git("init", "-q")
    (work / "app.py").write_text("".join(f"line {n}\n" for n in range(1, 21)), encoding="utf-8")
    (work / "lib.py").write_text("x\n", encoding="utf-8")
    git("add", "-A")
    git("commit", "-qm", "one")
    before = git("rev-parse", "HEAD")
    (work / "app.py").write_text(
        "".join(("changed\n" if n == 7 else f"line {n}\n") for n in range(1, 21)), encoding="utf-8"
    )
    git("commit", "-qam", "two")
    after = git("rev-parse", "HEAD")

    changed = await code_hosts.of().changed_lines(str(work / ".git"), before, after)
    assert changed == {"app.py": [(7, 7)]}


class _Ledger:
    """The task's person_retries and the supervisor ledger's rows, as the wait reads and writes them in the database:
    what the wait counts its re-runs and starts by (checks_again.earlier)."""

    def __init__(self) -> None:
        self.retries = 0
        self.rows: list[dict] = []
        self._query: tuple[str, tuple] = ("", ())

    def write(self, record: dict) -> None:
        self.rows.append(record)

    @contextlib.contextmanager
    def session(self, **_kwargs):
        yield self

    def execute(self, sql: str, params: tuple) -> "_Ledger":
        self._query = (sql, params)
        return self

    def fetchone(self) -> tuple:
        return (self.retries,)

    def fetchall(self) -> list[tuple]:
        _, params = self._query
        return [
            (row["remedy"], row["finding"], row.get("outcome", "started"))
            for row in self.rows
            if row["remedy"] in params[1:] and row["finding"]
        ]

    def rerun(self, *names: str, retries: int = 0) -> None:
        """A failed check's re-run, recorded before."""
        self.rows.append({"remedy": "rerun_checks", "finding": json.dumps({"checks": list(names), "retries": retries})})

    def started(self, commit: str, *names: str, retries: int = 0) -> None:
        """A stopped check's start at a commit, recorded before."""
        finding = {"checks": list(names), "commit": commit, "retries": retries}
        self.rows.append({"remedy": checks_again.START, "finding": json.dumps(finding)})


def _checks(monkeypatch, answers: list[list[CheckRun]], attempts: dict[int, int]):
    """wait_checks against a code host that answers each read with the next list, and records re-runs. Its ledger
    (seen["ledger"]) holds the task's earlier re-runs and starts."""
    from meta_harness.supervisor import ledger as supervisor_ledger

    ledger = _Ledger()
    seen = {"reads": 0, "rerun": [], "emitted": [], "ledger": ledger, "usual": {}, "step": "", "head": ""}
    # The base's newest commits that changed a workflow file, the commit of the base the head stands on and the
    # commits that one holds, the commit's workflow runs (run 7, which a pull request event started), and the pull
    # requests closed and reopened (GitHub.restart_checks). No workflow change by default, so a wait re-runs failed
    # jobs as it did before it asked.
    seen.update(
        workflows=[],
        stands_on="b0b0b0b",
        holds=set(),
        restarted=[],
        pull_state="open",
        workflow_runs=[code_hosts.WorkflowRun(7, 1, "pull_request", 1)],
    )

    async def workflow_commits(repo, branch):
        if isinstance(seen["workflows"], Exception):
            raise seen["workflows"]
        return list(seen["workflows"])

    async def workflow_runs(repo, sha):
        if isinstance(seen["workflow_runs"], Exception):
            raise seen["workflow_runs"]
        return list(seen["workflow_runs"])

    async def merge_base(repo, base, sha):
        return seen["stands_on"]

    async def contains(repo, commit, sha):
        return commit == sha or sha in seen["holds"]

    async def restart_checks(repo, number):
        if seen.get("restart_refuses"):
            raise CodeHostError("GitHub answered 502", retryable=True, status=502)
        seen["restarted"].append(number)

    async def check_runs(repo, sha):
        found = answers[min(seen["reads"], len(answers) - 1)]
        seen["reads"] += 1
        return found

    async def run_attempt(repo, run_id):
        return attempts.get(run_id, 1)

    async def rerun_failed_jobs(repo, run_id):
        if seen.get("refuses"):
            raise CodeHostError("GitHub answered 403", retryable=False, status=403)
        seen["rerun"].append(run_id)
        attempts[run_id] = attempts.get(run_id, 1) + 1

    async def usual_seconds(repo, found=None):
        if seen["usual"] is None:
            raise CodeHostError("GitHub answered 502", retryable=True, status=502)
        return seen["usual"]

    async def stopped_step(repo, run_id, check):
        return seen["step"]

    async def read_pull_request(repo, number):
        return code_hosts.PullRequest(repo, number, "", seen["pull_state"], seen["head"], "")

    async def failed_job_log(repo, run_id, check):
        return ""

    async def no_wait(seconds):
        return None

    for name, fn in {
        "check_runs": check_runs,
        "run_attempt": run_attempt,
        "rerun_failed_jobs": rerun_failed_jobs,
        "usual_seconds": usual_seconds,
        "stopped_step": stopped_step,
        "read_pull_request": read_pull_request,
        "failed_job_log": failed_job_log,
        "workflow_commits": workflow_commits,
        "workflow_runs": workflow_runs,
        "merge_base": merge_base,
        "contains": contains,
        "restart_checks": restart_checks,
    }.items():
        monkeypatch.setattr(code_hosts.GitHub, name, staticmethod(fn))
    monkeypatch.setattr(activities.asyncio, "sleep", no_wait)
    monkeypatch.setattr(activities.events, "emit", lambda *a, **k: seen["emitted"].append((a, k)))
    monkeypatch.setattr(activities.db, "session", ledger.session)
    monkeypatch.setattr(supervisor_ledger, "write", ledger.write)
    return seen


async def test_a_check_re_run_once_for_the_task_goes_to_its_fix_run_on_a_later_commit(monkeypatch):
    """On 2026-12-05 one task re-ran the same failing checks on each of its 13 runs."""
    failed = [CheckRun("tests", "completed", FAILED, "real", actions_run=9)]
    seen = _checks(monkeypatch, [failed], {9: 1})
    seen["ledger"].rerun("tests")
    later = await ActivityEnvironment().run(
        activities.wait_checks, ChecksRequest(repo="o/r", head_sha="def", task_id="t-1")
    )
    assert later.state == "failed" and seen["rerun"] == []


async def test_a_failed_actions_check_is_re_run_once_and_a_pass_on_the_re_run_counts(monkeypatch):
    failed = [
        CheckRun("tests", "completed", FAILED, "flaky", actions_run=7),
        CheckRun("lint", "completed", PASSED, ""),
    ]
    rerunning = [CheckRun("tests", "queued", None, "", actions_run=7), CheckRun("lint", "completed", PASSED, "")]
    passed = [
        CheckRun("tests", "completed", PASSED, "", actions_run=7),
        CheckRun("lint", "completed", PASSED, ""),
    ]
    seen = _checks(monkeypatch, [failed, failed, rerunning, passed], {7: 1})

    result = await ActivityEnvironment().run(
        activities.wait_checks, ChecksRequest(repo="o/r", head_sha="abc1234", task_id="t-1")
    )

    assert seen["rerun"] == [7]
    assert result.state == "passed", "a check that passes on its re-run is no failure, and no fix run is sent"
    [(remedy, recorded)] = [(a, k) for a, k in seen["emitted"] if a[0] == "remedy_applied"]
    assert (remedy[1]["because"], remedy[1]["did"]) == (
        "tests failed",
        "Muxxy ran it again, since a check can fail by chance",
    )
    # The checks run again are data on the event (remedy_applied v2), which Repo health counts them by.
    assert remedy[1]["checks"] == ["tests"] and recorded["schema_version"] == 2


async def test_a_check_that_fails_again_or_was_re_run_already_or_is_not_actions_goes_to_its_fix_run(monkeypatch):
    failed = [CheckRun("tests", "completed", FAILED, "real", actions_run=7)]
    rerunning = [CheckRun("tests", "in_progress", None, "", actions_run=7)]
    seen = _checks(monkeypatch, [failed, rerunning, failed], {7: 1})
    again = await ActivityEnvironment().run(
        activities.wait_checks, ChecksRequest(repo="o/r", head_sha="abc", task_id="t-1")
    )
    assert again.state == "failed" and seen["rerun"] == [7], "re-run once, and its second failure stands"

    seen = _checks(monkeypatch, [failed], {7: 2})
    done = await ActivityEnvironment().run(
        activities.wait_checks, ChecksRequest(repo="o/r", head_sha="abc", task_id="t-1")
    )
    assert done.state == "failed" and seen["rerun"] == [], "a workflow run past its re-run is not re-run again"

    seen = _checks(monkeypatch, [[CheckRun("ci/legacy", "completed", FAILED, "x")]], {})
    other = await ActivityEnvironment().run(
        activities.wait_checks, ChecksRequest(repo="o/r", head_sha="abc", task_id="t-1")
    )
    assert other.state == "failed" and seen["rerun"] == [], "a status that is not a GitHub Actions run is not re-run"


# --- A check that stopped (failures.of_check) ---

WEB = "console web app"
LIMIT = "The job has exceeded the maximum execution time of 10m0s"


def _stopped(stop: str = TIME_LIMIT, limit: int | None = 600, run: int | None = 7, reason: str = LIMIT) -> CheckRun:
    return CheckRun(WEB, "completed", STOPPED, "", actions_run=run, stop=stop, reason=reason, limit_seconds=limit)


RUNNING = CheckRun(WEB, "in_progress", None, "", actions_run=7)
PASS = CheckRun(WEB, "completed", PASSED, "", actions_run=7)
FAIL = CheckRun(WEB, "completed", FAILED, "1 failed: test_strings", actions_run=7)


def _remedies(seen: dict) -> list[dict]:
    return [a[1] for a, _ in seen["emitted"] if a[0] == "remedy_applied"]


async def _wait(head: str = "abc1234", pr_url: str = "") -> object:
    request = ChecksRequest(repo="o/r", head_sha=head, task_id="t-1", pr_url=pr_url)
    return await ActivityEnvironment().run(activities.wait_checks, request)


async def test_a_stopped_check_is_started_again_and_a_pass_after_counts(monkeypatch):
    seen = _checks(monkeypatch, [[_stopped()], [RUNNING], [PASS]], {7: 1})

    result = await _wait()

    assert seen["rerun"] == [7] and result.state == "passed", "a stop is no failure: it is started again"
    [start] = _remedies(seen)
    assert start["remedy"] == checks_again.START and start["situation"] == "checks_stopped"
    # Both halves come from one said.py kind (checks_started), and the commit stays in the ledger's finding.
    assert start["because"] == "console web app stopped at its 10-minute time limit"
    assert start["did"] == "Muxxy started it again"
    assert "failed" not in start["did"] + start["because"] and "by chance" not in start["did"]
    assert start["checks"] == [WEB] and "abc1234" not in start["because"] + start["did"] + start["next"]
    assert [row["remedy"] for row in seen["ledger"].rows] == [checks_again.START]


async def test_december_14_a_stop_is_started_again_at_each_commit_and_never_sent_to_a_fix_run(monkeypatch):
    """GitHub stopped a pull request's check at its 10-minute limit twice. Muxxy read each stop as a failure and sent
    a fix run told the check gave no output."""
    seen = _checks(monkeypatch, [[_stopped()], [RUNNING], [FAIL], [RUNNING], [FAIL]], {7: 1})
    seen["usual"] = {WEB: 480}

    first = await _wait("c0c0c0c")

    assert seen["rerun"] == [7, 7], "started again after the stop, then re-run once after the failure"
    assert first.state == "failed" and [f.name for f in first.failed] == [WEB]
    assert [r["remedy"] for r in _remedies(seen)] == [checks_again.START, "rerun_checks"]

    # The fix run's push: the check stops again at the new commit. It is started again, and stops again.
    seen.update(reads=0, rerun=[], emitted=[])
    seen["step"] = "the console's strings keep the writing rules, and its pages decide nothing"
    answers = [[_stopped(run=8)], [CheckRun(WEB, "queued", None, "", actions_run=8)], [_stopped(run=8)]]
    monkeypatch.setattr(code_hosts.GitHub, "check_runs", staticmethod(_reads(seen, answers)))

    second = await _wait("c1c1c1c")

    assert seen["rerun"] == [8], "a stop at a new commit gets its own start"
    assert second.state == "stopped" and second.failed == [], "no fix run for a stop"
    assert second.cause == "check_limit_low"
    [check] = second.stopped
    assert (check.name, check.stop, check.limit_seconds, check.usual_seconds) == (WEB, TIME_LIMIT, 600, 480)
    assert check.started and check.step == seen["step"]


def _reads(seen: dict, answers: list[list[CheckRun]]):
    async def check_runs(repo, sha):
        found = answers[min(seen["reads"], len(answers) - 1)]
        seen["reads"] += 1
        return found

    return check_runs


async def test_a_check_stopped_twice_at_twice_its_usual_time_or_more_goes_to_a_fix_run_told_the_limit(monkeypatch):
    seen = _checks(monkeypatch, [[_stopped(limit=1200)], [RUNNING], [_stopped(limit=1200)]], {7: 1})
    seen.update(usual={WEB: 600}, step="build the pages")

    result = await _wait()

    assert result.state == "failed" and result.stopped == []
    [check] = result.failed
    assert (check.name, check.stop, check.limit_seconds, check.usual_seconds, check.step) == (
        WEB,
        TIME_LIMIT,
        1200,
        600,
        "build the pages",
    )


async def test_a_fix_prompt_for_a_check_stopped_at_its_limit_names_the_limit_the_usual_time_and_the_step():
    check = FailedCheck(WEB, "", stop=TIME_LIMIT, limit_seconds=1200, usual_seconds=600, step="build the pages")

    prompt = await ActivityEnvironment().run(
        activities.loop_prompt, _prompt_request(kind="fix", round_no=1, failed_checks=[check])
    )

    assert "Check console web app stopped at its 20-minute time limit twice. It usually takes 10 minutes." in prompt
    assert 'it was running the step "build the pages"' in prompt
    assert "Do not raise the time limit." in prompt


async def test_a_check_stopped_twice_at_its_limit_with_no_usual_time_asks_a_person(monkeypatch):
    """No passing run of the check anywhere ({}), or a read that fails (None): no fix run starts."""
    for usual in ({}, None):
        seen = _checks(monkeypatch, [[_stopped()], [RUNNING], [_stopped()]], {7: 1})
        seen.update(usual=usual, step="build the pages")

        result = await _wait()

        assert result.state == "stopped" and result.cause == "check_limit_unknown" and result.failed == []
        [check] = result.stopped
        assert (check.limit_seconds, check.usual_seconds, check.step) == (600, None, "build the pages")


async def test_a_check_stopped_again_for_another_reason_asks_a_person_with_the_hosts_reason(monkeypatch):
    lost = _stopped(stop=LOST_RUNNER, limit=None, reason="The runner stopped answering.")
    seen = _checks(monkeypatch, [[lost], [RUNNING], [lost]], {7: 1})

    result = await _wait()

    assert seen["rerun"] == [7]
    assert result.state == "stopped" and result.cause == "check_stopped"
    [check] = result.stopped
    assert (check.stop, check.reason, check.started) == (LOST_RUNNER, "The runner stopped answering.", True)


async def test_a_check_that_cannot_be_started_goes_to_its_owner_at_once(monkeypatch):
    seen = _checks(monkeypatch, [[_stopped(stop=CANCELED, limit=None)]], {7: 1})
    seen["refuses"] = True
    refused = await _wait()
    assert refused.state == "stopped" and refused.cause == "check_stopped" and not refused.stopped[0].started

    _checks(monkeypatch, [[_stopped(stop=CANCELED, limit=None, run=None)]], {})
    other = await _wait()
    assert other.state == "stopped" and other.cause == "check_stopped", "a check that is no Actions job"


async def test_a_check_a_newer_commits_run_replaced_starts_nothing_and_names_the_new_head(monkeypatch):
    seen = _checks(monkeypatch, [[_stopped(stop=REPLACED, limit=None)]], {7: 1})
    seen["head"] = "c9c9c9c"

    result = await _wait("abc1234", pr_url="https://github.com/o/r/pull/9")

    assert result.state == "replaced" and result.head == "c9c9c9c"
    assert seen["rerun"] == [] and _remedies(seen) == [], "nothing starts"


async def test_a_replaced_check_on_a_head_that_did_not_move_is_read_as_canceled_after_the_wait(monkeypatch):
    seen = _checks(monkeypatch, [[_stopped(stop=REPLACED, limit=None)]], {7: 1})
    seen["head"] = "abc1234"

    result = await _wait("abc1234", pr_url="https://github.com/o/r/pull/9")

    assert seen["reads"] > activities.RERUN_SHOWS_SECONDS // activities.CHECKS_POLL_SECONDS, "it waited for a run"
    assert seen["rerun"] == [7], "read as canceled, it was started again"
    assert result.state == "stopped" and result.cause == "check_stopped"
    assert result.stopped[0].stop == CANCELED


async def test_a_replaced_check_whose_newer_run_passed_on_the_same_head_is_left_to_that_run(monkeypatch):
    """failures.unpassed: the newer run on the same head counts, so nothing waits for a run or starts one."""
    seen = _checks(monkeypatch, [[_stopped(stop=REPLACED, limit=None), PASS]], {7: 1})
    seen["head"] = "abc1234"

    result = await _wait("abc1234", pr_url="https://github.com/o/r/pull/9")

    assert result.state == "passed" and result.passed == [WEB]
    assert seen["reads"] == 1 and seen["rerun"] == [] and _remedies(seen) == [], "nothing waits or starts"


async def test_a_check_stopped_while_github_actions_is_down_starts_nothing_and_waits_for_actions(monkeypatch):
    from meta_harness import outside

    async def page() -> dict[str, str]:
        return {"Actions": "major_outage"}

    monkeypatch.setattr(outside, "_status_page", page)
    seen = _checks(monkeypatch, [[_stopped()]], {7: 1})

    result = await _wait()

    assert seen["rerun"] == [] and _remedies(seen) == []
    assert result.state == "stopped" and result.cause == "checks_stopped_outside"
    assert result.system == "github_actions"
    assert result.stopped[0].usual_seconds is None, "during an outage the limit is not what stopped it"


def _actions(monkeypatch, down: dict) -> None:
    """GitHub's status page lists Actions as down while down["now"] is true."""
    from meta_harness import outside

    async def page() -> dict[str, str]:
        return {"Actions": "major_outage"} if down["now"] else {}

    monkeypatch.setattr(outside, "_status_page", page)


OUTAGE_WARNING = "wait_checks: GitHub Actions is down, so no failed check is re-run; it is tried again"


async def test_a_failed_check_waits_out_an_outage_and_is_re_run_once_actions_is_back(monkeypatch, caplog):
    """Its re-run for the task is not used: during the outage no fix run is paid for a failure that may be the
    outage's. Once Actions is back the Task Manager sends the task back, and the wait re-runs the check once."""
    down = {"now": True}
    _actions(monkeypatch, down)
    seen = _checks(monkeypatch, [[FAIL]], {7: 1})

    with caplog.at_level(logging.WARNING):
        held = await _wait()

    assert seen["rerun"] == [] and _remedies(seen) == [] and seen["ledger"].rows == [], "nothing runs or uses a try"
    assert held.state == "stopped" and held.failed == [], "no fix run"
    assert (held.cause, held.system) == ("checks_stopped_outside", "github_actions")
    assert [check.name for check in held.stopped] == [WEB]
    assert caplog.text.count(OUTAGE_WARNING) == 1

    # Actions is back: the same head's wait re-runs it once, and what it does then decides.
    down["now"] = False
    seen.update(reads=0, emitted=[])
    answers = [[FAIL], [RUNNING], [FAIL]]
    monkeypatch.setattr(code_hosts.GitHub, "check_runs", staticmethod(_reads(seen, answers)))

    after = await _wait()

    assert seen["rerun"] == [7], "re-run once, as it would have been without the outage"
    assert [r["remedy"] for r in _remedies(seen)] == ["rerun_checks"]
    assert after.state == "failed" and [f.name for f in after.failed] == [WEB], "failed again, it goes to a fix run"


async def test_during_an_outage_a_failed_check_whose_re_run_is_used_goes_to_its_fix_run(monkeypatch, caplog):
    """It failed for a reason on its re-run, before the outage."""
    _actions(monkeypatch, {"now": True})
    seen = _checks(monkeypatch, [[FAIL]], {7: 2})
    seen["ledger"].rerun(WEB)

    with caplog.at_level(logging.WARNING):
        result = await _wait()

    assert result.state == "failed" and [f.name for f in result.failed] == [WEB] and seen["rerun"] == []
    assert OUTAGE_WARNING not in caplog.text, "no check waits for Actions"


async def test_a_start_and_a_re_run_never_use_each_other_up(monkeypatch):
    # A check started again at an earlier commit still has its one re-run for a failure.
    seen = _checks(monkeypatch, [[FAIL], [RUNNING], [PASS]], {7: 1})
    seen["ledger"].started("c0c0c0c", WEB)
    assert (await _wait("c1c1c1c")).state == "passed" and seen["rerun"] == [7]

    # A check re-run once for a failure is still started again when it stops.
    seen = _checks(monkeypatch, [[_stopped()], [RUNNING], [PASS]], {7: 1})
    seen["ledger"].rerun(WEB)
    assert (await _wait("c1c1c1c")).state == "passed" and seen["rerun"] == [7]


async def test_a_stop_at_a_commit_it_was_started_again_at_goes_to_its_owner_until_a_person_retries(monkeypatch):
    seen = _checks(monkeypatch, [[_stopped(stop=CANCELED, limit=None)]], {7: 2})
    seen["ledger"].started("abc1234", WEB)
    held = await _wait()
    assert held.state == "stopped" and held.cause == "check_stopped" and seen["rerun"] == []

    # A person retries the task: its checks get a fresh start.
    seen = _checks(monkeypatch, [[_stopped(stop=CANCELED, limit=None)], [RUNNING], [PASS]], {7: 2})
    seen["ledger"].started("abc1234", WEB)
    seen["ledger"].retries = 1
    assert (await _wait()).state == "passed" and seen["rerun"] == [7]


async def test_the_policy_switch_that_turns_re_runs_off_turns_starts_off(monkeypatch):
    monkeypatch.setattr(activities.routing, "task_policy", lambda: {"remedies": {"rerun_checks": 0}})
    seen = _checks(monkeypatch, [[_stopped()]], {7: 1})
    seen["usual"] = {WEB: 480}

    result = await _wait()

    assert seen["rerun"] == [] and result.state == "stopped" and result.cause == "check_limit_low"


@pytest.mark.parametrize("state", ["again", "pending", ""])
async def test_a_state_the_answer_does_not_know_is_never_read_as_a_pass(state: str):
    with pytest.raises(activities.UnknownChecksState) as raised:
        await activities._answer(
            ChecksRequest(repo="o/r", head_sha="abc"), activities._Wait(), [], (state, ""), [], "", set()
        )
    assert isinstance(raised.value, errors.Fault) and f"does not know: {state}." in str(raised.value)
    assert str(raised.value).endswith(activities.REPORT)


async def test_the_checks_event_carries_the_stopped_checks_in_its_second_version(monkeypatch):
    seen = _checks(monkeypatch, [[_stopped()], [RUNNING], [_stopped()]], {7: 1})
    seen["usual"] = {WEB: 480}

    await _wait()

    [(args, fields)] = [(a, k) for a, k in seen["emitted"] if a[0] == "pull_request_checks"]
    assert fields["schema_version"] == 2
    payload = args[1]
    assert (payload["state"], payload["cause"], payload["failed"]) == ("stopped", "check_limit_low", [])
    assert payload["stopped"][0]["name"] == WEB and payload["stopped"][0]["limit_seconds"] == 600
    assert payload["stopped"][0]["started"] is True, "Muxxy started it again before it stopped this time"
    from meta_harness.events import types

    [registered] = [t for t in types.REGISTRY if t.name == "pull_request_checks" and t.schema_version == 2]
    named = registered.json_schema["properties"]["stopped"]["items"]["properties"]
    assert set(payload["stopped"][0]) <= set(named), "every field of a stopped check is in the registered schema"


async def test_a_failed_check_with_no_output_is_told_what_is_known():
    prompt = await ActivityEnvironment().run(
        activities.loop_prompt, _prompt_request(kind="fix", round_no=1, failed_checks=[FailedCheck("tests", "")])
    )

    assert "(it failed, and the code host kept no output for it)" in prompt
    assert "gave no output" not in prompt


def test_no_prompt_says_a_check_gave_no_output():
    """A fix run is told what is known of a check: its log, that the code host kept none, or that it stopped at its
    time limit. "Gave no output" told the run nothing it could act on, and sent it after a check that had stopped."""
    saying = sorted(path.name for path in prompts.FOLDER.rglob("*.txt") if "gave no output" in path.read_text())
    assert not saying, f"{saying}: a prompt says a check gave no output"


def test_a_check_runs_actions_run_is_read_from_its_details_link():
    assert code_hosts.github._actions_run("https://github.com/o/r/actions/runs/123456/job/789") == 123456
    assert code_hosts.github._actions_run("https://ci.example.com/build/4") is None


async def test_a_queued_workflow_holds_the_wait_though_every_check_listed_has_passed(monkeypatch):
    """One workflow's jobs have passed while another workflow is still queued, with no check run yet: the checks
    listed at that moment are not all the commit will have, so the head is not called passed."""
    done = [CheckRun("lint", "completed", PASSED, "")]
    both = [CheckRun("lint", "completed", PASSED, ""), CheckRun("tests", "completed", FAILED, "1 failed")]
    calls = _checks_seq(monkeypatch, [done, done, both])
    queued = [1, 1, 0]

    async def pending_suites(repo, sha):
        return queued.pop(0) if len(queued) > 1 else queued[0]

    monkeypatch.setattr(code_hosts.GitHub, "pending_suites", staticmethod(pending_suites))

    result = await ActivityEnvironment().run(activities.wait_checks, ChecksRequest(repo="owner/repo", head_sha="abc"))

    assert result.state == "failed" and [f.name for f in result.failed] == ["tests"]
    assert len(calls) == 3, "it waited for the queued workflow's jobs"


async def test_no_checks_is_not_said_while_a_workflow_is_queued_and_the_wait_is_bounded(monkeypatch):
    calls = _checks_seq(monkeypatch, [[]])

    async def always_queued(repo, sha):
        return 1

    monkeypatch.setattr(code_hosts.GitHub, "pending_suites", staticmethod(always_queued))

    result = await ActivityEnvironment().run(activities.wait_checks, ChecksRequest(repo="owner/repo", head_sha="abc"))

    assert result.state == "none", "a workflow that never starts does not hold the task forever"
    assert len(calls) == activities.SUITES_WAIT_SECONDS // activities.CHECKS_POLL_SECONDS + 1
    assert activities.SUITES_WAIT_SECONDS > activities.NO_CHECKS_SECONDS


async def test_check_suites_that_cannot_be_read_leave_the_listed_checks_deciding(monkeypatch):
    _checks_seq(monkeypatch, [[CheckRun("lint", "completed", PASSED, "")]])

    async def unreadable(repo, sha):
        raise code_hosts.CodeHostError("GitHub answered 403", retryable=False, status=403)

    monkeypatch.setattr(code_hosts.GitHub, "pending_suites", staticmethod(unreadable))

    result = await ActivityEnvironment().run(activities.wait_checks, ChecksRequest(repo="owner/repo", head_sha="abc"))

    assert result.state == "passed"
