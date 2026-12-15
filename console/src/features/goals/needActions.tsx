import { OpenHealthButton } from "../admin/OpenHealthButton";
import { Fragment, useState, type ReactNode } from "react";
import { Box, Button, Group, List, Stack, Text } from "@mantine/core";
import { Link, useNavigate } from "react-router-dom";
import { IconCheck, IconEyeOff, IconGitMerge, IconPlayerPlay, IconRefresh } from "@tabler/icons-react";
import { api, type IssueProgress } from "../../api";
import { ConfirmButton } from "../../components/ConfirmButton";
import { errorText } from "../../components/ReadFailed";
import { Details } from "../../components/Said";
import { IssueLink } from "../../components/ui";
import { HEALTH } from "../admin/healthCommands";
import { startConnect } from "../github/GitHubConnect";
import { tasksApi } from "../tasks/api";
import { retryLimit } from "../tasks/Remedies";
import { TASK } from "../tasks/taskCommands";
import { issueUrl } from "../trackers/refs";
import { reviewLink } from "../tasks/reviewing";
import { ChooseIssues } from "./NotReady";
import { HeldActions, heldButtons } from "./sizing";
import { NEED_KEY_PARAM, NEED_PARAM, needLink } from "./needLink";
import { ActionButton } from "../../components/ActionButton";
import { CommandButton } from "../../components/CommandButton";
import { buttonLabel, described } from "../../commands";
import { GOAL } from "./goalCommands";
import { PLAN } from "./planCommands";
import { useData } from "../../data";

// The buttons for a need about a task or an issue, from the action the need carries (planner/actions.py decides
// it from the records): a review no fix settled is merged as is or sent back for another fix right here, a
// failed task is retried, a held issue gets the buttons that lift its hold, and any issue gets the buttons the
// planner serves for it (sizing.tsx heldButtons) beside its task's. No status is read here.

const findings = (taskId: string) => `/tasks/${taskId}?tab=reviews`;
// What Update the plan asks first (planCommands.ts).
const ACCEPT_FIX = PLAN.accept_fix.asks;

// More than five of anything is a count, with the list one click away (First principles 10).
const SHOWN = 5;

// A GitHub connection missing a permission Muxxy asks for: the button opens GitHub's approval page the way Connect
// GitHub does (startConnect), so the person comes back to where they were, and a form they were filling in stays.
// issues: the refs of the issues held until the person gives it (actions.for_scopes). Each is a link beside the
// button, so the person sees which work waits on it. None for a scope that holds no issue.
export function GrantGitHub({ issues = [] }: { issues?: string[] }) {
  const button = <ActionButton size="xs" color="teal" doing="Opening GitHub…" leftSection={<IconCheck size={14} />} run={startConnect}>Give the permission</ActionButton>;
  if (!issues.length) return button;
  const links = issues.map((ref, i) => (
    <Fragment key={ref}>
      {i > 0 && ", "}
      <IssueLink issueRef={ref} size="xs" />
    </Fragment>
  ));
  // Aligned on the text's baseline, so the button stays put when the list opens under its count.
  return (
    <Group gap="xs" wrap="wrap" align="baseline">
      {button}
      <Box data-testid="grant-issues">
        {issues.length > SHOWN ? <Details label={`Waiting: ${issues.length} issues`}>{links}</Details> : <Text size="xs" c="dimmed">Waiting: {links}</Text>}
      </Box>
    </Group>
  );
}

export function TaskNeedAction({ taskId, action, onDone }: { taskId: string; action: NeedAction | ""; onDone: () => void }) {
  // The task is read only for the spend limit a retry sends. Until the read lands a retry sends none, and the task
  // keeps the limit the server holds (retryLimit). Which buttons show is the need's action.
  const task = useData(tasksApi.task(taskId)).data;
  const open = <Button size="xs" variant="default" component={Link} to={`/tasks/${taskId}`}>Open the task</Button>;
  // The task's commands (taskCommands.ts). The answer is the task's new row, shown at once in every list. The need
  // is settled: the button stays busy until every page that lists the needs has read them again (the send's
  // changes), so the press is answered until the need is gone.
  const merge = (label: string) => (
    <CommandButton command={TASK.merge} given={{ task: taskId }} label={label} size="xs" color="teal" leftSection={<IconGitMerge size={14} />} onDone={onDone} />
  );
  const retry = (label: string) => (
    <CommandButton command={TASK.retry} given={{ task: taskId, amount: retryLimit(task, false) }} label={label} size="xs" variant="default" doing="Retrying…" leftSection={<IconRefresh size={14} />} onDone={onDone} />
  );
  let buttons;
  switch (action) {
    case "settle_review":
      buttons = (
        <>
          {merge("Merge as is")}
          {retry("Try another fix")}
          <Button size="xs" variant="default" component={Link} to={findings(taskId)}>See the findings</Button>
        </>
      );
      break;
    case "merge":
      buttons = <>{merge("Merge")}<Button size="xs" variant="default" component={Link} to={reviewLink(taskId)}>See the changes</Button></>;
      break;
    case "retry":
      buttons = <>{retry("Retry")}{open}</>;
      break;
    default:
      buttons = open;
  }
  return (
    <Group gap="xs" wrap="wrap">
      {buttons}
    </Group>
  );
}

// Starts the work of a goal that only planned: the same move as the goal page's Build this plan. A refusal says why
// beside the button. The button stays busy until every page showing the goal and the needs has read them again.
function BuildPlan({ goalId, onDone, command = GOAL.build, label }: { goalId: string; onDone: () => void; command?: typeof GOAL.build; label?: string }) {
  return <CommandButton command={command} given={{ goal: goalId }} label={label} size="xs" color="teal" doing="Starting…" leftSection={<IconPlayerPlay size={14} />} onDone={onDone} />;
}

// Stops a watching goal's watch: it takes in no new issue, and ends once the issues it holds are done. A refusal
// says why beside the button. The send names what it changes (the goal, the needs), so the button stays busy until
// every page showing them has read them again.
export function StopWatching({ goalId, onDone }: { goalId: string; onDone: () => void }) {
  return <CommandButton command={GOAL.stop_watching} given={{ goal: goalId }} size="xs" variant="default" doing="Stopping…" leftSection={<IconEyeOff size={14} />} onDone={onDone} />;
}

// Files a System health problem as an issue. A refusal says why beside the button, and the Health page is a link
// away for the rest of the problem.
function FileHealthIssue({ signature, onDone }: { signature: string; onDone: () => void }) {
  const [error, setError] = useState<string | null>(null);
  return (
    <Group gap="xs" wrap="wrap">
      <ActionButton
        size="xs"
        color="teal"
        doing="Filing…"
        run={async (run) => {
          try {
            await run(described(HEALTH.file_issue, { problem: signature }));
            setError(null);
            onDone();
          } catch (err) {
            setError(errorText(err));
          }
        }}
      >
        File an issue
      </ActionButton>
      {error && (
        <>
          <Text size="xs" c="red">{error}</Text>
          <OpenHealthButton />
        </>
      )}
    </Group>
  );
}

// Fix it, for a high problem filed as an issue: starts a sysadmin goal on that issue. A refusal says why beside it.
// label: File and fix it while the problem has no issue, as the planner says it (health/store.py, fix_label).
function StartHealthGoal({ signature, label, onDone }: { signature: string; label: string; onDone: () => void }) {
  const [error, setError] = useState<string | null>(null);
  return (
    <Group gap="xs" wrap="wrap">
      <ActionButton
        size="xs"
        color="teal"
        doing="Starting…"
        run={async (run) => {
          try {
            await run(described(HEALTH.fix, { problem: signature }));
            setError(null);
            onDone();
          } catch (err) {
            setError(errorText(err));
          }
        }}
      >
        {label}
      </ActionButton>
      {error && (
        <>
          <Text size="xs" c="red">{error}</Text>
          <OpenHealthButton />
        </>
      )}
    </Group>
  );
}

// The buttons for a need about an issue, read from the issue as the planner serves it now: first the ones it serves
// for the issue's card (HeldActions: what lifts its hold, or Split for a task too large for one run), then its task's.
// shown: the page draws the served ones itself beside this (the Board's card), so they are not drawn twice.
// fallback: shown until the issue is read, when it cannot be, and when it offers nothing, so the need always has a
// button.
export function HeldIssueAction({ goalId, issueRef, action, label, fallback, shown = false, onDone }: { goalId: string; issueRef: string; action: NeedAction | ""; label: string | null; fallback: ReactNode; shown?: boolean; onDone: () => void }) {
  // A need of no goal has no issues to read. One with no list of issues, or that cannot be read, shows the fallback.
  const issue: IssueProgress | null = (useData(goalId ? api.goalIssuesChecked(goalId) : null).data?.issues ?? []).find((i) => i.ref === issueRef) ?? null;
  if (!issue) return <>{fallback}</>;
  const served = heldButtons(issue).length > 0;
  const held = served && !shown ? <HeldActions goalId={goalId} label={label} issue={issue} onChanged={onDone} /> : null;
  const task = issue.task_id ? <TaskNeedAction taskId={issue.task_id} action={action} onDone={onDone} /> : null;
  if (held && task) {
    return (
      <Group gap="xs" wrap="wrap" align="flex-start">
        {held}
        {task}
      </Group>
    );
  }
  // Nothing served and no task, such as a hold no button lifts: what the need offered. Served buttons the page
  // draws beside this need nothing more.
  return held ?? task ?? (served ? null : <>{fallback}</>);
}

// What resolves a need: the page's own button for it. Every need has one.
export type NeedAction =
  | "approve_plan" | "accept_fix" | "build_plan" | "merge" | "review" | "open_task" | "raise_budget" | "open_issue" | "fix_setting" | "fix_problem" | "check_events" | "check_health" | "file_health_issue" | "start_health_goal" | "fix_task_policy"
  | "settle_review" | "retry" | "split_or_run" | "fix_plan" | "answer_plan" | "fix_base" | "choose_issues" | "grant_github" | "no_repo_found" | "resume"
  // A check's time limit that is too low in a repo, listed once for the repo (planner/check_limits.py).
  | "raise_check_limit"
  // A watching goal its month's budget stopped (planner/actions.py WATCH_BUDGET), and a goal whose open issues
  // nothing moves (STUCK), whose button shows the goal's issues.
  | "raise_or_stop_watching" | "stuck_goal"
  // A waiting goal whose start would find nothing to plan, while a goal it waits for has stopped (AWAITED): its
  // button opens that goal.
  | "awaited_stopped"
  // What lifts each other kind of hold on an issue (planner/actions.py LIFTS).
  | "edit_issue" | "read_then_run" | "remove_or_run" | "plan_or_run" | "do_step" | "choose_repo";
// The needs that ask to raise a goal's budget: a goal its budget stopped, and a watching goal its month's budget
// stopped, which may stop watching instead. They belong to the goal's Spend tab, a row about one is keyed by its
// goal, and the Overview offers the raise on the row itself.
export const GOAL_BUDGET_NEEDS: NeedAction[] = ["raise_budget", "raise_or_stop_watching"];
export function raisesGoalBudget(action: string | null | undefined): boolean {
  return (GOAL_BUDGET_NEEDS as string[]).includes(action ?? "");
}
// changes: for accept_fix, what the planner's fix changes in the plan, a line each.
// changes: a fix's changes as a count for each kind. fixes: why the fix was drafted, each gap with what settles it.
// rerun, link, fixable: for fix_base, whether its failed checks can be run again, the page of the first one, and
// whether a fix task can help (planner/actions.py _host_facts): false when every check that fails there stopped where
// the code is not to blame. A need from before it was served shows Fix it.
// search: for fix_problem and check_events, the words the Logs page looks for to show the problem.
// scope, issues: for grant_github, the GitHub permission asked for and the refs of the issues held until it is given.
// signature: for file_health_issue and start_health_goal, the problem its button files or starts a goal for.
// awaited_id: for awaited_stopped, the goal that stopped, which its button opens.
// key: the need's name in GET /v1/needs (planner/needs.py key_of). A link to the need and its Board card name it
// by this key, so two needs with one action each open at their own card. None for a need read another way.
export type Need = { key?: string; what: string; ref: string; action?: NeedAction | ""; task_id?: string; pr_url?: string; changes?: string[]; fixes?: { gap: string; change: string }[]; search?: string; rerun?: boolean; link?: string; fixable?: boolean; scope?: string; issues?: string[]; signature?: string; label?: string; awaited_id?: string };

// Events the goal page listens for, so a need is resolved where it is shown: the plan's approval, and the
// goal's settings (its budget).
export const APPROVE_PLAN = "mh:approve-plan";
// Opens the plan's Plan again, for a plan that cannot be approved as it is.
export const REPLAN = "mh:replan";
export const OPEN_SETTINGS = "mh:open-settings";
export const SHOW_ISSUES = "mh:show-issues";
// What a link to a goal's page asks it to do on arrival, `?do=`, and the event that does it.
export const DO_BY_EVENT: Record<string, string> = { [APPROVE_PLAN]: "approve", [REPLAN]: "replan", [OPEN_SETTINGS]: "budget", [SHOW_ISSUES]: "issues" };
export const EVENT_BY_DO: Record<string, string> = Object.fromEntries(Object.entries(DO_BY_EVENT).map(([event, name]) => [name, event]));
// Opens the tab a need belongs to on the goal's page, at the need (tabs/needMarks.tsx). Its detail names the
// goal, the need's action and the need's key when it has one.
export const OPEN_NEED = "mh:open-need";
// A link to a goal's page that opens it at a need (needLink.ts).
export { NEED_KEY_PARAM, NEED_PARAM, needLink };

// The button for a need shown away from its goal's page: the Overview's Needs you list and the Inbox. Every need
// with an action gets the button that does it, from the one switch below, so no list keeps its own idea of which
// needs have one. Nothing for a need with no action, which its page settles.
export function AwayNeedButton({ need, onDone }: { need: Need & { goal_id?: string; label?: string | null }; onDone: () => void }) {
  if (!need.action) return null;
  return <NeedButton need={need} planning={false} goalId={need.goal_id ?? ""} label={need.label || null} onDone={onDone} away />;
}

// The button that resolves one need, or takes the operator to where they do. Every place the planner asks or
// suggests something shows this one, so a need has the same button wherever it is read.
// planning: the goal is being planned, so a need written before needs had actions, about no issue, is the
// plan's approval.
// away: the button is shown somewhere other than its goal's page (the Overview). What the goal's page does in
// place (its plan's approval, its Plan again, its budget, its issues) is then a link there that opens it.
// heldShown: the page draws the buttons the planner serves for the need's issue beside this one (the Board's card),
// so this draws only the rest.
// onIssue: the button is drawn on one of the need's own issues (the Board's card, the graph's list of issues that
// need attention). The place already names that issue, so the need lists none of the issues it holds.
export function NeedButton({ need, planning, goalId, label, onDone, away = false, heldShown = false, onIssue = false }: { need: Need; planning: boolean; goalId: string; label: string | null; onDone: () => void; away?: boolean; heldShown?: boolean; onIssue?: boolean }) {
  const navigate = useNavigate();
  // On the goal's page a press sends its event; away from it, the same press opens the page with that event
  // sent on arrival (GoalPage reads `do`).
  // The plan's approval and its Plan again are done on the plan's own page, wherever the button is shown.
  const send = (name: string) => () => {
    if (name === APPROVE_PLAN || name === REPLAN) return void navigate(`/goals/${goalId}/plan?do=${DO_BY_EVENT[name]}`);
    void (away ? navigate(`/goals/${goalId}?do=${DO_BY_EVENT[name]}`) : window.dispatchEvent(new CustomEvent(name)));
  };
  // Opens the need's own tab at the need: in place on its goal's page, by a link from anywhere else.
  const openNeed = (action: NeedAction) => () => {
    void (away ? navigate(needLink(goalId, action, need.key)) : window.dispatchEvent(new CustomEvent(OPEN_NEED, { detail: { goalId, action, key: need.key } })));
  };
  const task = need.task_id ?? "";
  const action = need.action || (planning && !need.ref ? "approve_plan" : "");
  switch (action) {
    case "approve_plan":
      return <Button size="xs" color="teal" leftSection={<IconCheck size={14} />} onClick={send(APPROVE_PLAN)}>Approve the plan</Button>;
    case "fix_plan":
      return <Button size="xs" variant="default" leftSection={<IconRefresh size={14} />} onClick={send(REPLAN)}>Plan again</Button>;
    case "build_plan":
      return <BuildPlan goalId={goalId} onDone={onDone} />;
    // A goal that waits for a goal that stopped: its Start ends the wait.
    case "resume":
      return <BuildPlan goalId={goalId} onDone={onDone} command={GOAL.start} label="Start now" />;
    // The same goal, when its start would find nothing to plan: the step is the stopped goal's, on its own page.
    case "awaited_stopped":
      return <Button size="xs" variant="default" component={Link} to={`/goals/${need.awaited_id || goalId}`}>Open the goal it waits for</Button>;
    case "answer_plan":
      // The question and its answers are on the Plan tab: a planned task would loosen a check, a limit or a review.
      return <Button size="xs" color="orange" component={Link} to={`/goals/${goalId}/plan`}>Answer the plan's question</Button>;
    case "accept_fix":
      return (
        <Group gap="xs" wrap="nowrap">
          {/* The command's own question, with what the fix changes listed under its sentence. */}
          <ConfirmButton
            size="xs"
            color="teal"
            label={buttonLabel(PLAN.accept_fix)}
            title={ACCEPT_FIX.title}
            says={
              <Stack gap={4}>
                <Text size="sm">{ACCEPT_FIX.says}</Text>
                <List size="sm" spacing={2}>{(need.changes ?? []).map((line) => <List.Item key={line}>{line}</List.Item>)}</List>
              </Stack>
            }
            confirm={ACCEPT_FIX.confirm}
            leftSection={<IconCheck size={14} />}
            onConfirm={async (run) => {
              await run(described(PLAN.accept_fix, { goal: goalId }));
              onDone();
            }}
          />
          <CommandButton command={PLAN.dismiss_fix} given={{ goal: goalId }} size="xs" variant="default" color="gray" doing="Dismissing…" onDone={onDone} />
        </Group>
      );
    // A need about a task gets the buttons its action names (TaskNeedAction): merge or try another fix on a review
    // no fix settled, merge a pull request, retry a failed task, and Open the task for the rest. Its issue's own
    // served buttons come first, such as Split for a task too large for one run.
    case "merge":
    case "review":
    case "settle_review":
    case "retry":
    case "open_task": {
      const own = task ? <TaskNeedAction taskId={task} action={action} onDone={onDone} /> : <Button size="xs" variant="default" onClick={send(SHOW_ISSUES)}>Show the goal's issues</Button>;
      // Where the page draws the served buttons itself, the task's are all that is left, with no read of the issue.
      return need.ref && !heldShown ? <HeldIssueAction goalId={goalId} issueRef={need.ref} action={action} label={label} fallback={own} onDone={onDone} /> : own;
    }
    // An issue held for something a person lifts: the buttons its hold allows, read from the issue as it is now.
    case "split_or_run":
    case "edit_issue":
    case "read_then_run":
    case "remove_or_run":
    case "plan_or_run":
    case "do_step":
    case "choose_repo": {
      const issues = <Button size="xs" variant="default" onClick={send(SHOW_ISSUES)}>Show the goal's issues</Button>;
      return need.ref ? <HeldIssueAction goalId={goalId} issueRef={need.ref} action={action} label={label} fallback={issues} shown={heldShown} onDone={onDone} /> : issues;
    }
    // Issues that are not in the status their project needs: which of them to include anyway.
    case "choose_issues":
      return <ChooseIssues goalId={goalId} onDone={onDone} />;
    case "grant_github":
      return <GrantGitHub issues={onIssue ? [] : need.issues} />;
    // No repo fit the goal: its Repos field, on the Settings tab.
    case "no_repo_found":
      return <Button size="xs" variant="default" onClick={openNeed("no_repo_found")}>Choose the repos</Button>;
    case "raise_budget":
      return <Button size="xs" variant="default" onClick={openNeed("raise_budget")}>Raise the budget</Button>;
    // A watching goal its month's budget stopped: raise the budget, or stop watching so it ends once its issues
    // are done. Otherwise it starts again next month.
    case "raise_or_stop_watching":
      return (
        <Group gap="xs" wrap="wrap">
          <Button size="xs" variant="default" onClick={openNeed("raise_budget")}>Raise the budget</Button>
          <StopWatching goalId={goalId} onDone={onDone} />
        </Group>
      );
    // A base branch that fails its checks: run them again when they are the code host's, or start the task
    // that fixes it, offered only when a check is the code's to fix (need.fixable). A base whose every check that
    // did not pass stopped offers Rerun checks, then the stopped check's page.
    case "fix_base":
      return (
        <Group gap="xs">
          {need.rerun && <CommandButton command={GOAL.rerun_base} given={{ goal: goalId }} size="xs" color="teal" leftSection={<IconRefresh size={14} />} doing="Rerunning…" onDone={onDone} />}
          {need.fixable !== false && <CommandButton command={GOAL.fix_base} given={{ goal: goalId }} size="xs" color="teal" variant={need.rerun ? "default" : "filled"} leftSection={<IconCheck size={14} />} doing="Starting the fix…" onDone={onDone} />}
          {need.link && <Button size="xs" variant="default" component="a" href={need.link} target="_blank" rel="noreferrer">Open the check</Button>}
        </Group>
      );
    // A check's time limit that is too low: start the one task that raises it.
    case "raise_check_limit":
      return <CommandButton command={GOAL.raise_check_limit} given={{ goal: goalId }} size="xs" color="teal" leftSection={<IconCheck size={14} />} doing="Starting the task…" onDone={onDone} />;
    // A service's setting that fell back to its default: the logs name it, the value and how to fix it.
    case "fix_setting":
      return <Button size="xs" variant="default" component={Link} to="/sysadmin/logs">Open the logs</Button>;
    // System health's high problems, or a problem with Muxxy's own systems: decided on the Health page.
    case "check_health":
      return <OpenHealthButton />;
    // A high defect System health suggests: filed as an issue in the System health settings' tracker.
    case "file_health_issue":
      return <FileHealthIssue signature={need.signature ?? ""} onDone={onDone} />;
    // A high defect filed as an issue: a sysadmin goal starts on the issue.
    case "start_health_goal":
      return <StartHealthGoal signature={need.signature ?? ""} label={need.label || "Fix it"} onDone={onDone} />;
    // The task policy keeps no task slot for System health's goals: set system_parallel there.
    case "fix_task_policy":
      return <Button size="xs" variant="default" component={Link} to="/config?kind=task_policy">Open the task policy</Button>;
    // The event service could not be read, so what the services reported is not known: the logs, at the planner's
    // warning. fix_problem is no longer served (a logged problem is on the Health page) and goes once no planner
    // that serves it is running.
    case "check_events":
    case "fix_problem":
      return <Button size="xs" variant="default" component={Link} to={`/sysadmin/logs?minutes=1440${need.search ? `&q=${encodeURIComponent(need.search)}` : ""}`}>Open the logs</Button>;
    default: {
      const url = need.ref ? issueUrl(need.ref) : null;
      const open = url ? (
        <Button size="xs" variant="default" component="a" href={url} target="_blank" rel="noreferrer">Open the issue</Button>
      ) : (
        <Button size="xs" variant="default" onClick={send(SHOW_ISSUES)}>Show the goal's issues</Button>
      );
      // A need about an issue reads the issue as it is now, whatever the update said when it was written: a
      // held one is split or run as one right here, one with a task gets its task's buttons.
      return need.ref ? <HeldIssueAction goalId={goalId} issueRef={need.ref} action={action} label={label} fallback={open} shown={heldShown} onDone={onDone} /> : open;
    }
  }
}
