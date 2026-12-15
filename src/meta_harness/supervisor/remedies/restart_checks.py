"""Starting a pull request's checks again when GitHub never started them: the pull request is closed and
reopened, which is GitHub's way to run every workflow on it again from nothing.

A re-run needs a run to re-run. When GitHub Actions had an outage as a pull request was opened, its required
checks have no run at all, and GitHub refuses the merge while it expects them. Nothing in that is a person's
to give, so the Task Manager restarts them itself, once per head commit (rules._checks_missing). The head is
kept in the ledger row's finding, which is how the next pass knows it was done at this commit. A restart the run's
wait for its checks or a person made at that head counts too: one rule reads them all (checks_again.restarted_at).

Only the control plane writes to the code host: this goes through the code host's restart_checks, the step every
restart of a pull request's checks takes (run_service/checks_again.py restart). The registry records this one, as it
records every remedy.
"""

from meta_harness.config.kinds import remedy_tries
from meta_harness.run_service import routing
from meta_harness.supervisor.remedies import Context, Outcome, Remedy


class RestartChecks(Remedy):
    id = "restart_checks"

    def of(self, task: dict) -> int | None:
        """1 when the task policy leaves the remedy on, 0 when it turns it off: it runs once per head commit, so its
        ledger row never shows a try that will not come (kinds.ON_OR_OFF)."""
        return remedy_tries(routing.task_policy(), self.id)

    async def apply(self, ctx: Context) -> Outcome:
        pull = ctx.pull
        if pull is None:
            raise ValueError("the task has no pull request on a code host to restart the checks of")
        await ctx.supervisor.host.restart_checks(pull.repo, pull.number)
        ctx.supervisor.forget_reads(ctx.task["id"])
        return Outcome(
            "started",
            f"closed and reopened pull request #{pull.number}, so GitHub starts its checks again",
            "it merges once they pass; if they still do not start, you are asked",
            finding=pull.head_sha,
        )
