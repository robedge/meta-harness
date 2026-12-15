import { render, screen } from "@testing-library/react";
import { MantineProvider } from "@mantine/core";
import { MemoryRouter } from "react-router-dom";
import { expect, test } from "vitest";
import type { MhEvent, Task } from "../../api";
import { theme } from "../../theme";
import { TaskFailure } from "./TaskFailure";

// As the Task API serves it: what went wrong is the server's (supervisor/explain.py), beside its moves.
const DIAGNOSIS = {
  kind: "other:deploy failed on the merge commit",
  summary: "The task failed",
  cause: "Muxxy recorded: deploy failed on the merge commit",
  fix: "Open the task for its runs and their logs. Retry it once the cause is fixed.",
  remedies: ["task", "retry"],
  detail: "deploy failed on the merge commit",
};
const TASK = { id: "t-1", title: "Fix it", status: "failed", status_reason: "deploy failed on the merge commit", standing: { owner: "supervisor", situation: "failure_unread", moves: [], recommended: null, diagnosis: DIAGNOSIS } } as unknown as Task;
const EVENTS = [
  { position: 1, event_type: "attempt_finished", run_id: "t-1:run-1", payload: { attempt: 1, tier: "standard", candidate: "harness:a/b:c", status: "FINISHED", detail: "ended FINISHED" } },
  { position: 2, event_type: "attempt_finished", run_id: "t-1:run-7", payload: { attempt: 7, tier: "fix", candidate: "harness:a/b:c", status: "ERROR", detail: "ended ERROR (spend_limit)" } },
] as unknown as MhEvent[];

function show(status: string) {
  return render(
    <MantineProvider theme={theme}>
      <MemoryRouter>
        <TaskFailure task={{ ...TASK, status }} status={status} events={EVENTS} />
      </MemoryRouter>
    </MantineProvider>,
  );
}

test("a failed task says why at the top, names each run that did not finish, and links its log lines", () => {
  show("failed");
  const alert = screen.getByRole("alert");
  expect(alert.textContent).toContain("This task failed");
  // The reason is the Task Manager panel's: this box draws none of it.
  expect(alert.textContent).not.toContain("deploy failed on the merge commit");
  expect(alert.textContent).not.toContain("What to do");
  // Its buttons are the Task Manager's moves, in the panel this sits in: none here.
  expect(screen.queryByRole("button")).toBeNull();
  expect(alert.textContent).toContain("Run 7 (fix)");
  // A run's raw candidate and detail stay out of the page.
  expect(alert.textContent).not.toContain("harness:a/b:c");
  expect(alert.textContent).not.toContain("ended ERROR");
  expect(alert.textContent).not.toContain("ended FINISHED");
  expect(screen.getByRole("link", { name: "Run 7" }).getAttribute("href")).toBe("/tasks/t-1?run=t-1%3Arun-7");
  expect(screen.getByRole("link", { name: /Warnings and errors/ }).getAttribute("href")).toBe("/sysadmin/logs?q=t-1&minutes=1440");
});

test("an unresolved task is marked too, and a task in any other status shows nothing", () => {
  // A stopped review loop is headed by its card's summary, as the server serves it.
  const { unmount } = show("review_unresolved");
  expect(screen.getByRole("alert").textContent).toContain(DIAGNOSIS.summary);
  unmount();
  show("running");
  expect(screen.queryByRole("alert")).toBeNull();
});
