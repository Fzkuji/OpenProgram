/** What /api/app-import answers: the setup of other agents on this computer. */
import { readLocal, removeLocal, writeLocal } from "../storage/local-storage.ts";

export type ImportKind =
  "mcp" | "skill" | "command" | "plugin" | "hook" | "instructions" | "rule_file" | "memory" | "setting";

export type ImportNote =
  | { code: "renamed" | "own_name" | "same_name"; name: string }
  | { code: "replaces"; value: string }
  | { code: "cwd"; folder: string }
  | { code: "edited" | "removed_here" | "plugin_taken" | "rule_files" | "rule_described" | "off" | "sign_in" | "extension" }
  | { code: "size"; kilobytes: number; limit: number }
  | { code: "rules"; rules: string[]; left_out: number };

/** The name something has in its app, and the one it has here. */
export interface Renamed { from: string; to: string }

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
  /** Not here, here already, something else is here in its place, or
   *  imported before and changed in the other app since. */
  state: "new" | "present" | "taken" | "update";
  target: string;
  /** What is called differently here: the item itself, or parts of a plugin. */
  renamed?: Renamed[];
  /** The app that has the same thing, listed before this one. */
  same_as: string;
  /** The folder of the project it is for; "" for every project. */
  folder: string;
  suggested: boolean;
}

export interface ImportScan {
  items: ImportItem[];
  unreadable: { app: string; app_label: string; path: string }[];
  /** What is there and has no counterpart here, counted. */
  left_out: { app: string; app_label: string; kind: ImportKind; count: number; reason: "hook_kind" | "plugin" | "rule" }[];
}

/** Why an item was not copied: a reason the page has words for, and what the server says. */
export interface ImportFailure {
  code?: "hook_secret" | "name_taken" | "folder_name" | "plugin_taken" | "link" | "style_first" | "memory_partly" | "gone";
  values?: Record<string, string>;
  error?: string;
}

export interface ImportOutcome {
  results: (ImportFailure & {
    id: string; kind?: ImportKind; name?: string;
    status: "added" | "updated" | "present" | "failed"; target?: string; renamed?: Renamed[];
  })[];
  /** The MCP servers it added or changed; the worker starts them afterwards. */
  servers: string[];
  /** Names the import for its undo; "" when it changed nothing. */
  run: string;
}

/** One item as the text it would bring; for an update with its difference to what is here. */
export interface ImportPreview {
  parts: { name: string; text: string; diff: string; cut: boolean; bytes?: number }[];
  more: number;
}

export type UndoStatus = "undone" | "kept" | "gone" | "failed";

export interface ImportRun {
  id: string;
  /** Seconds since the epoch. */
  at: number;
  undone_at: number | null;
  conversations: number;
  items: { id: string; app_label: string; kind: ImportKind; name: string; folder: string;
    status: "added" | "updated"; renamed?: Renamed[]; undo: UndoStatus | "" }[];
}

export interface UndoOutcome {
  run: string;
  results: { id: string; name: string; kind: ImportKind; status: UndoStatus; error?: string }[];
  conversations_deleted: number;
  conversations_kept: number;
}

export const IMPORT_KINDS: { id: ImportKind; en: string; zh: string }[] = [
  { id: "mcp", en: "MCP servers", zh: "MCP 服务器" },
  { id: "skill", en: "Skills", zh: "技能" },
  { id: "command", en: "Commands", zh: "命令" },
  { id: "plugin", en: "Plugins", zh: "插件" },
  { id: "hook", en: "Hooks", zh: "Hook" },
  { id: "instructions", en: "Instructions", zh: "指令" },
  { id: "rule_file", en: "Rule files", zh: "规则文件" },
  { id: "memory", en: "Memories", zh: "记忆" },
  { id: "setting", en: "Settings", zh: "设置" },
];

export interface ImportGroup {
  /** The app, or the folder of a project. */
  key: string;
  app: string;
  label: string;
  folder: string;
  items: ImportItem[];
}

/** The items by app in the order the server lists the apps, then those of each project's folder. */
export function byApp(items: ImportItem[]): ImportGroup[] {
  const groups = new Map<string, ImportGroup>();
  for (const item of items) {
    const key = item.folder || item.app;
    const label = item.folder ? item.folder.split(/[\\/]/).filter(Boolean).pop() ?? item.folder : item.app_label;
    const group = groups.get(key) ?? { key, app: item.app, label, folder: item.folder, items: [] };
    group.items.push(item);
    groups.set(key, group);
  }
  return [...groups.values()].sort((a, b) => Number(Boolean(a.folder)) - Number(Boolean(b.folder)));
}

const UNRECORDED_KEY = "openprogram.importUnrecorded";

/** Conversations an import brought whose second request failed: no import lists
 *  them for its undo yet. Kept in the browser, since a restarting Worker is the
 *  usual reason and the page is loaded again after it. */
export const unrecordedConversations = {
  read(): string[] {
    try {
      const ids: unknown = JSON.parse(readLocal(UNRECORDED_KEY) ?? "[]");
      return Array.isArray(ids) ? ids.filter((id): id is string => typeof id === "string") : [];
    } catch {
      return [];
    }
  },
  keep(ids: string[]): void {
    if (ids.length) writeLocal(UNRECORDED_KEY, JSON.stringify(ids));
    else removeLocal(UNRECORDED_KEY);
  },
};

/** None from an OpenProgram on another version of the answer. */
export function renamedOf(row: { renamed?: Renamed[] }): Renamed[] {
  return row.renamed ?? [];
}

/** Whether an item is ticked: as the person set it, else as suggested. */
export function isChosen(item: ImportItem, picks: Record<string, boolean>): boolean {
  return item.state !== "present" && (picks[item.id] ?? item.suggested);
}

/** Memories never take a secret along: they are read into every prompt. */
export function offersSecrets(item: ImportItem): boolean {
  return item.secrets.length > 0 && item.kind !== "memory" && item.state !== "present";
}
