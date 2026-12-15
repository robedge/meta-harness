import { Alert, Anchor, List, Stack, Text } from "@mantine/core";
import { IconAlertTriangle } from "@tabler/icons-react";
import { Link } from "react-router-dom";
import type { MhEvent, Task } from "../../api";
import { useAdmin } from "../../components/Role";

export const TITLES: Record<string, string> = {
  failed: "This task failed",
  review_unresolved: "The review loop stopped before the pull request merged",
};

// A run that ended without finishing, from its attempt_finished event.
function unfinished(events: MhEvent[]): MhEvent[] {
  return events.filter((e) => e.event_type === "attempt_finished" && e.payload.status !== "FINISHED");
}

// A failed or unresolved task says so at the top of its page: why it ended, each run that did not finish, and
// where its log lines are. Nothing for a task in any other status.
export function TaskFailure({ task, status, events }: { task: Task; status: string; events: MhEvent[]; onChanged?: () => void }) {
  const admin = useAdmin();
  const title = TITLES[status];
  if (!title) return null;
  const runs = unfinished(events);
  // The reason is the Task Manager panel's, drawn once through Said, and the ways out are its moves. This box
  // names only the runs and the log. A stopped review loop is headed by its card's summary, which the server words
  // from its cause (supervisor/explain.py): a stopped check, a review that passed, findings left open. The page
  // works none of it out, and only a task with no served diagnosis gets the plain heading.
  const diagnosis = task.standing?.diagnosis ?? null;
  const heading = status === "review_unresolved" && diagnosis?.summary ? diagnosis.summary : title;
  return (
    <Alert color={status === "failed" ? "red" : "orange"} title={heading} icon={<IconAlertTriangle size={18} />} role="alert">
      <Stack gap="xs">
        {runs.length > 0 && (
          <List size="sm" spacing={2}>
            {runs.map((e) => (
              <List.Item key={e.position}>
                <Anchor component={Link} to={`/tasks/${task.id}?run=${encodeURIComponent(e.run_id ?? "")}`} size="sm">
                  Run {e.payload.attempt}
                </Anchor>{" "}
                ({e.payload.tier})
              </List.Item>
            ))}
          </List>
        )}
        {admin ? (
          <Anchor component={Link} to={`/sysadmin/logs?q=${encodeURIComponent(task.id)}&minutes=1440`} size="sm">
            Warnings and errors logged for this task
          </Anchor>
        ) : (
          <Text size="sm" c="dimmed">An admin can read the warnings and errors logged for this task, on the Logs page.</Text>
        )}
      </Stack>
    </Alert>
  );
}
