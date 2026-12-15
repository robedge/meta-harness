import type { MhEvent } from "../../api";
import { moneyText, usd } from "../../money";
import { say, sayInline, sayServed, type Served } from "../../said";
import type { ChecksPayload, DrivenPayload, MergeChecksPayload, RemedyPayload, StatusPayload } from "./api";
import { provenanceLine } from "./provenanceHeaders";
import { writingLine } from "./writing";
import { summaryLine } from "./summaries";
import { lookedWords, sizedDraft, sizedWords } from "./planning";

// The stages a task passes through, left to right. A step sits in its stage's column, and a step that
// belongs to an earlier stage than the one before it starts a new row: that is how a loop back shows.
export const COLUMNS = ["Waiting", "Run", "Pull request", "Review", "Outcome"] as const;

// outside: a wait on a system outside Muxxy, such as GitHub Actions in an outage (outside.py), which asks nobody.
// shipped: the release a merge shipped in, which the planner records once the repo publishes it (planner/shipped.py).
// planning: a planning task's own work, in its run (reading, each task drafted, the summary) and after it (sizing,
// the writing pass, the plan saved).
export type StepKind = "wait" | "run" | "review" | "pull_request" | "checks" | "merged" | "merge_checks" | "shipped" | "parked" | "end" | "outside" | "planning";
export type Tone = "ok" | "bad" | "warn" | "plain";

// One step of a task's path: what it was, how it ended, how long it took and what it cost.
export interface Step {
  key: string;
  kind: StepKind;
  column: number;
  title: string;
  // Why, or how it ended, in a sentence. Empty when the title says it all.
  detail: string;
  // The detail as the log wrote it, when the words shown differ: one click away, under Details.
  raw?: string;
  tone: Tone;
  start: string;
  // Null while the step is still going.
  end: string | null;
  runId?: string;
  // What the run was for: task, fix or review.
  runKind?: string;
  candidate?: string;
  usd?: number;
  turns?: number;
  round?: number;
  verdict?: string;
  findings?: number;
  url?: string;
  chosen?: boolean;
  // What an operator, the supervisor or the writing pass did during the step.
  notes: string[];
  // What the step's box has no room for, shown on its hover: a review's summary and findings, a run's plan.
  more?: string[];
  // A step that came again the same way, folded into this one: how many times, when the first began, and how
  // long the earlier ones took. start and end are the newest one's.
  times?: number;
  first?: string;
  before?: number;
  // A step after which the code host runs the pull request's checks again: while it is the newest, the path waits
  // for them.
  startsChecks?: boolean;
  // A detail the server wrote for people whole: a said.py sentence at the reader's voice, or a remedy's words from a
  // said.py kind. The writer (said.ts) leaves it as it is, as it leaves the words withWait gives.
  served?: boolean;
}

// One pass through the stages, and why the task came back to start it.
export interface Row {
  steps: Step[];
  back: string;
}

// What a merge commit's checks say, in a few words. A repo may name the check that says a merge is live (its
// deploy): then the step says the change is live, or that the deploy failed or stopped before it finished, which is
// what the operator asks.
export function mergeChecksTitle(p: MergeChecksPayload): string {
  if (p.live === true) return "Live";
  if (p.live === false) return (p.stopped ?? []).some((c) => c.name === p.deploy_check) ? "The deploy stopped" : "The deploy failed";
  return `Merge commit's checks ${p.state}`;
}

// What a step's link opens, as its label says.
export function linkLabel(step: Pick<Step, "kind">): string {
  if (step.kind === "planning") return "Open the plan";
  if (step.kind === "checks") return "Open its checks";
  if (step.kind === "shipped") return "Open its release";
  return "Open the pull request";
}

// Every event type the path is drawn from. The task page reads all of them for the task, however old.
export const STEP_EVENTS = [
  "task_created", "task_status_changed", "task_cancel_requested", "attempt_finished", "run_prompt", "run_finished",
  "pull_request_opened", "pull_request_checks", "pull_request_reviewed", "pull_request_merged", "pull_request_closed", "base_brought_in",
  "merge_checks", "shipped_version", "task_retried", "task_driven", "task_recovered", "task_standing", "task_held", "task_admitted",
  "task_unblocked", "budget_hold", "budget_decision", "review_hold", "review_proceeded", "finding_dismissed",
  "workflow_change_held", "workflow_change_approved", "security_reviewed",
  "operator_review_claimed", "operator_review_released", "operator_review_submitted", "operator_message", "attempt_chosen", "writing_checked",
  "provenance_added",
  "pull_request_summary",
  // What the supervisor or the planner did to unstick the task, noted on the step it started.
  "remedy_applied",
  // A review's summary and findings, and a run's plan: what a step's hover shows beyond its box.
  "review_submitted",
  "plan_updated",
];

// The failed checks that fail on the default branch too, as a clause: "lint fails on the default branch too".
// "" when there are none. They are not the change's to fix (run_service/base_failures.py), so each place that
// shows a commit's checks names them apart from the change's own: the Checks tab, the path, the run log and a
// goal's board.
export function onBaseToo(names: readonly string[] | undefined): string {
  const list = names ?? [];
  if (!list.length) return "";
  const named = list.length === 1 ? list[0] : `${list.slice(0, -1).join(", ")} and ${list[list.length - 1]}`;
  return `${named} ${list.length === 1 ? "fails" : "fail"} on the default branch too`;
}

// What a commit's checks found, with the default branch's failures in a sentence after the change's own. A
// sentence and not a "; " clause: the writer (said.ts) keeps only the last clause at low detail, which would drop
// the change's own failures.
export function withBaseFailures(found: string, inherited: readonly string[] | undefined): string {
  return [found, onBaseToo(inherited)].filter(Boolean).join(". ");
}

// What a pull request's checks say, as a person would. Why a check stopped is the server's to say: the status that
// ends the task on it carries the sentence, which the stopped step shows (steps).
const CHECKS: Record<string, string> = {
  passed: "Checks passed", failed: "Checks failed", pending: "Checks running", none: "Checks haven't started", missing: "Checks haven't started",
  stopped: "Checks stopped", replaced: "A newer commit's checks took over",
};
// What a pull request's checks in this state say, in the words the path uses for them, for every page that names
// them: the Board's badge says them too. A state this does not know reads as its bare name.
export const checksTitle = (state: string): string => CHECKS[state] ?? `Checks ${state}`;
// The tone of a commit's checks step: a failure is the work's, and a stop or a newer commit's checks are nobody's.
const checksTone = (state: string): Tone => (state === "passed" ? "ok" : state === "failed" ? "bad" : "plain");

// The remedies the wait for a pull request's checks, and the default branch's repair, record when they run checks
// again (run_service/checks_again.py). Each is a step of the path, in the remedy's own words. The Task Manager's own
// restart of checks that never started is a remedy of the same name, and stays a note of what it did.
const CHECKS_AGAIN = ["start_checks", "rerun_checks", "restart_checks"];
const checksAgain = (e: MhEvent, p: RemedyPayload): boolean => CHECKS_AGAIN.includes(p.remedy) && e.actor !== "supervisor";

// What a run of checks again says happened, in its own words: which checks stopped or failed and how, then what Muxxy
// did. Null for any other remedy. The path and the terminal both say it so.
export function checksAgainWords(e: MhEvent): string | null {
  const p = (e.payload ?? {}) as RemedyPayload;
  // A remedy's words are clauses, each a sentence here, starting with a capital.
  const capital = (part: string) => part.charAt(0).toUpperCase() + part.slice(1);
  return checksAgain(e, p) ? joinSentences(capital(String(p.because ?? "")), capital(String(p.did ?? ""))) : null;
}
// The title of such a step: the checks run again, whatever stopped or failed them, which its words say.
export const CHECKS_AGAIN_TITLE = "Checks started again";

// Join sentences from the server without adding a second full stop to a sentence that already has one.
const joinSentences = (...parts: string[]): string => parts.filter(Boolean).map((part) => part.endsWith(".") ? part : `${part}.`).join(" ");

// Whether a served sentence (said.py `served`) carries the server's words at each voice, as every one with a kind
// does: an event from before them has only the reason, which the writer cleans.
const hasWords = (served: Partial<Served> | null | undefined): served is Partial<Served> => !!served && Object.keys(served.wordings ?? served.voices ?? {}).length > 0;

// The send-backs for the review loop whose loop then reviewed the pull request, by position: a review run, or a review
// recorded, after it and before the next time the task was sent back. A send-back with none ran only its checks: its
// last review passed at the pull request's head and stood (run_service/workflows.py _resume).
function reviewedAfter(events: MhEvent[]): Set<number> {
  const found = new Set<number>();
  let reviewed = false;
  for (const e of [...events].sort((a, b) => b.position - a.position)) {
    const p = e.payload ?? {};
    const review = (e.event_type === "run_prompt" && p.kind === "review" && !SECURITY_TEMPLATE.test(String(p.template ?? "")))
      || (e.event_type === "attempt_finished" && p.tier === "review")
      || e.event_type === "pull_request_reviewed";
    if (review) reviewed = true;
    if (e.event_type === "task_driven" || e.event_type === "task_retried" || e.event_type === "task_recovered") {
      if (reviewed && e.event_type === "task_driven") found.add(e.position);
      reviewed = false;
    }
  }
  return found;
}

const PARKED: Record<string, string> = {
  ready: "Ready to merge",
  review_unresolved: "Review unresolved",
  taken_over: "Taken over by a person",
};
const ENDS: Record<string, [string, Tone]> = { closed: ["Closed", "ok"], failed: ["Failed", "bad"], canceled: ["Canceled", "plain"] };
const RUN_TITLES: Record<string, string> = { task: "Task run", fix: "Fix run", review: "Review" };
// The template a security review's prompt is made from (the run service's `security_review.TEMPLATE`).
const SECURITY_TEMPLATE = /^security-/;
// How a conflict fix's prompt begins what it asks for (the run service's `_requested`), and what its step is called.
export const CONFLICT_FIX = /The branch conflicts with origin\//;
export const CONFLICT_FIX_TITLE = "Resolving the merge conflict";

// "harness:pi-careful/claude:claude-opus-5-5" as "pi-careful · claude-opus-5-5".
export function candidateName(candidate: string): string {
  const [harness, model] = candidate.split("/");
  if (!model) return candidate;
  return `${harness.replace(/^harness:/, "")} · ${model.split(":").at(-1)}`;
}

// A length of time in the two largest units that matter: "4s", "6m 12s", "1h 2m", "2d 3h".
export function span(ms: number): string {
  const s = Math.max(0, Math.round(ms / 1000));
  if (s < 60) return `${s}s`;
  const m = Math.floor(s / 60);
  if (m < 60) return s % 60 ? `${m}m ${s % 60}s` : `${m}m`;
  const h = Math.floor(m / 60);
  if (h < 24) return m % 60 ? `${h}h ${m % 60}m` : `${h}h`;
  const d = Math.floor(h / 24);
  return h % 24 ? `${d}d ${h % 24}h` : `${d}d`;
}

// How long a step took, or has taken so far.
export function took(step: Step, now = Date.now()): number {
  return (step.before ?? 0) + (step.end ? Date.parse(step.end) : now) - Date.parse(step.start);
}

// A length of time in words: "18 minutes", "1 hour 2 minutes".
export function spanWords(ms: number): string {
  const m = Math.max(0, Math.round(ms / 60000));
  const part = (n: number, unit: string) => `${n} ${unit}${n === 1 ? "" : "s"}`;
  if (m < 1) return part(Math.max(0, Math.round(ms / 1000)), "second");
  if (m < 60) return part(m, "minute");
  const h = Math.floor(m / 60);
  if (h < 24) return m % 60 ? `${part(h, "hour")} ${part(m % 60, "minute")}` : part(h, "hour");
  return h % 24 ? `${part(Math.floor(h / 24), "day")} ${part(h % 24, "hour")}` : part(Math.floor(h / 24), "day");
}

// How long a step that came again has taken from its first start to its newest end, or to now.
export function over(step: Step, now = Date.now()): number {
  return (step.end ? Date.parse(step.end) : now) - Date.parse(step.first ?? step.start);
}

// Who an actor was, as a reader names them: the service's own work is the planner's.
export function actorName(actor: string | null | undefined, fallback = "An operator"): string {
  if (!actor) return fallback;
  return actor === "service" ? "the Goal Planner" : actor;
}

const same = (a: Step, b: Step) => a.kind === b.kind && a.column === b.column && a.title === b.title && a.detail === b.detail && a.tone === b.tone && !a.runId && !b.runId;

// A run of steps that repeats with the same reason (a hold and a cancel, again and again) as one of each,
// counted. A cycle is one to three steps long.
function fold(path: Step[]): Step[] {
  const out: Step[] = [];
  for (const step of path) {
    out.push(step);
    for (let len = 1; len <= 3; len++) {
      if (out.length < 2 * len) continue;
      const tail = out.slice(-len);
      const prev = out.slice(-2 * len, -len);
      if (!tail.every((s, i) => same(s, prev[i]))) continue;
      tail.forEach((s, i) => {
        const t = prev[i];
        t.first = t.first ?? t.start;
        t.before = (t.before ?? 0) + (s.before ?? 0) + (t.end ? Date.parse(t.end) : Date.now()) - Date.parse(t.start);
        t.times = (t.times ?? 1) + (s.times ?? 1);
        t.start = s.start;
        t.end = s.end;
        t.notes = [...t.notes, ...s.notes.filter((n) => !t.notes.includes(n))];
      });
      out.length -= len;
      break;
    }
  }
  return out;
}

const pullNumber = (url: string) => url.match(/\/pull\/(\d+)/)?.[1];
const runNumber = (runId: string) => runId.match(/run-(\d+)$/)?.[1];

// The task's events as the steps of its path, in the order they happened.
export function steps(events: MhEvent[]): Step[] {
  const out: Step[] = [];
  const runs = new Map<string, Step>();
  // The wait the task is in, if any: the next step ends it.
  let wait = null as Step | null;
  // The step of the task's last failure, until it runs again.
  let ended = null as Step | null;
  let endedNext = "";
  let earlier = null as Step | null;
  let earlierCanNameTier = false;
  let pull = "";
  // The step of a commit's checks that stopped, until the next step: the status that ends the task on it says why,
  // on that one step (pull request), or once beside the merge commit's.
  let stoppedChecks = null as Step | null;
  let stoppedMerge = null as Step | null;
  // The send-backs for the review loop that a review followed.
  const reviewed = reviewedAfter(events);
  // The server's sentence for the Task Manager's newest decision (task_standing v5 said), which a send-back it makes
  // next says: the decision it acted on.
  let decided = null as Partial<Served> | null;
  const endWait = (time: string) => {
    if (wait && !wait.end) wait.end = time;
    wait = null;
  };
  const lastEnd = (time: string) => out.at(-1)?.end ?? out.at(-1)?.start ?? time;
  const add = (step: Omit<Step, "notes">): Step => {
    endWait(step.start);
    const made: Step = { ...step, notes: [] };
    out.push(made);
    return made;
  };
  const waitFor = (step: Omit<Step, "notes" | "end" | "kind">, kind: StepKind = "wait"): Step => {
    const made = add({ ...step, kind, end: null });
    wait = made;
    return made;
  };
  // A wait to start again that the event before this one opened is this event's to name.
  const queuedAgain = (time: string, key: string, title: string, detail: string): void => {
    if (wait && wait.kind === "wait" && wait.title === "Queued again") Object.assign(wait, { title, detail: detail || wait.detail });
    else waitFor({ key, column: 0, title, detail, tone: "plain", start: time });
  };
  const run = (runId: string, time: string, kind?: string): Step => {
    const held = runs.get(runId);
    if (held) return held;
    const made = add({
      key: runId, kind: kind === "review" ? "review" : "run", column: kind === "review" ? 3 : 1, title: RUN_TITLES[kind ?? "task"] ?? `${kind} run`,
      detail: "", tone: "plain", start: kind ? time : lastEnd(time), end: null, runId, runKind: kind ?? "task",
    });
    runs.set(runId, made);
    return made;
  };
  const note = (text: string): void => {
    // While a planning run drafts, its own steps follow its run's box: what happens to the run is noted on the run.
    const last = out.at(-1);
    const target = last?.kind === "planning" && last.column === 1 ? ([...out].reverse().find((s) => s.runId && !s.end) ?? last) : last;
    target?.notes.push(text);
  };
  // Each merge commit's checks step, by the merge commit: the release it shipped in is drawn right after it.
  const checked = new Map<string, Step>();
  // A planning run's reads and searches until it drafts its first task, by run; the tasks it drafted; and the
  // planner's sizing of them once the run ended, with the time of its newest sizing.
  const looked = new Map<string, { files: number; searches: number; drafted: boolean }>();
  const draftIds = new Set<string>();
  let sizing = null as Step | null;
  // The size each of the run's own tasks was given: a task kept from an earlier version is not the run's.
  const sizes = new Map<string, string>();
  let sizedAt = "";
  const sizingDone = (time: string) => {
    if (sizing && !sizing.end) sizing.end = sizedAt || time;
  };

  for (const e of [...events].sort((a, b) => a.position - b.position)) {
    const p = e.payload ?? {};
    const { reason: said = "", detail: written = "" } = p;
    const time = e.time_utc;
    const who = actorName(e.actor);
    const runId = e.run_id ?? (p.run_id as string | undefined) ?? "";
    switch (e.event_type) {
      case "task_created":
        // A task made blocked waits on other issues first: that time is its own wait, not "Queued".
        if (p.status === "blocked") waitFor({ key: `p${e.position}`, column: 0, title: "Blocked", detail: "Waiting for the issues it depends on to close", tone: "plain", start: time });
        else waitFor({ key: `p${e.position}`, column: 0, title: "Queued", detail: "", tone: "plain", start: time });
        break;
      case "task_held": {
        // The event holds the scheduler's own reason: a task's page says the hold in the server's words.
        const recorded = String(p.reason ?? "");
        const reason = moneyText(recorded);
        if (wait && wait.kind === "wait" && wait.column === 0) Object.assign(wait, { title: "Waiting its turn", detail: reason });
        else waitFor({ key: `p${e.position}`, column: 0, title: "Waiting its turn", detail: reason, tone: "plain", start: time });
        break;
      }
      case "task_admitted":
        endWait(time);
        break;
      case "task_unblocked":
        // Its status change to queued, recorded with it, already starts the wait.
        break;
      case "task_status_changed": {
        const status = p as StatusPayload;
        const to = String(status.to);
        const reason = moneyText(String(status.reason ?? ""));
        const cause = moneyText(String(status.cause ?? "")) || reason;
        const next = moneyText(String(status.next ?? ""));
        // The server's sentence for the change, at the reader's voice; the reason cleaned for an event from before it.
        const served = sayServed(status.said, status.reason);
        const words = hasWords(status.said);
        if (to === "review_unresolved" && stoppedChecks && out.at(-1) === stoppedChecks) {
          // A stopped check ended the review loop: the checks step is where the task stopped, titled from its cause
          // (its card's summary) and saying what stopped and why once, in the plain tone, since a stop is no failure
          // of the work. No second step repeats it.
          Object.assign(stoppedChecks, { kind: "parked", title: status.summary || stoppedChecks.title, detail: served, served: words, tone: "plain", end: null, url: pull || undefined });
          wait = stoppedChecks;
          stoppedChecks = null;
          break;
        }
        if (to === "closed" && stoppedMerge && out.at(-1) === stoppedMerge && served) {
          // A merge commit's check that stopped is the default branch's repair's: the status that closes the task says
          // so once, on the merge commit's checks step, and the outcome repeats none of it.
          Object.assign(stoppedMerge, { detail: served, served: words });
          stoppedMerge = null;
          ended = null;
          add({ key: `p${e.position}`, kind: "end", column: 4, title: ENDS[to][0], detail: "", tone: ENDS[to][1], start: time, end: time });
          break;
        }
        // A task that failed and then runs again was retried: its failure was an earlier try's, and is no outcome.
        if (ended && !ENDS[to]) {
          const causeOnly = endedNext ? ended.detail.replace(` ${endedNext}`, "") : ended.detail;
          earlierCanNameTier = !!endedNext;
          Object.assign(ended, { title: "Earlier try failed", tone: "warn", detail: joinSentences(causeOnly, "Muxxy ran it again.") });
          earlier = ended;
          ended = null;
          endedNext = "";
        }
        if (to === "running") endWait(time);
        else if (to === "queued" && p.from === "blocked") waitFor({ key: `p${e.position}`, column: 0, title: "Queued", detail: "The issues it waited for are closed", tone: "plain", start: time });
        else if (to === "queued") queuedAgain(time, `p${e.position}`, "Queued again", reason);
        else if (to === "blocked") waitFor({ key: `p${e.position}`, column: 0, title: "Blocked", detail: reason, tone: "plain", start: time });
        else if (ENDS[to]) {
          const end = add({ key: `p${e.position}`, kind: "end", column: 4, title: ENDS[to][0], detail: to === "failed" ? cause : reason, tone: ENDS[to][1], start: time, end: time });
          ended = to === "failed" ? end : null;
          endedNext = to === "failed" ? next : "";
          if (ended && endedNext) ended.detail = joinSentences(ended.detail, endedNext);
        }
        // A review loop that stopped with no review's findings standing is titled from its cause, as its card is
        // (summary): only one whose review left findings is "Review unresolved".
        else waitFor({ key: `p${e.position}`, column: 4, title: `${(to === "review_unresolved" && status.summary) || (PARKED[to] ?? to)}${to === "ready" && pullNumber(pull) ? ` pull request #${pullNumber(pull)}` : ""}`, detail: reason, tone: "warn", start: time, url: pull || undefined }, "parked");
        break;
      }
      case "task_retried":
        queuedAgain(time, `p${e.position}`, `${p.action === "merge" ? "Merge requested" : "Retried"} by ${who}`, p.max_usd ? `with a spend limit of ${usd(p.max_usd)}` : "");
        break;
      case "task_driven": {
        // Sent back through its review loop, the task is reviewed only when its last review did not pass at the pull
        // request's head: the title says which happened, from whether a review followed.
        const driven = p as DrivenPayload;
        const what = driven.action === "review" && !reviewed.has(e.position) ? "checks" : driven.action;
        // Why, in the server's sentence for the decision it acted on, or its reason for one from before them.
        const words = hasWords(decided);
        const why = words ? sayServed(decided) : moneyText(String(driven.why ?? ""));
        decided = null;
        queuedAgain(time, `p${e.position}`, `Sent back for its ${what} by the Task Manager`, why);
        if (words && wait) wait.served = true;
        break;
      }
      case "task_recovered":
        queuedAgain(time, `p${e.position}`, "Recovered by the Task Manager", moneyText(String(p.why ?? "")));
        break;
      case "review_submitted": {
        const step = runs.get(runId);
        const found = Array.isArray(p.findings) ? (p.findings as { path?: string; line?: number; body?: string }[]) : [];
        if (step) {
          step.more = [
            ...(p.summary ? [String(p.summary)] : []),
            ...found.slice(0, 5).map((f) => `${f.path ? `${f.path}${f.line ? `:${f.line}` : ""}: ` : ""}${String(f.body ?? "").slice(0, 160)}`),
            ...(found.length > 5 ? [`and ${found.length - 5} more`] : []),
          ];
        }
        break;
      }
      case "plan_updated": {
        // The run's plan as it last stood: what it set out to do, and how far it got.
        const step = runs.get(runId);
        const planned = Array.isArray(p.steps) ? (p.steps as { step?: string; status?: string }[]) : [];
        if (step && planned.length) {
          const done = planned.filter((s) => s.status === "done").length;
          step.more = [`Its plan, ${done} of ${planned.length} done:`, ...planned.slice(0, 6).map((s) => `${s.status === "done" ? "✓" : s.status === "in_progress" ? "→" : "·"} ${s.step ?? ""}`)];
        }
        break;
      }
      case "remedy_applied": {
        const remedy = p as RemedyPayload;
        if (checksAgain(e, remedy)) {
          // The wait for the checks, or the default branch's repair, ran checks again: a step of its own where it
          // happened, saying which checks stopped or failed and what Muxxy did, in the remedy's own words (a said.py
          // kind), with what comes next on its hover. The default branch's is beside the merge.
          const base = String(remedy.situation ?? "").startsWith("base_");
          const step = add({
            key: `p${e.position}`, kind: "checks", column: base ? 4 : 2, title: CHECKS_AGAIN_TITLE,
            detail: checksAgainWords(e) ?? "", tone: "plain",
            start: lastEnd(time), end: time, url: !base && pull ? `${pull}/checks` : undefined, startsChecks: !base,
            // An event that names its checks (v2) has words from a said.py kind; an older one's were written for the log.
            served: Array.isArray(remedy.checks),
          });
          if (remedy.next) step.more = [say(remedy.next)];
          break;
        }
        // What the supervisor or the planner did to unstick it, on the step it started.
        note(`Unstuck: ${remedy.did}${remedy.of ? ` (try ${remedy.try} of ${remedy.of})` : ""}. Next: ${remedy.next}`);
        break;
      }
      case "task_standing": {
        decided = (p.said as Partial<Served> | undefined) ?? null;
        // A wait on an outside system is a step of its own, in the stage the task was in, from the Task Manager's
        // first word of it until the next: the outage held the task, and nobody was asked.
        const open = out.at(-1);
        // Only an outside wait records the system it waits on.
        if (p.system) {
          if (open?.kind !== "outside" || open.end) {
            const name = String(p.system_name ?? "") || "an outside service";
            add({
              key: `p${e.position}`, kind: "outside", column: open?.column ?? 0, title: `Waiting on ${name}`,
              detail: "Nothing needed from you", tone: "plain", start: time, end: null,
            });
          }
          break;
        }
        if (open?.kind === "outside" && !open.end) open.end = time;
        break;
      }
      case "task_cancel_requested":
        note(`Cancel requested${e.actor ? ` by ${actorName(e.actor)}` : ""}${said ? `: ${said}` : ""}`);
        break;
      case "run_prompt":
        if (runId) {
          const step = run(runId, time, String(p.kind ?? "task"));
          // A fix run asked to resolve a conflict with the base changes none of the work, and says so.
          if (p.kind === "fix" && CONFLICT_FIX.test(String(p.prompt ?? ""))) step.title = CONFLICT_FIX_TITLE;
          // A review run too, and no round of the pull request's review.
          if (SECURITY_TEMPLATE.test(String(p.template ?? ""))) Object.assign(step, { title: "Security review", kind: "run" });
        }
        break;
      case "run_finished": {
        if (!runId) break;
        const step = run(runId, time);
        step.turns = Number(p.turns) || step.turns;
        if (p.usage?.usd !== undefined) step.usd = Number(p.usage.usd);
        step.end = time;
        break;
      }
      case "attempt_finished": {
        if (!runId) break;
        const step = run(runId, time);
        // A run from before prompts were recorded is known for what it was only by its tier.
        if (p.tier === "review" && step.runKind !== "review") Object.assign(step, { kind: "review", column: 3, title: RUN_TITLES.review, runKind: "review" });
        if (p.tier === "fix" && step.runKind === "task") Object.assign(step, { title: RUN_TITLES.fix, runKind: "fix" });
        step.candidate = String(p.candidate ?? "");
        step.usd = Number(p.spent_usd) || step.usd;
        step.end = time;
        if (earlier && earlierCanNameTier && p.tier) {
          earlier.detail = joinSentences(earlier.detail.replace(/ Muxxy ran it again\.$/, ""), `Muxxy ran it again on the ${p.tier} tier.`);
          earlier = null;
        }
        const finished = p.decision === "finished";
        // A run its goal's pause stopped after its turn did not fail: the next run goes on from its work.
        const paused = p.decision === "paused";
        if (step.tone === "plain" && !paused) step.tone = finished ? "ok" : "bad";
        if (paused) step.detail = "Its goal paused, so it stopped after its turn. The next run goes on from its work";
        else if (!finished) step.detail = moneyText(String(written)) + (p.decision === "next_candidate" ? ". The next model takes over" : "");
        break;
      }
      case "attempt_chosen": {
        const chosen = [...runs.values()].find((s) => runNumber(s.runId ?? "") === String(p.attempt));
        if (chosen) chosen.chosen = true;
        break;
      }
      case "pull_request_opened":
        pull = String(p.pr_url ?? "");
        add({
          key: `p${e.position}`, kind: "pull_request", column: 2, title: `Pull request ${pullNumber(pull) ? `#${pullNumber(pull)} ` : ""}opened`,
          detail: Array.isArray(p.files) ? `${p.files.length} file${p.files.length === 1 ? "" : "s"} changed` : "", tone: "plain", start: time, end: time, url: pull,
        });
        break;
      case "pull_request_checks": {
        // A stop names its checks until the status that ends the task on it says why; a newer commit's checks
        // taking over names none. A state the path does not know shows its bare title.
        const checks = p as ChecksPayload;
        const state = String(checks.state);
        const named = state === "stopped" ? (checks.stopped ?? []).map((c) => c.name) : (checks.failed ?? []);
        const step = add({
          key: `p${e.position}`, kind: "checks", column: 2, title: CHECKS[state] ?? "Checks", detail: withBaseFailures(named.join(", "), checks.inherited),
          tone: checksTone(state), start: lastEnd(time), end: time, url: pull ? `${pull}/checks` : undefined,
        });
        stoppedChecks = state === "stopped" ? step : null;
        break;
      }
      // The base came into a reviewed pull request before it merged: whether its review stands, or why the next
      // round runs, in the server's words.
      case "base_brought_in":
        add({
          key: `p${e.position}`, kind: "pull_request", column: 2, title: `Updated with ${String(p.base ?? "the base")}`,
          detail: sayServed(p.said as Partial<Served> | undefined) || String((p.said as Partial<Served> | undefined)?.text ?? ""), tone: "plain", start: time, end: time, url: pull || undefined,
        });
        break;
      case "pull_request_reviewed": {
        const review = [...out].reverse().find((s) => s.kind === "review" && s.verdict === undefined)
          ?? add({ key: `p${e.position}`, kind: "review", column: 3, title: RUN_TITLES.review, detail: "", tone: "plain", start: lastEnd(time), end: time, candidate: String(p.reviewer ?? "") });
        Object.assign(review, { round: Number(p.round), verdict: String(p.verdict), findings: Number(p.findings) || 0, tone: p.verdict === "clean" ? "ok" : "warn" });
        review.title = `Review round ${p.round}`;
        review.detail = p.verdict === "clean" ? "Clean" : `${review.findings} finding${review.findings === 1 ? "" : "s"}: changes requested`;
        break;
      }
      case "review_hold":
        waitFor({ key: `p${e.position}`, column: 3, title: "Waiting for a person", detail: moneyText(String(p.reason ?? "")), tone: "warn", start: time });
        break;
      case "workflow_change_held":
        waitFor({ key: `p${e.position}`, column: 1, title: "Waiting for approval", detail: String(p.reason ?? ""), tone: "warn", start: time });
        break;
      case "workflow_change_approved":
        note(`${who} approved the change to ${((p.files as string[]) ?? []).join(", ")}`);
        endWait(time);
        break;
      case "security_reviewed": {
        const step = runs.get(runId);
        const found = Number(p.findings) || 0;
        if (step) Object.assign(step, { tone: p.passed ? "ok" : "warn", detail: p.passed ? "Passed" : `${found} problem${found === 1 ? "" : "s"} to fix` });
        break;
      }
      case "operator_review_claimed":
        waitFor({ key: `p${e.position}`, column: 3, title: `Review taken by ${who}`, detail: "", tone: "warn", start: time });
        break;
      case "operator_review_released":
        note(`${who} gave the review back to the agent`);
        endWait(time);
        break;
      case "operator_review_submitted":
        note(`${who} reviewed it: ${p.verdict === "clean" ? "clean" : `${p.findings ?? 0} findings`}`);
        endWait(time);
        break;
      case "review_proceeded":
        note(`${who} sent round ${p.round} on to its fix run`);
        endWait(time);
        break;
      case "finding_dismissed":
        note(`${who} dismissed finding ${p.finding} of round ${p.round}: ${said}`);
        break;
      case "budget_hold":
        waitFor({ key: `p${e.position}`, column: 0, title: "Waiting for more budget", detail: moneyText(String(p.reason ?? "")), tone: "warn", start: time });
        break;
      case "budget_decision":
        note(p.action === "raise" ? `${who} raised the spend limit to ${usd(p.max_usd)}` : `${who} ended the task`);
        break;
      case "operator_message":
        note(`${who}: ${p.when === "stop" ? "stop after this turn" : String(p.text ?? "")}`);
        break;
      case "tool_call": {
        // What a planning run reads and searches before it drafts a task: its first step, drawn with that task.
        const seen = looked.get(runId) ?? { files: 0, searches: 0, drafted: false };
        if (!runId || seen.drafted) break;
        const tool = String(p.tool ?? "");
        if (tool === "read") seen.files += 1;
        else if (tool === "grep" || tool === "find" || tool === "ls") seen.searches += 1;
        looked.set(runId, seen);
        break;
      }
      case "issue_drafted": {
        const seen = looked.get(runId) ?? { files: 0, searches: 0, drafted: false };
        if (!seen.drafted) {
          add({ key: `read-${runId || e.position}`, kind: "planning", column: 1, title: "Read the repository", detail: lookedWords(seen.files, seen.searches), tone: "plain", start: runs.get(runId)?.start ?? lastEnd(time), end: time });
          looked.set(runId, { ...seen, drafted: true });
        }
        const id = String(p.draft_id ?? "");
        add({ key: `p${e.position}`, kind: "planning", column: 1, title: draftIds.has(id) ? "Redrafted a task" : "Drafted a task", detail: String(p.title ?? id), tone: "plain", start: lastEnd(time), end: time });
        draftIds.add(id);
        break;
      }
      case "plan_summarized": {
        const gaps = Array.isArray(p.gaps) ? p.gaps.map(String) : [];
        const step = add({ key: `p${e.position}`, kind: "planning", column: 1, title: "Wrote the summary and gaps", detail: gaps.length ? `${gaps.length} ${gaps.length === 1 ? "gap" : "gaps"}` : "No gaps", tone: "plain", start: lastEnd(time), end: time });
        step.more = [String(p.summary ?? ""), ...gaps.map((g) => `Gap: ${g}`)].filter(Boolean);
        break;
      }
      case "issue_sized": {
        // Muxxy sizing the tasks the run drafted, once the run ended: one step, counting as it goes.
        const id = sizedDraft(p.ref);
        if (!id) break;
        if (!sizing) sizing = add({ key: `sizing-${e.position}`, kind: "planning", column: 4, title: "Sizing the tasks", detail: "", tone: "plain", start: lastEnd(time), end: null, usd: 0 });
        sizing.usd = (sizing.usd ?? 0) + Number(p.usd_cost ?? 0);
        sizedAt = time;
        if (draftIds.has(id)) sizes.set(id, String(p.size ?? ""));
        const large = [...sizes.values()].filter((size) => size === "large").length;
        sizing.detail = sizedWords(sizes.size, draftIds.size, large);
        if (draftIds.size && sizes.size >= draftIds.size) sizing.end = time;
        break;
      }
      case "plan_saved": {
        sizingDone(time);
        const tasks = Number(p.drafts ?? 0);
        const blocked = Array.isArray(p.invalid) && p.invalid.length > 0;
        add({
          key: `p${e.position}`, kind: "planning", column: 4, title: `Plan saved as version ${p.version}`,
          detail: `${tasks} ${tasks === 1 ? "task" : "tasks"}${blocked ? ". It can't be approved as it is: the plan says why" : ""}`,
          tone: blocked ? "warn" : "ok", start: time, end: time, url: `/goals/${p.goal_id}?tab=plan`,
        });
        break;
      }
      case "writing_checked":
        // The writing pass over a plan a planning run wrote: the planner's step after the sizing.
        if (e.actor === "planner" && !runId && draftIds.size) {
          sizingDone(time);
          add({ key: `p${e.position}`, kind: "planning", column: 4, title: "Writing pass", detail: writingLine(p), tone: "plain", start: lastEnd(time), end: time, usd: Number(p.usd_cost ?? 0) });
        } else note(writingLine(p));
        break;
      case "provenance_added":
        note(provenanceLine(p));
        break;
      case "pull_request_summary":
        note(summaryLine(p));
        break;
      case "pull_request_merged":
        add({ key: `p${e.position}`, kind: "merged", column: 4, title: "Merged", detail: e.actor ? `by ${actorName(e.actor)}` : "", raw: `as ${String(p.merge_sha ?? "").slice(0, 12)}`, tone: "ok", start: time, end: time, url: String(p.pr_url ?? pull) });
        break;
      case "merge_checks": {
        // Checks that stopped on the merge commit are the default branch's repair's: the status that ends the task
        // says so, on this step (stoppedMerge), and the step is plain, since no failure is the work's.
        const merge = p as MergeChecksPayload;
        const stops = (merge.stopped ?? []).length > 0;
        const step = add({
          key: `p${e.position}`, kind: "merge_checks", column: 4, title: mergeChecksTitle(merge), detail: withBaseFailures(merge.live === true ? `${merge.deploy_check} passed` : (merge.failed ?? []).join(", "), merge.inherited),
          tone: stops && merge.state !== "failed" ? "plain" : checksTone(String(merge.state)), start: lastEnd(time), end: time,
        });
        checked.set(String(merge.merge_sha ?? ""), step);
        stoppedMerge = stops ? step : null;
        break;
      }
      case "shipped_version": {
        // The release can come out after the task closed, so its step goes right after its merge's checks.
        const made: Step = {
          key: `p${e.position}`, kind: "shipped", column: 4, title: `Shipped in ${String(p.version ?? "")}`, detail: "", tone: "ok", start: time, end: time,
          url: String(p.url ?? "") || undefined, notes: [],
        };
        const after = checked.get(String(p.merge_sha ?? ""));
        const at = after ? out.indexOf(after) : -1;
        if (at >= 0) out.splice(at + 1, 0, made);
        else out.push(made);
        break;
      }
      case "pull_request_closed":
        add({ key: `p${e.position}`, kind: "end", column: 4, title: "Pull request closed", detail: "not merged", tone: "plain", start: time, end: time, url: String(p.pr_url ?? pull) });
        break;
    }
  }
  // A run nothing ended is still going only when it is the newest thing on the path, or when only its own planning
  // steps (what it read, each task it drafted, its summary) follow it.
  out.forEach((step, i) => {
    const own = step.runId && out.slice(i + 1).every((s) => s.kind === "planning" && s.column === 1);
    if (!step.end && i < out.length - 1 && !own) step.end = out[i + 1].start;
  });
  const folded = fold(out);
  out.length = 0;
  out.push(...folded);
  // The code host runs the repo's checks on each new commit, for minutes, and records nothing until they end.
  // So a task whose newest step is a finished one that checks always follow is waiting for them, and the path
  // says so: otherwise it shows a finished run and nothing happening.
  const newest = out.at(-1);
  if (newest?.end) {
    const pushed = newest.kind === "pull_request" || newest.startsChecks || (newest.kind === "run" && newest.tone === "ok" && pull !== "");
    const waiting = pushed
      ? { title: "Waiting for the pull request's checks", detail: "GitHub is running the repo's checks on the new commit. The review starts when they pass.", column: 2, kind: "checks" as StepKind }
      : newest.kind === "merged"
        ? { title: "Waiting for the merge commit's checks", detail: "GitHub is running the repo's checks on the merge commit. The task closes when they pass.", column: 4, kind: "merge_checks" as StepKind }
        : null;
    if (waiting) out.push({ ...waiting, key: `after-${newest.key}`, tone: "plain", start: newest.end, end: null, url: pull ? `${pull}/checks` : undefined, notes: [] });
  }
  // Every step's words go through the one writer (said.ts): plain, in the owner's voice, with what the log
  // wrote kept for Details.
  const same = (a: string, b: string) => a.replace(/[.…]$/, "").toLowerCase() === b.replace(/[.…]$/, "").toLowerCase();
  for (const step of out) {
    const { detail } = step;
    if (step.served) continue;
    const plain = sayInline(detail);
    if (same(plain, detail)) continue;
    step.raw ??= detail;
    step.detail = plain;
  }
  // A step's notes are whole sentences from the same sources, so they are said the same way.
  for (const step of out) step.notes = step.notes.map((n) => (same(say(n), n) ? n : say(n)));
  return out;
}

// Why the task came back to an earlier stage: what the step it left says, or what the one it starts with does.
function backBecause(left: Step, first: Step): string {
  if (left.kind === "review" && left.verdict === "changes") return `${left.findings} finding${left.findings === 1 ? "" : "s"} to fix`;
  if (first.kind === "wait") return first.title;
  if (left.tone === "bad") return `${left.title.toLowerCase()}: back to fix it`;
  return first.runKind === "fix" ? "back for a fix" : "another try";
}

// The steps as rows: each row runs left to right through the stages, and a step in an earlier stage than
// the one before it starts the next row.
// The path with its open wait saying what the task read says now. The path is drawn from the task's events, and a
// wait's event says why it began: a blocked task whose goal was paused since, or whose blocker closed, would go on
// saying it is blocked. waits: the status every page shows for the task, and its hold's sentence, as served.
// A task parked at its pull request keeps its title and says its standing's sentence (waits.parked): its event
// says how the run ended, and a pull request that conflicts since, or a merge that waits for a time, is said
// only by the standing.
export function withWait(path: Step[], waits?: { title: string; detail: string; parked?: string } | null): Step[] {
  const last = path.at(-1);
  if (!waits || !last || last.end) return path;
  if (last.kind === "parked" && waits.parked) return [...path.slice(0, -1), { ...last, detail: waits.parked, raw: undefined }];
  if (!waits.title || last.column !== 0) return path;
  return [...path.slice(0, -1), { ...last, title: waits.title, detail: waits.detail, raw: undefined }];
}

export function rows(path: Step[]): Row[] {
  const out: Row[] = [];
  for (const step of path) {
    const row = out.at(-1);
    const left = row?.steps.at(-1);
    if (!row || !left || step.column < left.column) out.push({ steps: [step], back: left ? backBecause(left, step) : "" });
    else row.steps.push(step);
  }
  return out;
}

const WAITS: StepKind[] = ["wait", "parked", "checks", "merge_checks"];

// The whole path in numbers: how long, how much of that was waiting, what it cost, and how often it looped.
// waited is every stretch in which no run of the task was working: queued, held, parked for an operator, and
// waiting for the code host's checks, which is usually most of it. checks is that last part alone.
export function totals(path: Step[], now = Date.now()): { elapsed: number; waited: number; worked: number; checks: number; usd: number; runs: number; rounds: number } {
  const first = path[0];
  const last = path.at(-1);
  // A step still going, the newest or a planning run under its own steps, counts up to now.
  const until = last ? (path.some((s) => !s.end) ? now : Date.parse(last.end ?? last.start)) : now;
  const elapsed = first ? until - Date.parse(first.start) : 0;
  const waited = path.filter((s) => WAITS.includes(s.kind)).reduce((sum, s) => sum + took(s, now), 0);
  return {
    elapsed,
    waited,
    worked: elapsed - waited,
    checks: path.filter((s) => s.kind === "checks" || s.kind === "merge_checks").reduce((sum, s) => sum + took(s, now), 0),
    usd: path.reduce((sum, s) => sum + (s.usd ?? 0), 0),
    runs: path.filter((s) => s.runId).length,
    rounds: Math.max(0, ...path.map((s) => s.round ?? 0)),
  };
}
