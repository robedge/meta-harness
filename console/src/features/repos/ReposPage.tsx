import { useAdmin } from "../../components/Role";
import { SideScroll } from "../../components/SideScroll";
import { Anchor, Button, Center, Group, Loader, Paper, SimpleGrid, Stack, Table, Tabs, Text } from "@mantine/core";
import { IconPlus } from "@tabler/icons-react";
import { Link, useNavigate } from "react-router-dom";
import { api, type RepoHealth } from "../../api";
import { ErrorAlert, PageHeader, StatusBadge, when, usePageTitle } from "../../components/ui";
import { KindPanel } from "../config/ConfigPage";
import { span } from "../tasks/path";
import { Activity } from "./Activity";
import { BaseBadge } from "./RepoMarker";
import { useReposHealth } from "./health";
import { useRepoTabs } from "./tabs";
import { heldBy, WaitsOnOutside } from "../../components/Outside";
import { READS_AGAIN, useData } from "../../data";

// Everything about the repos Muxxy works in, in one place: how each one's own checks and deploy stand (Health),
// the pull requests Muxxy opened in each (Activity), and the settings Muxxy keeps for it (Settings). Goals stay
// the unit of work, and this page starts none. The code host shows the code, and every repo's name links there.

const Label = ({ children }: { children: string }) => (
  <Text size="xs" fw={600} c="dimmed" tt="uppercase">{children}</Text>
);

// What a repo with no result says. A result is kept for the base branch's newest commit, so a repo has none
// each time its base moves, until a task starts there. Nothing is asked of the user, except to name the
// checks of a repo that names none.
const SAYS_HEALTH = "This shows whether the checks pass on each repo's default branch, and the open goals in each repo.";
const unchecked = (repo: RepoHealth): string =>
  repo.default_checks.length === 0
    ? "This repo has no checks set. Add them with the link at the top of this box."
    : "The checks have not run on the newest commit yet. Muxxy runs them when the next task starts in this repo.";

const settingsOf = (repo: string) => `/repos?tab=settings&repo=${encodeURIComponent(repo)}`;

function FixAction({ repo }: { repo: RepoHealth }) {
  const fix = repo.fix;
  if (!fix || !fix.open || heldBy(repo)) return null;
  if (fix.task_id) return <Button component={Link} to={`/tasks/${fix.task_id}`} size="xs" color="teal">Open the fix task</Button>;
  // Asked of the goal's operator, or started and not yet a task: the goal's page has the button and the issue.
  return <Button component={Link} to={`/goals/${fix.goal_id}`} size="xs" color="teal">{fix.asked ? "Fix it on the goal's page" : "Open the goal"}</Button>;
}

// What the default branch's last deploy says, by how it stands. Only a failed one is red.
const DEPLOY_WORDS: Record<string, string> = { passed: "Deployed", failed: "The deploy failed", stopped: "The deploy stopped before it finished", running: "Deploying now" };

// The checks that stopped before they finished, apart from any that failed. A stop is no failure of the code, so it
// raises no alarm: each is plain gray, with how it stopped in the server's words under its name.
function StoppedChecks({ base }: { base: NonNullable<RepoHealth["base"]> }) {
  const stopped = base.stopped ?? [];
  if (!stopped.length) return null;
  return (
    <Stack gap={2} mt={base.state === "failing" ? 4 : 0} data-testid="base-stopped">
      <Text size="sm" c="dimmed">{base.state === "failing" ? "These checks stopped before they finished:" : "These checks stopped on the default branch before they finished:"}</Text>
      {stopped.map((check) => (
        <div key={check.command}>
          <Text size="xs" ff="monospace" c="dimmed">{check.command}</Text>
          <Text size="xs" c="dimmed">{check.said}</Text>
        </div>
      ))}
    </Stack>
  );
}

function Base({ repo }: { repo: RepoHealth }) {
  const base = repo.base;
  const system = heldBy(repo);
  if (system) return <WaitsOnOutside system={system} />;
  if (!base) return <Text size="sm" c="dimmed" data-testid={`repo-unchecked-${repo.repo}`}>{unchecked(repo)}</Text>;
  const onHost = base.checks.length > 0 && base.checks.every((c) => c.on === "code_host");
  return (
    <>
      {base.state === "failing" ? (
        <>
          <Text size="sm" c="orange">These checks fail on the default branch:</Text>
          {base.failing.map((command) => <Text key={command} size="xs" ff="monospace">{command}</Text>)}
        </>
      ) : base.state === "passing" ? (
        <Text size="sm">{onHost ? "The checks passed on GitHub" : "The checks passed when Muxxy ran them"}</Text>
      ) : null}
      <StoppedChecks base={base} />
      <Text size="xs" c="dimmed">
        on commit {base.commit.slice(0, 7)}{base.state !== "passing" && base.found_by ? `, found while working on "${base.found_by}"` : ""}
      </Text>
    </>
  );
}

function RepoBox({ repo }: { repo: RepoHealth }) {
  const admin = useAdmin();
  // The outside system that held its base, when one did: the box then raises no alarm and offers no fix.
  const held = !!heldBy(repo);
  const failing = !held && repo.base?.state === "failing";
  const idle = repo.goals.length === 0;
  const count = (n: number, one: string, many: string) => `${n} ${n === 1 ? one : many}`;
  return (
    <Paper withBorder p="md" radius="md" data-testid={`repo-health-${repo.repo}`} style={failing ? { borderColor: "var(--mantine-color-orange-8)" } : undefined}>
      <Stack gap="sm">
        <Group justify="space-between" wrap="wrap" gap="xs">
          <Group gap="xs" wrap="wrap">
            <Anchor href={`https://github.com/${repo.repo}`} target="_blank" rel="noreferrer" ff="monospace" fw={500}>{repo.repo}</Anchor>
            {repo.base && <BaseBadge repo={repo} link={false} />}
          </Group>
          <Group gap="md">
            <Anchor component={Link} to={admin ? settingsOf(repo.repo) : "/settings"} size="sm">{!admin ? "Set your own checks" : repo.registered ? "Edit settings" : "Add its settings"}</Anchor>
            <FixAction repo={repo} />
          </Group>
        </Group>
        <SimpleGrid cols={{ base: 1, sm: 3 }} spacing="md">
          <Stack gap={2}>
            <Label>Checks on the default branch</Label>
            <Base repo={repo} />
          </Stack>
          <Stack gap={2}>
            <Label>How long the checks take</Label>
            <Text size="sm">{repo.usual_seconds ? `Usually ${span(repo.usual_seconds * 1000)}` : "Not known yet"}</Text>
            {!held && repo.reruns.map((r) => <Text key={r.check} size="xs" c="dimmed">{r.check} was run again {count(r.times, "time", "times")} this week</Text>)}
          </Stack>
          <Stack gap={2}>
            <Label>Last deploy</Label>
            {repo.deployed ? (
              // The newest commit on the default branch and how its deploy job ended, whoever merged it.
              <>
                <Text size="sm" lineClamp={2}>{repo.deployed.title || repo.deployed.sha.slice(0, 7)}</Text>
                <Text size="xs" c={repo.deployed.state === "failed" && !held ? "red" : "dimmed"}>
                  {DEPLOY_WORDS[repo.deployed.state] ?? "Deploying now"}
                  {repo.deployed.at ? `, ${when(repo.deployed.at)}` : ""}
                  {repo.deployed.url && <> · <Anchor href={repo.deployed.url} target="_blank" rel="noreferrer" size="xs">Deploy log</Anchor></>}
                </Text>
              </>
            ) : repo.live ? (
              <>
                <Anchor component={Link} to={`/tasks/${repo.live.task_id}`} size="sm" lineClamp={2}>{repo.live.title || repo.live.task_id}</Anchor>
                {repo.live.at && <Text size="xs" c="dimmed">{when(repo.live.at)}</Text>}
              </>
            ) : repo.deploy_check ? (
              <Text size="sm" c="dimmed">The deploy job has not run on the newest commit yet.</Text>
            ) : (
              // Muxxy looks for a GitHub job whose name says it deploys. Without one it cannot tell when a merged
              // change is live, and the person who knows the repo names it.
              <>
                <Text size="sm" c="dimmed">No GitHub job in this repo has a name that says it deploys, so Muxxy cannot tell when a change goes live.</Text>
                <div><Button component={Link} to={admin ? settingsOf(repo.repo) : "/settings"} size="compact-xs" variant="light">Name the deploy job</Button></div>
              </>
            )}
          </Stack>
        </SimpleGrid>
        {/* The open goals in the repo, as a list of goals: each with its status, and a whole row to press. A
            clamp of links under "Work here" said neither what they were nor how each stood. */}
        {!idle && (
        <Stack gap={4} data-testid={`repo-goals-${repo.repo}`}>
          <Group justify="space-between" gap="xs">
            <Label>Open goals in this repo</Label>
            <Text size="xs" c="dimmed">{count(repo.tasks, "task", "tasks")} running, {count(repo.pulls, "open pull request", "open pull requests")}</Text>
          </Group>
            <Table withTableBorder={false} verticalSpacing={6} highlightOnHover>
              <Table.Tbody>
                {repo.goals.map((g) => (
                  <Table.Tr key={g.id}>
                    <Table.Td><Anchor component={Link} to={`/goals/${g.id}`} size="sm">{g.title || g.id}</Anchor></Table.Td>
                    <Table.Td w={140} ta="right">{g.status && <StatusBadge status={g.status} />}</Table.Td>
                  </Table.Tr>
                ))}
              </Table.Tbody>
            </Table>
        </Stack>
        )}
        {repo.registered && (
          <Group gap="lg" wrap="wrap" pt="xs" style={{ borderTop: "1px solid var(--mantine-color-default-border)" }}>
            <Text size="xs" c="dimmed">Checks Muxxy runs: <Text span ff="monospace" inherit>{repo.default_checks.join(", ") || "none"}</Text></Text>
            <Text size="xs" c="dimmed">Deploy job: {repo.deploy_check || "none"}{repo.deploy_check_found ? ", found by its name" : ""}</Text>
            {!!repo.alerts && (
              <Anchor href={`https://github.com/${repo.repo}/security`} target="_blank" rel="noreferrer" size="xs">
                {count(repo.alerts, "security alert", "security alerts")} filed as issues
              </Anchor>
            )}
          </Group>
        )}
      </Stack>
    </Paper>
  );
}

function Health() {
  const { health, error } = useReposHealth();
  if (!health) return error ? <ErrorAlert error={error} next={READS_AGAIN} /> : <Center h={200}><Loader /></Center>;
  if (health.repos.length === 0) {
    return (
      <Paper withBorder p="lg" radius="md" data-testid="no-repo-health">
        <Text fw={600}>No repository yet</Text>
        <Text size="sm" c="dimmed">A repository shows here once a goal works in it, or once it has settings.</Text>
      </Paper>
    );
  }
  return <Stack gap="md">{health.repos.map((repo) => <RepoBox key={repo.repo} repo={repo} />)}</Stack>;
}

// The repositories' settings: the Configuration kind, with its review, its save as a version and its history.
function Settings() {
  const { data, error } = useData(api.configKinds());
  const summary = data?.kinds.find((k) => k.kind === "repos") ?? null;
  if (error && !data) return <ErrorAlert error={error} next={READS_AGAIN} />;
  if (!summary) return <Center h={200}><Loader /></Center>;
  return <KindPanel summary={summary} maxSandboxes={null} />;
}

export function ReposPage() {
  usePageTitle("Repos");
  const navigate = useNavigate();
  const admin = useAdmin();
  const { tabs, tab: { value: tab } } = useRepoTabs();
  return (
    <>
      <PageHeader
        title="Repos"
        // The Settings tab has its own Add repository, beside the list it adds to: one button, not two.
        actions={admin && tab === "health" ? <Button component={Link} to="/repos?tab=settings&add=1" variant="default" leftSection={<IconPlus size={16} />}>Add repository</Button> : undefined}
      />
      <Tabs value={tab} onChange={(value) => navigate(tabs.find((t) => t.value === value)?.to ?? "/repos")} keepMounted={false}>
        <SideScroll chosen={tab}>
          <Tabs.List mb="lg">
            {tabs.map((t) => <Tabs.Tab key={t.value} value={t.value}>{t.label}</Tabs.Tab>)}
          </Tabs.List>
        </SideScroll>
        <Tabs.Panel value="health">
          <Text size="sm" c="dimmed" mb="sm">{SAYS_HEALTH}</Text>
          <Health />
        </Tabs.Panel>
        <Tabs.Panel value="activity"><Activity /></Tabs.Panel>
        {admin && <Tabs.Panel value="settings"><Settings /></Tabs.Panel>}
      </Tabs>
    </>
  );
}
