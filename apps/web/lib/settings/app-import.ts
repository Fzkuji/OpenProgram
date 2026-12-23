/** What /api/app-import answers: the setup of other agents on this computer. */

export type ImportKind = "mcp" | "skill" | "command" | "instructions" | "memory" | "setting";

export type ImportNote =
  | { code: "renamed"; name: string }
  | { code: "changed" }
  | { code: "replaces"; value: string }
  | { code: "one_folder" | "cwd"; folder: string }
  | { code: "off" | "sign_in" }
  | { code: "size"; kilobytes: number; limit: number }
  | { code: "rules"; rules: string[]; left_out: number };

export interface ImportItem {
  id: string;
  app: string;
  app_label: string;
  kind: ImportKind;
  name: string;
  /** The file or folder it is read from. */
  source: string;
  detail: string;
  /** The names of its secrets; their values are never sent. */
  secrets: string[];
  /** Variables it needs that have no value on this computer. */
  missing: string[];
  notes: ImportNote[];
  /** Not here, here already, or something else is here in its place. */
  state: "new" | "present" | "taken";
  target: string;
  /** The app that has the same thing, listed before this one. */
  same_as: string;
  suggested: boolean;
}

export interface ImportScan {
  items: ImportItem[];
  unreadable: { app: string; path: string }[];
}

export interface ImportOutcome {
  results: { id: string; status: "added" | "present" | "failed"; target?: string; error?: string }[];
  servers: string[];
}

export const IMPORT_KINDS: { id: ImportKind; en: string; zh: string }[] = [
  { id: "mcp", en: "MCP servers", zh: "MCP 服务器" },
  { id: "skill", en: "Skills", zh: "技能" },
  { id: "command", en: "Commands", zh: "命令" },
  { id: "instructions", en: "Instructions", zh: "指令" },
  { id: "memory", en: "Memories", zh: "记忆" },
  { id: "setting", en: "Settings", zh: "设置" },
];

/** The items by app, in the order the server lists the apps. */
export function byApp(items: ImportItem[]): { app: string; label: string; items: ImportItem[] }[] {
  const groups = new Map<string, { app: string; label: string; items: ImportItem[] }>();
  for (const item of items) {
    const group = groups.get(item.app) ?? { app: item.app, label: item.app_label, items: [] };
    group.items.push(item);
    groups.set(item.app, group);
  }
  return [...groups.values()];
}

/** Whether an item is ticked: as the person set it, else as suggested. */
export function isChosen(item: ImportItem, picks: Record<string, boolean>): boolean {
  return item.state !== "present" && (picks[item.id] ?? item.suggested);
}

/** Memories never take a secret along: they are read into every prompt. */
export function offersSecrets(item: ImportItem): boolean {
  return item.secrets.length > 0 && item.kind !== "memory" && item.state !== "present";
}
