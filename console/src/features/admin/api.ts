import { SAVES_NOTHING, listed, query, read, send, shows } from "../../client";
import type { SizeMark } from "../performance/api";

// One log entry, as the Logs page shows it, with the whole Cloud Logging entry.
export interface LogEntry {
  time: string;
  service: string;
  severity: string;
  message: string;
  entry: Record<string, unknown>;
}

// A page of log entries (GET /v1/admin/logs): `next` reads the next older page, null when none is left.
export interface LogPage {
  entries: LogEntry[];
  next: string | null;
  start: string;
  end: string | null;
  units: string[];
}

// One of the console's users, as the Users page shows it.
export interface ConsoleUser {
  email: string;
  role: "admin" | "user";
  status: "invited" | "active" | "deprovisioned";
  invited_by: string;
  // The first name Google gave at the user's last sign-in; none until they sign in after it was first kept.
  first_name?: string | null;
  invited_at: string;
  last_sign_in_at: string | null;
}

// One reviewer's row on the Reviewers page (GET /v1/reviewers).
export interface ReviewerRow {
  reviewer: string;
  rounds: number;
  findings: number;
  fixed: number;
  not_fixed: number;
  dismissed: number;
  never_judged: number;
  cost_usd: string;
}

// One line that logged a cause, as its card's technical details list it (health/causes.py).
export interface HealthPlace {
  signature: string;
  service: string;
  level: string;
  path: string;
  line: number | null;
  message: string;
  search: string;
  counts: { hour: number; day: number; week: number };
  last_seen: string;
}

// One problem the services logged, as the Health page shows it (GET /v1/sysadmin/health).
export interface HealthProblem {
  signature: string;
  service: string;
  logger: string;
  level: string;
  path: string;
  line: number | null;
  message: string;
  kind: string;
  // Whether a sysadmin chose its kind, which every sweep keeps over the rules'.
  kind_chosen: boolean;
  priority: "high" | "normal";
  state: string;
  // Whether it still applies, as the planner's last sweep decided it, and why it does not: "Not seen since
  // December 5", or "The GitHub App has the permission now". One that does not has no buttons (health/rules.py).
  applies?: boolean;
  applies_reason?: string;
  first_seen: string;
  last_seen: string;
  counts: { hour: number; day: number; week: number };
  tasks: string[];
  // What the tasks it named have spent, in dollars, as a decimal string: a stuck task's cause, by its cost.
  tasks_usd?: string;
  goals: string[];
  // For a work problem, the task or goal it is listed under.
  under: string;
  dismissed: { for: string; until: string | null; reason: string; by: string } | null;
  // What the Logs page searches for to show it.
  search: string;
  // A few plain sentences on what broke and what it affects, for every problem not dismissed; empty until the
  // planner writes one.
  summary: string;
  // What happens next, written by the planner from where the problem stands now; shown with a summary.
  next_step: string;
  // What a setup or outage problem is about, when its record says: the card's heading and what to do about it,
  // both written by code. Every line that logged the cause is on this one card, with its counts added up, and a
  // press on the card acts on all of them (health/causes.py). places: those lines, the newest first.
  cause?: { key: string; title: string; remedy: string };
  places?: HealthPlace[];
  // A task's own failure that many tasks shared: filed for a person to fix, never fixed by Muxxy.
  pattern?: boolean;
  // Whether it needs the sysadmin's attention, as the planner decides it: the Health page's first view.
  attention: boolean;
  // The buttons its row offers, best first, as the planner ranks them (health/moves.py).
  buttons: ("open_fix" | "file_issue" | "fix_it" | "dismiss" | "undismiss" | "open_logs")[];
  // Where a setup problem is fixed, as its log call named it, and the button for it: `to` is a console path,
  // `href` a page outside Muxxy (health/destination.py). Absent while none is named.
  fix_at?: string | null;
  open_fix?: { label: string; to?: string; href?: string };
  // The move the planner recommends, filled on the card, and the facts it chose it from (why_first is empty when
  // one move is offered alone).
  recommended?: string;
  why_first?: string;
  // What a suggested problem's badge says, agreeing with the filled button: Fix first, Suggested for a fix,
  // Suggested for an issue or Watching (health/moves.py). Empty in any other state, whose badge says its state.
  standing?: string;
  // Its week in six-hour steps, the step its fix deployed in this week, and one word on its course with the rates
  // behind it (health/trend.py).
  trend?: { points: number[]; fix_at: number | null; word: string; tone: "attention" | "good" | "plain"; rates: string };
  // The fix button's label: File and fix it while the problem has no issue (health/store.py, fix_label).
  fix_label?: string;
  // Why Fix it is off on a card that would offer it, with what to turn on; null when it is on or not offered.
  fix_off: string | null;
  // The issue it is filed as, once it is.
  // closed_as: how the tracker closed it ("done" or "wont_do"), empty while open. missing: the tracker no longer
  // has it, so the row offers File issue again.
  // held_by: another goal that holds it, so Fix it waits until that goal lets it go.
  issue: { ref: string; url: string; closed_as: string; missing: boolean; held_by: string } | null;
  // Why its last filing failed, and whether an automatic pass left it unfiled.
  filing_error: string;
  filing_waits: boolean;
  // The sysadmin goal Fix it started on its issue, once one is; empty before.
  goal_id: string;
  // What automatic start does with it, as the planner decides: starts at the next pass, held with why, or none.
  auto_start: { state: "starts" | "held" | "none"; why: string };
  // The last sysadmin goal that ended without fixing it, which sent it back to filed.
  goal_ended: { id: string; status: string; at: string | null } | null;
  // Its fix while one is merged and followed (fix merged, verified, regressed): the merge, the deploy that holds it
  // (deploy_note says what it waits for, or what the deploy time rests on; assumed: no deploy could be seen, so the
  // merge time stands for it), and its verification. Null in any other state.
  fix: {
    sha: string;
    pr_url: string;
    merged_at: string | null;
    deploy_check: string;
    deployed_at: string | null;
    deploy_note: string;
    assumed: boolean;
    verified_at: string | null;
  } | null;
  // How many times it came back after a deployed fix (which keeps it from starting on its own), and when and how
  // often it last did.
  regressed: { count: number; at: string | null; seen: number };
  // Why it was filed again after a merged fix: it came back (regressed), or its deploy never passed (stale).
  refiled: "" | "regressed" | "stale";
  // What the tracker or the code host refused a fix's step with, or how the step went on without them.
  fix_error: string;
}

export interface HealthList {
  problems: HealthProblem[];
  // Problems quiet for over a week, kept for a sysadmin's choice (a kind, or a dismissal for good).
  quiet: HealthProblem[];
  // The repo the services' code is in, for a link to the line that logged a problem; empty while none is set.
  repo: string;
  suggestions: boolean;
  // What a problem's kind and a dismissal's time are picked from.
  kinds: string[];
  dismiss_for: string[];
  // How a suggested defect is filed: by its File issue button (ask), by the planner (automatic), or not at all
  // (off). off_because: the planner's one short sentence for the page, already plain words, naming what to set and
  // which settings to fix; empty while filing is on.
  filing: { mode: "ask" | "automatic" | "off"; off_because: string };
  // high: a filed high defect starts its fix on its own, unless its row's auto_start holds it. off otherwise.
  auto_start: "off" | "high";
  // The title of each task and goal a problem names, by its id, with a task's short name after its title: what the
  // page's search finds a problem by.
  titles: Record<string, string>;
  // Why summaries wait, and the configuration kind that lifts it; empty when none waits.
  summaries_wait: { why: string; config: string };
}

// What the work in a range cost on Muxxy, and what the same work would have cost on each other coding harness
// (GET /v1/costs/harnesses, costs/compare.py). Every amount is in dollars, and each daily list has one amount for
// each of `days`. Asked with source "model", Muxxy's amounts are its AI calls alone and the days run to the day
// asked for. Otherwise they add the cloud bill, and the days end at the last full day the bill covers (asked_to is
// the day asked for), and are empty when it does not reach the first day yet.
export interface HarnessCost {
  name: string;
  plan: string;
  model: string;
  seats: number;
  seat_month_usd: string;
  daily: number[];
  total: number;
  // Its total over Muxxy's, less one: 0.62 for 62% more. Null when Muxxy spent nothing.
  more: number | null;
}

export interface HarnessCompare {
  from: string;
  to: string;
  asked_to: string;
  days: string[];
  muxxy: { daily: number[]; total: number; ai: number; cloud: number };
  users: number;
  harnesses: HarnessCost[];
  cloud_connected: boolean;
  // The changes of the VM's size in these days, which the running total draws as lines.
  marks?: SizeMark[];
}

// One machine type on the Scale and cost page (GET /v1/costs/scale, costs/scale.py): its run slots, how many are for
// users, what Muxxy would cost on it, and how many user tasks would have waited at the week's busiest moment.
export interface ScaleSize {
  machine_type: string;
  vcpus: number;
  memory_gib: number;
  usd_per_hour: number;
  slots: number;
  user_slots: number;
  vm_per_day: number;
  per_day: number;
  per_month: number;
  // Null when no task's pull request merged in the days.
  per_task: number | null;
  waits: number;
  current: boolean;
}

// A size an admin asked the VM to run at with the Restart button (costs/restart.py). outcome is null while a deploy
// has yet to bring the VM there, then done, failed (every try spent), replaced or canceled.
export interface SizeAsk {
  asked_at: string;
  machine_type: string;
  asked_by: string;
  tries: number;
  settled_at: string | null;
  outcome: "done" | "failed" | "replaced" | "canceled" | null;
}

// What the Restart button's call did: the ask it recorded and whether GitHub started a deploy for it (why not, when
// it did not), or the open ask it canceled when the size asked for is the one the VM runs.
export interface SizeRestart {
  ask: SizeAsk | null;
  canceled: SizeAsk | null;
  started: boolean;
  why: string;
}

// The model behind the Scale and cost page, from the last 7 full days the bill covers: what they cost, everything but
// the VM as a daily average (other_per_day), the busiest moment, and each machine type, fewest slots first.
export interface Scale {
  from: string;
  to: string;
  cloud_connected: boolean;
  ai_usd: number;
  cloud_usd: number;
  compute_engine_usd: number;
  other_per_day: number;
  delivered: number | null;
  busiest: { at: string; tasks: number } | null;
  system_slots: number;
  current: { machine_type: string; slots: number | null } | null;
  region: string;
  // The newest ask in the days, and how many deploys may try one.
  ask: SizeAsk | null;
  max_tries: number;
  // The deploys of Muxxy's own repo on GitHub; "" when the repo is not known.
  deploys_url: string;
  sizes: ScaleSize[];
}

// The invite's words as the planner keeps them: the sysadmin's, or the ones Muxxy ships with.
export interface InviteWords {
  subject: string;
  body: string;
  shipped?: boolean;
  saved_by?: string | null;
  saved_at?: string | null;
  placeholders?: string[];
}

// The privacy policy or the terms of service, as the sysadmin writes it (planner/public_pages.py).
export interface PublicPage {
  name: string;
  title: string;
  path: string;
  body: string;
  shipped: boolean;
  saved_by: string | null;
  saved_at: string | null;
}

// One user as the sysadmin sees them: who they are and how much they use. Counts only, never their work.
export interface UserStats {
  email: string;
  role: string;
  status: string;
  invited_at: string | null;
  last_sign_in_at: string | null;
  goals: number;
  open_goals: number;
  tasks: number;
  running_tasks: number;
  spent_usd: string;
  key_providers: string[];
  github_login: string | null;
}

// Muxxy's own work on the problems it logged: the sysadmin goals, which count toward no user.
export type SystemStats = Pick<UserStats, "goals" | "open_goals" | "tasks" | "running_tasks" | "spent_usd">;

export interface UserStatsAnswer {
  users: UserStats[];
  // Absent from an older planner.
  system?: SystemStats;
  totals: { users: number; signed_in: number; open_goals: number; running_tasks: number; spent_usd: string };
  // How full the deployment is. sandboxes: the most it runs at once, null when it sets no limit.
  capacity?: { sandboxes_in_use: number; sandboxes: number | null; waiting_for_sandbox: number };
}

// The pages' answer with one page as a send answered it. Before the pages are read, one page makes no answer: they
// are read whole.
const withPage = (page: PublicPage, found: { pages: PublicPage[]; max_chars: number } | null) =>
  found && { ...found, pages: found.pages.map((p) => (p.name === page.name ? page : p)) };

// The admin feature's calls; src/api.ts spreads them into `api`.
export const adminApi = {
  // source "model": Muxxy's cost is its AI calls alone, and the days run to the day asked for.
  // What a span of days cost is added up when it is asked for, and no event changes days gone by.
  costsHarnesses: (span: { from: string; to: string; source?: "model" }) => read<HarnessCompare>("/v1/costs/harnesses" + query(span), { on: [] }),
  costsScale: () =>
    read<Scale>("/v1/costs/scale", { on: ["config"], every: { ms: 60_000, why: "so an ask's progress shows as the deploy brings the VM to it" } }),
  costsRestart: (machine_type: string) =>
    // The ask shows on the Scale and cost page, which is read again at the answer.
    send<SizeRestart>("/v1/costs/scale/restart", { method: "POST", body: JSON.stringify({ machine_type }) }, { changes: [{ kinds: ["config"] }] }),
  // A page of log entries: the newest, or with `page` the next older ones, read with the `start` the first page
  // answered and the same filters. `next` is the token for the next older page, null when none is left.
  // With the unit model-calls, `user` (an email) and `repo` keep only the model calls made for that user and in that repo.
  logs: (params: { unit?: string; severity?: string; minutes?: number; q?: string; start?: string; end?: string; page?: string; user?: string; repo?: string }) =>
    // The person pages and refreshes the log themselves: no event names a log line.
    read<LogPage>("/v1/admin/logs" + query(params), { on: [] }),
  // The newest page from `start`, read on a pace while the person follows the log, in view or not.
  logsFollowed: (params: { unit?: string; severity?: string; q?: string; start: string; end?: string; user?: string; repo?: string }) =>
    read<LogPage>("/v1/admin/logs" + query(params), { on: [], every: { ms: 5000, why: "no event names a log line, and Follow shows each as it is logged" }, always: true }),
  deploys: () =>
    read<{ version: string; commit: string | null; revision: string | null; project?: string | null; region?: string | null; zone?: string | null }>(
      "/v1/admin/deploys",
      { on: [] },
    ),
  // The console's users: list them, invite one, set a role, end one's access.
  users: () => read<ConsoleUser[]>("/v1/admin/users", { on: ["users"] }, (r: unknown) => listed<ConsoleUser>(r, "users")),
  // The email domains a user may be invited from: read them, or replace them (at least one). The send answers them
  // as they now stand, which the page shows at once.
  inviteDomains: () => read<string[]>("/v1/admin/invite-domains", { on: ["users"] }, (r: unknown) => listed(r, "domains")),
  setInviteDomains: (domains: string[]) =>
    send(
      "/v1/admin/invite-domains",
      { method: "PUT", body: JSON.stringify({ domains }) },
      { changes: [{ kinds: ["users"] }], shows: shows(adminApi.inviteDomains(), (saved: string[]) => saved) },
      (r: { domains: string[] }) => r.domains,
    ),
  inviteUser: (email: string, role: string) => send<ConsoleUser>("/v1/admin/users", { method: "POST", body: JSON.stringify({ email, role }) }, { changes: [{ kinds: ["users"] }] }),
  setUserRole: (email: string, role: string) =>
    send<ConsoleUser>(`/v1/admin/users/${encodeURIComponent(email)}`, { method: "PATCH", body: JSON.stringify({ role }) }, { changes: [{ kinds: ["users"] }] }),
  deprovisionUser: (email: string) => send<ConsoleUser>(`/v1/admin/users/${encodeURIComponent(email)}`, { method: "DELETE" }, { changes: [{ kinds: ["users"] }] }),
  // How much each user uses Muxxy, for the sysadmin.
  userStats: () => read<UserStatsAnswer>("/v1/sysadmin/users", { on: ["users", "account", "goal", "task", "spend"] }),
  // The invite email's words, and saving or resetting them.
  // Each send answers the words as they now stand, which the page shows at once.
  inviteEmail: () => read<InviteWords>("/v1/admin/invite-email", { on: ["users"] }),
  saveInviteEmail: (subject: string, body: string) =>
    send<InviteWords>("/v1/admin/invite-email", { method: "PUT", body: JSON.stringify({ subject, body }) }, { changes: [{ kinds: ["users"] }], shows: shows(adminApi.inviteEmail(), (words: InviteWords) => words) }),
  resetInviteEmail: () =>
    send<InviteWords>("/v1/admin/invite-email", { method: "DELETE" }, { changes: [{ kinds: ["users"] }], shows: shows(adminApi.inviteEmail(), (words: InviteWords) => words) }),
  // The privacy policy and the terms of service, and saving or resetting one.
  publicPages: () => read<{ pages: PublicPage[]; max_chars: number }>("/v1/admin/pages", { on: ["config"] }),
  // Each send answers the page as it now stands, which the page shows at once.
  savePublicPage: (name: string, body: string) =>
    send<PublicPage>(`/v1/admin/pages/${name}`, { method: "PUT", body: JSON.stringify({ body }) }, { changes: [{ kinds: ["config"] }], shows: shows(adminApi.publicPages(), withPage) }),
  resetPublicPage: (name: string) =>
    send<PublicPage>(`/v1/admin/pages/${name}`, { method: "DELETE" }, { changes: [{ kinds: ["config"] }], shows: shows(adminApi.publicPages(), withPage) }),
  // The page as a visitor would see it, for text not saved yet. It saves nothing and changes nothing, so the edge
  // may send it again after a restart, and no read shows its answer: the editor draws it as the sysadmin types.
  previewPublicPage: (name: string, body: string) =>
    send<{ html: string }>(`/v1/admin/pages/${name}/preview`, { method: "POST", body: JSON.stringify({ body }), headers: SAVES_NOTHING }, {}),
  // The page says how issues are filed and why System health is off, which a save of its settings changes.
  health: () => read<HealthList>("/v1/sysadmin/health", { on: ["health", "config"] }),
  // Which of the week's defects these lines for a high defect would make high, saving nothing.
  healthPreview: (lines: { per_day: number; spread: number; hours: number }) =>
    read<{ high: { signature: string; service: string; says: string; high_now: boolean }[]; defects: number; earlier?: number }>(
      `/v1/sysadmin/health-preview?per_day=${lines.per_day}&spread=${lines.spread}&hours=${lines.hours}`,
      { on: ["health"] },
    ),
  // Who System health's issues go to: the account picked, or the sysadmin's own, matched by email.
  healthAssignee: () => read<{ account: string; matched: boolean }>("/v1/sysadmin/health-assignee", { on: ["config"] }),
  // A change to a problem can change what needs the sysadmin, so each send names the needs too.
  dismissProblem: (signature: string, holdFor: string, reason: string) =>
    send<{ signature: string; state: string }>(`/v1/sysadmin/health/${encodeURIComponent(signature)}/dismiss`, { method: "POST", body: JSON.stringify({ for: holdFor, reason }) }, { changes: [{ kinds: ["health", "needs"] }] }),
  undismissProblem: (signature: string) =>
    send<{ signature: string }>(`/v1/sysadmin/health/${encodeURIComponent(signature)}/undismiss`, { method: "POST" }, { changes: [{ kinds: ["health", "needs"] }] }),
  // Files the problem as an issue, or links it to the open issue that already holds its signature. This settles
  // the need that asked for it.
  fileProblem: (signature: string) =>
    send<{ signature: string; state: string; ref: string; url: string; linked: boolean }>(`/v1/sysadmin/health/${encodeURIComponent(signature)}/file`, { method: "POST" }, { changes: [{ kinds: ["health", "needs"] }] }),
  // Starts a sysadmin goal on the filed problem's issue, which settles the need that asked for it.
  fixProblem: (signature: string) =>
    send<{ signature: string; state: string; goal_id: string }>(`/v1/sysadmin/health/${encodeURIComponent(signature)}/fix`, { method: "POST" }, { changes: [{ kinds: ["health", "goal", "needs"] }] }),
  // kind null gives the problem's kind back to the rules.
  setProblemKind: (signature: string, kind: string | null) =>
    send<{ signature: string; kind: string }>(`/v1/sysadmin/health/${encodeURIComponent(signature)}/kind`, { method: "PUT", body: JSON.stringify({ kind }) }, { changes: [{ kinds: ["health", "needs"] }] }),
  reviewers: (days: number) => read<{ since: string; until: string; reviewers: ReviewerRow[] }>("/v1/reviewers" + query({ days }), { on: ["task"] }),
  // The names of the checks on the newest commit of a repo's default branch: what its deploy check is picked from.
  repoChecks: (repo: string) => read<{ repo: string; checks: string[] }>(`/v1/repos/${repo}/checks`, { on: ["repo"] }),
  reposAvailable: () => read<{ repos: { name: string; private: boolean }[]; install_urls: string[]; as_person?: boolean }>("/v1/repos/available", { on: ["account", "repo"] }),
};
