import { useState, type ReactNode } from "react";
import { Link } from "react-router-dom";
import { Anchor, Button, Group, Stack, Text } from "@mantine/core";
import { IconArrowBackUp, IconExternalLink, IconGitMerge, IconRefresh, IconX } from "@tabler/icons-react";
import type { Task } from "../../api";
import { buttonLabel, described, type Sends } from "../../commands";
import { ConfirmButton } from "../../components/ConfirmButton";
import { ActionButton } from "../../components/ActionButton";
import { VoicePanel } from "../../components/Voice";
import { when } from "../../components/ui";
import { usd } from "../../money";
import { retryLimit } from "./Remedies";
import { TASK } from "./taskCommands";
import { heldBy, WaitsOnOutside } from "../../components/Outside";
import { stepOwner } from "./owners";
import { Said } from "../../components/Said";
import type { Run } from "../../action";

// The Task Manager, at the head of a task's page: who has the task, what the Task Manager saw, and for a task
// that waits on a person, the moves it offers as buttons. The moves and their order are the supervisor's
// (supervisor/moves.py), worked out from how the pull request really stands. The first is the recommended one.


// What the Task Manager says first, by who has the task.
interface Move {
  label: string;
  icon?: ReactNode;
  // Asked before the move runs: the dialog's title and what will happen. A move's dialog says what the move does
  // in this task's state, so it is the move's own and may say more than its command's question.
  asks?: { title: string; says: string };
  // What a move that asks nothing says while its send is out.
  doing?: string;
  // The task's command the move runs (taskCommands.ts), given the task and the spend limit a retry or a restart
  // sends.
  command?: Sends;
  // A move that opens a page instead of doing something here.
  to?: (task: Task) => { href: string; outside?: boolean } | null;
}

// The moves a person is offered for this task, best first, as the server serves them (moves.served): the ones
// the supervisor ranked for a task it handed to a person or set aside, and what a person may always do. A step
// Muxxy takes itself is not among them, and work an outside system holds has none. Every page that draws a
// button for a task's move reads them here.
export function offeredMoves(task: Pick<Task, "standing">): string[] {
  if (heldBy(task)) return [];
  return task.standing?.moves ?? [];
}

// Whether this task's served moves offer the move: what a panel with its own form asks before it shows.
export function offers(task: Pick<Task, "standing">, move: string): boolean {
  return offeredMoves(task).includes(move);
}

// Whether the task's page draws its Cancel at the top, beside its name: a person may stop it, and no move is
// recommended. Otherwise Cancel is among this panel's moves. Both read this, so the page draws Cancel once.
export function cancelOnTop(task: Pick<Task, "standing">): boolean {
  return offers(task, "cancel") && !task.standing?.recommended;
}

function movesFor(task: Task): Record<string, Move> {
  const limit = usd(retryLimit(task, false));
  return {
    merge: {
      label: buttonLabel(TASK.merge),
      icon: <IconGitMerge size={14} />,
      asks: { title: "Merge the pull request?", says: "The review passed. The pull request merges once its checks pass on the latest code of the branch it merges into." },
      command: TASK.merge,
    },
    resolve_and_merge: {
      label: "Resolve the conflict and merge",
      icon: <IconGitMerge size={14} />,
      asks: {
        title: "Resolve the conflict and merge?",
        says: `Muxxy first runs a fix to resolve the conflict with the branch the pull request merges into. Then it runs the checks and a new review, and the pull request merges once that review is clean. The task can spend up to ${limit}.`,
      },
      command: TASK.merge,
    },
    retry_stronger: { label: buttonLabel(TASK.retry_stronger), doing: "Retrying…", icon: <IconArrowBackUp size={14} />, command: TASK.retry_stronger },
    retry: { label: buttonLabel(TASK.retry), doing: "Retrying…", icon: <IconArrowBackUp size={14} />, command: TASK.retry },
    merge_as_is: {
      label: "Merge as it is",
      icon: <IconGitMerge size={14} />,
      asks: { title: "Merge as it is?", says: "The pull request merges as it is, with no more fixes. What its fix rounds left unfixed stays unfixed." },
      command: TASK.merge,
    },
    start_over: {
      label: buttonLabel(TASK.restart),
      icon: <IconArrowBackUp size={14} />,
      asks: { title: TASK.restart.asks.title, says: `${TASK.restart.asks.says} It can spend up to ${limit}.` },
      command: TASK.restart,
    },
    cancel: {
      label: TASK.cancel.label,
      icon: <IconX size={14} />,
      asks: TASK.cancel.asks,
      command: TASK.cancel,
    },
    open_pull_request: {
      label: "Open the pull request",
      icon: <IconExternalLink size={14} />,
      to: (t) => (t.pr_url && /^https?:/.test(t.pr_url) ? { href: t.pr_url, outside: true } : null),
    },
    open_goal: { label: "Open the goal", to: (t) => (t.goal_id ? { href: `/goals/${t.goal_id}` } : null) },
    restart_checks: {
      label: buttonLabel(TASK.restart_checks),
      icon: <IconRefresh size={14} />,
      asks: TASK.restart_checks.asks,
      command: TASK.restart_checks,
    },
    // What only the person's own account settles: each opens Settings at its section.
    reconnect_github: { label: "Reconnect GitHub", to: () => ({ href: "/settings#github" }) },
    add_model_key: { label: "Add a model key", to: () => ({ href: "/settings#model-keys" }) },
    install_app: { label: "Install the GitHub App", to: () => ({ href: "/settings#github" }) },
  };
}

// The served moves this panel has a button for, the recommended one (standing.recommended) filled and marked.
// A move with a form of its own on the task's page (a budget hold, a review, a workflow change) is drawn there.
// Each button is busy from the press until the page shows the answer, and a failure shows beside it (action.ts).
// onChanged: for a page that shows a list the store does not hold.
export function TaskMoves({ task, moves, onChanged }: { task: Task; moves: string[]; onChanged?: () => void }) {
  const [done, setDone] = useState<string | null>(null);
  const known = movesFor(task);
  const offered = moves.filter((id) => known[id] && (!known[id].to || known[id].to!(task)));
  if (!offered.length) return null;

  const go = (id: string) => async (run: Run) => {
    try {
      await run(described(known[id].command!, { task: task.id, amount: retryLimit(task, false) }));
      setDone(id);
    } finally {
      onChanged?.();
    }
  };

  const spends = offered.some((id) => id === "retry" || id === "retry_stronger");
  return (
    <Stack gap={6} mt="xs">
      <Group gap="sm" data-testid="task-manager-moves">
        {offered.map((id) => {
          const move = known[id];
          const first = id === task.standing?.recommended;
          const label = `${move.label}${first ? " (recommended)" : ""}`;
          const variant = first ? "filled" : "default";
          const to = move.to?.(task);
          if (to) {
            return to.outside
              ? <Button key={id} component="a" href={to.href} target="_blank" rel="noreferrer" size="compact-sm" variant={variant} leftSection={move.icon}>{label}</Button>
              : <Button key={id} component={Link} to={to.href} size="compact-sm" variant={variant} leftSection={move.icon}>{label}</Button>;
          }
          if (move.asks) {
            return (
              <ConfirmButton
                key={id}
                size="compact-sm"
                variant={variant}
                color={id === "cancel" ? "red" : undefined}
                disabled={!!done}
                leftSection={move.icon}
                label={done === id ? "Requested" : label}
                title={move.asks.title}
                says={move.asks.says}
                confirm={move.label}
                onConfirm={go(id)}
              />
            );
          }
          return (
            <ActionButton key={id} size="compact-sm" variant={variant} disabled={!!done} leftSection={move.icon} doing={move.doing ?? "Sending…"} run={go(id)}>
              {done === id ? "Sent back to the queue" : label}
            </ActionButton>
          );
        })}
      </Group>
      {spends && !done && <Text size="xs" c="dimmed">A retry can spend up to {usd(retryLimit(task, false))}.</Text>}
    </Stack>
  );
}

export function TaskManagerPanel({ task, status, children, onChanged }: {
  task: Task;
  status: string;
  // What the task's failure says in full, shown under the Task Manager's words.
  children?: ReactNode;
  onChanged?: () => void;
}) {
  const standing = task.standing;
  if (!standing || status === "closed") return children ? <>{children}</> : null;
  // The panel's words come within one budget from the server (said.py `panel`). A record with none is drawn
  // from its own sentence.
  const running = standing.owner === "workflow" && !!task.status_reason;
  const says = standing.panel?.said ?? (running ? task.said : standing.said);
  const written = running ? task.status_reason : standing.reason;
  // An outside system has it: said calmly, with the reason as served, and no button.
  const system = heldBy(task);
  if (system) {
    return (
      <VoicePanel who="manager" note={`last checked ${when(standing.checked_at)}`} testId="task-manager-panel">
        <WaitsOnOutside system={system} size="lg" />
        <Text size="sm" mt={2} data-owner={stepOwner(task)}><Said served={says} raw={written} inline /></Text>
      </VoicePanel>
    );
  }
  const mine = standing.owner === "supervisor";
  const yours = standing.owner === "operator";
  const moves = offeredMoves(task).filter((move) => move !== "cancel" || !cancelOnTop(task));
  return (
    <VoicePanel who="manager" note={`last checked ${when(standing.checked_at)}`} testId="task-manager-panel">
      <Text fw={650} size={yours || mine ? "lg" : "sm"} lh={1.3} data-owner={stepOwner(task)}>{standing.panel?.opening ?? ""}</Text>
      <Text size="sm" mt={2}><Said served={says} raw={written} inline /></Text>
      {moves.length > 0 && <TaskMoves task={task} moves={moves} onChanged={onChanged} />}
      {(yours || mine) && <Text size="xs" c="dimmed" mt={6}>It has been this way since {when(standing.since)}. <Anchor component={Link} to="/help#stuck-tasks" size="xs">How I decide</Anchor></Text>}
      {children && <div style={{ marginTop: 12 }}>{children}</div>}
    </VoicePanel>
  );
}
