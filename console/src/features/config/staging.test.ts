import { expect, test } from "vitest";
import { aboutAllowed, countChanges, describeChanges, getIn, isChanged, jobReasonTargets, joinCandidate, lineDiff, reasonTarget, setIn, shapeProblems, splitCandidate } from "./staging";

test("a refused save's reason that names a job lands on that job's row", () => {
  const doc = { router: { tiers: [] }, jobs: { plan: {}, similar_goals: {} } };
  expect(reasonTarget("ai_models", doc, "Plan a goal has no model. Add at least one")).toBe("job:plan");
  expect(reasonTarget("ai_models", doc, "Find similar goals uses openai:x, which is not in its allowed models. Add it to the allowed models, or stop using it")).toBe("job:similar_goals:allowed");
  expect(reasonTarget("ai_models", doc, "jobs.report is not a job. The jobs are plan")).toBe("job:report");
  expect(reasonTarget("ai_models", doc, "default_tier is required")).toBe("default_tier");
});

// The service words the one-provider reviewer reason with the job first (`one_provider` in config/ai_models.py),
// so it shows on the job it asks the admin to change rather than above the page.
test("a refused save that finds no second reviewer of a provider lands on Review a pull request", () => {
  const doc = { router: { tiers: [{ name: "standard", models: ["harness:pi-lean/claude:claude-sonnet-5-5"] }] }, jobs: { pr_review: {} } };
  const reason = "Review a pull request has no other Anthropic model to review claude:claude-sonnet-5-5. A user with only Anthropic's key gets no review of tier standard's work. Add a second Anthropic model to it";
  expect(reasonTarget("ai_models", doc, reason)).toBe("job:pr_review");
});

// The three ways the service refuses an allowed list (`_check_allowed`), for a job, a tier and the classifiers.
test("each refusal of an allowed list goes under that list, for a job, a tier and the classifiers", () => {
  const doc = { router: { tiers: [{ name: "standard", models: ["harness:pi-lean/claude:claude-sonnet-5-5"] }] }, jobs: { plan: {} } };
  const refusals = (label: string) => [
    `${label} needs an allowed list of models, each <engine>:<model>. Add the models it may use`,
    `${label}: the library does not know claude:gone for this job. Remove it, or pick one of the models listed`,
    `${label} uses claude:claude-sonnet-5-5, which is not in its allowed models. Add it to the allowed models, or stop using it`,
  ];
  for (const reason of refusals("Plan a goal")) expect(reasonTarget("ai_models", doc, reason)).toBe("job:plan:allowed");
  for (const reason of refusals("tier standard")) expect(reasonTarget("ai_models", doc, reason)).toBe("tier:standard:allowed");
  for (const reason of refusals("the classifiers")) expect(reasonTarget("ai_models", doc, reason)).toBe("classifier:allowed");
  // A reason about the tier or job itself stays on it, even when it holds the word "allowed".
  expect(reasonTarget("ai_models", doc, "tier standard: thinking huge is not allowed. Use one of low")).toBe("tier:standard:thinking");
  expect(reasonTarget("ai_models", doc, "Plan a goal has no model. Add at least one")).toBe("job:plan");
});

test("aboutAllowed knows each wording only at the start of what follows the list's label", () => {
  expect(aboutAllowed("needs an allowed list of models, each <engine>:<model>")).toBe(true);
  expect(aboutAllowed("the library does not know claude:gone for this job. Remove it")).toBe(true);
  expect(aboutAllowed("uses claude:x, which is not in its allowed models. Add it")).toBe(true);
  expect(aboutAllowed("thinking huge is not allowed")).toBe(false);
  expect(aboutAllowed("has no candidates")).toBe(false);
});

test("the targets of every job's reasons: its row and its allowed list", () => {
  const targets = jobReasonTargets();
  expect(targets).toContain("job:plan");
  expect(targets).toContain("job:plan:allowed");
  expect(targets).toContain("job:similar_goals:allowed");
});

test("a candidate splits into its profile and model, and joins back", () => {
  expect(splitCandidate("harness:pi-lean/openai-responses:gpt-6-sol")).toEqual({ profile: "pi-lean", model: "openai-responses:gpt-6-sol" });
  expect(joinCandidate("pi-lean", "claude:claude-sonnet-5")).toBe("harness:pi-lean/claude:claude-sonnet-5");
});

test("the diff marks removed and added lines and keeps the rest", () => {
  expect(lineDiff("a\nb\nc", "a\nB\nc")).toEqual([
    { sign: " ", text: "a" },
    { sign: "-", text: "b" },
    { sign: "+", text: "B" },
    { sign: " ", text: "c" },
  ]);
});

test("a value is set at a path without touching the original, and undefined removes it", () => {
  const doc = { tiers: [{ name: "a", models: ["x"] }], profiles: { p: { image: "i", tools: ["read"] } } };
  const next = setIn(doc, ["tiers", 0, "models"], ["x", "y"]);
  expect(getIn(next, ["tiers", 0, "models"])).toEqual(["x", "y"]);
  expect(doc.tiers[0].models).toEqual(["x"]);
  expect(setIn(doc, ["profiles", "p", "image"], undefined).profiles.p).toEqual({ tools: ["read"] });
  expect(isChanged(doc, next, ["tiers", 0, "models"])).toBe(true);
  expect(isChanged(doc, next, ["profiles"])).toBe(false);
});

test("changes are counted by value: a list of strings is one, and tiers are compared one by one", () => {
  const before = { tiers: [{ name: "a", description: "d", models: ["x"] }], default_tier: "a" };
  expect(countChanges(before, before)).toBe(0);
  const after = { tiers: [{ name: "a", description: "e", models: ["x", "y", "z"] }], default_tier: "a", on_exhausted: "fail" };
  expect(countChanges(before, after)).toBe(3);
});

test("a refused save's reasons go to the tier, profile, repo or field they name", () => {
  const tiers = { tiers: [{ name: "standard" }, { name: "standard-plus" }] };
  expect(reasonTarget("tiers", tiers, "tier standard: a reason about the whole tier")).toBe("tier:standard");
  expect(reasonTarget("tiers", tiers, "tier standard has no candidates")).toBe("tier:standard:candidates");
  expect(reasonTarget("tiers", tiers, "tier standard-plus: thinking huge is not one the HTTP Gateway accepts")).toBe("tier:standard-plus:thinking");
  expect(reasonTarget("tiers", tiers, "default_tier is required: the router needs a tier")).toBe("default_tier");
  expect(reasonTarget("tiers", tiers, "the router does not parse: bad")).toBeNull();
  const named = { tiers: [{ name: "standard", models: ["harness:pi-lean/claude:opus", "harness:pi-gone/openai:gpt"] }] };
  expect(reasonTarget("tiers", named, "tier standard: harness:pi-gone/openai:gpt names the profile pi-gone, which does not exist. Pick a saved profile")).toBe("tier:standard:candidate:1:profile");
  expect(reasonTarget("tiers", named, "tier standard: harness:pi-gone/openai:gpt names engine openai, which sends ...")).toBe("tier:standard:candidate:1:model");
  expect(reasonTarget("tiers", named, "tier standard: harness:pi-lean/claude:opus is not harness:<profile>/<engine>:<model>")).toBe("tier:standard:candidate:0");
  expect(reasonTarget("profiles", { profiles: { "pi-lean": {} } }, "pi-lean: max_turns must be a positive number")).toBe("profile:pi-lean:max_turns");
  expect(reasonTarget("profiles", { profiles: { "pi-lean": {} } }, "pi-lean: resources.memory_gb must be a positive number")).toBe("profile:pi-lean:resources.memory_gb");
  expect(reasonTarget("profiles", { profiles: { "pi-lean": {} } }, "pi-lean: unknown tools teleport")).toBe("profile:pi-lean:tools");
  expect(reasonTarget("profiles", { profiles: { "pi-lean": {} } }, "pi-lean: a harness profile is an object")).toBe("profile:pi-lean");
  expect(reasonTarget("profiles", { profiles: { "pi-lean": {} } }, "tier standard still names harness profile pi-gone")).toBeNull();
  expect(reasonTarget("repos", { repos: { "o/a": {} } }, "o/a: default_checks must be a list of commands")).toBe("repo:o/a:default_checks");
  expect(reasonTarget("repos", { repos: { "o/a": {} } }, "o/a: tracker must be one of github")).toBe("repo:o/a:tracker");
  expect(reasonTarget("repos", { repos: { "o/a": {} } }, "o/a: a repo's entry is an object")).toBe("repo:o/a");
  expect(reasonTarget("task_policy", {}, "max_parallel 12 is more than the 8 sandboxes this deployment's VM holds")).toBe("max_parallel");
  expect(reasonTarget("task_policy", {}, "reviewer x names harness profile y, which the profiles lack")).toBe("reviewers");
});

// The service's words for a remedy it refuses (`check_task_policy` in config/kinds.py). remedies.retry is the start
// of remedies.retry_stronger, so a reason lands on a remedy only when it names that remedy whole.
test("a refused save's reason about a remedy lands on that remedy, named whole", () => {
  expect(reasonTarget("task_policy", {}, "remedies.retry must be a whole number from 0 to 3: how many tries it makes (0 turns it off)")).toBe("retry");
  expect(reasonTarget("task_policy", {}, "remedies.retry_stronger must be a whole number from 0 to 3: how many tries it makes (0 turns it off)")).toBe("retry_stronger");
  expect(reasonTarget("task_policy", {}, "remedies.start_over must be a whole number from 0 to 3: how many tries it makes (0 turns it off)")).toBe("start_over");
  expect(reasonTarget("task_policy", {}, "remedies.restart_checks must be 0 or 1: Muxxy restarts a pull request's checks once for each commit, or not at all (0)")).toBe("restart_checks");
  expect(reasonTarget("task_policy", {}, "remedies.rerun_checks must be a whole number from 0 to 3: how many tries it makes (0 turns it off)")).toBe("rerun_checks");
  // A name that is no remedy, and the remedies as a whole, have no control: they show above the view.
  expect(reasonTarget("task_policy", {}, "remedies.retry_forever is no remedy; the remedies with tries are retry")).toBeNull();
  expect(reasonTarget("task_policy", {}, "remedies must be an object of remedy names and how many tries each makes")).toBeNull();
});

test("a refused save's reason about a task policy switch or the modes lands on its control", () => {
  expect(reasonTarget("task_policy", {}, "autonomy_modes must be a list of one or more of ask, standard: the levels a user may pick for a goal")).toBe("autonomy_modes");
  expect(reasonTarget("task_policy", {}, "budget_policy must be one of block, track: block stops work")).toBe("budget_policy");
  expect(reasonTarget("task_policy", {}, "writing_pass must be true or false: false posts what a run wrote")).toBe("writing_pass");
  expect(reasonTarget("task_policy", {}, "credential_redaction must be true or false. True replaces tokens")).toBe("credential_redaction");
  expect(reasonTarget("task_policy", {}, "review.hold_minutes must be a whole number of minutes, 0 or more")).toBe("hold_minutes");
  expect(reasonTarget("task_policy", {}, "max_parallel 6 plus system_parallel 3 is more than the 8 sandboxes")).toBe("max_parallel");
  expect(reasonTarget("task_policy", {}, "system_parallel must be a whole number, 0 or more")).toBe("system_parallel");
});

test("shapeProblems names each container a kind's view can't read, and passes a document it can", () => {
  expect(shapeProblems("tiers", { tiers: [{ name: "standard", models: ["harness:a/b:c"] }], classifier: {} })).toEqual([]);
  expect(shapeProblems("tiers", { tiers: "standard" })).toEqual(["tiers must be a list"]);
  expect(shapeProblems("tiers", { tiers: [{ models: "x" }, 3] })).toEqual(["tiers[0] needs a name", "tiers[0].models must be a list of models", "tiers[1] must be an object"]);
  expect(shapeProblems("profiles", { profiles: { lean: { tools: "bash", resources: 2 } } })).toEqual([
    "profiles.lean.tools must be a list of tool names",
    "profiles.lean.resources must be an object",
  ]);
  expect(shapeProblems("repos", { repos: [] })).toEqual(["repos must be an object of named entries"]);
  expect(shapeProblems("task_policy", { review: { reviewers: "x" } })).toEqual(["review.reviewers must be a list of reviewers"]);
});

test("the review says each change in words, by where it is, one line for each change counted", () => {
  const before = { default_tier: "fast", tiers: [{ name: "fast", thinking: "low", models: ["a", "b"] }], repos: { "o/a": { default_checks: ["make test"] } } };
  const after = { default_tier: "fast", tiers: [{ name: "fast", thinking: "high", models: ["b", "c"] }], repos: { "o/b": { default_checks: [] } } };
  const said = describeChanges(before, after);
  expect(said).toEqual([
    "tiers › fast › thinking: low to high",
    "tiers › fast › models: added c; removed a",
    "repos › o/a: removed",
    "repos › o/b: added",
  ]);
  expect(said.length).toBe(countChanges(before, after));
  expect(describeChanges(before, before)).toEqual([]);
  expect(describeChanges({ models: ["a", "b"] }, { models: ["b", "a"] })).toEqual(["models: reordered"]);
});
