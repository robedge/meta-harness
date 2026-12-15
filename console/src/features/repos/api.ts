import { ApiError, query, read } from "../../client";

// One repo's health, from GET /v1/repos/health: how its base stands, how long its checks usually take and which
// were re-run for failing by chance, the work there, what went live last, and its settings.
export interface RepoHealth {
  repo: string;
  registered: boolean;
  default_checks: string[];
  deploy_check: string;
  // True when no setting names the deploy job and Muxxy found it among the default branch's GitHub checks.
  deploy_check_found?: boolean;
  base: {
    // stopped: every check that did not pass stopped before it finished where the code is not to blame, and none
    // failed. Only failing counts as failing (planner/repo_health.py).
    state: "passing" | "failing" | "stopped";
    commit: string;
    checks: { command: string; passed: boolean; on: "sandbox" | "code_host" }[];
    failing: string[];
    // The checks that stopped, apart from those that failed, each with the server's sentence for how. Absent from an
    // older planner.
    stopped?: { command: string; said: string }[];
    goal_id: string;
    // The goal whose task ran the failing check, by its title.
    found_by: string;
  } | null;
  // The outside system that was down when the base's checks failed; null when none was. A base held this way
  // asks nothing of anyone: its checks run again once the system is back.
  held_by?: string | null;
  // The fix for a failing base: asked of its goal's operator, or a task under way.
  fix: { asked: boolean; goal_id: string; ref: string; task_id: string; open: boolean } | null;
  usual_seconds: number | null;
  reruns: { check: string; times: number }[];
  goals: { id: string; title: string; status?: string }[];
  tasks: number;
  pulls: number;
  live: { task_id: string; title: string; at: string; deploy_check: string } | null;
  // The deploy job's run on the default branch's newest commit, whoever merged it: what last went live. stopped: it
  // did not finish, which is no failure of the change it deploys.
  deployed?: { check: string; state: "passed" | "failed" | "stopped" | "running"; at: string; url: string; sha: string; title: string } | null;
  // How many of its security alerts were filed as issues.
  alerts?: number;
}

export interface ReposHealth {
  repos: RepoHealth[];
  // How many repos' base fails its checks. A base whose checks only stopped is not counted.
  failing: number;
}

// A pull request on the Activity tab: the one a task opened, with its review and fix runs.
export interface PullRequestCell {
  task_id: string;
  latest_run_id: string | null;
  title: string;
  repo: string;
  pr_url: string;
  opened_at: string;
  state: "in_review" | "waiting" | "blocked" | "left_open" | "merged" | "closed";
  state_at: string;
  fix_rounds: number;
}

// A repo on the Activity tab. contributed_at: when one of its pull requests was last opened, fixed, merged or
// closed. left_out: how many of its older pull requests prs leaves out.
export interface RepoActivity {
  repo: string;
  contributed_at: string;
  total: number;
  left_out: number;
}

// GET /v1/activity: the pull requests of the last days, oldest first, each repo's newest few hundred, and
// their repos, the most recent contribution first.
export interface PullRequests {
  days: number;
  total: number;
  left_out: number;
  repos: RepoActivity[];
  prs: PullRequestCell[];
}

export const reposApi = {
  pullRequests: (days = 91) =>
    read<PullRequests>("/v1/activity" + query({ days }), { on: ["task", "repo"] }, (found: PullRequests) => {
      // During a deploy, a planner from before this tab answers with no repos. Shown as it is, that would say
      // there are no pull requests, so it is a failed read.
      if (!Array.isArray(found?.repos)) throw new ApiError(502, "Muxxy is being updated");
      return found;
    }),
  reposHealth: () => read<ReposHealth>("/v1/repos/health", { on: ["repo"] }),
};
