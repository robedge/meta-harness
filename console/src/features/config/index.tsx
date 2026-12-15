import { IconAdjustments } from "@tabler/icons-react";
import { ConfigPage } from "./ConfigPage";
import { commands } from "./commands";
import type { Feature } from "../types";

export const feature: Feature = {
  routes: [{ path: "/config", element: <ConfigPage />, admin: true }],
  nav: [{ section: "Admin", label: "Configuration", to: "/config", icon: IconAdjustments, admin: true, names: ["saveConfig", "rollbackConfig", "readSkill", "checkLocalTools"] }],
  commands,
};
