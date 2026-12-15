import { fireEvent, render, screen, within } from "@testing-library/react";
import { AdminProvider } from "../../components/Role";
import { MantineProvider } from "@mantine/core";
import { MemoryRouter, Route, Routes, useLocation } from "react-router-dom";
import { afterEach, beforeEach, expect, test, vi } from "vitest";
import { theme } from "../../theme";
import type { RepoHealth } from "../../api";
import { ReposPage } from "./ReposPage";
import { FailingCount, RepoMarker } from "./RepoMarker";
import { forgetRepoHealth } from "./health";
import { READS_AGAIN } from "../../data";

const RED: RepoHealth = {
  repo: "acme/api", registered: false, default_checks: [], deploy_check: "",
  base: { state: "failing", commit: "4c1e9d0aaaa", checks: [{ command: "npm test", passed: false, on: "sandbox" }], failing: ["npm test"], goal_id: "g-1", found_by: "Add CSV export" },
  fix: { asked: false, goal_id: "g-1", ref: "mh:1", task_id: "t-fix", open: true },
  usual_seconds: 500, reruns: [{ check: "integration tests", times: 4 }],
  goals: [{ id: "g-1", title: "Add CSV export" }], tasks: 2, pulls: 1, live: null,
};
const GREEN: RepoHealth = {
  repo: "acme/web", registered: true, default_checks: ["uv run ruff check ."], deploy_check: "deploy",
  base: { state: "passing", commit: "49dcecd0000", checks: [{ command: "uv run ruff check .", passed: true, on: "code_host" }], failing: [], goal_id: "", found_by: "" },
  fix: null, usual_seconds: 315, reruns: [], goals: [{ id: "g-2", title: "Tidy the docs" }], tasks: 3, pulls: 2,
  live: { task_id: "t-9", title: "Plan page: an answer field", at: "2026-11-28T12:00:00Z", deploy_check: "deploy" },
};
const IDLE: RepoHealth = { ...GREEN, repo: "acme/idle", base: null, goals: [], tasks: 0, pulls: 0, live: null, deploy_check: "" };

function Where() {
  const at = useLocation();
  return <div data-testid="where">{at.pathname + at.search}</div>;
}

function serve(repos: RepoHealth[]) {
  vi.stubGlobal("fetch", (url: string) => {
    const body = url.startsWith("/v1/repos/health")
      ? { repos, failing: repos.filter((r) => r.base?.state === "failing").length }
      : url.startsWith("/v1/config")
        ? { kinds: [], source: "db" }
        : {};
    return Promise.resolve(new Response(JSON.stringify(body), { status: 200, headers: { "Content-Type": "application/json" } }));
  });
}

function show(at = "/repos") {
  render(
    <MantineProvider theme={theme}>
      <MemoryRouter initialEntries={[at]}>
        <Routes>
          <Route path="*" element={<><ReposPage /><FailingCount /><RepoMarker repo="ACME/api" /><Where /></>} />
        </Routes>
      </MemoryRouter>
    </MantineProvider>,
  );
}

beforeEach(forgetRepoHealth);
afterEach(() => vi.unstubAllGlobals());

test("each repo shows its checks on the main branch, what last went live and its open goals as a list", async () => {
  serve([RED, GREEN, IDLE]);
  show();

  const red = within(await screen.findByTestId("repo-health-acme/api"));
  expect(red.getByTestId("repo-base").textContent).toBe("1 check fails on the default branch, a fix is running");
  expect(red.getByText("npm test")).toBeTruthy();
  expect(red.getByText('on commit 4c1e9d0, found while working on "Add CSV export"')).toBeTruthy();
  expect(red.getByText("Usually 8m 20s")).toBeTruthy();
  expect(red.getByText("integration tests was run again 4 times this week")).toBeTruthy();
  // The goals are a list of goals, each a link with its status, under a title that says what they are.
  const goals = within(red.getByTestId("repo-goals-acme/api"));
  expect(goals.getByText("Open goals in this repo")).toBeTruthy();
  expect(red.queryByText("Work here")).toBeNull();
  expect(goals.getAllByRole("row").length).toBeGreaterThan(0);
  expect(red.getByText("2 tasks running, 1 open pull request")).toBeTruthy();
  expect(red.getByRole("link", { name: "Open the fix task" }).getAttribute("href")).toBe("/tasks/t-fix");
  expect(red.getByRole("link", { name: "Name the deploy job" }).getAttribute("href")).toBe("/repos?tab=settings&repo=acme%2Fapi");

  const green = within(screen.getByTestId("repo-health-acme/web"));
  expect(green.getByTestId("repo-base").textContent).toBe("Checks pass on the default branch");
  expect(green.getByText("The checks passed on GitHub")).toBeTruthy();
  expect(green.getByRole("link", { name: "Plan page: an answer field" }).getAttribute("href")).toBe("/tasks/t-9");
  expect(green.getByText("uv run ruff check .")).toBeTruthy();
  expect(green.getByRole("link", { name: "Edit settings" })).toBeTruthy();

  const idle = within(screen.getByTestId("repo-health-acme/idle"));
  // No pill that reads as a fault or a button: a line that says why there is no result and what makes one.
  expect(idle.queryByText("Not checked yet")).toBeNull();
  expect(idle.getByTestId("repo-unchecked-acme/idle").textContent).toBe("The checks have not run on the newest commit yet. Muxxy runs them when the next task starts in this repo.");
  // A repo no open goal uses has no goals section: no line that only says the list is empty.
  expect(idle.queryByText("Open goals in this repo")).toBeNull();
  expect(idle.queryByText("No open goal uses this repo.")).toBeNull();
});

test("the sidebar counts the failing repos, and the marker beside a repo reads the same health", async () => {
  serve([RED, GREEN]);
  show();

  expect((await screen.findByTestId("repos-failing")).textContent).toBe("1 failing");
  // The marker finds the repo whatever the case of its name, and leads to the Repos page.
  const markers = await screen.findAllByTestId("repo-base");
  expect(markers.at(-1)?.textContent).toBe("1 check fails on the default branch, a fix is running");
  expect(markers.at(-1)?.closest("a")?.getAttribute("href")).toBe("/repos");
});

test("Settings is a tab of the page, and Add repository opens it with its dialog", async () => {
  serve([GREEN]);
  show();

  await screen.findByTestId("repo-health-acme/web");
  fireEvent.click(screen.getByRole("link", { name: "Add repository" }));
  expect(screen.getByTestId("where").textContent).toBe("/repos?tab=settings&add=1");
  expect(screen.getByRole("tab", { name: "Settings" }).getAttribute("aria-selected")).toBe("true");
  fireEvent.click(screen.getByRole("tab", { name: "Health" }));
  expect(screen.getByTestId("where").textContent).toBe("/repos");
});

test.each([true, false])("Activity is a tab with its own address, for a sysadmin or anyone (sysadmin: %s)", async (admin) => {
  vi.stubGlobal("fetch", (url: string) => {
    const body = url.startsWith("/v1/activity") ? { days: 91, total: 0, left_out: 0, repos: [], prs: [] } : { repos: [GREEN], failing: 0 };
    return Promise.resolve(new Response(JSON.stringify(body), { status: 200, headers: { "Content-Type": "application/json" } }));
  });
  render(
    <MantineProvider theme={theme}>
      <MemoryRouter initialEntries={["/repos?tab=activity"]}>
        <AdminProvider value={admin}><ReposPage /><Where /></AdminProvider>
      </MemoryRouter>
    </MantineProvider>,
  );
  expect(await screen.findByTestId("no-repo-activity")).toBeTruthy();
  expect(screen.getByRole("tab", { name: "Activity" }).getAttribute("aria-selected")).toBe("true");
  fireEvent.click(screen.getByRole("tab", { name: "Health" }));
  expect(await screen.findByTestId("repo-health-acme/web")).toBeTruthy();
  expect(screen.getByTestId("where").textContent).toBe("/repos");
  fireEvent.click(screen.getByRole("tab", { name: "Activity" }));
  expect(screen.getByTestId("where").textContent).toBe("/repos?tab=activity");
});

test("with no repo it says when one shows here", async () => {
  serve([]);
  show();
  expect((await screen.findByTestId("no-repo-health")).textContent).toContain("once a goal works in it, or once it has settings");
});

test("health that cannot be read says why once, and that the page tries again by itself", async () => {
  vi.stubGlobal("fetch", () => Promise.resolve(new Response(JSON.stringify({ detail: "The planner is restarting. Try again." }), { status: 503, headers: { "Content-Type": "application/json" } })));
  show();
  const alert = await screen.findByTestId("error-alert");
  expect(alert.textContent).toContain("The planner is restarting. Try again.");
  expect(alert.textContent).not.toContain("Reload the page");
  expect(alert.textContent).toContain(READS_AGAIN);
  expect(alert.textContent).not.toContain("..");
  expect(within(alert).getByRole("button", { name: "Reload to try again" })).toBeTruthy();
});

test("under a repo picker only the chosen repos whose base fails are named, with their marker", async () => {
  const { FailingBases } = await import("./RepoMarker");
  serve([RED, GREEN]);
  render(
    <MantineProvider theme={theme}>
      <MemoryRouter>
        <FailingBases repos={["acme/api", "acme/web", "acme/unknown"]} />
      </MemoryRouter>
    </MantineProvider>,
  );
  const lines = await screen.findByTestId("failing-bases");
  expect(lines.textContent).toContain("acme/api");
  expect(lines.textContent).not.toContain("acme/web");
  expect(lines.textContent).toContain("Muxxy tells its tasks which checks already fail");
});

test("a user who is not a sysadmin sees each repo's health and their own way to set checks, and no registry settings", async () => {
  serve([GREEN]);
  render(
    <MantineProvider theme={theme}>
      <MemoryRouter initialEntries={["/repos?tab=settings"]}>
        <AdminProvider value={false}>
          <ReposPage />
        </AdminProvider>
      </MemoryRouter>
    </MantineProvider>,
  );
  const box = within(await screen.findByTestId("repo-health-acme/web"));
  expect(box.getByRole("link", { name: "Set your own checks" }).getAttribute("href")).toBe("/settings");
  expect(screen.queryByRole("tab", { name: "Settings" })).toBeNull();
  expect(screen.queryByRole("link", { name: /Add repository/ })).toBeNull();
});

test("the last deploy is the deploy job's newest run on the default branch, whoever merged", async () => {
  serve([{ ...GREEN, live: null, deployed: { check: "deploy to Google Cloud", state: "passed", at: "2026-11-29T16:20:00Z", url: "https://github.com/acme/web/actions/runs/1", sha: "8eab9b4c0", title: "fix/plain-text: every screen says what it shows (#773)" } }]);
  show();
  const box = within(await screen.findByTestId("repo-health-acme/web"));
  expect(box.getByText("Last deploy")).toBeTruthy();
  expect(box.getByText("fix/plain-text: every screen says what it shows (#773)")).toBeTruthy();
  expect(box.getByText(/^Deployed, /)).toBeTruthy();
  expect(box.getByRole("link", { name: "Deploy log" }).getAttribute("href")).toBe("https://github.com/acme/web/actions/runs/1");
  expect(box.queryByText(/cannot tell when a change goes live/)).toBeNull();
});

test("a deploy that stopped before it finished says so with no alarm, and only a failed one is red", async () => {
  const deployed = { check: "deploy to Google Cloud", state: "stopped" as const, at: "2026-11-29T16:20:00Z", url: "https://github.com/acme/web/actions/runs/1", sha: "8eab9b4c0", title: "a change" };
  serve([{ ...GREEN, live: null, deployed }]);
  show();
  const box = within(await screen.findByTestId("repo-health-acme/web"));
  const said = box.getByText(/^The deploy stopped before it finished, /);
  expect(said.getAttribute("style") ?? "").not.toContain("red");
  expect(box.queryByText(/The deploy failed/)).toBeNull();
});

// A default branch whose only check that did not pass stopped on a lost runner, as the planner serves it: stopped, with
// the server's sentence for how, and not failing.
const STOPPED: RepoHealth = {
  ...RED,
  base: {
    state: "stopped", commit: "4c1e9d0aaaa", checks: [{ command: "e2e", passed: false, on: "code_host" }], failing: [],
    stopped: [{ command: "e2e", said: "Stopped before finishing: the runner lost communication with the server." }], goal_id: "g-1", found_by: "Add CSV export",
  },
  fix: null,
};

test("a default branch check that stopped shows as stopped in plain gray with the server's words, and is not counted as failing", async () => {
  vi.stubGlobal("fetch", (url: string) => {
    const body = url.startsWith("/v1/repos/health") ? { repos: [STOPPED, GREEN], failing: 0 } : {};
    return Promise.resolve(new Response(JSON.stringify(body), { status: 200, headers: { "Content-Type": "application/json" } }));
  });
  show();

  const box = within(await screen.findByTestId("repo-health-acme/api"));
  const stopped = within(box.getByTestId("base-stopped"));
  expect(stopped.getByText("These checks stopped on the default branch before they finished:")).toBeTruthy();
  expect(stopped.getByText("e2e")).toBeTruthy();
  expect(stopped.getByText("Stopped before finishing: the runner lost communication with the server.")).toBeTruthy();
  expect(box.queryByText(/These checks fail/)).toBeNull();
  expect(box.queryByText(/The checks passed/)).toBeNull();
  // No alarm: no orange border, no fix offered.
  expect(screen.getByTestId("repo-health-acme/api").getAttribute("style") ?? "").not.toContain("orange");
  expect(box.queryByRole("link", { name: /Fix it|Open the fix task|Open the goal/ })).toBeNull();
  // The marker says it stopped, in gray, and the sidebar counts no failing repo.
  const markers = screen.getAllByTestId("repo-base");
  for (const marker of [box.getByTestId("repo-base"), markers.at(-1)!]) {
    expect(marker.textContent).toBe("1 check stopped on the default branch");
    expect(marker.className + (marker.getAttribute("style") ?? "")).not.toMatch(/orange|green/);
  }
  expect(screen.queryByTestId("repos-failing")).toBeNull();
});

test("beside a failed default branch check, a stopped one is listed apart and only the failure is counted", async () => {
  const both: RepoHealth = {
    ...RED,
    base: {
      ...RED.base!,
      stopped: [{ command: "e2e", said: "Stopped at its 10-minute time limit." }],
    },
  };
  // A planner that counted the stopped base too is bound by the bases it marks failing (health.ts).
  vi.stubGlobal("fetch", (url: string) => {
    const body = url.startsWith("/v1/repos/health") ? { repos: [both, { ...STOPPED, repo: "acme/stopped" }], failing: 2 } : {};
    return Promise.resolve(new Response(JSON.stringify(body), { status: 200, headers: { "Content-Type": "application/json" } }));
  });
  render(
    <MantineProvider theme={theme}>
      <MemoryRouter>
        <ReposPage />
        <FailingCount />
      </MemoryRouter>
    </MantineProvider>,
  );

  const box = within(await screen.findByTestId("repo-health-acme/api"));
  expect(box.getByText("These checks fail on the default branch:")).toBeTruthy();
  expect(box.getByText("npm test")).toBeTruthy();
  const stopped = within(box.getByTestId("base-stopped"));
  expect(stopped.getByText("These checks stopped before they finished:")).toBeTruthy();
  expect(stopped.getByText("Stopped at its 10-minute time limit.")).toBeTruthy();
  expect(box.getByTestId("repo-base").textContent).toBe("1 check fails on the default branch, a fix is running");
  expect((await screen.findByTestId("repos-failing")).textContent).toBe("1 failing");
});
