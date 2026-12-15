"""The meta-harness run service's events, sent through the event service client library.

One client per worker process. Activities call `emit`, which queues the event
and returns; the client's outbox sends it. An activity whose event must be
stored before the workflow goes on calls `append`, which sends it at once and
raises on any failure, so Temporal retries the activity. Event ids come from `stable_id`
where a Temporal retry would otherwise append the same fact twice: the event
service ignores an event_id it has stored.
"""

from collections.abc import Collection, Sequence
from functools import cache
from typing import Any

from meta_harness import clients
from meta_harness.events.client import EventClient, new_event, stable_event_id


@cache
def client() -> EventClient:
    return clients.events("run")


def emit(event_type: str, payload: dict[str, Any], **fields: Any) -> None:
    client().emit(event_type, payload, **fields)


def append(event_type: str, payload: dict[str, Any], **fields: Any) -> None:
    """Append one event now, not through the outbox. Raises when the event service does not store it."""
    events_client = client()
    events_client.append([new_event(event_type, fields.pop("source", events_client.source), payload, **fields)])


def stable_id(*parts: object, since: object = None) -> str:
    """An event id by the one rule every service uses (events.client.stable_event_id). A fact that can happen
    again passes since, so each time is its own event. With no since, the id is the one the run service always made."""
    return stable_event_id(*parts, since=since)


def checks_id(task_id: str, head_sha: str, state: str, failed: Collection[str]) -> str:
    """The id of a pull_request_checks event. The run's wait for checks and the planner's sweep both record the
    outcome at a head, and both make its id here, so the event service keeps one whoever saw it first. The outcome
    is the since: a check re-run at the same head that ends another way is a new fact, and its event is kept."""
    return stable_id(task_id, "pull_request_checks", head_sha, since=f"{state}:{','.join(sorted(set(failed)))}")


# The version of pull_request_checks that the run's wait for checks and the planner's sweep record. v2 tells a stopped
# check from a failed one (events/types.py).
CHECKS_VERSION = 2


def checks_payload(
    head_sha: str,
    state: str,
    failed: Collection[str],
    inherited: Collection[str] = (),
    cause: str = "",
    stopped: Sequence[dict[str, Any]] = (),
    head: str = "",
) -> dict[str, Any]:
    """A pull_request_checks payload at CHECKS_VERSION, with only the fields its outcome has: the base's own failures
    beside the change's, and for a stop its cause and checks, or for a newer commit the pull request's head now."""
    payload: dict[str, Any] = {"head_sha": head_sha, "state": state, "failed": list(failed)}
    return {**payload, **_present(inherited=list(inherited), cause=cause, stopped=list(stopped), head=head)}


def _present(**fields: Any) -> dict[str, Any]:
    """The optional fields of a checks payload that its outcome has: one that is empty is left out, so a reader of
    either version finds a field only when it says something."""
    return {key: value for key, value in fields.items() if value}


def summary_version(payload: dict[str, Any]) -> int:
    """The version of pull_request_summary a summary payload is recorded at (events/types.py): v3 for a fix round's
    that says what it was asked (asked), v2 for one that says only whether its run changed anything (changed), and v1
    for any other. The oldest that holds its fields, so an event service rolled back under a newer worker refuses
    only the summaries it cannot hold."""
    if "asked" in payload:
        return 3
    return 2 if "changed" in payload else 1


# The version of merge_checks that the wait for a merge commit's checks records. v2 adds the checks that stopped where
# no failure was the work's, and their cause (events/types.py).
MERGE_CHECKS_VERSION = 2


def merge_checks_payload(
    merge_sha: str,
    state: str,
    failed: Collection[str],
    round_no: int,
    live: dict[str, Any],
    inherited: Collection[str] = (),
    cause: str = "",
    stopped: Sequence[dict[str, Any]] = (),
) -> dict[str, Any]:
    """A merge_checks payload at MERGE_CHECKS_VERSION, with only the fields its outcome has: what the deploy check
    says (live: deploy_check and live, as activities._live and the base's checks decide them), the base's own failures
    beside the change's, and the checks that stopped where no failure was the work's, with their cause."""
    payload: dict[str, Any] = {"merge_sha": merge_sha, "state": state, "failed": list(failed), "round": round_no}
    return {**payload, **live, **_present(inherited=list(inherited), cause=cause, stopped=list(stopped))}


def close() -> None:
    if client.cache_info().currsize:
        client().close()
