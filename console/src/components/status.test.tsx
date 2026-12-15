import { render, screen, within } from "@testing-library/react";
import { MantineProvider } from "@mantine/core";
import { MemoryRouter } from "react-router-dom";
import { expect, test } from "vitest";
import { STATUSES, statusWords } from "./status";
import { StatusBadge } from "./ui";
import { statusOf } from "../features/tasks/shownStatus";
import { stepOwner } from "../features/tasks/owners";
import { StepList } from "../features/tasks/StepList";
import { TaskManagerPanel } from "../features/tasks/TaskManagerPanel";
import type { Task, TaskStanding } from "../api";
import { theme } from "../theme";

// One label, meaning and color for each status, wherever it shows.

test("every status the service has reads as a plain label with what it means", () => {
  const service = ["queued", "blocked", "running", "taken_over", "ready", "review_unresolved", "closed", "failed", "canceled", "planning", "active", "paused", "stalled", "budget_exhausted", "met"];
  for (const status of service) {
    const words = statusWords(status);
    expect(words.label, status).not.toMatch(/_/);
    expect(words.meaning.length, status).toBeGreaterThan(15);
  }
  expect(statusWords("review_unresolved").label).toBe("Review unresolved");
  expect(statusWords("budget_exhausted").label).toBe("Out of budget");
  expect(statusWords("closed").label).toBe("Done");
  // States that are not the same do not look the same.
  const color = (status: string) => STATUSES[status].color;
  expect(new Set([color("queued"), color("blocked"), color("running")]).size).toBe(3);
  expect(color("closed")).not.toBe(color("canceled"));
  // One the table does not hold still reads as words.
  expect(statusWords("some_new_state")).toEqual({ label: "Some new state", meaning: "", color: "gray" });
});

test("a badge shows the label and says its meaning to a screen reader", () => {
  render(<MantineProvider theme={theme}><StatusBadge status="review_unresolved" /></MantineProvider>);
  const badge = screen.getByText("Review unresolved").closest("[data-status]")!;
  expect(badge.getAttribute("data-status")).toBe("review_unresolved");
  expect(badge.getAttribute("aria-label")).toContain("Its page says why and what to do next");
});

// The standings the Task API serves, one for each situation the step has an owner for (moves.step_of). A
// closed task's standing has no owner, and a task that is over names none whatever its record says.
const T = "2026-11-20T22:55:44Z";
const SITUATIONS: { status: string; owner: string; situation: string; step: string; over?: boolean }[] = [
  { status: "queued", owner: "scheduler", situation: "waiting_turn", step: "Waiting to start" },
  { status: "running", owner: "workflow", situation: "running", step: "Running" },
  { status: "running", owner: "workflow", situation: "review_running", step: "Review" },
  { status: "running", owner: "workflow", situation: "merge_waiting", step: "Merge" },
  { status: "running", owner: "supervisor", situation: "checks_missing", step: "Checks" },
  { status: "failed", owner: "supervisor", situation: "failed_retry", step: "Failed" },
  { status: "running", owner: "planner", situation: "goal_not_active", step: "Planning" },
  { status: "ready", owner: "operator", situation: "ready", step: "Waiting for a person" },
  { status: "review_unresolved", owner: "operator", situation: "review_unresolved", step: "Review" },
  { status: "running", owner: "outside", situation: "waits_on_outside", step: "Waiting on an outside system" },
  { status: "canceled", owner: "planner", situation: "canceled", step: "Waiting", over: true },
  { status: "failed", owner: "operator", situation: "failed", step: "Failed", over: true },
  { status: "closed", owner: "", situation: "closed", step: "Closed", over: true },
];

function made(one: (typeof SITUATIONS)[number]): Task {
  const standing: TaskStanding = {
    owner: one.owner as TaskStanding["owner"], situation: one.situation, reason: "Because.", ask: one.owner === "operator" ? "Decide." : null,
    since: T, checked_at: T, attempts: 0, last_error: null, over: one.over, moves: [], recommended: null,
    system: one.owner === "outside" ? "github_actions" : null, step: { name: one.step, owner: one.owner },
  };
  // `shown` as the Task API would serve it (shown.py): work an outside system holds says that.
  const shown = one.owner === "outside" ? "waits_outside" : one.status;
  return { id: "t-1", status: one.status, shown, status_reason: "", pr_url: "https://github.com/o/r/pull/1", standing } as unknown as Task;
}

test("for every situation the badge, the step list and the panel name the same owner, and a past event never reads Needs you", () => {
  for (const one of SITUATIONS) {
    const task = made(one);
    const owner = stepOwner(task);
    // A task that is over has no owner.
    expect(owner, one.situation).toBe(one.over ? "" : one.owner);
    // The badge: the status it shows is the one for that owner.
    expect(statusOf(task) === "waits_outside", one.situation).toBe(owner === "outside");
    expect(statusOf(task, new Set(["t-1"])) === "needs_you", one.situation).toBe(!one.over && one.owner !== "outside");
    const { container, unmount } = render(
      <MantineProvider theme={theme}>
        <MemoryRouter>
          <StatusBadge status={statusOf(task)} />
          <StepList standing={task.standing} path={[]} events={[]} now={0} onOpenRun={() => undefined} onOpenReviews={() => undefined} />
          <TaskManagerPanel task={task} status={task.status} />
        </MemoryRouter>
      </MantineProvider>,
    );
    const line = container.querySelector('[data-testid="standing-step"]');
    expect(line?.getAttribute("data-owner") ?? "", one.situation).toBe(owner);
    const panel = within(container).queryByTestId("task-manager-panel");
    expect(panel?.querySelector("[data-owner]")?.getAttribute("data-owner") ?? "", one.situation).toBe(owner);
    if (one.over) {
      // A past event reads in the past tense: no step, no owner and no ask.
      expect(container.textContent, one.situation).not.toContain("Needs you");
      expect(line, one.situation).toBeNull();
    }
    unmount();
  }
});
