// Created by the meta-harness in run t-bec293ff84ae:run-1 on harness:pi-lean/claude:claude-sonnet-5-5.

import { Button, Group, SimpleGrid, Stack, Text } from "@mantine/core";
import { IconArrowRight } from "@tabler/icons-react";
import type { Tracker } from "../../../api";
import type { Failure } from "../../../action";
import { Failed } from "../../../components/Failed";
import { FIND_REPO, GoalTrackerFields } from "../../trackers/GoalTrackerFields";
import { FailingBases } from "../../repos/RepoMarker";
import { RepoPick } from "../RepoPick";
import { StepPanel } from "./StepPanel";
import { LockedValue } from "./locked";
import type { GoalForm } from "./useGoalForm";

// Step 2, "Which repositories and issue tracker?": the repo pick (or Muxxy's pick), the tracker and its settings.
// Its fields are "repos" and "tracker" (the tracker with its settings). A locked field shows its saved value, and
// the step folds to a locked panel when both are locked.
export function WhereStep(props: {
  form: GoalForm;
  locked: ReadonlySet<string>;
  open: boolean;
  done: boolean;
  onEdit: () => void;
  onContinue: () => void;
  // Whether the step's values differ from the goal's: the step says so beside its question.
  changed?: boolean;
  ready: boolean;
  // The registered repo names, or null until they are read.
  offered: string[] | null;
  // Whether Muxxy may pick the repos when the goal is saved.
  picksRepos: boolean;
  trackers: Tracker[];
  onTracker: (next: string) => void;
  onSettings: (next: Record<string, string>) => void;
  // Change goal only: the saved repos now unticked, the ticked ones the goal lacks, Muxxy's reason for each repo,
  // and "Let Muxxy pick again". none: the sentence to show when Muxxy found no repo.
  marks?: { removed: string[]; added: string[] };
  reasons?: Record<string, string>;
  pickAgain?: { onPick: () => void; busy: boolean; failed: Failure | null; none: string | null };
}) {
  const { form } = props;
  const { source, chosen, tracker, trackerSettings, untracked, trackerTitle, watching } = form;
  const reposLocked = props.locked.has("repos");
  const trackerLocked = props.locked.has("tracker");
  const settings = Object.entries(trackerSettings).filter(([, v]) => v).map(([k, v]) => `${k}: ${v}`).join(", ");
  return (
    <StepPanel n={2} question="Which repositories and issue tracker?" answer={form.whereAnswer} open={props.open && !(reposLocked && trackerLocked)} done={props.done} locked={reposLocked && trackerLocked} changed={props.changed} onEdit={props.onEdit}>
      <SimpleGrid cols={{ base: 1, md: 2 }} spacing="xl">
        {reposLocked ? (
          <LockedValue lead="Repositories.">{chosen.length ? chosen.join(", ") : "Picked by Muxxy"}</LockedValue>
        ) : (
          <Stack gap="xs">
          <RepoPick removed={props.marks?.removed} added={props.marks?.added} reasons={props.reasons} offered={props.offered} value={chosen} onChange={form.setChosen} label="Repositories" required={!props.picksRepos && !watching} description={props.picksRepos && !chosen.length ? "Muxxy picks the repos when you save the goal." : watching ? "Optional. Pick repos to limit the goal." : undefined} placeholder={watching ? "Every repo you can push to" : undefined} />
          {props.pickAgain && (
            <Stack gap={4} align="flex-start" data-testid="pick-again">
              <Button size="compact-sm" variant="light" loading={props.pickAgain.busy} onClick={props.pickAgain.onPick}>Let Muxxy pick again</Button>
              <Text size="xs" c="dimmed">Muxxy reads the goal and picks its repos, with a reason for each.</Text>
              {props.pickAgain.none && <Text size="sm" c="orange" data-testid="pick-none">{props.pickAgain.none}</Text>}
              {props.pickAgain.failed && <Failed failure={props.pickAgain.failed} />}
            </Stack>
          )}
          </Stack>
        )}
        {!reposLocked && <FailingBases repos={chosen} />}
        {trackerLocked ? (
          <LockedValue lead="Issue tracker.">{[trackerTitle, settings].filter(Boolean).join(", ")}</LockedValue>
        ) : (
          <Stack gap="xs">
            <GoalTrackerFields
              trackers={props.trackers}
              tracker={tracker}
              onTracker={props.onTracker}
              settings={trackerSettings}
              onSettings={props.onSettings}
              repos={chosen}
              // Beside the repos too: the switch that has Muxxy find the repo of an issue that names none.
              shows={(s) => s.required || s.name === FIND_REPO}
            />
            <Text size="sm" c="dimmed">
              {source === "issues" || watching
                ? "The goal takes its issues from this tracker."
                : untracked
                  ? "With no tracker, the planned tasks exist only in Muxxy. Outside Muxxy, the pull requests are the only record."
                  : `Muxxy creates the planned tasks as issues in ${trackerTitle}.`}
            </Text>
            {(source === "issues" || watching) && untracked && <Text size="sm" c="orange">Choose the tracker the issues are in.</Text>}
          </Stack>
        )}
      </SimpleGrid>
      <Group justify="flex-end">
        <Button rightSection={<IconArrowRight size={16} />} disabled={!props.ready} onClick={props.onContinue}>Continue</Button>
      </Group>
    </StepPanel>
  );
}
