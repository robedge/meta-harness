import { useEffect, useRef, useState } from "react";
import { Anchor, Badge, Group, Stack, Table, Text } from "@mantine/core";
import { api, type PullCheck, type PullChecks } from "../../api";
import { ReadFailed, retriesOf } from "../../components/ReadFailed";
import { readNow, useData } from "../../data";
import { useNow } from "../../clock";
import { DataTable, Empty } from "../../components/ui";
import { span, withBaseFailures } from "./path";
import { WaitsOnOutside } from "../../components/Outside";

// How often the checks are read again while any is still going, and once they have all ended.

const ended = (check: PullCheck) => check.status === "completed";
// How a check that completed ended, as the server says it. One with an ending the server did not name did not
// finish, as the server reads it (failures.of_check).
const endedAs = (check: PullCheck): "passed" | "failed" | "stopped" => (check.ended === "passed" || check.ended === "failed" ? check.ended : "stopped");

// How long a check has run, or ran: counted in the browser while it is going.
export function ran(check: PullCheck, now: number): number | null {
  if (check.seconds !== null) return check.seconds * 1000;
  return check.started_at && !ended(check) ? Math.max(0, now - Date.parse(check.started_at)) : null;
}

// The checks in a line, for a step or a card: "4 of 6 passed, sandbox running 2m 10s, usually about 4m". The
// checks that stopped before they finished are named apart from those that failed, and those that fail on the
// default branch too after it all.
export function checksLine(checks: PullChecks | null, now: number): string {
  if (!checks) return "";
  return withBaseFailures(counted(checks, now), checks.inherited);
}

// The Checks tab's name, with how the checks stand once they are known: how many passed while they run, then
// "failed" or "stopped" when one did. held: an outside system holds the task, so its checks wait with it, however
// they last ended.
export function checksLabel(checks: PullChecks | null, held = false): string {
  if (!checks || !checks.total) return "Checks";
  if (checks.waiting_to_start || held) return "Checks (waiting)";
  if (checks.state === "pending") return `Checks (${checks.passed}/${checks.total})`;
  return checks.state === "failed" || checks.state === "stopped" ? `Checks (${checks.state})` : "Checks";
}

function counted(checks: PullChecks, now: number): string {
  if (!checks.total) return "Waiting for GitHub to start the checks";
  // Every check listed has ended, and GitHub has more to start: a count here would look complete.
  if (checks.waiting_to_start) return `Waiting for GitHub to start the checks. ${checks.passed} passed so far`;
  const parts = [`${checks.passed} of ${checks.total} passed`];
  if (checks.failed.length) parts.push(`failed: ${checks.failed.join(", ")}`);
  if (checks.stopped?.length) parts.push(`stopped: ${checks.stopped.join(", ")}`);
  const going = checks.checks.filter((c) => !ended(c));
  // The one that will finish last: the longest usual time, else the first.
  const slowest = [...going].sort((a, b) => (b.usual_seconds ?? 0) - (a.usual_seconds ?? 0))[0];
  if (slowest) {
    const took = ran(slowest, now);
    parts.push(`${slowest.name} ${took === null ? "waiting to start" : `running ${span(took)}`}${going.length > 1 ? ` and ${going.length - 1} more` : ""}`);
  }
  // How long this commit's own checks usually take: the slowest of them. Not every check of the default
  // branch runs on a pull request (a deploy does not), so only the ones here count.
  const usual = Math.max(0, ...checks.checks.map((c) => c.usual_seconds ?? 0));
  if (going.length && usual) parts.push(`usually about ${span(usual * 1000)} in all`);
  return parts.join(", ");
}

// The checks as useChecks reads them: what was last read, why the last read failed with what its error said of
// itself (more), and when the page reads them again after a failure, from the read's own pace (retries).
export interface ChecksRead {
  checks: PullChecks | null;
  error: string | null;
  more?: string;
  retries: string;
}

// The checks on the commit a task waits on, read again every few seconds while any is going. active false:
// nothing is read (the task has no pull request, or nobody is looking). again: read once more when it changes,
// such as when the task records a step.
export function useChecks(taskId: string, active: boolean, again?: unknown): ChecksRead {
  // Read often while a check runs, and seldom once all have ended: the read's description holds both paces.
  const [going, setGoing] = useState(true);
  const described = api.pullChecks(taskId, going);
  const { data: checks, error, more } = useData(active ? described : null);
  const runs = !checks || checks.state === "pending" || checks.state === "none";
  useEffect(() => setGoing(runs), [runs]);
  // Read again when `again` changes. The first read is the store's own, when the part shows.
  const was = useRef(again);
  useEffect(() => {
    if (was.current === again) return;
    was.current = again;
    if (active) void readNow(api.pullChecks(taskId));
  }, [active, taskId, again]);
  return { checks, error, more, retries: retriesOf(described) };
}

// A check's state, from how it ended. held: an outside system holds the task. A check that did not pass then is
// shown plainly, with no alarm: it runs again once the system is back. onBase: the check fails on the default
// branch too, so it is not the change's to fix, and is shown with no alarm either. A check that stopped before it
// finished is no failure of the change, so it raises no alarm: why it stopped is under its name.
function StateBadge({ check, held, onBase }: { check: PullCheck; held: boolean; onBase: boolean }) {
  if (!ended(check)) return <Badge variant="light" color={check.status === "queued" ? "gray" : "blue"} tt="none">{check.status === "queued" ? "Waiting to start" : "Running"}</Badge>;
  const how = endedAs(check);
  if (how === "passed") return <Badge variant="light" color="teal" tt="none">{check.skipped ? "Skipped" : "Passed"}</Badge>;
  if (onBase) return <Badge variant="light" color="gray" tt="none">Fails on the default branch too</Badge>;
  if (held) return <Badge variant="light" color="gray" tt="none">Did not pass</Badge>;
  return how === "failed" ? <Badge variant="light" color="red" tt="none">Failed</Badge> : <Badge variant="light" color="gray" tt="none">Stopped</Badge>;
}

// A task's Checks tab: each of the code host's checks on the commit the task waits on, as it runs, from what
// useChecks read. system: the outside system that holds the task, when one does.
export function Checks({ checks, error, more, retries, system = null }: ChecksRead & { system?: string | null }) {
  const going = !!checks && checks.checks.some((c) => !ended(c));
  const now = useNow(going);
  if (!checks) return error ? <ReadFailed what="this task's checks" error={error} more={more} retries={retries} /> : <Empty>Reading the checks…</Empty>;
  const where = checks.of === "merge" ? "the merge commit" : `pull request #${checks.number}'s newest commit`;
  const onBase = new Set(checks.inherited ?? []);
  return (
    <Stack gap="sm">
      {system && <WaitsOnOutside system={system} />}
      <Text size="sm" data-testid="checks-summary">
        {!system && <Text span fw={600}>{checksLine(checks, now)}</Text>}
        <Text span c="dimmed">{system ? "On" : " · on"} {where}, <Text span ff="monospace">{checks.sha.slice(0, 7)}</Text></Text>
      </Text>
      <Text size="xs" c="dimmed">
        {checks.of === "merge"
          ? "The task closes when all of these checks pass. If a newer merge replaced one of these runs, the newer run's result counts."
          : "The review starts when all of these checks pass. If one fails, the task goes to a fix run. If one stops before it finishes, Muxxy starts it again."}
        {onBase.size > 0 && " A check that fails on the default branch too doesn't hold up the review. Fixing it is separate work."}
      </Text>
      {error && <Text size="xs" c="orange">The last read failed, so this may be out of date: {error}</Text>}
      {checks.total > 0 && (
        <DataTable head={["Check", "State", "Time", "Usual time", ""]} minWidth={560}>
          {checks.checks.map((check) => {
            const took = ran(check, now);
            return (
              <Table.Tr key={check.name} data-testid={`check-${check.name}`}>
                <Table.Td>
                  <Text size="sm">{check.name}</Text>
                  {/* How it stopped, in the server's words. */}
                  {ended(check) && endedAs(check) === "stopped" && check.said && (
                    <Text size="sm" c="dimmed" data-testid="check-stopped">{check.said}</Text>
                  )}
                  {check.replaced && (
                    <Text size="sm" c="dimmed" data-testid="check-replaced">
                      {check.replaced.ended === "failed" ? "Failed here." : check.replaced.said || "Stopped here."} The newer commit's run counts instead.
                    </Text>
                  )}
                </Table.Td>
                <Table.Td><StateBadge check={check} held={!!system} onBase={onBase.has(check.name)} /></Table.Td>
                <Table.Td><Text size="sm" ff="monospace">{took === null ? "" : `${span(took)}${ended(check) ? "" : " so far"}`}</Text></Table.Td>
                <Table.Td><Text size="sm" c="dimmed" ff="monospace">{check.usual_seconds === null ? "" : span(check.usual_seconds * 1000)}</Text></Table.Td>
                <Table.Td>{check.url && <Group justify="flex-end"><Anchor href={check.url} target="_blank" size="sm">Log</Anchor></Group>}</Table.Td>
              </Table.Tr>
            );
          })}
        </DataTable>
      )}
    </Stack>
  );
}
