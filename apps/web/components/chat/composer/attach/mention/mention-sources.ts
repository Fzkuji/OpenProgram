/**
 * What an `@` in the composer can name besides files: the conversation's web pages,
 * the other applications' windows shown in tabs, running apps, and rich context
 * mentions (`@symbol`, `@diff` / `@staged` / `@git`, `@agent`). Each pick is
 * written into the draft so the model receives exact references rather than
 * guessing. Plain TypeScript so tests load it without a DOM.
 */

export interface FileMention { kind?: "file"; path: string; is_dir: boolean }
export interface TabMention { kind: "tab"; tabId: string; title: string; url: string; faviconUrl?: string }
export interface AppMention { kind: "app"; name: string; bundle_id: string; icon: string }
/** Another application's window shown in a tab: naming it hands that exact
 *  window to the Agent, which operates it on the `app` target by its `window_id`. */
export interface WindowMention { kind: "window"; tabId: string; app: string; title: string; windowId: number }
/** Category prefix shortcut shown in the `@` picker; picking inserts the prefix
 *  (`@symbol:`, `@git:`, `@agent:`) and keeps the menu open in that category. */
export interface CategoryMention {
  kind: "category";
  category: "symbol" | "git" | "agent";
  prefix: string;
  label: string;
  labelZh: string;
  glyph: "code-square" | "git-branch" | "stars";
}
export interface SymbolMention {
  kind: "symbol";
  name: string;
  qualname: string;
  symbolKind: string;
  file: string;
  line: number;
  end_line: number;
  signature: string;
}
export interface GitMention {
  kind: "git";
  ref: string;
  token: string;
  label: string;
  labelZh?: string;
  description: string;
  descriptionZh?: string;
  gitKind: "diff" | "staged" | "log" | "ref";
}
export interface AgentMention {
  kind: "agent";
  id: string;
  name: string;
  description: string;
  builtin: boolean;
  readOnly: boolean;
  source: "builtin" | "user" | "markdown";
}

export type Mention =
  | FileMention
  | TabMention
  | AppMention
  | WindowMention
  | CategoryMention
  | SymbolMention
  | GitMention
  | AgentMention;

export type MentionMode =
  | { mode: "default"; query: string }
  | { mode: "symbol"; query: string }
  | { mode: "git"; query: string }
  | { mode: "agent"; query: string };

/** A web page this conversation uses, as its Resources list shows it. */
export interface MentionPage { id: string; title: string; url: string; faviconUrl?: string }

export interface MentionSources {
  /** The conversation's web pages, every one Resources lists. */
  pages: () => Promise<readonly MentionPage[]>;
  tabs: () => readonly { id: string; kind: string; title?: string; url?: string; faviconUrl?: string;
    nativeWindowId?: number; nativeWindowApp?: string }[];
  /** The running apps, read once per `mention` (one @ being typed). */
  apps: (mention: string) => Promise<readonly { name: string; bundle_id: string; icon: string }[]>;
}

export const GROUP_LIMIT = 5;

function host(url: string): string {
  try { return new URL(url).host; } catch { return url; }
}

/** A path-like partial is a file search, so tabs, apps, and category shortcuts stay out of it. */
function wantsOthers(partial: string): boolean {
  return !/[/\\]/.test(partial);
}

/** Parse the `@partial` token into a category search mode or default file mode. */
export function parseMentionMode(partial: string): MentionMode {
  const symMatch = /^(?:symbol|sym):(.*)$/i.exec(partial);
  if (symMatch) return { mode: "symbol", query: symMatch[1] ?? "" };
  const gitMatch = /^git:(.*)$/i.exec(partial);
  if (gitMatch) return { mode: "git", query: gitMatch[1] ?? "" };
  const agentMatch = /^agent:(.*)$/i.exec(partial);
  if (agentMatch) return { mode: "agent", query: agentMatch[1] ?? "" };
  return { mode: "default", query: partial };
}

interface ContextShortcutEntry {
  aliases: readonly string[];
  item: CategoryMention | GitMention;
}

const CONTEXT_SHORTCUTS: readonly ContextShortcutEntry[] = [
  {
    aliases: ["symbol", "sym"],
    item: { kind: "category", category: "symbol", prefix: "@symbol:", label: "Symbols", labelZh: "代码符号", glyph: "code-square" },
  },
  {
    aliases: ["diff", "git"],
    item: { kind: "git", ref: "diff", token: "@diff", label: "Working diff", labelZh: "未提交变更", description: "", gitKind: "diff" },
  },
  {
    aliases: ["staged", "git"],
    item: { kind: "git", ref: "staged", token: "@staged", label: "Staged diff", labelZh: "已暂存变更", description: "", gitKind: "staged" },
  },
  {
    aliases: ["git", "log"],
    item: { kind: "category", category: "git", prefix: "@git:", label: "Git ref / log", labelZh: "Git 引用与提交", glyph: "git-branch" },
  },
  {
    aliases: ["agent"],
    item: { kind: "category", category: "agent", prefix: "@agent:", label: "Agents", labelZh: "Agent 专家", glyph: "stars" },
  },
];

/** Match built-in rich context shortcuts (`@symbol:`, `@diff`, `@staged`, `@git:`, `@agent:`).
 *  Shown on bare `@` or when `partial` (2+ chars, no slash) prefix-matches a trigger alias so
 *  ordinary 1-letter file lookups like `@a` stay uncluttered. */
export function matchContextShortcuts(partial: string): Array<CategoryMention | GitMention> {
  if (!wantsOthers(partial)) return [];
  const q = partial.trim().toLowerCase();
  if (!q) return CONTEXT_SHORTCUTS.map((entry) => entry.item);
  if (q.length < 2) return [];
  return CONTEXT_SHORTCUTS
    .filter((entry) => entry.aliases.some((alias) => alias.startsWith(q)))
    .map((entry) => entry.item);
}

/** The conversation's own pages, all of them: other conversations' pages
 *  are not this one's to name. */
export function matchTabs(pages: readonly MentionPage[], partial: string): TabMention[] {
  if (!wantsOthers(partial)) return [];
  const q = partial.toLowerCase();
  return pages
    .filter((page) => !!page.url)
    .map((page) => ({ kind: "tab" as const, tabId: page.id, title: (page.title || host(page.url)).trim(), url: page.url, faviconUrl: page.faviconUrl }))
    .filter((tab) => !q || tab.title.toLowerCase().includes(q) || tab.url.toLowerCase().includes(q));
}

export function matchWindows(tabs: ReturnType<MentionSources["tabs"]>, partial: string): WindowMention[] {
  if (!wantsOthers(partial)) return [];
  const q = partial.toLowerCase();
  return tabs
    .filter((tab) => tab.kind === "window" && Number.isInteger(tab.nativeWindowId))
    .map((tab) => ({ kind: "window" as const, tabId: tab.id, app: (tab.nativeWindowApp || "").trim(),
      title: (tab.title || tab.nativeWindowApp || "").trim(), windowId: tab.nativeWindowId! }))
    .filter((item) => !q || item.title.toLowerCase().includes(q) || item.app.toLowerCase().includes(q))
    .slice(0, GROUP_LIMIT);
}

export function matchApps(apps: Awaited<ReturnType<MentionSources["apps"]>>, partial: string): AppMention[] {
  if (!wantsOthers(partial)) return [];
  const q = partial.toLowerCase();
  return apps
    .filter((app) => app.bundle_id && (!q || app.name.toLowerCase().includes(q) || app.bundle_id.toLowerCase().includes(q)))
    .map((app) => ({ kind: "app" as const, name: app.name, bundle_id: app.bundle_id, icon: app.icon }))
    .slice(0, GROUP_LIMIT);
}

/** Whether picking `item` opens a nested prefix/directory rather than closing the mention. */
export function isPrefixMention(item: Mention): boolean {
  return item.kind === "category";
}

/** The text that replaces `@partial` in the draft. File and rich mentions keep
 *  their `@`: `@path` is expanded to a path reference at submit, while
 *  `@symbol:`, `@diff`, `@staged`, `@git:`, and `@agent:` are resolved safely
 *  by the backend turn runtime. */
export function mentionInsert(item: Mention): string {
  if (item.kind === "category") return item.prefix;
  if (item.kind === "symbol") {
    const spec = `symbol:${item.file}#${item.qualname}`;
    return /\s/.test(spec) ? `@"${spec}" ` : `@${spec} `;
  }
  if (item.kind === "git") return `${item.token} `;
  if (item.kind === "agent") {
    return /\s/.test(item.id) ? `@"agent:${item.id}" ` : `@agent:${item.id} `;
  }
  if (item.kind === "tab") return `[${item.title.replace(/[[\]]/g, "")}](${item.url}) `;
  if (item.kind === "app") return `${item.name} (${item.bundle_id}) `;
  if (item.kind === "window") {
    // The window is operated through computer_use's `window` type, naming the
    // application and the exact window ID on `title`.
    const title = item.title && item.title !== item.app ? ` "${item.title.replace(/"/g, "'")}"` : "";
    const app = item.app ? `, app=${JSON.stringify(item.app)}` : "";
    return `${item.app || "app"} window${title} (type="window"${app}, title="${item.windowId}") `;
  }
  // A path with whitespace is quoted so it stays one token; a folder
  // leaves the quote open for the rest of the path.
  if (/\s/.test(item.path)) return item.is_dir ? `@"${item.path}/` : `@"${item.path}" `;
  return item.is_dir ? `@${item.path}/` : `@${item.path} `;
}

export function mentionKey(item: Mention): string {
  if (item.kind === "category") return `category:${item.category}`;
  if (item.kind === "symbol") return `symbol:${item.file}:${item.qualname}:${item.line}`;
  if (item.kind === "git") return `git:${item.token}`;
  if (item.kind === "agent") return `agent:${item.id}`;
  if (item.kind === "tab") return `tab:${item.tabId}`;
  if (item.kind === "app") return `app:${item.bundle_id}`;
  if (item.kind === "window") return `window:${item.windowId}`;
  return `file:${item.path}`;
}

export function mentionHost(url: string): string {
  return host(url);
}
