"""The Performance page's numbers: cost per task, pull request and goal, and dollar-hours per completed task."""

from datetime import datetime, timedelta, timezone

from meta_harness.tasks import performance

NOW = datetime(2026, 11, 24, 12, tzinfo=timezone.utc)


def _events(*specs: tuple) -> list[dict]:
    """Events from (task, run, type, payload, hours ago), numbered in order as the event service would."""
    return [
        {
            "task_id": task,
            "run_id": run,
            "event_type": kind,
            "payload": payload,
            "position": n,
            "time_utc": (NOW - timedelta(hours=ago)).isoformat(),
        }
        for n, (task, run, kind, payload, ago) in enumerate(specs, 1)
    ]


def _run(task: str, run: str, tier: str, usd: str, began: float, ended: float) -> list[tuple]:
    return [
        (task, run, "run_prompt", {"run_id": run, "kind": "task"}, began),
        (task, run, "attempt_finished", {"tier": tier, "spent_usd": usd}, ended),
    ]


def test_the_numbers_are_worked_out_from_each_tasks_runs_checks_and_merge():
    recorded = _events(
        # t-1: a $4 task run of 2 hours and a $2 review run of 1 hour; checks passed and it merged. C = 1.
        *_run("t-1", "r-1", "standard", "4.00", 10, 8),
        ("t-1", None, "pull_request_opened", {"pr_url": "u", "branch": "b"}, 8),
        *_run("t-1", "r-2", "review", "2.00", 8, 7),
        ("t-1", None, "pull_request_checks", {"head_sha": "a", "state": "passed"}, 7),
        ("t-1", None, "pull_request_merged", {"pr_url": "u", "head_sha": "a"}, 7),
        # t-2: a $10 run of 1 hour; its checks failed and it never merged. C = 0, and its spend is wasted.
        *_run("t-2", "r-3", "standard", "10.00", 6, 5),
        ("t-2", None, "pull_request_opened", {"pr_url": "v", "branch": "c"}, 5),
        ("t-2", None, "pull_request_checks", {"head_sha": "b", "state": "failed", "failed": ["tests"]}, 5),
        # t-3: a $1 run with no pull request, and of no goal.
        *_run("t-3", "r-4", "standard", "1.00", 4, 3.5),
        # t-4: finished long ago, outside the range.
        *_run("t-4", "r-5", "standard", "50.00", 900, 899),
        # A deploy's smoke task is no work: left out of everything.
        *_run("t-5", "r-6", "standard", "0.01", 2, 1.9),
        # g-1's planning task: part of the goal's cost and the total, and not one of the tasks.
        *_run("t-6", "r-7", "standard", "2.00", 12, 11.5),
    )
    goals = {"t-1": "g-1", "t-2": "g-1", "t-3": None, "t-4": "g-2", "t-5": None, "t-6": "g-1"}
    types = {"t-5": "smoke", "t-6": "plan"}

    found = performance.summary(recorded, goals, NOW - timedelta(days=7), NOW, types)

    assert (found["tasks"], found["merged"]) == (3, 1)
    assert found["cost_per_task"] == {"average": 5.6667, "median": 6.0, "count": 3}
    assert found["cost_per_pull_request"] == {"average": 8.0, "median": 8.0, "count": 2}
    assert found["cost_per_goal"] == {"average": 18.0, "median": 18.0, "count": 1}
    # Σ(D × H) = 4×2 + 2×1 + 10×1 + 1×0.5 = 20.5, over Σ C = 1: failed work counts against the number.
    assert found["dollar_hours_per_completed_task"] == {"average": 20.5, "median": 10.0, "count": 1}
    assert (found["total_usd"], found["wasted_usd"], found["review_loop_usd"]) == ("19.00", "11.00", "2.00")
    assert found["planning_usd"] == "2.00"
    # t-1 merged after one run of its own (its review run is a check, not a try): green on the first try.
    assert found["tries_to_green"] == {"average": 1.0, "median": 1.0, "count": 1}
    assert found["first_try_green"] == {"rate": 1.0, "count": 1, "of": 1}
    assert found["hours"] == 4.5


def test_a_task_that_needed_a_fix_run_took_two_tries_and_is_not_first_try_green():
    recorded = _events(
        *_run("t-1", "r-1", "standard", "4.00", 10, 9),
        *_run("t-1", "r-2", "review", "1.00", 9, 8.5),
        *_run("t-1", "r-3", "fix", "2.00", 8, 7),
        *_run("t-1", "r-4", "review", "1.00", 7, 6.5),
        ("t-1", None, "pull_request_merged", {"pr_url": "u", "head_sha": "a"}, 6),
        *_run("t-2", "r-5", "standard", "3.00", 5, 4),
        ("t-2", None, "pull_request_merged", {"pr_url": "v", "head_sha": "b"}, 4),
    )

    found = performance.summary(recorded, {}, NOW - timedelta(days=7), NOW)

    assert found["tries_to_green"] == {"average": 1.5, "median": 1.5, "count": 2}
    assert found["first_try_green"] == {"rate": 0.5, "count": 1, "of": 2}


def test_a_range_with_no_finished_task_has_no_numbers_to_show():
    found = performance.summary([], {}, NOW - timedelta(days=7), NOW)

    assert found["tasks"] == 0 and found["cost_per_task"] == {"average": None, "median": None, "count": 0}
    assert found["dollar_hours_per_completed_task"]["average"] is None


def test_each_figure_over_time_is_a_value_a_day_with_the_ranges_own_and_a_trend():
    day = 24.0
    recorded = _events(
        # Three days ago: a $2 task. Two days ago: nothing. Yesterday: a $4 task and a $6 task.
        *_run("t-1", "r-1", "standard", "2.00", 3 * day + 1, 3 * day),
        *_run("t-2", "r-2", "standard", "4.00", 1 * day + 2, 1 * day + 1),
        *_run("t-3", "r-3", "standard", "6.00", 1 * day + 4, 1 * day + 3),
    )
    since = datetime(2026, 11, 21, tzinfo=timezone.utc)

    found = performance.series(recorded, {}, since, since + timedelta(days=4), {}, "day")

    assert found["buckets"] == ["2026-11-21", "2026-11-22", "2026-11-23", "2026-11-24"]
    cost = found["metrics"]["cost_per_task"]
    # A day with no task is a gap, not a zero: it says nothing about what a task costs.
    assert cost["average"] == [2.0, None, 5.0, None] and cost["count"] == [1, 0, 2, 0]
    assert cost["median"] == [2.0, None, 5.0, None]
    assert cost["overall"] == {"average": 4.0, "median": 4.0, "count": 3}
    # Through (0, 2) and (2, 5): rising 1.5 a day.
    assert cost["trend"] == {"slope": 1.5, "intercept": 2.0}
    assert set(found["metrics"]) == set(performance.CHARTED)
    assert found["metrics"]["first_try_green"]["rate"] == [None, None, None, None], "nothing merged"


def test_a_trend_needs_two_values_and_a_week_bucket_groups_seven_days():
    assert performance.trend([None, 3.0, None]) is None
    assert performance.trend([1.0, 1.0, 1.0]) == {"slope": 0.0, "intercept": 1.0}
    since = datetime(2026, 11, 1, tzinfo=timezone.utc)
    weeks = performance.series([], {}, since, since + timedelta(days=14), {}, "week")
    assert weeks["buckets"] == ["2026-11-01", "2026-11-08"]
    try:
        performance.series([], {}, since, since + timedelta(days=1), {}, "hour")
    except ValueError as err:
        assert "hour" in str(err)
    else:
        raise AssertionError("an hour bucket is refused")


def test_the_first_record_is_the_date_of_the_earliest_event():
    from meta_harness.tasks.performance import first_record

    assert first_record([]) is None
    found = [{"time_utc": "2025-11-09T01:00:00Z"}, {"time_utc": "2025-11-08T23:00:00+00:00"}, {"time_utc": "bad"}]
    assert first_record(found) == "2025-11-08"


def test_the_run_times_steering_and_the_cost_hours_pair_a_run_the_same_way():
    """One function pairs a run's `run_prompt` with its `attempt_finished` (performance.run_spans): a run named
    only in the finish's payload is one run to all three callers."""
    from meta_harness.tasks import run_times, steering

    began, ended = (NOW - timedelta(hours=2)).isoformat(), (NOW - timedelta(hours=1)).isoformat()
    prompt = {"run_id": "r-1"}
    finish = {"run_id": "r-1", "tier": "standard", "spent_usd": "1.00"}
    recorded = [
        {
            "position": 1,
            "event_type": "run_prompt",
            "task_id": "t-1",
            "run_id": "r-1",
            "time_utc": began,
            "payload": prompt,
        },
        {"position": 2, "event_type": "attempt_finished", "task_id": "t-1", "time_utc": ended, "payload": finish},
    ]

    class Reads:
        def read(self, from_position=0, limit=500, before_position=None, **filters):
            return {"events": recorded if from_position == 0 else []}

    assert performance.per_task(recorded)["t-1"]["hours"] == 1.0
    assert run_times.for_tasks(Reads(), ["t-1"])["t-1"] == {"run_seconds": 3600.0, "running_since": None}
    assert not steering.run_in_progress(recorded)


def test_a_run_id_used_again_after_a_restart_is_timed_from_its_own_start():
    """A task sent back with no pull request numbers its runs from 1 again: the second run-1 runs from its own
    prompt, not the first one's."""
    recorded = _events(
        *_run("t-1", "t-1:run-1", "standard", "1.00", 10, 9),
        *_run("t-1", "t-1:run-1", "standard", "1.00", 2, 1),
    )
    assert performance.per_task(recorded)["t-1"]["hours"] == 2.0


def test_a_run_keeps_the_kind_its_prompt_names():
    """Steering tells a review from a coding or fix run by it (tasks/steering.py)."""
    recorded = _events(
        ("t-1", "r-1", "run_prompt", {"run_id": "r-1", "kind": "task"}, 4),
        ("t-1", "r-1", "attempt_finished", {"tier": "standard"}, 3),
        ("t-1", "r-2", "run_prompt", {"run_id": "r-2", "kind": "review"}, 2),
        ("t-1", "r-3", "attempt_finished", {"tier": "fix"}, 1),
    )
    assert [(run.run_id, run.kind) for run in performance.run_spans(recorded)] == [
        ("r-1", "task"),
        ("r-3", ""),
        ("r-2", "review"),
    ]


def test_a_check_that_stopped_counts_as_no_failed_check_in_a_tasks_record():
    """A check that stopped before it finished, such as at its time limit, says nothing about the change: the
    record keeps the checks the task last passed or failed, and a stop beside a failure leaves the failure."""
    stopped = {"head_sha": "b", "state": "stopped", "failed": [], "stopped": [{"name": "web", "stop": "time_limit"}]}
    recorded = _events(
        *_run("t-1", "r-1", "standard", "1.00", 3, 2),
        ("t-1", None, "pull_request_opened", {"pr_url": "u", "branch": "b"}, 2),
        ("t-1", None, "pull_request_checks", {"head_sha": "a", "state": "passed"}, 2),
        ("t-1", None, "pull_request_checks", stopped, 1),
        *_run("t-2", "r-2", "standard", "1.00", 3, 2),
        ("t-2", None, "pull_request_checks", stopped, 2),
        *_run("t-3", "r-3", "standard", "1.00", 3, 2),
        ("t-3", None, "pull_request_checks", {**stopped, "state": "failed", "failed": ["tests"]}, 2),
    )

    found = performance.per_task(recorded)

    assert (found["t-1"]["checks"], found["t-2"]["checks"], found["t-3"]["checks"]) == (True, None, False)
