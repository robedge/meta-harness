import { cleanup, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { MantineProvider } from "@mantine/core";
import { MemoryRouter } from "react-router-dom";
import { afterEach, expect, test, vi } from "vitest";
import type { Task, TaskStanding } from "../../api";
import { theme } from "../../theme";
import { TaskManagerPanel } from "./TaskManagerPanel";
import { TaskFailure } from "./TaskFailure";
import { saysOnce } from "../../saysOnce";
import { leaks, sayServed, type Served } from "../../said";
import PANEL from "../../../../tests/panel_cases.json";

afterEach(() => vi.unstubAllGlobals());

const PR = "https://github.com/o/r/pull/437";

// The standing as the Task API serves it: recommended is the first move the supervisor ranked for a person
// (moves.served), and null for a task anyone else has.
function standing(over: Partial<TaskStanding>): TaskStanding {
  const made: TaskStanding = {
    owner: "operator", situation: "review_unresolved_conflict",
    reason: "its review loop ended without a clean review, and its pull request conflicts with its base",
    ask: "Resolve the conflict and merge: a fix run resolves it, and it merges once a review is clean.",
    since: "2026-11-20T22:55:44Z", checked_at: "2026-11-21T10:00:00Z", attempts: 0, last_error: null,
    moves: ["resolve_and_merge", "retry_stronger", "cancel"], saw: "4 of its 12 reviews passed, and the last left 2 findings open",
    ...over,
  };
  const asked = made.owner === "operator" || made.situation === "set_aside";
  return { recommended: asked ? made.moves?.[0] ?? null : null, ...made };
}

// The panel as the server serves it (said.py `panel`): its opening, then the sentence with the count of tries.
// tests/test_said.py holds the server to the same openings (tests/panel_cases.json).
function panelOf(s: TaskStanding, running?: string): TaskStanding["panel"] {
  const opening = s.over ? PANEL.over : s.situation === "set_aside" ? (s.ask ? PANEL.set_aside_asked : PANEL.set_aside) : (PANEL.opens as Record<string, string>)[s.owner] ?? "";
  const acted = s.owner === "supervisor" && s.attempts > 0 ? ` I have acted on it ${s.attempts} ${s.attempts === 1 ? "time" : "times"}.` : "";
  const body = s.owner === "workflow" && running ? running : s.said?.wordings?.["casual.low"] ?? s.reason;
  const text = sayServed({ raw: body }) + acted;
  return { opening, said: { ...(s.said ?? {}), raw: body, raw_by: s.said?.raw_by ?? "muxxy", text, wordings: { "casual.low": text } } as Served };
}

function show(over: Partial<TaskStanding>, status = "review_unresolved", failure = false) {
  const stood = standing(over);
  stood.panel = panelOf(stood, "the review loop used its 3 fix rounds");
  const task = { id: "t-1", status, status_reason: "the review loop used its 3 fix rounds", pr_url: PR, goal_id: "g-1", complexity: "high", max_usd: "20.00", external_ref: "jira:ABC-1", standing: stood } as unknown as Task;
  const sent: string[] = [];
  vi.stubGlobal("fetch", vi.fn(async (url: string, init?: RequestInit) => {
    sent.push(`${init?.method ?? "GET"} ${url} ${init?.body ?? ""}`.trim());
    return new Response(JSON.stringify(task), { status: 202, headers: { "content-type": "application/json" } });
  }));
  render(
    <MantineProvider theme={theme}>
      <MemoryRouter>
        <TaskManagerPanel task={task} status={status}>
          {failure && <TaskFailure task={task} status={status} events={[]} />}
        </TaskManagerPanel>
      </MemoryRouter>
    </MantineProvider>,
  );
  return sent;
}

test("a task that waits on a person says so under the Task Manager's mark, with its reason once", () => {
  show({});

  const panel = screen.getByTestId("task-manager-panel");
  expect(screen.getByTestId("voice-mark-manager").getAttribute("aria-label")).toBe("Task Manager");
  expect(panel.textContent).toContain("I need you on this one.");
  expect(panel.textContent).toContain("Its review loop ended without a clean review, and its pull request conflicts with its base.");
  // What it saw and what to do are not drawn: the reason is the one sentence.
  expect(panel.textContent).not.toContain("4 of its 12 reviews passed");
});

test("a retry the Task Manager did not make within 2 minutes is the person's: the panel says so once, with Retry", () => {
  // Its record still names the Task Manager. The Task API serves the task as the person's, with the page's sentence
  // (moves.has_it), so the badge, the steps and this panel name one owner.
  const late = "The Task Manager did not retry this task within 2 minutes, so it is up to you now.";
  show({ owner: "operator", situation: "retry_due", reason: late, ask: "", moves: ["retry"], step: { name: "Waiting for a person", owner: "operator" } }, "failed");
  const panel = screen.getByTestId("task-manager-panel");
  expect(screen.getByText(PANEL.opens.operator).getAttribute("data-owner")).toBe("operator");
  expect(panel.textContent?.split(sayServed({ raw: late })).length).toBe(2);
  expect(within(panel).getByRole("button", { name: /Retry/ })).toBeTruthy();
  expect(panel.textContent).not.toContain("Muxxy retries it now.");
});

test("a task nobody has is said to be over, not to be the Goal Planner's", () => {
  // A canceled goal's task: its record names the planner, and "the Goal Planner has it" would be false.
  show({ owner: "planner", situation: "canceled", reason: "the task and its goal were canceled, and its pull request stays open on the code host", over: true }, "canceled");
  expect(screen.getByText("Nothing for you to do: this task is over.")).toBeTruthy();
  expect(screen.queryByText(/Goal Planner has it/)).toBeNull();
});

test("a task the Goal Planner's sweep will move still says the Goal Planner has it", () => {
  show({ owner: "planner", situation: "blocked", reason: "it waits on o/r#7, which is being worked on" }, "blocked");
  expect(screen.getByText("Nothing for you to do: the Goal Planner has it.")).toBeTruthy();
});

test("the moves are buttons in the supervisor's order, the first one filled and marked as recommended", () => {
  show({});

  const buttons = Array.from(screen.getByTestId("task-manager-moves").querySelectorAll("button, a")).map((b) => b.textContent);
  expect(buttons).toEqual(["Resolve the conflict and merge (recommended)", "Retry with a stronger model", "Cancel the task"]);
  expect(screen.getByRole("button", { name: "Resolve the conflict and merge (recommended)" }).getAttribute("data-variant")).toBe("filled");
  expect(screen.queryByText(/Read the last review/)).toBeNull();
  expect(screen.queryByText(/Merge as it is/)).toBeNull();
});

test("Resolve the conflict and merge asks first, says what will run and what it may spend, then asks for the merge", async () => {
  const sent = show({});

  fireEvent.click(screen.getByRole("button", { name: "Resolve the conflict and merge (recommended)" }));
  expect(await screen.findByText(/Muxxy first runs a fix to resolve the conflict.*can spend up to \$20\.00/)).toBeTruthy();
  fireEvent.click(screen.getByRole("button", { name: "Resolve the conflict and merge" }));

  await waitFor(() => expect(sent.some((s) => s.startsWith("POST /api/v1/tasks/t-1/merge") || s.includes("/v1/tasks/t-1/merge"))).toBe(true));
});

test("Retry with a stronger model sends the task back on the stronger tier", async () => {
  const sent = show({});

  fireEvent.click(screen.getByRole("button", { name: "Retry with a stronger model" }));

  await waitFor(() => expect(sent.some((s) => s.includes("/v1/tasks/t-1/retry") && s.includes('"complexity":"high"'))).toBe(true));
});

test("the failure's own message sits inside the panel and offers no second set of buttons", () => {
  show({}, "review_unresolved", true);

  const panel = screen.getByTestId("task-manager-panel");
  expect(panel.textContent).toContain("The review loop stopped before the pull request merged");
  expect(screen.queryByText("What to do:")).toBeNull();
  expect(screen.getAllByRole("button", { name: /Retry with a stronger model/ })).toHaveLength(1);
});

test("a task the Task Manager is moving says what it is doing, in the first person, with no buttons", () => {
  show({ owner: "supervisor", situation: "merge_due", reason: "the code host would take its merge now", ask: null, attempts: 2, moves: [], saw: "" }, "ready");

  const panel = screen.getByTestId("task-manager-panel");
  expect(panel.textContent).toContain("I have this one.");
  expect(panel.textContent).toContain("The code host would take its merge now. I have acted on it 2 times.");
  expect(panel.textContent).not.toContain("I will check again");
  expect(screen.queryByTestId("task-manager-moves")).toBeNull();
});

test("a running task gets one quiet line, and an ask with no ranked moves adds no line of its own", () => {
  show({ owner: "workflow", situation: "working", reason: "its RunTask workflow is running", ask: null, moves: [], saw: "" }, "running");
  expect(screen.getByTestId("task-manager-panel").textContent).toContain("Nothing for you to do: the task is running.");

  show({ situation: "budget_hold", reason: "its workflow is held: the task reached its spend limit, or its goal's budget", ask: "Raise its spend limit or its goal's budget to carry on, or end the task.", moves: [], saw: "" }, "running");
  expect(screen.queryByText(/Raise its spend limit or its goal's budget/)).toBeNull();
  expect(screen.queryByText("What to do:")).toBeNull();
});

test("a closed task has no panel", () => {
  show({}, "closed");

  expect(screen.queryByTestId("task-manager-panel")).toBeNull();
});

test("a set-aside task's Task Manager badge agrees with its opening when a person acts and when nobody does", () => {
  show({ owner: "operator", situation: "set_aside", ask: "Retry it.", reason: "its review ended without passing", moves: ["retry"] });
  expect(screen.getByTestId("voice-mark-manager").getAttribute("aria-label")).toBe("Task Manager");
  expect(screen.getByTestId("task-manager-panel").textContent).toContain("I set this one aside so the rest of the goal can go on. It needs you to bring it back.");
  cleanup();

  show({ owner: "planner", situation: "set_aside", ask: null, reason: "its review ended without passing", moves: [] });
  expect(screen.getByTestId("voice-mark-manager").getAttribute("aria-label")).toBe("Task Manager");
  expect(screen.getByTestId("task-manager-panel").textContent).toContain("The goal goes on without it.");
});

test("the Task Manager says nothing written for the log: no API path, JSON, commit or model id, and no raw error", async () => {
  const raw = 'GitHub would not merge it: GitHub PUT /repos/o/r/pulls/437/merge answered 405: {"message":"5 of 5 required status checks are expected."} (mergeable_state blocked)';
  show({ owner: "supervisor", situation: "merge_waiting", reason: raw, ask: "", saw: "", moves: [], said: { raw_by: "outside" } as Served, attempts: 1, last_error: "RuntimeError: Task API 500: {\"detail\": \"boom\"} at 0123456789ab" });
  // What the panel says. The text as written opens from the button after the sentence, outside the panel.
  const panel = screen.getByTestId("task-manager-panel").textContent ?? "";
  fireEvent.click(within(screen.getByTestId("task-manager-panel")).getByRole("button", { name: "See the text as written" }));
  expect((await screen.findByTestId("said-details")).textContent).toContain("/repos/o/r/pulls/437/merge");
  expect(panel).toContain("GitHub hasn't run this pull request's required checks yet");
  expect(panel).not.toContain("My last try failed");
  expect(leaks(panel)).toEqual([]);
});

test("a task an outside system holds says what it waits on, and offers no button", () => {
  // The moves a standing carried before the outage are not offered while the system holds the task.
  show({ owner: "outside", system: "actions", situation: "outside", reason: "GitHub Actions is having an outage", ask: null, moves: ["merge", "retry"], saw: "" }, "failed", true);

  const panel = screen.getByTestId("task-manager-panel");
  expect(screen.getByTestId("waits-on-outside").textContent).toBe("Waiting on an outside service. Nothing needed from you.");
  expect(panel.textContent).toContain("GitHub Actions is having an outage");
  expect(panel.textContent).not.toContain("I need you on this one.");
  expect(screen.queryByTestId("task-manager-moves")).toBeNull();
  expect(screen.queryByRole("button")).toBeNull();
  expect(leaks(panel.textContent ?? "")).toEqual([]);
});

test("Restart the checks asks first, then asks the task service to restart them", async () => {
  const sent = show({ situation: "merge_wait_stale", moves: ["restart_checks", "merge", "start_over"] }, "ready");

  fireEvent.click(screen.getByRole("button", { name: "Restart the checks (recommended)" }));
  expect((await screen.findByRole("dialog")).textContent).toContain("GitHub runs its checks again from the start");
  expect(sent.filter((s) => s.startsWith("POST"))).toEqual([]);
  fireEvent.click(screen.getByRole("button", { name: "Restart the checks" }));
  await waitFor(() => expect(sent.filter((s) => s.startsWith("POST"))).toEqual(["POST /v1/tasks/t-1/restart-checks"]));
});

test("what only the person's own account settles opens Settings at its section", () => {
  show({ situation: "account", moves: ["reconnect_github", "add_model_key", "install_app"] }, "failed");

  expect(screen.getByRole("link", { name: "Reconnect GitHub (recommended)" }).getAttribute("href")).toBe("/settings#github");
  expect(screen.getByRole("link", { name: "Add a model key" }).getAttribute("href")).toBe("/settings#model-keys");
  expect(screen.getByRole("link", { name: "Install the GitHub App" }).getAttribute("href")).toBe("/settings#github");
});

test("a task waiting on its checks says so once, with the pull request a link and no Details control", () => {
  const text = "Pull request #1213 is open. Muxxy waits for its checks.";
  const s = standing({ owner: "supervisor", situation: "waiting_checks", reason: "pull request #1213 is open, and it waits for its checks", ask: null, moves: [], saw: "" });
  const said = { raw: s.reason, raw_by: "muxxy", text, kind: null, wordings: { "casual.low": text }, refs: [{ type: "pull_request", label: "#1213", address: "https://github.com/o/r/pull/1213" }] } as Served;
  s.panel = { opening: "I have this one.", said };
  const task = { id: "t-1", status: "ready", status_reason: s.reason, pr_url: "https://github.com/o/r/pull/1213", standing: { ...s, said } } as unknown as Task;
  render(
    <MantineProvider theme={theme}>
      <MemoryRouter><TaskManagerPanel task={task} status="ready" /></MemoryRouter>
    </MantineProvider>,
  );
  const panel = screen.getByTestId("task-manager-panel");
  expect(panel.textContent).toContain("Pull request #1213 is open. Muxxy waits for its checks.");
  expect(screen.getByRole("link", { name: "#1213" })).toBeTruthy();
  expect(screen.queryByText("Details")).toBeNull();
  saysOnce(panel, { facts: [/#1213/] });
});

test("each owner's panel says each fact once", () => {
  for (const [owner, situation] of [["operator", "review_unresolved_conflict"], ["supervisor", "merge_due"], ["workflow", "working"], ["planner", "blocked"]]) {
    show({ owner, situation, moves: owner === "operator" ? undefined : [] } as Partial<TaskStanding>);
    saysOnce(screen.getByTestId("task-manager-panel"));
    cleanup();
  }
});

test("an outside system's error opens from the button after the sentence made from it", async () => {
  const s = standing({ owner: "supervisor", situation: "failure_unread", reason: "x", ask: null, moves: [], saw: "" });
  const said = { raw: "GitHub answered 502 Bad Gateway", raw_by: "outside", text: "GitHub could not be reached.", kind: null, wordings: { "casual.low": "GitHub could not be reached." } } as Served;
  s.panel = { opening: "I have this one.", said };
  const task = { id: "t-1", status: "failed", status_reason: "x", standing: s } as unknown as Task;
  render(
    <MantineProvider theme={theme}>
      <MemoryRouter>
        <TaskManagerPanel task={task} status="failed"><TaskFailure task={task} status="failed" events={[]} /></TaskManagerPanel>
      </MemoryRouter>
    </MantineProvider>,
  );
  const panel = screen.getByTestId("task-manager-panel");
  saysOnce(panel);
  fireEvent.click(within(panel).getByRole("button", { name: "See the text as written" }));
  expect((await screen.findByTestId("said-details")).textContent).toContain("GitHub answered 502 Bad Gateway");
});

test("a move that asks nothing is busy from the press, and a failure shows beside it", async () => {
  show({});
  let refuse!: () => void;
  vi.stubGlobal("fetch", () => new Promise<Response>((done) => (refuse = () => done(new Response(JSON.stringify({ detail: "The task is running." }), { status: 409 })))));
  const retry = screen.getByRole("button", { name: "Retry with a stronger model" });
  fireEvent.click(retry);
  expect(retry.getAttribute("aria-busy")).toBe("true");
  expect(retry.textContent).toBe("Retrying…");
  refuse();
  const failed = await screen.findByTestId("action-failed");
  expect(failed.textContent).toContain("The task is running. Nothing changed.");
  expect(retry.parentElement?.contains(failed)).toBe(true);
});

test("a move that asks first is busy from the press, and a failure shows in its dialog", async () => {
  show({ moves: ["restart_checks"] });
  let refuse!: () => void;
  vi.stubGlobal("fetch", () => new Promise<Response>((done) => (refuse = () => done(new Response(JSON.stringify({ detail: "The pull request is closed." }), { status: 409 })))));
  fireEvent.click(screen.getByRole("button", { name: /^Restart the checks/ }));
  const dialog = within(await screen.findByRole("dialog"));
  const confirm = dialog.getByRole("button", { name: "Restart the checks" });
  fireEvent.click(confirm);
  expect(confirm.getAttribute("data-loading")).toBe("true");
  refuse();
  expect((await dialog.findByTestId("confirm-failed")).textContent).toContain("The pull request is closed.");
});
