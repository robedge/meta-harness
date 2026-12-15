import type { Need } from "./needActions";
import { SAVES_NOTHING, listed, query, read, type Kind, type Read, send, shows } from "../../client";
import { rowsAre } from "../../data";
import { pageWith } from "../tasks/api";
import { OPEN_STATUSES, PAGE } from "./goalsToWaitFor";
import { sourceQuery, type IssueSource } from "../trackers/api";
import { refInPath } from "../trackers/refs";
import { WRITING } from "../narratives/api";
import type { Diagnosis, Goal, IssueLink, MhEvent, Page } from "../../api";
import type { Served } from "../../said";
import type { PlannerUpdate, PlannerUpdatesRead } from "./PlannerUpdates";
import type { DescriptionsFound, FoundKey, IssueList } from "./issueFinder";
import type { SimilarAnswer, SimilarGoal } from "./SimilarGoals";

// An issue an ended goal created and left open: why the goal did not finish it, served for Said, and the choice
// that fits it, where one does (planner/cancel_issues.py left_why).
export interface LeftOpen {
  ref: string;
  title: string;
  why?: Served | null;
  suggested?: "close" | null;
}

export interface LabelCount {
  label: string;
  total: number;
  repos: Record<string, number>;
  // The label is its tracker project's, not a repo's (Jira): it is suggested whichever repos are picked.
  everywhere?: boolean;
  // How many of the label's open issues an open goal holds, and those goals.
  held: number;
  held_by: string[];
}

export interface LabelIssue {
  ref: string;
  number: number;
  title: string;
  labels: string[];
  updated_at: string;
  held_by: string | null;
}

export interface GoalDraft {
  title: string;
  statement: string;
  theme: string;
  modality: string;
  model: string;
  usd_cost: string;
  // The label drafted from, when it was one: the goal can take it. Null for a draft from several (labels):
  // a goal takes one label, so it holds the issues read (refs) as picked issues.
  label: string | null;
  labels?: string[];
  repos: string[];
  refs: string[];
}

// An issue of a goal with its task's progress, from GET /v1/goals/{id}/issues.
export interface GoalSpend {
  goal_id: string;
  max_usd: string | null;
  usd: string;
  by_kind: Record<string, string>;
  tasks: { task_id: string; title: string | null; status: string; shown?: string; usd: string; by_kind: Record<string, string>; runs: number; turns: number }[];
}

// One issue a planning task proposed. depends_on names other drafts by draft_id, or issues as owner/repo#12.
export interface PlanDraft {
  draft_id: string;
  repo: string;
  title: string;
  body: string;
  labels: string[];
  depends_on: string[];
}

// A plan's decision on an issue the goal already had: run it as it is, replace it with new tasks, or leave it
// out, with the planner's reason. depends_on names what a kept issue waits on: other issues' refs, or new
// tasks' draft_id. replaced_by names the new tasks a split issue is replaced by. kind: what Muxxy does with an
// issue left out, apart from the reason's words: a step only a person can take, work already done, the same
// work as another issue, or work whose code is in a repo the goal lacks; empty for none (planner/plans.py
// OPENINGS). The planner serves it on every plan.
export type PlanDecision = "keep" | "split" | "leave_out";
export type PlanReasonKind = "person" | "already_done" | "same_work" | "other_repo" | "";
export interface PlanItem {
  ref: string;
  decision: PlanDecision;
  kind?: PlanReasonKind;
  reason: string;
  depends_on: string[];
  replaced_by: string[];
}

// What a plan asks of the operator now: its state, a sentence or two, and its buttons. waiting: the planner task
// has not started, and Muxxy is at work on it. stopped: YOLO stopped on the plan, which waits for its owner.
export interface PlanAsk {
  state: "none" | "waiting" | "stopped" | "choosing" | "drafting" | "improving" | "fix_waiting" | "incomplete" | "cannot_approve" | "asks" | "ready" | "approved" | "not_approved";
  says: string;
  buttons: { action: "approve_plan" | "replan" | "accept_fix" | "dismiss_fix" | "raise_budget" | "fix_findings" | "review_plan"; label: string }[];
  // A second way to act beside a running review: approve the plan as it is now.
  link?: { action: "approve_plan"; label: string };
  // The step Muxxy is taking itself, in place of the buttons; says what it is doing.
  acts?: string;
  // What the page draws around the decision, decided with it (planner/actions.py plan_decision). Optional only
  // for a planner older than them.
  // Whether the plan is still being decided: the goal is planning.
  planning?: boolean;
  // The review's finding ids as the page groups them.
  findings?: { blocking: string[]; advice: string[]; fixed: string[] };
  // Whether the review still asks something, so it is shown before the tasks.
  review_first?: boolean;
  // The review section's own button, or null when no review is offered.
  review_button?: { action: "review_plan"; label: string } | null;
  // A review of this version that did not finish: said in the decision's box with the button that runs it again.
  review_again?: { says: string; action: "review_plan"; label: string } | null;
  // While the planner drafts: what happens next at the goal's autonomy.
  note?: string;
  // A yolo goal's plan that holds nothing for its owner: Muxxy takes each step itself, so no decision is drawn.
  quiet?: boolean;
  // When the plan's first stage starts, for the line beside it.
  starts?: string;
}

export interface PlanGlance {
  tasks: number;
  repos: string[];
  // The most the plan's tasks may spend, each at its size's limit: an upper bound. Null until every task is sized.
  may_spend_usd: string | null;
  budget_usd: string | null;
  // Null once the goal is past planning.
  can_start: number | null;
  open_questions: number;
  unsized: number;
}

// One thing a plan's adversarial review found: what is wrong, the change that would settle it, and its status.
export interface PlanFinding {
  id: string;
  kind: string;
  severity: "blocking" | "advice";
  says: string;
  change: string;
  tasks: string[];
  status: "open" | "fixed" | "revised" | "dismissed";
}

// A plan's adversarial review: who reviewed, how many rounds, whether one is running, and its findings.
export interface PlanReviewShown {
  model: string;
  rounds: number;
  state: "running" | "done" | "partial" | "failed" | "canceled";
  version: number;
  task_id: string | null;
  // False for a review that could not start: its summary says why, and what to do.
  started?: boolean;
  summary: string;
  findings: PlanFinding[];
  counts: { found: number; fixed: number; open: number; advice: number; dismissed: number };
}

export interface PlanVersion { version: number; source: string; created_by: string; created_at: string; note: string | null; stopped_at: string | null; tasks: number; problems: number }

// A goal's plan as the planner shows it: its newest version, or none while the first is drafted.
export interface GoalPlan {
  goal_id: string;
  status: string;
  // The planning task still drafting, if one is.
  planning_task_id: string | null;
  // When planning was last asked for; absent from a planner older than this field.
  planning_asked_at?: string | null;
  // What a plan review may cost, as the planner words it, such as "4.00"; absent from a planner older than this field.
  review_usd?: string | null;
  // One planning run's limit, such as "4.00"; null when none is set.
  planning_usd?: string | null;
  approved_at: string | null;
  // An approval is creating the plan's tasks now (plan.created grows as each exists), and why the last one
  // stopped when it did not finish.
  approving?: boolean;
  approve_error?: string | null;
  // The label the plan's issues carry.
  label: string;
  // The plan's state and the one thing it asks now, with its buttons, the recommended one first. The service
  // decides it (planner/actions.py): a page draws it and decides nothing.
  decision?: PlanAsk;
  // The plan's adversarial review; null when it has had none.
  review?: PlanReviewShown | null;
  // A fix the planner drafted that waits to be accepted; null when none does.
  suggestion?: { for_version: number; fixes: { gap: string; change: string }[]; changes: string[]; diff?: Record<string, { id: string; title: string }[]> } | null;
  // The plan's figures for a glance; null with no plan.
  glance?: PlanGlance | null;
  // What the plan changes about the version it is compared with: a count for each kind, and each kind's tasks.
  changes?: { from_version: number; lines: string[]; diff: Record<string, { id: string; title: string }[]> } | null;
  // A fix the planner applied itself to make this version: why (each gap with what settles it), its changes
  // as a count for each kind, and the version undo puts back. Absent or null when this version is not one.
  applied_fix?: { from_version: number; fixes: { gap: string; change: string }[]; changes: string[] } | null;
  plan: {
    version: number;
    // The new tasks the planner wrote: they exist only in the plan until it is approved.
    drafts: PlanDraft[];
    // The decision on each issue the goal already had, and those issues as they were when it was planned.
    items?: PlanItem[];
    issues?: { ref: string; repo: string; title: string }[];
    // How the plan reaches the goal, and what it does not cover.
    summary?: string;
    gaps?: string[];
    // The work the plan leaves for later, one line each: Muxxy plans it when this plan's tasks have ended.
    later?: string[];
    // The answers the planner offers for a gap that is a choice, by the gap's text: the first is what the plan does now.
    gap_choices?: Record<string, string[]>;
    // Where an approval put the new tasks: the goal's tracker (true) or the meta-harness alone.
    tracked?: boolean | null;
    // Why the plan cannot be approved, as the planning model is told it; empty when it can.
    invalid: string[];
    // The same reasons in plain words for a person (planner/plans.py said): what every page shows.
    invalid_said?: string[];
    source: "planned" | "edited" | "suggested";
    task_id: string | null;
    note: string | null;
    created: Record<string, string>;
    created_by: string;
    created_at: string;
  } | null;
}

// The answer to a budget resume: the goal as it now is, the old and new budgets, and how the new one was worked out.
export interface BudgetResume {
  goal: Goal;
  from: string;
  to: string;
  spent_usd: string;
  how: string;
  tasks_told: string[];
}

export interface IssueProgress {
  ref: string;
  // The issue's title, once a sweep has read it: what a card with no task yet shows.
  title?: string | null;
  repo: string;
  state: string;
  depends_on: string[];
  refused_reason: string | null;
  task_id: string | null;
  task_status: string | null;
  // The one status its card, node and row show (planner/board.py shown_of); null when its card says a hold in words.
  shown?: string | null;
  task_status_reason: string | null;
  // The kind of the task's last status change: paused_with_goal while it holds for its goal's pause.
  task_reason_kind?: string | null;
  task_waiting_on?: string | null;
  // What went wrong with it, as the server says it (supervisor/explain.py): its refusal, or its task's failure.
  diagnosis?: Diagnosis | null;
  pr_url: string | null;
  pr_state: "open" | "merged" | "closed" | null;
  // inherited: the failed checks that fail on the default branch too, which are not the change's to fix.
  // stopped: the checks that stopped before they finished, which are no failure of the change. replaced: a newer
  // commit holds the checks (head), whose own record comes once they end (planner/progress.py pull_request_view).
  checks: {
    head_sha: string | null;
    state: "passed" | "failed" | "pending" | "none" | "stopped" | "replaced";
    failed: string[];
    inherited?: string[];
    stopped?: string[];
    head?: string | null;
  } | null;
  // Whose words the pull request description's opening summary is: the run's own, or a fallback the
  // meta-harness wrote from its record of the run or from the branch's files. Null when none was recorded.
  summary_source?: "run" | "recorded" | "files" | null;
  // How many fix rounds' summaries the meta-harness wrote because their runs left none usable.
  fix_summaries_written?: number;
  // What the planner's sizing found before the issue became a task; null and empty for an issue not sized.
  size?: IssueSize | null;
  size_reasons?: string[];
  // What the issue lacks: shown on its card, and what holds it if the goal is strict.
  missing?: IssueGap[];
  // The model's doubts about checks or paths the issue has: shown on its card, and they hold nothing.
  doubts?: IssueDoubt[];
  // For a large issue, the smaller issues it splits into, and its own paths and checks, for the split drafts.
  split?: string[];
  paths?: string[];
  checks_named?: string[];
  // Why the issue waits for an operator instead of becoming a task, as recorded for the log: drawn only under
  // Details, through held_said.
  held_reason?: string | null;
  // Decided by the planner (actions.held_view): what holds it, what lifts that, the buttons that does (split,
  // run_anyway, open_issue, remove_issue, replan, goal_repos; none for a hold no person's answer lifts), and the
  // hold in one served sentence with the recorded reason as its raw.
  held_kind?: string | null;
  lifted_by?: string | null;
  held_buttons?: HeldButton[];
  held_said?: Served | null;
  // Where a step only a person can take is done, as System health's setup card draws it: a console path or a page.
  held_fix?: { label: string; to?: string; href?: string } | null;
  // What its run_anyway button says, named by the planner from its hold (planner/actions.py, RUN_LABELS).
  run_label?: string | null;
  // The status it is in, the one its project needs, what the goal's owner chose for it, and whether it stays
  // where it is for that.
  tracker_status?: string | null;
  awaits_status?: string | null;
  status_choice?: "include" | "leave_out" | null;
  waits_for_status?: boolean;
  // Why the goal goes on without it, or ended without it (planner/aside.py).
  set_aside?: string | null;
  // The issues an operator split it into: a split issue is not split again.
  split_into?: string[];
  // Decided by the planner (splits.view): whether it was split, whether its parts run in its place so nothing
  // about it needs anyone, whether its size was why, and the reason recorded.
  was_split?: boolean;
  replaced?: boolean;
  split_for_size?: boolean;
  split_why?: string | null;
  // Decided by the planner (auto_split.promises): while Muxxy splits this held issue itself, splitting is true and
  // the card shows says in place of Split and Run anyway. If the split is late, splitting is false and says why
  // the buttons are back. Null when Muxxy is not splitting it.
  muxxy_split?: { splitting: boolean; says: string } | null;
  // Decided by the planner (planner/board.py) and drawn as served: the Board's column and the card's line, whether
  // its task is at work, the outside system holding it, whether Fix with AI is offered and what it says first,
  // what removing it does, whether a set-aside issue offers its button and what it says, and where work found already done is.
  column?: BoardColumn;
  says?: string;
  // Whether its card shows says under its status, decided by the planner: only a line that adds to the status does.
  says_shown?: boolean;
  // A model works on its task now (shown.working): its run, a review or a fix round, in Running or In review.
  at_work?: boolean;
  split_in_place?: boolean;
  // For a split issue whose part needs a person: that part's ref, whose need its card offers.
  need_ref?: string | null;
  // The key of the need its card offers, as GET /v1/needs serves it (planner/board.py): a page finds the need by
  // it and keeps no rule of its own for which need asks about which issue. Null when no need asks about it.
  need_key?: string | null;
  held_by_system?: string | null;
  fixable?: boolean;
  fix_note?: string | null;
  remove_effect?: { text: string; leaves_pull_request: boolean };
  set_aside_retry?: boolean;
  // What its button says: Add to plan, Run again or Run as written (planner/actions.py).
  set_aside_button?: string | null;
  already_done?: string | null;
  // Decided by the planner (splits.undo_offer): whether an open split issue offers Undo split, with the confirm's
  // sentence, or why not yet (a part at work). Null when there is nothing to undo.
  undo_split?: { offered: boolean; says: string } | null;
}

// A button a held issue's card may draw: the planner lists the ones its hold allows (actions.LIFT_BUTTONS).
// open_fix: the place a step only a person can take is done in (held_fix). step_done: closes that issue as done.
// goal_repos: the goal's Repos field, for an issue held for its repo: a change there places the issue.
export type HeldButton = "split" | "run_anyway" | "open_issue" | "remove_issue" | "replan" | "open_fix" | "step_done" | "goal_repos";

export type BoardColumn = "queued" | "running" | "review" | "done" | "attention" | "stopped";

// What canceling a goal does to its tasks (GET /v1/goals/{id}/cancel-effects): task ids by what happens to them.
export interface CancelEffects {
  canceled: string[];
  stopped: string[];
  left: string[];
}

export interface LeftOut {
  plan: { name: string; title: string; why: string }[];
  bases: Need[];
}

export type IssueSize = "small" | "medium" | "large";
export type IssueGap = "acceptance_checks" | "paths" | "testable_outcome";
export interface IssueDoubt {
  part: "acceptance_checks" | "paths";
  reason: string;
}

// One part of an issue that Fix with AI drafted: the heading it goes under, whether the sizing doubted it (and
// why) or found it missing, and the text the model proposes.
export interface FixDraft {
  part: IssueGap;
  heading: string;
  doubted: boolean;
  reason: string;
  text: string;
}

// An issue's sizing as the planner records it after a fix: what its card shows.
export interface SizingRecord {
  size: IssueSize;
  reasons?: string[];
  missing?: IssueGap[];
  doubts?: IssueDoubt[];
  split?: string[];
  paths?: string[];
  checks?: string[];
}

// What fix-accept wrote: the headings added, and the issue's new sizing, or why it could not be sized again.
export interface FixAccepted {
  goal_id: string;
  ref: string;
  added: string[];
  sizing: SizingRecord | null;
  sizing_error: string | null;
}

// One issue a held issue splits into, as the operator edited it before it is created.
export interface SplitDraft {
  title: string;
  body: string;
}

// A goal's issues with what the planner knows of their states. A goal no sweep covers (met, canceled, paused,
// stalled) has its issues' states read from GitHub when this is asked for: states_checked_at says when, and
// states_complete is false when one could not be read and kept the state it had.
export interface GoalIssues {
  goal_id: string;
  goal_status?: string;
  states_checked_at?: string | null;
  states_complete?: boolean;
  issues: IssueProgress[];
}

// What a goal proposal is made from: the statement, and what is known about the goal. With goal_id, what is
// left out is read from that goal.
export interface EnrichRequest {
  statement: string;
  goal_id?: string;
  title?: string;
  repos?: string[];
  tracker?: string;
  project?: string;
  label?: string;
  issues?: { ref: string; title?: string; body?: string }[];
}

// A more detailed statement a model proposes, what it added and why, and questions only the operator can answer.
export interface GoalProposal {
  goal_id: string | null;
  statement: string;
  added: { what: string; why: string }[];
  questions: string[];
  model: string;
  usd_cost: string;
}

// The goals feature's calls; src/api.ts spreads them into `api`.
// One of a goal's stuck tasks, and the step the Task Manager recommends for it (planner/unstick_api.py).
export interface UnstickMove { task_id: string; name: string; step: string; does: string }
// A stuck task the action leaves for a person, or could not move, with why.
export interface UnstickLeft { task_id: string; name: string; why: string }
export interface UnstickPlan { moves: UnstickMove[]; left: UnstickLeft[] }
export interface UnstickResult { done: UnstickMove[]; failed: (UnstickMove & { why: string })[]; left: UnstickLeft[] }

// What changes a goal's row: its own record, where its tasks, issues and plan stand, and what it has spent. Its
// standing counts the issues the planner refused.
const GOAL_ROW: Kind[] = ["goal", "task", "issue", "plan", "spend"];

// A plan send answers the plan as it stands once the send is done, as its read would (planner/plan_api.py
// `shown_now`). The page shows that answer at once and does not read the plan again for it. `said` belongs to
// the send, not the plan.
const planShown = (id: string) =>
  shows(goalsApi.goalPlan(id), (answer: GoalPlan & { said?: string[] }) => {
    const plan = { ...answer };
    delete plan.said;
    return plan;
  });

// The repos and tracker an issue-picker read asks of (planner/issue_finder.py).
const pickFrom = (repos: string[], source?: IssueSource) => ({ repos: repos.join(","), ...sourceQuery(source) });

// A goal's next steps as the planner serves them (planner/next_steps.py): what it would do next if it carried
// the work on, each with the statement of a new goal, and the goal started from it when one was.
export interface NextStep {
  id: string;
  title: string;
  why: string;
  statement: string;
  goal: { id: string; title: string; status: string } | null;
}

export interface NextStepsRead {
  steps: NextStep[];
  written_at: string | null;
  started: { id: string; title: string; status: string }[];
  // The goal this one was started from, when it came from a next step.
  continues: { id: string; title: string } | null;
  // The budget a goal started here is given.
  budget_usd: string;
  enabled: boolean;
  stale: boolean;
  why: string;
  writing: boolean;
}

export const goalsApi = {
  // A goal's row changes with its own record, where its tasks and its plan stand, and what it has spent.
  goals: (statuses: string[], offset: number, limit: number): Read<Page<Goal>> =>
    read<Page<Goal>>(
      "/v1/goals" + query({ status: statuses.join(","), offset, limit }),
      {
        on: GOAL_ROW,
        rows: { kind: "goal", holds: (goal: Goal) => !statuses.length || statuses.includes(goal.status), of: (page) => page.items, put: pageWith },
      },
      (r: { goals: Goal[]; total: number }) => ({ items: listed<Goal>(r, "goals"), total: r.total }),
    ),
  // The goals that have not ended: one read for every part that shows them, each picking its own. page: which
  // page of the most one read serves. A part that must see every open goal reads them all (openGoals.ts).
  openGoals: (page = 0): Read<Page<Goal>> => goalsApi.goals(OPEN_STATUSES, page * PAGE, PAGE),
  goal: (id: string) => read<Goal & { issues: IssueLink[] }>(`/v1/goals/${id}`, { on: GOAL_ROW, goal: id, row: "goal" }),
  // The newest goals met, as their events, oldest first: the Inbox tells the person of each new one, so it is
  // read in view or not.
  goalsMet: () =>
    read<MhEvent[]>(
      "/v1/events" + query({ event_type: "goal_met", limit: 100, before_position: Number.MAX_SAFE_INTEGER }),
      { on: ["goal"], always: true },
      (r: unknown) => listed<MhEvent>(r, "events"),
    ),
  // The system's parallel limit, which a goal inherits and may lower.
  limits: () => read<{ max_parallel: number | null; max_sandboxes: number | null; track_new_tasks?: boolean }>("/v1/limits", { on: ["config"] }),
  createGoal: (body: Record<string, unknown>) => send<Goal>("/v1/goals", { method: "POST", body: JSON.stringify(body) }, { changes: [{ kinds: ["goal", "needs"] }] }),
  // Goals from labels: every label on the registered repos' open issues, a label's issues, and a drafted goal.
  // source, here and below: which tracker's issues, and what it asks of a goal; the default tracker's when left out.
  labels: (repo?: string, source?: IssueSource) =>
    read<{ repos: string[]; labels: LabelCount[] }>("/v1/labels" + query({ repo, ...sourceQuery(source) }), { on: ["issue", "repo"] }),
  // Remove an issue from its goal. force: also when its task has a pull request open, which is left open.
  removeIssue: (goalId: string, ref: string, force = false) =>
    send<{ dropped: string; task_canceled: string | null }>(`/v1/goals/${goalId}/issues/${refInPath(ref)}${force ? "?force=true" : ""}`, { method: "DELETE" }, { changes: [{ kinds: ["issue", "task", "goal", "plan", "needs"], goal: goalId }] }),
  // Close an issue the goal removed, as won't do, the way its tracker closes one (planner/close_removed.py).
  closeRemovedIssue: (goalId: string, ref: string) =>
    send<{ ref: string; closed: boolean }>(`/v1/goals/${goalId}/issues/${refInPath(ref)}/close`, { method: "POST" }, { changes: [{ kinds: ["issue"], goal: goalId }] }),
  // Deletes the canceled goals picked, and brings them back for Undo (planner/goal_cleanup.py). left: the reason for each id kept.
  deleteCanceledGoals: (goalIds: string[]) =>
    send<{ deleted: string[]; left: Record<string, string> }>("/v1/goals", { method: "DELETE", body: JSON.stringify({ goal_ids: goalIds }) }, { changes: [{ kinds: ["goal"] }] }),
  restoreGoals: (goalIds: string[]) =>
    send<{ restored: string[] }>("/v1/goals/restore", { method: "POST", body: JSON.stringify({ goal_ids: goalIds }) }, { changes: [{ kinds: ["goal"] }] }),
  addIssues: (goalId: string, refs: string[]) =>
    // said: what happened to each issue another goal had (moved here, or left out).
    send<{ added: string[]; said?: string[] }>(`/v1/goals/${goalId}/issues`, { method: "POST", body: JSON.stringify({ refs }) }, { changes: [{ kinds: ["issue", "plan", "goal", "needs"], goal: goalId }] }),
  // Save a described change on the goal; the answer is the goal's row, as its own read serves it. said: why no
  // planning run started, when its start was refused: the change stays saved.
  changeGoal: (goalId: string, text: string) =>
    send<Goal & { issues: IssueLink[]; said?: string[] }>(`/v1/goals/${goalId}/changes`, { method: "POST", body: JSON.stringify({ text }) }, { row: { kind: "goal", id: goalId }, changes: [{ kinds: ["goal", "issue", "plan", "needs"], goal: goalId }] }),
  // The repos Muxxy would pick for a description, each with its reason. Saves nothing on the goal, so it names no
  // goal row; the pick is a paid model call, so it changes the goal's spend.
  pickRepos: (goalId: string, statement: string) =>
    send<{ repos: Record<string, string>; said?: string }>(`/v1/goals/${goalId}/repos/pick`, { method: "POST", body: JSON.stringify({ statement }), headers: SAVES_NOTHING }, { changes: [{ kinds: ["spend"], goal: goalId }] }),
  labelIssues: (repo: string, label: string, source?: IssueSource) =>
    read<LabelIssue[]>(`/v1/repos/${repo}/issues` + query({ label, ...sourceQuery(source) }), { on: ["issue"] }, (r: unknown) => listed(r, "issues")),
  // The issue picker's reads: a tracker's open issues to pick from, the ones whose description has the typed words,
  // and issues by key, each with why it cannot be picked. An issue that joins or leaves a goal changes which goal
  // holds it.
  openIssues: (repos: string[], source?: IssueSource) => read<IssueList>("/v1/trackers/issues/list" + query(pickFrom(repos, source)), { on: ["issue"] }),
  issueSearch: (text: string, repos: string[], source?: IssueSource) =>
    read<DescriptionsFound>("/v1/trackers/issues/search" + query({ q: text.slice(0, 200), ...pickFrom(repos, source) }), { on: ["issue"] }),
  issuesByKey: (keys: string[], repos: string[], source?: IssueSource) =>
    read<{ found: FoundKey[] }>("/v1/trackers/issues/find" + query({ keys: keys.join(","), ...pickFrom(repos, source) }), { on: ["issue"] }),
  // The open goals a new goal's description is close to, sent as the person types; and what they said of one shown.
  // Each records what was shown or said: the cut-off is set from those records.
  similarGoals: (description: string) =>
    send<{ goals: SimilarGoal[]; checked: boolean }>("/v1/goals/similar", { method: "POST", body: JSON.stringify({ description }) }, {}),
  answerSimilar: (goal: SimilarGoal, answer: SimilarAnswer, newGoalId = "") =>
    send<{ recorded: string }>("/v1/goals/similar/answer", { method: "POST", body: JSON.stringify({ goal_id: goal.goal_id, score: goal.score, answer, new_goal_id: newGoalId }) }, {}),
  // The title a goal with this description would get, saved nowhere: the New goal page shows it as its title.
  goalTitle: (statement: string) => send<{ title: string }>("/v1/goals/title", { method: "POST", body: JSON.stringify({ statement }), headers: SAVES_NOTHING }, {}),
  // The GitHub permission the goal's issues need before it starts, from their Paths: Need objects, none when it is there.
  newGoalNeeds: (body: { labels: string[]; repos: string[]; refs: string[]; tracker?: string; tracker_settings?: Record<string, string> }) =>
    send("/v1/goals/scope-need", { method: "POST", body: JSON.stringify(body), headers: SAVES_NOTHING }, {}, (r: { needs: Need[] }) => r.needs),
  draftGoal: (body: { labels: string[]; repos: string[]; refs: string[]; tracker?: string; tracker_settings?: Record<string, string> }) =>
    send<GoalDraft>("/v1/goals/draft", { method: "POST", body: JSON.stringify(body), headers: SAVES_NOTHING }, {}),
  // A title and description for the goal a specification asks for, saved nowhere: the form fills them in.
  draftFromSpec: (body: {
    spec: { name: string; text: string } | { ref: string };
    repos: string[];
    tracker?: string;
    tracker_settings?: Record<string, string>;
  }) => send<{ title: string; statement: string; spec: string }>("/v1/goals/draft-from-spec", {
    method: "POST",
    body: JSON.stringify(body),
    headers: SAVES_NOTHING,
  }, {}),
  // Cancel a goal. closeIssues: also close, as not planned, the open issues its plans created in its tracker.
  // `issues` comes back then: the refs closed, and each that could not be closed with why.
  cancelGoal: (id: string, closeIssues: boolean) =>
    send<{ issues?: { closed: string[]; errors: string[] } }>(`/v1/goals/${id}/cancel`, {
      method: "POST",
      body: JSON.stringify({ close_issues: closeIssues }),
    }, { changes: [{ kinds: ["goal", "task", "issue", "needs"], goal: id }] }),
  // What canceling the goal would do to its tasks, by the rule the cancel applies.
  cancelEffects: (id: string) => read<CancelEffects>(`/v1/goals/${id}/cancel-effects`, { on: ["task", "goal"], goal: id }),
  // What an ended goal left open: the open issues it created, and closing them as not planned.
  leftOpen: (id: string) => read<{ issues: LeftOpen[] }>(`/v1/goals/${id}/left-open`, { on: ["issue", "goal"], goal: id }),
  closeLeftOpen: (id: string) => send<{ closed: string[]; errors: string[] }>(`/v1/goals/${id}/close-left-open`, { method: "POST" }, { changes: [{ kinds: ["issue"], goal: id }] }),
  goalAction: (id: string, action: "pause" | "resume" | "cancel" | "complete" | "reopen" | "sweep") =>
    send<unknown>(`/v1/goals/${id}/${action}`, { method: "POST" }, { changes: [{ kinds: ["goal", "task", "plan", "needs"], goal: id }] }),
  // A proposed statement for a goal, saved nowhere; and saving the one the operator accepted on a goal.
  enrichGoal: (body: EnrichRequest) => send<GoalProposal>("/v1/goals/enrich", { method: "POST", body: JSON.stringify(body), headers: SAVES_NOTHING }, {}),
  // These answer the goal's row, as its own read serves it: every list that holds the goal shows it at once.
  acceptEnrichment: (id: string, statement: string) =>
    send<Goal>(`/v1/goals/${id}/enrich/accept`, { method: "POST", body: JSON.stringify({ statement }) }, { row: { kind: "goal", id }, changes: [{ kinds: ["goal", "plan", "needs"], goal: id }] }),
  // A change of its repos also places the issues held for their repo and plans the goal again (issue_repo.py).
  patchGoal: (id: string, fields: Record<string, unknown>) =>
    send<Goal>(`/v1/goals/${id}`, { method: "PATCH", body: JSON.stringify(fields) }, { row: { kind: "goal", id }, changes: [{ kinds: ["goal", "issue", "plan", "needs"], goal: id }] }),
  // Raise the budget of a goal over it or stopped by it: by addUsd, or by an amount the planner works out.
  resumeBudget: (id: string, toUsd?: number) =>
    send<BudgetResume>(`/v1/goals/${id}/resume-budget`, {
      method: "POST",
      body: JSON.stringify(toUsd === undefined ? {} : { to_usd: toUsd.toFixed(2) }),
    }, { changes: [{ kinds: ["goal", "task", "spend", "needs"], goal: id }] }),
  // Where the goal's money went: each task's spend, and the goal's by kind of run.
  goalSpend: (id: string) => read<GoalSpend>(`/v1/goals/${id}/spend`, { on: ["spend", "task", "goal"], goal: id }),
  // The planner's updates on the goal, newest first; and one written now.
  goalUpdates: (id: string) => read<PlannerUpdatesRead>(`/v1/goals/${id}/updates`, { on: ["goal"], goal: id }),
  askForGoalUpdate: (id: string) => send<{ update: PlannerUpdate | null }>(`/v1/goals/${id}/updates`, { method: "POST" }, { changes: [{ kinds: ["goal"], goal: id }] }),
  // A feature goal's plan: read it, save edited drafts as its next version, ask for a new one, approve it.
  // pace: how often a part reads it again while the planner drafts or an approval creates its tasks, which no
  // event follows step by step; always: also while the tab is out of view.
  goalPlan: (id: string, pace?: { ms: number; why: string; always?: boolean }) =>
    read<GoalPlan>(`/v1/goals/${id}/plan`, { on: ["plan", "goal", "issue"], goal: id, ...(pace ? { every: { ms: pace.ms, why: pace.why }, always: pace.always } : {}) }),
  // One saved version of the plan, each task with the words and size it was saved with.
  // A saved version of a plan never changes.
  goalPlanVersion: (id: string, version: number) =>
    read<{ goal_id: string; plan: { version: number; drafts: (PlanDraft & { size?: string })[] } }>(`/v1/goals/${id}/plan/versions/${version}`, { on: [] }),
  // The plan's adversarial review: ask for one, send the planner back for what is open, dismiss a finding, and
  // turn the goal's reviews on or off. Each answers the plan as it now is, but the setting, which answers the goal.
  reviewPlan: (id: string) => send<GoalPlan>(`/v1/goals/${id}/plan/review`, { method: "POST" }, { shows: planShown(id), changes: [{ kinds: ["plan", "goal", "needs"], goal: id }] }),
  fixFindings: (id: string) => send<GoalPlan>(`/v1/goals/${id}/plan/review/fix`, { method: "POST" }, { shows: planShown(id), changes: [{ kinds: ["plan", "goal", "needs"], goal: id }] }),
  // Say one of the newest version's open questions is not a problem.
  dismissPlanGap: (id: string, version: number, gap: string) =>
    send<GoalPlan>(`/v1/goals/${id}/plan/gaps/dismiss`, { method: "POST", body: JSON.stringify({ version, gap }) }, { shows: planShown(id), changes: [{ kinds: ["plan", "goal", "needs"], goal: id }] }),
  dismissPlanFinding: (id: string, finding: string) => send<GoalPlan>(`/v1/goals/${id}/plan/review/findings/${encodeURIComponent(finding)}/dismiss`, { method: "POST" }, { shows: planShown(id), changes: [{ kinds: ["plan", "goal", "needs"], goal: id }] }),
  setPlanReview: (id: string, on: boolean) => send<Goal>(`/v1/goals/${id}/plan/review-setting`, { method: "PUT", body: JSON.stringify({ on }) }, { row: { kind: "goal", id }, changes: [{ kinds: ["goal", "plan"], goal: id }] }),
  planVersions: (id: string) => read<{ versions: PlanVersion[] }>(`/v1/goals/${id}/plan/versions`, { on: ["plan"], goal: id }),
  // The specification a goal was planned from: its name and text.
  // A repo's Markdown and text files, the likeliest specifications first. complete: false when there are more.
  specFiles: (repo: string) => read<{ files: { path: string }[]; complete: boolean }>(`/v1/repos/${repo}/spec-files`, { on: [] }),
  // One of them, read as a specification's name and text.
  specFileText: (repo: string, path: string) =>
    read<{ path: string; name: string; text: string }>(`/v1/repos/${repo}/spec-files/text?path=${encodeURIComponent(path)}`, { on: [] }),
  goalSpec: (id: string) => read<{ name: string; text: string }>(`/v1/goals/${id}/spec`, { on: [] }),
  // What getting the goal's stuck tasks moving would do, and doing it: each takes its recommended step.
  unstickPlan: (id: string) => read<UnstickPlan>(`/v1/goals/${id}/unstick`, { on: ["task", "goal"], goal: id }),
  // Stops a watching goal's watch (on: false), or starts it again while the goal is open (on: true).
  setWatch: (id: string, on: boolean) =>
    send<Goal>(`/v1/goals/${id}/watch`, { method: "POST", body: JSON.stringify({ on }) }, { row: { kind: "goal", id }, changes: [{ kinds: ["goal", "needs"], goal: id }] }),
  unstick: (id: string) => send<UnstickResult>(`/v1/goals/${id}/unstick`, { method: "POST" }, { changes: [{ kinds: ["task", "goal", "plan", "needs"], goal: id }] }),
  // items: the decisions on the goal's issues; left out, those of the version before stay.
  savePlan: (id: string, drafts: PlanDraft[], items?: PlanItem[]) =>
    send<GoalPlan>(`/v1/goals/${id}/plan`, { method: "PUT", body: JSON.stringify(items ? { drafts, items } : { drafts }) }, { shows: planShown(id), changes: [{ kinds: ["plan", "goal", "needs"], goal: id }] }),
  // The planner's suggested fix for the plan: make it the plan's next version, or leave it behind.
  // Start the task that fixes a base branch this goal's tasks found failing its checks.
  fixBase: (id: string) => send<{ goal_id: string; started: string[] }>(`/v1/goals/${id}/base-fix`, { method: "POST" }, { changes: [{ kinds: ["task", "goal", "needs"], goal: id }] }),
  // Start the task that raises a check's time limit that is too low in one of this goal's repos.
  raiseCheckLimit: (id: string) => send<{ goal_id: string; started: string[] }>(`/v1/goals/${id}/check-limit`, { method: "POST" }, { changes: [{ kinds: ["task", "goal", "needs"], goal: id }] }),
  // Run the code host's failed checks on that base again.
  rerunBase: (id: string) => send<{ goal_id: string; rerun: Record<string, string[]> }>(`/v1/goals/${id}/base-rerun`, { method: "POST" }, { changes: [{ kinds: ["task", "goal", "needs"], goal: id }] }),
  acceptFix: (id: string) => send<GoalPlan>(`/v1/goals/${id}/suggestion/accept`, { method: "POST" }, { shows: planShown(id), changes: [{ kinds: ["plan", "goal", "needs"], goal: id }] }),
  dismissFix: (id: string) => send<GoalPlan>(`/v1/goals/${id}/suggestion/dismiss`, { method: "POST" }, { shows: planShown(id), changes: [{ kinds: ["plan", "goal", "needs"], goal: id }] }),
  // Put back the plan the planner's applied fix replaced.
  undoFix: (id: string) => send<GoalPlan>(`/v1/goals/${id}/plan/undo-fix`, { method: "POST" }, { shows: planShown(id), changes: [{ kinds: ["plan", "goal", "needs"], goal: id }] }),
  // said: why no planning run started, when its start was refused after the note was saved as a change.
  replan: (id: string, note: string) =>
    send<GoalPlan & { said?: string[] }>(`/v1/goals/${id}/replan`, { method: "POST", body: JSON.stringify({ note }) }, { shows: planShown(id), changes: [{ kinds: ["plan", "goal", "needs"], goal: id }] }),
  // track: whether the plan's new tasks become issues in the goal's tracker, or are kept in the meta-harness.
  approvePlan: (id: string, track = true) => send<GoalPlan>(`/v1/goals/${id}/approve`, { method: "POST", body: JSON.stringify({ track }) }, { shows: planShown(id), changes: [{ kinds: ["plan", "goal", "task", "issue", "needs"], goal: id }] }),
  // A held issue: make it a task whatever its size and gaps, or create the smaller issues it splits into.
  // planned: false when the goal has no issue left to plan over, so it went back to not started.
  chooseStatuses: (id: string, include: string[], leave_out: string[]) =>
    send<{ planned: boolean }>(`/v1/goals/${id}/issues/statuses`, { method: "POST", body: JSON.stringify({ include, leave_out }) }, { changes: [{ kinds: ["issue", "plan", "goal", "needs"], goal: id }] }),
  // What the goal goes on without beside its issues: parts of its plan, and default branches not repaired.
  leftOut: (id: string) => read<LeftOut>(`/v1/goals/${id}/left-out`, { on: ["issue", "plan", "goal"], goal: id }),
  // Work again on an issue the goal set aside. A met goal is reopened.
  retrySetAside: (id: string, ref: string) =>
    send<{ did: string; reopened: boolean }>(`/v1/goals/${id}/set-aside/retry`, { method: "POST", body: JSON.stringify({ ref }) }, { changes: [{ kinds: ["issue", "plan", "goal", "task", "needs"], goal: id }] }),
  // A split issue takes back its parts that are not done and runs as one (planner/undo_split.py). errors: the
  // parts the tracker would not close, each with what to do.
  undoSplit: (id: string, ref: string) =>
    send<{ ref: string; taken_back: string[]; done: string[]; errors: string[] }>(`/v1/goals/${id}/issues/undo-split`, {
      method: "POST",
      body: JSON.stringify({ ref }),
    }, { changes: [{ kinds: ["issue", "plan", "goal", "task", "needs"], goal: id }] }),
  runAnyway: (id: string, ref: string) =>
    send<{ goal_id: string; ref: string; run_anyway: boolean }>(`/v1/goals/${id}/issues/run-anyway`, {
      method: "POST",
      body: JSON.stringify({ ref }),
    }, { changes: [{ kinds: ["issue", "plan", "goal", "task", "needs"], goal: id }] }),
  // The parts of a held issue as the planner drafts them: each a complete issue, to edit before splitting.
  splitDrafts: (id: string, ref: string) =>
    send<{ ref: string; drafts: SplitDraft[] }>(`/v1/goals/${id}/issues/split-drafts`, { method: "POST", body: JSON.stringify({ ref }) }, {}),
  splitIssue: (id: string, ref: string, issues: SplitDraft[]) =>
    send<{ goal_id: string; ref: string; created: string[] }>(`/v1/goals/${id}/issues/split`, {
      method: "POST",
      body: JSON.stringify({ ref, issues }),
    }, { changes: [{ kinds: ["issue", "plan", "goal", "task", "needs"], goal: id }] }),
  // Fix with AI: a draft of each part an issue's sizing marks, written nowhere; and the operator's edited parts,
  // written to the issue, which is then sized again.
  // kept: the draft is one an accept kept while the issue's task ran; fresh asks the model past it.
  fixDraft: (id: string, ref: string, fresh = false) =>
    send<{ ref: string; kept?: boolean; drafts: FixDraft[] }>(`/v1/goals/${id}/issues/fix-draft`, {
      method: "POST",
      body: JSON.stringify(fresh ? { ref, fresh } : { ref }),
    }, {}),
  fixAccept: (id: string, ref: string, parts: { part: IssueGap; text: string }[]) =>
    send<FixAccepted>(`/v1/goals/${id}/issues/fix-accept`, { method: "POST", body: JSON.stringify({ ref, parts }) }, { changes: [{ kinds: ["issue", "plan", "goal", "task", "needs"], goal: id }] }),
  // Each of a goal's issues with its task's status and its pull request's state and checks, with the goal's
  // status and when its issues' states were read from GitHub.
  // A goal's next steps. write: the planner writes them now if it has not (an ended goal, or one the operator asked
  // for); a running goal's page shows what is stored. A writing ends with next_steps_written, a change of the goal.
  // One that fails sends no event. paced: they are being written (beingWritten, narratives/api.ts), so read on a pace.
  nextSteps: (id: string, write: boolean, paced = false) =>
    read<NextStepsRead>(`/v1/goals/${id}/next-steps${write ? "" : "?write=false"}`, { on: ["goal"], goal: id, every: paced ? WRITING : undefined }),
  // Starts a goal from one of a goal's next steps. Its plan then waits for the operator, or approves itself.
  startNextStep: (id: string, step: string) => send<{ goal_id: string }>(`/v1/goals/${id}/next-steps/${encodeURIComponent(step)}/goal`, { method: "POST" }, { changes: [{ kinds: ["goal", "needs"] }] }),
  goalIssuesChecked: (id: string) => read<GoalIssues>(`/v1/goals/${id}/issues`, { on: ["issue", "task", "goal"], goal: id }),
};

rowsAre("goal", goalsApi.goal);
