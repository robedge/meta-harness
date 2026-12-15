"""Remedies that give a stuck task to a stronger model, once, before an operator is asked.

retry_stronger  a task that failed on its own account (it could not finish the work) runs again with its
                route raised to the complex tier, so a stronger model and the careful harness profile try it
fix_again       a review its fix rounds did not settle, or checks still failing after a fix round that changed
                nothing, goes through the review loop once more with a fresh set of fix rounds. Its fix runs are a
                pair routed at the complex tier (run_service/workflows.py _fix_author). When routing gives none above
                the tier its work was written at, the pair that wrote it makes them, and the status that sends it
                back to review names that pair. Its first fix run is told what each earlier round asked and what its
                fix run said (run_service/earlier_rounds.py)

How many tries each makes is the task policy's `remedies` setting (0 turns it off), counted in the ledger.
Each is also one of the task's drives, so the Task API's own cap still holds.
"""

from meta_harness.config.kinds import remedy_tries
from meta_harness.run_service import routing
from meta_harness.supervisor import ledger
from meta_harness.supervisor.remedies.drive import Drive


class Stronger(Drive):
    action = ""
    complexity = "high"

    def of(self, task: dict) -> int | None:
        return remedy_tries(routing.task_policy(), self.id)

    def tries(self, task: dict) -> int:
        return ledger.tries(task["id"], self.id)


class RetryStronger(Stronger):
    id = "retry_stronger"
    action = "retry"
    did = "ran it again on the complex tier, with a stronger model"
    next = "if it fails again, the Task Manager takes the next step its goal allows"


class FixAgain(Stronger):
    id = "fix_again"
    action = "review"
    did = "sent it back for another review, with its fix runs routed to the complex tier"
    # Checks that still fail after a fix round that changed nothing, on a pull request whose last review passed there.
    did_kept = (
        "sent it back to run its checks again, keeping the review that passed, with its fix runs on the complex tier"
    )
    # Said of a review that left findings and of checks that still fail after a fix round that changed nothing alike.
    next = "if it does not pass after these fix rounds, the Task Manager takes the next step its goal allows"
    next_kept = next
