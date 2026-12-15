import { cleanup, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { MemoryRouter, useLocation } from "react-router-dom";
import { MantineProvider } from "@mantine/core";
import { afterEach, expect, test, vi } from "vitest";
import type { Command, Given } from "../../commands";
import { forget } from "../../data";
import { theme } from "../../theme";
import { HEALTH } from "../admin/healthCommands";
import { needsYouItems, type ServerNeed } from "../overview/needsYou";
import { TASK } from "../tasks/taskCommands";
import { AwayNeedButton, type NeedAction } from "./needActions";
import { firstButton, needCommand } from "./needCommands";

// A need's command is its first button (needCommands.ts): NeedButton is drawn for every action the planner can
// serve, as the Overview and the Inbox draw it, and its first button must carry the command's label and open
// the command's page or make the command's send. A button changed without its command fails here.

afterEach(() => {
  cleanup();
  vi.unstubAllGlobals();
  forget();
});

type Asked = NonNullable<Given["need"]>;
const ISSUE = "github:o/r#7";
const about = (action: NeedAction, more: Partial<Asked> = {}): Asked => ({ key: `${action}:g-1`, what: "It waits for you.", ref: "", action, goal_id: "g-1", ...more });
const ofTask = (action: NeedAction) => about(action, { task_id: "t-1" });

// Every action, with the needs to try it on. byHand: the button opens a form or leaves for another site, so
// its command opens the goal at the need, where the button is, and only the label is the same.
const CASES: Record<NeedAction, { needs: Asked[]; byHand?: true }> = {
  approve_plan: { needs: [about("approve_plan")] },
  fix_plan: { needs: [about("fix_plan")] },
  build_plan: { needs: [about("build_plan")] },
  resume: { needs: [about("resume")] },
  awaited_stopped: { needs: [about("awaited_stopped", { awaited_id: "g-9" }), about("awaited_stopped")] },
  answer_plan: { needs: [about("answer_plan")] },
  accept_fix: { needs: [about("accept_fix", { changes: ["Adds a task for the tests."] })] },
  merge: { needs: [ofTask("merge"), about("merge")] },
  review: { needs: [ofTask("review")] },
  settle_review: { needs: [ofTask("settle_review")] },
  retry: { needs: [ofTask("retry")] },
  open_task: { needs: [ofTask("open_task"), about("open_task", { task_id: "t-1", ref: ISSUE })] },
  split_or_run: { needs: [about("split_or_run", { ref: ISSUE })] },
  edit_issue: { needs: [about("edit_issue", { ref: ISSUE })] },
  read_then_run: { needs: [about("read_then_run", { ref: ISSUE })] },
  remove_or_run: { needs: [about("remove_or_run", { ref: ISSUE })] },
  plan_or_run: { needs: [about("plan_or_run", { ref: ISSUE })] },
  do_step: { needs: [about("do_step", { ref: ISSUE })] },
  choose_repo: { needs: [about("choose_repo", { ref: ISSUE }), about("choose_repo")] },
  choose_issues: { needs: [about("choose_issues")], byHand: true },
  grant_github: { needs: [about("grant_github", { issues: [ISSUE] })], byHand: true },
  no_repo_found: { needs: [about("no_repo_found")] },
  raise_budget: { needs: [about("raise_budget")] },
  raise_or_stop_watching: { needs: [about("raise_or_stop_watching")] },
  fix_base: { needs: [about("fix_base", { rerun: true }), about("fix_base"), about("fix_base", { rerun: true, fixable: false, link: "https://github.com/o/r/runs/1" })] },
  raise_check_limit: { needs: [about("raise_check_limit")] },
  fix_setting: { needs: [about("fix_setting")] },
  check_health: { needs: [about("check_health")] },
  file_health_issue: { needs: [about("file_health_issue", { signature: "s-1" })] },
  start_health_goal: { needs: [about("start_health_goal", { signature: "s-1", label: "File and fix it" }), about("start_health_goal", { signature: "s-1" })] },
  fix_task_policy: { needs: [about("fix_task_policy")] },
  check_events: { needs: [about("check_events", { search: "could not read" }), about("check_events")] },
  fix_problem: { needs: [about("fix_problem", { search: "could not read" })] },
  stuck_goal: { needs: [about("stuck_goal"), about("stuck_goal", { ref: ISSUE })] },
  open_issue: { needs: [about("open_issue", { ref: ISSUE })] },
};

function Where() {
  const { pathname, search } = useLocation();
  return <p data-testid="where">{pathname + search}</p>;
}

// Draws the need's buttons as a list away from its goal's page does. Returns the sends made and the reads asked.
function draw(need: Asked) {
  const sent: { url: string; method: string; body: string }[] = [];
  const read: string[] = [];
  vi.stubGlobal("fetch", (url: string, init?: RequestInit) => {
    const respond = (body: unknown) => Promise.resolve(new Response(JSON.stringify(body), { status: 200, headers: { "Content-Type": "application/json" } }));
    if (init?.method && init.method !== "GET") {
      sent.push({ url, method: init.method, body: String(init.body ?? "") });
      return respond({ id: "t-1", title: "CSV export", status: "running", max_usd: "5" });
    }
    read.push(url);
    if (url === "/v1/tasks/t-1") return respond({ id: "t-1", title: "CSV export", status: "failed", max_usd: "5" });
    if (url === "/v1/goals/g-1/issues") return respond({ issues: [] });
    return respond({});
  });
  const { container } = render(
    <MantineProvider theme={theme}>
      <MemoryRouter initialEntries={["/"]}>
        <div data-testid="buttons"><AwayNeedButton need={need} onDone={() => undefined} /></div>
        <Where />
      </MemoryRouter>
    </MantineProvider>,
  );
  return { sent, read, first: () => container.querySelector<HTMLElement>('[data-testid="buttons"] button, [data-testid="buttons"] a') };
}

const all = Object.entries(CASES).flatMap(([action, { needs, byHand }]) => needs.map((need, at) => ({ name: `${action}${needs.length > 1 ? ` (${at + 1})` : ""}`, need, byHand })));

test.each(all)("the command for $name is NeedButton's first button", async ({ need, byHand }) => {
  const found = firstButton(need);
  if (!found) throw new Error("a need with an action has a command");
  const { command, label } = found;
  // What the list gives the command: the need, and the spend limit a retry sends, from the task's row.
  const given: Given = { need, amount: need.task_id ? 5 : undefined };
  const drawn = draw(need);
  // The task's row and the issue's served buttons are read first: the buttons are as they stay.
  if (need.task_id) await waitFor(() => expect(drawn.read).toContain("/v1/tasks/t-1"));
  if (need.ref) await waitFor(() => expect(drawn.read).toContain("/v1/goals/g-1/issues"));
  await waitFor(() => expect(drawn.first()?.textContent).toBe(label));
  const button = drawn.first()!;
  if (byHand) return expect("page" in command.runs && command.runs.page(given)).toBe(`/goals/g-1?need=${need.action}&key=${encodeURIComponent(need.key ?? "")}`);
  if ("page" in command.runs) {
    const page = command.runs.page(given);
    // An issue in its tracker opens in a new tab: the link's own address is the command's.
    if (/^https?:/.test(page)) return expect(button.getAttribute("href")).toBe(page);
    fireEvent.click(button);
    return waitFor(() => expect(screen.getByTestId("where").textContent).toBe(page));
  }
  if (!("send" in command.runs)) throw new Error(`${command.id} neither opens a page nor runs a send`);
  const described = command.runs.described(given);
  fireEvent.click(button);
  if (command.asks) {
    expect(await screen.findByText(command.asks.title)).toBeTruthy();
    expect(screen.getByText(command.asks.says)).toBeTruthy();
    expect(drawn.sent).toEqual([]);
    fireEvent.click(within(screen.getByRole("dialog")).getByRole("button", { name: command.asks.confirm }));
  } else expect(command.asks).toBeUndefined();
  await waitFor(() => expect(drawn.sent).toEqual([{ url: described.path, method: described.init.method, body: String(described.init.body ?? "") }]));
  expect(command.changes).toBe(true);
});

// A first button that runs a task's or a System health problem's command is that command (forTask, forProblem):
// the same send, question and optional arguments, for what the need is about.
test("a need's button that runs a task's or a problem's command is that command, for the need's task or problem", () => {
  const sent = (command: Command, given: Given) => {
    const runs = command.runs;
    if (!("send" in runs)) throw new Error(`${command.id} opens a page`);
    const send = runs.described(given);
    return [runs.send, send.path, String(send.init.body ?? "")];
  };
  const pairs: [Asked, Command, Given][] = [
    [ofTask("merge"), TASK.merge, { task: "t-1" }],
    [ofTask("settle_review"), TASK.merge, { task: "t-1" }],
    [ofTask("retry"), TASK.retry, { task: "t-1", amount: 5 }],
    [about("file_health_issue", { signature: "s-1" }), HEALTH.file_issue, { problem: "s-1" }],
    [about("start_health_goal", { signature: "s-1" }), HEALTH.fix, { problem: "s-1" }],
  ];
  for (const [need, command, given] of pairs) {
    const found = firstButton(need)?.command;
    if (!found) throw new Error(`${need.action} has a command`);
    expect([found.asks, found.may], need.action).toEqual([command.asks, command.may]);
    expect(sent(found, { need, amount: 5 }), need.action).toEqual(sent(command, given));
  }
});

test("a need with no action has no command, and an action this console does not know opens the issue or the goal's issues", () => {
  expect(firstButton({ what: "It waits.", ref: "" })).toBeNull();
  const unknown = "later_action" as NeedAction;
  expect(firstButton(about(unknown, { ref: ISSUE }))?.label).toBe("Open the issue");
  expect(firstButton(about(unknown))?.label).toBe("Show the goal's issues");
});

test("an item of the needs list becomes a command labeled by its button and what it is about", () => {
  const served: ServerNeed = { ...about("retry", { task_id: "t-1" }), key: "retry:t-1", asks: "Retry", title: "CSV export", since: "", goal_id: "g-1", goal: "Speed up the build", label: "" };
  const [withRow] = needsYouItems([served], [{ id: "t-1", max_usd: "5" } as never]);
  const [noRow] = needsYouItems([served]);
  const command = needCommand(withRow);
  expect([command?.id, command?.label, command?.takes]).toEqual(["needs.retry:task-t-1", "Retry: CSV export", []]);
  // The retry sends the task's own limit once its row is read, and none before: the task keeps the server's.
  const body = (item: typeof withRow) => {
    const runs = needCommand(item)?.runs;
    return runs && "send" in runs ? String(runs.described({}).init.body) : "";
  };
  expect(JSON.parse(body(withRow))).toEqual({ max_usd: 5 });
  expect(JSON.parse(body(noRow))).toEqual({});
  expect(needCommand(needsYouItems([{ ...served, action: "" }])[0])).toBeNull();
});

test("a failing default branch offers Fix it only when a check is the code's to fix, and the palette follows", async () => {
  const link = "https://github.com/o/r/runs/1";
  const stopped = about("fix_base", { rerun: true, fixable: false, link });
  const drawn = draw(stopped);
  await waitFor(() => expect(drawn.first()?.textContent).toBe("Rerun checks"));
  const buttons = screen.getByTestId("buttons");
  expect([...buttons.querySelectorAll("button, a")].map((b) => b.textContent)).toEqual(["Rerun checks", "Open the check"]);
  expect(within(buttons).getByText("Open the check").closest("a")?.getAttribute("href")).toBe(link);
  // With no page to run them from, nothing is offered here: the need's own page settles it.
  expect(firstButton(about("fix_base", { fixable: false }))).toBeNull();
  cleanup();
  // A check the code is to blame for: Fix it shows beside Rerun checks.
  draw(about("fix_base", { rerun: true, fixable: true, link }));
  await waitFor(() => expect(screen.getByText("Fix it")).toBeTruthy());
});
