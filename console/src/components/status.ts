// The words for where a task or a goal stands: one label, one meaning and one color for each, used wherever a
// status shows. The service's own names (review_unresolved, budget_exhausted) never reach a page.

export interface StatusWords {
  label: string;
  // What it means, as a sentence: the badge's hover text.
  meaning: string;
  color: string;
}

export const STATUSES: Record<string, StatusWords> = {
  // A task.
  queued: { label: "Queued", color: "gray", meaning: "It has not started. It starts when there is room to run it." },
  blocked: { label: "Blocked", color: "yellow", meaning: "It has not started. Another issue must be done first." },
  running: { label: "Working", color: "blue", meaning: "It is running now." },
  in_review: { label: "In review", color: "violet", meaning: "Its pull request is open, and its checks, review and fixes are under way." },
  taken_over: { label: "Taken over", color: "grape", meaning: "A person took over the work from the agent." },
  paused_with_goal: { label: "Paused", color: "yellow", meaning: "Its goal is paused. It keeps its work, and goes on from where it stopped when the goal resumes." },
  not_built: { label: "Not built yet", color: "cyan", meaning: "Its goal stopped after planning. Press Build this plan, at the top of the goal's page, to start its task." },
  pausing: { label: "Pausing", color: "yellow", meaning: "Its goal is paused. Its run stops after its current step and keeps its work." },
  // A running task that holds (src/meta_harness/shown.py): what it waits for, and who acts.
  raising_budget: { label: "Muxxy is raising its budget", color: "yellow", meaning: "It needs more money for its next run. Muxxy is raising its spend limit, and it goes on by itself." },
  needs_budget: { label: "Waits for more budget", color: "orange", meaning: "It stopped until a person raises its spend limit or its goal's budget. Needs you lists it when that person is you." },
  review_window: { label: "You can dismiss findings", color: "yellow", meaning: "A review asked for changes. You can dismiss a wrong finding on its page. Then Muxxy fixes the rest by itself." },
  person_reviewing: { label: "A person is reviewing", color: "yellow", meaning: "A person took over its review. It goes on when they give their verdict on its page." },
  needs_approval: { label: "Waits for a person's approval", color: "orange", meaning: "It changed a protected file. Muxxy pushes the change once a person approves it. Needs you lists it when that person is you." },
  merged: { label: "Merged", color: "teal", meaning: "Its pull request merged. Muxxy waits for the checks on the merge before the task ends." },
  // A system outside Muxxy is down and the task or goal waits for it (components/Outside.tsx).
  waits_outside: { label: "Waiting on a service", color: "gray", meaning: "A service outside Muxxy is down, and this waits for it. It goes on when the service is back." },
  needs_you: { label: "Needs you", color: "orange", meaning: "It waits for a decision. Its page says what to do." },
  ready: { label: "Ready to merge", color: "teal", meaning: "Its review found nothing to fix, and its pull request is ready to merge." },
  review_unresolved: { label: "Review unresolved", color: "orange", meaning: "Its review loop stopped before the pull request merged. Its page says why and what to do next." },
  closed: { label: "Done", color: "green", meaning: "Its work is finished: its pull request merged, or it was marked done." },
  failed: { label: "Failed", color: "red", meaning: "Its runs ended without finishing the work. Its page says why and what to do." },
  canceled: { label: "Canceled", color: "dark", meaning: "It was stopped, or its goal or issue ended." },
  refused: { label: "Not started", color: "orange", meaning: "The planner made no task for the issue. Its row says what the issue is missing." },
  // A goal.
  planning: { label: "Planning", color: "indigo", meaning: "A planning task is drafting its issues, for you to review and approve." },
  active: { label: "Active", color: "teal", meaning: "It is running: it picks up its issues and runs a task for each." },
  paused: { label: "Paused", color: "yellow", meaning: "It picks up no issues and starts no tasks until someone resumes it." },
  not_started: { label: "Not started", color: "cyan", meaning: "It was saved and never started. Press Start to begin it." },
  planned: { label: "Planned", color: "cyan", meaning: "Its plan is approved and its issues are created. Muxxy starts building when someone presses Build this plan." },
  stalled: { label: "Stalled", color: "orange", meaning: "It has tasks left and none of them is making progress." },
  budget_exhausted: { label: "Out of budget", color: "orange", meaning: "It spent its budget and its overage, and starts no task until someone raises the budget." },
  met: { label: "Met", color: "green", meaning: "All of its issues are done." },
};

// The words for a status. One the table does not hold reads as its own name, spaced, with no meaning to give.
export function statusWords(status: string): StatusWords {
  const spaced = status.replace(/_/g, " ");
  return STATUSES[status] ?? { label: spaced.charAt(0).toUpperCase() + spaced.slice(1), meaning: "", color: "gray" };
}

export const statusLabel = (status: string): string => statusWords(status).label;
