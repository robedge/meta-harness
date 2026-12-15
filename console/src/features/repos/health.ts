import { useMemo } from "react";
import { api, type RepoHealth, type ReposHealth } from "../../api";
import { forget, useData } from "../../data";
import { heldBy } from "../../components/Outside";

// What a test starts from: nothing read.
export function forgetRepoHealth(): void {
  forget();
}

// What the planner answered, as the page uses it. An answer that is not the health list (an older planner
// during a deploy) is read as no repos. The count is the planner's own, less any base an outside system held:
// that one's checks run again once the system is back, and it asks nothing (components/Outside.tsx). The
// entries the planner marks failing and unheld bound it, so a held base is left out whether or not the planner
// counted it.
function counted(found: ReposHealth): ReposHealth {
  const repos = Array.isArray(found?.repos) ? found.repos.filter((r) => typeof r?.repo === "string") : [];
  const unheld = repos.filter((r) => r.base?.state === "failing" && !heldBy(r)).length;
  return { repos, failing: typeof found?.failing === "number" ? Math.min(found.failing, unheld) : unheld };
}

// Every repo's health, shared by whatever shows it: the Repos page, the sidebar's count and the marker beside
// a repo. They read it once and move together.
export function useReposHealth(): { health: ReposHealth | null; error: string | null } {
  const { data, error } = useData(api.reposHealth());
  const health = useMemo(() => (data ? counted(data) : null), [data]);
  return { health, error };
}

export const healthOf = (health: ReposHealth | null, repo: string): RepoHealth | undefined =>
  health?.repos.find((r) => r.repo.toLowerCase() === repo.toLowerCase());

// A repo's checks on its default branch in a few words: "Checks pass on the default branch", "3 checks fail on the
// default branch", or "1 check stopped on the default branch" when the planner says they only stopped. Empty when they
// have not run on its newest commit.
export function baseWords(repo: RepoHealth | undefined): string {
  if (!repo?.base || heldBy(repo)) return "";
  if (repo.base.state === "stopped") {
    const n = repo.base.stopped?.length ?? 0;
    return `${n} check${n === 1 ? "" : "s"} stopped on the default branch`;
  }
  const n = repo.base.failing.length;
  return n ? `${n} check${n === 1 ? " fails" : "s fail"} on the default branch` : "Checks pass on the default branch";
}
