import { read, send, shows } from "../../client";
import type { ActsAsShown } from "../goals/ActsAs";

// The signed-in operator's own GitHub connection, from GET /v1/github/connection. Never the token.
export interface GitHubConnection {
  // Whether this deployment has the OAuth app operators connect through, and why not when it has none.
  enabled: boolean;
  why_off: string | null;
  // On one machine with no GitHub App: Muxxy already works as the person, through their own sign-in.
  as_person?: boolean;
  // none: never connected. connected. broken: GitHub refused the token, so connect again.
  state: "none" | "connected" | "broken";
  connected: boolean;
  login: string | null;
  scopes: string;
  // Whether the connection may change workflow files. False for one made before Muxxy asked for it.
  workflows?: boolean;
  connected_at: string | null;
  // The accounts and organizations the operator chose to use. Empty: every one the connection reaches.
  owners: string[];
}

// What the connection reaches, from GET /v1/repos/reachable: every account and organization with its repo
// count, and the ones the operator chose.
export interface Reachable {
  repos: { name: string; access: "write" | "read" }[];
  owners: { name: string; repos: number }[];
  chosen: string[];
  stale: boolean;
  why: string | null;
}

// The GitHub feature's calls; src/api.ts spreads them into `api`.
export const githubApi = {
  githubConnection: () => read<GitHubConnection>("/v1/github/connection", { on: ["account"] }),
  // Starts a sign-in: where to send the browser.
  githubConnect: () => send<{ url: string }>("/v1/github/connect", { method: "POST" }, {}),
  // Finishes it, with what GitHub sent the browser back with. This send, the pick of accounts and the disconnect each
  // answer the connection as it now stands, which every page shows at once.
  githubFinish: (code: string, state: string) =>
    send<GitHubConnection>("/v1/github/connection", { method: "POST", body: JSON.stringify({ code, state }) }, { changes: [{ kinds: ["account", "repo"] }], shows: shows(githubApi.githubConnection(), (now: GitHubConnection) => now) }),
  // The accounts the connection reaches, without their repos: the list of repos can be hundreds long.
  githubReachable: () => read<Reachable>("/v1/repos/reachable?repos=0", { on: ["account"] }),
  // Limit the connection to these accounts and organizations; none for all it reaches.
  githubChooseOwners: (owners: string[]) =>
    send<GitHubConnection>("/v1/github/connection/owners", { method: "PUT", body: JSON.stringify({ owners }) }, { changes: [{ kinds: ["account", "repo"] }], shows: shows(githubApi.githubConnection(), (now: GitHubConnection) => now) }),
  // Whose GitHub access a goal uses, and taking it over as the signed-in operator, which answers it as it now stands.
  goalActsAs: (goalId: string) => read<ActsAsShown>(`/v1/goals/${goalId}/acts-as`, { on: ["goal", "account"], goal: goalId }),
  goalActAsMe: (goalId: string) =>
    send<ActsAsShown>(`/v1/goals/${goalId}/act-as-me`, { method: "POST" }, { changes: [{ kinds: ["goal", "account"], goal: goalId }], shows: shows(githubApi.goalActsAs(goalId), (now: ActsAsShown) => now) }),
  githubDisconnect: () =>
    send<GitHubConnection>("/v1/github/connection", { method: "DELETE" }, { changes: [{ kinds: ["account", "repo"] }], shows: shows(githubApi.githubConnection(), (now: GitHubConnection) => now) }),
};
