// The steps Muxxy takes by itself that the task policy sets under `remedies`, in the service's order and with its
// names (REMEDY_TRIES in config/kinds.py). The task policy page draws one row for each, so a remedy the service
// gains shows there once it is listed here: remedies.test.ts fails while one is missing.
//
// A remedy is a count of tries from 0 to MOST_TRIES, or a switch that is on (1) or off (0). Each in the service's
// ON_OR_OFF is a switch, since the rules run it once whatever the number. So is retry: the Task API counts its
// tries (rules.retries), and the policy only turns it on or off (supervisor/loop.py, _remedies_left).

// The most tries a remedy's setting may give it (MOST_TRIES in config/kinds.py).
export const MOST_TRIES = 3;
// A remedy's tries when the task policy names none (REMEDY_TRIES in config/kinds.py).
export const DEFAULT_TRIES = 1;

export interface Remedy {
  // Its key under the task policy's `remedies`.
  name: string;
  // The row's name, and its control's.
  label: string;
  // What the row's info tip says.
  tip: string;
  // On (1) or off (0), drawn as a switch. Otherwise a count of tries.
  onOrOff?: boolean;
  // What the row says when the remedy is off (0), and when it is on with `tries` tries.
  off: string;
  on: (tries: number) => string;
}

const times = (n: number) => `${n} time${n === 1 ? "" : "s"}`;

export const REMEDIES: Remedy[] = [
  {
    name: "retry",
    label: "Retry a failed task",
    tip: "Whether Muxxy runs a task again after a problem outside it stops the task.",
    onOrOff: true,
    off: "When a problem outside a task stops it, the task waits for you. Muxxy still reruns a task that stopped because Muxxy restarted, such as for a deploy.",
    on: () => "When a problem outside a task stops it, Muxxy runs the task again. Each retry waits longer than the last. When the retries run out, the task waits for you.",
  },
  // A stronger model runs only for a failure that is the work's own, by its cause (supervisor/failures.py): a failure
  // only a person can fix goes to the person.
  {
    name: "retry_stronger",
    label: "Retry on a stronger model",
    tip: "How many times a task runs again on a stronger model when its work could not finish or changed nothing.",
    off: "Off: a task whose work could not finish or changed nothing waits for you",
    on: (n) => `When a task's work could not finish or changed nothing, Muxxy runs the task again on the complex tier, up to ${times(n)}. Then the task waits for you. A failure only you can fix, such as a spend limit, comes to you at once. So does a full disk.`,
  },
  // Run for a review that still has findings after its fixes, and for checks that still fail after a fix round that
  // changed nothing (said.py review_unresolved_fix_again and checks_still_fail_fix_again). Its fix runs are on the
  // complex tier (supervisor/remedies/stronger.py).
  {
    name: "fix_again",
    label: "Another set of fix rounds",
    tip: "How many more sets of fix rounds a pull request gets on a stronger model when its fixes did not get it to pass.",
    off: "Off: a pull request waits for you when review findings remain after its fixes, or a fix round changed nothing and its checks still fail",
    on: (n) => `Muxxy runs another set of fix rounds on the complex tier, at most ${times(n)}. It does this when a review still has findings after the fixes, or the checks still fail after a fix round that changed nothing. Then the pull request waits for you.`,
  },
  {
    name: "raise_limit",
    label: "Raise a task's spend limit",
    tip: "How many times Muxxy raises the limit of a task that reaches it.",
    off: "Off: a task at its spend limit waits for you",
    on: (n) => `When a task reaches its spend limit, Muxxy raises the limit to what the task's next run needs, ${times(n)}. Then the task waits for you. A raise is at most twice the limit and stays within the goal's budget. Muxxy never raises a goal's budget.`,
  },
  {
    name: "auto_split",
    label: "Split large issues",
    tip: "How many times the planner splits an issue too large for one pull request.",
    off: "Off: an issue too large for one pull request waits for you to split it or run it as one",
    on: (n) => `The planner splits an issue too large for one pull request into smaller issues, up to ${n} tr${n === 1 ? "y" : "ies"}. Then the issue waits for you.`,
  },
  // One setting for a failed check's run again and a stopped check's start (run_service/checks_again.py): a pull
  // request's failed check runs again once for the task, the default branch's up to the number.
  {
    name: "rerun_checks",
    label: "Run checks again",
    tip: "How many times Muxxy runs a failed check again before a fix run. A check that stopped before it finished starts again once at each commit. 0 turns both off.",
    off: "Off: a failed check goes straight to a fix run, and a check that stopped does not start again",
    on: (n) => `Muxxy runs a failed GitHub Actions check again before it starts a fix run, since a check can fail by chance. A pull request's check runs again once, and again after you retry the task. A check on the default branch runs again up to ${times(n)}. A check that stopped before it finished starts again once at each commit.`,
  },
  {
    name: "start_over",
    label: "Start over",
    tip: "How many times Muxxy closes a stuck pull request and starts its task over from the default branch.",
    off: "Off: when fix runs leave a conflict or review findings, the task waits for you",
    on: (n) => `When fix runs leave a conflict or review findings, Muxxy closes the pull request and starts the task over, up to ${times(n)}. Then the task waits for you. What it spent so far still counts toward its spend limit.`,
  },
  {
    name: "restart_checks",
    label: "Restart a pull request's checks",
    tip: "Whether Muxxy closes and reopens a pull request to start its checks again.",
    onOrOff: true,
    off: "When a pull request's required checks never start, the task waits for you. A check that runs again uses the workflow files it started with.",
    on: () => "When a pull request's required checks never start, Muxxy closes and reopens it to start them. It does the same when a check must run again and the base branch has a workflow change the pull request lacks. The check then runs with the base branch's workflow files. It does this once for each commit, and again only after the base branch's workflow files change.",
  },
];

// The tries a task policy gives a remedy: its own whole number, else the default, as the service reads it
// (remedy_tries in config/kinds.py).
export function remedyTries(policy: Record<string, any>, name: string): number {
  const found = policy.remedies?.[name];
  return Number.isInteger(found) ? found : DEFAULT_TRIES;
}

// What a remedy's row says at these tries.
export function remedySays(remedy: Remedy, tries: number): string {
  return tries > 0 ? remedy.on(tries) : remedy.off;
}
