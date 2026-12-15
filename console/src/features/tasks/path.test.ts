import { expect, test } from "vitest";
import type { MhEvent } from "../../api";
import { STEP_EVENTS, candidateName, linkLabel, mergeChecksTitle, onBaseToo, rows, span, steps, totals, withBaseFailures, withWait } from "./path";
import { leaks } from "../../said";

let n = 0;
let clock = Date.parse("2026-11-11T18:00:00Z");
// An event `after` seconds later than the one before it.
const ev = (event_type: string, payload: Record<string, unknown> = {}, after = 0, more: Partial<MhEvent> = {}): MhEvent => {
  clock += after * 1000;
  return { position: ++n, event_id: String(n), event_type, time_utc: new Date(clock).toISOString(), source: "", actor: null, run_id: null, task_id: "t", payload, ...more };
};
const run = (id: number, kind: string, tier: string, seconds: number, spent: string, decision = "finished", detail = ""): MhEvent[] => [
  ev("run_prompt", { kind, run_id: `t:run-${id}` }, 0, { run_id: `t:run-${id}` }),
  ev("run_finished", { turns: 10, usage: { usd: Number(spent) } }, seconds, { run_id: `t:run-${id}` }),
  ev("attempt_finished", { attempt: id, tier, candidate: "harness:pi-careful/claude:claude-opus-5-5", decision, detail, spent_usd: spent }, 1, { run_id: `t:run-${id}` }),
];
const START = () => [ev("task_created", { status: "queued" }), ev("task_admitted", {}, 3), ev("task_status_changed", { from: "queued", to: "running" })];
const OPENED = () => [ev("pull_request_opened", { pr_url: "https://github.com/o/r/pull/257", files: ["a", "b"] }, 5), ev("pull_request_checks", { state: "passed", failed: [] }, 240)];
const REVIEWED = (round: number, verdict: string, findings: number) => ev("pull_request_reviewed", { round, verdict, findings }, 2);

test("a task that merges on its first review is one row, from its wait to its merge", () => {
  const path = steps([
    ...START(), ...run(1, "task", "complex", 600, "3.50"), ...OPENED(), ...run(2, "review", "review", 50, "0.19"), REVIEWED(1, "clean", 0),
    ev("pull_request_merged", { pr_url: "https://github.com/o/r/pull/257", merge_sha: "44aad0dae9431d12" }, 5),
    ev("merge_checks", { state: "passed", failed: [] }, 400),
    ev("task_status_changed", { from: "running", to: "closed", reason: "merged" }),
  ]);
  expect(path.map((s) => s.title)).toEqual([
    "Queued", "Task run", "Pull request #257 opened", "Checks passed", "Review round 1", "Merged", "Merge commit's checks passed", "Closed",
  ]);
  expect(rows(path)).toHaveLength(1);
  expect(path[0].end).not.toBeNull();
  expect(path[1]).toMatchObject({ usd: 3.5, turns: 10, tone: "ok", candidate: "harness:pi-careful/claude:claude-opus-5-5" });
  expect(path[4]).toMatchObject({ verdict: "clean", tone: "ok", detail: "Clean", runId: "t:run-2" });
  expect(totals(path)).toMatchObject({ runs: 2, rounds: 1, usd: 3.69 });
});

test("each review that asks for changes sends the task back to a new row, with why", () => {
  const path = steps([
    ...START(), ...run(1, "task", "complex", 600, "3.50"), ...OPENED(), ...run(2, "review", "review", 50, "0.19"), REVIEWED(1, "changes", 3),
    ...run(3, "fix", "fix", 300, "1.12"), ev("pull_request_checks", { state: "passed", failed: [] }, 240), ...run(4, "review", "review", 50, "0.20"), REVIEWED(2, "changes", 1),
    ...run(5, "fix", "fix", 300, "1.00"),
  ]);
  const all = rows(path);
  expect(all.map((r) => r.steps.map((s) => s.title))).toEqual([
    ["Queued", "Task run", "Pull request #257 opened", "Checks passed", "Review round 1"],
    ["Fix run", "Checks passed", "Review round 2"],
    // The fix run is done and pushed: the code host is checking it.
    ["Fix run", "Waiting for the pull request's checks"],
  ]);
  expect(all.map((r) => r.back)).toEqual(["", "3 findings to fix", "1 finding to fix"]);
});

test("a hold for budget is a wait with its reason, how long it lasted, and what the operator answered", () => {
  const path = steps([
    ...START(), ...run(1, "task", "complex", 600, "3.50"), ...OPENED(), ...run(2, "review", "review", 50, "0.19"), REVIEWED(1, "changes", 2),
    ...run(3, "fix", "fix", 250, "1.96", "final", "ended ERROR (spend limit)"),
    ev("budget_hold", { reason: "fix run 4 needs about $1.96" }, 1),
    ev("budget_decision", { action: "raise", max_usd: "15" }, 3600, { actor: "pat@example.com" }),
    ...run(4, "fix", "fix", 600, "2.39"),
  ]);
  const hold = path.find((s) => s.title === "Waiting for more budget")!;
  expect(hold).toMatchObject({ kind: "wait", column: 0, detail: "fix run 4 needs about $1.96", notes: ["pat@example.com raised the spend limit to $15.00"] });
  expect(Date.parse(hold.end!) - Date.parse(hold.start)).toBe(3600_000);
  expect(path.find((s) => s.runId === "t:run-3")).toMatchObject({ tone: "bad", detail: "ended ERROR (spend limit)" });
  // The failed fix run, the hold and the next fix run: the hold starts a row of its own.
  expect(rows(path).map((r) => r.steps[0].title)).toEqual(["Queued", "Fix run", "Waiting for more budget"]);
});

test("a task the supervisor sends back for its merge shows where it was parked, for how long, and the return", () => {
  const path = steps([
    ...START(), ...run(1, "task", "complex", 600, "3.50"), ...OPENED(), ...run(2, "review", "review", 50, "0.19"), REVIEWED(1, "clean", 0),
    ev("task_status_changed", { from: "running", to: "ready", reason: "GitHub would not merge it" }, 5),
    ev("task_standing", { owner: "operator", ask: "Merge the pull request.", reason: "", situation: "ready" }, 60),
    ev("task_status_changed", { from: "ready", to: "queued", reason: "the supervisor asked for its merge (try 1 of 3)" }, 7200, { actor: "supervisor" }),
    ev("task_driven", { action: "merge", why: "its pull request conflicts with its base", drives: 1 }, 0, { actor: "supervisor" }),
    ev("task_status_changed", { from: "queued", to: "running" }, 3),
    ...run(3, "fix", "fix", 200, "0.47"),
    ev("task_status_changed", { from: "running", to: "review_unresolved", reason: "fix round 3 changed nothing" }, 1),
  ]);
  const parked = path.find((s) => s.title.startsWith("Ready to merge"))!;
  // The path draws no ask: who a step waits on is the standing's to say.
  expect(parked).toMatchObject({ kind: "parked", column: 4, notes: [] });
  expect(Date.parse(parked.end!) - Date.parse(parked.start)).toBe(7260_000);
  const all = rows(path);
  expect(all[1].steps.map((s) => s.title)).toEqual(["Sent back for its merge by the Task Manager", "Fix run", "Review unresolved"]);
  expect(all[1].steps[0].detail).toBe("its pull request conflicts with its base");
  expect(all[1].back).toBe("Sent back for its merge by the Task Manager");
  expect(path.at(-1)).toMatchObject({ title: "Review unresolved", end: null });
});

test("a task held by the scheduler and failed on its first run jumps from its run to its end", () => {
  const path = steps([
    ev("task_created", { status: "queued" }),
    ev("task_held", { reason: "repo area docs is held by t-1" }, 2),
    ev("task_held", { reason: "repo area docs is held by t-2" }, 300),
    ev("task_admitted", {}, 100),
    ev("task_status_changed", { from: "queued", to: "running" }),
    ev("run_prompt", { kind: "task" }, 1, { run_id: "t:run-1" }),
    ev("attempt_finished", { attempt: 1, tier: "complex", candidate: "harness:pi-careful/claude:claude-opus-5-5", decision: "final", detail: "run_harness failed", spent_usd: "0" }, 9, { run_id: "t:run-1" }),
    ev("task_status_changed", { from: "running", to: "failed", reason: "TaskFailed: run 1 ended for good" }),
  ]);
  expect(path.map((s) => [s.title, s.column, s.tone])).toEqual([["Waiting its turn", 0, "plain"], ["Task run", 1, "bad"], ["Failed", 4, "bad"]]);
  expect(path[0].detail).toBe("repo area docs is held by t-2");
  expect(Date.parse(path[0].end!) - Date.parse(path[0].start)).toBe(402_000);
  expect(rows(path)).toHaveLength(1);
});

test("a run recorded before prompts were is known by its tier, and an operator's words sit on the step they were said in", () => {
  const path = steps([
    ...START(),
    ev("operator_message", { text: "keep the old name", when: "next_turn" }, 30, { actor: "pat@example.com" }),
    ev("attempt_finished", { attempt: 1, tier: "complex", candidate: "c", decision: "next_candidate", detail: "ended ERROR", spent_usd: "1" }, 60, { run_id: "t:run-1" }),
    ev("attempt_finished", { attempt: 2, tier: "complex", candidate: "d", decision: "finished", spent_usd: "2" }, 60, { run_id: "t:run-2" }),
    ev("attempt_finished", { attempt: 3, tier: "review", candidate: "e", decision: "finished", spent_usd: "0.2" }, 60, { run_id: "t:run-3" }),
  ]);
  expect(path.map((s) => [s.title, s.column])).toEqual([["Queued", 0], ["Task run", 1], ["Task run", 1], ["Review", 3]]);
  expect(path[0].notes).toEqual(["pat@example.com: keep the old name"]);
  expect(path[1].detail).toBe("ended ERROR. The next model takes over");
  // Two candidates' runs share the Run stage of one row.
  expect(rows(path)).toHaveLength(1);
});

test("a run its goal's pause stopped is no failure: it says the next run goes on from its work", () => {
  const path = steps([...START(), ...run(1, "task", "complex", 60, "0.40", "paused", "ended FINISHED (stopped_by_operator): its goal was paused")]);
  expect(path[1]).toMatchObject({ title: "Task run", tone: "plain", usd: 0.4 });
  expect(path[1].detail).toBe("Its goal paused, so it stopped after its turn. The next run goes on from its work");
});

test("lengths of time and candidates read short", () => {
  expect([4_000, 372_000, 3_720_000, 183_600_000].map(span)).toEqual(["4s", "6m 12s", "1h 2m", "2d 3h"]);
  expect(candidateName("harness:pi-careful/claude:claude-opus-5-5")).toBe("pi-careful · claude-opus-5-5");
  expect(candidateName("someone")).toBe("someone");
});

test("a task waiting for the code host's checks says so, after its pull request opens and after each fix run", () => {
  const opened = [
    ev("task_created", { status: "queued" }),
    ev("task_admitted", {}, 5),
    ...run(1, "task", "standard", 60, "0.05"),
    ev("pull_request_opened", { pr_url: "https://github.com/o/r/pull/9", files: ["a"] }, 4),
  ];
  const waiting = steps(opened).at(-1)!;
  expect([waiting.title, waiting.kind, waiting.end]).toEqual(["Waiting for the pull request's checks", "checks", null]);
  expect(waiting.url).toBe("https://github.com/o/r/pull/9/checks");
  // A first run that has just finished has no pull request yet: it is being published, not checked.
  expect(steps(opened.slice(0, -1)).at(-1)!.kind).toBe("run");

  const reviewed = [
    ...opened,
    ev("pull_request_checks", { state: "passed", failed: [] }, 300),
    ...run(2, "review", "review", 30, "0.1"),
    ev("pull_request_reviewed", { round: 1, verdict: "changes", findings: 1 }, 1),
  ];
  expect(steps(reviewed).at(-1)!.kind).toBe("review");
  const fixed = [...reviewed, ...run(3, "fix", "fix", 90, "0.1")];
  expect(steps(fixed).at(-1)!.title).toBe("Waiting for the pull request's checks");
  expect(steps([...fixed, ev("pull_request_checks", { state: "passed", failed: [] }, 300)]).at(-1)!.title).toBe("Checks passed");

  const merged = [...fixed, ev("pull_request_merged", { pr_url: "https://github.com/o/r/pull/9", merge_sha: "58e544902fca" }, 400)];
  expect(steps(merged).at(-1)!.title).toBe("Waiting for the merge commit's checks");
  const closed = [...merged, ev("task_status_changed", { from: "running", to: "closed", reason: "merged" }, 300)];
  expect(steps(closed).at(-1)!.kind).toBe("end");
});

test("a check that fails on the default branch too is named beside the pass, apart from the change's own failures", () => {
  const path = steps([
    ...START(), ...run(1, "task", "standard", 60, "0.05"),
    ev("pull_request_opened", { pr_url: "https://github.com/o/r/pull/9", files: ["a"] }, 4),
    ev("pull_request_checks", { state: "failed", failed: ["tests"], inherited: ["lint"] }, 300),
    ...run(2, "fix", "fix", 60, "0.05"),
    ev("pull_request_checks", { state: "passed", failed: [], inherited: ["lint"] }, 300),
    ...run(3, "review", "review", 30, "0.1"), REVIEWED(1, "clean", 0),
    ev("pull_request_merged", { pr_url: "https://github.com/o/r/pull/9", merge_sha: "58e544902fca" }, 5),
    ev("merge_checks", { merge_sha: "58e544902fca", state: "passed", failed: [], inherited: ["lint", "e2e"] }, 420),
  ]);
  const checks = path.filter((s) => s.kind === "checks" || s.kind === "merge_checks").map((s) => [s.title, s.detail, s.tone]);
  expect(checks).toEqual([
    ["Checks failed", "tests. lint fails on the default branch too", "bad"],
    ["Checks passed", "lint fails on the default branch too", "ok"],
    ["Merge commit's checks passed", "lint and e2e fail on the default branch too", "ok"],
  ]);
  expect(withBaseFailures("", undefined)).toBe("");
  expect(withBaseFailures("tests", [])).toBe("tests");
  expect(onBaseToo(["a", "b", "c"])).toBe("a, b and c fail on the default branch too");
});

test("the time a task waits for the code host's checks counts as waiting, and is said apart", () => {
  const path = steps([
    ev("task_created", { status: "queued" }),
    ev("task_admitted", {}, 5),
    ...run(1, "task", "standard", 60, "0.05"),
    ev("pull_request_opened", { pr_url: "https://github.com/o/r/pull/9", files: ["a"] }, 4),
    ev("pull_request_checks", { state: "passed", failed: [] }, 300),
    ...run(2, "review", "review", 30, "0.1"),
    ev("pull_request_reviewed", { round: 1, verdict: "clean", findings: 0 }, 1),
    ev("pull_request_merged", { pr_url: "https://github.com/o/r/pull/9", merge_sha: "58e544902fca" }, 5),
    ev("merge_checks", { state: "passed", failed: [] }, 420),
    ev("task_status_changed", { from: "running", to: "closed", reason: "merged" }, 1),
  ]);
  const sum = totals(path);
  expect(sum.checks).toBe((300 + 420) * 1000);
  // Queued for 5 seconds, then the two waits for checks.
  expect(sum.waited).toBe((5 + 300 + 420) * 1000);
  expect(sum.waited).toBeLessThan(sum.elapsed);
  expect(sum.worked).toBe(sum.elapsed - sum.waited);

  // A wait for checks still going counts up to now.
  const going = steps([ev("task_created", { status: "queued" }), ev("task_admitted", {}, 5), ...run(3, "task", "standard", 60, "0.05"), ev("pull_request_opened", { pr_url: "https://github.com/o/r/pull/9" }, 4)]);
  const opened = Date.parse(going.at(-1)!.start);
  expect(totals(going, opened + 90_000).checks).toBe(90_000);
});

test("after the merge, the timeline says the release the change shipped in, with its link, after the merge's checks", () => {
  expect(STEP_EVENTS).toContain("shipped_version");
  const url = "https://github.com/o/r/releases/tag/v1.20.5";
  const path = steps([
    ...START(), ...run(1, "task", "complex", 600, "3.50"), ...OPENED(), ...run(2, "review", "review", 50, "0.19"), REVIEWED(1, "clean", 0),
    // The merge commit's message names the Muxxy that did the work: never the version the change shipped in.
    ev("pull_request_merged", { pr_url: "https://github.com/o/r/pull/257", merge_sha: "44aad0dae943", message: "Meta-Harness-Version: 1.99.0" }, 5),
    ev("merge_checks", { merge_sha: "44aad0dae943", state: "passed", failed: [] }, 400),
    ev("task_status_changed", { from: "running", to: "closed", reason: "merged" }),
    // The release comes out after the task closed.
    ev("shipped_version", { merge_sha: "44aad0dae943", version: "v1.20.5", url, release_sha: "44aad0dae943" }, 900),
  ]);
  expect(path.map((s) => s.title).slice(-3)).toEqual(["Merge commit's checks passed", "Shipped in v1.20.5", "Closed"]);
  const shippedStep = path.find((s) => s.kind === "shipped")!;
  expect(shippedStep).toMatchObject({ column: 4, tone: "ok", url });
  expect(linkLabel(shippedStep)).toBe("Open its release");
  expect(rows(path)).toHaveLength(1);
  expect(path.some((s) => s.title.includes("1.99.0"))).toBe(false);

  // With no release recorded, the timeline stays as it was.
  const none = steps([
    ...START(), ev("pull_request_merged", { pr_url: "https://github.com/o/r/pull/257", merge_sha: "44aad0dae943" }, 5),
    ev("merge_checks", { merge_sha: "44aad0dae943", state: "passed", failed: [] }, 400),
    ev("task_status_changed", { from: "running", to: "closed", reason: "merged" }),
  ]);
  expect(none.some((s) => s.kind === "shipped")).toBe(false);
});

test("a hold and a cancel that repeat with the same reason show once, counted", () => {
  const again: MhEvent[] = [];
  for (let i = 0; i < 5; i++) {
    again.push(ev("task_held", { reason: "goal g-1 is canceled" }, 240, { actor: "service" }));
    again.push(ev("task_status_changed", { from: "queued", to: "canceled", reason: "its goal was canceled" }, 1, { actor: "service" }));
    if (i < 4) again.push(ev("task_status_changed", { from: "canceled", to: "queued" }, 1));
  }
  const path = steps([ev("task_created", { status: "queued" }), ...again]);
  const held = path.filter((s) => s.title === "Waiting its turn");
  expect(held).toHaveLength(1);
  expect(held[0].times).toBe(5);
  expect(path.filter((s) => s.title === "Canceled")).toHaveLength(1);
});

test("a repeat inside a repeating cycle keeps every count", () => {
  const hold = (reason: string) => ev("task_held", { reason }, 60, { actor: "service" });
  const cancel = (reason: string) => ev("task_status_changed", { from: "queued", to: "canceled", reason }, 60, { actor: "service" });
  const requeue = () => ev("task_status_changed", { from: "canceled", to: "queued" }, 60);
  // Hold and cancel twice, then a different hold and cancel; all of that twice over.
  const round = () => [hold("a"), cancel("a"), requeue(), hold("a"), cancel("a"), requeue(), hold("b"), ev("task_admitted", {}, 60)];
  const path = steps([ev("task_created", { status: "queued" }), ...round(), ...round()]);
  const held = path.filter((s) => s.title === "Waiting its turn" && s.detail === "a");
  expect(held).toHaveLength(1);
  expect(held[0].times).toBe(4);
});

test("the page reads the supervisor's remedies with the rest of a task's steps", () => {
  expect(STEP_EVENTS).toContain("remedy_applied");
});

test("a task made blocked waits as Blocked, is Queued once what it waited on is done, and shows what unstuck it", () => {
  const path = steps([
    ev("task_created", { status: "blocked" }),
    ev("task_status_changed", { from: "blocked", to: "queued", reason: "every issue it depends on is closed" }, 3600),
    ev("task_unblocked", { ref: "jira:VL-1" }, 3600),
    ev("task_admitted", {}, 3700),
    ev("task_status_changed", { from: "queued", to: "running" }, 3700),
    ev("task_status_changed", { from: "running", to: "failed", reason: "TaskFailed: pi changed nothing" }, 4000),
    ev("task_driven", { action: "retry", why: "the task failed on its own account" }, 4300),
    ev("remedy_applied", { remedy: "retry_stronger", try: 1, of: 1, did: "ran it again on the complex tier, with a stronger model", next: "if it fails again, I will ask you what to do" }, 4300),
  ]);
  expect(path.filter((s) => s.column === 0).map((s) => s.title)).toEqual(["Blocked", "Queued", "Sent back for its retry by the Task Manager"]);
  expect(path.at(-1)!.notes).toContain("Unstuck: ran it again on the complex tier, with a stronger model (try 1 of 1). Next: if it fails again, I will ask you what to do");
});

test("a fix run asked to resolve a conflict is named for that, and any other fix run stays a fix run", () => {
  const asks = "--- requested ---\nThe branch conflicts with origin/main. The meta-harness has merged origin/main into it in /workspace";
  const path = steps([
    ev("run_prompt", { kind: "fix", run_id: "t:run-8", prompt: asks }, 0, { run_id: "t:run-8" }),
    ev("attempt_finished", { tier: "fix", decision: "finished", candidate: "harness:pi/a:b" }, 60, { run_id: "t:run-8" }),
    ev("run_prompt", { kind: "fix", run_id: "t:run-9", prompt: "--- requested ---\nFindings:\n- app.py line 3: Off by one." }, 5, { run_id: "t:run-9" }),
  ]);

  expect(path.map((s) => s.title)).toEqual(["Resolving the merge conflict", "Fix run"]);
});


test("a merge commit's checks say the change is live, or that the deploy failed, for a repo that names its deploy check", () => {
  expect(mergeChecksTitle({ state: "passed", failed: [] })).toBe("Merge commit's checks passed");
  expect(mergeChecksTitle({ state: "passed", failed: [], deploy_check: "deploy", live: true })).toBe("Live");
  expect(mergeChecksTitle({ state: "failed", failed: ["deploy"], deploy_check: "deploy", live: false })).toBe("The deploy failed");
  // A deploy that stopped before it finished is no failed one: the base's repair has it (merge_checks v2's stopped).
  expect(mergeChecksTitle({ state: "passed", failed: [], deploy_check: "deploy", live: false, stopped: [{ name: "deploy", stop: "time_limit" }] })).toBe("The deploy stopped");
  // Another check failed, and the deploy's own word is not known: said as the checks' state.
  expect(mergeChecksTitle({ state: "failed", failed: ["tests"], deploy_check: "deploy" })).toBe("Merge commit's checks failed");
});

test("a security review is its own step, and a pull request's round goes to its own review", () => {
  const path = steps([
    ev("run_prompt", { kind: "review", template: "security-v1" }, 0, { run_id: "t:run-2" }),
    ev("security_reviewed", { passed: false, findings: 1, summary: "It leaks." }, 5, { run_id: "t:run-2" }),
    ev("attempt_finished", { tier: "review", candidate: "harness:pi/b:m", decision: "finished", attempt: 2 }, 1, { run_id: "t:run-2" }),
    ...run(3, "review", "review", 50, "0.19"),
    REVIEWED(1, "clean", 0),
  ]);
  expect(path.map((s) => [s.title, s.kind, s.detail])).toEqual([
    ["Security review", "run", "1 problem to fix"],
    ["Review round 1", "review", "Clean"],
  ]);
});

test("a failed try that Muxxy ran again is an earlier try, and only the last end is the outcome", () => {
  const path = steps([
    ...START(), ...run(1, "task", "complex", 60, "0.50"),
    ev("task_status_changed", { from: "running", to: "failed", reason: "run 1 finished, but pi changed nothing" }, 5),
    ev("task_retried", { action: "retry" }, 50, { actor: "supervisor" }),
    ev("task_status_changed", { from: "failed", to: "queued" }),
    ev("task_status_changed", { from: "queued", to: "running" }, 5),
    ...run(2, "task", "complex", 60, "0.90"), ...OPENED(),
  ]);
  const ends = path.filter((s) => s.kind === "end");
  expect(ends).toHaveLength(1);
  expect(ends[0]).toMatchObject({ title: "Earlier try failed", tone: "warn", detail: "run 1 finished, but pi changed nothing. Muxxy ran it again." });
  expect(path.some((s) => s.title === "Failed")).toBe(false);
});

test("a task that fails for good shows the v4 cause and next step", () => {
  const path = steps([...START(), ...run(1, "task", "complex", 60, "0.50"), ev("task_status_changed", {
    from: "running", to: "failed", reason: "old reason", cause: "The task's run changed no files.", next: "Say in the issue what to change, with the file when you know it, then retry it.",
  }, 5)]);
  expect(path.at(-1)).toMatchObject({ title: "Failed", tone: "bad", detail: "The task's run changed no files. Say in the issue what to change, with the file when you know it, then retry it." });
});

test("an earlier try keeps its cause and names the later tier when the events provide it", () => {
  const path = steps([
    ...START(), ...run(1, "task", "standard", 60, "0.50"),
    ev("task_status_changed", { from: "running", to: "failed", reason: "old reason", cause: "The task's run changed no files.", next: "Say in the issue what to change, with the file when you know it, then retry it." }, 5),
    ev("task_retried", { action: "retry" }, 50, { actor: "supervisor" }),
    ev("task_status_changed", { from: "failed", to: "queued" }),
    ev("task_status_changed", { from: "queued", to: "running" }, 5),
    ...run(2, "task", "complex", 60, "0.90"),
  ]);
  expect(path.find((s) => s.title === "Earlier try failed")).toMatchObject({
    detail: "The task's run changed no files. Muxxy ran it again on the complex tier.",
  });
});

test("a pre-v4 failed event still shows its reason", () => {
  const path = steps([...START(), ...run(1, "task", "complex", 60, "0.50"), ev("task_status_changed", { from: "running", to: "failed", reason: "old reason" }, 5)]);
  expect(path.at(-1)).toMatchObject({ title: "Failed", tone: "bad", detail: "old reason" });
});

test("a step never shows what was written for the log: the words are plain, and the log's text is kept for Details", () => {
  const raw =
    'review round 1 by harness:pi-review/claude:claude-opus-5-5 raised only follow-ups, which do not hold the merge, at fd067be49bbb; GitHub would not merge it: GitHub PUT /repos/o/r/pulls/903/merge answered 405: {"message":"5 of 5 required status checks are expected."} (mergeable_state blocked)';
  const path = steps([
    ev("pull_request_opened", { pr_url: "https://github.com/o/r/pull/903", files: ["a.py"] }, 10),
    ev("pull_request_checks", { state: "none", failed: [] }, 20),
    ev("task_status_changed", { from: "running", to: "ready", reason: raw }, 30),
  ]);
  const parked = path.at(-1)!;
  expect(parked.title).toBe("Ready to merge pull request #903");
  expect(parked.detail).toBe("GitHub hasn't run this pull request's required checks yet, so it can't merge. Muxxy starts them again once GitHub Actions is running");
  expect(parked.raw).toBe(raw);
  expect(path.map((s) => s.title)).toContain("Checks haven't started");
  for (const step of path) expect(leaks(`${step.title} ${step.detail} ${step.notes.join(" ")}`)).toEqual([]);
});

test("a wait on an outside system is its own step, named for the system, from the Task Manager's first word of it until the next", () => {
  const path = steps([
    ev("pull_request_opened", { pr_url: "https://github.com/o/r/pull/903", files: ["a.py"] }, 10),
    ev("task_standing", { owner: "outside", situation: "waits_on_outside", reason: "x", system: "github_actions", system_name: "GitHub Actions" }, 20),
    ev("task_standing", { owner: "outside", situation: "waits_on_outside", reason: "x", system: "github_actions", system_name: "GitHub Actions" }, 30),
    ev("task_standing", { owner: "supervisor", situation: "checks_missing", reason: "y" }, 90),
  ]);
  const waits = path.filter((s) => s.kind === "outside");
  expect(waits).toHaveLength(1);
  expect(waits[0]).toMatchObject({ title: "Waiting on GitHub Actions", detail: "Nothing needed from you", tone: "plain", column: 2 });
  expect(Date.parse(waits[0].end!) - Date.parse(waits[0].start)).toBe(120_000);
});

test("an outside wait from a system the page no longer knows still says it waited on a service", () => {
  const path = steps([ev("task_standing", { owner: "outside", situation: "waits_on_outside", reason: "x", system: "github_actions" }, 10)]);
  expect(path.at(-1)!.title).toBe("Waiting on an outside service");
});

test("bringing the base into a reviewed pull request is a step that says whether its review stands", () => {
  const again = "Muxxy merged the latest main into #1018, and main had changed lines next to the pull request's own changes in said.py. Its checks and a new review run.";
  const path = steps([
    REVIEWED(1, "clean", 0),
    ev("base_brought_in", { base: "main", pr_url: "https://github.com/o/r/pull/1018", head_sha: "abc", review_stands: false, moved: ["said.py"], said: { text: again, raw: "", kind: "base_in_review_again" } }, 3),
    REVIEWED(2, "clean", 0),
  ]);
  const brought = path.find((s) => s.title === "Updated with main");
  expect(brought?.detail).toBe(again);
  expect(STEP_EVENTS).toContain("base_brought_in");
});

test("a task's open wait says what the task read says now, and a step that ended keeps its own words", () => {
  // Made blocked, and its goal paused since: the wait began as Blocked and is Paused now.
  const blocked = steps([ev("task_created", { status: "blocked" })]);
  expect(blocked.at(-1)?.title).toBe("Blocked");
  const now = withWait(blocked, { title: "Paused", detail: "Its goal is paused." });
  expect([now.at(-1)?.title, now.at(-1)?.detail]).toEqual(["Paused", "Its goal is paused."]);
  // A task that is running has no open wait to reword.
  const running = steps(START());
  expect(withWait(running, { title: "Paused", detail: "" })).toEqual(running);
  expect(withWait(blocked, null)).toEqual(blocked);
});

test("a task parked at its pull request says its standing's sentence, and keeps its own once it has ended", () => {
  // VL-15336: the card said "press Merge" for 2 hours 40 minutes while Muxxy held the merge for off hours and
  // the pull request conflicted with main.
  const pull = "https://github.com/acme/app/pull/1153";
  const parked = steps([...START(), ev("pull_request_opened", { pr_url: pull, files: ["a"] }, 5), ev("task_status_changed", { from: "running", to: "ready", reason: "Its goal leaves merging to you, so press Merge on the task's page." })]);
  expect([parked.at(-1)?.kind, parked.at(-1)?.title]).toEqual(["parked", "Ready to merge pull request #1153"]);
  const waits = { title: "Ready", detail: "", parked: "Muxxy merges pull request #1153 at 7 PM Chicago time." };
  const now = withWait(parked, waits);
  expect([now.at(-1)?.title, now.at(-1)?.detail]).toEqual(["Ready to merge pull request #1153", waits.parked]);
  // With no standing to say, the card keeps the words its run ended with.
  expect(withWait(parked, { title: "Ready", detail: "" })).toEqual(parked);
});

test("a planning task's steps show its run's work and the planner's after it, with the count of tasks sized", () => {
  // VL-15422: the page showed Queued, Task run and Closed while the run drafted 22 tasks and Muxxy sized them.
  const R = { run_id: "t:run-1" };
  const drafted = (id: string, title: string) => ev("issue_drafted", { draft_id: id, title, repo: "o/web", depends_on: [] }, 20, R);
  const sized = (id: string, size: string) => ev("issue_sized", { ref: `draft:g-1:${id}`, goal_id: "g-1", size, usd_cost: "0.001" }, 25, { actor: "planner" });
  const path = steps([
    ...START(),
    ev("run_prompt", { kind: "task", run_id: "t:run-1" }, 0, R),
    ev("tool_call", { tool: "read", tool_call_id: "1" }, 5, R),
    ev("tool_call", { tool: "grep", tool_call_id: "2" }, 5, R),
    ev("tool_call", { tool: "read", tool_call_id: "3" }, 5, R),
    drafted("store", "Store the exports"), drafted("api", "Serve the exports"),
    ev("plan_summarized", { summary: "Two tasks reach it.", gaps: ["No UI"] }, 10, R),
    ev("run_finished", { turns: 9, usage: { usd: 0.5 } }, 5, R),
    ev("task_status_changed", { from: "running", to: "closed" }, 1),
    sized("store", "small"),
  ]);
  expect(path.map((s) => s.title)).toEqual([
    "Queued", "Task run", "Read the repository", "Drafted a task", "Drafted a task", "Wrote the summary and gaps", "Closed", "Sizing the tasks",
  ]);
  expect(path[2].detail).toBe("2 files read, 1 search");
  expect(path[3].detail).toBe("Store the exports");
  expect(path.at(-1)).toMatchObject({ detail: "1 of 2 tasks sized", end: null, kind: "planning" });
  expect(rows(path)).toHaveLength(1);

  const done = steps([
    ...START(),
    ev("run_prompt", { kind: "task", run_id: "t:run-1" }, 0, R),
    drafted("store", "Store the exports"), drafted("api", "Serve the exports"),
    ev("task_status_changed", { from: "running", to: "closed" }, 1),
    sized("store", "small"), sized("api", "large"),
    ev("writing_checked", { kind: "issue", texts: 3, rewritten: 2, usd_cost: "0.002" }, 30, { actor: "planner" }),
    ev("plan_saved", { goal_id: "g-1", version: 1, source: "planned", drafts: 2, invalid: [] }, 1, { actor: "planner" }),
  ]);
  const after = done.slice(done.findIndex((s) => s.title === "Closed") + 1);
  expect(after.map((s) => [s.title, s.detail])).toEqual([
    ["Sizing the tasks", "2 of 2 tasks sized, 1 too large"],
    ["Writing pass", expect.any(String)],
    ["Plan saved as version 1", "2 tasks"],
  ]);
  expect(after.every((s) => s.end)).toBe(true);
  expect(after[2].url).toBe("/goals/g-1?tab=plan");
  expect(linkLabel(after[2])).toBe("Open the plan");
});

test("while a planning run drafts, its run stays open under its own steps, and what happens to it is noted on the run", () => {
  const R = { run_id: "t:run-2" };
  const path = steps([
    ...START(),
    ev("run_prompt", { kind: "task", run_id: "t:run-2" }, 0, R),
    ev("issue_drafted", { draft_id: "store", title: "Store the exports", repo: "o/web" }, 20, R),
    ev("task_cancel_requested", { reason: "wrong goal" }, 5, { actor: "dave" }),
  ]);
  const run = path.find((s) => s.runId === "t:run-2")!;
  expect(run.end).toBeNull();
  expect(run.notes).toEqual(["Cancel requested by dave: wrong goal"]);
  expect(path.at(-1)).toMatchObject({ title: "Drafted a task", notes: [] });
  // The path's clock runs on while the run does.
  expect(totals(path, clock + 60_000).elapsed).toBeGreaterThan(totals(path, clock).elapsed);
});

test("a run's sizing counts only the tasks it drafted, each once", () => {
  const R = { run_id: "t:run-3" };
  const path = steps([
    ...START(),
    ev("run_prompt", { kind: "task", run_id: "t:run-3" }, 0, R),
    ev("issue_drafted", { draft_id: "api", title: "Serve the exports", repo: "o/web" }, 20, R),
    ev("issue_drafted", { draft_id: "ui", title: "Show the exports", repo: "o/web" }, 20, R),
    ev("task_status_changed", { from: "running", to: "closed" }, 1),
    // A task kept from the version it revised, sized again after a restart: not this run's.
    ev("issue_sized", { ref: "draft:g-1:store", size: "large", usd_cost: "0.001" }, 5, { actor: "planner" }),
    ev("issue_sized", { ref: "draft:g-1:api", size: "large", usd_cost: "0.001" }, 5, { actor: "planner" }),
    ev("issue_sized", { ref: "draft:g-1:api", size: "large", usd_cost: "0.001" }, 5, { actor: "planner" }),
  ]);
  expect(path.at(-1)).toMatchObject({ title: "Sizing the tasks", detail: "1 of 2 tasks sized, 1 too large", end: null });
});

// --- What happened to a check, in the server's words (VL-16183) ---

const PR = "https://github.com/o/r/pull/257";
const LIMIT = "The job has exceeded the maximum execution time of 10m0s";
const WEB_STOP = { name: "Console web app", stop: "time_limit", reason: LIMIT, limit_seconds: 600, usual_seconds: null, step: "Run tests", started: true };
// The wait's start of a stopped check (run_service/activities.py _record_start), in the words of its said.py kind.
const STARTED = (more: Partial<MhEvent> = {}) => ev("remedy_applied", {
  situation: "checks_stopped", remedy: "start_checks", try: 1, of: 1, outcome: "started",
  because: "Console web app stopped at its 10-minute time limit", did: "Muxxy started it again",
  next: "If a check stops again, Muxxy tells you, or sends a fix run when the change makes it run too long", checks: ["Console web app"],
}, 600, more);
// What the server says when a stopped check ends the review loop (said.py check_limit_unknown), at every voice.
const STOP_SAID = "Console web app stopped twice at its 10-minute time limit, in the step \"Run tests\", and Muxxy has no usual time to judge the limit by. Retry the task to start the check again and go on to its review, or cancel it.";
const said = (text: string, kind: string) => ({ text, raw: "", kind, wordings: { "casual.low": text, "balanced.medium": text } });
const STOPPED_END = (summary: string | null = "A check stopped at its time limit") => [
  ev("pull_request_checks", { head_sha: "c5", state: "stopped", failed: [], cause: "check_limit_unknown", stopped: [WEB_STOP] }, 600),
  ev("task_status_changed", { from: "running", to: "review_unresolved", reason: "console web app stopped twice at its 10-minute time limit", reason_kind: "check_limit_unknown", said: said(STOP_SAID, "check_limit_unknown"), cause: null, next: null, summary }),
];

test("a check Muxxy started again is a step of its own, where it stopped, in the server's words, and the path waits for it", () => {
  const path = steps([...START(), ...run(1, "task", "complex", 600, "3.50"), ev("pull_request_opened", { pr_url: PR, files: ["a"] }, 5), STARTED()]);
  const started = path.find((s) => s.title === "Checks started again")!;
  expect(started).toMatchObject({ kind: "checks", column: 2, tone: "plain", detail: "Console web app stopped at its 10-minute time limit. Muxxy started it again.", url: `${PR}/checks` });
  expect(started.more).toEqual(["If a check stops again, Muxxy tells you, or sends a fix run when the change makes it run too long."]);
  expect(path.at(-1)).toMatchObject({ title: "Waiting for the pull request's checks", end: null });
  // Then they pass, and the review goes on.
  const passed = steps([...START(), ...run(1, "task", "complex", 600, "3.50"), ev("pull_request_opened", { pr_url: PR, files: ["a"] }, 5), STARTED(), ev("pull_request_checks", { state: "passed", failed: [] }, 300)]);
  expect(passed.map((s) => s.title).slice(-3)).toEqual(["Pull request #257 opened", "Checks started again", "Checks passed"]);
  expect(passed.flatMap((s) => s.notes)).toEqual([]);
});

test("a run of checks again from before its words came from a kind still reads as a step, its commit left out", () => {
  const old = ev("remedy_applied", { situation: "checks_failed", remedy: "rerun_checks", try: 1, of: 1, outcome: "started", because: "tests, lint failed on 1a2b3c4", did: "re-ran the failed jobs of tests, lint, in case they failed by chance", next: "if they fail again, a fix run takes them on" }, 30);
  const [step] = steps([old]);
  expect(step).toMatchObject({ kind: "checks", title: "Checks started again", tone: "plain" });
  expect(step.detail).not.toContain("1a2b3c4");
  expect(step.detail).toContain("Re-ran the failed jobs of tests, lint, in case they failed by chance");
});

test("the Task Manager's own remedies stay a note of what it did, its restart of checks that never started too", () => {
  const path = steps([...START(), ...run(1, "task", "complex", 600, "3.50"), ev("pull_request_opened", { pr_url: PR, files: ["a"] }, 5),
    ev("remedy_applied", { situation: "checks_missing", remedy: "restart_checks", try: 1, of: 1, outcome: "started", because: "its checks never started", did: "closed and reopened its pull request", next: "its checks start from nothing" }, 60, { actor: "supervisor" })]);
  expect(path.some((s) => s.title === "Checks started again")).toBe(false);
  expect(path.flatMap((s) => s.notes)).toEqual(["Unstuck: closed and reopened its pull request (try 1 of 1). Next: its checks start from nothing"]);
});

test("a stop that ends the task is one step, titled from its cause, saying the server's sentence once and in the plain tone", () => {
  const path = steps([...START(), ...run(1, "task", "complex", 600, "3.50"), ev("pull_request_opened", { pr_url: PR, files: ["a"] }, 5), STARTED(), ...STOPPED_END()]);
  expect(path.map((s) => s.title).slice(-3)).toEqual(["Pull request #257 opened", "Checks started again", "A check stopped at its time limit"]);
  const stop = path.at(-1)!;
  expect(stop).toMatchObject({ kind: "parked", column: 2, tone: "plain", end: null, detail: STOP_SAID });
  expect(path.filter((s) => s.detail.includes("has no usual time"))).toHaveLength(1);
  expect(path.some((s) => s.title === "Review unresolved" || s.tone === "bad")).toBe(false);
  // While it is the newest step, it says what the Task Manager's standing says now.
  expect(withWait(path, { title: "", detail: "", parked: "Muxxy waits for o/r#9, which raises the limit, then runs the check again." }).at(-1)?.detail)
    .toBe("Muxxy waits for o/r#9, which raises the limit, then runs the check again.");
  // A status from before it carried a title (v4) is titled by the state of the checks.
  expect(steps([...START(), ...STOPPED_END(null)]).at(-1)).toMatchObject({ title: "Checks stopped", tone: "plain", detail: STOP_SAID });
});

test("a stopped check's step names its checks, and one whose status the path never saw stays a checks step", () => {
  const [step] = steps([ev("pull_request_checks", { head_sha: "c5", state: "stopped", failed: [], cause: "check_stopped", stopped: [WEB_STOP] })]);
  expect(step).toMatchObject({ kind: "checks", title: "Checks stopped", tone: "plain", detail: "Console web app" });
});

test("a review loop that stopped with no review's findings is titled from its cause, and one with findings as Review unresolved", () => {
  const spend = () => ev("task_status_changed", { from: "running", to: "review_unresolved", reason: "the task used its spend limit", said: said("The task used up its spend limit. Retry it with a higher limit.", "review_ended_by_cause"), cause: null, next: null, summary: "The task used up its spend limit" }, 30);
  expect(steps([...START(), spend()]).at(-1)).toMatchObject({ kind: "parked", title: "The task used up its spend limit" });
  const findings = () => ev("task_status_changed", { from: "running", to: "review_unresolved", reason: "the review used its 3 fix rounds", cause: null, next: null, summary: null }, 30);
  expect(steps([...START(), findings()]).at(-1)).toMatchObject({ kind: "parked", title: "Review unresolved", tone: "warn" });
});

test("checks a newer commit's took over say so, and a state the path does not know shows its bare title", () => {
  const [replaced] = steps([ev("pull_request_checks", { head_sha: "c5", state: "replaced", failed: [], head: "c6" })]);
  expect(replaced).toMatchObject({ title: "A newer commit's checks took over", tone: "plain", detail: "" });
  const [unknown] = steps([ev("pull_request_checks", { head_sha: "c5", state: "frozen", failed: [] })]);
  expect(unknown).toMatchObject({ title: "Checks", tone: "plain" });
  // Both versions of the event: v1 had no stops and failed still names the change's own failures.
  const [v1] = steps([ev("pull_request_checks", { head_sha: "c5", state: "failed", failed: ["tests"] })]);
  expect(v1).toMatchObject({ title: "Checks failed", tone: "bad", detail: "tests" });
  expect(mergeChecksTitle({ state: "frozen" })).toBe("Merge commit's checks frozen");
});

test("a merge commit's check that stopped is said once, on its checks step, in the plain tone", () => {
  const MERGED = "Pull request #257 merged. Its checks on the default branch passed, apart from checks that stopped before they finished.";
  const path = steps([
    ...START(), ev("pull_request_merged", { pr_url: PR, merge_sha: "m1" }, 5),
    ev("merge_checks", { merge_sha: "m1", state: "passed", failed: [], round: 0, cause: "check_stopped", stopped: [{ name: "deploy", stop: "lost_runner" }] }, 300),
    ev("task_status_changed", { from: "running", to: "closed", reason: "merged", said: said(MERGED, "merged"), cause: null, next: null, summary: null }),
  ]);
  expect(path.map((s) => s.title).slice(-3)).toEqual(["Merged", "Merge commit's checks passed", "Closed"]);
  expect(path.at(-2)).toMatchObject({ tone: "plain", detail: MERGED });
  expect(path.at(-1)).toMatchObject({ detail: "", tone: "ok" });
  // A merge commit's checks from before stops were recorded (v1) read as they did.
  const v1 = steps([ev("merge_checks", { merge_sha: "m1", state: "failed", failed: ["tests"] }), ev("task_status_changed", { from: "running", to: "closed", reason: "merged" })]);
  expect(v1.map((s) => [s.title, s.tone, s.detail])).toEqual([["Merge commit's checks failed", "bad", "tests"], ["Closed", "ok", "merged"]]);
});

test("a send-back for its review says review when a review followed it, and checks when only its checks ran", () => {
  const sendBack = (why: string) => [
    ev("task_standing", { owner: "supervisor", situation: "merge_check_stopped", reason: why, said: said("Console web app stopped on pull request #257 after its review. Muxxy runs Console web app again, and keeps the review that passed.", "merge_check_stopped") }, 60, { actor: "supervisor" }),
    ev("task_status_changed", { from: "ready", to: "queued", reason: "sent back" }, 1, { actor: "supervisor" }),
    ev("task_driven", { action: "review", why }, 0, { actor: "supervisor" }),
    ev("task_status_changed", { from: "queued", to: "running" }, 3),
  ];
  const checksOnly = steps([...START(), ...OPENED(), ...sendBack("console web app stopped after its review"), ev("pull_request_checks", { state: "passed", failed: [] }, 300)]);
  const back = checksOnly.find((s) => s.title.startsWith("Sent back"))!;
  expect(back.title).toBe("Sent back for its checks by the Task Manager");
  // Why, in the server's sentence for the decision the Task Manager acted on.
  expect(back.detail).toBe("Console web app stopped on pull request #257 after its review. Muxxy runs Console web app again, and keeps the review that passed.");
  const reviewedAgain = steps([...START(), ...OPENED(), ...sendBack("its review stopped"), ev("pull_request_checks", { state: "passed", failed: [] }, 300), ...run(4, "review", "review", 50, "0.20"), REVIEWED(2, "clean", 0)]);
  expect(reviewedAgain.find((s) => s.title.startsWith("Sent back"))!.title).toBe("Sent back for its review by the Task Manager");
  // A review after a later send-back is that one's, not the first's.
  const twice = steps([...START(), ...OPENED(), ...sendBack("first"), ev("pull_request_checks", { state: "passed", failed: [] }, 300), ...sendBack("second"), ...run(5, "review", "review", 50, "0.20")]);
  expect(twice.filter((s) => s.title.startsWith("Sent back")).map((s) => s.title)).toEqual(["Sent back for its checks by the Task Manager", "Sent back for its review by the Task Manager"]);
});

test("a task that waits for its repo's time limit, and the send-back once the default branch changed, each read as one step", () => {
  // From tests/supervisor/test_limit_wait.py: the loop ended on a check whose limit is too low, the Task Manager held
  // it for the repo, then sent it back once a commit raised the limit, and the wait restarted the check with it.
  const LOW = "Console web app stopped at its 10-minute time limit, and it usually takes 8 minutes, so the limit is too low. Muxxy waits for the repo's time limit to be raised, then runs the check again.";
  const RAISED = "The default branch changed a workflow file since Console web app stopped at its time limit. Muxxy sends pull request #257 back through its checks, so Console web app runs again with the new file.";
  const RESTARTED = { situation: "checks_stopped", remedy: "restart_checks", try: 1, of: 1, outcome: "started", because: "Console web app stopped at its 10-minute time limit, and main has workflow changes this branch lacks", did: "Muxxy closed and reopened pull request #257, so its checks start from the new workflow files", next: "A check that fails again goes to a fix run, and one that stops again goes to you", checks: ["Console web app"] };
  const path = steps([
    ...START(), ...OPENED(),
    ev("pull_request_checks", { head_sha: "c5", state: "stopped", failed: [], cause: "check_limit_low", stopped: [{ ...WEB_STOP, usual_seconds: 480 }] }, 600),
    ev("task_status_changed", { from: "running", to: "review_unresolved", reason: "console web app stopped", reason_kind: "check_limit_low", said: said(LOW, "check_limit_low"), cause: null, next: null, summary: "A check's time limit is too low" }),
    ev("task_standing", { owner: "planner", situation: "check_limit_low", reason: "its limit is too low", said: said(LOW, "check_limit_low") }, 60, { actor: "supervisor" }),
    ev("task_standing", { owner: "supervisor", situation: "check_limit_raised", reason: "the default branch changed a workflow file", said: said(RAISED, "check_limit_raised") }, 3600, { actor: "supervisor" }),
    ev("task_status_changed", { from: "review_unresolved", to: "queued", reason: "sent back" }, 1, { actor: "supervisor" }),
    ev("task_driven", { action: "review", why: "the default branch changed a workflow file since its check stopped, so it goes back to run its checks" }, 0, { actor: "supervisor" }),
    ev("task_status_changed", { from: "queued", to: "running" }, 3),
    ev("remedy_applied", RESTARTED, 30),
    ev("pull_request_checks", { head_sha: "c5", state: "passed", failed: [] }, 600),
  ]);
  const titles = path.map((s) => s.title);
  expect(titles.slice(-5)).toEqual(["Checks passed", "A check's time limit is too low", "Sent back for its checks by the Task Manager", "Checks started again", "Checks passed"]);
  expect(path.find((s) => s.title === "A check's time limit is too low")).toMatchObject({ tone: "plain", detail: LOW, column: 2 });
  expect(path.find((s) => s.title.startsWith("Sent back"))!.detail).toBe(RAISED);
  expect(path.find((s) => s.title === "Checks started again")!.detail).toBe(`${RESTARTED.because}. ${RESTARTED.did}.`);
  expect(path.filter((s) => s.detail.includes("so the limit is too low"))).toHaveLength(1);
  for (const step of path) expect(leaks(`${step.title} ${step.detail}`)).toEqual([]);
});
