// Created by the meta-harness in run t-4c0cc5dcd7dd:run-1 on harness:pi-lean/claude:claude-sonnet-5-5.

import { Button, Checkbox, Group, Stack, Text, Textarea } from "@mantine/core";
import { IconArrowRight, IconListCheck } from "@tabler/icons-react";
import type { ReactNode } from "react";
import type { IssueSource, Tracker } from "../../../api";
import { FIND_REPO, GoalTrackerFields } from "../../trackers/GoalTrackerFields";
import { speaking } from "../../speech/SpeakButton";
import { LabelField } from "../LabelField";
import { SpecField } from "../SpecField";
import { specName } from "../SpecDraft";
import { LabelIssues } from "./LabelIssues";
import { StepPanel } from "./StepPanel";
import { LockedValue } from "./locked";
import { offers } from "./sources";
import type { GoalForm } from "./useGoalForm";

// The most a described change may hold, as the planner takes it (planner/goal_changes.py MAX_TEXT).
const MAX_TEXT = 4000;

// The fields step 3 shows for a start: the ones a person can lock. The fields it shows depend on the source.
export function madeOfFields(form: GoalForm, asksEpic: boolean): string[] {
  const { source, watching } = form;
  const own = watching ? ["label"] : source === "issues" ? ["label", "issues"] : source === "spec" ? ["spec"] : ["description"];
  return [...own, ...(asksEpic ? ["createEpic"] : []), ...(offers(source, "plan_only") ? ["planOnly"] : [])];
}

// Step 3, "Which label?", "Which issues?", "Which spec?" or "What should it do?": what the goal is made of. Its
// fields are "label", "issues", "title", "description", "spec", "createEpic" and "planOnly". A locked field shows
// its saved value, and the step folds to a locked panel when every field it shows is locked.
export function MadeOfStep(props: {
  form: GoalForm;
  locked: ReadonlySet<string>;
  open: boolean;
  done: boolean;
  onEdit: () => void;
  onContinue: () => void;
  // Whether the step's values differ from the goal's: the step says so beside its question.
  changed?: boolean;
  ready: boolean;
  // Whether the tracker can be read, and the source to read issues from.
  readable: boolean;
  issueSource: IssueSource | undefined;
  onPickIssues: () => void;
  trackers: Tracker[];
  onTracker: (next: string) => void;
  onSettings: (next: Record<string, string>) => void;
  // The tracker's "parent" setting, and whether the goal may create an epic.
  parentAsked: boolean;
  parent: string;
  asksEpic: boolean;
  specStarts: "issue" | "repo";
  // The description with what belongs to it, drawn by the page.
  describing: ReactNode;
  // Whether the step asks "What should change": the Change goal page, for every source but a label watch.
  asksChange?: boolean;
}) {
  const { form, locked } = props;
  const { source, watching, label, refs, spec, statement, title, chosen, tracker, trackerSettings, asked, untracked, labeled, createEpic, planOnly } = form;
  const asksChange = Boolean(props.asksChange) && !watching;
  const all = !asksChange && madeOfFields(form, props.asksEpic).every((f) => locked.has(f));
  // The tracker's switches, which a locked tracker shows as they were saved.
  const switches = asked.filter((s) => !s.required && s.name !== "parent");
  const question = watching ? "Which label?" : source === "issues" ? "Which issues?" : source === "spec" ? "Which spec?" : "What should it do?";
  return (
    <StepPanel n={3} question={question} answer={form.madeAnswer} open={props.open && !all} done={props.done} locked={all} changed={props.changed} hint={asksChange ? "Open it to add issues or describe a change." : undefined} onEdit={props.onEdit}>
      {locked.has("title") && <LockedValue lead="Title.">{title}</LockedValue>}
      {watching && (
        <Stack gap="md" data-testid="watch-label">
          {locked.has("label") ? (
            <LockedValue lead="Label.">{label}</LockedValue>
          ) : (
            <>
              <LabelField value={label} onChange={form.setLabel} repos={chosen} source={props.readable ? props.issueSource : null} />
              <LabelIssues label={label} issues={labeled} />
              <Text size="sm" c="dimmed">Muxxy takes in each open issue with this label, and each one labeled later. It plans and fixes each issue. The goal ends when you stop watching.</Text>
            </>
          )}
        </Stack>
      )}
      {source === "issues" && (
        <Stack gap="md" data-testid="existing-issues">
          {locked.has("label") ? (
            <LockedValue lead="Label.">{label || "None"}</LockedValue>
          ) : (
            <>
              <LabelField value={label} onChange={form.setLabel} repos={chosen} source={props.readable ? props.issueSource : null} required={false} />
              <LabelIssues label={label} issues={labeled} />
            </>
          )}
          {locked.has("issues") ? (
            <LockedValue lead="Issues.">{refs.length ? `${refs.length} picked by hand` : "None picked by hand"}</LockedValue>
          ) : (
            <>
              <Group gap="sm">
                <Button variant="default" leftSection={<IconListCheck size={16} />} disabled={!props.readable} onClick={props.onPickIssues}>Pick issues</Button>
                <Text size="sm" c="dimmed">{refs.length ? `${refs.length} picked by hand.` : "Optional."}</Text>
              </Group>
              {/* What the tracker asks besides where the issues are: who gets them, and which come in by themselves. */}
              {locked.has("tracker") ? (
                switches.length > 0 && <LockedValue lead="Tracker settings.">{switches.map((s) => `${s.label}: ${trackerSettings[s.name] || "no"}`).join(", ")}</LockedValue>
              ) : (
                <GoalTrackerFields trackers={props.trackers} tracker={tracker} onTracker={props.onTracker} settings={trackerSettings} onSettings={props.onSettings} repos={chosen} settingsOnly shows={(s) => !s.required && s.name !== "parent" && s.name !== FIND_REPO} />
              )}
              <Text size="sm" c="dimmed">A planner reads the issues first. It proposes an order, which issues to split, and anything missing. Planning costs money. You approve the plan before any task runs.</Text>
            </>
          )}
        </Stack>
      )}
      {source === "spec" &&
        (locked.has("spec") ? (
          <LockedValue lead="Spec.">{spec ? specName(spec) : "None"}</LockedValue>
        ) : (
          <SpecField
            value={spec}
            onChange={form.setSpec}
            repos={chosen}
            tracker={tracker}
            project={(trackerSettings.project ?? "").trim()}
            asksProject={asked.some((s) => s.name === "project")}
            untracked={untracked}
            parentAsked={props.parentAsked}
            parent={props.parent}
            starts={props.specStarts}
            open
            onParent={(ref) => {
              const { parent: _gone, ...rest } = trackerSettings;
              form.setTrackerSettings(ref ? { ...rest, parent: ref } : rest);
            }}
          />
        ))}
      {source === "describe" && (locked.has("description") ? <LockedValue lead="Description.">{statement}</LockedValue> : props.describing)}
      {asksChange && (
        <Textarea
          label="What should change"
          description="Muxxy plans again with this as its note."
          placeholder="Say what the goal should do differently"
          maxLength={MAX_TEXT}
          autosize
          minRows={4}
          value={form.text}
          onChange={(e) => form.setText(e.currentTarget.value)}
          {...speaking(form.text, form.setText)}
          data-testid="what-should-change"
        />
      )}
      {props.asksEpic &&
        (locked.has("createEpic") ? (
          <LockedValue lead="Epic.">{createEpic ? "Creates an epic for this goal" : "Creates no epic"}</LockedValue>
        ) : (
          <Checkbox label="Create an epic for this goal, and add child work items" checked={createEpic} onChange={(e) => form.setCreateEpic(e.currentTarget.checked)} data-testid="create-epic" />
        ))}
      {offers(source, "plan_only") && (planOnly || !locked.has("planOnly")) &&
        (locked.has("planOnly") ? (
          <LockedValue lead="Plan only.">{planOnly ? "Plans and decomposes the work only" : "Builds after planning"}</LockedValue>
        ) : (
          <Checkbox label="Plan and decompose the work only. Don't build yet." checked={planOnly} onChange={(e) => form.setPlanOnly(e.currentTarget.checked)} data-testid="plan-only" />
        ))}
      <Group justify="flex-end">
        <Button rightSection={<IconArrowRight size={16} />} disabled={!props.ready} onClick={props.onContinue}>Continue</Button>
      </Group>
    </StepPanel>
  );
}
