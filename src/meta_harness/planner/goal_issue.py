"""One issue Muxxy files for a goal on its own, for work the goal's records found, which the goal's next sweep makes a
task: the fix of a failing base (planner/base_fix.py) and the raise of a check's time limit that is too low
(planner/check_limits.py). Both file it the same way, here: in the goal's tracker, Muxxy's own when the goal's
tracker keeps one beside it, signed with the goal, the person who started it and the filing's mark, under the goal's
label, once for its key (filings.once), and taken into the goal's plan as it is.
"""

import asyncio
from typing import Any

from meta_harness import db, outbound
from meta_harness.planner import filings, store
from meta_harness.planner.sweep import goal_tracker
from meta_harness.run_service import provenance


async def file(
    goal: dict, tracker: Any, repo: str, key: str, title: str, body: str, who: str, *, of_repo: bool = False
) -> str:
    """Files the issue for the goal in repo, once for key, and takes it into the goal's plan. Returns its ref.

    of_repo: what the issue fixes is the repo's, whichever goal files it, so its filing names no goal and every
    goal's next try finds it (filings.py): a second goal that files the same key gets the open issue back, not a
    second one.

    Raises:
        TrackerError: The tracker refused the issue. Nothing is taken in, and the next try files it.
        ValueError: The tracker has no place for it.
        GoalError: Another open goal already holds the issue the key names.
    """
    writer = goal_tracker(tracker, goal)
    # Kept in Muxxy when the goal's tracker carries its own beside it: nobody asked for this in theirs.
    writer = getattr(writer, "own", None) or writer
    where = getattr(writer, "scheme", "") or "github"
    signed = provenance.Provenance(provenance.ISSUE, goal=goal["id"], by=who, filing=filings.mark(key))
    text = await outbound.for_tracker(body, where, outbound.BODY, outbound.FIXED, provenance=signed)
    headed = await outbound.for_tracker(title, where, outbound.TITLE, outbound.FIXED)
    labels = [goal["label"]] if goal.get("label") else []
    if labels:
        await writer.ensure_label(repo, labels[0])
    made = await filings.once(
        key,
        writer,
        repo,
        text,
        lambda: writer.create_issue(repo, headed, text, labels),
        "" if of_repo else goal["id"],
        labels[0] if labels else None,
    )

    def keep() -> None:
        with db.session(autocommit=True) as conn:
            store.add_refs(conn, goal["id"], [(made.ref, repo)])
            # Taken in as it is: work the goal's records found is not held for its size or for naming no paths.
            store.plan_keep(conn, goal["id"], made.ref, repo, [])

    await asyncio.to_thread(keep)
    return made.ref
