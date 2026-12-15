import { useState } from "react";
import { fireEvent, render, screen, waitFor } from "@testing-library/react";
import { MantineProvider } from "@mantine/core";
import { expect, test } from "vitest";
import { systemSlots, TaskPolicyView, viewOnly, type Staging } from "./ConfigViews";
import { isChanged, setIn } from "./staging";
import { theme } from "../../theme";

const POLICY = { max_parallel: 6, system_parallel: 1, review: { reviewers: ["harness:pi-review/claude:claude-opus-5-5"], max_rounds: 3 } };

test("the task policy shows its parallel limit beside the VM's ceiling", () => {
  render(
    <MantineProvider theme={theme}>
      <TaskPolicyView policy={POLICY} maxSandboxes={8} />
    </MantineProvider>,
  );
  expect(screen.getByText("6 at a time, across all goals")).toBeTruthy();
  expect(screen.getByText(/At most 7: the 8 sandboxes this deployment's VM can run, less the 1 kept for system health/)).toBeTruthy();
  expect(screen.getByText("1 at a time")).toBeTruthy();
  // The reviewers are under AI models.
  expect(screen.queryByText("claude:claude-opus-5-5")).toBeNull();
});

function Staged() {
  const [document, setDocument] = useState<Record<string, any>>(POLICY);
  const staging: Staging = { document, original: POLICY, stage: (path, value) => setDocument(setIn(document, path, value)), reasons: () => [] };
  return (
    <>
      <TaskPolicyView policy={document} maxSandboxes={8} staging={staging} />
      <span>{isChanged(POLICY, document, ["max_parallel"]) ? "staged" : "not staged"}</span>
    </>
  );
}

test("the parallel limit edits in place, refused above the VM's ceiling less the system slots and staged within it", async () => {
  render(
    <MantineProvider theme={theme}>
      <Staged />
    </MantineProvider>,
  );
  fireEvent.click(screen.getByRole("button", { name: "Edit Parallel tasks" }));
  fireEvent.change(screen.getByLabelText("Parallel tasks"), { target: { value: "8" } });
  fireEvent.keyDown(screen.getByLabelText("Parallel tasks"), { key: "Enter" });
  expect(await screen.findByText("At most 7")).toBeTruthy();

  fireEvent.change(screen.getByLabelText("Parallel tasks"), { target: { value: "7" } });
  fireEvent.keyDown(screen.getByLabelText("Parallel tasks"), { key: "Enter" });
  expect(await screen.findByText("7 at a time, across all goals")).toBeTruthy();
  await waitFor(() => expect(screen.getByText("staged")).toBeTruthy());
  expect(screen.getByText("not saved")).toBeTruthy();
});

test("the budget policy is a switch: stop at budgets, or track spend only", async () => {
  render(
    <MantineProvider theme={theme}>
      <Staged />
    </MantineProvider>,
  );
  expect(screen.getByText("A task stops at its spend limit. A goal stops when it has spent its budget plus its allowed overage, which is 10% unless the goal sets another.")).toBeTruthy();
  fireEvent.click(screen.getByRole("switch", { name: /Budget policy|Stop at budgets/ }));
  expect(await screen.findByText(/A task still stops at the most any one task may spend/)).toBeTruthy();
  expect(screen.getByText("Track spend only")).toBeTruthy();
});

test("the writing pass is a switch, on unless the policy turns it off", async () => {
  render(
    <MantineProvider theme={theme}>
      <Staged />
    </MantineProvider>,
  );
  expect(screen.getByText("Check text before Muxxy posts it")).toBeTruthy();
  fireEvent.click(screen.getByRole("switch", { name: /Writing pass|Check text before Muxxy posts it/ }));
  expect(await screen.findByText("Post text unchecked")).toBeTruthy();
  expect(screen.getByText(/Muxxy posts text without checking or rewriting it/)).toBeTruthy();
});

test("every name on the task policy tab has an info tip", () => {
  render(
    <MantineProvider theme={theme}>
      <TaskPolicyView policy={POLICY} maxSandboxes={8} />
    </MantineProvider>,
  );
  const names = Array.from(document.querySelectorAll("th"));
  expect(names.length).toBeGreaterThan(0);
  for (const th of names) {
    expect(th.querySelector("button[aria-label^='What ']"), th.textContent ?? "").toBeTruthy();
  }
});

test("the system health slots edit in place within what the parallel tasks leave", async () => {
  render(
    <MantineProvider theme={theme}>
      <Staged />
    </MantineProvider>,
  );
  fireEvent.click(screen.getByRole("button", { name: "Edit System health tasks" }));
  fireEvent.change(screen.getByLabelText("System health tasks"), { target: { value: "3" } });
  fireEvent.keyDown(screen.getByLabelText("System health tasks"), { key: "Enter" });
  expect(await screen.findByText("At most 2")).toBeTruthy();
  fireEvent.change(screen.getByLabelText("System health tasks"), { target: { value: "0" } });
  fireEvent.keyDown(screen.getByLabelText("System health tasks"), { key: "Enter" });
  expect(await screen.findByText("None: system health starts no tasks")).toBeTruthy();
});

test("a policy naming no system health slots shows what the server keeps, even when the VM has room for fewer", () => {
  const unnamed = { max_parallel: 7, review: POLICY.review };
  render(
    <MantineProvider theme={theme}>
      <TaskPolicyView policy={unnamed} maxSandboxes={8} systemDefault={2} />
    </MantineProvider>,
  );
  expect(screen.getByText("2 at a time")).toBeTruthy();
  expect(screen.getByText(/At most 6: the 8 sandboxes this deployment's VM can run, less the 2 kept for system health/)).toBeTruthy();
  // A policy that names its slots keeps them; the console has no default of its own.
  expect(systemSlots({ max_parallel: 12, system_parallel: 0 }, 2)).toBe(0);
  expect(systemSlots({ max_parallel: 12 }, 3)).toBe(3);
  expect(systemSlots({ max_parallel: 12 }, null)).toBeNull();
});

test("when the server does not say what a policy naming none keeps, the view says it is not known", () => {
  render(
    <MantineProvider theme={theme}>
      <TaskPolicyView policy={{ max_parallel: 7, review: POLICY.review }} maxSandboxes={8} systemDefault={null} />
    </MantineProvider>,
  );
  expect(screen.getByText("Not known. Reload the page.")).toBeTruthy();
});

// The staged document, shown beside the view so a test reads what a control staged.
function StagedRemedies() {
  const [document, setDocument] = useState<Record<string, any>>(POLICY);
  const staging: Staging = { document, original: POLICY, stage: (path, value) => setDocument(setIn(document, path, value)), reasons: () => [] };
  return (
    <>
      <TaskPolicyView policy={document} maxSandboxes={8} staging={staging} />
      <span data-testid="remedies">{JSON.stringify(document.remedies ?? {})}</span>
    </>
  );
}

const stagedRemedies = () => JSON.parse(screen.getByTestId("remedies").textContent ?? "{}");

test("the retry switch turns the Task Manager's retry of a failed task off and on", async () => {
  render(
    <MantineProvider theme={theme}>
      <StagedRemedies />
    </MantineProvider>,
  );
  const retry = screen.getByRole("switch", { name: "Retry a failed task" });
  expect((retry as HTMLInputElement).checked).toBe(true);
  expect(screen.getByText(/Muxxy runs the task again\. Each retry waits longer than the last/)).toBeTruthy();

  fireEvent.click(retry);
  await waitFor(() => expect(stagedRemedies()).toEqual({ retry: 0 }));
  expect(screen.getByText(/When a problem outside a task stops it, the task waits for you/)).toBeTruthy();

  fireEvent.click(screen.getByRole("switch", { name: "Retry a failed task" }));
  await waitFor(() => expect(stagedRemedies()).toEqual({ retry: 1 }));
});

test("the restart checks switch turns closing and reopening a pull request off and on", async () => {
  render(
    <MantineProvider theme={theme}>
      <StagedRemedies />
    </MantineProvider>,
  );
  fireEvent.click(screen.getByRole("switch", { name: "Restart a pull request's checks" }));
  await waitFor(() => expect(stagedRemedies()).toEqual({ restart_checks: 0 }));
  expect(screen.getByText("When a pull request's required checks never start, the task waits for you. A check that runs again uses the workflow files it started with.")).toBeTruthy();

  fireEvent.click(screen.getByRole("switch", { name: "Restart a pull request's checks" }));
  await waitFor(() => expect(stagedRemedies()).toEqual({ restart_checks: 1 }));
});

test("the start over field stages a number of tries, and 0 turns it off", async () => {
  render(
    <MantineProvider theme={theme}>
      <StagedRemedies />
    </MantineProvider>,
  );
  fireEvent.click(screen.getByRole("button", { name: "Edit Start over" }));
  fireEvent.change(screen.getByLabelText("Start over"), { target: { value: "2" } });
  fireEvent.keyDown(screen.getByLabelText("Start over"), { key: "Enter" });
  await waitFor(() => expect(stagedRemedies()).toEqual({ start_over: 2 }));
  expect(screen.getByText(/starts the task over, up to 2 times/)).toBeTruthy();

  fireEvent.click(screen.getByRole("button", { name: "Edit Start over" }));
  fireEvent.change(screen.getByLabelText("Start over"), { target: { value: "0" } });
  fireEvent.keyDown(screen.getByLabelText("Start over"), { key: "Enter" });
  await waitFor(() => expect(stagedRemedies()).toEqual({ start_over: 0 }));
  expect(screen.getByText("Off: when fix runs leave a conflict or review findings, the task waits for you")).toBeTruthy();
});

test("a remedy set in the policy shows as set, and one that is on or off reads any number above 0 as on", () => {
  render(
    <MantineProvider theme={theme}>
      <TaskPolicyView policy={{ ...POLICY, remedies: { retry: 0, restart_checks: 2, retry_stronger: 2, fix_again: 0 } }} maxSandboxes={8} />
    </MantineProvider>,
  );
  expect((screen.getByRole("switch", { name: "Retry a failed task" }) as HTMLInputElement).checked).toBe(false);
  expect((screen.getByRole("switch", { name: "Restart a pull request's checks" }) as HTMLInputElement).checked).toBe(true);
  expect(screen.getByText(/on the complex tier, up to 2 times/)).toBeTruthy();
  expect(screen.getByText("Off: a pull request waits for you when review findings remain after its fixes, or a fix round changed nothing and its checks still fail")).toBeTruthy();
});

test("a refused save's reason about a remedy shows in that remedy's row", () => {
  const reasons = (target: string) => (target === "retry" ? ["remedies.retry must be a whole number from 0 to 3"] : []);
  render(
    <MantineProvider theme={theme}>
      <TaskPolicyView policy={POLICY} maxSandboxes={8} staging={{ ...viewOnly(POLICY), readOnly: false, reasons }} />
    </MantineProvider>,
  );
  const row = screen.getByText("remedies.retry must be a whole number from 0 to 3").closest("tr");
  expect(row?.querySelector("th")?.textContent).toContain("Retry a failed task");
});
