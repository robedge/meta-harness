// Created by the meta-harness in run t-0dc1dc0e11de:run-1 on harness:pi-lean/claude:claude-sonnet-5-5.

import { OverviewTab } from "./OverviewTab";
import { PlanTab } from "./PlanTab";
import { SettingsTab } from "./SettingsTab";
import { SpendTab } from "./SpendTab";
import { WorkTab } from "./WorkTab";
import { GOAL_BUDGET_NEEDS } from "../needActions";
import type { GoalTab } from "./types";

export type { GoalTab, GoalTabProps } from "./types";

// The goal page's tabs, in order. A feature adds a tab with a file of its own and one line here.
// Each names the needs that belong to it by their action (needMarks.tsx): the plan's approval and its questions
// in Plan, a failed, held or stuck task or issue in Work, and the budget in Spend.
export const GOAL_TABS: GoalTab[] = [
  { id: "overview", label: "Overview", component: OverviewTab },
  { id: "plan", label: "Plan", component: PlanTab, needs: ["approve_plan", "fix_plan", "answer_plan", "accept_fix"], needAt: "goal-plan" },
  {
    id: "work",
    label: "Work",
    component: WorkTab,
    needs: ["build_plan", "merge", "review", "settle_review", "retry", "open_task", "split_or_run", "edit_issue", "read_then_run", "remove_or_run", "plan_or_run", "do_step", "choose_repo", "open_issue", "choose_issues", "fix_base", "raise_check_limit", "stuck_goal"],
    needAt: "goal-issues",
  },
  { id: "spend", label: "Spend", component: SpendTab, needs: GOAL_BUDGET_NEEDS, needAt: "goal-budget" },
  { id: "settings", label: "Settings", component: SettingsTab, needs: ["no_repo_found"], needAt: "goal-repos" },
];

// The tab a goal opens on: its plan while it is planned, its work while it runs, otherwise the overview.
export function openingTab(status: string, planning?: boolean): string {
  return (planning ?? status === "planning") ? "plan" : status === "active" ? "work" : "overview";
}
