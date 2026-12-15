import { fireEvent, render, screen, within } from "@testing-library/react";
import { MemoryRouter, Route, Routes } from "react-router-dom";
import { MantineProvider } from "@mantine/core";
import { expect, test } from "vitest";
import type { IssueProgress, Task } from "../../api";
import { theme } from "../../theme";
import { GoalBoard, GoalGraph, GoalProgress, columnOf, layout, servedNeed, standing, type Column } from "./GoalBoard";
import { needsOfGoal, needsYouItems, type ServerNeed } from "../overview/needsYou";
import { hold } from "../tasks/holdFixture";
import boardSource from "./GoalBoard.tsx?raw";
import { BOX_BORDER_WIDTH, boxBackgrounds, boxBorderColors, contrast } from "../../components/boxBorder";

// A "#rrggbb" color as the browser reports a style that was set to it.
const rgb = (hex: string) => `rgb(${[1, 3, 5].map((i) => parseInt(hex.slice(i, i + 2), 16)).join(", ")})`;

function issue(n: number, fields: Partial<IssueProgress> = {}): IssueProgress {
  return {
    ref: `github:o/r#${n}`,
    repo: "o/r",
    state: "open",
    depends_on: [],
    refused_reason: null,
    task_id: `t-${n}`,
    task_status: "queued",
    task_status_reason: null,
    pr_url: null,
    pr_state: null,
    checks: null,
    ...fields,
  };
}

function task(n: number, title: string): Task {
  return {
    id: `t-${n}`, external_ref: `github:o/r#${n}`, repo: "o/r", task_type: "bug", title, status: "running", status_reason: null,
    cancel_requested: false, goal_id: "g-1", pr_url: null, acceptance_checks: [], created_at: "", updated_at: "",
  };
}

// A need the planner lists (GET /v1/needs) about an issue, by its ref or its task's id.
export function asked(what: { ref?: string; task_id?: string }, asks = "Retry it"): ServerNeed {
  return {
    key: `need-${what.ref ?? what.task_id}`, what: asks, ref: what.ref ?? "", task_id: what.task_id, action: "fix_plan", asks,
    title: "", since: "", goal_id: "g-1", goal: "", label: "",
  };
}

// Each issue with the column and words the planner serves (planner/board.py): the planner asks about #5's failed
// task and #8, which it would not start. #7's failed checks are Muxxy's to fix.
const ISSUES = [
  issue(1, { task_status: "queued", column: "queued", says: "Queued: waiting for its turn" }),
  issue(2, { task_status: "running", column: "running", says: "Running now", at_work: true }),
  issue(3, { task_status: "running", pr_url: "https://github.com/o/r/pull/30", pr_state: "open", checks: { head_sha: "a", state: "passed", failed: [] }, column: "review", says: "In review: pull request #30" }),
  issue(4, { task_status: "closed", pr_url: "https://github.com/o/r/pull/40", pr_state: "merged", state: "closed", column: "done", says: "Done" }),
  issue(5, { task_status: "failed", column: "attention", says: "Needs you: Retry it", need_key: "need-t-5" }),
  issue(6, { task_status: "blocked", depends_on: ["github:o/r#5"], column: "queued", says: "Waits on o/r#5, which needs you", says_shown: true }),
  issue(7, { task_status: "running", pr_url: "https://github.com/o/r/pull/70", pr_state: "open", checks: { head_sha: "b", state: "failed", failed: ["lint"] }, column: "review", says: "Checks failed. Muxxy is fixing its failed checks: lint", says_shown: true }),
  issue(8, { task_id: null, task_status: null, refused_reason: "no acceptance checks", column: "attention", says: "Needs you: Add acceptance checks", need_key: "need-github:o/r#8" }),
];
// The same issues when nothing is asked: a failed task and an issue that was not started have stopped.
const UNASKED = ISSUES.map((i) => (i.column === "attention" ? { ...i, column: "stopped" as const, says: i.task_id ? "Failed" : "Not started, see why above" } : i));

const NEEDS = [asked({ task_id: "t-5" }), asked({ ref: "github:o/r#8" }, "Add acceptance checks")];

test("each issue is drawn in the column the planner serves", () => {
  expect(ISSUES.map((i) => columnOf(i))).toEqual(["queued", "running", "review", "done", "attention", "queued", "review", "attention"]);
  expect(UNASKED.map((i) => columnOf(i))).toEqual(["queued", "running", "review", "done", "stopped", "queued", "review", "stopped"]);
  // A card read before the planner served its column waits in Queued.
  expect(columnOf({})).toBe("queued");
});

test("a card says what is needed with the need's button, and failed checks Muxxy is fixing need no one", () => {
  const fixing = { ...task(7, "Fix lint"), status_reason: "fixing its failed checks: lint" };
  renderIn(<GoalBoard issues={ISSUES} tasks={{ "t-7": fixing }} spend={{}} needs={NEEDS} />);
  const attention = screen.getByTestId("column-attention");
  expect(within(attention).getAllByTestId("card-need").map((n) => n.textContent)).toEqual([
    expect.stringContaining("Needs you: Retry it"), expect.stringContaining("Needs you: Add acceptance checks"),
  ]);
  expect(within(attention).getAllByRole("button").length).toBeGreaterThanOrEqual(2);
  const review = screen.getByTestId("column-review");
  expect(within(review).getByTestId("card-standing").textContent).toBe("Checks failed. Muxxy is fixing its failed checks: lint");
  expect(screen.queryByTestId("column-stopped")).toBeNull();
  expect(screen.getByText("Waits on o/r#5, which needs you")).toBeTruthy();
});

test("a check that stopped reads stopped with no alarm, and its card shows the planner's line for it", () => {
  const stopped = issue(9, {
    task_status: "review_unresolved", pr_url: "https://github.com/o/r/pull/90", pr_state: "open", column: "stopped",
    checks: { head_sha: "c", state: "stopped", failed: [], stopped: ["console web app"] }, says: "A check stopped", says_shown: true,
  });
  const replaced = issue(10, {
    task_status: "running", pr_url: "https://github.com/o/r/pull/91", pr_state: "open", column: "review",
    checks: { head_sha: "d", state: "replaced", failed: [], stopped: [], head: "e" }, says: "In review: pull request #91", says_shown: false,
  });
  renderIn(<GoalBoard issues={[stopped, replaced]} tasks={{}} spend={{}} />);

  const card = (ref: string) => screen.getAllByTestId("issue-card").find((c) => c.textContent?.includes(ref))!;
  const badge = (ref: string, words: string) => within(card(ref)).getByText(words).closest(".mantine-Badge-root")?.getAttribute("style") ?? "";
  // Neither is red: a stop and a newer commit's checks are no failure of the change.
  expect(badge("#90", "checks stopped")).not.toContain("red");
  expect(badge("#91", "checks replaced")).not.toContain("red");
  expect(badge("#90", "checks stopped")).not.toContain("yellow");
  // The planner's line shows where it says it adds to the status, and not where it repeats it.
  expect(within(card("#90")).getByTestId("card-standing").textContent).toBe("A check stopped");
  expect(within(card("#91")).queryByTestId("card-standing")).toBeNull();
  // The card matches no words of its own to decide.
  expect(boardSource).not.toMatch(/\.test\(props\.said\)/);
});

test("a stopped task with nothing asked is in Stopped, which shows only when it has a card", () => {
  renderIn(<GoalBoard issues={UNASKED} tasks={{}} spend={{}} />);
  expect(within(screen.getByTestId("column-stopped")).getAllByTestId("issue-card")).toHaveLength(2);
  expect(within(screen.getByTestId("column-attention")).queryAllByTestId("issue-card")).toHaveLength(0);
});

test("a set-aside issue is in Stopped with why and its button", () => {
  const aside = issue(9, {
    task_status: "review_unresolved", column: "stopped", set_aside: "its review found problems",
    set_aside_retry: true, set_aside_button: "Run again", title: "Set aside one",
  });
  renderIn(<GoalBoard issues={[aside]} tasks={{}} spend={{}} setAsideGoalId="g-1" />);
  const stopped = screen.getByTestId("column-stopped");
  expect(within(stopped).getByText("Its review found problems.")).toBeTruthy();
  expect(within(stopped).getByRole("button", { name: "Run again: Set aside one" })).toBeTruthy();
});

test("the dependency depth counts the longest chain to an issue, and a cycle does not loop", () => {
  const chain = [issue(1), issue(2, { depends_on: ["github:o/r#1"] }), issue(3, { depends_on: ["github:o/r#2", "github:o/r#1"] })];
  expect([...layout(chain).depth.values()]).toEqual([0, 1, 2]);
  const cycle = [issue(1, { depends_on: ["github:o/r#2"] }), issue(2, { depends_on: ["github:o/r#1"] })];
  expect(layout(cycle).depth.size).toBe(2);
});

function renderIn(element: React.ReactElement, scheme: "light" | "dark" = "light") {
  return render(
    <MantineProvider theme={theme} forceColorScheme={scheme}>
      <MemoryRouter initialEntries={["/goals/g-1"]}>
        <Routes>
          <Route path="/goals/:goalId" element={element} />
          <Route path="/tasks/:taskId" element={<p>task page</p>} />
        </Routes>
      </MemoryRouter>
    </MantineProvider>,
  );
}

test("the board shows each card in its column with its task, cost and pull request, and a card opens its task", async () => {
  renderIn(<GoalBoard issues={ISSUES} tasks={{ "t-3": task(3, "Fix the crash") }} spend={{ "t-3": 1.25 }} needs={NEEDS} />);

  const review = screen.getByTestId("column-review");
  expect(within(review).getByText("Fix the crash")).toBeTruthy();
  expect(within(review).getByText("$1.25")).toBeTruthy();
  expect(within(review).getByText("#30").getAttribute("href")).toBe("https://github.com/o/r/pull/30");
  expect(within(screen.getByTestId("column-attention")).getByText("No acceptance checks.")).toBeTruthy();

  fireEvent.click(within(review).getByText("Fix the crash"));
  expect(await screen.findByText("task page")).toBeTruthy();
});

test("the graph draws the order of work, says each issue's standing in words, and explains itself", () => {
  renderIn(<GoalGraph issues={ISSUES} tasks={{}} needs={NEEDS} />);
  expect(screen.getByTestId("node-github:o/r#4").getAttribute("data-column")).toBe("done");
  expect(screen.getByTestId("node-github:o/r#5").getAttribute("data-column")).toBe("attention");
  expect(screen.getByTestId("node-github:o/r#6").getAttribute("data-column")).toBe("queued");
  // The graph has a button for each issue that needs attention.
  expect(within(screen.getByTestId("graph-needs")).getAllByRole("button").length).toBeGreaterThanOrEqual(2);
  expect(screen.getByTestId("graph-legend").textContent).toContain("An arrow points from an issue to one that waits on it.");
  expect(screen.getByTestId("node-github:o/r#4").textContent).toContain("Done");
});

for (const scheme of ["light", "dark"] as const) {
  test(`${scheme}: every card and node has the shared border, colored only for done and needs-you work, at 3:1 or more`, () => {
    const colors = boxBorderColors[scheme];
    const { unmount } = renderIn(<GoalBoard issues={ISSUES} tasks={{}} spend={{}} needs={NEEDS} />, scheme);
    const cards = screen.getAllByTestId("issue-card");
    expect(cards).toHaveLength(ISSUES.length);
    for (const card of cards) {
      expect(card.style.borderWidth).toBe(`${BOX_BORDER_WIDTH}px`);
      expect(card.style.borderStyle).toBe("solid");
      expect(card.style.borderColor).toBe(rgb(colors.neutral));
      for (const bg of boxBackgrounds[scheme]) expect(contrast(card.style.borderColor, bg)).toBeGreaterThanOrEqual(3);
    }
    unmount();

    renderIn(<GoalGraph issues={ISSUES} tasks={{}} needs={NEEDS} />, scheme);
    // The graph colors done work and work that needs the owner; the rest is neutral.
    const expected: Record<Column, keyof typeof colors> = { queued: "neutral", running: "neutral", review: "neutral", done: "teal", attention: "red", stopped: "neutral" };
    const seen = new Set<string>();
    for (const i of ISSUES) {
      const node = screen.getByTestId(`node-${i.ref}`);
      const column = node.getAttribute("data-column") as Column;
      seen.add(column);
      const rect = node.querySelector("rect")!;
      expect(rect.getAttribute("stroke-width")).toBe(String(BOX_BORDER_WIDTH));
      expect(rect.getAttribute("stroke")).toBe(colors[expected[column]]);
      for (const bg of boxBackgrounds[scheme]) expect(contrast(rect.getAttribute("stroke")!, bg)).toBeGreaterThanOrEqual(3);
      // The stroke is drawn inside the node, so no edge of the picture cuts it off.
      expect(Number(rect.getAttribute("x"))).toBe(BOX_BORDER_WIDTH / 2);
      expect(Number(rect.getAttribute("y"))).toBe(BOX_BORDER_WIDTH / 2);
    }
    expect(seen).toEqual(new Set(["queued", "running", "review", "done", "attention"]));
  });
}

test("a card that opens its task has the strong border while the pointer is on its title link's area, at the same width", () => {
  renderIn(<GoalBoard issues={ISSUES} tasks={{}} spend={{}} needs={NEEDS} />);
  const card = within(screen.getAllByTestId("column-queued")[0]).getAllByTestId("issue-card")[0];
  expect(card.className).toContain("mh-card-link");
  // The title link's click area covers the card below its controls (styles.css), so it is what the pointer is on.
  const title = card.querySelector(".mh-card-link-target")!;
  fireEvent.mouseEnter(title);
  expect(card.style.borderColor).toBe(rgb(boxBorderColors.light.strong));
  expect(card.style.borderWidth).toBe(`${BOX_BORDER_WIDTH}px`);
  fireEvent.mouseLeave(title);
  expect(card.style.borderColor).toBe(rgb(boxBorderColors.light.neutral));
});

// A node's border and its fill.
const face = (node: HTMLElement) => node.querySelector("rect")!;

test("a node with a task is a link to it that takes the keyboard, and a node with none is no link", async () => {
  renderIn(<GoalGraph issues={ISSUES} tasks={{ "t-3": task(3, "Fix the crash") }} needs={NEEDS} />);
  // The whole drawing is a named group: an image's parts would be hidden from a screen reader.
  expect(screen.getByRole("group", { name: /order they can be worked/ }).tagName.toLowerCase()).toBe("svg");
  const node = screen.getByTestId("node-github:o/r#3");
  const link = within(node).getByRole("link", { name: "Open task Fix the crash" });
  expect(link.getAttribute("href")).toBe("/tasks/t-3");
  expect(link.getAttribute("class")).toBe("mh-graph-node");
  expect(link.querySelector(".mh-graph-ring")).not.toBeNull();
  (link as unknown as HTMLElement).focus();
  expect(document.activeElement).toBe(link);
  // #8 has no task, so its node opens nothing and takes no focus.
  const untasked = screen.getByTestId("node-github:o/r#8");
  expect(untasked.querySelector("a")).toBeNull();
  expect(untasked.querySelector(".mh-graph-ring")).toBeNull();
  // A plain click goes through the router, as the Board card's link does.
  fireEvent.click(link);
  expect(await screen.findByText("task page")).toBeTruthy();
});

test("under the pointer or the keyboard a node fills lightly: done and needs-you keep their border, a neutral one turns strong", () => {
  const colors = boxBorderColors.light;
  renderIn(<GoalGraph issues={ISSUES} tasks={{}} needs={NEEDS} />);
  const cases: [string, string][] = [["github:o/r#1", colors.strong], ["github:o/r#4", colors.teal], ["github:o/r#5", colors.red]];
  for (const [ref, stroke] of cases) {
    const node = screen.getByTestId(`node-${ref}`);
    const link = within(node).getByRole("link");
    const resting = face(node).getAttribute("stroke");
    expect(face(node).getAttribute("fill")).toBe("var(--mantine-color-body)");
    for (const [on, off] of [[fireEvent.mouseEnter, fireEvent.mouseLeave], [fireEvent.focus, fireEvent.blur]] as const) {
      on(link);
      expect(face(node).getAttribute("fill")).toBe("var(--mantine-color-default-hover)");
      expect(face(node).getAttribute("stroke")).toBe(stroke);
      expect(face(node).getAttribute("stroke-width")).toBe(String(BOX_BORDER_WIDTH));
      off(link);
      expect(face(node).getAttribute("fill")).toBe("var(--mantine-color-body)");
      expect(face(node).getAttribute("stroke")).toBe(resting);
    }
  }
});

// jsdom draws no styles: the ring's rule is read from the stylesheet, and the browser test tabs through the nodes.
const nodeProcess = (globalThis as unknown as { process: { getBuiltinModule: (id: string) => { readFileSync: (path: string, enc: string) => string } } }).process;
const styles = nodeProcess.getBuiltinModule("node:fs").readFileSync("src/styles.css", "utf8");
test("a node's focus ring shows only while the keyboard is on it", () => {
  expect(styles).toMatch(/\.mh-graph-node \.mh-graph-ring \{ visibility: hidden; \}/);
  expect(styles).toMatch(/\.mh-graph-node:focus-visible \.mh-graph-ring \{ visibility: visible; \}/);
});

test("a goal whose issues do not depend on each other says there is no order to draw", () => {
  const independent = ISSUES.map((i) => ({ ...i, depends_on: [] }));
  renderIn(<GoalGraph issues={independent} tasks={{}} />);
  expect(screen.getByTestId("graph-no-order").textContent).toContain("No issue here waits on another or was split into others");
  expect(screen.queryByTestId("graph-legend")).toBeNull();
});

test("an issue's standing is the planner's words, or the outside system it waits on", () => {
  expect(standing(ISSUES[4])).toBe("Needs you: Retry it");
  expect(standing(ISSUES[2])).toBe("In review: pull request #30");
  expect(standing(ISSUES[4], "Waits on GitHub Actions")).toBe("Waits on GitHub Actions");
});

test("progress counts done issues and spend against the budget", () => {
  renderIn(<GoalProgress issues={ISSUES} spend={{ "t-3": 1.25, "t-5": 2.5 }} budget="10" />);
  expect(screen.getByText("1 of 8 tasks done")).toBeTruthy();
  expect(screen.getByText(/\$3.75 spent of \$10.00 · about \$30.00 to finish/)).toBeTruthy();
});

test("a card's title is a real link to its task, the card is no link itself, and no link is inside another", () => {
  renderIn(<GoalBoard issues={UNASKED} tasks={{ "t-3": task(3, "Fix the crash") }} spend={{}} />);
  const card = within(screen.getByTestId("column-review")).getAllByTestId("issue-card")[0];
  const title = within(card).getByRole("link", { name: "Open task Fix the crash" });
  expect(title.getAttribute("href")).toBe("/tasks/t-3");
  expect(title.className).toContain("mh-card-link-target");
  expect(card.getAttribute("role")).toBeNull();
  for (const link of document.querySelectorAll("a, button")) expect(link.parentElement?.closest("a, button")).toBeNull();
  // A card with no task of its own, such as a split issue, opens its issue in its tracker, which lists its parts.
  const untasked = within(screen.getByTestId("column-stopped")).getAllByTestId("issue-card").find((c) => !c.querySelector('a[href^="/tasks/"]'))!;
  expect(untasked.className).toContain("mh-card-link");
  const away = untasked.querySelector(".mh-card-link-target")!;
  expect(away.getAttribute("href")).toMatch(/^https:\/\/github\.com\/o\/r\/issues\/\d+$/);
  expect(away.getAttribute("target")).toBe("_blank");
  expect(away.getAttribute("aria-label")).toMatch(/^Open issue .+ in its tracker$/);
});

// The covering link and the controls above it are styles.css's; jsdom draws no styles, so the Board is checked in
// a browser too.
test("no part of a card stops a click: the title's link covers the card and controls sit above it", () => {
  const card = boardSource.slice(boardSource.indexOf("function IssueCard"), boardSource.indexOf("export function GoalProgress"));
  expect(card).not.toContain("stopPropagation");
});


test("a split issue offers the need the planner names for it, and the progress figure counts its parts, not it", () => {
  const need = { key: "retry:t-12", ref: "github:o/r#12", task_id: "t-12", action: "retry" } as unknown as ServerNeed;
  const split = { ref: "github:o/r#1", task_id: null, split_in_place: true, need_ref: "github:o/r#12", need_key: "retry:t-12" } as unknown as IssueProgress;
  expect(servedNeed([need])(split)).toBe(need);
  expect(servedNeed([need])({ ...split, need_key: null } as IssueProgress)).toBeUndefined();
  const part = (n: number, column: string) => ({ ref: `github:o/r#${n}`, column }) as unknown as IssueProgress;
  const issues = [{ ...split, column: "attention" } as IssueProgress, part(11, "done"), part(12, "attention")];
  render(<MantineProvider theme={theme}><GoalProgress issues={issues} spend={{}} budget={null} /></MantineProvider>);
  expect(screen.getByText("1 of 2 tasks done")).toBeTruthy();
});

test("a card offers the need whose key the planner serves on it, and nothing when it names none", () => {
  const grant = { ...asked({}, "Give a GitHub permission"), key: "grant_github:github_scope:ana:workflow", action: "grant_github", issues: ["github:o/r#1"] } as ServerNeed;
  const stuck = { ...asked({}, "Decide on stuck issues"), key: "stuck_goal:g-1", action: "stuck_goal", issues: ["github:o/r#2"] } as ServerNeed;
  const held = issue(1, { task_id: null, task_status: null, column: "attention", need_key: grant.key });
  expect(servedNeed([stuck, grant])(held)).toBe(grant);
  // The stuck goal's need names #2, and the planner names no need on its card: the Board matches nothing itself.
  expect(servedNeed([stuck, grant])(issue(2, { task_id: null, task_status: null }))).toBeUndefined();
  expect(servedNeed([stuck, grant])(issue(3, { task_id: null, task_status: null, need_key: "retry:t-3" }))).toBeUndefined();
});

test("a card and the graph's line for a need carry the need's key, so a link to the need lands on it", () => {
  const { unmount } = renderIn(<GoalBoard issues={ISSUES} tasks={{}} spend={{}} needs={NEEDS} />);
  const keyed = () => Array.from(document.querySelectorAll<HTMLElement>("[data-need-key]")).map((el) => el.dataset.needKey);
  expect(keyed()).toEqual(["need-t-5", "need-github:o/r#8"]);
  expect(within(screen.getByTestId("column-attention")).getAllByTestId("issue-card").map((card) => card.dataset.needKey)).toEqual(["need-t-5", "need-github:o/r#8"]);
  // A card no need asks about carries no key.
  expect(within(screen.getByTestId("column-queued")).getAllByTestId("issue-card").every((card) => card.dataset.needKey === undefined)).toBe(true);
  unmount();

  renderIn(<GoalGraph issues={ISSUES} tasks={{}} needs={NEEDS} />);
  expect(keyed()).toEqual(["need-t-5", "need-github:o/r#8"]);
});

test("a card whose task an outside system holds shows no need, and carries no key", () => {
  const held = issue(5, { task_status: "failed", column: "attention", says: "Needs you: Retry it", need_key: "need-t-5", held_by_system: "github" });
  renderIn(<GoalBoard issues={[held]} tasks={{}} spend={{}} needs={NEEDS} />);
  expect(screen.queryByTestId("card-need")).toBeNull();
  expect(screen.getByTestId("issue-card").dataset.needKey).toBeUndefined();
});

test("a GitHub permission need two goals share draws its button on the second goal's held card too", () => {
  // The one need for the connection both goals act as: the planner keeps the first goal's id and names both.
  const grant = {
    ...asked({}, "Give a GitHub permission"), key: "grant_github:github_scope:ana:workflow", action: "grant_github",
    issues: ["github:o/r#1", "github:o/r#9"], goal_id: "g-1", goal_ids: ["g-1", "g-2"],
  } as ServerNeed;
  const items = needsYouItems([grant, { ...asked({ task_id: "t-4" }), goal_id: "g-1" }]);
  expect(needsOfGoal(items, "g-2")).toEqual([grant]);
  const held = issue(9, { task_id: null, task_status: null, column: "attention", says: "Needs you: Give a GitHub permission", need_key: grant.key });
  renderIn(<GoalBoard issues={[held]} tasks={{}} spend={{}} needs={needsOfGoal(items, "g-2")} />);
  const card = within(screen.getByTestId("column-attention")).getByTestId("card-need");
  expect(within(card).getByRole("button", { name: "Give the permission" })).toBeTruthy();
  // The card is one of the issues the need holds, so its button lists none of them.
  expect(within(card).queryByTestId("grant-issues")).toBeNull();
});

test("a paused goal's board names its Running column Paused", () => {
  const { container } = render(
    <MantineProvider theme={theme}>
      <MemoryRouter>
        <GoalBoard issues={[]} tasks={{}} spend={{}} goalPaused />
      </MemoryRouter>
    </MantineProvider>,
  );
  expect(container.textContent).toContain("Paused");
  expect(container.textContent).not.toContain("Running");
});

test("a card draws the one status the planner serves for its issue, and no label of its own", () => {
  const rows = [
    issue(1, { task_status: "blocked", shown: "paused_with_goal", column: "queued" }),
    issue(2, { task_status: "running", shown: "pausing", column: "running", at_work: true }),
    issue(3, { task_status: null, task_id: null, shown: null, column: "queued" }),
  ];
  render(
    <MantineProvider theme={theme}>
      <MemoryRouter>
        <GoalBoard issues={rows} tasks={{}} spend={{}} goalPaused />
      </MemoryRouter>
    </MantineProvider>,
  );
  const cards = screen.getAllByTestId("issue-card");
  expect(within(cards[0]).getByText("Paused")).toBeTruthy();
  expect(within(cards[0]).queryByText("Blocked")).toBeNull();
  expect(within(cards[2]).getByText("Pausing")).toBeTruthy();
});

test("a held task's card says why it waits once, in its wait line, cut at three lines", () => {
  const queued: Task = { ...task(1, "Queued one"), status: "queued", held: hold("start_failed", "sandbox did not answer") };
  renderIn(<GoalBoard issues={[issue(1, { column: "queued" })]} tasks={{ "t-1": queued }} spend={{}} />);
  const card = screen.getByTestId("issue-card");
  expect(within(card).getAllByText("It failed to start. Muxxy starts it again by itself.")).toHaveLength(1);
  const words = within(within(card).getByTestId("wait-line")).getByTestId("said-words");
  expect(words.style.getPropertyValue("--text-line-clamp")).toBe("3");
});
