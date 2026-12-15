"""How a code host's check ended, and why a stopped one stopped: the one vocabulary for both.

The code host's adapters write these on each check run (code_hosts CheckRun.ended and .stop), and the rules that say
whose a check is read them (supervisor/failures.py of_check). It uses only the standard library, so the run
workflow, which imports failures.py inside the Temporal sandbox, can import it too.
"""

# How a check ended (CheckRun.ended): it finished and did not fail, one of its own steps failed, or it did not finish.
PASSED, FAILED, STOPPED = "passed", "failed", "stopped"
# Why a stopped check stopped (CheckRun.stop).
# The host stopped it at its time limit.
TIME_LIMIT = "time_limit"
# A newer run took its place.
REPLACED = "replaced"
# It was canceled, by a person or for a reason the host does not give.
CANCELED = "canceled"
# The machine that ran it stopped answering, or was shut down.
LOST_RUNNER = "lost_runner"
# The host gave up on it before it finished.
STALE = "stale"
# It never started.
NOT_STARTED = "not_started"
# It waits for a person to act on the code host.
NEEDS_ACTION = "needs_action"
# The system that runs it reported an error of its own, apart from the change failing it: a commit status of state
# error. The code host cannot start it again.
ERRORED = "errored"
