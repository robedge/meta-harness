// Where a pull request description's summary came from (the `pull_request_summary` event Publish records):
// the run's own words, or a fallback the meta-harness wrote when the run left none it could use.
import type { MhEvent } from "../../api";
import type { SummaryPayload } from "./api";

export type SummarySource = "run" | "recorded" | "files";

// A summary as Publish recorded it: the opening one (round 0) or a fix round's. changed: false for a fix round whose
// run pushed nothing (pull_request_summary v2); true, or null for an event from before it was recorded, otherwise.
export interface PullSummary {
  position: number;
  runId: string | null;
  round: number;
  source: SummarySource;
  heading: string;
  text: string;
  changed: boolean | null;
}

// What a fix round that changed nothing is called, in the words said.py uses for it ("Fix round 2 of pull request #9
// changed nothing").
export function roundTitle(round: number, changed: boolean | null | undefined): string {
  return `Fix round ${round}${changed === false ? " changed nothing" : ""}`;
}

const SOURCES: Record<SummarySource, { label: string; says: string; color: string }> = {
  run: {
    label: "Written by the run",
    says: "The run wrote this summary at the end of its work. Muxxy checked the writing before posting it.",
    color: "teal",
  },
  recorded: {
    label: "Written by Muxxy",
    says: "The run left no usable summary, so Muxxy wrote this one from its record of the run. That record holds the files it changed, how each acceptance check ended, its last plan and the commands it ran.",
    color: "orange",
  },
  files: {
    label: "Written by Muxxy",
    says: "The run left no usable summary, so Muxxy wrote this one from the files the branch changes.",
    color: "orange",
  },
};

export function isSource(value: unknown): value is SummarySource {
  return typeof value === "string" && value in SOURCES;
}

// What to call a summary's source, what to say about it, and its color.
export function provenance(source: SummarySource): { label: string; says: string; color: string } {
  return SOURCES[source];
}

// The task's recorded summaries, oldest first, each round once: a repeated event keeps the newest.
export function summariesOf(events: MhEvent[]): PullSummary[] {
  const byRound = new Map<number, PullSummary>();
  for (const e of [...events].sort((a, b) => a.position - b.position)) {
    if (e.event_type !== "pull_request_summary") continue;
    const p = e.payload ?? {};
    if (!isSource(p.source)) continue;
    const round = Number(p.fix_round) || 0;
    const changed = typeof p.changed === "boolean" ? p.changed : null;
    byRound.set(round, { position: e.position, runId: e.run_id, round, source: p.source, heading: String(p.heading ?? ""), text: String(p.text ?? ""), changed });
  }
  return [...byRound.values()].sort((a, b) => a.round - b.round);
}

// One line for the timeline and the task's path: which summary went into the description, and whose words it is. A
// fix round whose run pushed nothing says so, in the words said.py uses.
export function summaryLine(payload: SummaryPayload): string {
  const round = Number(payload.fix_round) || 0;
  const what = round ? `fix round ${round}'s summary` : "the pull request's summary";
  const nothing = round && payload.changed === false ? `. ${roundTitle(round, false)}` : "";
  if (!isSource(payload.source)) return `Muxxy added ${what} to the description${nothing}`;
  if (payload.source === "run") return `The run wrote ${what}${nothing}`;
  const from = payload.source === "recorded" ? "its record of the run" : "the files the branch changes";
  return `Muxxy wrote ${what} from ${from}, because the run left no usable summary${nothing}`;
}
