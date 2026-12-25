/** The setting `hooks`: commands, web addresses and prompts that run at an event of a conversation. */

export interface HookEntry {
  type?: "command" | "http" | "prompt";
  command?: string;
  args?: string[];
  url?: string;
  headers?: Record<string, string>;
  prompt?: string;
  matcher?: string;
  if?: string;
  shell?: "bash" | "powershell";
  cwd?: string;
  timeout?: number;
  async?: boolean;
  enabled?: boolean;
  fail_closed?: boolean;
  /** The event of Cursor a command brought over from there was written for. */
  cursor_event?: string;
  [key: string]: unknown;
}

export type Hooks = Record<string, HookEntry[]>;

export interface HookEvent {
  id: string;
  /** Claude Code's name for it, which documentation of hooks uses. */
  claude: string;
  en: string;
  zh: string;
  /** Whether it is about a tool, so that it can name tools. */
  tool?: boolean;
  /** Whether an answer is read: a command there can refuse, or tell the agent something. */
  answers?: boolean;
  /** Whether a refusal has the agent go on. A hook that gave no answer never does that, so `fail_closed` has no effect. */
  resumes?: boolean;
}

export const HOOK_EVENTS: HookEvent[] = [
  { id: "tool.before", claude: "PreToolUse", en: "Before a tool runs", zh: "工具运行前", tool: true, answers: true },
  { id: "tool.finished", claude: "PostToolUse", en: "After a tool ran", zh: "工具运行后", tool: true, answers: true },
  { id: "tool.finished_with_error", claude: "PostToolUseFailure", en: "After a tool failed", zh: "工具运行失败后", tool: true, answers: true },
  { id: "turn.before", claude: "UserPromptSubmit", en: "Before a message is answered", zh: "消息得到回答前", answers: true },
  { id: "turn.stop", claude: "Stop", en: "When a reply ends", zh: "回复结束时", answers: true, resumes: true },
  { id: "turn.failed", claude: "StopFailure", en: "When a reply fails", zh: "回复失败时" },
  { id: "session.context", claude: "SessionStart", en: "When a conversation starts", zh: "对话开始时", answers: true },
  { id: "subagent.start", claude: "SubagentStart", en: "Before a subagent starts", zh: "子 Agent 启动前", answers: true },
  { id: "subagent.stop", claude: "SubagentStop", en: "When a subagent ends", zh: "子 Agent 结束时" },
  { id: "context.pre_compact", claude: "PreCompact", en: "Before the conversation is compacted", zh: "对话压缩前", answers: true },
  { id: "context.compacted", claude: "PostCompact", en: "After the conversation was compacted", zh: "对话压缩后" },
  { id: "notification.emit", claude: "Notification", en: "When you are asked something", zh: "需要你回应时" },
];

export function hookEvent(id: string): HookEvent {
  return HOOK_EVENTS.find((event) => event.id === id) ?? { id, claude: "", en: id, zh: id };
}

export function hookKind(entry: HookEntry): "command" | "http" | "prompt" {
  return entry.type === "http" || entry.type === "prompt" ? entry.type : "command";
}

/** What an entry runs, in one line. */
export function hookText(entry: HookEntry): string {
  const kind = hookKind(entry);
  if (kind === "http") return entry.url ?? "";
  if (kind === "prompt") return entry.prompt ?? "";
  return [entry.command ?? "", ...(entry.args ?? [])].join(" ");
}

export function asHooks(value: unknown): Hooks {
  if (!value || typeof value !== "object" || Array.isArray(value)) return {};
  return Object.fromEntries(Object.entries(value as Hooks).filter(([, listed]) => Array.isArray(listed)));
}

const same = (a: HookEntry, b: HookEntry) => JSON.stringify(a) === JSON.stringify(b);

/**
 * `hooks` with `before` replaced by `after`, added when there is no `before` and
 * removed when there is no `after`. The entry is looked for by its content: another
 * window may have changed the list since it was shown. Null when it is no longer there.
 */
export function changedHooks(
  hooks: Hooks, before: { event: string; entry: HookEntry } | null, after: { event: string; entry: HookEntry } | null,
): Hooks | null {
  const next: Hooks = Object.fromEntries(Object.entries(hooks).map(([event, listed]) => [event, [...listed]]));
  let at = -1;
  if (before) {
    at = (next[before.event] ?? []).findIndex((entry) => same(entry, before.entry));
    if (at < 0) return null;
    next[before.event].splice(at, 1);
  }
  if (after) {
    const listed = (next[after.event] ??= []);
    if (before && before.event === after.event) listed.splice(at, 0, after.entry);
    else listed.push(after.entry);
  }
  return Object.fromEntries(Object.entries(next).filter(([, listed]) => listed.length));
}
