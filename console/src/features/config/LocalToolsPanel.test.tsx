import { fireEvent, render, screen, waitFor } from "@testing-library/react";
import { MantineProvider } from "@mantine/core";
import { afterEach, expect, test, vi } from "vitest";
import { LocalToolsPanel } from "./LocalToolsPanel";
import { theme } from "../../theme";

afterEach(() => vi.unstubAllGlobals());

const json = (body: unknown, status = 200) => new Response(JSON.stringify(body), { status, headers: { "content-type": "application/json" } });

const CLAUDE = { tool: "claude", label: "Claude Code", engine: "cli-claude", state: "ready", version: "2.1.0", said: "", models: [{ id: "opus", label: "Opus", pair: "cli-claude:opus" }], models_said: "" };
const CODEX = { tool: "codex", label: "Codex", engine: "cli-codex", state: "signed_out", version: "0.170.0", said: "Codex is not signed in. Run codex login in a terminal and sign in, then check again.", models: [], models_said: "" };

function serve(first: unknown, checked: unknown = first) {
  const asked: string[] = [];
  vi.stubGlobal("fetch", async (path: string, init?: RequestInit) => {
    asked.push(`${init?.method ?? "GET"} ${path}`);
    return json(init?.method === "POST" ? checked : first);
  });
  return asked;
}

function show() {
  render(
    <MantineProvider theme={theme}>
      <LocalToolsPanel />
    </MantineProvider>,
  );
}

test("each tool shows its state, and one that is not ready says what to do", async () => {
  serve({ enabled: true, tools: [CLAUDE, CODEX] });
  show();
  expect(await screen.findByText("Claude Code")).toBeTruthy();
  expect(screen.getByText("Ready")).toBeTruthy();
  expect(screen.getByText("Offers 1 model.")).toBeTruthy();
  expect(screen.getByText("Signed out")).toBeTruthy();
  expect(screen.getByText(CODEX.said)).toBeTruthy();
});

test("Check again asks the tools now and shows what they answer", async () => {
  const asked = serve({ enabled: true, tools: [CODEX] }, { enabled: true, tools: [{ ...CODEX, state: "ready", said: "" }] });
  show();
  fireEvent.click(await screen.findByRole("button", { name: "Check again" }));
  await waitFor(() => expect(screen.getByText("Ready")).toBeTruthy());
  expect(asked).toContain("POST /v1/config/local-tools/check");
});

test("a deployment that does not use the tools shows nothing", async () => {
  const asked = serve({ enabled: false, tools: [] });
  show();
  await waitFor(() => expect(asked.length).toBeGreaterThan(0));
  expect(screen.queryByTestId("local-tools")).toBeNull();
});
