/** Every Settings page, once: the Settings rail and the command palette are
 *  both drawn from this list, and find a page by the same words
 *  (settings-nav-search.ts). A page's address is `/settings/<id>`, its name
 *  the string `settings.tab.<id>`. */
import {
  ArchiveRestore, Blocks, Bot, Brain, ChartNoAxesColumn, HardDrive, History, Import, Keyboard, Mic, Package,
  Palette, RadioTower, Search, Server, Share2, ShieldCheck, SlidersHorizontal, Workflow,
} from "lucide-react";
import { ChromeIcon } from "../animated-icons";

// Grouped by what the reader is looking for: themselves, the models and what
// they can do, the computers and connections they reach, and the data kept. A
// collapsed rail hides the group labels and keeps the icons.
export const SETTINGS_TAB_GROUPS = [
  { label: ["Personal", "个人"], tabs: [
    { id: "general", Icon: SlidersHorizontal },
    { id: "permissions", Icon: ShieldCheck },
    { id: "features", Icon: Package },
    { id: "appearance", Icon: Palette },
    { id: "keyboard", Icon: Keyboard },
  ] },
  { label: ["Models and abilities", "模型与能力"], tabs: [
    { id: "providers", Icon: Bot },
    { id: "usage", Icon: ChartNoAxesColumn },
    { id: "harnesses", Icon: Blocks },
    { id: "hooks", Icon: Workflow },
    { id: "memory", Icon: Brain },
    { id: "search", Icon: Search },
    { id: "voice", Icon: Mic },
  ] },
  { label: ["Computers and connections", "电脑与连接"], tabs: [
    { id: "machines", Icon: Server },
    { id: "shares", Icon: Share2 },
    { id: "browser", Icon: ChromeIcon },
    { id: "channels", Icon: RadioTower },
  ] },
  { label: ["Data", "数据"], tabs: [
    { id: "import", Icon: Import },
    { id: "backup", Icon: ArchiveRestore },
    { id: "storage", Icon: HardDrive },
    { id: "versions", Icon: History },
  ] },
] as const;

export type SettingsTab = (typeof SETTINGS_TAB_GROUPS)[number]["tabs"][number]["id"];

export const SETTINGS_TABS = SETTINGS_TAB_GROUPS.flatMap((group) => [...group.tabs]);

/** The page an address shows; General for the bare `/settings`. */
export function settingsTabOf(pathname: string): SettingsTab {
  const segment = pathname.split("/")[2];
  return SETTINGS_TABS.find((tab) => tab.id === segment)?.id ?? "general";
}
