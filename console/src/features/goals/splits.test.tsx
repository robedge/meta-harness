import { fireEvent, render, screen, within } from "@testing-library/react";
import { MemoryRouter, Route, Routes } from "react-router-dom";
import { MantineProvider } from "@mantine/core";
import { expect, test } from "vitest";
import type { IssueProgress } from "../../api";
import { theme } from "../../theme";
import { GoalBoard, GoalGraph, layout } from "./GoalBoard";
import { leftUnfinished } from "./GoalFailures";
import { HeldActions } from "./sizing";
import { originals } from "./splits";

const ref = (n: number) => `github:o/r#${n}`;

function issue(n: number, fields: Partial<IssueProgress> = {}): IssueProgress {
  return {
    ref: ref(n), title: `Issue ${n}`, repo: "o/r", state: "open", depends_on: [], refused_reason: null, task_id: null,
    task_status: null, task_status_reason: null, pr_url: null, pr_state: null, checks: null, ...fields,
  };
}

// What the planner says of a split issue whose parts run in its place (splits.view, board.py): where it stands
// is the planner's (tests/planner/test_board.py), and the page draws it.
const SPLIT = { was_split: true, replaced: true, split_in_place: true, split_why: "It holds two separate changes", says: "Split into 2: open" };
// Two originals that share a new issue: 1 became 11 and 12, and 2 became 12 and 13.
const FIRST = issue(1, { split_into: [ref(11), ref(12)], ...SPLIT });
const SECOND = issue(2, { split_into: [ref(12), ref(13)], ...SPLIT });
const part = (n: number, status: string | null, fields: Partial<IssueProgress> = {}) =>
  issue(n, { task_id: status ? `t-${n}` : null, task_status: status, ...fields });
const closed = (n: number) => part(n, "closed", { state: "closed" });
// A split issue whose own task is still at work: it is not replaced yet, so the Board keeps its card.
const OWN = { split_in_place: false, task_id: "t-own", task_status: "running" };


function renderIn(element: React.ReactElement) {
  return render(
    <MantineProvider theme={theme}>
      <MemoryRouter initialEntries={["/goals/g-1"]}>
        <Routes>
          <Route path="/goals/:goalId" element={element} />
          <Route path="/tasks/:taskId" element={<p>task page</p>} />
        </Routes>
      </MemoryRouter>
    </MantineProvider>,
  );
}

test("a new issue names every issue it was split from", () => {
  const from = originals([FIRST, SECOND, part(12, "queued")]);
  expect(from.get(ref(12))).toEqual([ref(1), ref(2)]);
  expect(from.get(ref(11))).toEqual([ref(1)]);
  expect(from.get(ref(1))).toBeUndefined();
});

test("what an ended goal left unfinished leaves out a replaced issue, whose parts did its work", () => {
  const own = { ...FIRST, task_id: "t-1", task_status: "failed" };
  const bad = part(11, "failed");
  expect(leftUnfinished([own, { ...own, task_status: "running", task_waiting_on: "budget" }, bad])).toEqual([bad]);
  const anyway = { ...own, replaced: false, split_in_place: false };
  expect(leftUnfinished([anyway])).toEqual([anyway]);
});

test("a split with no record of what it became still gives its reason", () => {
  const old = issue(6, { was_split: true, replaced: true, column: "queued", says: "Split: open", held_reason: "split into #61, #62, which run in its place. It closes once they are done", ...OWN });
  renderIn(<GoalBoard issues={[old]} tasks={{}} spend={{}} />);
  expect(screen.getByTestId("split-note").textContent).toBe("Split into #61, #62, which run in its place. It closes once they are done");
  expect(screen.queryByText(/Not started/)).toBeNull();
});

test("a closed issue that was held shows no gap", () => {
  const gone = issue(7, { state: "closed", held_reason: "it has no acceptance checks", missing: ["acceptance_checks"], column: "done" });
  renderIn(<GoalBoard issues={[gone]} tasks={{}} spend={{}} />);
  expect(screen.queryByTestId("issue-gap")).toBeNull();
});

test("a held issue, and a split that has made no issues yet, are not split", () => {
  const held = issue(3, { held_reason: "sized large: it spans two services", held_buttons: ["split", "run_anyway"], size: "large", split_into: [], was_split: false, replaced: false });
  const asks = { key: "k", what: "Run anyway or split", ref: held.ref, action: "split_or_run" as const, asks: "Run anyway or split", title: "", since: "", goal_id: "g-1", goal: "", label: "" };
  renderIn(<GoalBoard issues={[{ ...held, column: "attention", need_key: asks.key }]} tasks={{}} spend={{}} needs={[asks]} actions={(i) => <HeldActions goalId="g-1" label={null} issue={i} onChanged={() => undefined} />} />);
  const card = within(screen.getByTestId("column-attention"));
  expect(card.getByTestId("held-reason").textContent).toContain("Not started: too large for one task");
  expect(card.getByRole("button", { name: "Split" })).toBeTruthy();
  expect(screen.queryByTestId("split-note")).toBeNull();
});

test("it says too large only when the planner says size was the reason", () => {
  const large = issue(4, { ...SPLIT, split_into: [ref(41)], split_for_size: true, split_why: null, ...OWN });
  renderIn(<GoalBoard issues={[large]} tasks={{}} spend={{}} />);
  expect(screen.getByTestId("split-note").textContent).toBe("Too large for one task. Split into o/r#41");
  expect(screen.queryByRole("button", { name: "Why" })).toBeNull();
});

test("the board draws no card for a split issue its parts replaced, and each part says what it was split from", () => {
  const all = [
    { ...FIRST, state: "closed" }, { ...SECOND, state: "closed" }, closed(11), closed(12), closed(13),
    issue(5, { state: "closed", held_reason: "sized large: it spans two services", size: "large" }),
  ].map((i) => ({ ...i, column: "done" as const }));
  renderIn(<GoalBoard issues={all} tasks={{}} spend={{}} />);
  const done = within(screen.getByTestId("column-done"));
  expect(screen.queryByText(/Not started/)).toBeNull();
  expect(done.getAllByTestId("issue-card")).toHaveLength(4);
  expect(done.queryByText("Issue 1")).toBeNull();
  expect(done.queryByText("Issue 2")).toBeNull();
  const notes = done.getAllByTestId("split-note").map((n) => n.textContent);
  expect(notes).toContain("Split from o/r#1 and o/r#2");
  expect(notes.some((n) => n?.startsWith("Split into"))).toBe(false);
});

test("Enter on a link or Why in a card stays on the goal's page", () => {
  const ended = { ...FIRST, ...OWN };
  renderIn(<GoalBoard issues={[ended, part(11, "running")]} tasks={{}} spend={{}} />);
  fireEvent.keyDown(screen.getByRole("button", { name: "Why" }), { key: "Enter" });
  fireEvent.keyDown(screen.getAllByRole("link", { name: "o/r#12" })[0], { key: "Enter" });
  // The card's own issue link, as well as those in its note.
  for (const link of screen.getAllByRole("link", { name: "o/r#1" })) fireEvent.keyDown(link, { key: "Enter" });
  // Why opens the reason and not the card's task.
  fireEvent.click(screen.getByRole("button", { name: "Why" }));
  expect(screen.getByText("It holds two separate changes")).toBeTruthy();
  expect(screen.queryByText("task page")).toBeNull();
});

test("the graph draws each split as a dashed arrow, and an issue with two originals once", () => {
  const all = [FIRST, SECOND, part(11, "queued"), part(12, "queued"), part(13, "queued"), issue(5)];
  renderIn(<GoalGraph issues={all} tasks={{}} />);
  expect(screen.getAllByTestId(`node-${ref(12)}`)).toHaveLength(1);
  for (const [from, to] of [[1, 11], [1, 12], [2, 12], [2, 13]]) {
    expect(screen.getByTestId(`split-${ref(from)}-${ref(to)}`).getAttribute("stroke-dasharray")).toBeTruthy();
  }
  expect(screen.getByTestId(`node-${ref(1)}`).textContent).toContain("Split into 2: open");
  expect(screen.getByTestId(`node-${ref(1)}`).textContent).toContain("It holds two separate changes");
  expect(screen.getByTestId(`node-${ref(12)}`).textContent).toContain("Split from o/r#1 and o/r#2");
  expect(screen.getByTestId(`node-${ref(5)}`)).toBeTruthy();
  // With no issue waiting on another, the legend names only the dashed arrow.
  expect(screen.getByTestId("graph-legend").textContent).toContain("split into");
  expect(screen.getByTestId("graph-legend").textContent).not.toContain("waits on it.");
});

test("the graph puts a new issue to the right of its originals at every level, and a cycle does not loop", () => {
  const middle = issue(11, { split_into: [ref(21)], ...SPLIT });
  const { depth } = layout([part(21, "queued"), middle, FIRST, part(12, "queued", { depends_on: [ref(21)] })]);
  expect([ref(1), ref(11), ref(21), ref(12)].map((r) => depth.get(r))).toEqual([0, 1, 2, 3]);
  expect(layout([issue(1, { ...SPLIT, split_into: [ref(2)] }), issue(2, { ...SPLIT, split_into: [ref(1)] })]).depth.size).toBe(2);
});
