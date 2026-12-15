"""Runs the RunTask workflow and its activities on the run-task task queue.

Checks every tier candidate in config/models.json against
config/harness_profiles.json before it polls, and stops on the first bad one.

Stops on SIGINT or SIGTERM. Shutdown cancels a running run_harness attempt,
which leaves pi running in its per-run sandbox for the next attempt to find.

Log lines from workflow code start with [workflow], from activity code with
[activity]. The SDK's own warnings, such as an activity attempt that failed,
start with their logger name.
"""

import asyncio
import logging
import signal
import sys
from datetime import timedelta

from temporalio import activity, workflow
from temporalio.client import Client
from temporalio.worker import Worker

from meta_harness import charter, clients, fallback, local_repos, prompts
from meta_harness.local_clis import tools as local_tools
from meta_harness.outbound import rules as writing_rules
from meta_harness import passes
from meta_harness.run_service import events, provenance_headers, routing, run_folders
from meta_harness import logs
from meta_harness.logs import JournalFormatter
from meta_harness.run_service.activities import (
    base_health,
    repair_base,
    asks_nobody,
    security_prompt,
    keep_security_review,
    post_comment,
    deliver_message,
    cleanup_run,
    goal_auto_merge,
    goal_merge_opens,
    loop_prompt,
    merge_pr,
    post_review,
    review_follow_ups,
    prepare,
    publish,
    review_policy,
    route,
    run_harness,
    wait_checks,
    wait_merge_checks,
)
from meta_harness.run_service.acting_interceptor import ActingInterceptor
from meta_harness.run_service.errors_interceptor import ErrorsInterceptor
from meta_harness.run_service.base_activities import bring_base
from meta_harness.run_service.base_checks import known_base_checks, run_base_checks
from meta_harness.run_service.budget_activities import budget_hold, goal_budget, goal_parallel_budget
from meta_harness.run_service.prompt_activities import record_prompt
from meta_harness.run_service.resume_activities import resume_state
from meta_harness.run_service.restart_activities import close_for_restart
from meta_harness.run_service.shared import TASK_QUEUE, TEMPORAL_ADDRESS, TEMPORAL_NAMESPACE
from meta_harness.run_service.task_activities import (
    load_task,
    record_attempt,
    record_published,
    record_route,
    set_task_status,
)
from meta_harness.run_service.workflows import RunTask
from meta_harness.run_service.pause_activities import keep_paused_work

LOG_TAGS = {"temporalio.workflow": "[workflow]", "temporalio.activity": "[activity]"}


class _TagFormatter(JournalFormatter):
    def format(self, record: logging.LogRecord) -> str:
        tag = LOG_TAGS.get(record.name, f"[{record.name}]")
        return f"{tag} {super().format(record)}"


def _configure_logging() -> None:
    """Sends the SDK's workflow and activity loggers to stdout, which make run writes to worker.log.

    The SDK appends the full workflow or activity info to every message by
    default. The sample's messages name the ids they need, so that is turned off.
    """
    logs.configure(formatter=_TagFormatter("%(message)s"))
    # The worker's errors reach the sysadmin too (problems.py).
    from meta_harness import problems

    client = clients.events("worker")
    problems.install("run service", client.emit, client.read, client.flush)
    # What the worker sees of the systems outside Muxxy is shared with the other services (outside.py).
    from meta_harness import outside

    outside.install(client.emit, client.read)
    workflow.logger.workflow_info_on_message = False
    activity.logger.activity_info_on_message = False


# How long a stopping worker lets its running activities finish (mh-worker.service's TimeoutStopSec is longer).
GRACEFUL_STOP = timedelta(seconds=60)


async def main() -> None:
    _configure_logging()
    try:
        for line in routing.validate():
            print(f"[worker] {line}", flush=True)
    except ValueError as err:
        print(f"[worker] the routing configuration is not usable: {err}", flush=True)
        sys.exit(1)
    try:
        writing_rules.check_settings()
    except RuntimeError as err:
        print(f"[worker] the writing pass's settings are not usable: {err}", flush=True)
        sys.exit(1)
    try:
        charter.check_settings()
    except RuntimeError as err:
        print(f"[worker] the charter is not usable: {err}", flush=True)
        sys.exit(1)
    try:
        prompts.check_settings()
    except RuntimeError as err:
        print(f"[worker] a prompt is not usable: {err}", flush=True)
        sys.exit(1)
    try:
        provenance_headers.check_settings()
    except RuntimeError as err:
        print(f"[worker] the provenance header settings are not usable: {err}", flush=True)
        sys.exit(1)
    try:
        local_repos.check_settings()
    except RuntimeError as err:
        print(f"[worker] the local repo settings are not usable: {err}", flush=True)
        sys.exit(1)
    try:
        if local_tools.enabled():
            print("[worker] MH_LOCAL_TOOLS is on: runs may use the coding tools installed on this machine", flush=True)
    except RuntimeError as err:
        print(f"[worker] the local tools setting is not usable: {err}", flush=True)
        sys.exit(1)
    # Which settings fell back to their default (fallback.py), for what needs the operator. A report that cannot
    # be recorded is printed; the worker still starts.
    try:
        events.emit("settings_checked", fallback.checked("worker"))
    except Exception as err:  # noqa: BLE001
        print(f"[worker] could not record its settings: {err}", flush=True)
    client = await Client.connect(TEMPORAL_ADDRESS, namespace=TEMPORAL_NAMESPACE)
    worker = Worker(
        client,
        task_queue=TASK_QUEUE,
        workflows=[RunTask],
        interceptors=[ActingInterceptor(), ErrorsInterceptor()],
        activities=[
            prepare,
            route,
            run_harness,
            cleanup_run,
            publish,
            wait_checks,
            wait_merge_checks,
            review_policy,
            loop_prompt,
            post_review,
            review_follow_ups,
            goal_auto_merge,
            goal_merge_opens,
            merge_pr,
            load_task,
            set_task_status,
            record_route,
            record_attempt,
            record_published,
            record_prompt,
            goal_budget,
            goal_parallel_budget,
            budget_hold,
            keep_paused_work,
            base_health,
            repair_base,
            asks_nobody,
            security_prompt,
            keep_security_review,
            bring_base,
            known_base_checks,
            run_base_checks,
            post_comment,
            resume_state,
            close_for_restart,
            deliver_message,
        ],
        # A cancel reaches an activity only in the reply to a heartbeat. The SDK holds
        # heartbeats back to 0.8 x the heartbeat timeout by default (8 s here); this
        # sends them every second, so a cancel stops pi within about a second.
        max_heartbeat_throttle_interval=timedelta(seconds=1),
        # A deploy stops the worker on every merge. It stops taking work at once, and the activities it is running
        # get this long to finish before they are cut short: deploy/vm/units/mh-worker.service waits longer.
        graceful_shutdown_timeout=GRACEFUL_STOP,
    )
    stop = asyncio.Event()
    loop = asyncio.get_running_loop()
    for signum in (signal.SIGINT, signal.SIGTERM):
        loop.add_signal_handler(signum, stop.set)
    async with worker:
        print(f"[worker] polling task queue {TASK_QUEUE} on {TEMPORAL_ADDRESS}", flush=True)
        sweeping = passes.every("run-folders", max(run_folders.SWEEP_SECONDS, 60.0), run_folders.sweep_async)
        await stop.wait()
        sweeping.cancel()
        print("[worker] shutting down", flush=True)
    # Send the events still in the outbox before the process ends.
    events.close()
    print("[worker] stopped", flush=True)


if __name__ == "__main__":
    asyncio.run(main())
