import { buttonLabel, bind, opens, type Asks, type Command, type Given, type Runs, type Sends } from "../../commands";
import { HEALTH } from "../admin/healthCommands";
import type { NeedsYouItem } from "../overview/needsYou";
import { retryLimit } from "../tasks/Remedies";
import { TASK } from "../tasks/taskCommands";
import { issueUrl } from "../trackers/refs";
import { GOAL } from "./goalCommands";
import { needLink } from "./needLink";
import { PLAN } from "./planCommands";

// Each item of the needs list as a command: the first button NeedButton shows for it away from its goal's page
// (needActions.tsx), under that button's label. The planner decides what needs a person and which action each
// need carries (planner/needs.py); this says only what that action's first button opens or sends, so a caller
// with no button to press, such as the palette, runs the same thing. A first button that runs a goal's, a task's
// or a System health problem's command is that command, for what the need is about (forGoal, forTask,
// forProblem), so its send and its question are said once.
// needCommands.test.tsx draws NeedButton for every action and fails when its first button and the command here
// differ in label, page or send.
//
// A button that opens a form or leaves for another site has no one send: Choose issues, and Give the
// permission, which goes to GitHub. Its command opens the goal at the need, where the button is. The buttons
// the planner serves for a held issue (sizing.tsx heldButtons) come from a read of the issue, so the command for
// such a need shows the goal's issues, as NeedButton does until that read lands.

type Needed = NonNullable<Given["need"]>;

// The need a command was given. A command here runs only for an item of the needs list.
function need(given: Given): Needed {
  if (!given.need) throw new Error("A command for a need ran without the need.");
  return given.need;
}
const goal = (given: Given) => need(given).goal_id ?? "";
const task = (given: Given) => need(given).task_id ?? "";
// The goal's page, open at the need: the tab it belongs to, at its own card.
const atNeed = (action: string) => (given: Given) => needLink(goal(given), action, need(given).key);

function forNeed(name: string, label: string, says: string, runs: Runs, asks?: Asks): Command {
  return { id: `needs.${name}`, label, says, takes: ["need"], changes: "send" in runs, asks, runs };
}

// The words the need's button has for a command, when they are not the command's own.
type Worded = { label?: string; says?: string };

// A command as a need's: the same send, question and optional arguments, for what the need is about (about).
function asNeed(name: string, command: Sends, about: (given: Given) => Given, named: Worded): Command {
  const runs: Runs = { send: command.runs.send, described: (given) => command.runs.described(about(given)) };
  return { ...forNeed(name, named.label ?? buttonLabel(command), named.says ?? command.says, runs, command.asks), may: command.may };
}

// A goal's command, for the goal the need is about.
const forGoal = (name: string, command: Sends, named: Worded = {}) => asNeed(name, command, (given) => ({ goal: goal(given) }), named);
// A task's command, for the need's task, with the spend limit a retry sends from the task's row (retryLimit).
// None: the task keeps its own.
const forTask = (name: string, command: Sends, named: Worded = {}) => asNeed(name, command, (given) => ({ task: task(given), amount: given.amount }), named);
// A System health problem's command, for the problem the need names.
const forProblem = (name: string, command: Sends, named: Worded = {}) => asNeed(name, command, (given) => ({ problem: need(given).signature ?? "" }), named);

// One command for each first button. Two needs may share one, such as Raise the budget.
export const NEED = {
  approve_plan: forNeed("approve_plan", "Approve the plan", "Opens the plan, where you approve it.", opens((given) => `/goals/${goal(given)}/plan?do=approve`)),
  plan_again: forNeed("plan_again", "Plan again", "Opens the plan, where you ask for a new one.", opens((given) => `/goals/${goal(given)}/plan?do=replan`)),
  build_plan: forGoal("build_plan", GOAL.build),
  start_now: forGoal("start_now", GOAL.start, { label: "Start now", says: "Starts the goal now, without the goal it waits for." }),
  open_awaited: forNeed("open_awaited", "Open the goal it waits for", "Opens the goal this one waits for, which has stopped.", opens((given) => `/goals/${need(given).awaited_id || goal(given)}`)),
  answer_plan: forNeed("answer_plan", "Answer the plan's question", "Opens the plan, where its question and the answers are.", opens((given) => `/goals/${goal(given)}/plan`)),
  accept_fix: forGoal("accept_fix", PLAN.accept_fix),
  merge: forTask("merge", TASK.merge),
  merge_as_is: forTask("merge_as_is", TASK.merge, { label: "Merge as is", says: "Merges the task's pull request as it is, with what its fix rounds left unfixed." }),
  retry: forTask("retry", TASK.retry, { says: "Runs the failed task again." }),
  open_task: forNeed("open_task", "Open the task", "Opens the task's page.", opens((given) => `/tasks/${task(given)}`)),
  show_issues: forNeed("show_issues", "Show the goal's issues", "Opens the goal at its issues.", opens((given) => `/goals/${goal(given)}?do=issues`)),
  choose_issues: forNeed("choose_issues", "Choose issues", "Opens the goal, where you choose which issues that are not ready to include.", opens(atNeed("choose_issues"))),
  grant_github: forNeed("grant_github", "Give the permission", "Opens the goal, where you give Muxxy the GitHub permission it asks for.", opens(atNeed("grant_github"))),
  choose_repos: forNeed("choose_repos", "Choose the repos", "Opens the goal's settings at its repos.", opens(atNeed("no_repo_found"))),
  raise_budget: forNeed("raise_budget", "Raise the budget", "Opens the goal's spend, where you raise its budget.", opens(atNeed("raise_budget"))),
  rerun_base: forGoal("rerun_base", GOAL.rerun_base),
  fix_base: forGoal("fix_base", GOAL.fix_base),
  raise_check_limit: forGoal("raise_check_limit", GOAL.raise_check_limit),
  open_logs: forNeed(
    "open_logs",
    "Open the logs",
    "Opens the logs at what the need is about.",
    opens((given) => (need(given).action === "fix_setting" ? "/sysadmin/logs" : `/sysadmin/logs?minutes=1440${need(given).search ? `&q=${encodeURIComponent(need(given).search ?? "")}` : ""}`)),
  ),
  open_health: forNeed("open_health", "Open Muxxy Health", "Opens the Muxxy Health page.", opens(() => "/sysadmin/health")),
  file_health_issue: forProblem("file_health_issue", HEALTH.file_issue, { label: "File an issue", says: "Files the System health problem as an issue." }),
  start_health_goal: forProblem("start_health_goal", HEALTH.fix, { says: "Starts a goal that fixes the System health problem." }),
  open_task_policy: forNeed("open_task_policy", "Open the task policy", "Opens the task policy in Configuration.", opens(() => "/config?kind=task_policy")),
  open_issue: forNeed("open_issue", "Open the issue", "Opens the issue in its tracker.", opens((given) => issueUrl(need(given).ref) ?? `/goals/${goal(given)}?do=issues`)),
} satisfies Record<string, Command>;

export const NEED_COMMANDS: Command[] = Object.values(NEED);

// The command for a need's first button, and the label that button shows for this need. Null for a need with
// no action, which its page settles.
export function firstButton(asked: Needed): { command: Command; label: string } | null {
  const named = (command: Command, label = buttonLabel(command)) => ({ command, label });
  // A need about a task gets its task's button; with no task, the goal's issues.
  const ofTask = (command: Command) => named(asked.task_id ? command : NEED.show_issues);
  switch (asked.action) {
    case undefined:
    case "":
      return null;
    case "approve_plan":
      return named(NEED.approve_plan);
    case "fix_plan":
      return named(NEED.plan_again);
    case "build_plan":
      return named(NEED.build_plan);
    case "resume":
      return named(NEED.start_now);
    case "awaited_stopped":
      return named(NEED.open_awaited);
    case "answer_plan":
      return named(NEED.answer_plan);
    case "accept_fix":
      return named(NEED.accept_fix);
    case "merge":
      return ofTask(NEED.merge);
    case "settle_review":
      return ofTask(NEED.merge_as_is);
    case "retry":
      return ofTask(NEED.retry);
    case "review":
    case "open_task":
      return ofTask(NEED.open_task);
    case "split_or_run":
    case "edit_issue":
    case "read_then_run":
    case "remove_or_run":
    case "plan_or_run":
    case "do_step":
    case "choose_repo":
      return named(NEED.show_issues);
    case "choose_issues":
      return named(NEED.choose_issues);
    case "grant_github":
      return named(NEED.grant_github);
    case "no_repo_found":
      return named(NEED.choose_repos);
    case "raise_budget":
    case "raise_or_stop_watching":
      return named(NEED.raise_budget);
    // A fix task only when a check is the code's to fix (fixable), as the need's own buttons show it. With neither,
    // the checks have no page to run them from either (rerun and link come from the same pages), so the need's own
    // page settles it.
    case "fix_base":
      return asked.rerun ? named(NEED.rerun_base) : asked.fixable === false ? null : named(NEED.fix_base);
    case "raise_check_limit":
      return named(NEED.raise_check_limit);
    case "fix_setting":
    case "check_events":
    case "fix_problem":
      return named(NEED.open_logs);
    case "check_health":
      return named(NEED.open_health);
    case "file_health_issue":
      return named(NEED.file_health_issue);
    // The planner says the label: File and fix it while the problem has no issue.
    case "start_health_goal":
      return named(NEED.start_health_goal, asked.label || NEED.start_health_goal.label);
    case "fix_task_policy":
      return named(NEED.open_task_policy);
    // An action this console does not know: the issue in its tracker, or the goal's issues.
    default:
      return named(asked.ref && issueUrl(asked.ref) ? NEED.open_issue : NEED.show_issues);
  }
}

// An item of the needs list as a command that takes nothing more, labeled by its button and what the item is
// about: "Approve the plan: Speed up the build". Null for an item with no action.
export function needCommand(item: NeedsYouItem): Command | null {
  const first = firstButton(item.need);
  if (!first) return null;
  const given: Given = { need: item.need, amount: retryLimit(item.task, false) };
  return bind(first.command, given, { id: `${first.command.id}:${item.key}`, label: `${first.label}: ${item.title}` });
}
