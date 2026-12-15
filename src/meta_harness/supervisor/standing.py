"""The supervisor's record of who has each open task.

One row per task that has not ended closed: who has it (rules.OWNERS), which situation decided that, why,
what an operator is asked to do, since when, and what the supervisor's own actions on it came to. The Task
API serves a task's row as its `standing` (`get`, `for_tasks`), read here because the table is the
supervisor's.
"""

from dataclasses import dataclass
from datetime import UTC, datetime

import psycopg
from psycopg.types.json import Jsonb
from psycopg.rows import dict_row

from meta_harness import outside, said
from meta_harness.supervisor.rules import WAITS_ON_OUTSIDE, Decision, over

# The situation in which the Task Manager found a review_unresolved task's last review passed at its pull request's
# current commit (rules._parked).
PASSED = "review_clean_conflict"


def review_passed(situation: str, facts: dict | None) -> bool:
    """Whether a standing says the Task Manager found the task's last review passed at its pull request's current
    commit: the ask for its merge or the Task Manager's own step (its situation), or that ask set aside or taken at
    YOLO (its facts' cause, rules._stopped). Every reader then asks for the merge (failures.review_passed)."""
    return PASSED in (situation, (facts or {}).get("cause"))


def review_conflicts(situation: str, facts: dict | None) -> bool:
    """Whether a standing that says the review passed (review_passed) found the pull request conflicting with its base
    too, which its decision's facts keep (`conflict`, rules._parked), so a card speaks of a conflict only then."""
    return review_passed(situation, facts) and bool((facts or {}).get("conflict"))


@dataclass
class Standing:
    task_id: str
    owner: str
    situation: str
    reason: str
    ask: str
    since: datetime
    attempts: int
    acted_at: datetime | None
    last_error: str
    # The outside system the task waits on (outside.py), when its owner is outside.
    system: str = ""


def read(conn: psycopg.Connection) -> dict[str, Standing]:
    """Every task's standing as the last pass left it."""
    with conn.cursor(row_factory=dict_row) as cur:
        cur.execute(
            "SELECT task_id, owner, situation, reason, coalesce(ask, '') AS ask, since, attempts, acted_at, "
            "coalesce(last_error, '') AS last_error, coalesce(system, '') AS system FROM supervisor.standing"
        )
        return {row["task_id"]: Standing(**row) for row in cur.fetchall()}


def save(conn: psycopg.Connection, task_id: str, decision: Decision) -> bool:
    """Save where a pass found the task. A task still in the situation it was in keeps when it entered it and
    what the supervisor did there; one in a new situation starts again. Returns whether the situation is new."""
    row = conn.execute(
        "INSERT INTO supervisor.standing (task_id, owner, situation, reason, ask, moves, saw, system, kind, facts) "
        "VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s) "
        "ON CONFLICT (task_id) DO UPDATE SET owner = EXCLUDED.owner, reason = EXCLUDED.reason, ask = EXCLUDED.ask, "
        "kind = EXCLUDED.kind, facts = EXCLUDED.facts, "
        "moves = EXCLUDED.moves, saw = EXCLUDED.saw, system = EXCLUDED.system, checked_at = now(), "
        "since = CASE WHEN standing.situation = EXCLUDED.situation THEN standing.since ELSE now() END, "
        "attempts = CASE WHEN standing.situation = EXCLUDED.situation THEN standing.attempts ELSE 0 END, "
        "acted_at = CASE WHEN standing.situation = EXCLUDED.situation THEN standing.acted_at ELSE NULL END, "
        "last_error = CASE WHEN standing.situation = EXCLUDED.situation THEN standing.last_error ELSE NULL END, "
        "situation = EXCLUDED.situation "
        "RETURNING since = checked_at",
        (
            task_id,
            decision.owner,
            decision.situation,
            decision.reason,
            decision.ask or None,
            Jsonb(list(decision.moves)) if decision.moves else None,
            decision.saw or None,
            decision.system or None,
            decision.kind or None,
            Jsonb(decision.facts) if decision.facts else None,
        ),
    ).fetchone()
    return bool(row[0])


def acted(conn: psycopg.Connection, task_id: str, error: str = "") -> None:
    """Note one action of the supervisor's on the task, and why it failed when it did."""
    conn.execute(
        "UPDATE supervisor.standing SET attempts = attempts + 1, acted_at = now(), last_error = %s WHERE task_id = %s",
        (error or None, task_id),
    )


def forget(conn: psycopg.Connection, keep: list[str]) -> None:
    """Drop the rows of tasks a pass no longer lists: they ended closed, and nothing is left to have."""
    conn.execute("DELETE FROM supervisor.standing WHERE NOT (task_id = ANY(%s))", (keep,))


def for_tasks(conn: psycopg.Connection, task_ids: list[str], autonomy: dict[str, str] | None = None) -> dict[str, dict]:
    """Each of these tasks' standing as the Task API serves it. A task with none is left out. `outside` is the
    id of the outside system the task waits on, or None.

    An unreadable table says who has none of these tasks, which is Muxxy's database not answering and no
    person's to act on: each task then stands as waiting on the database, so no page reads a failed task as
    its owner's to retry. A task's page still shows the task."""
    if not task_ids:
        return {}
    try:
        with conn.cursor(row_factory=dict_row) as cur:
            cur.execute(
                "SELECT task_id, owner, situation, reason, ask, since, checked_at, attempts, last_error, "
                "coalesce(moves, '[]'::jsonb) AS moves, coalesce(saw, '') AS saw, system, kind, facts "
                "FROM supervisor.standing WHERE task_id = ANY(%s)",
                (task_ids,),
            )
            rows = cur.fetchall()
    except psycopg.Error as err:
        outside.gave_up("database", str(err))
        return {task_id: unread() for task_id in task_ids}
    return {
        row["task_id"]: {
            **{
                key: row[key]
                for key in ("owner", "situation", "reason", "ask", "attempts", "last_error", "moves", "saw")
            },
            "since": row["since"].isoformat(),
            "checked_at": row["checked_at"].isoformat(),
            # Nobody has the task and nothing more is done for it: said as that, not as someone's.
            "over": over(row["owner"], row["situation"]),
            "system": row["system"] or "",
            "outside": (row["system"] or None) if row["owner"] == "outside" else None,
            "review_passed": review_passed(row["situation"], row["facts"]),
            "review_conflicts": review_conflicts(row["situation"], row["facts"]),
            # What a person reads for the standing, at every voice (said.py `served`): the decision's sentence, or
            # for a row from before kinds, its reason cleaned.
            # autonomy: each task's goal's level, at which Assertive and YOLO read one sentence.
            "said": said.served(row["reason"], row["kind"], row["facts"], (autonomy or {}).get(row["task_id"])),
        }
        for row in rows
    }


def unread() -> dict:
    """The standing of a task whose record could not be read: it waits on Muxxy's database, and nobody is asked."""
    now = datetime.now(UTC).isoformat()
    return {
        "owner": "outside",
        "situation": WAITS_ON_OUTSIDE,
        "reason": outside.says("database"),
        "ask": None,
        "attempts": 0,
        "last_error": None,
        "moves": [],
        "saw": "",
        "since": now,
        "checked_at": now,
        "over": False,
        "system": "database",
        "outside": "database",
        "said": said.served(outside.says("database")),
    }


def get(conn: psycopg.Connection, task_id: str, autonomy: str | None = None) -> dict | None:
    return for_tasks(conn, [task_id], {task_id: autonomy} if autonomy else None).get(task_id)
