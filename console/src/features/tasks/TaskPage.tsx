import { useCallback, useEffect, useMemo, useRef, useState } from "react";
import { CopyId, taskName } from "../../components/TaskName";
import { Link } from "react-router-dom";
import { useLocation, useParams, useSearchParams } from "react-router-dom";
import { Anchor, Badge, Button, Center, Code, Group, Loader, Paper, SegmentedControl, Stack, Text } from "@mantine/core";
import { IconX } from "@tabler/icons-react";
import { api, goalTitle, type MhEvent, type Task } from "../../api";
import { buttonLabel, described } from "../../commands";
import { TASK } from "./taskCommands";
import { Checks, checksLabel, useChecks } from "./Checks";
import { Reviews } from "./Reviews";
import { SpendReport } from "./SpendReport";
import { BudgetHold } from "./BudgetHold";
import { WorkflowApproval } from "./WorkflowApproval";
import { WaitingToStart } from "./WaitingToStart";
import { ReviewBanner } from "./reviewing";
import { OperatorReview } from "./OperatorReview";
import { TaskActions } from "./TaskActions";
import { cancelOnTop, TaskManagerPanel } from "./TaskManagerPanel";
import { TaskFailure, TITLES } from "./TaskFailure";
import { NowLine, TaskPath, waitsForChecks } from "./TaskPath";
import { steps } from "./path";
import { STEP_EVENTS } from "./path";
import { Plan } from "./Plan";
import { PlanningBoard } from "./PlanningBoard";
import { PLANNING_EVENTS } from "./planning";
import { SteerBox, steerable } from "./SteerBox";
import { CompareAttempts, RunAttempts } from "./Attempts";
import { Changes } from "./Changes";
import { OpeningSummaryBadge, PullSummaries } from "./PullSummaries";
import { provenanceFacts } from "./Provenance";
import { taskTimeFacts } from "./TaskTimes";
import { SpendLine, spendOf } from "./Spend";
import { PROVENANCE_EVENT, RunProvenance } from "./RunProvenance";
import { useEventStream } from "../../hooks";
import { describe, fold, type Line, type TileFacts } from "../../terminal";
import { Terminal } from "../../components/Terminal";
import { SideScroll } from "../../components/SideScroll";
import { ErrorAlert, Facts, IssueLink, PageHeader, PrLink, SectionTitle, StatusBadge, usePageTitle } from "../../components/ui";
import { statusLabel } from "../../components/status";
import { sayServed } from "../../said";
import { heldBy, WaitsOnOutside } from "../../components/Outside";
import { statusOf, useNeededTasks } from "./shownStatus";
import { NoSuchRecord, readNotFound } from "../../components/NoSuchRecord";
import { errorMore, errorText, ReadFailed } from "../../components/ReadFailed";
import { ConfirmButton } from "../../components/ConfirmButton";
import { Refreshing } from "../../components/Refreshing";
import { fresh, useData } from "../../data";

const FIRST = 400;

// The Task Manager or the planner has the task: its card says what there is to say, with no failure box.
const ownedByManager = (task: Task) => task.standing?.owner === "supervisor" || task.standing?.owner === "planner";

const TABS = ["timeline", "terminal", "changes", "checks", "reviews", "attempts", "spend"] as const;
export type Tab = (typeof TABS)[number];

const DETAILS_KEY = "mh.task.details";

// The tab a task page URL shows: the one it names, else the Terminal when it names a run, else the Timeline.
export function tabOf(params: URLSearchParams): Tab {
  const named = params.get("tab");
  if (named && (TABS as readonly string[]).includes(named)) return named as Tab;
  return params.get("run") ? "terminal" : "timeline";
}

// An event as a terminal line, carrying its run so one run's lines can be shown alone.
function withRun(e: MhEvent): Line | null {
  const line = describe(e);
  return line ? { ...line, run: e.run_id } : null;
}
const OLDER = 200;

// Events (or their terminal lines) added to the ones held, each once, in position order.
export function merge<T extends { position: number }>(current: T[], more: T[]): T[] {
  const held = new Set(current.map((e) => e.position));
  const added = more.filter((e) => !held.has(e.position)).sort((a, b) => a.position - b.position);
  if (!added.length) return current;
  const last = current.at(-1)?.position ?? 0;
  // A live event comes after every one held, so it needs no sort.
  if (added.every((e) => e.position > last)) return [...current, ...added];
  return [...current, ...added].sort((a, b) => a.position - b.position);
}
const EMPTY: TileFacts = { turn: 0, usd: 0, model: "", status: null };
const STREAM_COLORS: Record<string, string> = { live: "teal", connecting: "yellow", reconnecting: "orange", idle: "gray" };

// One task: its facts, cancel, and its run as a live terminal. The terminal opens at the newest
// events and loads older ones as you scroll up.
export const PLANNER_TASK = "Planner task";
export const PLAN_REVIEW_TASK = "Plan review task";

export function TaskPage() {
  const { taskId = "" } = useParams();
  const needed = useNeededTasks();
  // The task's row, read again whenever it changes (data.ts). The run log below is the page's own: its first page,
  // the older pages it scrolls to and the live stream.
  const taskRead = useData(api.task(taskId));
  const task = taskRead.data;
  const [lines, setLines] = useState<Line[]>([]);
  // The raw events, for the timeline; the terminal shows them as lines.
  const [events, setEvents] = useState<MhEvent[]>([]);
  // ?run=<run id> opens on one run's events, as a cell on the activity map links; null shows every run.
  const [params, setParams] = useSearchParams();
  const onlyRun = params.get("run");
  const [facts, setFacts] = useState<TileFacts>(EMPTY);
  const [from, setFrom] = useState<number | null>(null);
  // Why the run log's first page could not be read.
  const [logError, setLogError] = useState<{ error: string; more: string } | null>(null);
  // The task's review rounds, for the Reviews tab, read once the task has a pull request.
  // The tab is in the URL (?tab=), so a link can name it and Back returns to the one before. A link to one run
  // (?run=) with no tab opens the Terminal on that run, which is what "Sent to fix run 3" means to show.
  const tab = tabOf(params);
  // A link that names a tab brings that tab's content into view; choosing a tab on the control itself does not.
  const location = useLocation();
  const tabsTop = useRef<HTMLDivElement>(null);
  const scrolledFor = useRef<string | null>(null);
  const pickedHere = useRef(false);
  const named = params.has("tab") || params.has("run");
  const loaded = task !== null;
  useEffect(() => {
    if (!loaded || scrolledFor.current === location.key) return;
    scrolledFor.current = location.key;
    if (pickedHere.current) {
      pickedHere.current = false;
      return;
    }
    if (named) tabsTop.current?.scrollIntoView({ behavior: "smooth", block: "start" });
  }, [loaded, location.key, named]);
  const setTab = (next: Tab) => {
    pickedHere.current = true;
    const kept: Record<string, string> = { tab: next };
    // One run's filter belongs to the views that show runs.
    if (onlyRun && (next === "terminal" || next === "timeline")) kept.run = onlyRun;
    setParams(kept);
  };
  // The task's review rounds, for the Reviews tab, read once the task has a pull request. A failed read is not
  // "no review yet": the tab says it could not be read.
  const reviews = useData(task?.pr_url ? api.reviews(taskId) : null);
  const rounds = reviews.data;
  const reviewsFailed = reviews.error;
  // The task's goal's name, for the link back to it. Null until read, or when the task has no goal.
  const goal = useData(task?.goal_id ? api.goal(task.goal_id) : null).data;
  const goalName = goal ? goalTitle(goal) : null;
  // What the task's runs have spent, as the Task API's spend report counts it: the one figure the header, the
  // Spend tab and the path show. A report that says no total leaves the live sum of the model calls on show.
  const report = useData(api.taskSpend(taskId)).data;
  const spent = report?.totals?.usd == null ? undefined : Number(report.totals.usd) || 0;
  const oldest = useRef<number | null>(null);
  const newest = useRef(0);
  const loadingOlder = useRef(false);
  const exhausted = useRef(false);

  // The run log's newest page, read when the task is opened. The stream adds what comes after it.
  useEffect(() => {
    let stale = false;
    setLines([]);
    setEvents([]);
    setFacts(EMPTY);
    setFrom(null);
    setLogError(null);
    exhausted.current = false;
    fresh(api.events([taskId], FIRST)).then(
      (page) => {
        if (stale) return;
        setLines((current) => merge(current, page.events.map(withRun).filter((l): l is Line => l !== null)));
        setEvents((current) => merge(current, page.events));
        setFacts(page.events.reduce(fold, EMPTY));
        oldest.current = page.events[0]?.position ?? null;
        exhausted.current = page.events.length < FIRST;
        newest.current = Math.max(page.events.at(-1)?.position ?? 0, page.latest_position);
        setFrom(newest.current);
      },
      (err) => void (!stale && setLogError({ error: errorText(err), more: errorMore(err) })),
    );
    return () => {
      stale = true;
    };
  }, [taskId]);

  // Every run's prompt, older runs' too: the first page holds only the newest events, and the timeline (or a
  // ?run= link to an older run) would otherwise show no prompt for those runs. The terminal gets them too, so an
  // older run's Terminal opens on its prompt. Every step of the task's path too, however old, so the picture of it
  // is whole. turn_started too, so the header counts every turn and run, not only those on the loaded pages. Every
  // run's provenance too, for the details' list of where each run came from. A planning task's drafted tasks, its
  // summary and the planner's work after its run, with the run's reads.
  // Null until the task is read.
  const plans = task ? task.task_type === "plan" : null;
  useEffect(() => {
    if (plans === null) return;
    let stale = false;
    const planning = plans ? PLANNING_EVENTS : [];
    api.taskEvents([taskId], [...new Set(["run_prompt", "turn_started", "task_status_changed", PROVENANCE_EVENT, ...STEP_EVENTS, ...planning])]).then((prompts) => {
      if (stale) return;
      setEvents((current) => merge(current, prompts));
      // The terminal takes only the prompts: older steps reach it in order, as it scrolls up.
      setLines((current) => merge(current, prompts.filter((e) => e.event_type === "run_prompt").map(withRun).filter((l): l is Line => l !== null)));
    }, () => undefined);
    return () => {
      stale = true;
    };
  }, [taskId, plans]);

  // What an event changes of the task, its reviews and its spend, the store reads again by itself (changes.ts).
  const onEvent = useCallback((e: MhEvent) => {
    if (e.position <= newest.current) return;
    newest.current = e.position;
    setFacts((f) => fold(f, e));
    // A prompt read with every run's prompts may come again on the stream.
    setEvents((current) => merge(current, [e]));
    const line = withRun(e);
    if (line) setLines((current) => merge(current, [line]));
  }, []);

  const state = useEventStream(from === null ? [] : [taskId], from, onEvent);

  const loadOlder = useCallback(async () => {
    if (loadingOlder.current || exhausted.current || oldest.current === null) return;
    loadingOlder.current = true;
    try {
      const page = await fresh(api.events([taskId], OLDER, oldest.current));
      exhausted.current = page.events.length < OLDER;
      if (page.events.length) {
        oldest.current = page.events[0].position;
        const older = page.events.map(withRun).filter((l): l is Line => l !== null);
        setLines((current) => merge(current, older));
        setEvents((current) => merge(current, page.events));
      }
    } finally {
      loadingOlder.current = false;
    }
  }, [taskId]);

  // The code host's checks, read while someone can see them: on the Checks tab, and while the task waits for
  // them, when the timeline's step and the line above the terminal say how they stand. Read again at each step.
  const newestStep = useMemo(() => steps(events).at(-1), [events]);
  const checksRead = useChecks(taskId, !!task?.pr_url && (tab === "checks" || waitsForChecks(newestStep)), events.length);
  const checks = checksRead.checks;

  // Whether the task's facts are unfolded: closed unless this browser last left them open.
  const [detailsOpen, setDetailsOpen] = useState(() => {
    try {
      return window.localStorage.getItem(DETAILS_KEY) === "open";
    } catch {
      return false;
    }
  });
  const toggleDetails = () => {
    setDetailsOpen((open) => {
      try {
        window.localStorage.setItem(DETAILS_KEY, open ? "closed" : "open");
      } catch {
        // Without storage the choice lasts for this page only.
      }
      return !open;
    });
  };

  // An unknown task's page is NoSuchRecord's, which sets its own title: this page passes no kind, so "Task · Muxxy"
  // does not replace it.
  const missing = !task && readNotFound(taskRead);
  usePageTitle(task ? (task.task_type === "plan" ? ((task.external_ref ?? "").startsWith("plan-review") ? PLAN_REVIEW_TASK : PLANNER_TASK) : taskName(task)) : null, missing ? undefined : "Task");
  if (missing) return <NoSuchRecord kind="task" id={taskId} />;
  if (!task) return taskRead.error ? <><PageHeader title="Task" /><ErrorAlert error={taskRead.error} more={taskRead.more} /></> : <Center h={240}><Loader /></Center>;
  // A read that failed keeps the task shown, and says why.
  const failed = taskRead.error ? { error: taskRead.error, more: taskRead.more } : logError;
  const status = facts.status ?? task.status;
  // As every list shows it (shownStatus.ts). The page's event stream can be a moment ahead of the task it last
  // read: until the read catches up, it shows the new status as it is.
  const shown = statusOf(status === task.status ? task : { ...task, status, shown: undefined }, needed);
  // Only a running task has a run under way; an ended one's output is the record of its runs.
  const running = status === "running";
  // Whether it has ended is the Task API's to say (tasks/store.py), never the page's from the raw status.
  const ended = !!task.ended;
  // Whether a person may stop it is the server's (moves.served). Cancel shows once: up here when no move is
  // recommended, or else among the panel's moves (cancelOnTop).
  const cancellable = cancelOnTop(task);
  // The outside system the task waits on, when one holds it: its failure and its checks then ask nothing.
  const system = heldBy(task);
  // What stopping it does, by where it is: said before it is stopped.
  const cancelSays =
    status === "running"
      ? "This stops the agent's run and cancels the task. The changes the run made so far stay in its workspace, and Muxxy does not push them. A pull request that is already open stays open. You can retry the task later."
      : "This cancels the task before it starts. Its issue stays open. You can retry the task later, or remove the issue from its goal.";

  // A goal's planning run, or its plan's review: both are tasks of type plan, told apart by their ref.
  const planner = task.task_type === "plan" ? ((task.external_ref ?? "").startsWith("plan-review") ? PLAN_REVIEW_TASK : PLANNER_TASK) : null;

  return (
    <>
      <PageHeader
        title={planner ? planner : taskName(task)}
        actions={
          <>
            {/* The task's Cancel (taskCommands.ts), with what stopping it does where it is now. */}
            {cancellable && (
              <ConfirmButton
                label={buttonLabel(TASK.cancel)}
                title="Cancel this task?"
                says={cancelSays}
                cancel="Keep the task"
                color="red"
                variant="light"
                leftSection={<IconX size={16} />}
                onConfirm={(run) => run(described(TASK.cancel, { task: task.id }))}
              />
            )}
            <TaskActions
              task={task}
              merged={events.some((e) => e.event_type === "pull_request_merged")}
            />
          </>
        }
      />
          <Stack gap={6}>
            {/* A goal's planning run is a task like any other: said plainly, so it is not taken for the goal's work. */}
            {planner && <Text size="sm" data-testid="planner-task-says">{planner === PLANNER_TASK ? "This task writes the plan for its goal. When it finishes, Muxxy adds its drafts to the goal's plan." : "This task reviews its goal's plan, with a second model, before anyone approves it."}</Text>}
            {(task.name || planner) && <Text size="sm">{task.title}</Text>}
            <Group gap={6}>
              <StatusBadge status={shown} />
              {/* A blocked task says why beside its badge: the issues it waits for. */}
              {shown === "blocked" && (
                <Group gap={4} data-testid="blocked-why">
                  <Text size="sm" c="dimmed">until</Text>
                  {(task.depends_on ?? []).length ? (
                    (task.depends_on ?? []).map((ref, n, all) => (
                      <Group key={ref} gap={4}>
                        {n > 0 && <Text size="sm" c="dimmed">{n === all.length - 1 ? "and" : ","}</Text>}
                        <IssueLink issueRef={ref} />
                      </Group>
                    ))
                  ) : (
                    <Text size="sm" c="dimmed">the issues it depends on</Text>
                  )}
                  <Text size="sm" c="dimmed">{(task.depends_on ?? []).length > 1 ? "are closed" : "is closed"}</Text>
                </Group>
              )}
              <CopyId id={task.id} />
              <Refreshing on={taskRead.refreshing} />
            </Group>
          </Stack>
      <ErrorAlert error={failed?.error ?? null} more={failed?.more} />
      <ReviewBanner task={{ ...task, status }} events={events} />
      <OperatorReview task={{ ...task, status }} rounds={rounds ?? []} />
      <BudgetHold task={{ ...task, status }} />
      <WorkflowApproval task={{ ...task, status }} />
      <WaitingToStart task={{ ...task, status }} />
      <TaskManagerPanel task={task} status={status}>
        {TITLES[status] && !system && !ownedByManager(task) && <TaskFailure task={task} status={status} events={events} />}
      </TaskManagerPanel>
      {/* The task's facts, folded away: the timeline below is what the page is for. The fold's own line keeps
          the way back to the goal. Whoever opens it finds it open on the next task too. */}
      <Paper withBorder p="sm" mb="md" data-testid="task-details">
        <Group justify="space-between" wrap="nowrap" gap="md">
          <Text size="sm" lineClamp={1} data-testid="task-details-summary">
            {task.goal_id ? (
              <>
                <Text span c="dimmed">Goal: </Text>
                <Anchor component={Link} to={`/goals/${task.goal_id}`} size="sm" ff={goalName ? undefined : "monospace"}>{goalName ?? task.goal_id}</Anchor>
              </>
            ) : (
              <Text span c="dimmed">This task has no goal</Text>
            )}
          </Text>
          <Button size="compact-sm" variant="subtle" onClick={toggleDetails} aria-expanded={detailsOpen} aria-controls="task-details-body">
            {detailsOpen ? "Hide details" : "Show details"}
          </Button>
        </Group>
        {detailsOpen && (
          <div id="task-details-body" style={{ marginTop: 12 }}>
        <Facts
          items={[
            ["Status", (
              <Text size="sm">
                {statusLabel(shown)}
                {task.cancel_requested && status === "running" && " (cancel requested)"}
              </Text>
            )],
            ...taskTimeFacts(task, events),
            ["Repo", <Code>{task.repo}</Code>],
            // A planner task works for its goal, not an issue: its ref is Muxxy's own, so it shows none.
            ...(planner ? [] : [["Issue", <IssueLink issueRef={task.external_ref} />] as [string, React.ReactNode]]),
            ...(task.goal_id ? [["Goal", <Anchor component={Link} to={`/goals/${task.goal_id}`} size="sm" ff={goalName ? undefined : "monospace"}>{goalName ?? task.goal_id}</Anchor>] as [string, React.ReactNode]] : []),
            ["Pull request", task.pr_url ? <Group gap="xs"><PrLink url={task.pr_url} /><OpeningSummaryBadge events={events} /></Group> : <Text size="sm" c="dimmed">None yet</Text>],
            ...provenanceFacts(events),
            ["Acceptance checks", <Stack gap={2}>{task.acceptance_checks.map((c) => <Code key={c}>{c}</Code>)}</Stack>],
            ["Runs", <RunProvenance events={events} />],
            ["Turns and spend", <Stack gap={4}><SpendLine spend={spendOf(events)} turn={facts.turn} total={spent} running={status === "running"} model={facts.model} /></Stack>],
          ]}
        />
          </div>
        )}
      </Paper>
      {status === "running" && !steerable(events) && newestStep && (
        <Paper withBorder p="sm" mb="md" data-testid="between-runs">
          <Text size="sm">The task is at this step: {newestStep.title}</Text>
        </Paper>
      )}
      {status === "running" && <SteerBox taskId={task.id} events={events} />}
      {/* Several attempts at once is a choice made before a task's first run, not one it can take with a pull request open. */}
      {["queued", "blocked"].includes(status) && !task.pr_url && (
        <RunAttempts taskId={task.id} attempts={task.attempts ?? 1} />
      )}
      <Plan events={events} running={status === "running"} />
      {/* What a goal's planning run drafts, sized and reworded by the planner once it ends. */}
      {planner === PLANNER_TASK && <PlanningBoard events={events} />}
      <div ref={tabsTop}>
      <SideScroll chosen={tab}>
      <SegmentedControl
        mb="md"
        value={tab}
        onChange={(v) => setTab(v as Tab)}
        data={[
          { value: "timeline", label: "Timeline" },
          { value: "terminal", label: "Terminal" },
          ...((task.attempts ?? 1) > 1 ? [{ value: "attempts", label: "Attempts" }] : []),
          ...(task.pr_url ? [{ value: "changes", label: "Changes" }, { value: "checks", label: checksLabel(checks, !!system) }, { value: "reviews", label: `Reviews${rounds ? ` (${rounds.length})` : ""}` }] : []),
          { value: "spend", label: "Spend" },
        ]}
      />
      </SideScroll>
      </div>
      {tab === "reviews" && task.pr_url ? (
        reviewsFailed && !rounds ? (
          <ReadFailed what="this task's reviews" error={reviewsFailed} more={reviews.more} />
        ) : rounds ? (
          <Reviews
            task={{ ...task, status }}
            rounds={rounds}
          />
        ) : <Center h={120}><Loader /></Center>
      ) : tab === "checks" && task.pr_url ? (
        <Checks {...checksRead} system={system} />
      ) : tab === "spend" ? (
        <SpendReport taskId={task.id} />
      ) : tab === "attempts" ? (
        <CompareAttempts taskId={task.id} />
      ) : tab === "changes" && task.pr_url ? (
        <>
          <PullSummaries events={events} />
          <Changes taskId={task.id} />
        </>
      ) : tab === "timeline" ? (
        <TaskPath
          waits={{ title: statusLabel(shown), detail: sayServed(task.held?.said ?? task.starts), parked: task.standing?.over ? "" : sayServed(task.standing?.said) }}
          standing={task.standing}
          ended={task.ended}
          events={events}
          checks={checks}
          usd={spent}
          pick={onlyRun}
          planner={task.task_type === "plan"}
          system={system}
          onOpenRun={(run) => setParams({ tab: "terminal", run })}
          onOpenReviews={(round) => setParams(round !== undefined ? { tab: "reviews", round: String(round) } : { tab: "reviews" })}
          onOpenTab={(tab) => setParams({ tab })}
          onPickRun={(run) => void fresh(api.runEvents(run)).then((found) => setEvents((current) => merge(current, found)), () => undefined)}
        />
      ) : (
      <>
      <SectionTitle
        right={running
          ? <Badge variant="dot" color={STREAM_COLORS[state] ?? "gray"} tt="none">{state}</Badge>
          : ended ? <Text size="xs" c="dimmed">This is the output of the task's past runs</Text> : undefined}
      >Run</SectionTitle>
      {onlyRun && (
        <Group gap="xs" mb="xs">
          <Text size="sm">Showing run <Code>{onlyRun}</Code></Text>
          <Button size="compact-xs" variant="subtle" onClick={() => setParams({ tab })}>Show every run</Button>
        </Group>
      )}
      {!onlyRun && (system ? <WaitsOnOutside system={system} /> : <NowLine events={events} checks={checks} />)}
      <Paper p={0} style={{ overflow: "hidden" }}>
        <Terminal lines={onlyRun ? lines.filter((l) => l.run === onlyRun) : lines} className="tall" onScrollTop={loadOlder} />
      </Paper>
      </>
      )}
    </>
  );
}
