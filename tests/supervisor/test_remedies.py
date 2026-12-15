"""Remedies: every one the rules can name has a module, and every try is recorded in one fixed shape."""

from datetime import UTC, datetime, timedelta
from decimal import Decimal

from meta_harness import db
from meta_harness.supervisor import ledger, rules
from meta_harness.supervisor.remedies import OUTCOMES, registry
from meta_harness.supervisor.rules import ACTIONS, decide
from meta_harness.tasks.store import MAX_DRIVES, MAX_RESTART_RETRIES

from .test_loop import Events, Host, Tasks, Workflows, migrated  # noqa: F401
from .test_rules import _every


def test_every_remedy_the_rules_can_name_has_a_module():
    named = {decide(facts).action for facts in _every()} - {""}
    assert named <= set(registry.REMEDIES), f"no module for {sorted(named - set(registry.REMEDIES))}"
    assert set(ACTIONS) == set(registry.REMEDIES), "the rules' list of actions and the registry agree"
    try:
        registry.get("nonsense")
    except ValueError as err:
        assert "the remedies are" in str(err)


async def test_a_remedy_is_recorded_with_why_what_was_done_and_what_comes_next():
    from meta_harness.supervisor.loop import Supervisor

    with db.connect(autocommit=True) as conn:
        conn.execute("TRUNCATE supervisor.standing, supervisor.remedy")
    tasks, events = Tasks(), Events()
    now = datetime.now(UTC)
    failed = tasks.add(
        "failed",
        goal_id="g-remedy",
        status_reason="TaskFailed: every candidate failed (3 runs)",
        status_changed_at=(now - timedelta(minutes=10)).isoformat(),
    )

    await Supervisor(tasks, events, Workflows(), Host()).pass_once(now)

    [row] = ledger.read(task_id=failed["id"])
    assert (row["situation"], row["remedy"], row["try"], row["of"], row["outcome"]) == (
        "retry_due",
        "retry",
        1,
        3,
        "started",
    )
    assert (
        row["because"]
        and row["did"] == "ran it again once its wait was over"
        and "starts from the queue" in row["next"]
    )
    assert ledger.read(goal_id="g-remedy")[0]["task_id"] == failed["id"]
    [(kind, payload, fields)] = [e for e in events.emitted if e[0] == "remedy_applied"]
    assert fields["task_id"] == failed["id"] and payload["outcome"] in OUTCOMES
    assert set(payload) == {"situation", "remedy", "try", "of", "outcome", "because", "did", "next"}


RESTARTED = (
    "TaskFailed: run 1 on harness:a/b:c ended for good: run_harness failed (WorkerShutdown): "
    "WorkerShutdown: Worker is shutting down"
)


def test_a_retry_counts_against_the_cap_the_rules_hold_it_to():
    """A retry after the worker's own restart counts restart retries, capped at MAX_RESTART_RETRIES. Any other
    retry counts drives, capped at MAX_DRIVES. The remedy's try and of are the numbers the rules use."""
    retry = registry.get("retry")
    restarted = {"status": "failed", "status_reason": RESTARTED, "drives": 3, "restart_retries": 4}
    outage = {"status": "failed", "status_reason": "TaskFailed: every candidate failed (3 runs)", "drives": 2}

    assert rules.retries(restarted) == (4, MAX_RESTART_RETRIES)
    assert (retry.tries(restarted), retry.of(restarted)) == (4, MAX_RESTART_RETRIES)
    assert rules.retries(outage) == (2, MAX_DRIVES)
    assert (retry.tries(outage), retry.of(outage)) == (2, MAX_DRIVES)
    assert not retry.counted(restarted) and retry.counted(outage)


async def test_a_restart_retry_is_recorded_with_its_restart_retries_not_its_drives():
    from meta_harness.supervisor.loop import Supervisor

    with db.connect(autocommit=True) as conn:
        conn.execute("TRUNCATE supervisor.standing, supervisor.remedy")
    tasks, events = Tasks(), Events()
    now = datetime.now(UTC)
    restarted = tasks.add(
        "failed",
        status_reason=RESTARTED,
        status_changed_at=(now - timedelta(hours=3)).isoformat(),
        drives=3,
        restart_retries=4,
    )

    await Supervisor(tasks, events, Workflows(), Host()).pass_once(now)

    [row] = ledger.read(task_id=restarted["id"])
    assert (row["situation"], row["remedy"], row["try"], row["of"]) == ("retry_due", "retry", 5, 5)
    [(_, payload, _)] = [e for e in events.emitted if e[0] == "remedy_applied"]
    assert (payload["try"], payload["of"]) == (5, 5)


async def test_only_a_retry_after_the_workers_own_restart_uses_up_a_restart_retry():
    """A retry after an outside system came back and one after the worker's own restart are both none of the task's
    tries. Only the second counts against the restart retries (rules.retries): an outage that used one up left the
    task fewer for the next deploy that stopped it."""
    from meta_harness.supervisor.loop import Supervisor
    from meta_harness.supervisor.remedies import Context

    tasks, events = Tasks(), Events()
    supervisor = Supervisor(tasks, events, Workflows(), Host())
    outage = tasks.add(
        "failed", status_reason="TaskFailed: every candidate failed (3 runs)", drives=1, restart_retries=2
    )
    restarted = tasks.add("failed", status_reason=RESTARTED, drives=1, restart_retries=2)
    retry = registry.get("retry")

    for task, situation in ((outage, "retry_after_outside"), (restarted, "retry_due")):
        decision = rules.Decision("supervisor", situation, "why", action="retry", kind=situation)
        await retry.apply(Context(task, None, None, decision, supervisor))

    assert (outage["drives"], outage["restart_retries"]) == (1, 2), "the outage's retry is none of its restart retries"
    assert (restarted["drives"], restarted["restart_retries"]) == (1, 3)
    assert tasks.uncounted == [outage["id"], restarted["id"]]


async def test_a_remedy_that_cannot_be_applied_is_recorded_as_failed_with_its_error():
    from meta_harness.supervisor.loop import Supervisor

    with db.connect(autocommit=True) as conn:
        conn.execute("TRUNCATE supervisor.standing, supervisor.remedy")
    tasks, events = Tasks(), Events()
    tasks.refuse = "the Task API is restarting"
    lost = tasks.add("running")
    supervisor = Supervisor(tasks, events, Workflows(), Host())
    await supervisor.pass_once(datetime.now(UTC))
    await supervisor.pass_once(datetime.now(UTC) + timedelta(minutes=5))

    [row] = ledger.read(task_id=lost["id"])
    assert (row["remedy"], row["outcome"]) == ("recover", "failed") and "restarting" in row["error"]
    assert row["next"] == "it is tried again later"


async def test_a_task_that_failed_on_its_own_runs_once_more_on_the_complex_tier_then_waits_for_an_operator():
    from meta_harness.supervisor.loop import Supervisor

    with db.connect(autocommit=True) as conn:
        conn.execute("TRUNCATE supervisor.standing, supervisor.remedy")
    tasks, events = Tasks(), Events()
    now = datetime.now(UTC)
    own = "TaskFailed: run 2 finished, but pi changed nothing in o/r"
    standard = tasks.add("failed", status_reason=own, status_changed_at=(now - timedelta(minutes=10)).isoformat())
    complex_ = tasks.add("failed", status_reason=own, status_changed_at=(now - timedelta(minutes=10)).isoformat())
    events.stored = [
        {"task_id": standard["id"], "event_type": "task_routed", "payload": {"tier": "standard"}},
        {"task_id": complex_["id"], "event_type": "task_routed", "payload": {"tier": "complex"}},
    ]
    supervisor = Supervisor(tasks, events, Workflows(), Host())

    await supervisor.pass_once(now)

    assert [(t, a) for t, a, *_ in tasks.driven] == [(standard["id"], "retry")]
    assert standard["complexity"] == "high", "its next route is the complex tier"
    [row] = ledger.read(task_id=standard["id"])
    assert (row["remedy"], row["try"], row["of"]) == ("retry_stronger", 1, 1)
    assert "stronger model" in row["did"] and "the Task Manager takes the next step" in row["next"]
    # The task already ran on the complex tier has no stronger model to try: an operator decides.
    assert ledger.read(task_id=complex_["id"]) == []

    # It failed again: its one stronger try is used, so now an operator is asked.
    standard.update(status="failed", status_changed_at=(now - timedelta(minutes=10)).isoformat())
    await supervisor.pass_once(now + timedelta(minutes=5))
    assert len(ledger.read(task_id=standard["id"])) == 1


def test_a_spend_limit_is_raised_only_for_the_task_within_twice_it_and_the_goals_room():
    from meta_harness import budget_request
    from meta_harness.supervisor.remedies.raise_limit import raise_to

    def held(left, limit, need, why=None):
        reason = budget_request.hold_reason("Its next run", need, why or budget_request.task_why(left, limit))
        return {"status_reason": reason}

    assert raise_to(held("0.40", "8", "3"), None) == Decimal("16"), "to twice the limit, so the next run fits too"
    assert raise_to(held("0.40", "8", "12"), None) is None, "past twice the limit, an operator decides"
    assert raise_to(held("0.40", "8", "3"), {"max_usd": "40", "spent_usd": "38"}) is None, "the goal has no room"
    assert raise_to(held("0.40", "8", "3"), {"max_usd": "40", "spent_usd": "20"}) == Decimal("16")
    assert raise_to(held("0.40", "8", "3"), {"max_usd": "40", "spent_usd": "35"}) == Decimal("13"), "the goal's room"
    goal_hold = held("0", "0", "3", why=budget_request.goal_why("g-1", "40", "40", "0", 2))
    assert raise_to(goal_hold, None) is None, "a goal's budget is never raised by a remedy"


def test_twice_the_limit_bounds_a_raise_at_every_level_and_the_ceiling_still_holds(monkeypatch):
    """Where a goal asks nobody, its budget once bounded the raise: more than twice, and made again. On 2026-12-05
    that left the most one task may spend ($100) as the only limit on a task that was not converging."""
    from meta_harness import budget_request
    from meta_harness.config import store as config_store
    from meta_harness.supervisor.remedies.raise_limit import for_task, raise_to

    monkeypatch.setattr(config_store, "task_spend_ceiling", lambda: Decimal("30"))
    task = {"status_reason": budget_request.hold_reason("Its run", "12", budget_request.task_why("0.40", "8"))}
    for goal in (
        {"max_usd": "40", "spent_usd": "5", "autonomy": "yolo"},
        {"max_usd": "40", "spent_usd": "5", "autonomy": "standard"},
        {"max_usd": None, "spent_usd": "5", "autonomy": "yolo"},
    ):
        assert raise_to(task, goal) is None, goal
    within = {"status_reason": budget_request.hold_reason("Its run", "3", budget_request.task_why("0.40", "8"))}
    assert raise_to(within, {"max_usd": "40", "spent_usd": "5", "autonomy": "yolo"}) == Decimal("16")
    monkeypatch.setattr(config_store, "task_spend_ceiling", lambda: Decimal("12"))
    assert raise_to(within, {"max_usd": "40", "spent_usd": "5", "autonomy": "yolo"}) == Decimal("12"), "a hard cap"
    of_goal = {"status_reason": budget_request.hold_reason("x", "3", budget_request.goal_why("g", "4", "4", "0", 2))}
    assert for_task(task) and not for_task(of_goal)


def test_a_raise_is_worked_out_from_the_tasks_whole_limit_and_never_past_what_one_task_may_spend(monkeypatch):
    """On 2026-11-22 a task with $8.00, of which earlier runs had spent $6.15, held for ten hours. Its hold
    read '$0.71 left of its $1.85 spend limit', so the raise asked for was to $2.85, below the $8.00 the task
    already had: the Task API refused it every pass."""
    from meta_harness import budget_request
    from meta_harness.config import store as config_store
    from meta_harness.supervisor.remedies.raise_limit import asked, over_ceiling, raise_to

    reason = budget_request.hold_reason("fix run 14", "1.14", budget_request.task_why("0.71", "1.85"))
    task = {"status_reason": reason, "max_usd": "8.0000", "spent_carried_usd": "6.1452"}

    monkeypatch.setattr(config_store, "task_spend_ceiling", lambda: Decimal("20"))
    assert asked(task) == (Decimal("8.0000"), Decimal("9.0000")), "a dollar more than the task's whole limit"
    assert raise_to(task, None) == Decimal("16.0000") and not over_ceiling(task)

    # At the most one task may spend, no raise is asked for at all.
    monkeypatch.setattr(config_store, "task_spend_ceiling", lambda: Decimal("8"))
    assert over_ceiling(task) and raise_to(task, None) is None


async def test_a_task_held_at_its_own_limit_is_raised_once_and_then_asks():
    from meta_harness import budget_request
    from meta_harness.supervisor.loop import Supervisor

    with db.connect(autocommit=True) as conn:
        conn.execute("TRUNCATE supervisor.standing, supervisor.remedy")
    tasks, events, workflows = Tasks(), Events(), Workflows()
    reason = budget_request.hold_reason("Its next run", "3", budget_request.task_why("0.40", "8"))
    task = tasks.add("running", waiting_on="budget", status_reason=reason)
    workflows.states[task["id"]] = "running"
    supervisor = Supervisor(tasks, events, workflows, Host())

    await supervisor.pass_once(datetime.now(UTC))

    assert tasks.budgeted == [(task["id"], "raise", "16.00")]
    [row] = ledger.read(task_id=task["id"])
    assert row["did"] == "raised its spend limit from $8.00 to $16.00"
    task.update(waiting_on="budget", status_reason=reason)
    await supervisor.pass_once(datetime.now(UTC) + timedelta(minutes=5))
    assert len(tasks.budgeted) == 1, "its one raise is used: now an operator decides"


async def test_a_raise_the_task_service_keeps_refusing_gives_way_and_is_logged_as_a_defect(caplog):
    """On 2026-12-05 the Task API answered a raise with 404 twelve times in six hours. A failed try was never
    counted, so the same raise was tried each hour, and nothing told anyone."""
    import logging

    from meta_harness import budget_request
    from meta_harness.supervisor.loop import Supervisor
    from meta_harness.tasks.client import TaskApiError

    with db.connect(autocommit=True) as conn:
        conn.execute("TRUNCATE supervisor.standing, supervisor.remedy")

    class Refusing(Tasks):
        def budget(self, task_id, action, max_usd=None, actor=None):
            self.asked = [*getattr(self, "asked", []), action]
            raise TaskApiError(404, "no such task")

    tasks, events, workflows = Refusing(), Events(), Workflows()
    reason = budget_request.hold_reason("Its next run", "3", budget_request.task_why("0.40", "8"))
    task = tasks.add("running", waiting_on="budget", status_reason=reason)
    workflows.states[task["id"]] = "running"
    supervisor = Supervisor(tasks, events, workflows, Host())
    start = datetime.now(UTC)

    with caplog.at_level(logging.ERROR, logger="meta_harness.supervisor.loop"):
        for hours in range(6):
            await supervisor.pass_once(start + timedelta(hours=2 * hours))

    assert tasks.asked == ["raise"] * 3, "three refusals, and the raise gives way"
    [defect] = [r for r in caplog.records if getattr(r, "problem", "") == "defect"]
    assert "raise_limit was refused 3 times" in defect.getMessage() and task["id"] not in defect.getMessage()
    with db.connect(autocommit=True) as conn:
        owner, situation = conn.execute(
            "SELECT owner, situation FROM supervisor.standing WHERE task_id = %s", (task["id"],)
        ).fetchone()
    assert (owner, situation) == ("operator", "budget_hold"), "with no goal that asks nobody, a person has the hold"
    assert len([r for r in caplog.records if getattr(r, "problem", "") == "defect"]) == 1, "said once"

    # Refusals from before a fix do not lock the remedy out: past the window it is tried again.
    with db.connect(autocommit=True) as conn:
        conn.execute(
            "UPDATE supervisor.remedy SET created_at = now() - interval '3 hours' WHERE task_id = %s", (task["id"],)
        )
    assert not ledger.gave_way(task["id"], "raise_limit")
    # A 409 is a race with someone who moved the task first, and is none of them.
    for _ in range(3):
        ledger.write(
            {
                "task_id": task["id"],
                "goal_id": None,
                "situation": "review_unresolved",
                "remedy": "start_over",
                "try": 1,
                "of": 1,
                "outcome": "failed",
                "because": "x",
                "did": "could not apply it",
                "next": "it is tried again later",
                "error": "Task API 409: the task is running",
            }
        )
    assert not ledger.gave_way(task["id"], "start_over")


async def test_a_failure_the_rules_cannot_read_is_read_once_by_a_model_and_the_rules_act_on_it():
    from meta_harness.supervisor.loop import Supervisor

    with db.connect(autocommit=True) as conn:
        conn.execute("TRUNCATE supervisor.standing, supervisor.remedy")
    tasks, events = Tasks(), Events()
    now = datetime.now(UTC)
    odd = "TaskFailed: the sandbox's disk filled while it unpacked node_modules"
    task = tasks.add("failed", status_reason=odd, status_changed_at=(now - timedelta(minutes=10)).isoformat())
    asked = []

    async def diagnoser(reason):
        asked.append(reason)
        return "transient", "a full disk is the machine's, not the task's", "claude:test-model", "0.0002"

    supervisor = Supervisor(tasks, events, Workflows(), Host(), diagnoser=diagnoser)
    await supervisor.pass_once(now)

    assert asked == [odd]
    assert [(t, a) for t, a, *_ in tasks.driven] == [(task["id"], "retry")], "read as the system's: retried"
    diagnosis = next(r for r in ledger.read(task_id=task["id"]) if r["remedy"] == "diagnose")
    assert diagnosis["finding"] == "transient" and diagnosis["did"].startswith(
        "read its failure as a problem outside it"
    )
    assert any(e[0] == "failure_diagnosed" and e[1]["usd_cost"] == "0.0002" for e in events.emitted)

    # The same failure again is not read again: the ledger has the answer.
    task.update(status="failed", status_reason=odd, status_changed_at=(now - timedelta(minutes=10)).isoformat())
    await supervisor.pass_once(now + timedelta(minutes=5))
    assert asked == [odd]


async def test_a_failure_that_cannot_be_read_is_left_to_an_operator_as_before():
    from meta_harness.supervisor import diagnose
    from meta_harness.supervisor.loop import Supervisor

    with db.connect(autocommit=True) as conn:
        conn.execute("TRUNCATE supervisor.standing, supervisor.remedy")
    tasks, events = Tasks(), Events()
    task = tasks.add(
        "failed", status_reason="TaskFailed: something nobody has seen", status_changed_at=datetime.now(UTC).isoformat()
    )
    events.stored = [{"task_id": task["id"], "event_type": "task_routed", "payload": {"tier": "complex"}}]

    async def broken(reason):
        raise diagnose.DiagnoseError("the HTTP Gateway answered 503: busy")

    await Supervisor(tasks, events, Workflows(), Host(), diagnoser=broken).pass_once(datetime.now(UTC))
    assert tasks.driven == [] and not [r for r in ledger.read(task_id=task["id"]) if r["remedy"] == "diagnose"]


async def test_a_failure_unread_for_a_providers_failure_counts_against_the_provider_not_the_gateway(monkeypatch):
    from meta_harness import outside
    from meta_harness.supervisor import diagnose
    from meta_harness.supervisor.loop import Supervisor

    with db.connect(autocommit=True) as conn:
        conn.execute("TRUNCATE supervisor.standing, supervisor.remedy")
    tasks, events = Tasks(), Events()
    task = tasks.add(
        "failed", status_reason="TaskFailed: something nobody has seen", status_changed_at=datetime.now(UTC).isoformat()
    )
    events.stored = [{"task_id": task["id"], "event_type": "task_routed", "payload": {"tier": "complex"}}]
    seen: list[str] = []

    async def provider_failed(reason):
        raise diagnose.DiagnoseError("The HTTP Gateway answered 502 (provider_error): every provider failed.")

    def gave_up(system, why):
        seen.append(outside.get(system).id)

    monkeypatch.setattr(outside, "gave_up", gave_up)
    await Supervisor(tasks, events, Workflows(), Host(), diagnoser=provider_failed).pass_once(datetime.now(UTC))
    assert seen == ["model_provider"]


def _hold(**fields):
    from meta_harness import budget_request

    reason = budget_request.hold_reason("Its next run", "3", budget_request.task_why("0.40", "8"))
    return {
        "id": "t-hold",
        "status": "running",
        "waiting_on": "budget",
        "status_reason": reason,
        "max_usd": "8.00",
        **fields,
    }


def test_the_page_hides_the_buttons_while_the_raise_is_coming_and_returns_them_when_it_is_not_made(monkeypatch):
    from meta_harness.supervisor import ledger as ledger_module
    from meta_harness.supervisor.remedies import raise_limit

    monkeypatch.setattr(raise_limit.routing, "task_policy", lambda: {"remedies": {"raise_limit": 1}})
    monkeypatch.setattr(ledger_module, "tries", lambda *_: 0)
    now = datetime.now(UTC)
    fresh = _hold(updated_at=now.isoformat())
    # Before: the raise is coming.
    assert raise_limit.for_page(fresh, None, now) == {
        "raising": True,
        "says": raise_limit.RAISING,
        "until": (now + raise_limit.RAISES_WITHIN).isoformat(),
    }
    # During: still within 2 minutes.
    assert raise_limit.for_page(fresh, None, now + timedelta(seconds=119))["raising"] is True
    # A raise that never happens: the buttons come back with the reason.
    late = raise_limit.for_page(fresh, None, now + timedelta(minutes=2))
    assert late == {"raising": False, "says": raise_limit.NOT_RAISED}
    # After: the raise was made, the task is no longer held, or its tries are used.
    assert raise_limit.for_page({**fresh, "waiting_on": None}, None, now) is None
    monkeypatch.setattr(ledger_module, "tries", lambda *_: 1)
    assert raise_limit.for_page(fresh, None, now) is None, "its one raise is used: the owner decides"


def test_the_page_asks_as_before_where_the_remedy_is_off_or_would_not_raise(monkeypatch):
    from meta_harness.supervisor import ledger as ledger_module
    from meta_harness.supervisor.remedies import raise_limit

    monkeypatch.setattr(ledger_module, "tries", lambda *_: 0)
    now = datetime.now(UTC)
    fresh = _hold(updated_at=now.isoformat())
    monkeypatch.setattr(raise_limit.routing, "task_policy", lambda: {"remedies": {"raise_limit": 0}})
    assert raise_limit.for_page(fresh, None, now) is None, "the remedy is turned off"
    monkeypatch.setattr(raise_limit.routing, "task_policy", lambda: {"remedies": {"raise_limit": 1}})
    assert raise_limit.for_page({**fresh, "cancel_requested": True}, None, now) is None
    assert raise_limit.for_page(fresh, {"status": "canceled"}, now) is None
    assert raise_limit.for_page(fresh, {"max_usd": "40", "spent_usd": "39"}, now) is None, "no room in the budget"


async def test_a_raise_the_owner_presses_as_the_remedy_runs_raises_the_limit_once():
    from meta_harness.supervisor.loop import Supervisor
    from meta_harness.supervisor.remedies import Context, raise_limit
    from meta_harness.tasks.client import TaskApiError

    tasks, events = Tasks(), Events()
    task = tasks.add("running", **{k: v for k, v in _hold().items() if k not in ("status", "id")})
    supervisor = Supervisor(tasks, events, Workflows(), Host())
    read = dict(task)
    # The owner raised to $9 after the remedy's pass read the task.
    task.update(max_usd="9.00")
    ctx = Context(read, None, None, None, supervisor)
    assert await raise_limit.RaiseLimit().apply(ctx) is None
    assert getattr(tasks, "budgeted", []) == []

    # The Task API refuses the remedy's raise because the owner's landed between its read and its call.
    task.update(max_usd="8.00")

    def refuse(*_):
        raise TaskApiError(409, "the new limit must be above the task's $11.00")

    tasks.budget = refuse
    assert await raise_limit.RaiseLimit().apply(Context(dict(task), None, None, None, supervisor)) is None


async def test_a_send_back_for_its_review_says_whether_a_review_follows():
    """A review that passed at the pull request's head stands, and the resumed loop runs only its checks
    (run_service/workflows.py _resume): the send-back's words say so. With no such review, another review runs."""
    from meta_harness.supervisor.loop import Supervisor
    from meta_harness.supervisor.remedies import Context

    tasks = Tasks()
    supervisor = Supervisor(tasks, Events(), Workflows(), Host())
    decision = rules.Decision("supervisor", "merge_check_stopped", "why", action="review", kind="merge_check_stopped")
    for remedy in ("review", "fix_again"):
        for stands in (True, False):
            task = tasks.add("ready")
            facts = rules.Facts("ready", "none", "open", "active", "", False, True, False, review_stands=stands)
            outcome = await registry.get(remedy).apply(Context(task, None, None, decision, supervisor, facts))
            assert outcome is not None
            assert ("another review" not in outcome.did) == stands, (remedy, stands, outcome.did)
            assert ("keeping the review that passed" in outcome.did) == stands, (remedy, stands, outcome.did)
    assert registry.get("review").words(Context({}, None, None, decision, supervisor)) == (
        "sent it back for another review",
        "its checks and review run again, and a fix run fixes what they find",
    ), "with no facts, the words are as before"
