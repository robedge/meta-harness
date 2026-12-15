import { describe as suite, expect, it } from "vitest";
import type { MhEvent } from "./api";
import { describe, fold, taskOf } from "./terminal";

function event(event_type: string, payload: Record<string, unknown>, extra: Partial<MhEvent> = {}): MhEvent {
  return {
    position: 1,
    event_id: "e",
    event_type,
    time_utc: "2026-11-07T20:00:01.000+00:00",
    source: "run",
    actor: null,
    run_id: null,
    task_id: "t-1",
    payload,
    ...extra,
  };
}

suite("terminal lines", () => {
  it("shows a tool call as a person reads it: a command as typed, a file tool with its file", () => {
    expect(describe(event("tool_call", { tool: "write", args: { path: "hello.txt" } }))?.text).toBe("20:00:01 write hello.txt");
    expect(describe(event("tool_call", { tool: "bash", args: { command: "cd console && npm test" } }))?.text).toBe("20:00:01 $ cd console && npm test");
    expect(describe(event("tool_call", { tool: "grep", args: { pattern: "Said", path: "src" } }))?.text).toBe("20:00:01 grep Said in src");
    // Arguments the harness cut to a preview of their JSON still show their command.
    const cut = { truncated: true, chars: 5341, preview: '{"command":"cd /workspace && python3 - <<\'E\'\\nimport re\\n' };
    expect(describe(event("tool_call", { tool: "bash", args: cut }))?.text).toBe("20:00:01 $ cd /workspace && python3 - <<'E'\nimport re\n");
  });

  it("shows output with its own line breaks, its first lines open and the rest folded", () => {
    const short = describe(event("tool_result", { output: "ok\n2 passed" }));
    expect(short).toEqual({ position: 1, kind: "result", text: "20:00:01\n  ok\n  2 passed" });
    const text = Array.from({ length: 10 }, (_, n) => `line ${n + 1}`).join("\n");
    const long = describe(event("tool_result", { output: { truncated: true, chars: text.length + 500, preview: text } }));
    expect(long?.text).toBe("20:00:01\n  line 1\n  line 2\n  line 3\n  line 4\n  line 5\n  line 6\n  … 4 more lines");
    expect(long?.detail).toBe("line 7\nline 8\nline 9\nline 10\n… 500 more characters were not kept");
    expect(long?.folded).toBe(true);
    expect(long?.text).not.toContain('"preview"');
  });

  it("shows the model's words as they come, and a turn's words once", () => {
    expect(describe(event("model_text", { turn: 3, text: "Checking the failing test first." }))?.text).toBe("20:00:01 Checking the failing test first.");
    expect(describe(event("turn_finished", { text: "Checking the failing test first.", text_shown: true }))).toBeNull();
    expect(describe(event("turn_finished", { text: "From an older run." }))?.kind).toBe("text");
  });

  it("marks a failed tool result as an error", () => {
    expect(describe(event("tool_result", { output: "boom", is_error: true }))?.kind).toBe("error");
  });

  it("names a check that fails on the default branch too apart from the change's own failures", () => {
    const passed = describe(event("pull_request_checks", { head_sha: "d778a1925124", state: "passed", failed: [], inherited: ["lint"] }));
    expect(passed).toMatchObject({ kind: "status", text: "20:00:01 checks passed at d778a19: lint fails on the default branch too" });
    expect(describe(event("pull_request_checks", { head_sha: "d778a1925124", state: "failed", failed: ["tests"], inherited: ["lint"] }))?.text)
      .toBe("20:00:01 checks failed at d778a19: tests. lint fails on the default branch too");
    expect(describe(event("pull_request_checks", { head_sha: "d778a1925124", state: "passed", failed: [] }))?.text).toBe("20:00:01 checks passed at d778a19");
    expect(describe(event("merge_checks", { state: "passed", failed: [], inherited: ["lint", "e2e"] }))?.text)
      .toBe("20:00:01 merge commit's checks passed: lint and e2e fail on the default branch too");
  });

  it("names the checks that stopped, and says why in the server's words where Muxxy started one again", () => {
    const stopped = { name: "Console web app", stop: "time_limit", reason: "The job has exceeded the maximum execution time of 10m0s", limit_seconds: 600 };
    expect(describe(event("pull_request_checks", { head_sha: "d778a1925124", state: "stopped", failed: [], cause: "check_stopped", stopped: [stopped] }))?.text)
      .toBe("20:00:01 checks stopped at d778a19: Console web app");
    expect(describe(event("merge_checks", { state: "passed", failed: [], cause: "check_stopped", stopped: [stopped] }))?.text)
      .toBe("20:00:01 merge commit's checks passed: Console web app stopped");
    expect(describe(event("pull_request_checks", { head_sha: "d778a1925124", state: "replaced", failed: [], head: "e889b2036235" }))?.text)
      .toBe("20:00:01 checks at d778a19 replaced: the checks of e889b20 decide");
    // The wait's start, in the words of its said.py kind (checks_started).
    const start = { situation: "checks_stopped", remedy: "start_checks", try: 1, of: 1, outcome: "started", because: "Console web app stopped at its 10-minute time limit", did: "Muxxy started it again", next: "If a check stops again, Muxxy tells you", checks: ["Console web app"] };
    expect(describe(event("remedy_applied", start))?.text).toBe("20:00:01 Console web app stopped at its 10-minute time limit. Muxxy started it again.");
    // The Task Manager's own remedies are not the terminal's.
    expect(describe(event("remedy_applied", { ...start, remedy: "restart_checks" }, { actor: "supervisor" }))).toBeNull();
    expect(describe(event("remedy_applied", { ...start, remedy: "review" }, { actor: "supervisor" }))).toBeNull();
  });

  it("leaves out events a terminal does not show", () => {
    expect(describe(event("debug_ping", { n: 1 }))).toBeNull();
    expect(describe(event("turn_finished", { text: "" }))).toBeNull();
  });

  it("shows a run's prompt as one line, named by its template, that holds the full text", () => {
    const line = describe(event("run_prompt", { run_id: "t-1:run-1", kind: "task", template: "repo-task-v1", prompt: "Fix the bug.\n\nChecks: pytest" }));
    expect(line).toEqual({ position: 1, kind: "info", text: "20:00:01 prompt (repo-task-v1)", detail: "Fix the bug.\n\nChecks: pytest" });
    expect(describe(event("tool_call", { tool: "read", args: {} }))?.detail).toBeUndefined();
  });

  it("names the AGENTS.md files a run follows, and any the limit cut or left out", () => {
    const files = [{ path: "AGENTS.md", blob: "a" }, { path: "src/AGENTS.md", blob: "b" }];
    expect(describe(event("run_guidance", { run_id: "t-1:run-1", base: "0123456789abcdef", files, left_out: [], cut: [] }))?.text)
      .toBe("20:00:01 follows AGENTS.md, src/AGENTS.md at 0123456789ab");
    expect(describe(event("run_guidance", { run_id: "r", base: "b", files: [files[0]], left_out: ["src/AGENTS.md"], cut: ["AGENTS.md"] }))?.text)
      .toBe("20:00:01 follows AGENTS.md at b (AGENTS.md cut at 32 KB, src/AGENTS.md left out)");
  });

  it("finds the task from a run id", () => {
    expect(taskOf(event("model_call", {}, { task_id: null, run_id: "t-9:run-2" }))).toBe("t-9");
  });

  it("folds turn, spend, model and status", () => {
    const facts = [
      event("turn_started", { turn: 3 }),
      event("model_call", { usd: 0.002, engine: "claude", model: "haiku" }),
      event("model_call", { usd: 0.003, engine: "claude", model: "haiku" }),
      event("task_status_changed", { from: "running", to: "ready" }),
    ].reduce(fold, { turn: 0, usd: 0, model: "", status: null });
    expect(facts.turn).toBe(3);
    expect(facts.usd).toBeCloseTo(0.005);
    expect(facts.model).toBe("claude:haiku");
    expect(facts.status).toBe("ready");
  });
});

it("a failed model call shows its error and leaves the model and spend as they were", async () => {
  const ok = { position: 1, event_id: "a", event_type: "model_call", time_utc: "2026-11-10T10:00:00Z", source: "", actor: null, run_id: null, task_id: "t", payload: { engine: "claude", model: "claude-opus-5-5", usd: 2.13, input_tokens: 1, output_tokens: 1, latency_ms: 5 } };
  const failed = { ...ok, position: 2, payload: { latency_ms: 40, error: "HTTP Gateway answered 400", error_code: null } };
  const facts = [ok, failed].reduce(fold, { turn: 0, usd: 0, model: "", status: null });
  expect(facts.model).toBe("claude:claude-opus-5-5");
  expect(facts.usd).toBeCloseTo(2.13);
  expect(describe(failed)?.text).toContain("model call failed after 40ms: HTTP Gateway answered 400");
  expect(describe(failed)?.kind).toBe("error");
});
