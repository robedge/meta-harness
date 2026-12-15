import { useState } from "react";
import { Link, useSearchParams } from "react-router-dom";
import { Anchor, Badge, Button, Code, Group, Modal, Paper, Select, Stack, Table, Text, Textarea } from "@mantine/core";
import { IconPlus, IconTrash } from "@tabler/icons-react";
import { api } from "../../api";
import { InlineField } from "../../components/InlineField";
import { RowCards } from "../../components/RowCards";
import { DataTable } from "../../components/ui";
import { changed, Reasons, type Staging } from "./ConfigViews";
import { RemovedRows, removedEntries } from "./RemovedRows";
import { READS_AGAIN, useData } from "../../data";

// The repositories goals may change: the one place they are added, removed and edited. A repository is added
// from those the deployment's GitHub App is installed on. Every change stages, like the other kinds, and is
// reviewed and saved as one version with its history below.

function lines(text: string): string[] {
  return text.split("\n").map((l) => l.trim()).filter(Boolean);
}

// The check on a merge to the repo's default branch that says the change is live (its deploy): picked from the
// checks that ran on that branch's newest commit. A saved one that no longer runs there is offered and marked.
// When the checks cannot be read, the field says why and takes a typed name. A read-only view shows the saved
// name and reads no checks: only an edit picks from them.
function DeployCheck({ name, value, staging: s }: { name: string; value: string; staging: Staging }) {
  const checkRead = useData(s.readOnly ? null : api.repoChecks(name));
  const checks = checkRead.data?.checks ?? null;
  const unread = checkRead.error;
  const shared = {
    label: `Deploy job of ${name}`,
    empty: <Text size="sm" c="dimmed">None: a task is done when the checks on its merge commit finish</Text>,
    changed: changed(s, ["repos", name, "deploy_check"]),
    reasons: s.reasons(`repo:${name}:deploy_check`),
    readOnly: s.readOnly,
  };
  const stage = (v: string | null) => s.stage(["repos", name, "deploy_check"], v || undefined);
  if (checks === null) {
    return (
      <Stack gap={2}>
        <InlineField kind="text" value={value || null} placeholder="The check's name" {...shared} onCommit={stage} />
        {unread && <Text size="xs" c="orange" data-testid={`deploy-check-unread-${name}`}>{unread}</Text>}
      </Stack>
    );
  }
  const gone = value !== "" && !checks.includes(value);
  const data = [...(gone ? [{ value, label: `${value} (did not run on the newest commit)` }] : []), ...checks];
  return <InlineField kind="select" value={value || null} data={data} clearable searchable placeholder="Pick a check" {...shared} onCommit={stage} />;
}

export function ReposView({ staging: s }: { staging: Staging }) {
  const repos: Record<string, any> = s.document.repos ?? {};
  const names = Object.keys(repos);
  // Only an edit adds a repository, and only an admin may list the App's: a read-only view reads none.
  const availableRead = useData(s.readOnly ? null : api.reposAvailable());
  const available = availableRead.data;
  const unlisted = availableRead.error;
  // The Repos page's Add repository opens this dialog on arrival (`?add=1`).
  const [params] = useSearchParams();
  const [adding, setAdding] = useState(params.get("add") === "1");
  // The App's repos the registry does not hold yet, staged ones included.
  const taken = new Set(names.map((n) => n.toLowerCase()));
  const addable = (available?.repos ?? []).map((r) => r.name).filter((n) => !taken.has(n.toLowerCase()));
  const install = available?.install_urls ?? [];
  const add = !s.readOnly && (
    <Button leftSection={<IconPlus size={16} />} variant={names.length ? "default" : "filled"} onClick={() => setAdding(true)}>
      Add repository
    </Button>
  );
  // On one machine with no GitHub App, the list is what the person's own GitHub sign-in can push to.
  const personLine = available?.as_person && (
    <Text size="sm" c="dimmed">
      Muxxy uses your GitHub sign-in on this machine (<Code>gh</Code>) and offers the repositories it can push to.
    </Text>
  );
  const installLine = personLine || (install.length > 0 && (
    <Text size="sm" c="dimmed">
      A repository that is not offered needs the GitHub App installed on it:{" "}
      {install.map((url) => <Anchor key={url} href={url} target="_blank" size="sm">install the App</Anchor>)}, then reload this page.
    </Text>
  ));

  const checksField = (name: string, r: any) => (
    <InlineField
      kind="tags"
      label={`Default acceptance checks of ${name}`}
      value={r.default_checks ?? []}
      monospace
      placeholder="A command, Enter to add"
      empty={<Text size="sm" c="dimmed">None: a task runs only the checks its issue names</Text>}
      changed={changed(s, ["repos", name, "default_checks"])}
      reasons={s.reasons(`repo:${name}:default_checks`)}
      readOnly={s.readOnly}
      onCommit={(v) => s.stage(["repos", name, "default_checks"], v)}
    />
  );
  const removeButton = (name: string) =>
    !s.readOnly && (
      <Button
        size="compact-sm"
        color="red"
        variant="light"
        leftSection={<IconTrash size={14} />}
        aria-label={`Remove ${name}`}
        onClick={() => s.stage(["repos", name], undefined)}
      >
        Remove
      </Button>
    );

  return (
    <Stack gap="sm">
      {unlisted && (
        <Text size="sm" c="orange">
          Muxxy could not list the repositories you can add, so you cannot add one now: {unlisted}. {READS_AGAIN} If it
          keeps failing, <Anchor component={Link} to="/sysadmin/logs?q=GitHub%20App&minutes=60" size="sm">Sysadmin, Logs</Anchor> has
          the warning that says why.
        </Text>
      )}
      {names.length === 0 ? (
        <Paper p="lg" data-testid="no-repos">
          <Stack gap="sm" align="flex-start">
            <Text fw={600}>No repository yet</Text>
            <Text size="sm" c="dimmed">
              A goal changes code in a repository listed here, so nothing can run until there is one. Add one, then review and
              save the change.
            </Text>
            {add}
            {installLine}
          </Stack>
        </Paper>
      ) : (
        <>
          <Group justify="space-between" align="flex-end" wrap="wrap">
            {installLine || <span />}
            {add}
          </Group>
          <RowCards
            table={
              <DataTable head={["Repository", "Default acceptance checks", "Deploy job", ""]}>
                {Object.entries(repos).map(([name, r]) => (
                  <Table.Tr key={name} data-testid={`repo-${name}`}>
                    <Table.Td>
                      <Anchor href={`https://github.com/${name}`} target="_blank" ff="monospace" size="sm">{name}</Anchor>
                      {s.original.repos?.[name] === undefined && <Badge size="xs" color="yellow" variant="light" tt="none">not saved</Badge>}
                      <Reasons reasons={s.reasons(`repo:${name}`)} />
                    </Table.Td>
                    <Table.Td>
                      {checksField(name, r)}
                    </Table.Td>
                    <Table.Td>
                      <DeployCheck name={name} value={r.deploy_check ?? ""} staging={s} />
                    </Table.Td>
                    <Table.Td>
                      <Group justify="flex-end">{removeButton(name)}</Group>
                    </Table.Td>
                  </Table.Tr>
                ))}
              </DataTable>
            }
            cards={Object.entries(repos).map(([name, r]) => ({
              key: name,
              name: (
                <>
                  <Anchor href={`https://github.com/${name}`} target="_blank" ff="monospace" size="sm" fw={600}>{name}</Anchor>
                  {s.original.repos?.[name] === undefined && <Badge size="xs" color="yellow" variant="light" tt="none">not saved</Badge>}
                  <Reasons reasons={s.reasons(`repo:${name}`)} />
                </>
              ),
              fields: [
                ["Default acceptance checks", checksField(name, r)],
                ["Deploy job", <DeployCheck name={name} value={r.deploy_check ?? ""} staging={s} />],
              ],
              actions: removeButton(name),
            }))}
          />
        </>
      )}
      {!s.readOnly && <RemovedRows what="repository" rows={removedEntries(s, "repos")} />}
      {adding && (
        <AddRepo
          names={addable}
          install={install}
          onClose={() => setAdding(false)}
          onAdd={(name, checks) => {
            s.stage(["repos", name], { default_checks: checks });
            setAdding(false);
          }}
        />
      )}
    </Stack>
  );
}

// Choosing a repository to add, with its default checks. Adding stages it; nothing is saved until the review.
function AddRepo(props: { names: string[]; install: string[]; onClose: () => void; onAdd: (name: string, checks: string[]) => void }) {
  const [name, setName] = useState<string | null>(null);
  const [checks, setChecks] = useState("");
  return (
    <Modal opened onClose={props.onClose} title="Add repository" size="lg">
      <Stack gap="md">
        <Select
          label="Repository"

          searchable
          data={props.names}
          value={name}
          onChange={setName}
          nothingFoundMessage="None left to add: install the GitHub App on the repository first"
        />
        {props.names.length === 0 && props.install.length > 0 && (
          <Text size="sm">
            Every repository the App is installed on is listed already.{" "}
            {props.install.map((url) => <Anchor key={url} href={url} target="_blank" size="sm">Install the App on another</Anchor>)}, then
            reload this page.
          </Text>
        )}
        <Textarea
          label="Default acceptance checks"
          description="Optional. One command per line. A task runs them when its issue names none."
          autosize
          minRows={3}
          value={checks}
          onChange={(e) => setChecks(e.currentTarget.value)}
          styles={{ input: { fontFamily: "var(--mantine-font-family-monospace)" } }}
        />
        <Group justify="flex-end">
          <Button variant="default" onClick={props.onClose}>Cancel</Button>
          <Button disabled={!name} onClick={() => name && props.onAdd(name, lines(checks))}>Add</Button>
        </Group>
      </Stack>
    </Modal>
  );
}
