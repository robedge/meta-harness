"""The schema registry's contents: every event type a meta-harness producer may append.

A producer adds its event types here. The event service writes this registry to
its `event_type` table at startup, and validates each appended event's payload
against its type's JSON Schema. A changed payload shape gets a new
schema_version; the old version stays, so stored events keep their schema.
"""

from dataclasses import dataclass
from typing import Any


@dataclass(frozen=True)
class EventType:
    name: str
    schema_version: int
    json_schema: dict[str, Any]
    # short: per-turn text and tool output, dropped first. long: runs, routing, attempts, audit.
    retention_class: str = "long"


def _object(properties: dict[str, Any], required: list[str] | None = None) -> dict[str, Any]:
    return {
        "type": "object",
        "properties": properties,
        "required": required or [],
        "additionalProperties": True,
    }


# A check that stopped where no failure was the work's (run_service/shared.py StoppedCheck, as dataclasses.asdict sends
# it): why it stopped (code_hosts' stop), the host's own words, its time limit and usual time in seconds, the step its
# job was running, and whether Muxxy had started it again at that commit before it stopped this time. The waits for a
# pull request's checks and for a merge commit's both send it (pull_request_checks v2, merge_checks v2).
_STOPPED_CHECK = _object(
    {
        "name": {"type": "string"},
        "stop": {"type": "string"},
        "reason": {"type": "string"},
        "limit_seconds": {"type": ["integer", "null"]},
        "usual_seconds": {"type": ["integer", "null"]},
        "step": {"type": "string"},
        "started": {"type": "boolean"},
    },
    ["name"],
)


REGISTRY: list[EventType] = [
    # A test producer's event, for `mh events emit` and the event service checks.
    EventType("debug_ping", 1, _object({"n": {"type": "integer"}, "note": {"type": "string"}}, ["n"]), "short"),
    # Task service
    EventType(
        "task_created",
        1,
        _object(
            {
                "external_ref": {"type": "string"},
                "repo": {"type": "string"},
                "task_type": {"type": "string"},
                "status": {"type": "string"},
                "goal_id": {"type": ["string", "null"]},
                "parent_task_id": {"type": ["string", "null"]},
            },
            ["external_ref", "repo", "task_type", "status"],
        ),
    ),
    EventType(
        "task_status_changed",
        1,
        _object(
            {"from": {"type": "string"}, "to": {"type": "string"}, "reason": {"type": ["string", "null"]}},
            ["from", "to"],
        ),
    ),
    # The version that carries the change's kind and facts (said.py KINDS) and what a person reads: the kind's
    # sentence, or the reason cleaned, at every voice (said.served).
    EventType(
        "task_status_changed",
        2,
        _object(
            {
                "from": {"type": "string"},
                "to": {"type": "string"},
                "reason": {"type": ["string", "null"]},
                "reason_kind": {"type": ["string", "null"]},
                "reason_facts": {"type": ["object", "null"]},
                "said": {
                    "type": ["object", "null"],
                    "properties": {
                        "text": {"type": "string"},
                        "raw": {"type": "string"},
                        "kind": {"type": ["string", "null"]},
                        "voices": {"type": "object"},
                    },
                },
            },
            ["from", "to"],
        ),
    ),
    # The same, with the sentence at each tone and detail setting under `wordings`.
    EventType(
        "task_status_changed",
        3,
        _object(
            {
                "from": {"type": "string"},
                "to": {"type": "string"},
                "reason": {"type": ["string", "null"]},
                "reason_kind": {"type": ["string", "null"]},
                "reason_facts": {"type": ["object", "null"]},
                "said": {
                    "type": ["object", "null"],
                    "properties": {
                        "text": {"type": "string"},
                        "raw": {"type": "string"},
                        "kind": {"type": ["string", "null"]},
                        "wordings": {"type": "object"},
                    },
                },
            },
            ["from", "to"],
        ),
    ),
    # The same, with the failed task's diagnosed cause and next step. Other status changes carry both as null.
    EventType(
        "task_status_changed",
        4,
        _object(
            {
                "from": {"type": "string"},
                "to": {"type": "string"},
                "reason": {"type": ["string", "null"]},
                "reason_kind": {"type": ["string", "null"]},
                "reason_facts": {"type": ["object", "null"]},
                "said": {
                    "type": ["object", "null"],
                    "properties": {
                        "text": {"type": "string"},
                        "raw": {"type": "string"},
                        "kind": {"type": ["string", "null"]},
                        "wordings": {"type": "object"},
                    },
                },
                "cause": {"type": ["string", "null"]},
                "next": {"type": ["string", "null"]},
            },
            ["from", "to", "cause", "next"],
        ),
    ),
    # The same, with the title of the step a review loop stopped at when no review's findings stand: its card's
    # summary (supervisor/explain.py stop_title), such as "A check stopped at its time limit". Null otherwise.
    EventType(
        "task_status_changed",
        5,
        _object(
            {
                "from": {"type": "string"},
                "to": {"type": "string"},
                "reason": {"type": ["string", "null"]},
                "reason_kind": {"type": ["string", "null"]},
                "reason_facts": {"type": ["object", "null"]},
                "said": {
                    "type": ["object", "null"],
                    "properties": {
                        "text": {"type": "string"},
                        "raw": {"type": "string"},
                        "kind": {"type": ["string", "null"]},
                        "wordings": {"type": "object"},
                    },
                },
                "cause": {"type": ["string", "null"]},
                "next": {"type": ["string", "null"]},
                "summary": {"type": ["string", "null"]},
            },
            ["from", "to", "cause", "next", "summary"],
        ),
    ),
    EventType("task_cancel_requested", 1, _object({"reason": {"type": "string"}}, ["reason"])),
    # Meta-harness run service: the RunTask workflow's route and run activities
    EventType(
        "task_routed",
        1,
        _object(
            {
                "route_no": {"type": "integer"},
                "tier": {"type": "string"},
                "method": {"type": "string"},
                "confidence": {"type": ["number", "null"]},
                "candidates": {"type": "array", "items": {"type": "string"}},
                "floor": {"type": ["string", "null"]},
                "ceiling": {"type": ["string", "null"]},
                "classifier_usd": {"type": "string"},
            },
            ["route_no", "tier", "method", "candidates"],
        ),
    ),
    EventType(
        "attempt_finished",
        1,
        _object(
            {
                "attempt": {"type": "integer"},
                "tier": {"type": ["string", "null"]},
                "candidate": {"type": "string"},
                "decision": {"type": "string", "enum": ["finished", "next_candidate", "final"]},
                "detail": {"type": "string"},
                "spent_usd": {"type": "string"},
                "status": {"type": ["string", "null"]},
                "end_reason": {"type": ["string", "null"]},
            },
            ["attempt", "candidate", "decision", "detail", "spent_usd"],
        ),
    ),
    # The same, with `paused`: a run its goal's pause stopped after its turn, whose work waits for the resume.
    EventType(
        "attempt_finished",
        2,
        _object(
            {
                "attempt": {"type": "integer"},
                "tier": {"type": ["string", "null"]},
                "candidate": {"type": "string"},
                "decision": {"type": "string", "enum": ["finished", "next_candidate", "final", "paused"]},
                "detail": {"type": "string"},
                "spent_usd": {"type": "string"},
                "status": {"type": ["string", "null"]},
                "end_reason": {"type": ["string", "null"]},
            },
            ["attempt", "candidate", "decision", "detail", "spent_usd"],
        ),
    ),
    # The filled-in prompt a run was given, recorded on the task before the run starts.
    EventType(
        "run_prompt",
        1,
        _object(
            {
                "run_id": {"type": "string"},
                "kind": {"type": "string", "enum": ["task", "review", "fix"]},
                "template": {"type": "string"},
                "prompt": {"type": "string"},
            },
            ["run_id", "kind", "template", "prompt"],
        ),
    ),
    # The repository's guidance a run was given in its system prompt: its AGENTS.md files at the task's base
    # commit, with their git blob ids, and those the 32 KB limit left out or cut (run_service/guidance.py).
    EventType(
        "run_guidance",
        1,
        _object(
            {
                "run_id": {"type": "string"},
                "base": {"type": "string"},
                "files": {
                    "type": "array",
                    "items": _object({"path": {"type": "string"}, "blob": {"type": "string"}}, ["path", "blob"]),
                },
                "left_out": {"type": "array", "items": {"type": "string"}},
                "cut": {"type": "array", "items": {"type": "string"}},
            },
            ["run_id", "base", "files", "left_out", "cut"],
        ),
    ),
    # A run was stopped because a service it was given had stopped: its database, or the egress proxy.
    EventType("run_service_lost", 1, _object({"reason": {"type": "string"}}, ["reason"])),
    # Where a run came from, as the control plane knows it (run_service/run_provenance.py), before the run starts.
    EventType(
        "run_provenance",
        1,
        _object(
            {
                "task_id": {"type": "string"},
                "run_id": {"type": "string"},
                "attempt": {"type": "integer"},
                "kind": {"type": "string", "enum": ["task", "review", "fix"]},
                "candidate": {"type": "string"},
                "template": {"type": "string"},
                "tier": {"type": ["string", "null"]},
                "follows": {"type": ["string", "null"]},
                "workflow": {"type": "integer", "minimum": 1},
                "goal_id": {"type": ["string", "null"]},
                "issue": {"type": ["string", "null"]},
                "parent_task_id": {"type": ["string", "null"]},
                "task_type": {"type": ["string", "null"]},
                "repo": {"type": ["string", "null"]},
            },
            ["task_id", "run_id", "attempt", "kind", "candidate", "template", "workflow"],
        ),
    ),
    EventType(
        "pull_request_opened",
        1,
        _object(
            {"pr_url": {"type": "string"}, "branch": {"type": "string"}, "files": {"type": "array"}},
            ["pr_url", "branch"],
        ),
    ),
    # The summary a run's pull request description holds, from the opening (fix_round 0) or a fix round, and
    # where it came from: the run's own words, or a fallback the meta-harness wrote (run_service/pr_summary.py).
    EventType(
        "pull_request_summary",
        1,
        _object(
            {
                "pr_url": {"type": "string"},
                "fix_round": {"type": "integer"},
                "source": {"type": "string", "enum": ["run", "recorded", "files"]},
                "heading": {"type": "string"},
                "text": {"type": "string"},
            },
            ["pr_url", "fix_round", "source"],
        ),
    ),
    # v2 adds, for a fix round, whether its run changed anything: false for a fix run that pushed nothing, whose
    # summary is its answer of why (run_service/activities.py _record_summary). Left out where it is not known: the
    # opening summary, and a fix round of a workflow that did not say the head before its run.
    EventType(
        "pull_request_summary",
        2,
        _object(
            {
                "pr_url": {"type": "string"},
                "fix_round": {"type": "integer"},
                "source": {"type": "string", "enum": ["run", "recorded", "files"]},
                "heading": {"type": "string"},
                "text": {"type": "string"},
                "changed": {"type": "boolean"},
            },
            ["pr_url", "fix_round", "source"],
        ),
    ),
    # v3 adds, for a fix round, what it was asked to fix (run_service/shared.py ASKS), with the failed checks by name
    # when it was asked for them and the review's round when it was asked for its findings. A round that left the
    # head where it was stores no new checks event (events.checks_id), so the next fix run's list of earlier rounds
    # is built from these (run_service/earlier_rounds.py). Left out of a fix round of a workflow from before it.
    EventType(
        "pull_request_summary",
        3,
        _object(
            {
                "pr_url": {"type": "string"},
                "fix_round": {"type": "integer"},
                "source": {"type": "string", "enum": ["run", "recorded", "files"]},
                "heading": {"type": "string"},
                "text": {"type": "string"},
                "changed": {"type": "boolean"},
                "asked": {"type": "string", "enum": ["checks", "findings", "security", "conflict"]},
                "checks": {"type": "array", "items": {"type": "string"}},
                "review_round": {"type": "integer"},
            },
            ["pr_url", "fix_round", "source"],
        ),
    ),
    # The review loop on a task's pull request
    # An operator sent a task whose workflow had ended back to the queue: a retry, or a merge they asked for
    EventType(
        "task_retried",
        1,
        _object(
            {
                "action": {"type": "string", "enum": ["retry", "merge"]},
                "resume": {"type": ["string", "null"]},
                "max_usd": {"type": ["string", "null"]},
                "retries": {"type": "integer"},
            },
            ["action", "retries"],
        ),
    ),
    # An operator started a task over: its pull request is closed and it runs fresh from the current base.
    EventType(
        "task_restarted",
        1,
        _object(
            {
                "max_usd": {"type": ["string", "null"]},
                "retries": {"type": "integer"},
                "pr_url": {"type": "string"},
            },
            ["retries"],
        ),
    ),
    # A review held for an operator before its fix run, a finding they dismissed, and their word to go on
    # An operator took a task's review over, gave it back, or gave their verdict
    EventType("operator_review_claimed", 1, _object({}, [])),
    # A task's push waits for a person to approve its change to a workflow file (tasks/workflow_changes.py), and
    # that person's approval of exactly that change. The actor of the approval is the person.
    # A model other than the author's read a change for its security, where the goal's level asks no person
    # (run_service/security_review.py). subject is the workflow change's digest, or a digest of the pull request's whole change.
    EventType(
        "security_reviewed",
        1,
        _object(
            {
                "subject": {"type": "string"},
                "passed": {"type": "boolean"},
                "summary": {"type": "string"},
                "findings": {"type": "integer"},
                "goal_id": {"type": "string"},
                "reviewer": {"type": "string"},
                "run_id": {"type": "string"},
            },
            ["subject", "passed", "reviewer", "run_id"],
        ),
    ),
    # template: the prompt that gave the verdict (security_review.TEMPLATE). A verdict belongs to its prompt.
    EventType(
        "security_reviewed",
        2,
        _object(
            {
                "subject": {"type": "string"},
                "passed": {"type": "boolean"},
                "summary": {"type": "string"},
                "findings": {"type": "integer"},
                "goal_id": {"type": "string"},
                "reviewer": {"type": "string"},
                "run_id": {"type": "string"},
                "template": {"type": "string"},
            },
            ["subject", "passed", "reviewer", "run_id", "template"],
        ),
    ),
    EventType("workflow_change_held", 1, _object({"reason": {"type": "string"}}, ["reason"])),
    EventType(
        "workflow_change_approved",
        1,
        _object(
            {"digest": {"type": "string"}, "files": {"type": "array", "items": {"type": "string"}}},
            ["digest", "files"],
        ),
    ),
    EventType("operator_review_released", 1, _object({}, [])),
    EventType(
        "operator_review_submitted",
        1,
        _object(
            {
                "verdict": {"type": "string", "enum": ["clean", "changes"]},
                "kept": {"type": "integer"},
                "findings": {"type": "integer"},
            },
            ["verdict"],
        ),
    ),
    EventType("review_hold", 1, _object({"reason": {"type": "string"}}, ["reason"])),
    EventType(
        "finding_dismissed",
        1,
        _object(
            {"round": {"type": "integer"}, "finding": {"type": "integer"}, "reason": {"type": "string"}},
            ["round", "finding", "reason"],
        ),
    ),
    # A finding's outcome as the next round's reviewer judged it: fixed or not. round and finding name it (its
    # round, and its number in that round's list from 1); judged_in is the round that judged it.
    EventType(
        "finding_resolved",
        1,
        _object(
            {
                "round": {"type": "integer"},
                "finding": {"type": "integer"},
                "outcome": {"type": "string", "enum": ["fixed", "not_fixed"]},
                "judged_in": {"type": "integer"},
                "reviewer": {"type": "string"},
            },
            ["round", "finding", "outcome", "judged_in"],
        ),
    ),
    EventType("review_proceeded", 1, _object({"round": {"type": "integer"}}, ["round"])),
    # A sysadmin saved the invite email's words, or went back to the ones Muxxy ships with (shipped true)
    EventType(
        "invite_email_changed",
        1,
        _object({"subject": {"type": "string"}, "shipped": {"type": "boolean"}}, ["subject", "shipped"]),
    ),
    # The VM's size changed (costs/machine.py): its machine type and run slots before and after, and when the
    # change took effect. The planner records one at startup when the size differs from the last recorded, and
    # an admin records an earlier change through POST /v1/costs/sizes. Slots are null on a machine with no ceiling.
    EventType(
        "machine_size_changed",
        1,
        _object(
            {
                "changed_at": {"type": "string"},
                "machine_type": {"type": "string"},
                "slots": {"type": ["integer", "null"]},
                "from_machine_type": {"type": ["string", "null"]},
                "from_slots": {"type": ["integer", "null"]},
            },
            ["changed_at", "machine_type"],
        ),
    ),
    # A sysadmin saved the privacy policy or the terms of service, or went back to Muxxy's own (shipped true)
    EventType(
        "public_page_changed",
        1,
        _object({"name": {"type": "string"}, "shipped": {"type": "boolean"}}, ["name", "shipped"]),
    ),
    # The VM's update started or ended (deploy/vm/services.sh, health/deploys.py): the id its start and end share, the
    # commit it deploys, when a start began if before it was sent (a boot), and how it ended (updated, rolled_back,
    # failed or booted). System health gives a problem seen only inside one to the deploy.
    EventType(
        "deploy_window",
        1,
        _object(
            {
                "state": {"type": "string", "enum": ["started", "ended"]},
                "deploy_id": {"type": "string"},
                "commit": {"type": "string"},
                "since": {"type": "string"},
                "outcome": {"type": "string"},
            },
            ["state", "deploy_id", "commit"],
        ),
    ),
    # A service logged an error, or a warning that is not a retry (problems.py): what it said, and how many
    # times since it was last sent. The planner lists the day's as what needs the sysadmin.
    EventType(
        "service_problem",
        1,
        _object(
            {
                "service": {"type": "string"},
                "level": {"type": "string"},
                "signature": {"type": "string"},
                "message": {"type": "string"},
                "count": {"type": "integer"},
            },
            ["service", "level", "signature", "message", "count"],
        ),
    ),
    # The same, with where it was logged, the kind its log call marked, and the task and goal ids it named
    # (problems.py VERSION), which System health reads (meta_harness/health).
    EventType(
        "service_problem",
        2,
        _object(
            {
                "service": {"type": "string"},
                "level": {"type": "string"},
                "signature": {"type": "string"},
                "message": {"type": "string"},
                "count": {"type": "integer"},
                "logger": {"type": "string"},
                "path": {"type": "string"},
                "line": {"type": "integer"},
                "mark": {"enum": ["setup", "work", "defect"]},
                "named": {"type": "array", "items": {"type": "string"}},
                "held_since": {"type": "string"},
            },
            ["service", "level", "signature", "message", "count", "logger", "path", "line", "named"],
        ),
    ),
    # The same, with a signature that includes the file the log call is in, so two files logging the same words
    # under the same logger are two problems, and template_signature, the version 2 signature (problems.py).
    EventType(
        "service_problem",
        3,
        _object(
            {
                "service": {"type": "string"},
                "level": {"type": "string"},
                "signature": {"type": "string"},
                "template_signature": {"type": "string"},
                "message": {"type": "string"},
                "count": {"type": "integer"},
                "logger": {"type": "string"},
                "path": {"type": "string"},
                "line": {"type": "integer"},
                "mark": {"enum": ["setup", "work", "defect"]},
                "named": {"type": "array", "items": {"type": "string"}},
                "held_since": {"type": "string"},
            },
            [
                "service",
                "level",
                "signature",
                "template_signature",
                "message",
                "count",
                "logger",
                "path",
                "line",
                "named",
            ],
        ),
    ),
    # The same, with where a setup problem is fixed (problems.py FIX_AT), which the Health card draws as a button.
    EventType(
        "service_problem",
        4,
        _object(
            {
                "service": {"type": "string"},
                "level": {"type": "string"},
                "signature": {"type": "string"},
                "template_signature": {"type": "string"},
                "message": {"type": "string"},
                "count": {"type": "integer"},
                "logger": {"type": "string"},
                "path": {"type": "string"},
                "line": {"type": "integer"},
                "mark": {"enum": ["setup", "work", "defect"]},
                "fix_at": {"type": "string"},
                "named": {"type": "array", "items": {"type": "string"}},
                "held_since": {"type": "string"},
            },
            [
                "service",
                "level",
                "signature",
                "template_signature",
                "message",
                "count",
                "logger",
                "path",
                "line",
                "named",
            ],
        ),
    ),
    # The same, whose mark may say outside: another system failed or did not answer (problems.MARKS).
    EventType(
        "service_problem",
        5,
        _object(
            {
                "service": {"type": "string"},
                "level": {"type": "string"},
                "signature": {"type": "string"},
                "template_signature": {"type": "string"},
                "message": {"type": "string"},
                "count": {"type": "integer"},
                "logger": {"type": "string"},
                "path": {"type": "string"},
                "line": {"type": "integer"},
                "mark": {"enum": ["setup", "work", "defect", "outside"]},
                "fix_at": {"type": "string"},
                "named": {"type": "array", "items": {"type": "string"}},
                "held_since": {"type": "string"},
            },
            [
                "service",
                "level",
                "signature",
                "template_signature",
                "message",
                "count",
                "logger",
                "path",
                "line",
                "named",
            ],
        ),
    ),
    # The same, with the frames of the exception the record carried (problems.frames), the innermost last: what a
    # filed issue names a cause from.
    EventType(
        "service_problem",
        6,
        _object(
            {
                "service": {"type": "string"},
                "level": {"type": "string"},
                "signature": {"type": "string"},
                "template_signature": {"type": "string"},
                "message": {"type": "string"},
                "count": {"type": "integer"},
                "logger": {"type": "string"},
                "path": {"type": "string"},
                "line": {"type": "integer"},
                "mark": {"enum": ["setup", "work", "defect", "outside"]},
                "fix_at": {"type": "string"},
                "frames": {"type": "array", "items": {"type": "string"}},
                "named": {"type": "array", "items": {"type": "string"}},
                "held_since": {"type": "string"},
            },
            [
                "service",
                "level",
                "signature",
                "template_signature",
                "message",
                "count",
                "logger",
                "path",
                "line",
                "named",
            ],
        ),
    ),
    # A person pressed Restart checks: the task's pull request was closed and reopened so GitHub starts its
    # checks again (planner/restart_checks_api.py)
    EventType(
        "pull_request_checks_restarted",
        1,
        _object(
            {"repo": {"type": "string"}, "number": {"type": "integer"}, "head_sha": {"type": "string"}},
            ["repo", "number"],
        ),
    ),
    # A service saw a system outside Muxxy give up or answer again (outside.py): which system, whether it
    # worked, and whether that was observed or read from its status page. Folded into which systems are down.
    EventType(
        "outside_observed",
        1,
        _object(
            {
                "system": {"type": "string"},
                "ok": {"type": "boolean"},
                "source": {"type": "string"},
                "why": {"type": "string"},
                "id": {"type": "string"},
            },
            ["system", "ok", "source"],
        ),
    ),
    # The planner's needs watch read a change to what needs the operator that no other event told: a goal's
    # needs, or with no goal the deployment's own (planner/needs.py watch). It carries nothing else: a page reads
    # the list again.
    EventType("needs_changed", 1, _object({"goal_id": {"type": "string"}}, [])),
    # A service's startup: the settings with a safe default that were set badly, so it runs on the default
    # (fallback.py). The newest for a service is what needs the operator; an empty list clears it.
    EventType(
        "settings_checked",
        1,
        _object(
            {
                "service": {"type": "string"},
                "defaulted": {
                    "type": "array",
                    "items": {
                        "type": "object",
                        "properties": {
                            "setting": {"type": "string"},
                            "value": {"type": "string"},
                            "default": {"type": "string"},
                            "fix": {"type": "string"},
                        },
                        "required": ["setting", "value", "default", "fix"],
                    },
                },
            },
            ["service", "defaulted"],
        ),
    ),
    # The supervisor: who has a task when that changes, and a task it sent back for want of a workflow
    EventType(
        "task_standing",
        1,
        _object(
            {
                "owner": {"enum": ["workflow", "scheduler", "planner", "supervisor", "operator"]},
                "situation": {"type": "string"},
                "reason": {"type": "string"},
                "ask": {"type": "string"},
            },
            ["owner", "situation", "reason"],
        ),
    ),
    # The same, with the sixth owner: `outside`, a task that waits on a system outside Muxxy that is down, and
    # which system that is (meta_harness/outside.py).
    EventType(
        "task_standing",
        2,
        _object(
            {
                "owner": {"enum": ["workflow", "scheduler", "planner", "supervisor", "operator", "outside"]},
                "situation": {"type": "string"},
                "reason": {"type": "string"},
                "ask": {"type": "string"},
                "system": {"type": "string"},
            },
            ["owner", "situation", "reason"],
        ),
    ),
    # The same, with the decision's kind and facts (said.py KINDS) and what a person reads at every voice.
    EventType(
        "task_standing",
        3,
        _object(
            {
                "owner": {"enum": ["workflow", "scheduler", "planner", "supervisor", "operator", "outside"]},
                "situation": {"type": "string"},
                "reason": {"type": "string"},
                "ask": {"type": "string"},
                "system": {"type": "string"},
                "kind": {"type": "string"},
                "facts": {"type": "object"},
                "said": {"type": "object"},
            },
            ["owner", "situation", "reason"],
        ),
    ),
    # The same, with what a person reads at the goal's autonomy (said.served): at Assertive and YOLO one sentence,
    # with the sentences of the other levels under `details`.
    EventType(
        "task_standing",
        4,
        _object(
            {
                "owner": {"enum": ["workflow", "scheduler", "planner", "supervisor", "operator", "outside"]},
                "situation": {"type": "string"},
                "reason": {"type": "string"},
                "ask": {"type": "string"},
                "system": {"type": "string"},
                "kind": {"type": "string"},
                "facts": {"type": "object"},
                "autonomy": {"enum": ["ask", "standard", "full", "yolo"]},
                "said": {
                    "type": "object",
                    "properties": {
                        "text": {"type": "string"},
                        "raw": {"type": "string"},
                        "kind": {"type": ["string", "null"]},
                        "voices": {"type": "object"},
                        "until": {"type": ["string", "null"]},
                        "autonomy": {"enum": ["full", "yolo"]},
                        "details": {
                            "type": "object",
                            "properties": {"text": {"type": "string"}, "voices": {"type": "object"}},
                        },
                    },
                },
            },
            ["owner", "situation", "reason", "autonomy"],
        ),
    ),
    # The same, with the sentence at each tone and detail setting under `wordings`.
    EventType(
        "task_standing",
        5,
        _object(
            {
                "owner": {"enum": ["workflow", "scheduler", "planner", "supervisor", "operator", "outside"]},
                "situation": {"type": "string"},
                "reason": {"type": "string"},
                "ask": {"type": "string"},
                "system": {"type": "string"},
                "kind": {"type": "string"},
                "facts": {"type": "object"},
                "autonomy": {"enum": ["ask", "standard", "full", "yolo"]},
                "said": {
                    "type": "object",
                    "properties": {
                        "text": {"type": "string"},
                        "raw": {"type": "string"},
                        "kind": {"type": ["string", "null"]},
                        "wordings": {"type": "object"},
                        "until": {"type": ["string", "null"]},
                        "autonomy": {"enum": ["full", "yolo"]},
                        "details": {
                            "type": "object",
                            "properties": {"text": {"type": "string"}, "wordings": {"type": "object"}},
                        },
                    },
                },
            },
            ["owner", "situation", "reason", "autonomy"],
        ),
    ),
    EventType(
        "task_recovered",
        1,
        _object(
            {
                "from": {"type": "string"},
                "to": {"type": "string"},
                "recoveries": {"type": "integer"},
                "why": {"type": "string"},
            },
            ["from", "to", "recoveries", "why"],
        ),
    ),
    EventType(
        "task_driven",
        1,
        _object(
            {
                # What the supervisor sent the task back for: merge or review today. A string, not a fixed
                # list, so a new kind of drive needs no new version of the event.
                "action": {"type": "string"},
                "why": {"type": "string"},
                "drives": {"type": "integer"},
                "resume": {"type": "string"},
            },
            ["action", "why", "drives"],
        ),
    ),
    # A post to a tracker or a code host that the writing pass left with no sentence: withheld, with its text as written
    EventType(
        "post_withheld",
        1,
        _object(
            {
                "destination": {"enum": ["github", "jira", "own"]},
                "kind": {"enum": ["body", "comment", "title"]},
                "text": {"type": "string"},
                "reason": {"type": "string"},
            },
            ["destination", "kind", "text", "reason"],
        ),
    ),
    # The writing pass on the texts of one post: a pull request description, a review, a comment, an issue
    EventType(
        "writing_checked",
        1,
        _object(
            {
                "kind": {"enum": ["pull_request", "review", "comment", "issue"]},
                "texts": {"type": "integer"},
                "findings": {"type": "integer"},
                "categories": {"type": "object"},
                "rewritten": {"type": "integer"},
                "kept": {"type": "integer"},
                "reasons": {"type": "array", "items": {"type": "string"}},
                "model": {"type": "string"},
                "usd_cost": {"type": "string"},
                "changes": {
                    "type": "array",
                    "items": _object({"before": {"type": "string"}, "after": {"type": "string"}}, ["before", "after"]),
                },
            },
            ["kind", "texts", "findings", "rewritten", "kept"],
        ),
    ),
    # The files a run created that carry a provenance header (run_service/provenance_headers.py): count is how many,
    # files the first of them
    EventType(
        "provenance_added",
        1,
        _object(
            {
                "run_id": {"type": "string"},
                "count": {"type": "integer"},
                "files": {"type": "array", "items": {"type": "string"}},
            },
            ["run_id", "count", "files"],
        ),
    ),
    # A running task held for budget, and the operator's answer
    EventType("budget_hold", 1, _object({"reason": {"type": "string"}}, ["reason"])),
    EventType(
        "budget_decision",
        1,
        _object(
            {"action": {"type": "string", "enum": ["raise", "end"]}, "max_usd": {"type": ["string", "null"]}},
            ["action"],
        ),
    ),
    EventType(
        "merge_checks",
        1,
        _object(
            {
                "merge_sha": {"type": "string"},
                "state": {"type": "string", "enum": ["passed", "failed", "none", "pending"]},
                "failed": {"type": "array", "items": {"type": "string"}},
                "round": {"type": "integer"},
            },
            ["merge_sha", "state"],
        ),
    ),
    # v2 names every field the wait for a merge commit's checks sends (run_service/events.py merge_checks_payload):
    # the deploy check and whether the merge is live, the base's own failures (inherited), and the checks that stopped
    # where no failure was the work's (supervisor/failures.py of_check), with their cause. Those are the base's, as
    # the failures in inherited are, so a merge whose every other check passed is passed. failed still holds only the
    # change's own failures.
    EventType(
        "merge_checks",
        2,
        _object(
            {
                "merge_sha": {"type": "string"},
                "state": {"type": "string", "enum": ["passed", "failed", "none", "pending"]},
                "failed": {"type": "array", "items": {"type": "string"}},
                "round": {"type": "integer"},
                "deploy_check": {"type": "string"},
                "live": {"type": "boolean"},
                "inherited": {"type": "array", "items": {"type": "string"}},
                "cause": {"type": "string"},
                "stopped": {"type": "array", "items": _STOPPED_CHECK},
            },
            ["merge_sha", "state"],
        ),
    ),
    # The release a merge shipped in: the first release of the repo whose commit holds the merge commit
    # (planner/shipped.py). version is the release's tag, url its page.
    EventType(
        "shipped_version",
        1,
        _object(
            {
                "merge_sha": {"type": "string"},
                "version": {"type": "string"},
                "url": {"type": "string"},
                "release_sha": {"type": "string"},
            },
            ["merge_sha", "version", "url"],
        ),
    ),
    EventType(
        "pull_request_checks",
        1,
        _object(
            {
                "head_sha": {"type": "string"},
                "state": {"type": "string", "enum": ["passed", "failed", "none"]},
                "failed": {"type": "array", "items": {"type": "string"}},
            },
            ["head_sha", "state"],
        ),
    ),
    # v2 tells a check that stopped from one that failed (supervisor/failures.py of_check). stopped: no failure is the
    # work's, and the checks in `stopped` went to their owner, named by cause. replaced: a newer commit holds the
    # checks, and head is the pull request's head now. failed still holds only the change's own failures.
    EventType(
        "pull_request_checks",
        2,
        _object(
            {
                "head_sha": {"type": "string"},
                "state": {"type": "string", "enum": ["passed", "failed", "none", "stopped", "replaced"]},
                "failed": {"type": "array", "items": {"type": "string"}},
                "inherited": {"type": "array", "items": {"type": "string"}},
                "cause": {"type": "string"},
                "stopped": {"type": "array", "items": _STOPPED_CHECK},
                "head": {"type": "string"},
            },
            ["head_sha", "state"],
        ),
    ),
    EventType(
        "pull_request_reviewed",
        1,
        _object(
            {
                "round": {"type": "integer"},
                "verdict": {"type": "string", "enum": ["clean", "changes"]},
                "reviewer": {"type": "string"},
                "head_sha": {"type": "string"},
                "findings": {"type": "integer"},
                "review_url": {"type": "string"},
            },
            ["round", "verdict", "reviewer", "head_sha"],
        ),
    ),
    EventType(
        "pull_request_merged",
        1,
        _object(
            {"pr_url": {"type": "string"}, "head_sha": {"type": "string"}, "merge_sha": {"type": "string"}},
            ["pr_url", "head_sha"],
        ),
    ),
    # The base was brought into a reviewed pull request before it merged: which of its files' changes moved,
    # and whether its clean review stands (run_service/activities.py _base_brought_in).
    EventType(
        "base_brought_in",
        1,
        _object(
            {
                "pr_url": {"type": "string"},
                "base": {"type": "string"},
                "head_sha": {"type": "string"},
                "review_stands": {"type": "boolean"},
                "moved": {"type": "array", "items": {"type": "string"}},
                "said": {"type": "object"},
            },
            ["pr_url", "base", "head_sha", "review_stands"],
        ),
    ),
    # A task's pull request closed without merging: as the planner's sweep found it, or as the run workflow closed it
    # when an operator started the task over (run_service/restart_activities.py).
    EventType(
        "pull_request_closed",
        1,
        _object({"pr_url": {"type": "string"}, "head_sha": {"type": "string"}}, ["pr_url"]),
    ),
    # Planner
    EventType(
        "goal_created",
        1,
        _object(
            {
                "goal_id": {"type": "string"},
                "statement": {"type": "string"},
                "repos": {"type": "array", "items": {"type": "string"}},
                "label": {"type": "string"},
                "modality": {"type": "string"},
                "auto_merge": {"type": "boolean"},
            },
            ["goal_id", "statement", "repos", "label", "modality"],
        ),
    ),
    EventType(
        "goal_titled",
        1,
        _object(
            {
                "goal_id": {"type": "string"},
                "title": {"type": "string"},
                "model": {"type": "string"},
                "usd_cost": {"type": "string"},
            },
            ["goal_id", "title", "model", "usd_cost"],
        ),
    ),
    # The planner wrote an update for a goal's page (planner/updates.py): one model call, and what it cost.
    EventType(
        "goal_update_written",
        1,
        _object(
            {
                "goal_id": {"type": "string"},
                "number": {"type": "integer"},
                "model": {"type": "string"},
                "usd_cost": {"type": "string"},
            },
            ["goal_id", "number", "model", "usd_cost"],
        ),
    ),
    # The planner wrote its Overview report on all running goals (planner/overview.py): the report itself, the
    # one model call and what it cost.
    EventType(
        "overview_report_written",
        1,
        _object(
            {
                "digest": {"type": "string"},
                "headline": {"type": "string"},
                "goals": {"type": "integer"},
                "model": {"type": "string"},
                "usd_cost": {"type": "string"},
                "written_at": {"type": "string"},
            },
            ["digest", "headline", "model", "usd_cost", "written_at"],
        ),
    ),
    # The planner wrote a narrative summary for one reader (planner/narratives.py): of a goal (scope is its id)
    # or of all running goals (scope "overview"), with the one model call's cost.
    EventType(
        "narrative_written",
        1,
        _object(
            {
                "scope": {"type": "string"},
                "persona": {"type": "string"},
                "digest": {"type": "string"},
                "model": {"type": "string"},
                "usd_cost": {"type": "string"},
            },
            ["scope", "persona", "digest", "model", "usd_cost"],
        ),
    ),
    # The planner wrote a goal's next steps (planner/next_steps.py): how many, with the one model call's cost.
    EventType(
        "next_steps_written",
        1,
        _object(
            {
                "goal_id": {"type": "string"},
                "digest": {"type": "string"},
                "steps": {"type": "integer"},
                "model": {"type": "string"},
                "usd_cost": {"type": "string"},
            },
            ["goal_id", "digest", "steps", "model", "usd_cost"],
        ),
    ),
    # The planner answered the operator's question about the work from the Overview's facts (planner/overview.py):
    # the question, the answer, the one model call and what it cost.
    EventType(
        "overview_question_answered",
        1,
        _object(
            {
                "question": {"type": "string"},
                "answer": {"type": "string"},
                "in_record": {"type": "boolean"},
                "model": {"type": "string"},
                "usd_cost": {"type": "string"},
                "answered_at": {"type": "string"},
            },
            ["question", "answer", "model", "usd_cost", "answered_at"],
        ),
    ),
    EventType(
        "goal_drafted",
        1,
        _object(
            {
                "label": {"type": "string"},
                "repos": {"type": "array", "items": {"type": "string"}},
                "issues": {"type": "integer"},
                "model": {"type": "string"},
                "usd_cost": {"type": "string"},
            },
            ["label", "issues", "model"],
        ),
    ),
    EventType("goal_changed", 1, _object({"goal_id": {"type": "string"}, "changes": {"type": "object"}}, ["goal_id"])),
    # A user's own settings changed: each setting by its dotted path, with its old and new value.
    EventType("user_settings_changed", 1, _object({"changes": {"type": "object"}}, ["changes"])),
    # The first time a goal's spend reaches its budget, and each month for a goal whose budget is per month:
    # block_at is null for a goal that only warns
    EventType(
        "goal_budget_reached",
        1,
        _object(
            {
                "goal_id": {"type": "string"},
                "spent_usd": {"type": "string"},
                "max_usd": {"type": "string"},
                "mode": {"type": "string", "enum": ["block", "warn"]},
                "block_at": {"type": ["string", "null"]},
            },
            ["goal_id", "spent_usd", "max_usd", "mode"],
        ),
    ),
    EventType("goal_met", 1, _object({"goal_id": {"type": "string"}, "reason": {"type": "string"}}, ["goal_id"])),
    # A person turned a goal's label watch off (on false) or on again (planner/watch.py). by: who.
    EventType(
        "goal_watch_set",
        1,
        _object(
            {"goal_id": {"type": "string"}, "on": {"type": "boolean"}, "by": {"type": "string"}},
            ["goal_id", "on", "by"],
        ),
    ),
    # The console's users: an admin invited one, changed a role, or ended one's access
    EventType(
        "user_invited",
        1,
        _object(
            {"email": {"type": "string"}, "role": {"type": "string", "enum": ["admin", "user"]}}, ["email", "role"]
        ),
    ),
    EventType(
        "user_role_changed",
        1,
        _object({"email": {"type": "string"}, "from": {"type": "string"}, "to": {"type": "string"}}, ["email", "to"]),
    ),
    EventType("user_deprovisioned", 1, _object({"email": {"type": "string"}}, ["email"])),
    # A user set or removed their own model provider key. The key itself is never in an event
    EventType("user_key_set", 1, _object({"provider": {"type": "string"}}, ["provider"])),
    EventType("user_key_removed", 1, _object({"provider": {"type": "string"}}, ["provider"])),
    # A user set or removed their own sign-in to a tracker. The token itself is never in an event
    EventType("user_tracker_set", 1, _object({"tracker": {"type": "string"}}, ["tracker"])),
    EventType("user_tracker_removed", 1, _object({"tracker": {"type": "string"}}, ["tracker"])),
    # An admin changed the email domains a user may be invited from
    EventType(
        "invite_domains_changed",
        1,
        _object(
            {
                "from": {"type": "array", "items": {"type": "string"}},
                "to": {"type": "array", "items": {"type": "string"}},
            },
            ["to"],
        ),
    ),
    # Configuration: every saved or rolled-back version, with the operator as actor
    EventType(
        "config_changed",
        1,
        _object(
            {
                "kind": {"type": "string"},
                "version": {"type": "integer"},
                "origin": {"type": "string"},
                "note": {"type": ["string", "null"]},
                "rolled_back_from": {"type": ["integer", "null"]},
            },
            ["kind", "version", "origin"],
        ),
    ),
    EventType(
        "issue_joined",
        1,
        _object(
            {"ref": {"type": "string"}, "goal_id": {"type": "string"}, "depends_on": {"type": "array"}},
            ["ref", "goal_id"],
        ),
    ),
    EventType(
        "issue_refused", 1, _object({"ref": {"type": "string"}, "reason": {"type": "string"}}, ["ref", "reason"])
    ),
    EventType("issue_closed", 1, _object({"ref": {"type": "string"}}, ["ref"])),
    # An issue sized before it became a task, with the model and its cost; and an operator's answer to one the
    # sweep held for its size or its gaps: run it anyway, or split it into the issues created
    EventType(
        "issue_sized",
        1,
        _object(
            {
                "ref": {"type": "string"},
                "goal_id": {"type": "string"},
                "size": {"type": "string", "enum": ["small", "medium", "large"]},
                "reasons": {"type": "array", "items": {"type": "string"}},
                "missing": {
                    "type": "array",
                    "items": {"type": "string", "enum": ["acceptance_checks", "paths", "testable_outcome"]},
                },
                "split": {"type": "array", "items": {"type": "string"}},
                "model": {"type": "string"},
                "usd_cost": {"type": "string"},
            },
            ["ref", "goal_id", "size", "model", "usd_cost"],
        ),
    ),
    # A goal that asks nobody goes on without the issue (planner/aside.py).
    EventType(
        "issue_set_aside",
        1,
        _object(
            {"ref": {"type": "string"}, "goal_id": {"type": "string"}, "reason": {"type": "string"}},
            ["ref", "goal_id", "reason"],
        ),
    ),
    EventType(
        "issue_released",
        1,
        _object(
            {"ref": {"type": "string"}, "goal_id": {"type": "string"}, "held_reason": {"type": ["string", "null"]}},
            ["ref", "goal_id"],
        ),
    ),
    # What the goal's owner chose for issues in another status than their project asks for (planner/ready.py).
    EventType(
        "issue_statuses_chosen",
        1,
        _object(
            {
                "goal_id": {"type": "string"},
                "included": {"type": "array", "items": {"type": "string"}},
                "left_out": {"type": "array", "items": {"type": "string"}},
            },
            ["goal_id", "included", "left_out"],
        ),
    ),
    EventType(
        "issue_split",
        1,
        _object(
            {
                "ref": {"type": "string"},
                "goal_id": {"type": "string"},
                "issues": {"type": "array", "items": {"type": "string"}},
            },
            ["ref", "goal_id", "issues"],
        ),
    ),
    # A person undid a split: the original took back its parts that were not done (planner/undo_split.py).
    EventType(
        "issue_split_undone",
        1,
        _object(
            {
                "ref": {"type": "string"},
                "goal_id": {"type": "string"},
                "taken_back": {"type": "array", "items": {"type": "string"}},
                "done": {"type": "array", "items": {"type": "string"}},
            },
            ["ref", "goal_id", "taken_back", "done"],
        ),
    ),
    # A split's part created without its original's parent, which the tracker refused (planner/split_issue.py).
    EventType(
        "issue_parent_refused",
        1,
        _object(
            {
                "ref": {"type": "string"},
                "parent": {"type": "string"},
                "from_ref": {"type": "string"},
                "goal_id": {"type": "string"},
                "action": {"type": "string"},
            },
            ["ref", "parent", "from_ref", "goal_id", "action"],
        ),
    ),
    # System health filed one of Muxxy's own defects as an issue, or linked it to the open issue that already holds
    # its signature (linked). by: the sysadmin who pressed File issue, or "automatic". model and usd_cost: the
    # health_issue job's drafting, empty and "0" for a link, which drafts nothing (docs/technical-design.md).
    EventType(
        "health_issue_filed",
        1,
        _object(
            {
                "signature": {"type": "string"},
                "ref": {"type": "string"},
                "by": {"type": "string"},
                "linked": {"type": "boolean"},
                "model": {"type": "string"},
                "usd_cost": {"type": "string"},
            },
            ["signature", "ref", "by"],
        ),
    ),
    # System health started a sysadmin goal on a filed problem's issue (health/fixing.py). by: the sysadmin who
    # pressed Fix it, or "auto_start" for a goal it started by itself. ref is the issue the goal holds.
    EventType(
        "health_goal_started",
        1,
        _object(
            {
                "signature": {"type": "string"},
                "goal_id": {"type": "string"},
                "ref": {"type": "string"},
                "by": {"type": "string"},
            },
            ["signature", "goal_id", "ref", "by"],
        ),
    ),
    # A System health problem changed in a way Needs you reads. Its fix moved on (health/verifying.py): to fix
    # merged when its sysadmin goal merged a pull request, back to filed when that goal ended with none, to verified
    # 24 quiet hours after the deploy that holds the merge, or to regressed and filed again when it came back. A
    # sysadmin dismissed it, undid a dismissal or set its kind (planner/health_api.py). A filing failed, an automatic
    # pass left it unfiled, or its issue was closed, opened again or found gone (health/filing.py). A sweep found it
    # applies again or no longer applies (health/store.py). state: the state it is in now, the same as from when only
    # something else changed. from: the state it left. goal_id: the sysadmin goal that worked it, which keeps the
    # record a sysadmin's (owners.py); left out for none.
    EventType(
        "health_problem_changed",
        1,
        _object(
            {
                "signature": {"type": "string"},
                "state": {"type": "string"},
                "from": {"type": "string"},
                "reason": {"type": "string"},
                "goal_id": {"type": "string"},
            },
            ["signature", "state", "from", "reason"],
        ),
    ),
    # The planner filed an issue for an open security alert on a repo's code host (planner/security_alerts.py):
    # a code scanning or dependency alert of high or critical severity. ref is the issue.
    EventType(
        "security_alert_filed",
        1,
        _object(
            {
                "repo": {"type": "string"},
                "kind": {"type": "string", "enum": ["code_scanning", "dependency"]},
                "number": {"type": "integer"},
                "severity": {"type": "string"},
                "ref": {"type": "string"},
            },
            ["repo", "kind", "number", "ref"],
        ),
    ),
    # The planner started the one task that fixes a repo's failing base branch (planner/base_fix.py). ref is
    # the task's issue. The actor is the operator who pressed Fix it, or the planner for a goal that does not ask.
    EventType(
        "base_fix_started",
        1,
        _object(
            {
                "goal_id": {"type": "string"},
                "repo": {"type": "string"},
                "commit": {"type": "string"},
                "ref": {"type": "string"},
            },
            ["goal_id", "repo", "ref"],
        ),
    ),
    # The issue that raises a repo's time limits that are too low, which the planner filed (planner/check_limits.py),
    # with the checks it names. The actor is the operator who pressed Raise the time limit.
    EventType(
        "check_limit_raise_started",
        1,
        _object(
            {
                "goal_id": {"type": "string"},
                "repo": {"type": "string"},
                "ref": {"type": "string"},
                "checks": {"type": "array", "items": {"type": "string"}},
            },
            ["goal_id", "repo", "ref", "checks"],
        ),
    ),
    # The issue the planner filed for a merged pull request's follow-up findings (planner/follow_ups.py).
    EventType(
        "follow_ups_filed",
        1,
        _object(
            {
                "ref": {"type": "string"},
                "from_ref": {"type": "string"},
                "goal_id": {"type": "string"},
                "pr_url": {"type": "string"},
                "findings": {"type": "integer"},
            },
            ["ref", "from_ref", "goal_id", "findings"],
        ),
    ),
    EventType(
        "pull_request_commented",
        1,
        _object(
            {
                "path": {"type": "string"},
                "line": {"type": "integer"},
                "start_line": {"type": ["integer", "null"]},
                "body": {"type": "string"},
                "url": {"type": "string"},
            },
            ["path", "line", "body"],
        ),
    ),
    EventType(
        "operator_message",
        1,
        _object(
            {
                "message_id": {"type": "integer"},
                "text": {"type": "string"},
                "when": {"type": "string", "enum": ["next_turn", "after_stop", "stop"]},
            },
            ["message_id", "text", "when"],
        ),
    ),
    # An operator's question about a task between its runs, and Muxxy's answer from the task's record
    # (tasks/questions.py): the answer, the one model call and what it cost.
    EventType("task_question_asked", 1, _object({"question": {"type": "string"}}, ["question"])),
    EventType(
        "task_question_answered",
        1,
        _object(
            {
                "question": {"type": "string"},
                "answer": {"type": "string"},
                "in_record": {"type": "boolean"},
                "model": {"type": "string"},
                "usd_cost": {"type": "string"},
            },
            ["question", "answer", "model", "usd_cost"],
        ),
    ),
    EventType(
        "attempt_chosen",
        1,
        _object({"message_id": {"type": "integer"}, "attempt": {"type": "integer"}}, ["message_id", "attempt"]),
    ),
    EventType(
        "issue_added",
        1,
        _object({"ref": {"type": "string"}, "goal_id": {"type": "string"}}, ["ref", "goal_id"]),
    ),
    # The planner could not assign a goal's issue to the person the goal names, or its owner
    # (planner/assignees.py): the issue, the person, why, and what the operator can do.
    EventType(
        "issue_not_assigned",
        1,
        _object(
            {
                "goal_id": {"type": "string"},
                "ref": {"type": "string"},
                "person": {"type": "string"},
                "reason": {"type": "string"},
                "todo": {"type": "string"},
            },
            ["goal_id", "ref", "person", "reason", "todo"],
        ),
    ),
    # The planner assigned a goal's issue (planner/assignees.py); it resolves the issue's issue_not_assigned.
    EventType(
        "issue_assigned",
        1,
        _object(
            {"goal_id": {"type": "string"}, "ref": {"type": "string"}, "person": {"type": "string"}},
            ["goal_id", "ref", "person"],
        ),
    ),
    # An issue the planner created that its tracker would not move to its project's pick-up status, and why,
    # which says what to do (planner/ready.py).
    EventType(
        "issue_not_ready",
        1,
        _object(
            {"goal_id": {"type": "string"}, "ref": {"type": "string"}, "reason": {"type": "string"}},
            ["goal_id", "ref", "reason"],
        ),
    ),
    # A feature goal's plan: a planning task asked for, a plan version saved, and the plan approved
    EventType(
        "plan_requested",
        1,
        _object(
            {"goal_id": {"type": "string"}, "task_id": {"type": "string"}, "note": {"type": ["string", "null"]}},
            ["goal_id", "task_id"],
        ),
    ),
    # The planner sorted a plan's gaps for fixes it could make itself (planner/suggestions.py): one model call.
    EventType(
        "plan_fixes_assessed",
        1,
        _object(
            {
                "goal_id": {"type": "string"},
                "version": {"type": "integer"},
                "fixes": {"type": "integer"},
                "model": {"type": "string"},
                "usd_cost": {"type": "string"},
            },
            ["goal_id", "version", "fixes", "model", "usd_cost"],
        ),
    ),
    # The supervisor applied a remedy to a stuck task (supervisor/remedies): one try, with why, what it did and
    # what comes next in plain sentences. of is the most tries the remedy makes before asking; 0 for no limit.
    EventType(
        "remedy_applied",
        1,
        _object(
            {
                "situation": {"type": "string"},
                "remedy": {"type": "string"},
                "try": {"type": "integer"},
                "of": {"type": "integer"},
                "outcome": {"type": "string", "enum": ["started", "done", "failed"]},
                "because": {"type": "string"},
                "did": {"type": "string"},
                "next": {"type": "string"},
                "error": {"type": "string"},
            },
            ["situation", "remedy", "try", "of", "outcome", "because", "did", "next"],
        ),
    ),
    # v2 is what a run of checks again records (run_service/checks_again.py record): the same, with the checks it ran
    # again by name, which Repo health counts re-runs by (planner/repo_health.py). Its words come from a said.py kind,
    # and no reader parses them. The Task Manager's own remedies record v1.
    EventType(
        "remedy_applied",
        2,
        _object(
            {
                "situation": {"type": "string"},
                "remedy": {"type": "string"},
                "try": {"type": "integer"},
                "of": {"type": "integer"},
                "outcome": {"type": "string", "enum": ["started", "done", "failed"]},
                "because": {"type": "string"},
                "did": {"type": "string"},
                "next": {"type": "string"},
                "error": {"type": "string"},
                "checks": {"type": "array", "items": {"type": "string"}},
            },
            ["situation", "remedy", "try", "of", "outcome", "because", "did", "next", "checks"],
        ),
    ),
    # The supervisor had a model read a failure its rules could not sort (supervisor/diagnose.py): one call.
    EventType(
        "failure_diagnosed",
        1,
        _object(
            {
                "goal_id": {"type": "string"},
                "kind": {"type": "string", "enum": ["transient", "permanent"]},
                "model": {"type": "string"},
                "usd_cost": {"type": "string"},
            },
            ["goal_id", "kind", "model", "usd_cost"],
        ),
    ),
    # A model drafted the parts of a held issue for an operator to edit before splitting it (planner/splits.py).
    EventType(
        "split_drafted",
        1,
        _object(
            {
                "goal_id": {"type": "string"},
                "ref": {"type": "string"},
                "parts": {"type": "integer"},
                "model": {"type": "string"},
                "usd_cost": {"type": "string"},
            },
            ["goal_id", "ref", "parts", "model", "usd_cost"],
        ),
    ),
    # A model drafted what a goal's issue lacks, the parts its sizing marked, for an operator to edit and accept
    # (planner/fix_issue.py): one model call. parts names those drafted.
    EventType(
        "issue_fix_drafted",
        1,
        _object(
            {
                "goal_id": {"type": "string"},
                "ref": {"type": "string"},
                "parts": {"type": "array", "items": {"type": "string"}},
                "model": {"type": "string"},
                "usd_cost": {"type": "string"},
            },
            ["goal_id", "ref", "parts", "model", "usd_cost"],
        ),
    ),
    # The planner gave a goal's tasks their short names (planner/naming.py): one model call. goal_id is empty
    # for tasks of no goal.
    EventType(
        "task_names_written",
        1,
        _object(
            {
                "goal_id": {"type": "string"},
                "tasks": {"type": "integer"},
                "model": {"type": "string"},
                "usd_cost": {"type": "string"},
            },
            ["goal_id", "tasks", "model", "usd_cost"],
        ),
    ),
    # An operator accepted the planner's suggested fix, which became the plan's next version, or dismissed it.
    EventType(
        "plan_fix_accepted",
        1,
        _object(
            {
                "goal_id": {"type": "string"},
                "for_version": {"type": "integer"},
                "version": {"type": "integer"},
                "drafts": {"type": "integer"},
            },
            ["goal_id", "for_version", "version"],
        ),
    ),
    EventType("plan_fix_dismissed", 1, _object({"goal_id": {"type": "string"}}, ["goal_id"])),
    # The planner took a step on a yolo goal's plan with nobody asked (planner/yolo.py): which button of the
    # plan's decision, on which version
    EventType(
        "plan_step_taken",
        1,
        _object(
            {"goal_id": {"type": "string"}, "action": {"type": "string"}, "version": {"type": "integer"}},
            ["goal_id", "action", "version"],
        ),
    ),
    # One of a repo's standing checks was run on a commit of its base branch, in the sandbox a task runs in
    # (run_service/base_checks.py). It runs once for a commit. output is the end of what it printed. goal_id
    # is the goal whose task ran it, when it has one.
    EventType(
        "base_check_ran",
        1,
        _object(
            {
                "repo": {"type": "string"},
                "commit": {"type": "string"},
                "command": {"type": "string"},
                "passed": {"type": "boolean"},
                "exit_code": {"type": "integer"},
                "output": {"type": "string"},
                "goal_id": {"type": "string"},
            },
            ["repo", "commit", "command", "passed"],
        ),
    ),
    # A person described a change to a goal (planner/goal_changes.py): saved on the goal, oldest first, and
    # taken in by a plan later. The actor is the person.
    EventType(
        "goal_change_asked",
        1,
        _object({"goal_id": {"type": "string"}, "text": {"type": "string"}}, ["goal_id", "text"]),
    ),
    # An operator said one of a plan version's open questions (gaps) is not a problem (planner/plan_api.py).
    # The gap leaves that version's gaps. The actor is the operator.
    EventType(
        "plan_gap_dismissed",
        1,
        _object(
            {"goal_id": {"type": "string"}, "version": {"type": "integer"}, "gap": {"type": "string"}},
            ["goal_id", "version", "gap"],
        ),
    ),
    # An operator connected their own GitHub account to the console, or disconnected it (planner/github_api.py).
    # The actor is the operator. Never the token.
    EventType(
        "github_connected",
        1,
        _object({"login": {"type": "string"}, "scopes": {"type": "string"}}, ["login"]),
    ),
    EventType("github_disconnected", 1, _object({})),
    # New goal showed an operator an open goal like the one they were writing, or the operator said what it is
    # (planner/similar_goals.py). answer: shown, opened, not_duplicate, same_work, different. The cut-off is
    # set from these. The new goal's description is never recorded.
    EventType(
        "goal_similarity_judged",
        1,
        _object(
            {
                "goal_id": {"type": "string"},
                "score": {"type": "number"},
                "answer": {"type": "string"},
                "cutoff": {"type": "number"},
                "model": {"type": "string"},
                "new_goal_id": {"type": "string"},
            },
            ["goal_id", "score", "answer"],
        ),
    ),
    # An operator took a goal over: it uses their GitHub connection from now on (planner/acts_as_api.py). was:
    # the operator it acted as before, empty for the GitHub App.
    EventType(
        "goal_acts_as_changed",
        1,
        _object(
            {"goal_id": {"type": "string"}, "acts_as": {"type": "string"}, "was": {"type": "string"}},
            ["goal_id", "acts_as"],
        ),
    ),
    # A plan's adversarial review (planner/plan_review.py): a reviewer of another model family than the planner's
    # was started on a plan version, and its run ended with what it found. state: done, partial, failed, canceled.
    EventType(
        "plan_review_started",
        1,
        _object(
            {
                "goal_id": {"type": "string"},
                "version": {"type": "integer"},
                "round": {"type": "integer"},
                "task_id": {"type": "string"},
                "reviewer": {"type": "string"},
            },
            ["goal_id", "version", "round", "task_id", "reviewer"],
        ),
    ),
    EventType(
        "plan_review_finished",
        1,
        _object(
            {
                "goal_id": {"type": "string"},
                "version": {"type": "integer"},
                "round": {"type": "integer"},
                "state": {"type": "string"},
                "findings": {"type": "integer"},
                "blocking": {"type": "integer"},
            },
            ["goal_id", "version", "round", "state", "findings", "blocking"],
        ),
    ),
    # An operator settled findings of a plan's review: dismissed them, or sent the planner back for them.
    EventType(
        "plan_findings_settled",
        1,
        _object(
            {
                "goal_id": {"type": "string"},
                "findings": {"type": "array", "items": {"type": "string"}},
                "how": {"type": "string", "enum": ["dismissed", "sent_back"]},
            },
            ["goal_id", "findings", "how"],
        ),
    ),
    EventType(
        "plan_saved",
        1,
        _object(
            {
                "goal_id": {"type": "string"},
                "version": {"type": "integer"},
                "source": {"type": "string", "enum": ["planned", "edited"]},
                "drafts": {"type": "integer"},
                "invalid": {"type": "array", "items": {"type": "string"}},
            },
            ["goal_id", "version", "source", "drafts"],
        ),
    ),
    # An approval of a goal's plan began creating its tasks, and one that stopped before it finished. A
    # finished one is plan_approved. Both tell a page showing the goal to read it again.
    EventType("plan_approval_started", 1, _object({"goal_id": {"type": "string"}}, ["goal_id"])),
    EventType(
        "plan_approval_stopped",
        1,
        _object({"goal_id": {"type": "string"}, "reason": {"type": "string"}}, ["goal_id", "reason"]),
    ),
    EventType(
        "plan_approved",
        1,
        _object(
            {
                "goal_id": {"type": "string"},
                "version": {"type": "integer"},
                "issues": {"type": "array", "items": {"type": "string"}},
            },
            ["goal_id", "version", "issues"],
        ),
    ),
    EventType(
        "issue_dropped",
        1,
        _object({"ref": {"type": "string"}, "goal_id": {"type": "string"}}, ["ref", "goal_id"]),
    ),
    EventType("task_unblocked", 1, _object({"ref": {"type": "string"}}, ["ref"])),
    # Meta-harness scheduler
    EventType(
        "task_admitted",
        1,
        _object({"repo": {"type": "string"}, "areas": {"type": "array", "items": {"type": "string"}}}, ["repo"]),
    ),
    EventType("task_held", 1, _object({"reason": {"type": "string"}}, ["reason"])),
    EventType(
        "kill_switch_changed",
        1,
        _object({"engaged": {"type": "boolean"}, "reason": {"type": ["string", "null"]}}, ["engaged"]),
    ),
    # The harness server Run API event stream, as the run activity's Wait step reads it. The payload is
    # the harness server event's data; seq is its event id.
    *[
        EventType(name, 1, _object({}), retention)
        for name, retention in (
            ("turn_started", "short"),
            ("model_call", "long"),
            ("tool_call", "short"),
            ("tool_result", "short"),
            ("file_changed", "short"),
            ("tests_run", "long"),
            ("guardrail_blocked", "long"),
            ("review_submitted", "long"),
            ("plan_updated", "short"),
            ("issue_drafted", "long"),
            # A planning run's decision on an issue its goal already had, and its summary of the plan.
            ("issue_planned", "long"),
            ("plan_summarized", "long"),
            ("operator_message_delivered", "long"),
            ("compacted", "short"),
            ("model_text", "short"),
            ("turn_finished", "short"),
            ("run_finished", "long"),
        )
    ],
]

# The harness server Run API event types the run activity forwards to the event service.
HARNESS_EVENT_TYPES = frozenset(
    {
        "turn_started",
        "model_call",
        "tool_call",
        "tool_result",
        "file_changed",
        "tests_run",
        "guardrail_blocked",
        "review_submitted",
        "plan_updated",
        "issue_drafted",
        "issue_planned",
        "plan_summarized",
        "operator_message_delivered",
        "compacted",
        "model_text",
        "turn_finished",
        "run_finished",
    }
)


def by_key() -> dict[tuple[str, int], EventType]:
    return {(t.name, t.schema_version): t for t in REGISTRY}


# What each event type changes of what a page shows, declared in code: the kinds in CHANGED, or nothing. This is
# the one place that says it. The event service sends the kinds with each event to a stream that asks for what
# changed (`/v1/events/tail?shown=true`), and a reader acts on them and keeps no list of types of its own.
#
# A type names a kind when a route a page reads answers differently once the event is recorded: the route reads
# events of that type, or the code that sends the event has just written what the route reads. A type read only
# as a line of a task's own run log names none: that log is a stream of its own on the task's page. Neither does
# a type whose only effect on a page is the answer to the request that sent it, or a cost counted at the next
# harvest. tests/events/test_changes.py holds the declarations.
CHANGES: dict[str, tuple[str, ...]] = {
    "attempt_chosen": ("task",),
    # A run's end: the task's row carries its run times (tasks/run_times.py), and its cost is the task's spend.
    "attempt_finished": ("task", "spend"),
    "base_brought_in": ("task",),
    "base_check_ran": ("repo",),
    "base_fix_started": ("repo", "needs"),
    "budget_decision": ("task", "needs"),
    "budget_hold": ("task", "needs"),
    "check_limit_raise_started": ("repo", "needs"),
    "compacted": (),
    "config_changed": ("config",),
    "debug_ping": (),
    "failure_diagnosed": (),
    "file_changed": (),
    "finding_dismissed": ("task",),
    "finding_resolved": ("task",),
    "follow_ups_filed": (),
    "github_connected": ("account", "needs"),
    "github_disconnected": ("account", "needs"),
    # Whose GitHub connection a goal acts as decides whether it asks for a missing permission (actions.for_scopes).
    "goal_acts_as_changed": ("goal", "needs"),
    "goal_budget_reached": ("goal", "needs"),
    # A pause or a resume changes what every task and issue of the goal shows (shown.py), not the goal alone.
    "goal_changed": ("goal", "task", "issue", "needs"),
    "goal_created": ("goal", "needs"),
    "goal_drafted": (),
    "goal_met": ("goal", "needs"),
    "goal_similarity_judged": (),
    # Each of a goal's needs names it by its title.
    "goal_titled": ("goal", "needs"),
    "goal_update_written": ("goal",),
    # A goal that stopped watching is no longer offered Stop watching beside its budget's raise (actions.asks).
    "goal_watch_set": ("goal", "needs"),
    "guardrail_blocked": (),
    "health_goal_started": ("health", "needs"),
    "health_issue_filed": ("health", "needs"),
    "health_problem_changed": ("health", "needs"),
    "invite_domains_changed": ("users",),
    "invite_email_changed": ("users",),
    "issue_added": ("issue", "needs"),
    "issue_assigned": ("issue",),
    "issue_closed": ("issue", "needs"),
    "issue_drafted": (),
    "issue_dropped": ("issue", "needs"),
    "issue_fix_drafted": (),
    "issue_joined": ("issue", "needs"),
    "issue_not_assigned": ("issue",),
    "issue_not_ready": ("issue", "needs"),
    "issue_parent_refused": (),
    "issue_planned": (),
    "issue_refused": ("issue", "needs"),
    "issue_released": ("issue", "needs"),
    "issue_set_aside": ("issue", "needs"),
    "issue_sized": ("issue", "needs"),
    "issue_split": ("issue", "needs"),
    "issue_split_undone": ("issue", "needs"),
    "issue_statuses_chosen": ("issue", "needs"),
    "kill_switch_changed": ("config",),
    "merge_checks": ("repo",),
    "model_call": (),
    "model_text": (),
    "narrative_written": ("report",),
    "needs_changed": ("needs",),
    "next_steps_written": ("goal",),
    "operator_message": ("task",),
    "operator_message_delivered": (),
    "operator_review_claimed": ("task", "needs"),
    "operator_review_released": ("task", "needs"),
    "operator_review_submitted": ("task", "needs"),
    "outside_observed": ("outside", "needs"),
    "overview_question_answered": (),
    "overview_report_written": ("report",),
    "plan_approval_started": ("plan", "needs"),
    "plan_approval_stopped": ("plan", "needs"),
    "plan_approved": ("plan", "goal", "needs"),
    "plan_findings_settled": ("plan", "needs"),
    "plan_fix_accepted": ("plan", "needs"),
    "plan_fix_dismissed": ("plan", "needs"),
    "plan_fixes_assessed": ("plan", "needs"),
    "goal_change_asked": ("goal",),
    "plan_gap_dismissed": ("plan", "needs"),
    "plan_requested": ("plan", "needs"),
    "plan_review_finished": ("plan", "needs"),
    "plan_review_started": ("plan", "needs"),
    "plan_saved": ("plan", "needs"),
    "plan_step_taken": ("plan",),
    "plan_summarized": (),
    "plan_updated": ("plan", "needs"),
    "provenance_added": (),
    "public_page_changed": ("config",),
    "pull_request_checks": ("task",),
    "pull_request_checks_restarted": ("task",),
    "pull_request_closed": ("task", "issue"),
    "pull_request_commented": ("task",),
    "pull_request_merged": ("task", "issue", "needs"),
    "pull_request_opened": ("task", "issue"),
    "pull_request_reviewed": ("task",),
    "pull_request_summary": ("task", "issue"),
    "remedy_applied": ("task", "needs"),
    "review_hold": ("task", "needs"),
    "review_proceeded": ("task", "needs"),
    "review_submitted": ("task",),
    "run_finished": ("spend",),
    "run_guidance": (),
    # A run's start: the task's row carries its run times (tasks/run_times.py).
    "run_prompt": ("task",),
    "run_provenance": (),
    "run_service_lost": ("task", "needs"),
    "security_alert_filed": (),
    "security_reviewed": ("task",),
    "deploy_window": ("health",),
    "machine_size_changed": ("config",),
    "service_problem": ("health", "needs"),
    # The planner sends its report again when the tracker's lists turn System health off or on, which the Health
    # page and System health's needs read (health/settings.py current).
    "settings_checked": ("needs", "health"),
    "shipped_version": (),
    "split_drafted": ("issue",),
    "task_admitted": (),
    "task_cancel_requested": ("task",),
    "task_created": ("task", "issue"),
    "task_driven": ("task", "needs"),
    "task_held": ("task", "needs"),
    # A task's need names it by its short name (actions._title).
    "task_names_written": ("task", "needs"),
    "task_question_answered": ("task",),
    "task_question_asked": ("task",),
    "task_recovered": ("task", "needs"),
    "task_restarted": ("task", "needs"),
    "task_retried": ("task", "needs"),
    "task_routed": (),
    "task_standing": ("task", "needs"),
    "task_status_changed": ("task", "issue", "needs"),
    "task_unblocked": ("task",),
    "tests_run": (),
    "post_withheld": (),
    "tool_call": (),
    "tool_result": (),
    "turn_finished": (),
    "turn_started": (),
    "user_deprovisioned": ("users",),
    "user_invited": ("users",),
    "user_key_removed": ("account", "needs"),
    "user_key_set": ("account", "needs"),
    "user_role_changed": ("users",),
    "user_settings_changed": ("account", "needs"),
    "user_tracker_removed": ("account",),
    "user_tracker_set": ("account",),
    "workflow_change_approved": ("task", "needs"),
    "workflow_change_held": ("task", "needs"),
    "writing_checked": ("spend",),
}
# The things a declaration may name: what a page's read shows.
CHANGED = (
    # The work: a task, a goal's issue, a goal, its plan, and what needs the operator.
    "task",
    "issue",
    "goal",
    "plan",
    "needs",
    # What a task's runs and the writing passes on its posts cost, and so what its goal has spent
    # (tasks/spend.py).
    "spend",
    # What Muxxy wrote for a reader about the work: the Overview's report, a narrative.
    "report",
    # A repo's base branch and its checks.
    "repo",
    # The signed-in person's own settings, keys and connections.
    "account",
    # The deployment's configuration, its switches, its size and its public pages.
    "config",
    # Which systems outside Muxxy are down.
    "outside",
    # Who may sign in.
    "users",
    # System health's problems and what it did about them.
    "health",
)
# The kinds every console shows, whoever owns the work. An event that names one reaches every stream that asks
# for what changed, which is sent no payload (owners.event_clause).
EVERYONES = ("config", "outside")
# The kinds that are a person's own. An event that names one reaches the person who did it.
OWN = ("account",)


def naming(*kinds: str) -> list[str]:
    """The event types that change one of these kinds, or with no kind named, the types that change anything."""
    return sorted(name for name, changes in CHANGES.items() if (set(changes) & set(kinds) if kinds else changes))
