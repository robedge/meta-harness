import { useState } from "react";
import { Button, Group, Modal, Stack, Text } from "@mantine/core";
import { IconArrowBackUp } from "@tabler/icons-react";
import { refLabel, type IssueProgress } from "../../api";
import { buttonLabel, described } from "../../commands";
import { ISSUE } from "./issueCommands";
import { Failed } from "../../components/Failed";
import { IssueLink } from "../../components/ui";
import { useAction } from "../../action";

// Undo split on an open split issue's row, or below the Board and the Graph: the issue takes back its parts that are not done and
// runs as one task (planner/undo_split.py). Whether it is offered, and the confirm's sentence or why it waits, is
// the planner's to say (splits.undo_offer); this draws it.
export function UndoSplit({ goalId, issue, onChanged }: { goalId: string; issue: IssueProgress; onChanged: () => void }) {
  const [asking, setAsking] = useState(false);
  // A failed undo is said above the dialog's buttons, with what to do next (action.ts).
  const { busy, failed, act, clear } = useAction();
  // What the tracker would not close, once the undo itself is done.
  const [left, setLeft] = useState<string[]>([]);
  const offer = issue.undo_split;
  if (!offer) return null;
  const name = refLabel(issue.ref);
  function dismiss() {
    setAsking(false);
    clear();
    if (left.length) {
      setLeft([]);
      onChanged();
    }
  }
  const undo = () =>
    act(async (run) => {
      const answer = await run(described(ISSUE.undo_split, { goal: goalId, issue: issue.ref }));
      if (answer.errors.length) setLeft(answer.errors);
      else {
        setAsking(false);
        onChanged();
      }
    });
  // The card around it opens the issue, which a press here must not.
  return (
    <span role="presentation" onClick={(e) => e.stopPropagation()} onKeyDown={(e) => e.stopPropagation()} data-testid="undo-split">
      {offer.offered ? (
        <Button size="compact-xs" variant="default" leftSection={<IconArrowBackUp size={12} />} onClick={() => setAsking(true)} aria-label={`Undo the split of ${name}`}>
          {buttonLabel(ISSUE.undo_split)}
        </Button>
      ) : (
        <Text size="xs" c="dimmed">{offer.says}</Text>
      )}
      <Modal opened={asking} onClose={dismiss} title={`Undo the split of ${name}`}>
        <Stack gap="md" data-testid="undo-split-confirm">
          {left.length ? (
            <>
              <Text size="sm">The split is undone. The tracker left these open:</Text>
              <Stack gap={4}>{left.map((line) => <Text key={line} size="sm">{line}</Text>)}</Stack>
              <Group justify="flex-end"><Button variant="default" onClick={dismiss}>Close</Button></Group>
            </>
          ) : (
            <>
              <Text size="sm">{offer.says}</Text>
              <Text size="sm">
                The parts not done yet close in the tracker and leave the goal. Parts already done stay done, and <IssueLink issueRef={issue.ref} /> runs as one task that leaves their work as it is.
              </Text>
              {failed && <Failed failure={failed} />}
              <Group justify="flex-end">
                <Button variant="default" onClick={dismiss}>Not now</Button>
                <Button loading={busy} onClick={() => void undo()}>{ISSUE.undo_split.asks.confirm}</Button>
              </Group>
            </>
          )}
        </Stack>
      </Modal>
    </span>
  );
}

// Below the Board, which draws no card for a split issue, and the Graph, which draws no buttons in its boxes: each split issue that offers Undo split, or says why it waits.
export function UndoSplits({ goalId, issues, onChanged }: { goalId: string; issues: IssueProgress[]; onChanged: () => void }) {
  const offered = issues.filter((i) => i.undo_split);
  if (!offered.length) return null;
  return (
    <Stack gap="xs" mb="lg" data-testid="graph-undo-splits">
      {offered.map((i) => (
        <Group key={i.ref} gap="sm" wrap="nowrap">
          <Text size="sm" style={{ flex: 1 }}>{i.title || <IssueLink issueRef={i.ref} />}</Text>
          <UndoSplit goalId={goalId} issue={i} onChanged={onChanged} />
        </Group>
      ))}
    </Stack>
  );
}
