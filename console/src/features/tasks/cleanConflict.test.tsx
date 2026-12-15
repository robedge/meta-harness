import { render, screen } from "@testing-library/react";
import { MantineProvider } from "@mantine/core";
import { MemoryRouter } from "react-router-dom";
import { expect, test } from "vitest";
import type { Diagnosis, MhEvent, Task } from "../../api";
import { theme } from "../../theme";
import { TaskFailure } from "./TaskFailure";

const PR = "https://github.com/o/r/pull/437";

const CLEAN: Diagnosis = {
  kind: "clean_conflict",
  summary: "The review passed, but the pull request conflicts with the branch it merges into",
  cause: "Resolving the conflict takes a fix round, and the task had used all of its fix rounds. The review itself passed.",
  fix: "Press Merge.",
  remedies: ["task", "retry"],
  detail: "the review loop used its 3 fix rounds",
};
const ROUNDS: Diagnosis = {
  kind: "fix_rounds",
  summary: "The review still asked for changes after 3 fix rounds",
  cause: "The pull request is open.",
  fix: "Read the last review on the task's page.",
  remedies: ["task", "retry"],
  detail: "the review loop used its 3 fix rounds",
};

// standing: what the server serves, the supervisor's finding and the diagnosis with it.
function show(standing: unknown = null) {
  const task = { id: "t-1", status: "review_unresolved", status_reason: "the review loop used its 3 fix rounds", pr_url: PR, max_usd: "20.00", external_ref: "jira:ABC-1", standing } as unknown as Task;
  render(
    <MantineProvider theme={theme}>
      <MemoryRouter>
        <TaskFailure task={task} status="review_unresolved" events={[] as MhEvent[]} />
      </MemoryRouter>
    </MantineProvider>,
  );
}

test("a task the server found clean but conflicting says so, and leaves the buttons to its moves", () => {
  show({ owner: "operator", situation: "review_clean_conflict", moves: ["resolve_and_merge", "cancel"], recommended: "resolve_and_merge", diagnosis: CLEAN });
  // The heading is the card's summary, which the server words: a conflict only when it found one.
  expect(screen.getByText(CLEAN.summary)).toBeTruthy();
  // The Task Manager's panel draws the moves: this says what happened, once, with no second set of buttons.
  expect(screen.queryByRole("button")).toBeNull();
  expect(screen.queryByText(/What to do/)).toBeNull();
});

test("a passed review that does not conflict is headed by the server's summary, which names no conflict", () => {
  const unmerged = { ...CLEAN, summary: "The review passed, and the pull request has not merged" };
  show({ owner: "operator", situation: "review_clean_conflict", moves: ["merge", "cancel"], recommended: "merge", diagnosis: unmerged });
  expect(screen.getByText(unmerged.summary)).toBeTruthy();
  expect(screen.queryByText(/conflict/)).toBeNull();
});

test("the browser works nothing out: with no served diagnosis, only the heading is said", () => {
  show();
  expect(screen.getByText("The review loop stopped before the pull request merged")).toBeTruthy();
  expect(screen.queryByText(/fix rounds/)).toBeNull();
});

test("a served diagnosis heads the box with its summary only: the reason is the Task Manager panel's", () => {
  show({ owner: "supervisor", situation: "review_unresolved_fix_again", moves: ["cancel"], recommended: null, diagnosis: ROUNDS });
  expect(screen.getByText(ROUNDS.summary)).toBeTruthy();
  expect(screen.queryByText(ROUNDS.cause)).toBeNull();
  expect(screen.queryByText(ROUNDS.fix)).toBeNull();
  expect(screen.queryByRole("button")).toBeNull();
});

test("a review loop a stopped check ended is headed by its cause, and says nothing of a review", () => {
  const stopped: Diagnosis = { ...ROUNDS, kind: "check_limit_unknown", summary: "A check stopped at its time limit" };
  show({ owner: "operator", situation: "check_limit_unknown", moves: ["retry", "cancel"], recommended: "retry", diagnosis: stopped });
  expect(screen.getByRole("alert").textContent).toContain("A check stopped at its time limit");
  expect(screen.getByRole("alert").textContent).not.toMatch(/review/i);
});
