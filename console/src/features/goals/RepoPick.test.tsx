import { render, screen } from "@testing-library/react";
import { MantineProvider } from "@mantine/core";
import { MemoryRouter } from "react-router-dom";
import { afterEach, expect, test, vi } from "vitest";
import { RepoPick } from "./RepoPick";

afterEach(() => vi.unstubAllGlobals());

function shown(connection: object) {
  vi.stubGlobal(
    "fetch",
    vi.fn(async () => new Response(JSON.stringify(connection), { status: 200, headers: { "Content-Type": "application/json" } })),
  );
  render(
    <MantineProvider>
      <MemoryRouter>
        <RepoPick offered={[]} value={[]} onChange={() => {}} />
      </MemoryRouter>
    </MantineProvider>,
  );
}

test("on one machine, no repository yet says where to add one and offers no connection", async () => {
  shown({ enabled: false, why_off: "", as_person: true, state: "none", connected: false, login: null, scopes: "", connected_at: null, owners: [] });
  const link = await screen.findByRole("link", { name: "Repos, Settings" });
  expect(link.getAttribute("href")).toBe("/repos?tab=settings&add=1");
  expect(screen.queryByRole("button", { name: /Connect GitHub/ })).toBeNull();
});

test("anywhere else, no repository yet offers the connection", async () => {
  shown({ enabled: true, why_off: null, as_person: false, state: "none", connected: false, login: null, scopes: "", connected_at: null, owners: [] });
  expect(await screen.findByRole("button", { name: /Connect GitHub/ })).toBeTruthy();
});
