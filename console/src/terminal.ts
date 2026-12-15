import type { MhEvent } from "./api";
import { moneyText, usd } from "./money";
import { checksAgainWords, withBaseFailures } from "./features/tasks/path";
import type { ChecksPayload, MergeChecksPayload } from "./features/tasks/api";

export type LineKind =
  | "turn" | "model" | "tool" | "result" | "file" | "text" | "status" | "warn" | "error" | "info";

export interface Line {
  position: number;
  kind: LineKind;
  text: string;
  // The run the event belongs to, if any.
  run?: string | null;
  // Text the line opens to, shown under it: a run's full prompt, or the rest of a command's output.
  detail?: string;
  // Starts closed, as a long output does; a prompt starts open.
  folded?: boolean;
}

function short(value: unknown, n: number): string {
  const text = typeof value === "string" ? value : JSON.stringify(value);
  return text.length > n ? text.slice(0, n) + "…" : text;
}

// What a commit's checks found, after a colon: the change's failures, then those the default branch has too, and the
// checks that stopped by name. Why each stopped is the server's to say: the status line that ends the task on it, and
// the line for a check Muxxy started again, carry its words.
function checksFound(p: ChecksPayload | MergeChecksPayload): string {
  const stopped = (p.stopped ?? []).map((c) => c.name).join(", ");
  const named = p.state === "stopped" ? stopped : stopped && `${stopped} stopped`;
  const found = [withBaseFailures((p.failed ?? []).join(", "), p.inherited), named].filter(Boolean).join(". ");
  return found ? `: ${found}` : "";
}

// A pull request's checks at a commit: how they ended, and for checks a newer commit holds, which commit that is.
function checksLine(p: ChecksPayload): string {
  const at = p.head_sha ? ` at ${String(p.head_sha).slice(0, 7)}` : "";
  if (p.state === "replaced") return `checks${at} replaced: the checks of ${String(p.head ?? "a newer commit").slice(0, 7)} decide`;
  return `checks ${p.state}${at}${checksFound(p)}`;
}

// How many lines of a command's output show before the rest folds away.
const OUTPUT_LINES = 6;

// The text the harness sent: a string, or for one over its limit, `{truncated, chars, preview}`
// (images/harness-pi/server/harness.ts preview), whose cut-off part is said.
function sent(value: unknown): { text: string; cut: number } {
  if (value && typeof value === "object" && "preview" in (value as Record<string, unknown>)) {
    const v = value as { preview?: unknown; chars?: unknown };
    const text = String(v.preview ?? "");
    return { text, cut: Math.max(0, Number(v.chars) - text.length || 0) };
  }
  return { text: typeof value === "string" ? value : value == null ? "" : JSON.stringify(value), cut: 0 };
}

// A tool call's arguments as an object, also when the harness cut them to a preview of their JSON: the fields
// it can still read whole, such as a command, come back from that preview.
function argsOf(value: unknown): Record<string, unknown> {
  if (value && typeof value === "object" && !("preview" in (value as Record<string, unknown>))) return value as Record<string, unknown>;
  const { text } = sent(value);
  const found: Record<string, unknown> = {};
  for (const key of ["command", "path", "pattern"]) {
    const match = new RegExp(`"${key}":"((?:\\\\.|[^"\\\\])*)`).exec(text);
    if (match) {
      try { found[key] = JSON.parse(`"${match[1]}"`); } catch { found[key] = match[1]; }
    }
  }
  return found;
}

// A tool call as a person reads it: a command as it would be typed, a file tool with its file.
export function callText(tool: string, value: unknown): string {
  const args = argsOf(value);
  const at = (key: string) => (typeof args[key] === "string" ? String(args[key]) : "");
  if (tool === "bash" && at("command")) return `$ ${at("command")}`;
  if (at("path") && at("pattern")) return `${tool} ${at("pattern")} in ${at("path")}`;
  if (at("path")) return `${tool} ${at("path")}`;
  if (at("pattern")) return `${tool} ${at("pattern")}`;
  return `${tool} ${short(value ?? {}, 160)}`;
}

// A command's output with its own line breaks: its first lines, and the rest folded under them.
function output(e: MhEvent, kind: LineKind, value: unknown): Line {
  const { text, cut } = sent(value);
  const all = text.replace(/\s+$/, "").split("\n");
  const time = e.time_utc.slice(11, 19);
  const first = all.slice(0, OUTPUT_LINES).map((l) => `  ${l}`).join("\n");
  const more = all.length - OUTPUT_LINES;
  const left = cut > 0 ? `${cut.toLocaleString()} more characters were not kept` : "";
  if (more <= 0) return { position: e.position, kind, text: `${time}${first ? `\n${first}` : " (no output)"}${left ? `\n  … ${left}` : ""}` };
  return {
    position: e.position,
    kind,
    text: `${time}\n${first}\n  … ${more} more line${more === 1 ? "" : "s"}`,
    detail: all.slice(OUTPUT_LINES).join("\n") + (left ? `\n… ${left}` : ""),
    folded: true,
  };
}

// How one event reads in a terminal, or null for events a terminal leaves out.
export function describe(e: MhEvent): Line | null {
  const p = e.payload ?? {};
  const line = (kind: LineKind, text: string): Line => ({ position: e.position, kind, text: `${e.time_utc.slice(11, 19)} ${text}` });
  switch (e.event_type) {
    case "task_created": return line("info", `task created from ${p.external_ref}`);
    case "task_status_changed": return line("status", `status ${p.from} → ${p.to}${p.reason ? ": " + moneyText(String(p.reason)) : ""}`);
    case "task_admitted": return line("info", "admitted by the scheduler");
    case "task_held": return line("warn", `held: ${moneyText(String(p.reason ?? ""))}`);
    case "task_routed": return line("info", `routed to tier ${p.tier} (${p.method}): ${(p.candidates ?? []).join(", ")}`);
    case "run_prompt": return { ...line("info", `prompt (${p.template})`), detail: String(p.prompt ?? "") };
    case "run_guidance": {
      // The repository's AGENTS.md files the run follows, read at its task's base commit (run_service/guidance.py).
      const files = ((p.files ?? []) as { path: string }[]).map((f) => f.path);
      const missing = [...((p.cut ?? []) as string[]).map((f) => `${f} cut at 32 KB`), ...((p.left_out ?? []) as string[]).map((f) => `${f} left out`)];
      return line("info", `follows ${files.join(", ")} at ${String(p.base ?? "").slice(0, 12)}${missing.length ? ` (${missing.join(", ")})` : ""}`);
    }
    case "turn_started": return line("turn", `── turn ${p.turn} ──`);
    case "model_call":
      // A call that failed carries its error, and no model, tokens or cost.
      if (!p.model) return line("error", `model call failed after ${p.latency_ms ?? "?"}ms: ${short(p.error ?? p.error_code ?? "no answer", 240)}`);
      return line("model", `model ${modelName(p)}  in ${p.input_tokens}  out ${p.output_tokens}  ${usd(p.usd)}  ${p.latency_ms}ms`);
    case "tool_call": return line("tool", callText(String(p.tool ?? ""), p.args));
    case "tool_result": return output(e, p.is_error ? "error" : "result", p.output);
    // The model's words, sent as each model call returns, before its tools run.
    case "model_text": return line("text", sent(p.text).text);
    case "file_changed": return line("file", `M ${p.path}`);
    case "tests_run": return line(p.passed === false ? "error" : "result", `tests ${short(p, 200)}`);
    case "guardrail_blocked": return line("error", `guardrail blocked ${short(p, 200)}`);
    case "compacted": return line("info", "context compacted");
    case "plan_updated": return line("info", `plan: ${(p.steps ?? []).map((s: { step: string; status: string }) => `${s.status === "done" ? "[x]" : s.status === "in_progress" ? "[>]" : "[ ]"} ${s.step}`).join("  ")}`);
    // A turn's words, unless model_text already showed them as they came.
    case "turn_finished": return p.text && !p.text_shown ? line("text", sent(p.text).text) : null;
    case "run_finished": return line(p.status === "FINISHED" ? "status" : "error", `run ${p.status} (${p.end_reason ?? ""})${p.error ? ": " + p.error : ""}`);
    // A wait for the code host's checks prints nothing while it lasts, so its start and its end are said.
    case "attempt_finished": {
      const pushed = p.tier === "fix" && p.decision === "finished" ? ". Its changes go to the pull request, and the code host's checks run on them: several minutes with nothing to print" : "";
      return line("status", `attempt ${p.attempt} on ${p.candidate}: ${p.decision}, ${usd(p.spent_usd)}${pushed}`);
    }
    case "pull_request_opened": return line("status", `pull request ${p.pr_url} opened. Waiting for the code host's checks: several minutes with nothing to print`);
    case "pull_request_checks": return line(p.state === "failed" ? "error" : "status", checksLine(p as ChecksPayload));
    // A check the wait started again, or ran again: which stopped or failed and how, in the server's words.
    case "remedy_applied": {
      const words = checksAgainWords(e);
      return words ? line("status", words) : null;
    }
    case "pull_request_reviewed": return line("status", `review round ${p.round}: ${p.verdict === "clean" ? "clean" : `${p.findings} finding${p.findings === 1 ? "" : "s"}, changes asked`}`);
    case "security_reviewed": return line(p.passed ? "status" : "error", `security review ${p.passed ? "passed" : "did not pass"}: ${p.summary ?? ""}`);
    case "pull_request_merged": return line("status", `merged as ${String(p.merge_sha ?? "").slice(0, 7)}. Waiting for the merge commit's checks`);
    case "merge_checks": return line(p.state === "failed" ? "error" : "status", `merge commit's checks ${p.state}${checksFound(p as MergeChecksPayload)}`);
    case "shipped_version": return line("status", `shipped in ${p.version}: ${p.url}`);
    case "task_cancel_requested": return line("warn", `cancel requested: ${p.reason}`);
    case "budget_hold": return line("warn", `held for budget: ${moneyText(String(p.reason ?? ""))}`);
    case "review_hold": return line("warn", `review held for an operator: ${p.reason}`);
    case "finding_dismissed": return line("info", `${e.actor ?? "operator"} dismissed finding ${p.finding} of round ${p.round}: ${p.reason}`);
    case "review_proceeded": return line("info", `${e.actor ?? "operator"}: send round ${p.round} to its fix run now`);
    case "budget_decision": return line("info", `${e.actor ?? "operator"}: ${p.action === "end" ? "end the task" : p.max_usd ? `raise the spend limit to ${usd(p.max_usd)}` : "look at the budget again"}`);
    case "operator_message": return line("warn", `${e.actor ?? "operator"}: ${p.when === "stop" ? "stop after this turn" : `${p.text} (${p.when === "after_stop" ? "after it stops" : "next turn"})`}`);
    case "task_question_asked": return line("info", `${e.actor ?? "operator"} asks: ${p.question}`);
    case "task_question_answered": return line("text", `Muxxy: ${p.answer}`);
    case "operator_message_delivered": return line("info", `operator message delivered (${p.when})`);
    default: return null;
  }
}

// A model call's model, as <engine>:<model> when the event names the engine.
function modelName(p: Record<string, any>): string {
  return p.engine ? `${p.engine}:${p.model}` : String(p.model);
}

// The task an event belongs to: its task_id, or the task part of its run id (<task id>:run-<n>).
export function taskOf(e: MhEvent): string | null {
  if (e.task_id) return e.task_id;
  if (e.run_id) return e.run_id.split(":")[0];
  return null;
}

// What a tile shows above its terminal, folded from the task's events.
export interface TileFacts {
  turn: number;
  usd: number;
  model: string;
  status: string | null;
}

export function fold(facts: TileFacts, e: MhEvent): TileFacts {
  const p = e.payload ?? {};
  switch (e.event_type) {
    case "turn_started": return { ...facts, turn: Number(p.turn) || facts.turn };
    case "model_call": return { ...facts, usd: facts.usd + (Number(p.usd) || 0), model: p.model ? modelName(p) : facts.model };
    case "task_status_changed": return { ...facts, status: p.to };
    default: return facts;
  }
}
