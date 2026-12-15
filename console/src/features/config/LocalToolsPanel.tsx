import { Badge, Group, Paper, Stack, Table, Text } from "@mantine/core";
import { IconRefresh } from "@tabler/icons-react";
import { api } from "../../api";
import { useData } from "../../data";
import { ActionButton } from "../../components/ActionButton";
import { SubTitle } from "../../components/ui";
import type { LocalTool } from "./api";

// The coding tools installed on this machine, on a deployment that runs on them (MH_LOCAL_TOOLS): which are
// ready, and what to do about one that is not. Their models are the ones the fields below offer with a tool's
// name in front. A deployment that does not use the tools shows nothing here.

const STATES: Record<string, { label: string; color: string }> = {
  ready: { label: "Ready", color: "green" },
  missing: { label: "Not installed", color: "gray" },
  signed_out: { label: "Signed out", color: "yellow" },
  too_old: { label: "Too old", color: "yellow" },
  unchecked: { label: "Could not check", color: "red" },
};

function offers(tool: LocalTool): string {
  if (tool.state !== "ready") return tool.said;
  const count = tool.models.length;
  return tool.models_said || `Offers ${count} ${count === 1 ? "model" : "models"}.`;
}

export function LocalToolsPanel() {
  const { data, error } = useData(api.localTools());
  if (!data?.enabled) return null;
  const ready = data.tools.filter((tool) => tool.state === "ready").length;
  return (
    <Paper withBorder p="md" data-testid="local-tools">
      <Stack gap="xs">
        <Group justify="space-between">
          <SubTitle>Coding tools on this machine</SubTitle>
          <ActionButton size="compact-sm" variant="light" leftSection={<IconRefresh size={14} />} doing="Checking…" run={(run) => run(api.checkLocalTools())}>
            Check again
          </ActionButton>
        </Group>
        <Text size="sm" c="dimmed">
          Tasks and model calls run on these tools, signed in as you. {ready === 0 ? "None is ready, so no task can run yet." : "A job moves past a tool that is not ready."}
        </Text>
        {error && <Text size="sm" c="dimmed">The tools could not be checked ({error}). The page reads them again by itself.</Text>}
        <Table verticalSpacing={4}>
          <Table.Tbody>
            {data.tools.map((tool) => {
              const state = STATES[tool.state] ?? { label: tool.state, color: "gray" };
              return (
                <Table.Tr key={tool.tool} data-testid={`local-tool-${tool.tool}`}>
                  <Table.Td>
                    <Text size="sm" fw={500}>{tool.label}</Text>
                  </Table.Td>
                  <Table.Td>
                    <Badge color={state.color} variant="light" radius="sm" tt="none">{state.label}</Badge>
                  </Table.Td>
                  <Table.Td>
                    <Text size="sm" c="dimmed">{tool.version}</Text>
                  </Table.Td>
                  <Table.Td>
                    <Text size="sm">{offers(tool)}</Text>
                  </Table.Td>
                </Table.Tr>
              );
            })}
          </Table.Tbody>
        </Table>
      </Stack>
    </Paper>
  );
}
