import { LocalToolsPanel } from "./LocalToolsPanel";
import { type ReactNode } from "react";
import { ActionIcon, Badge, Button, Code, Group, MultiSelect, Stack, Text, Tooltip } from "@mantine/core";
import { IconArrowDown, IconArrowUp, IconPlus, IconTrash } from "@tabler/icons-react";
import { api } from "../../api";
import { InlineField } from "../../components/InlineField";
import { Facts, LabelTip, SectionTitle } from "../../components/ui";
import type { AiModelJob } from "./api";
import type { ClassifierList } from "./ClassifierFields";
import { changed, Reasons, type Staging } from "./ConfigViews";
import { jobReasonTargets, move } from "./staging";
import { TiersView } from "./TiersView";
import { READS_AGAIN, useData } from "../../data";

// With the value itself first when the list does not name it, so a select can show what the document holds.
function withValue(options: string[], value: string): string[] {
  return !value || options.includes(value) ? options : [value, ...options];
}

// A job's own allowed models: the models that fit the job, of which the job's ordered models are picked.
function AllowedList({ job, staging: s, offered, allowed }: { job: AiModelJob; staging: Staging; offered: string[]; allowed: string[] }) {
  return (
    <div data-testid={`allowed-${job.key}`}>
      <Text size="xs" c="dimmed" mb={2}>Allowed models</Text>
      <MultiSelect
        aria-label={`Allowed models of ${job.name}`}
        data={[...new Set([...offered, ...allowed])]}
        value={allowed}
        onChange={(next) => s.stage(["jobs", job.key, "allowed"], next)}
        searchable
        readOnly={s.readOnly}
        placeholder={s.readOnly ? undefined : "Add a model"}
        nothingFoundMessage="No model by that name"
        w="100%"
        maw={{ base: "100%", sm: 860 }}
      />
      <Reasons reasons={s.reasons(`job:${job.key}:allowed`)} />
    </div>
  );
}

// Why the embedding model has no list to order.
const NO_FALLBACK = "This job has no fallback: it always uses this embedding model.";

// One job's models, numbered from the one tried first, each picked from the allowed models; and the harness
// profile of a job that runs in a sandbox.
function JobModels({ job, staging: s, offered, profiles, inUse }: { job: AiModelJob; staging: Staging; offered: string[]; profiles: string[]; inUse: string }) {
  const mine: { models?: string[]; profile?: string; allowed?: string[] } = s.document.jobs?.[job.key] ?? {};
  const models = mine.models ?? [];
  const allowed = Array.isArray(mine.allowed) ? mine.allowed : [];
  const options = offered.filter((m) => allowed.includes(m));
  const list = <AllowedList job={job} staging={s} offered={offered} allowed={allowed} />;
  // The embedding model is shown and not changed here: it has no fallback, and the goals already compared
  // were compared with it.
  if (!job.fallback) {
    return (
      <Stack gap={6} data-testid={`job-${job.key}`}>
        <LabelTip label={<Code>{models[0] || inUse || "none"}</Code>} info={NO_FALLBACK} named={NO_FALLBACK} />
        {list}
        <Reasons reasons={s.reasons(`job:${job.key}`)} />
      </Stack>
    );
  }
  const was: string[] = s.original.jobs?.[job.key]?.models ?? [];
  const set = (next: string[]) => s.stage(["jobs", job.key, "models"], next);
  const full = !job.many && models.length >= 1;
  return (
    <Stack gap={6} data-testid={`job-${job.key}`}>
      {models.map((model, i) => {
        const where = `model ${i + 1} of ${job.name}`;
        return (
          <Group key={i} gap="sm" wrap="nowrap" align="center">
            <Text size="sm" fw={600} w={18} ta="right">{i + 1}.</Text>
            <InlineField
              kind="select"
              searchable
              label={`Model ${i + 1} of ${job.name}`}
              value={model || null}
              // A model another row of this job has is not offered: a job tries each model once.
              data={withValue(options.filter((o) => o === model || !models.includes(o)), model)}
              display={model ? <Code>{model}</Code> : undefined}
              empty="pick a model"
              changed={was[i] !== model}
              readOnly={s.readOnly}
              onCommit={(v) => set(models.map((m, j) => (j === i ? v ?? "" : m)))}
            />
            {!s.readOnly && (
              <Group gap={4} wrap="nowrap">
                {job.many && (
                  <>
                    <Tooltip label="Try it sooner"><ActionIcon variant="default" disabled={i === 0} aria-label={`Move ${where} up`} onClick={() => set(move(models, i, i - 1))}><IconArrowUp size={14} /></ActionIcon></Tooltip>
                    <Tooltip label="Try it later"><ActionIcon variant="default" disabled={i === models.length - 1} aria-label={`Move ${where} down`} onClick={() => set(move(models, i, i + 1))}><IconArrowDown size={14} /></ActionIcon></Tooltip>
                  </>
                )}
                <Tooltip label="Remove it"><ActionIcon variant="default" color="red" disabled={models.length === 1 && !job.optional} aria-label={`Remove ${where}`} onClick={() => set(models.filter((_, j) => j !== i))}><IconTrash size={14} /></ActionIcon></Tooltip>
              </Group>
            )}
          </Group>
        );
      })}
      {list}
      {!models.length && <Text size="sm" c={job.optional ? "dimmed" : "red"}>{job.optional ? "None: this job is off" : "None set"}</Text>}
      <Group gap="md" wrap="wrap" align="center">
        {!s.readOnly && !full && (
          <Button variant="default" size="xs" leftSection={<IconPlus size={14} />} aria-label={`Add a model to ${job.name}`} onClick={() => set([...models, ""])}>
            Add a model
          </Button>
        )}
        {job.tool && (
          <Group gap={6} wrap="nowrap">
            <Text size="xs" c="dimmed">Runs on</Text>
            <InlineField
              kind="select"
              label={`Profile of ${job.name}`}
              value={mine.profile || null}
              data={withValue(profiles, mine.profile ?? "")}
              display={mine.profile ? <Badge variant="dot" tt="none">{mine.profile}</Badge> : undefined}
              empty="pick a profile"
              changed={changed(s, ["jobs", job.key, "profile"])}
              readOnly={s.readOnly}
              onCommit={(v) => s.stage(["jobs", job.key, "profile"], v ?? "")}
            />
          </Group>
        )}
      </Group>
      <Reasons reasons={s.reasons(`job:${job.key}`)} />
    </Stack>
  );
}

// Every model Muxxy uses: each job's allowed models and its ordered models, then one list for each job, numbered from the
// model tried first. profileTools: each harness profile's tools, for the profiles a sandbox job can run on.
// models: the models a coding, planning or review run can use; classifiers: the classifier engines.
export function AiModelsView({ staging: s, profileTools, models, classifiers }: { staging: Staging; profileTools: Record<string, string[]>; models: string[]; classifiers?: ClassifierList }) {
  const pageRead = useData(api.aiModels());
  const embeddingRead = useData(api.configEmbeddingModels());
  const page = pageRead.data;
  const failed = pageRead.error;
  const embedding = embeddingRead.data?.map((model) => model.name) ?? [];
  const profiles = Object.keys(profileTools);
  // The router's own staging: its fields are the document's `router` section.
  const router: Staging = {
    document: s.document.router ?? {},
    original: s.original.router ?? {},
    stage: (path, value) => s.stage(["router", ...path], value),
    reasons: s.reasons,
    readOnly: s.readOnly,
  };

  return (
    <Stack gap="lg">
      <LocalToolsPanel />
      {failed && <Text size="sm" c="dimmed">The jobs could not be listed ({failed}). {READS_AGAIN}</Text>}
      {/* With no job rows, a refused save's reasons about jobs would show nowhere: they show here instead. */}
      {!page && <Reasons reasons={jobReasonTargets().flatMap((target) => s.reasons(target))} />}
      <div>
        <SectionTitle>Models for each job</SectionTitle>
        <TiersView staging={router} profiles={profiles} models={models} classifiers={classifiers} />
      </div>
      <Facts
        items={(page?.jobs ?? []).map((job): [string, ReactNode, string] => [
          job.name,
          <JobModels
            job={job}
            staging={s}
            offered={job.known ?? (job.fallback ? models : embedding)}
            inUse={page?.embedding ?? ""}
            profiles={profiles.filter((name) => !job.tool || (profileTools[name] ?? []).includes(job.tool))}
          />,
          job.does || "The models this job uses, tried in the order listed.",
        ])}
      />
    </Stack>
  );
}
