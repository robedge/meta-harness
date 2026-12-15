import { fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { MemoryRouter } from "react-router-dom";
import { MantineProvider } from "@mantine/core";
import { afterEach, expect, test, vi } from "vitest";
import { CHECK_FIRST } from "../../action";
import { AdminProvider } from "../../components/Role";
import { ConfigPage, KindPanel } from "./ConfigPage";
import { theme } from "../../theme";

const TIERS = {
  tiers: [
    { name: "standard", description: "One module.", models: ["harness:pi-lean/claude:claude-sonnet-5"], allowed: ["claude:claude-sonnet-5", "openai-responses:gpt-6-sol"], thinking: "medium" },
  ],
  classifier: { engine: "openai-decisions", min_confidence: 0.7 },
  default_tier: "standard",
  on_exhausted: "escalate",
};
const MODELS = {
  allowed: ["openai-decisions", "claude:claude-sonnet-5", "openai-responses:gpt-6-sol"],
  router: TIERS,
  jobs: {},
};
const VERSION = { kind: "ai_models", version: 1, document: MODELS, edited_by: "seed", note: null, origin: "seed", rolled_back_from: null, created_at: "2026-11-07T23:00:00Z" };

function respond(body: unknown, status = 200) {
  return Promise.resolve(new Response(JSON.stringify(body), { status, headers: { "Content-Type": "application/json" } }));
}

afterEach(() => vi.unstubAllGlobals());

function stub(onPut: (body: any, url: string) => Promise<Response>) {
  vi.stubGlobal("fetch", (url: string, init?: RequestInit) => {
    if (url === "/v1/config") {
      return respond({
        source: "db",
        kinds: [
          { kind: "ai_models", title: "AI models", description: "Every model.", version: 1, edited_by: "seed", created_at: VERSION.created_at },
          { kind: "profiles", title: "Harness profiles", description: "Profiles.", version: 1, edited_by: "seed", created_at: VERSION.created_at },
        ],
      });
    }
    if (init?.method === "PUT") return onPut(JSON.parse(String(init.body)), url);
    if (url === "/v1/config/ai_models") return respond(VERSION);
    if (url === "/v1/config/ai_models/versions") return respond({ versions: [VERSION] });
    if (url === "/v1/config/profiles/versions") return respond({ versions: [] });
    if (url === "/v1/config/profiles") return respond({ ...VERSION, kind: "profiles", document: { profiles: { "pi-lean": {}, "pi-careful": {} } } });
    if (url === "/v1/config/models") return respond({ models: [{ name: "claude:claude-sonnet-5" }, { name: "openai-responses:gpt-6-sol" }] });
    if (url === "/v1/config/ai-models") return respond({ jobs: [], known: MODELS.allowed });
    if (url === "/v1/config/embedding-models") return respond({ models: [] });
    return respond({ detail: "not stubbed" }, 404);
  });
}

function renderPage() {
  return render(
    <MantineProvider theme={theme}>
      <MemoryRouter initialEntries={["/config"]}>
        <ConfigPage />
      </MemoryRouter>
    </MantineProvider>,
  );
}

test("the AI models tab lays out each tier with its thinking level and its candidates in order, with no Edit button", async () => {
  stub(() => respond({}));
  renderPage();

  expect(await screen.findByText("thinking medium")).toBeTruthy();
  expect(screen.getByText("Tier 1")).toBeTruthy();
  expect(screen.getByText("Try the next tier up")).toBeTruthy();
  const tier = within(screen.getByTestId("tier-standard"));
  expect(tier.getByText("pi-lean")).toBeTruthy();
  expect(tier.getAllByText("claude:claude-sonnet-5").length).toBeGreaterThan(0);
  // Each tier has its own allowed list, and the page has no single one.
  expect(screen.getAllByLabelText("Allowed models of standard").length).toBeGreaterThan(0);
  expect(screen.queryByLabelText("Allowed models")).toBeNull();
  expect(screen.getByRole("tab", { name: /Harness profiles/ })).toBeTruthy();
  expect(screen.queryByRole("button", { name: "Edit" })).toBeNull();
});

test("an edit in place is staged and marked, and Review and save saves every change as the next version with its note", async () => {
  const saved: any[] = [];
  stub((body) => {
    saved.push(body);
    return respond({ ...VERSION, version: 2 });
  });
  renderPage();

  fireEvent.click(await screen.findByRole("button", { name: "Edit Description of standard" }));
  const description = screen.getByLabelText("Description of standard");
  fireEvent.change(description, { target: { value: "One module, clear checks." } });
  fireEvent.keyDown(description, { key: "Enter", ctrlKey: true });

  expect(await screen.findByText("1 change not saved yet")).toBeTruthy();
  expect(screen.getByText("not saved")).toBeTruthy();
  expect(saved).toHaveLength(0);

  fireEvent.click(screen.getByRole("button", { name: "Edit Model 1 in standard" }));
  // The allowed models' own list offers the same name: the model field's options are the ones opened last.
  fireEvent.click((await screen.findAllByRole("option", { name: "openai-responses:gpt-6-sol", hidden: true })).at(-1)!);
  expect(await screen.findByText("2 changes not saved yet")).toBeTruthy();

  fireEvent.click(screen.getByRole("button", { name: "Review and save" }));
  // The review says each change in words, by where it is; the JSON is behind a button.
  const changes = (await screen.findByTestId("review-changes")).textContent ?? "";
  expect(changes).toContain("router › tiers › standard › models: added harness:pi-lean/openai-responses:gpt-6-sol");
  expect(changes).toContain("router › tiers › standard › description");
  fireEvent.click(screen.getByRole("button", { name: "Show the JSON" }));
  expect(await screen.findByText(/\+ .*harness:pi-lean\/openai-responses:gpt-6-sol/)).toBeTruthy();
  fireEvent.change(screen.getByLabelText("Note"), { target: { value: "Sol first" } });
  fireEvent.click(screen.getByRole("button", { name: "Save as version 2" }));

  await waitFor(() => expect(saved).toHaveLength(1));
  expect(saved[0]).toMatchObject({
    note: "Sol first",
    document: { router: { tiers: [{ description: "One module, clear checks.", models: ["harness:pi-lean/openai-responses:gpt-6-sol"] }] } },
  });
});

test("a saved version shows as soon as the save answers, though a read of it after the save fails", async () => {
  stub((body) => respond({ ...VERSION, version: 2, origin: "edit", edited_by: "dave@example.com", note: body.note, document: body.document }));
  const served = globalThis.fetch;
  let reads = 0;
  vi.stubGlobal("fetch", (url: string, init?: RequestInit) =>
    url === "/v1/config/ai_models" && !init?.method && reads++ ? respond({ detail: "The planner did not answer." }, 400) : served(url, init),
  );
  renderPage();

  fireEvent.click(await screen.findByRole("button", { name: "Edit Description of standard" }));
  const description = screen.getByLabelText("Description of standard");
  fireEvent.change(description, { target: { value: "One module, clear checks." } });
  fireEvent.keyDown(description, { key: "Enter", ctrlKey: true });
  fireEvent.click(await screen.findByRole("button", { name: "Review and save" }));
  fireEvent.click(await screen.findByRole("button", { name: "Save as version 2" }));

  await waitFor(() => expect(screen.getByTestId("config-version-line").textContent).toContain("Version 2 · saved by dave@example.com"));
  expect(screen.getByText("One module, clear checks.")).toBeTruthy();
  expect(screen.queryByText(/not saved yet/)).toBeNull();
  expect(screen.queryByText(/did not answer/)).toBeNull();
});

test("a refused save shows each reason beside the value it is about, the rest on top, and the changes stay staged", async () => {
  stub(() => respond({ detail: { reasons: ["tier standard has no candidates", "default_tier is required: the router needs a tier", "the router does not parse: x"] } }, 422));
  renderPage();

  fireEvent.click(await screen.findByRole("button", { name: "Remove coding model 1 in standard" }));
  expect(await screen.findByText("1 change not saved yet")).toBeTruthy();
  fireEvent.click(screen.getByRole("button", { name: "Review and save" }));
  fireEvent.click(await screen.findByRole("button", { name: "Save as version 2" }));

  // The review stays open on a refusal and says why; the reasons are beside their values behind it too.
  const refused = await screen.findByTestId("review-refused");
  expect(refused.textContent).toContain("the router does not parse: x");
  expect(refused.textContent).toContain("Your changes are still here");
  // Each reason shows once in the review: no line beside Save, and no alert behind it, says them all again.
  const review = screen.getByRole("dialog", { name: "Save version 2" });
  expect(within(review).getAllByText("the router does not parse: x")).toHaveLength(1);
  expect(within(review).queryByTestId("action-failed")).toBeNull();
  expect(screen.queryByText(/has no candidates; /)).toBeNull();
  fireEvent.click(screen.getByRole("button", { name: "Back to editing" }));
  expect(await screen.findByText("Not saved. Fix these problems, then save again.")).toBeTruthy();
  expect(screen.getByText("the router does not parse: x")).toBeTruthy();
  expect(within(screen.getByTestId("tier-standard")).getByText("tier standard has no candidates")).toBeTruthy();
  expect(screen.getByText("default_tier is required: the router needs a tier")).toBeTruthy();
  expect(screen.getByText("1 change not saved yet")).toBeTruthy();
});

test("Discard drops the staged changes, and Advanced: JSON opens the document with them", async () => {
  stub(() => respond({}));
  renderPage();

  fireEvent.click(await screen.findByRole("button", { name: "Edit When every model in a tier has failed" }));
  fireEvent.click(await screen.findByRole("option", { name: "Fail the task", hidden: true }));
  expect(await screen.findByText("1 change not saved yet")).toBeTruthy();

  fireEvent.click(screen.getByRole("button", { name: "Advanced: JSON" }));
  const json = (await screen.findByLabelText(/JSON/, { selector: "textarea" })) as HTMLTextAreaElement;
  expect(json.value).toContain('"on_exhausted": "fail"');
  fireEvent.click(screen.getByRole("button", { name: "Cancel" }));

  fireEvent.click(screen.getByRole("button", { name: "Discard" }));
  await waitFor(() => expect(screen.queryByText("1 change not saved yet")).toBeNull());
  expect(screen.getByText("Try the next tier up")).toBeTruthy();
});

// Version 2 is active and version 1 is older: a save and a rollback each make the next version active. `rollback`
// and `save`, when given, answer the rollback and the save instead.
function stubTwoVersions(rollback?: () => Promise<Response>, save?: () => Promise<Response>) {
  const saved: any[] = [];
  const rolledBack: any[] = [];
  let active: any = { ...VERSION, version: 2, origin: "edit", edited_by: "dave" };
  vi.stubGlobal("fetch", (url: string, init?: RequestInit) => {
    if (url === "/v1/config") {
      return respond({
        source: "db",
        kinds: [{ kind: "ai_models", title: "AI models", description: "Every model.", version: active.version, edited_by: "dave", created_at: VERSION.created_at }],
      });
    }
    if (url === "/v1/config/ai_models" && init?.method === "PUT") {
      if (save) return save();
      const body = JSON.parse(String(init.body));
      saved.push(body);
      active = { ...VERSION, version: active.version + 1, origin: "edit", document: body.document, note: body.note };
      return respond(active);
    }
    if (url === "/v1/config/ai_models/rollback") {
      if (rollback) return rollback();
      rolledBack.push(JSON.parse(String(init?.body)));
      active = { ...VERSION, version: active.version + 1, origin: "rollback", rolled_back_from: 1 };
      return respond(active);
    }
    if (url === "/v1/config/ai_models") return respond(active);
    if (url === "/v1/config/ai_models/versions") return respond({ versions: [active, VERSION] });
    if (url === "/v1/config/profiles") return respond({ ...VERSION, kind: "profiles", document: { profiles: { "pi-lean": {} } } });
    if (url === "/v1/config/models") return respond({ models: [] });
    if (url === "/v1/config/ai-models") return respond({ jobs: [], known: [] });
    if (url === "/v1/config/embedding-models") return respond({ models: [] });
    return respond({ detail: "not stubbed" }, 404);
  });
  return { saved, rolledBack };
}

// Presses Make active on version 1, then Make active in the dialog that asks, and returns that dialog.
async function makeVersion1Active(): Promise<HTMLElement> {
  fireEvent.click(await screen.findByRole("button", { name: "Make active" }));
  const ask = await screen.findByRole("dialog", { name: "Make version 1 active again?" });
  fireEvent.click(within(ask).getByRole("button", { name: "Make active" }));
  return ask;
}

async function stageOneChange() {
  fireEvent.click(await screen.findByRole("button", { name: "Edit When every model in a tier has failed" }));
  fireEvent.click(await screen.findByRole("option", { name: "Fail the task", hidden: true }));
  expect(await screen.findByText("1 change not saved yet")).toBeTruthy();
}

test("making another version active with changes staged asks first, and Discard drops them before the rollback", async () => {
  const { rolledBack } = stubTwoVersions();
  renderPage();
  await stageOneChange();

  await makeVersion1Active();
  const prompt = await screen.findByRole("dialog", { name: "Save your changes?" });
  expect(rolledBack).toHaveLength(0);
  fireEvent.click(within(prompt).getByRole("button", { name: "Discard" }));

  await waitFor(() => expect(rolledBack).toEqual([{ version: 1 }]));
  await waitFor(() => expect(screen.queryByText(/changes? to version/)).toBeNull());
  expect(screen.getByText("Try the next tier up")).toBeTruthy();
  await waitFor(() => expect(screen.queryByRole("dialog", { name: "Make version 1 active again?" })).toBeNull());
});

test("Keep editing in the prompt before a rollback makes nothing active, keeps the changes and closes the dialog", async () => {
  const { rolledBack } = stubTwoVersions();
  renderPage();
  await stageOneChange();

  await makeVersion1Active();
  fireEvent.click(within(await screen.findByRole("dialog", { name: "Save your changes?" })).getByRole("button", { name: "Keep editing" }));

  await waitFor(() => expect(screen.queryByRole("dialog", { name: "Make version 1 active again?" })).toBeNull());
  expect(rolledBack).toHaveLength(0);
  expect(screen.getByText("1 change not saved yet")).toBeTruthy();
});

test("Save in the prompt before a rollback opens the review, and the rollback goes ahead only after the reviewed save", async () => {
  const { saved, rolledBack } = stubTwoVersions();
  renderPage();
  await stageOneChange();

  await makeVersion1Active();
  fireEvent.click(within(await screen.findByRole("dialog", { name: "Save your changes?" })).getByRole("button", { name: "Save" }));

  // Closing the review saves nothing and rolls nothing back: the prompt comes back, says nothing was sent, and the
  // changes stay staged.
  fireEvent.click(within(await screen.findByRole("dialog", { name: "Save version 3" })).getByRole("button", { name: "Back to editing" }));
  const prompt = await screen.findByRole("dialog", { name: "Save your changes?" });
  expect((await within(prompt).findByTestId("action-failed")).textContent).toBe("Muxxy sent nothing, so it saved nothing. Keep editing, or press Save again.");
  expect(saved).toHaveLength(0);
  expect(rolledBack).toHaveLength(0);
  expect(screen.getByText("1 change not saved yet")).toBeTruthy();

  fireEvent.click(within(prompt).getByRole("button", { name: "Save" }));
  const review = await screen.findByRole("dialog", { name: "Save version 3" });
  fireEvent.change(within(review).getByLabelText("Note"), { target: { value: "fail, not escalate" } });
  fireEvent.click(within(review).getByRole("button", { name: "Save as version 3" }));

  await waitFor(() => expect(saved).toHaveLength(1));
  expect(saved[0]).toMatchObject({ note: "fail, not escalate", document: { router: { on_exhausted: "fail" } } });
  await waitFor(() => expect(rolledBack).toEqual([{ version: 1 }]));
});

test("closing the review after a save that got no answer tells the prompt Muxxy may have saved, never that it sent nothing", async () => {
  const { rolledBack } = stubTwoVersions(undefined, () => Promise.reject(new TypeError("Failed to fetch")));
  renderPage();
  await stageOneChange();

  await makeVersion1Active();
  fireEvent.click(within(await screen.findByRole("dialog", { name: "Save your changes?" })).getByRole("button", { name: "Save" }));
  const review = await screen.findByRole("dialog", { name: "Save version 3" });
  fireEvent.click(within(review).getByRole("button", { name: "Save as version 3" }));
  expect((await within(review).findByTestId("action-failed")).textContent).toContain(CHECK_FIRST);

  fireEvent.click(within(review).getByRole("button", { name: "Back to editing" }));
  const prompt = await screen.findByRole("dialog", { name: "Save your changes?" });
  const failed = await within(prompt).findByTestId("action-failed");
  expect(failed.textContent).toContain(CHECK_FIRST);
  expect(failed.textContent).not.toContain("sent nothing");
  expect(rolledBack).toHaveLength(0);
});

test("saving shows busy in the same frame as the press", async () => {
  let release!: (response: Response) => void;
  const held = new Promise<Response>((resolve) => {
    release = resolve;
  });
  stub(() => held);
  renderPage();

  fireEvent.click(await screen.findByRole("button", { name: "Edit When every model in a tier has failed" }));
  fireEvent.click(await screen.findByRole("option", { name: "Fail the task", hidden: true }));
  fireEvent.click(await screen.findByRole("button", { name: "Review and save" }));
  const save = await screen.findByRole("button", { name: "Save as version 2" });
  fireEvent.click(save);
  expect((save as HTMLButtonElement).disabled).toBe(true);
  expect((screen.getByRole("button", { name: "Back to editing" }) as HTMLButtonElement).disabled).toBe(true);

  release(await respond({ ...VERSION, version: 2 }));
  await waitFor(() => expect(screen.queryByRole("button", { name: "Save as version 2" })).toBeNull());
});

test("a refused rollback keeps its dialog open, busy until the answer, then shows the reasons and the next step in it", async () => {
  const reasons = ["the selected version is no longer available", "save the active version first"];
  let release!: () => void;
  const answered = new Promise<void>((resolve) => {
    release = resolve;
  });
  stubTwoVersions(() => answered.then(() => respond({ detail: { reasons } }, 422)));
  renderPage();

  const ask = await makeVersion1Active();
  const confirm = within(ask).getByRole("button", { name: "Make active" }) as HTMLButtonElement;
  expect(confirm.disabled).toBe(true);
  expect((within(ask).getByRole("button", { name: "Keep current" }) as HTMLButtonElement).disabled).toBe(true);

  release();
  const failed = await within(ask).findByTestId("confirm-failed");
  expect(failed.textContent).toContain(reasons[0]);
  expect(failed.textContent).toContain(reasons[1]);
  expect(failed.textContent).toContain("Nothing changed. Try again, or close this and fix what the message names.");
  expect(screen.getByRole("dialog", { name: "Make version 1 active again?" })).toBe(ask);
  // The reasons show in the dialog alone, not again at the top of the panel.
  expect(screen.getAllByText(new RegExp(reasons[0]))).toHaveLength(1);
});

test("a save refused with no reasons says why and what to do next beside Save, and the review stays open", async () => {
  stub(() => respond({ detail: "Only an admin can change the configuration." }, 403));
  renderPage();

  await stageOneChange();
  fireEvent.click(screen.getByRole("button", { name: "Review and save" }));
  fireEvent.click(await screen.findByRole("button", { name: "Save as version 2" }));

  const review = await screen.findByRole("dialog", { name: "Save version 2" });
  const failed = await within(review).findByTestId("action-failed");
  expect(failed.textContent).toContain("Only an admin can change the configuration. Nothing changed.");
  expect(screen.getAllByText(/Only an admin can change the configuration/)).toHaveLength(1);
  expect(screen.getByText("1 change not saved yet")).toBeTruthy();
});

test("a read-only view of the repositories reads neither the App's repositories nor a repo's checks, and shows no error", async () => {
  const asked: string[] = [];
  const repos = { ...VERSION, kind: "repos", document: { repos: { "o/r": { default_checks: ["make test"], deploy_check: "deploy" } } } };
  vi.stubGlobal("fetch", (url: string) => {
    asked.push(url);
    if (url === "/v1/config/repos") return respond(repos);
    if (url === "/v1/config/repos/versions") return respond({ versions: [repos] });
    return respond({ detail: "Only an admin can list them." }, 403);
  });
  render(
    <MantineProvider theme={theme}>
      <MemoryRouter>
        <AdminProvider value={false}>
          <KindPanel summary={{ kind: "repos", title: "Repositories", description: "Repos.", version: 1, edited_by: "seed", created_at: VERSION.created_at }} maxSandboxes={null} />
        </AdminProvider>
      </MemoryRouter>
    </MantineProvider>,
  );

  expect(await screen.findByTestId("read-only")).toBeTruthy();
  expect(screen.getAllByText("deploy").length).toBeGreaterThan(0);
  await new Promise((resolve) => setTimeout(resolve, 20));
  expect(asked.filter((url) => url === "/v1/repos/available" || url.endsWith("/checks"))).toEqual([]);
  expect(screen.queryByText(/could not list the repositories you can add/)).toBeNull();
  expect(screen.queryByText(/Only an admin can list them/)).toBeNull();
});

test("a refused save shows a profile field's reason beside that field, not under the profile name", async () => {
  stub(() => respond({ detail: { reasons: ["pi-lean: resources.memory_gb must be a positive number", "pi-lean: a reason about the whole profile"] } }, 422));
  renderPage();

  fireEvent.click(await screen.findByRole("tab", { name: /Harness profiles/ }));
  fireEvent.click(await screen.findByRole("button", { name: "Edit vCPU of pi-lean" }));
  const cpu = screen.getByLabelText("vCPU of pi-lean");
  fireEvent.change(cpu, { target: { value: "2" } });
  fireEvent.keyDown(cpu, { key: "Enter" });
  expect(await screen.findByText("1 change not saved yet")).toBeTruthy();
  fireEvent.click(screen.getByRole("button", { name: "Review and save" }));
  fireEvent.click(await screen.findByRole("button", { name: "Save as version 2" }));

  // The review says why it was refused; behind it the reason sits beside the value it is about.
  await screen.findByTestId("review-refused");
  const row = within(screen.getByTestId("profile-pi-lean"));
  const reason = row.getByText("pi-lean: resources.memory_gb must be a positive number");
  const cells = within(screen.getByTestId("profile-pi-lean")).getAllByRole("cell");
  // Profile, Tools, Skills, Limits, Resources: the reason sits in the Resources cell.
  expect(cells[4].contains(reason)).toBe(true);
  expect(cells[0].contains(reason)).toBe(false);
  expect(within(cells[0]).getByText("pi-lean: a reason about the whole profile")).toBeTruthy();
  expect(screen.getByText("1 change not saved yet")).toBeTruthy();
});

test("a profile is added and removed from the table, each staged", async () => {
  stub(() => respond({}));
  renderPage();

  fireEvent.click(await screen.findByRole("tab", { name: /Harness profiles/ }));
  fireEvent.change(await screen.findByLabelText("New profile name"), { target: { value: "pi-fast" } });
  fireEvent.click(screen.getByRole("button", { name: "Add profile" }));
  expect(await screen.findByTestId("profile-pi-fast")).toBeTruthy();
  fireEvent.click(screen.getByRole("button", { name: "Remove profile pi-careful" }));

  expect(await screen.findByText("2 changes not saved yet")).toBeTruthy();
  expect(screen.queryByTestId("profile-pi-careful")).toBeNull();
});

test("a tier's name edits in place, and a rename carries the default tier with it as one change", async () => {
  stub(() => respond({}));
  renderPage();

  fireEvent.click(await screen.findByRole("button", { name: "Edit Name of tier 1" }));
  const name = screen.getByLabelText("Name of tier 1");
  fireEvent.change(name, { target: { value: "small" } });
  fireEvent.keyDown(name, { key: "Enter" });

  expect(await screen.findByText("2 changes not saved yet")).toBeTruthy();
  fireEvent.click(screen.getByRole("button", { name: "Advanced: JSON" }));
  const json = (await screen.findByLabelText(/JSON/, { selector: "textarea" })) as HTMLTextAreaElement;
  expect(JSON.parse(json.value)).toMatchObject({ router: { default_tier: "small", tiers: [{ name: "small" }] } });
});

test("Advanced: JSON refuses a document whose shape the view can't show, and stages nothing", async () => {
  stub(() => respond({}));
  renderPage();

  fireEvent.click(await screen.findByRole("button", { name: "Advanced: JSON" }));
  const json = await screen.findByLabelText(/JSON/, { selector: "textarea" });
  fireEvent.change(json, { target: { value: '{"allowed": [], "jobs": {}, "router": {"tiers": "standard", "default_tier": "standard"}}' } });
  fireEvent.click(screen.getByRole("button", { name: "Apply" }));

  expect(await screen.findByText(/Not applied: router.tiers must be a list/)).toBeTruthy();
  fireEvent.click(screen.getByRole("button", { name: "Cancel" }));
  expect(screen.queryByText(/changes? to version 1/)).toBeNull();
  expect(screen.getByText("Tier 1")).toBeTruthy();
});


test("a tab that is not there opens the first one, never an empty page", async () => {
  stub(() => respond({}));
  render(
    <MantineProvider theme={theme}>
      <MemoryRouter initialEntries={["/config?kind=no_such_tab"]}>
        <ConfigPage />
      </MemoryRouter>
    </MantineProvider>,
  );
  expect((await screen.findByRole("tab", { name: "AI models" })).getAttribute("aria-selected")).toBe("true");
});
