import { Anchor, Badge, Checkbox, Group, Loader, MultiSelect, Stack, Text } from "@mantine/core";
import { Link } from "react-router-dom";
import { ConnectButton } from "../github/GitHubConnect";
import { githubApi } from "../github/api";
import { useData } from "../../data";

// Up to this many repos are offered as checkboxes; more are a searchable list, so a long one is not a wall.
export const CHECKBOXES_UP_TO = 8;

const mono = { fontFamily: "var(--mantine-font-family-monospace)" };

// The repos a goal may change, picked from those the operator may name (api.goalRepos): the registry's and the
// ones they can push to with their GitHub connection. A saved repo no longer offered stays, so it can be removed.
export function RepoPick({
  offered,
  value,
  onChange,
  label,
  description,
  required = false,
  placeholder,
  disabled = false,
  removed,
  added,
  reasons,
}: {
  offered: string[] | null;
  value: string[];
  onChange: (repos: string[]) => void;
  label?: string;
  description?: string;
  required?: boolean;
  // Says what an empty choice means. A field with one is a searchable list, whatever the count.
  placeholder?: string;
  // While a pick is being saved: no second pick until the first shows.
  disabled?: boolean;
  // Saved repos the person unticked, marked "removed"; ticked repos the goal lacks, marked "added"; and Muxxy's
  // reason for a repo, shown under it. Left out, the picker draws as it always has.
  removed?: string[];
  added?: string[];
  reasons?: Record<string, string>;
}) {
  const names = [...new Set([...(offered ?? []), ...value, ...(removed ?? [])])];
  const mark = (name: string) =>
    removed?.includes(name) ? <Badge size="xs" variant="light" color="red" ml={6}>removed</Badge> : added?.includes(name) && value.includes(name) ? <Badge size="xs" variant="light" color="teal" ml={6}>added</Badge> : null;
  const why = (name: string) => (value.includes(name) ? reasons?.[name] : undefined);
  // Reading the repos can take a few seconds the first time: the field says so, where it will be.
  if (offered === null && names.length === 0) {
    return (
      <Stack gap={6} data-testid="repos-reading">
        <Text size="sm" fw={600}>{label ?? "Repositories"}</Text>
        <Group gap="xs"><Loader size="xs" /><Text size="sm" c="dimmed">Reading the repos you can reach.</Text></Group>
      </Stack>
    );
  }
  if (offered !== null && names.length === 0) {
    return <NoRepos label={label} description={description} />;
  }
  if (names.length <= CHECKBOXES_UP_TO && !placeholder) {
    return (
      <Checkbox.Group label={label} aria-label={label ?? "Repos"} description={description} withAsterisk={required} value={value} onChange={onChange}>
        <Stack gap="xs" mt={label ? "xs" : 0}>
          {names.map((name) => <Checkbox key={name} value={name} label={<>{name}{mark(name)}</>} description={why(name)} disabled={disabled} styles={{ label: mono }} />)}
        </Stack>
      </Checkbox.Group>
    );
  }
  const noted = names.filter((name) => mark(name) || why(name));
  return (
    <Stack gap={6}>
    <MultiSelect
      label={label}
      aria-label={label ?? "Repos"}
      description={description}
      withAsterisk={required}
      data={names}
      value={value}
      onChange={onChange}
      disabled={disabled}
      searchable
      clearable
      // Enter picks the closest match, so a typed name is taken without reaching for the mouse.
      selectFirstOptionOnChange
      placeholder={value.length ? undefined : (placeholder ?? "Type to find a repo")}
      nothingFoundMessage="No repo you can push to has that name. Pick which GitHub accounts Muxxy uses in Settings."
      limit={50}
      styles={{ pill: mono, option: mono }}
    />
    {noted.map((name) => (
      <Text key={name} size="xs" c="dimmed"><span style={mono}>{name}</span>{mark(name)}{why(name) ? ` ${why(name)}` : ""}</Text>
    ))}
    </Stack>
  );
}

// No repo to offer. On one machine Muxxy already works as the person, so there is nothing to connect: the page
// says where to add a repository. Anywhere else it offers the connection.
function NoRepos({ label, description }: { label?: string; description?: string }) {
  const { data: github } = useData(githubApi.githubConnection());
  return (
    <Stack gap={6} data-testid="no-repos">
      <Text size="sm" fw={500}>{label ?? "Repositories"}</Text>
      {description && <Text size="xs" c="dimmed">{description}</Text>}
      {github?.as_person ? (
        <Text size="sm" c="orange">
          No repositories yet. Muxxy uses your GitHub sign-in on this machine: add the repositories it works in under{" "}
          <Anchor component={Link} to="/repos?tab=settings&add=1" size="sm">Repos, Settings</Anchor>, then come back.
        </Text>
      ) : (
        <>
          <Text size="sm" c="orange">No repositories yet. Connect GitHub to work in any repo you can push to.</Text>
          <ConnectButton />
          <Text size="xs" c="dimmed">
            An admin can also list one under <Anchor component={Link} to="/config?kind=repos" size="xs">Configuration, Repositories</Anchor>.
          </Text>
        </>
      )}
    </Stack>
  );
}
