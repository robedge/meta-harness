import { useState, type ReactNode } from "react";
import { WaitLine } from "../tasks/WaitLine";
import { Anchor, Badge, Group, Paper, Progress, SimpleGrid, Stack, Text, Tooltip } from "@mantine/core";
import { Link } from "react-router-dom";
import { issueUrl, refLabel, type Goal, type IssueProgress, type MhEvent, type Task } from "../../api";
import { budgetColor, budgetOf, spentOf } from "./budget";
import { budgetUnit, perMonth } from "./watch";
import { PrLink, StatusBadge, IssueLink } from "../../components/ui";
import { BOX_BORDER_WIDTH, useBoxBorder, type BoxColor } from "../../components/boxBorder";
import { projection } from "../tasks/Spend";
import { NowLine } from "../tasks/TaskPath";
import { checksTitle, withBaseFailures } from "../tasks/path";
import { SizeBadge, SizingDoubts, SplitWindows, gapText, heldButtons } from "./sizing";
import { SummarySource } from "./SummarySource";
import { FixIssue } from "./FixIssue";
import { SplitNote } from "./SplitNote";
import { NeedButton } from "./needActions";
import type { ServerNeed } from "../overview/needsYou";
import { originals } from "./splits";
import { heldBy, systemName, useOutside, waitsWords, WaitsOnOutside } from "../../components/Outside";
import { Said } from "../../components/Said";
import { SetAsideWhy } from "./SetAside";
import { SetAsideButton } from "./SetAsideButton";
import { usd } from "../../money";

// The board's columns, in order, each with its color in the board and the graph.
export const COLUMNS = [
  { key: "queued", label: "Queued", color: "gray" },
  { key: "running", label: "Running", color: "blue" },
  { key: "review", label: "In review", color: "violet" },
  { key: "done", label: "Done", color: "teal" },
  { key: "attention", label: "Needs attention", color: "red" },
  // Hidden while empty: a task that failed or was canceled, which nobody is asked about.
  { key: "stopped", label: "Stopped", color: "gray" },
] as const;
export type Column = (typeof COLUMNS)[number]["key"];

// The need each issue's card offers, from the goal's needs (GET /v1/needs, through needsYou.ts). The planner names
// it on the issue by its key (need_key, planner/board.py), split issues and the shared GitHub permission included.
// The Board decides nothing about who is needed; it draws what the list says.
export type NeedOf = (issue: IssueProgress) => ServerNeed | undefined;
export const NO_NEEDS: NeedOf = () => undefined;
export function servedNeed(needs: readonly ServerNeed[]): NeedOf {
  const byKey = new Map(needs.map((n) => [n.key, n]));
  return (issue) => (issue.need_key ? byKey.get(issue.need_key) : undefined);
}

// The outside system an issue waits on, when the planner or its task's standing names one (components/Outside.tsx).
export type HeldOf = (issue: IssueProgress) => string | null;
export const NOT_HELD: HeldOf = () => null;

// Which column an issue is in: the planner decides (planner/board.py), from the same list of needs every page
// reads, so an issue is in Needs attention exactly when that list asks about it.
export function columnOf(issue: Pick<IssueProgress, "column">): Column {
  return issue.column ?? "queued";
}

// Each issue's column, and how far right the graph draws it: past every issue it waits on and every issue it
// was split from. 0 for an issue with none of either among those shown.
export function layout(issues: IssueProgress[]): { column: Map<string, Column>; depth: Map<string, number> } {
  const byRef = new Map(issues.map((i) => [i.ref, i]));
  const column = new Map(issues.map((i) => [i.ref, columnOf(i)]));
  const from = originals(issues);
  const depth = new Map<string, number>();
  const visit = (ref: string, path: Set<string>): number => {
    if (depth.has(ref)) return depth.get(ref)!;
    if (path.has(ref)) return 0; // A cycle: the planner refuses those, so stop rather than loop.
    path.add(ref);
    const deps = [...(byRef.get(ref)?.depends_on ?? []), ...(from.get(ref) ?? [])].filter((d) => byRef.has(d));
    const d = deps.length ? 1 + Math.max(...deps.map((dep) => visit(dep, path))) : 0;
    path.delete(ref);
    depth.set(ref, d);
    return d;
  };
  issues.forEach((i) => visit(i.ref, new Set()));
  return { column, depth };
}


// A card's checks badge color by their state: only a failure of the change is red. A stop and a newer commit's
// checks are no failure of the change, and raise no alarm.
const CHECKS_COLORS: Record<string, string> = { passed: "teal", failed: "red", pending: "yellow", none: "yellow", stopped: "gray", replaced: "gray" };

// What a card's checks badge says on hover: the checks that failed, else those that stopped, else the state in the
// words the task's path uses for it.
function checksTip(checks: NonNullable<IssueProgress["checks"]>): string {
  if (checks.failed.length) return `Failing: ${checks.failed.join(", ")}`;
  if (checks.stopped?.length) return `Stopped: ${checks.stopped.join(", ")}`;
  return checksTitle(checks.state);
}

// events: the steps the issue's task has recorded, for what it is doing now.
// fix: Fix with AI on a card the sizing marks, for the goal named; onFixed is told once an accept shows.
function IssueCard(props: {
  issue: IssueProgress;
  // Its goal is paused, so its badge says whether its task holds, is pausing, or goes on.
  goalPaused?: boolean;
  task?: Task;
  usd?: number;
  actions?: ReactNode;
  events?: MhEvent[];
  // The issues it was split from.
  from?: string[];
  fix?: { goalId: string; onFixed: () => void };
  // Where it stands, in the planner's words (issue.says), and whether the planner says it adds to the status badge
  // (issue.says_shown): only then does the card show it.
  said?: string;
  saidShown?: boolean;
  // What the list of needs asks about it, with its button.
  need?: ServerNeed;
  onNeedDone?: () => void;
  // The outside system it waits on, when one holds its task: said calmly, in place of a failure or a button.
  system?: string | null;
  // The goal to send a set-aside issue's button to, and what runs once it did its work.
  setAside?: { goalId: string; onDone: () => void };
}) {
  const { issue, task } = props;
  const url = issueUrl(issue.ref);
  const to = issue.task_id ? `/tasks/${issue.task_id}` : null;
  // A card with no task of its own, such as a split issue whose parts run in its place, opens its issue in its
  // tracker, which lists the parts. Every card opens something.
  const away = !to && url ? url : null;
  const opens = Boolean(to || away);
  const title = task?.name || task?.title || issue.title || refLabel(issue.ref);
  const checks = issue.checks?.state;
  const split = Boolean(issue.was_split);
  const held = issue.held_reason && !issue.task_id && !split && issue.state !== "closed" ? issue.held_reason : null;
  // A gap a held issue's reason already names is not said twice. A split issue's gaps hold nothing.
  const gap = held || split || issue.state === "closed" ? null : gapText(issue.missing);
  const colors = useBoxBorder();
  const [hovered, setHovered] = useState(false);
  // The card's own actions draw the buttons the planner serves for it (HeldActions). Its need's button leaves those
  // out and draws only the rest, its task's, so each button shows once. A need with no task of its own has nothing
  // left to draw.
  const heldShown = Boolean(props.actions) && props.need?.ref === issue.ref && heldButtons(issue).length > 0;
  const needButton = !heldShown || Boolean(props.need?.task_id);
  return (
    <Paper
      withBorder
      p="xs"
      radius="sm"
      // Its title is a link to the task whose click area covers the card, below its controls (styles.css): a
      // click anywhere but a control opens the task, and so do Cmd-click and middle-click, in a new tab.
      className={opens ? "mh-card-link" : undefined}
      data-testid="issue-card"
      // The key of the need the card shows, so a link to that need opens at this card (tabs/needMarks.tsx).
      data-need-key={props.system ? undefined : props.need?.key}
      // The border the timeline and the graph use. A card that opens its task has the strong one while the pointer
      // is on its title link's area, where a click opens the task, and not on a control above it.
      style={{
        borderStyle: "solid",
        borderWidth: BOX_BORDER_WIDTH,
        borderColor: hovered ? colors.strong : colors.neutral,
      }}
    >
      <Stack gap={4}>
        <Text size="sm" fw={500} lineClamp={2} title={task?.title ?? issue.title ?? undefined}>
          {to ? (
            <Anchor component={Link} to={to} className="mh-card-link-target" c="inherit" underline="never" aria-label={`Open task ${task?.title ?? issue.title ?? issue.ref}`} onMouseEnter={() => setHovered(true)} onMouseLeave={() => setHovered(false)}>
              {title}
            </Anchor>
          ) : away ? (
            <Anchor href={away} target="_blank" rel="noreferrer" className="mh-card-link-target" c="inherit" underline="never" aria-label={`Open issue ${title} in its tracker`} onMouseEnter={() => setHovered(true)} onMouseLeave={() => setHovered(false)}>
              {title}
            </Anchor>
          ) : (
            title
          )}
        </Text>
        <Group gap={6}>
          <IssueLink issueRef={issue.ref} mono />
        </Group>
        <Group gap={6}>
          {/* The one status the planner serves for the issue (board.py shown_of): the Table and the task's page
              show the same. */}
          {(props.system || issue.shown || issue.task_status) && <StatusBadge status={props.system ? "waits_outside" : (issue.shown ?? issue.task_status)!} />}
          <SizeBadge issue={issue} />
          {props.usd !== undefined && props.usd > 0 && <Text size="xs" c="dimmed">{usd(props.usd)}</Text>}
        </Group>
        {/* Why a task that has not started waits: which tasks are changing the same files, or what else. The card
            says it here once, as every list of tasks does. */}
        {task && <WaitLine task={task} />}
        {/* What a running task is doing now, and for how long: "Working" alone does not say. */}
        {issue.at_work && props.events && <NowLine events={props.events} compact />}
        {issue.pr_url && (
          <Group gap={6}>
            <PrLink url={issue.pr_url} size="xs" />
            {checks && props.system ? (
              <Badge size="xs" variant="light" color="gray">checks waiting</Badge>
            ) : checks && (
              <Tooltip label={withBaseFailures(checksTip(issue.checks!), issue.checks?.inherited)}>
                <Badge size="xs" variant="light" color={CHECKS_COLORS[checks] ?? "gray"}>checks {checks}</Badge>
              </Tooltip>
            )}
            <SummarySource issue={issue} />
          </Group>
        )}
        {props.system ? (
          <WaitsOnOutside system={props.system} size="xs" />
        ) : props.need ? (
          <Stack gap={4} data-testid="card-need">
            <Text size="xs" c="red" fw={600}>{props.said}</Text>
            {needButton && <NeedButton need={props.need} planning={false} goalId={props.need.goal_id} label={props.need.label} onDone={props.onNeedDone ?? (() => undefined)} heldShown={heldShown} onIssue />}
          </Stack>
        ) : props.said && props.saidShown ? (
          <Text size="xs" data-testid="card-standing">{props.said}</Text>
        ) : null}
        {issue.refused_reason && <Text size="xs" c="red"><Said raw={issue.refused_reason} inline /></Text>}
        <SplitNote issue={issue} from={props.from} />
        {held && issue.size === "large" ? (
          // Too large for one task: said in parts, since the reason as one sentence is a wall of text.
          <Stack gap={4} data-testid="held-reason">
            <Text size="xs" fw={600} c="orange">Not started: too large for one task</Text>
            {(issue.size_reasons ?? []).length > 0 && (
              <Text size="xs" component="div">
                Why:
                <ul style={{ margin: "2px 0 0", paddingLeft: 16 }}>{issue.size_reasons!.map((r) => <li key={r}>{r}</li>)}</ul>
              </Text>
            )}
            {(issue.split ?? []).length > 0 && (
              <Text size="xs" component="div">
                Suggested split:
                <ol style={{ margin: "2px 0 0", paddingLeft: 16 }}>{issue.split!.map((s) => <li key={s}>{s}</li>)}</ol>
              </Text>
            )}
            <Text size="xs">
              {(issue.split ?? []).length > 0 ? "Split creates those as separate issues, and Muxxy works on them in place of this one. " : ""}{issue.run_label || "Run as one task"} makes one larger pull request, which is more likely to need fixes after review.
            </Text>
          </Stack>
        ) : held ? (
          // The hold in its one served sentence. The reason as recorded, with its author and its files, opens from
          // the button after it.
          <div data-testid="held-reason">
            <Text size="xs" c="orange"><Said served={issue.held_said} raw={held} inline /></Text>
          </div>
        ) : null}
        {issue.set_aside && !props.system && !props.need && (
          <Stack gap={4} data-testid="card-set-aside">
            <SetAsideWhy issue={issue} />
            {props.setAside && <SetAsideButton goalId={props.setAside.goalId} issue={issue} onDone={props.setAside.onDone} />}
          </Stack>
        )}
        {gap && <Text size="xs" c="yellow.8" data-testid="issue-gap">{gap}</Text>}
        {!split && <SizingDoubts issue={issue} />}
        {props.fix && !split && <FixIssue goalId={props.fix.goalId} issue={issue} onAccepted={props.fix.onFixed} />}
        {props.actions}
      </Stack>
    </Paper>
  );
}

// The goal's progress: its tasks done of all, and what they spent against its budget. A task is an issue's work:
// a split issue's parts are its tasks, and the split issue itself is not counted.
// goal: the goal, for how it stands against its budget: past it, the spend line says so and the bar changes color.
export function GoalProgress(props: { issues: IssueProgress[]; all?: IssueProgress[]; spend: Record<string, number>; budget: string | null; onSpend?: () => void; goal?: Goal }) {
  // The parts of a split issue are counted, never the split issue itself: its parts did its work.
  const counted = props.issues.filter((i) => !i.split_in_place);
  const done = counted.filter((i) => columnOf(i) === "done").length;
  const spent = props.goal && perMonth(props.goal) ? spentOf(props.goal) : Object.values(props.spend).reduce((a, b) => a + b, 0);
  const budget = props.budget ? Number(props.budget) : null;
  const projected = projection(spent, done, counted.length);
  const standing = props.goal ? budgetOf(props.goal).state : "ok";
  const words = props.goal ? budgetOf(props.goal).words : null;
  return (
    <Group gap="xl" mb="md" data-testid="goal-progress">
      <Stack gap={2} w={220}>
        <Text size="xs" c="dimmed">{done} of {counted.length} tasks done</Text>
        <Progress value={counted.length ? (100 * done) / counted.length : 0} color="teal" aria-label="Tasks done" />
      </Stack>
      <Stack gap={2} w={220}>
        <Text size="sm" c="dimmed">
          {usd(spent)} spent{props.goal && perMonth(props.goal) ? " this month" : ""}{budget ? ` of ${usd(budget)}${props.goal ? budgetUnit(props.goal) : ""}` : ""}{words && `: ${words}`}
          {projected !== null && done < props.issues.length && !props.goal?.ended && ` · about ${usd(projected)} to finish`}
          {props.onSpend && spent > 0 && (
            <>
              {" · "}
              <Anchor component="button" type="button" size="sm" onClick={props.onSpend}>see where it went</Anchor>
            </>
          )}
        </Text>
        {budget !== null && (
          <Progress aria-label="Budget used" value={Math.min(100, (100 * spent) / budget)} color={props.goal ? (standing !== "ok" ? budgetColor(standing) : spent >= 0.8 * budget ? "yellow" : "blue") : spent >= budget ? "red" : spent >= 0.8 * budget ? "yellow" : "blue"} />
        )}
      </Stack>
    </Group>
  );
}

// actions: what a card offers beyond opening its task, such as Run anyway and Split on an issue the planner held.
export function GoalBoard(props: {
  issues: IssueProgress[];
  // Every issue of the goal, for what was split into what; left out, the ones shown.
  all?: IssueProgress[];
  tasks: Record<string, Task>;
  spend: Record<string, number>;
  actions?: (issue: IssueProgress) => ReactNode;
  // Each running task's recorded steps, by task id, for the line that says what it is doing now.
  steps?: Record<string, MhEvent[]>;
  // The goal, for Fix with AI on each card its sizing marks; left out, the cards offer none.
  goalId?: string;
  // Called once Fix with AI changed an issue and the board shows it.
  onFixed?: () => void;
  // The goal's needs, from the one list (needsYou.ts): what puts an issue in Needs attention, with its button.
  needs?: readonly ServerNeed[];
  // Called once a need's button did its work.
  onNeedDone?: () => void;
  // The goal is paused: its Running column is named Paused. Each card shows the status the planner serves.
  goalPaused?: boolean;
  // The goal whose set-aside issues offer their button on a card in Stopped; left out, the cards offer none.
  setAsideGoalId?: string;
}) {
  const need = servedNeed(props.needs ?? []);
  const held: HeldOf = (issue) => heldBy(issue, props.tasks);
  const { column } = layout(props.issues);
  const from = originals(props.all ?? props.issues);
  const goalId = props.goalId;
  return (
    // Split windows live above the columns: a card that changes column keeps its open window and drafts.
    <SplitWindows issues={props.all ?? props.issues}>
      <SimpleGrid cols={{ base: 1, sm: 3, lg: 5 }} spacing="sm" mb="lg">
        {COLUMNS.map((c) => {
          // A split issue whose parts run in its place has no card: its parts' cards do its work, each says
          // what it was split from, and a card of its own would only follow them from column to column.
          const cards = props.issues.filter((i) => !i.split_in_place && column.get(i.ref) === c.key);
          if (c.key === "stopped" && !cards.length) return null;
          return (
            <Stack key={c.key} gap="xs" data-testid={`column-${c.key}`}>
              <Group gap={6}>
                {/* In a paused goal nothing starts: its Running column is Paused, holding only runs finishing their step. */}
                <Badge color={props.goalPaused && c.key === "running" ? "yellow" : c.color} variant="light">
                  {props.goalPaused && c.key === "running" ? "Paused" : c.label}
                </Badge>
                <Text size="xs" c="dimmed">{cards.length}</Text>
              </Group>
              {cards.map((i) => (
                <IssueCard
                  key={i.ref}
                  issue={i}
                  task={i.task_id ? props.tasks[i.task_id] : undefined}
                  usd={i.task_id ? props.spend[i.task_id] : undefined}
                  events={i.task_id ? props.steps?.[i.task_id] : undefined}
                  actions={props.actions?.(i)}
                  from={from.get(i.ref)}
                  said={i.says}
                  saidShown={i.says_shown}
                  need={need(i)}
                  onNeedDone={props.onNeedDone}
                  system={held(i)}
                  goalPaused={props.goalPaused}
                  setAside={props.setAsideGoalId ? { goalId: props.setAsideGoalId, onDone: props.onNeedDone ?? (() => undefined) } : undefined}
                  fix={goalId ? { goalId, onFixed: () => props.onFixed?.() } : undefined}
                />
              ))}
            </Stack>
          );
        })}
      </SimpleGrid>
    </SplitWindows>
  );
}

const NODE_W = 260;
const NODE_H = 58;
const GAP_X = 72;
const GAP_Y = 16;
// The graph uses color for two things only: work that is done, and work that needs the operator. Everything
// else is neutral and says its state in words, so the picture reads as an order of work and not as a palette.
// Every node's border has the one width the board and the timeline use.
const NODE_COLORS: Record<Column, BoxColor> = {
  queued: "neutral",
  running: "neutral",
  review: "neutral",
  done: "teal",
  attention: "red",
  stopped: "neutral",
};
// SVG centers a stroke on the rectangle's edge: the rectangle is drawn this far inside its node, so the
// whole border shows inside the node's box and no edge of the picture cuts it.
const INSET = BOX_BORDER_WIDTH / 2;
// Where a node's focus ring is drawn: just inside its border, so no edge of the picture cuts it either.
const RING = BOX_BORDER_WIDTH + 2;

// How a split's arrow is dashed, in the graph and its legend.
const DASHES = "5 4";

// A short line drawn as the graph draws its arrows, for the legend.
function ArrowSample({ dashed = false }: { dashed?: boolean }) {
  return (
    <svg width={28} height={10} style={{ flexShrink: 0 }} aria-hidden="true">
      <line x1={0} y1={5} x2={28} y2={5} stroke="var(--mantine-color-dimmed)" strokeWidth={1.5} strokeDasharray={dashed ? DASHES : undefined} />
    </svg>
  );
}

// A node's second line, and a card's: where the issue stands, in the planner's words (planner/board.py). An
// issue an outside system holds says only which system it waits on, which fits in a node.
export function standing(issue: IssueProgress, waits = ""): string {
  return waits || issue.says || "";
}

// The goal's issues in the order they can be worked, and what was split into what. An issue sits to the right
// of every issue it waits on, with a solid arrow from each, and of every issue it was split from, with a dashed
// one. An issue with several originals is drawn once. A goal with neither has nothing to draw, and says so.
export function GoalGraph(props: { issues: IssueProgress[]; all?: IssueProgress[]; tasks: Record<string, Task>; ended?: boolean; needs?: readonly ServerNeed[]; onNeedDone?: () => void }) {
  const need = servedNeed(props.needs ?? []);
  const down = useOutside();
  const held: HeldOf = (issue) => heldBy(issue, props.tasks);
  const waitsOn = (issue: IssueProgress) => (held(issue) ? waitsWords(systemName(held(issue)!, down)) : "");
  const { column, depth } = layout(props.issues);
  const byRef = new Map(props.issues.map((i) => [i.ref, i]));
  const waits = props.issues.some((i) => i.depends_on.some((d) => byRef.has(d)));
  const splits = props.issues.some((i) => (i.split_into ?? []).some((part) => byRef.has(part)));
  const from = originals(props.all ?? props.issues);
  const colors = useBoxBorder();
  // The node under the pointer or holding the keyboard.
  const [lit, setLit] = useState<string | null>(null);
  if (!waits && !splits) {
    return (
      <Paper withBorder p="md" mb="lg" data-testid="graph-no-order">
        <Text size="sm" fw={600}>No issue here waits on another or was split into others</Text>
        <Text size="sm" c="dimmed">
          The graph draws which issue must finish before another can start, and what each split issue became.
          The Board shows where each issue stands. To make one wait on another, add a line "Depends on: #12" to
          its issue.
        </Text>
      </Paper>
    );
  }
  const levels: IssueProgress[][] = [];
  props.issues.forEach((i) => (levels[depth.get(i.ref)!] ??= []).push(i));
  const at = new Map<string, { x: number; y: number }>();
  levels.forEach((level, x) => level.forEach((i, y) => at.set(i.ref, { x: x * (NODE_W + GAP_X), y: y * (NODE_H + GAP_Y) })));
  const width = Math.max(levels.length, 1) * (NODE_W + GAP_X) - GAP_X;
  const height = Math.max(...levels.map((l) => l.length), 1) * (NODE_H + GAP_Y) - GAP_Y;
  return (
    <Stack gap="xs" mb="lg">
      <Group gap="lg" data-testid="graph-legend">
        {waits && (
          <Group gap={6} wrap="nowrap">
            <ArrowSample />
            <Text size="sm" c="dimmed">An arrow points from an issue to one that waits on it.</Text>
          </Group>
        )}
        {splits && (
          <Group gap={6} wrap="nowrap">
            <ArrowSample dashed />
            <Text size="sm" c="dimmed">A dashed arrow points from an issue to one it was split into.</Text>
          </Group>
        )}
        <Group gap={6}><Badge size="xs" color="red" variant="outline">red</Badge><Text size="xs" c="dimmed">needs attention: its button is below the graph</Text></Group>
        <Group gap={6}><Badge size="xs" color="teal" variant="outline">green</Badge><Text size="xs" c="dimmed">done</Text></Group>
      </Group>
      <div style={{ overflowX: "auto" }}>
        {/* A group, not an image: an image's parts are hidden from a screen reader, and each node with a task is a link. */}
        <svg width={width} height={height} role="group" aria-label="The goal's issues in the order they can be worked, and what each split issue became">
          <defs>
            <marker id="goal-graph-arrow" viewBox="0 0 10 10" refX="9" refY="5" markerWidth="7" markerHeight="7" orient="auto-start-reverse">
              <path d="M 0 0 L 10 5 L 0 10 z" fill="var(--mantine-color-dimmed)" />
            </marker>
          </defs>
          {props.issues.flatMap((i) =>
            i.depends_on
              .filter((d) => at.has(d))
              .map((d) => {
                const from = at.get(d)!;
                const to = at.get(i.ref)!;
                return (
                  <line key={`${d}->${i.ref}`} x1={from.x + NODE_W} y1={from.y + NODE_H / 2} x2={to.x - 2} y2={to.y + NODE_H / 2}
                    stroke="var(--mantine-color-dimmed)" strokeWidth={1.5} markerEnd="url(#goal-graph-arrow)" />
                );
              }),
          )}
          {props.issues.flatMap((i) =>
            (i.split_into ?? [])
              .filter((part) => at.has(part) && part !== i.ref)
              .map((part) => {
                const start = at.get(i.ref)!;
                const end = at.get(part)!;
                return (
                  <line key={`${i.ref}=>${part}`} data-testid={`split-${i.ref}-${part}`} x1={start.x + NODE_W} y1={start.y + NODE_H / 2} x2={end.x - 2} y2={end.y + NODE_H / 2}
                    stroke="var(--mantine-color-dimmed)" strokeWidth={1.5} strokeDasharray={DASHES} markerEnd="url(#goal-graph-arrow)" />
                );
              }),
          )}
          {props.issues.map((i) => {
            const p = at.get(i.ref)!;
            const came = (from.get(i.ref) ?? []).map(refLabel).join(" and ");
            const why = i.was_split ? i.split_why || (i.split_into?.length ? null : i.held_reason) : null;
            const task = i.task_id ? props.tasks[i.task_id] : undefined;
            const where = column.get(i.ref)!;
            const title = task?.name || task?.title || i.title || refLabel(i.ref);
            // Under the pointer or holding the keyboard: a light fill, and a neutral node's border turns strong.
            const on = lit === i.ref;
            const face = (
              <>
                <title>{`${title} (${refLabel(i.ref)}): ${standing(i, waitsOn(i))}${why ? `. ${why}` : ""}${came ? `. Split from ${came}` : ""}`}</title>
                {/* Done and needs-you keep their border's color and width under the pointer and the keyboard. */}
                <rect x={INSET} y={INSET} width={NODE_W - BOX_BORDER_WIDTH} height={NODE_H - BOX_BORDER_WIDTH} rx={6}
                  fill={on ? "var(--mantine-color-default-hover)" : "var(--mantine-color-body)"}
                  stroke={on && NODE_COLORS[where] === "neutral" ? colors.strong : colors[NODE_COLORS[where]]} strokeWidth={BOX_BORDER_WIDTH} />
                {/* The focus ring, inside the border, shown only while the keyboard is on the node (styles.css). */}
                {i.task_id && (
                  <rect className="mh-graph-ring" x={RING} y={RING} width={NODE_W - 2 * RING} height={NODE_H - 2 * RING} rx={4}
                    fill="none" stroke="var(--mantine-primary-color-filled)" strokeWidth={2} />
                )}
                {/* A long title ends in "…" well before the node's right border. */}
                <text x={10} y={19} fontSize={12} fontWeight={600} fill="var(--mantine-color-text)">{title.length > 36 ? `${title.slice(0, 35)}…` : title}</text>
                <text x={10} y={35} fontSize={11} fill={where === "attention" ? "var(--mantine-color-red-5)" : "var(--mantine-color-text)"}>{standing(i, waitsOn(i))}</text>
                <text x={10} y={50} fontSize={10} fill="var(--mantine-color-dimmed)">{refLabel(i.ref).split("/").pop()}</text>
              </>
            );
            return (
              <g key={i.ref} transform={`translate(${p.x},${p.y})`} data-testid={`node-${i.ref}`} data-column={where}>
                {/* A node with a task is a link to it, as a Board card's title is: Enter or a click opens the task, and
                    Cmd-click or a middle click opens it in a new tab. */}
                {i.task_id ? (
                  <Link to={`/tasks/${i.task_id}`} className="mh-graph-node" aria-label={`Open task ${title}`}
                    onMouseEnter={() => setLit(i.ref)} onMouseLeave={() => setLit(null)} onFocus={() => setLit(i.ref)} onBlur={() => setLit(null)}>
                    {face}
                  </Link>
                ) : (
                  face
                )}
              </g>
            );
          })}
        </svg>
      </div>
      <NeedButtons issues={props.issues.filter((i) => column.get(i.ref) === "attention")} need={need} onDone={props.onNeedDone} />
    </Stack>
  );
}

// Each issue that needs attention, with what it asks and the need's own button: the graph draws no buttons in
// its boxes. Each line carries its need's key, as a Board card does, so a link to the need opens at it.
function NeedButtons({ issues, need, onDone }: { issues: IssueProgress[]; need: NeedOf; onDone?: () => void }) {
  if (!issues.length) return null;
  return (
    <Stack gap="xs" data-testid="graph-needs">
      {issues.map((i) => {
        // The list of needs is read beside the issues: one it does not hold yet gets its button once it does.
        const asked = need(i);
        if (!asked) return null;
        return (
          <Group key={i.ref} gap="sm" wrap="nowrap" data-need-key={asked.key}>
            <Text size="sm" style={{ flex: 1 }}>{i.title || <IssueLink issueRef={i.ref} />}: {asked.asks || asked.what}</Text>
            <NeedButton need={asked} planning={false} goalId={asked.goal_id} label={asked.label} onDone={onDone ?? (() => undefined)} onIssue />
          </Group>
        );
      })}
    </Stack>
  );
}
