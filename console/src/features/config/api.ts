import { listed, query, read, send, shows } from "../../client";

export type ConfigKind = "ai_models" | "tiers" | "profiles" | "repos" | "trackers" | "skills" | "planning" | "task_policy" | "system_health" | "other_harnesses" | "machine_prices";

// A skill as the skills configuration keeps it: what it is for, where it came from, and its files.
export interface SkillEntry {
  description: string;
  // locked: the control plane itself runs or quotes the skill, so it is always the shipped files.
  source: { kind: "git" | "upload" | "shipped"; url?: string; ref?: string; path?: string; commit?: string; by?: string; locked?: boolean };
  files: Record<string, string>;
}

// A git repository as a skill's import sees it; ref is the one paths were listed at.
export interface SkillSource {
  branches: string[];
  tags: string[];
  default_branch: string | null;
  ref: string | null;
  paths: string[];
}

export interface ConfigSummary {
  kind: ConfigKind;
  title: string;
  description: string;
  version: number;
  edited_by: string;
  created_at: string;
}

export interface ConfigVersion {
  kind: ConfigKind;
  version: number;
  document: Record<string, any>;
  edited_by: string;
  note: string | null;
  origin: "seed" | "edit" | "rollback" | "shipped";
  rolled_back_from: number | null;
  created_at: string;
}

// An engine the router's classifier can name, with the models it offers: none when its server decides them.
export interface ClassifierEngine {
  engine: string;
  models: string[];
}

// A job that calls a model, as the AI models page lists it. tool: the tool its harness profile must have, ""
// for a job of single calls. fallback: false when a second model cannot follow the first. optional: true when
// the job may have no model, which turns it off.
export interface AiModelJob {
  key: string;
  name: string;
  does: string;
  tool: string;
  fallback: boolean;
  optional: boolean;
  // The models that fit the job, when the service lists them; the page falls back to the models for its kind of job.
  known?: string[];
  // Whether the job's service tries a second model after the first: a job that does not takes one model.
  many: boolean;
}

// What the AI models page needs beside its document: the jobs, and every model the allowed lists are picked from.
export interface AiModelsPage {
  jobs: AiModelJob[];
  known: string[];
  // The embedding model in use when the document names none.
  embedding: string;
}

// A coding tool installed on this machine (Claude Code, Codex, Cursor), as the planner found it. state: ready,
// missing, signed_out, too_old or unchecked. said: what to do when it is not ready. pair: what a model field holds.
export interface LocalTool {
  tool: string;
  label: string;
  engine: string;
  state: string;
  version: string;
  said: string;
  models: { id: string; label: string; pair: string }[];
  models_said: string;
}

// enabled: whether this deployment runs on the installed tools at all (MH_LOCAL_TOOLS).
export interface LocalTools {
  enabled: boolean;
  tools: LocalTool[];
}

const localTools = () =>
  read<LocalTools>("/v1/config/local-tools", {
    on: ["config"],
    every: { ms: 60_000, why: "a tool is installed or signed in outside Muxxy, and no event says so" },
  });

// The config feature's calls; src/api.ts spreads them into `api`.
export const configApi = {
  localTools,
  // Asks each tool again now. The answer is the list as it now stands.
  checkLocalTools: () =>
    send<LocalTools>("/v1/config/local-tools/check", { method: "POST" }, { shows: shows(localTools(), (found: LocalTools) => found) }),
  // max_sandboxes: the most sandboxes the deployment's VM holds, the ceiling on max_parallel; null when unset.
  // default_system_parallel: the slots a task policy that names no system_parallel keeps for system health.
  configKinds: () =>
    read<{ kinds: ConfigSummary[]; source: "db" | "file"; max_sandboxes?: number | null; default_system_parallel?: number }>("/v1/config", { on: ["config"] }),
  configModels: () =>
    read<{ name: string; engine: string; model: string; status: string }[]>("/v1/config/models", { on: ["config"] }, (r: unknown) => listed(r, "models")),
  // The harness images the deployment builds, which a profile's image is picked from; default: the image a
  // profile with no image runs. A 422 says why they cannot be listed.
  configImages: () =>
    read<{ images: { name: string; directory: string; default: boolean }[]; default: string }>("/v1/config/images", { on: ["config"] }),
  // The programs a harness image has, which a profile's bash allowlist is picked from; no image: the default.
  // A 422 says why they cannot be listed.
  configImagePrograms: (image?: string) =>
    read<{ image: string; programs: string[] }>(`/v1/config/images/programs${query({ image })}`, { on: ["config"] }),
  // The tools a harness profile may name: the ones a save of the profiles takes. Only a deploy changes them.
  configTools: () => read<{ tools: string[] }>("/v1/config/tools", { on: [] }),
  configEmbeddingModels: () =>
    read<{ name: string }[]>("/v1/config/embedding-models", { on: ["config"] }, (r: unknown) => listed(r, "models")),
  aiModels: () => read<AiModelsPage>("/v1/config/ai-models", { on: ["config"] }),
  configClassifiers: () => read<ClassifierEngine[]>("/v1/config/classifiers", { on: ["config"] }, (r: { engines?: ClassifierEngine[] } | null) => r?.engines ?? []),
  // Read a skill from a git repository or from its files, to look at before it is staged. Saves nothing.
  readSkill: (from: { url?: string; ref?: string; path?: string; files?: Record<string, string> }) =>
    send<{ name: string; skill: SkillEntry }>("/v1/config/skills/read", { method: "POST", body: JSON.stringify(from) }, {}),
  // What a git repository offers an import: its branches and tags, and the directories that hold a SKILL.md at
  // ref (the default branch when empty). Saves nothing; a 422 says why the repository cannot be listed.
  skillSource: (url: string, ref?: string) => read<SkillSource>(`/v1/config/skills/source${query({ url, ref })}`, { on: [] }),
  config: (kind: ConfigKind) => read<ConfigVersion>(`/v1/config/${kind}`, { on: ["config"] }),
  configVersions: (kind: ConfigKind) =>
    read<ConfigVersion[]>(`/v1/config/${kind}/versions`, { on: ["config"] }, (r: unknown) => listed(r, "versions")),
  // Each answers the version it made active, which the page shows at once.
  saveConfig: (kind: ConfigKind, document: unknown, note: string) =>
    send<ConfigVersion>(`/v1/config/${kind}`, { method: "PUT", body: JSON.stringify({ document, note: note || null }) }, { changes: [{ kinds: ["config"] }], shows: shows(configApi.config(kind), (active: ConfigVersion) => active) }),
  rollbackConfig: (kind: ConfigKind, version: number) =>
    send<ConfigVersion>(`/v1/config/${kind}/rollback`, { method: "POST", body: JSON.stringify({ version }) }, { changes: [{ kinds: ["config"] }], shows: shows(configApi.config(kind), (active: ConfigVersion) => active) }),
};
