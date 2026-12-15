"""Sending a parked or failed task back to the queue for one more go: its merge, its review loop, or a whole
new run after a failure on the system's side. Each send is one of the task's drives, which the Task API
counts and caps (tasks.store.MAX_DRIVES); past the cap rules.decide asks an operator instead."""

import asyncio

from meta_harness.config import kinds
from meta_harness.supervisor import rules
from meta_harness.supervisor.remedies import Context, Outcome, Remedy
from meta_harness.tasks.client import TaskApiError
from meta_harness.tasks.store import MAX_DRIVES


# Situations whose send-back is none of the task's tries: nothing the task did failed.
# A try after the outside system the task waited on came back is one of them (rules, retry_after_outside), and so is
# a send-back once the default branch changed a workflow file a task waited for (rules, check_limit_raised), which
# is made once for those commits. Nor is any a restart retry: only a retry after the worker's own restart is
# (Drive.after_restart).
UNCOUNTED_SITUATIONS = ("merge_due", "retry_after_outside", "check_limit_raised")


class Drive(Remedy):
    did = ""
    next = ""
    # What a send-back through the review loop says instead when its last review passed at the pull request's head
    # (rules.Facts review_stands): the loop keeps that verdict and runs only its checks (run_service/workflows.py
    # _resume decides by the same rule), so no review follows unless a fix changes the pull request. Empty for a
    # send-back the words fit either way.
    did_kept = ""
    next_kept = ""
    # The Task API's drive action, when it is not the remedy's own id, and the complexity the task's next runs
    # route at (None: as it was).
    action = ""
    complexity: str | None = None

    def of(self, task: dict) -> int | None:
        return MAX_DRIVES

    def tries(self, task: dict) -> int:
        return int(task.get("drives") or 0)

    def counted(self, task: dict) -> bool:
        return True

    def after_restart(self, task: dict) -> bool:
        """Whether this send-back is a retry after the worker's own restart: the only one the Task API counts
        against the task's restart retries, whatever else leaves it uncounted."""
        return False

    async def apply(self, ctx: Context) -> Outcome | None:
        from meta_harness.supervisor.loop import spent_so_far

        sup, task = ctx.supervisor, ctx.task
        spent = await asyncio.to_thread(spent_so_far, sup.events, task["id"])
        status = task.get("status")
        try:
            await asyncio.to_thread(
                sup.tasks.drive,
                task["id"],
                self.action or self.id,
                ctx.decision.reason,
                str(spent),
                self.counted(task) and ctx.decision.situation not in UNCOUNTED_SITUATIONS,
                self.complexity,
                self.after_restart(task),
            )
        except TaskApiError as err:
            # Someone sent the task back first, such as an operator's retry sent as this pass ran: the Task API
            # refuses the second send, and the task has its one retry. Nothing is tried or recorded.
            now = await asyncio.to_thread(sup.tasks.get, task["id"]) if err.status == 409 else task
            if now.get("status") == status:
                raise
            sup.forget_reads(task["id"])
            return None
        sup.forget_reads(task["id"])
        return Outcome("started", *self.words(ctx))

    def words(self, ctx: Context) -> tuple[str, str]:
        """What the send-back did and what comes next: the words for a loop that keeps a review that passed at the
        pull request's head when one stands (did_kept), else its own."""
        if self.did_kept and getattr(ctx.facts, "review_stands", False):
            return self.did_kept, self.next_kept
        return self.did, self.next


class Merge(Drive):
    id = "merge"
    did = "sent it back to merge its reviewed pull request"
    next = "it merges once its checks pass; a conflict with the default branch goes to a fix run first"


class Review(Drive):
    id = "review"
    did = "sent it back for another review"
    next = "its checks and review run again, and a fix run fixes what they find"
    did_kept = "sent it back to run its checks again, keeping the review that passed at its current commit"
    next_kept = "its checks run again, and a review runs again only if a fix changes it"


class Retry(Drive):
    id = "retry"
    did = "ran it again once its wait was over"
    next = "it starts from the queue; if a problem outside it stops it again, it waits longer next time"

    def of(self, task: dict) -> int | None:
        # The cap the rules hold this retry to: MAX_RESTART_RETRIES after the worker's own restart, else MAX_DRIVES.
        return rules.retries(task)[1]

    def tries(self, task: dict) -> int:
        return rules.retries(task)[0]

    def counted(self, task: dict) -> bool:
        # A retry after the worker's own restart is not one of the task's tries.
        return not self.after_restart(task)

    def after_restart(self, task: dict) -> bool:
        return rules.after_restart(task)

    def enabled(self, policy: dict) -> bool:
        """Whether the task policy leaves the retry remedy on: `remedies.retry` set to 0 turns it off. rules.decide
        reads it as Facts.retry_left and hands a person each failed task it would otherwise retry. The remedy does
        not check it again: a second check that refused what decide named would leave the task with nobody."""
        return kinds.remedy_tries(policy, self.id) > 0
