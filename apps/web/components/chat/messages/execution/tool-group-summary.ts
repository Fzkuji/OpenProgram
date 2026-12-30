/**
 * The one-line header of a folded run of tool calls ("Ran a command,
 * created pill-shadow.html" +16 −0). Built purely from the structured tool
 * blocks already in the transcript; no model call. Design:
 * docs/reference/design/ui/chat/tool-group-summary.html.
 */
import type { AssistantBlock, TurnFileSummary } from "../../../../lib/chat/transcript/model/rows.ts";
import { SPAWNING_TOOL_NAMES } from "../../../../lib/chat/transcript/owned-children.ts";
import { isTaskTool } from "../../../../lib/chat/transcript/task-blocks.ts";
import { isAgentLive } from "../../../../lib/chat/transcript/model/row-status.ts";
import { callWords, headingOf, type CallWords } from "../../../../lib/chat/transcript/model/call-state.ts";
import { parseToolArgs, presentTool, unwrapToolSearch } from "./tool-presentation.ts";
import { GUI_TOOL_NAMES, isGuiToolCall } from "./gui-tool-view.ts";
import { USER_BROWSERS } from "../../../../lib/computer-use/browsers.ts";
import { callStep, callTarget, machineLabel } from "../../../../lib/computer-use/computer-use-call.ts";
import { plainPast, plainPresent } from "../../../../lib/interface-view/plain-words.ts";

type Text = (en: string, zh: string) => string;
type Args = Record<string, unknown>;

/** spawn 类工具：在摘要里算"子代理"，不算普通函数调用。
 * `agent` 生新分支；`send_message` 虽不再 spawn，但它仍触发目标分支跑
 * 一轮、仍在 caller 轮上落 attach 指针卡（runner 的 attach 路径），所以
 * 摘要里同样按"子代理活动"计。 */
export { SPAWNING_TOOL_NAMES };

export interface ToolGroupSummary {
  /** Full sentence; the row truncates it and the hover tip shows it whole. */
  label: string;
  /** Calls in the group that failed. */
  failed: number;
  /** Badge counts; both null when the group changed no file or a count is unknown. */
  added: number | null;
  removed: number | null;
}

export interface ToolGroupOptions {
  text: Text;
  /** The group is the live tail of a streaming turn. */
  active?: boolean;
  /** Labels of sub-agents this group spawned. */
  spawnNames?: string[];
  /** Their statuses, in the same order (running / completed / errored / …). */
  spawnStates?: string[];
  /** Their branch heads, in the same order: a message to one is the same agent. */
  spawnHeads?: (string | undefined)[];
  /** The conversation the group belongs to: a message to another one goes
   *  to a peer conversation, not a sub-agent. */
  sessionId?: string;
  /** The turn's authoritative file summary, once the turn settled. */
  turnFiles?: TurnFileSummary;
  /** Every block of the turn, in order; lets a group see earlier groups. */
  turnBlocks?: AssistantBlock[];
  /** The simple view: ordinary words, and no line counts. */
  plain?: boolean;
}

/** Above this many lines on either side the edit diff falls back to plain line counts. */
export const LINE_DIFF_CAP = 2000;

type Kind =
  | "command" | "create" | "edit" | "delete" | "read" | "list" | "search"
  | "toolsearch" | "websearch" | "fetch" | "browser" | "agent" | "wait_agents" | "peer" | "message"
  | "imagegen" | "imageanalyze" | "translate" | "todo" | "ask" | "memory"
  | "program" | "skill" | "gui" | "computer" | "other";

interface Bucket {
  kind: Kind;
  first: number;
  calls: number;
  /** Distinct named targets (paths, URLs, program names, tool names). */
  targets: Set<string>;
  /** Calls with no usable target. */
  anonymous: number;
  /** The computer kind's named targets that are not an application: a screen, a browser, a machine. */
  notApps?: Set<string>;
  /** Target of the call in progress, "" when it has none. */
  running?: string;
}

interface FileOp { kind: "create" | "edit" | "delete"; path: string }

const COMMAND = new Set(["bash", "terminal_use", "write_stdin", "execute_code"]);
const SEARCH = new Set(["grep", "glob", "semble_search", "semble_find_related",
  "lsp_definition", "lsp_references", "lsp_diagnostics"]);
const BROWSER = new Set(["web_use", "playwright_browser", "browser_use"]);
const AGENT = new Set([...SPAWNING_TOOL_NAMES, "mixture_of_agents"]);
const FILE_WRITERS = new Set(["write", "edit", "apply_patch"]);

function str(v: unknown): string | undefined {
  return typeof v === "string" && v.trim() ? v.trim() : undefined;
}

function pick(args: Args, ...keys: string[]): string | undefined {
  for (const key of keys) {
    const v = str(args[key]);
    if (v) return v;
  }
  return undefined;
}

function filePath(args: Args): string | undefined {
  return pick(args, "file_path", "path", "filename", "file", "notebook_path");
}

export function basename(path: string): string {
  const trimmed = path.replace(/[\\/]+$/, "");
  const position = Math.max(trimmed.lastIndexOf("/"), trimmed.lastIndexOf("\\"));
  return position >= 0 ? trimmed.slice(position + 1) : trimmed;
}

function host(url: string): string {
  try {
    return new URL(url).host || url;
  } catch {
    return url.length > 40 ? url.slice(0, 40) + "…" : url;
  }
}

function quote(pattern: string): string {
  const flat = pattern.replace(/\s+/g, " ");
  return `"${flat.length > 24 ? flat.slice(0, 24) + "…" : flat}"`;
}

/** Number of lines in a text, ignoring one trailing newline. */
export function countLines(s: string): number {
  if (!s) return 0;
  const normalized = s.replace(/\r\n/g, "\n");
  const n = normalized.split("\n").length;
  return normalized.endsWith("\n") ? n - 1 : n;
}

function splitLines(s: string): string[] {
  if (!s) return [];
  const normalized = s.replace(/\r\n/g, "\n");
  const lines = normalized.split("\n");
  if (normalized.endsWith("\n")) lines.pop();
  return lines;
}

/** Lines added and removed going from `before` to `after` (LCS line diff).
 *  Beyond LINE_DIFF_CAP lines on either side it returns the plain counts. */
export function lineDiff(before: string, after: string): { added: number; removed: number } {
  let a = splitLines(before);
  let b = splitLines(after);
  let start = 0;
  while (start < a.length && start < b.length && a[start] === b[start]) start++;
  let endA = a.length;
  let endB = b.length;
  while (endA > start && endB > start && a[endA - 1] === b[endB - 1]) { endA--; endB--; }
  a = a.slice(start, endA);
  b = b.slice(start, endB);
  if (a.length === 0 || b.length === 0) return { added: b.length, removed: a.length };
  if (a.length > LINE_DIFF_CAP || b.length > LINE_DIFF_CAP) {
    return { added: b.length, removed: a.length };
  }
  let prev = new Uint16Array(b.length + 1);
  let row = new Uint16Array(b.length + 1);
  for (let i = 1; i <= a.length; i++) {
    for (let j = 1; j <= b.length; j++) {
      row[j] = a[i - 1] === b[j - 1] ? prev[j - 1] + 1 : Math.max(prev[j], row[j - 1]);
    }
    [prev, row] = [row, prev];
  }
  const common = prev[b.length];
  return { added: b.length - common, removed: a.length - common };
}

interface PatchSection { op: "add" | "update" | "delete"; path: string; added: number; removed: number }

/** Sections of an apply_patch envelope, with their +/- line counts. */
export function parsePatch(patch: string): PatchSection[] {
  const sections: PatchSection[] = [];
  let cur: PatchSection | null = null;
  for (const line of patch.split("\n")) {
    const header = /^\*\*\* (Add|Update|Delete) File: (.+)$/.exec(line);
    if (header) {
      cur = { op: header[1].toLowerCase() as PatchSection["op"], path: header[2].trim(), added: 0, removed: 0 };
      sections.push(cur);
      continue;
    }
    if (!cur || line.startsWith("***")) continue;
    if (cur.op === "add") cur.added++;
    else if (cur.op === "update") {
      if (line.startsWith("+")) cur.added++;
      else if (line.startsWith("-")) cur.removed++;
    }
  }
  return sections;
}

/** What a call says by itself, read once for as long as its block stands: a
 *  reply is summarised again with every step, and its finished calls are the
 *  same objects each time. */
interface CallFacts {
  /** Unwrapped tool name (resolving `tool_search(call=...)` proxies). */
  tool: string;
  args: Args;
  /** Sections of an apply_patch call. */
  patch: PatchSection[];
  /** Files it names. */
  paths: string[];
  /** Lines one edit call changed; null when the call does not say. */
  edited?: { added: number; removed: number } | null;
}

const readCalls = new WeakMap<AssistantBlock, CallFacts>();

function callFacts(b: AssistantBlock): CallFacts {
  let facts = readCalls.get(b);
  if (!facts) {
    const unwrapped = unwrapToolSearch(b.tool || "", parseToolArgs(b.input));
    const tool = unwrapped.name;
    const args = unwrapped.args;
    const patch = tool === "apply_patch" ? parsePatch(pick(args, "patch", "input") ?? "") : [];
    const path = tool === "apply_patch" ? undefined : filePath(args);
    facts = { tool, args, patch, paths: path ? [path] : patch.map((s) => s.path) };
    readCalls.set(b, facts);
  }
  return facts;
}

function editCounts(b: AssistantBlock, facts: CallFacts): { added: number; removed: number } | null {
  if (facts.edited !== undefined) return facts.edited;
  const { old_string: oldText, new_string: newText } = facts.args;
  if (typeof oldText !== "string" || typeof newText !== "string") return facts.edited = null;
  const times = Number(/\((\d+) replacements?\)/.exec(b.result || "")?.[1] ?? 1) || 1;
  const d = lineDiff(oldText, newText);
  return facts.edited = { added: d.added * times, removed: d.removed * times };
}

/** Which calls of a turn that run or ran name each file, in order. */
interface TurnCalls { order: Map<AssistantBlock, number>; naming: Map<string, AssistantBlock[]> }

const readTurns = new WeakMap<readonly AssistantBlock[], TurnCalls>();

function turnCalls(turn: readonly AssistantBlock[]): TurnCalls {
  let calls = readTurns.get(turn);
  if (!calls) {
    calls = { order: new Map(turn.map((b, at) => [b, at])), naming: new Map() };
    for (const b of turn) {
      if (b.type !== "tool" || callWords(b).heading) continue;
      for (const path of new Set(callFacts(b).paths)) {
        const named = calls.naming.get(path);
        if (named) named.push(b);
        else calls.naming.set(path, [b]);
      }
    }
    readTurns.set(turn, calls);
  }
  return calls;
}

function kindOf(tool: string, text: Text, args: Args = {}): Kind {
  if (tool === "tool_search") return "toolsearch";
  if (tool === "wait_agents") return "wait_agents";
  if (tool === "context_manage") return "memory";
  if (tool === "chat_send") return "message";
  if (COMMAND.has(tool)) return "command";
  if (tool === "read" || tool === "pdf") return "read";
  if (tool === "list") return "list";
  if (SEARCH.has(tool)) return "search";
  if (tool === "web_search") return "websearch";
  if (tool === "web_fetch") return "fetch";
  if (BROWSER.has(tool)) return "browser";
  if (tool === "computer_use") {
    // OpenProgram's own browser on this computer reads as "the browser"; every other target by its name.
    const call = callTarget(args);
    return call.family === "browser" && !call.browser && !call.machine ? "browser" : "computer";
  }
  // browser_use is checked above: "operated the browser" says more than "GUI call".
  if (GUI_TOOL_NAMES.has(tool)) return isGuiToolCall(tool, args) ? "gui" : "computer";
  if (AGENT.has(tool)) return "agent";
  if (tool === "image_generate") return "imagegen";
  if (tool === "image_analyze") return "imageanalyze";
  if (tool === "translate_document") return "translate";
  // Calls stored before tasks existed; task_start / task_step never reach here.
  if (tool.startsWith("todo_")) return "todo";
  if (tool === "ask_user_question" || tool === "request_secure_input") return "ask";
  if (tool.startsWith("memory_")) return "memory";
  if (tool === "program") return "program";
  if (tool === "skill") return "skill";
  // Keep in step with the timeline rows for anything else.
  const tone = presentTool(tool, undefined, text).tone;
  if (tone === "shell") return "command";
  if (tone === "search") return "search";
  return "other";
}

function turnFileOp(turnFiles: TurnFileSummary | undefined, path: string): string | undefined {
  return turnFiles?.files.find((f) => f.path === path)?.op;
}

/** Whether a write creates its file: nothing earlier in the turn touched the
 *  path, and the settled turn summary (when present) agrees. */
function writeCreates(path: string, b: AssistantBlock, turn: readonly AssistantBlock[], turnFiles?: TurnFileSummary): boolean {
  const op = turnFileOp(turnFiles, path);
  if (op && op !== "create") return false;
  const { order, naming } = turnCalls(turn);
  const at = order.get(b);
  const first = naming.get(path)?.[0];
  return at === undefined || !first || order.get(first)! >= at;
}

function fileOps(b: AssistantBlock, turn: readonly AssistantBlock[], turnFiles?: TurnFileSummary): FileOp[] {
  const { tool, patch, paths } = callFacts(b);
  if (tool === "apply_patch") {
    return patch.map((s) => ({
      kind: s.op === "add" ? "create" : s.op === "delete" ? "delete" : "edit",
      path: s.path,
    }));
  }
  const path = paths[0] ?? "";
  if (tool === "write" && path && writeCreates(path, b, turn, turnFiles)) return [{ kind: "create", path }];
  return [{ kind: "edit", path }];
}

/** +/- for one finished writer call; null when it cannot be known from the call. */
function callStats(b: AssistantBlock, turn: readonly AssistantBlock[], turnFiles?: TurnFileSummary):
  Map<string, { added: number; removed: number } | null> {
  const facts = callFacts(b);
  if (facts.tool === "apply_patch") {
    return new Map(facts.patch.map((s) => [s.path, s.op === "delete" ? null : { added: s.added, removed: s.removed }]));
  }
  const path = facts.paths[0] ?? "";
  if (facts.tool === "edit") return new Map([[path, editCounts(b, facts)]]);
  // write
  const { content } = facts.args;
  return new Map([[path, typeof content === "string" && path && writeCreates(path, b, turn, turnFiles)
    ? { added: countLines(content), removed: 0 }
    : null]]);
}

function badge(
  group: AssistantBlock[],
  turn: AssistantBlock[],
  turnFiles?: TurnFileSummary,
): { added: number | null; removed: number | null } {
  const none = { added: null, removed: null };
  const groupSet = new Set(group);
  const writers = group.filter((b) => b.type === "tool" && FILE_WRITERS.has(callFacts(b).tool) && b.state === "done");
  if (writers.length === 0) return none;
  // Per path: the settled turn summary when every write to it is in this
  // group, otherwise the sum of what each call says.
  const perPath = new Map<string, { added: number; removed: number } | null>();
  const authoritative = new Set<string>();
  for (const b of writers) {
    for (const [path, stats] of callStats(b, turn, turnFiles)) {
      if (authoritative.has(path)) continue;
      const row = path ? turnFiles?.files.find((f) => f.path === path) : undefined;
      const onlyHere = row && (turnCalls(turn).naming.get(path) ?? [])
        .every((t) => groupSet.has(t) || !FILE_WRITERS.has(callFacts(t).tool));
      if (row && onlyHere && row.added !== null && row.removed !== null) {
        perPath.set(path, { added: row.added, removed: row.removed });
        authoritative.add(path);
        continue;
      }
      const prev = perPath.get(path);
      if (prev === null) continue;
      perPath.set(path, stats && prev !== undefined
        ? { added: prev.added + stats.added, removed: prev.removed + stats.removed }
        : stats);
    }
  }
  let added = 0;
  let removed = 0;
  for (const stats of perPath.values()) {
    if (!stats) return none;
    added += stats.added;
    removed += stats.removed;
  }
  return { added, removed };
}

function bucketCount(bucket: Bucket): number {
  return bucket.targets.size + bucket.anonymous;
}

function single(bucket: Bucket): string | undefined {
  return bucket.anonymous === 0 && bucket.targets.size === 1 ? [...bucket.targets][0] : undefined;
}

/** A tool's name as words: an MCP tool's ``mcp__server__tool`` is its
 *  tool ("update plan"), with its server before a one-word tool
 *  ("Claude Browser batch" rather than "batch"). */
export function toolWords(name: string): string {
  const words = (part: string) => part.replace(/[_-]+/g, " ").trim();
  const mcp = /^mcp__(.+?)__(.+)$/.exec(name);
  if (!mcp) return name.includes("__") ? words(name) : name;
  const tool = words(mcp[2]);
  return tool.includes(" ") ? tool : `${words(mcp[1])} ${tool}`;
}

function display(kind: Kind, target: string): string {
  if (kind === "other") return toolWords(target);
  if (kind === "fetch") return host(target);
  if (kind === "search") return quote(target);
  if (kind === "create" || kind === "edit" || kind === "delete" || kind === "read" || kind === "translate") return basename(target);
  return target;
}

function pastPhrase(bucket: Bucket, text: Text, plain = false): string {
  const n = bucketCount(bucket);
  const calls = bucket.calls;
  const one = single(bucket);
  const named = one !== undefined ? display(bucket.kind, one) : undefined;
  const words = plain && plainPast({ kind: bucket.kind, calls, count: n, named }, text);
  if (words) return words;
  switch (bucket.kind) {
    case "command":
      return calls === 1 ? text("ran a command", "运行了 1 条命令") : text(`ran ${calls} commands`, `运行了 ${calls} 条命令`);
    case "create":
      return named ? text(`created ${named}`, `创建了 ${named}`) : text(`created ${n} files`, `创建了 ${n} 个文件`);
    case "edit":
      return named ? text(`edited ${named}`, `修改了 ${named}`)
        : n === 1 ? text("edited a file", "修改了 1 个文件") : text(`edited ${n} files`, `修改了 ${n} 个文件`);
    case "delete":
      return named ? text(`deleted ${named}`, `删除了 ${named}`) : text(`deleted ${n} files`, `删除了 ${n} 个文件`);
    case "read":
      return named ? text(`read ${named}`, `读取了 ${named}`)
        : n === 1 ? text("read a file", "读取了 1 个文件") : text(`read ${n} files`, `读取了 ${n} 个文件`);
    case "list":
      return calls === 1 ? text("listed a folder", "列出了 1 个目录") : text(`listed ${calls} folders`, `列出了 ${calls} 个目录`);
    case "search":
      return calls === 1 && named ? text(`searched for ${named}`, `搜索了${named}`)
        : calls === 1 ? text("ran a search", "搜索了 1 次") : text(`ran ${calls} searches`, `搜索了 ${calls} 次`);
    case "toolsearch":
      return calls === 1 ? text("loaded tools", "加载了工具") : text(`loaded tools ${calls} times`, `加载了 ${calls} 次工具`);
    case "websearch":
      return calls === 1 ? text("searched the web", "搜索了网页") : text(`searched the web ${calls} times`, `搜索了 ${calls} 次网页`);
    case "fetch":
      return named ? text(`fetched ${named}`, `抓取了 ${named}`)
        : n === 1 ? text("fetched a page", "抓取了 1 个网页") : text(`fetched ${n} pages`, `抓取了 ${n} 个网页`);
    case "browser":
      return text("operated the browser", "操作了浏览器");
    case "gui":
      return calls === 1 ? text("ran a GUI call", "执行了 1 次 GUI 调用") : text(`ran ${calls} GUI calls`, `执行了 ${calls} 次 GUI 调用`);
    case "computer": {
      if (named) return text(`operated ${named}`, `操作了 ${named}`);
      const size = bucket.targets.size;
      if (size > 1 && !bucket.notApps?.size) return text(`operated ${size} apps`, `操作了 ${size} 个应用`);
      // Several targets of which some are not applications: name them, as "used a and b" does.
      const [a, b] = [...bucket.targets];
      if (size === 2) return text(`operated ${a} and ${b}`, `操作了 ${a} 和 ${b}`);
      if (size > 2) return text(`operated ${a} and ${size - 1} more`, `操作了 ${a} 等 ${size} 项`);
      return text("operated an app", "操作了应用");
    }
    case "agent":
      return named ? text(`ran sub-agent ${named}`, `运行了子 Agent ${named}`)
        : n === 1 ? text("ran a sub-agent", "运行了 1 个子 Agent") : text(`ran ${n} sub-agents`, `运行了 ${n} 个子 Agent`);
    case "wait_agents":
      return text("waited for agents", "等待了子 Agent");
    case "peer":
      return n === 1 ? text("messaged another conversation", "给另一个对话发了消息")
        : text(`messaged ${n} conversations`, `给 ${n} 个对话发了消息`);
    case "message":
      return calls === 1 ? text("sent a message", "发送了 1 条消息") : text(`sent ${calls} messages`, `发送了 ${calls} 条消息`);
    case "imagegen":
      return calls === 1 ? text("generated an image", "生成了 1 张图片") : text(`generated ${calls} images`, `生成了 ${calls} 张图片`);
    case "imageanalyze":
      return calls === 1 ? text("analyzed an image", "分析了 1 张图片") : text(`analyzed ${calls} images`, `分析了 ${calls} 张图片`);
    case "translate":
      return named ? text(`translated ${named}`, `翻译了 ${named}`)
        : n === 1 ? text("translated a document", "翻译了 1 个文档") : text(`translated ${n} documents`, `翻译了 ${n} 个文档`);
    case "todo":
      return text("updated todos", "更新了待办");
    case "ask":
      return calls === 1 ? text("asked a question", "提了 1 个问题") : text(`asked ${calls} questions`, `提了 ${calls} 个问题`);
    case "memory":
      return text("accessed memory", "读写了记忆");
    case "program":
      return named ? text(`ran program ${named}`, `运行了程序 ${named}`)
        : n === 1 ? text("ran a program", "运行了 1 个程序") : text(`ran ${n} programs`, `运行了 ${n} 个程序`);
    case "skill":
      return named ? text(`used skill ${named}`, `使用了技能 ${named}`)
        : n === 1 ? text("used a skill", "使用了 1 个技能") : text(`used ${n} skills`, `使用了 ${n} 个技能`);
    case "other":
      if (named) return calls === 1 ? text(`used ${named}`, `使用了 ${named}`) : text(`used ${named} ${calls} times`, `使用了 ${named} ${calls} 次`);
      if (bucket.anonymous === 0 && bucket.targets.size === 2) {
        const [a, b] = [...bucket.targets];
        return text(`used ${a} and ${b}`, `使用了 ${a} 和 ${b}`);
      }
      return n === 1 ? text("used a tool", "使用了 1 个工具") : text(`used ${n} tools`, `使用了 ${n} 个工具`);
  }
}

function presentPhrase(bucket: Bucket, text: Text, plain = false): string {
  const t = bucket.running ? display(bucket.kind, bucket.running) : "";
  const words = plain && plainPresent({ kind: bucket.kind, named: t }, text);
  if (words) return words;
  switch (bucket.kind) {
    case "command": return text("running a command", "正在运行命令");
    case "create": return t ? text(`creating ${t}`, `正在创建 ${t}`) : text("creating a file", "正在创建文件");
    case "edit": return t ? text(`editing ${t}`, `正在修改 ${t}`) : text("editing a file", "正在修改文件");
    case "delete": return t ? text(`deleting ${t}`, `正在删除 ${t}`) : text("deleting a file", "正在删除文件");
    case "read": return t ? text(`reading ${t}`, `正在读取 ${t}`) : text("reading a file", "正在读取文件");
    case "list": return text("listing a folder", "正在列出目录");
    case "search": return t ? text(`searching for ${t}`, `正在搜索${t}`) : text("searching", "正在搜索");
    case "toolsearch": return text("loading tools", "正在加载工具");
    case "websearch": return text("searching the web", "正在搜索网页");
    case "fetch": return t ? text(`fetching ${t}`, `正在抓取 ${t}`) : text("fetching a page", "正在抓取网页");
    case "browser": return text("operating the browser", "正在操作浏览器");
    case "gui": return text("running a GUI call", "正在执行 GUI 调用");
    case "computer": return t ? text(`operating ${t}`, `正在操作 ${t}`) : text("operating an app", "正在操作应用");
    case "agent": return t ? text(`running sub-agent ${t}`, `正在运行子 Agent ${t}`) : text("running a sub-agent", "正在运行子 Agent");
    case "wait_agents": return text("waiting for agents", "正在等待子 Agent");
    case "peer": return text("messaging another conversation", "正在给另一个对话发消息");
    case "message": return text("sending a message", "正在发送消息");
    case "imagegen": return text("generating an image", "正在生成图片");
    case "imageanalyze": return text("analyzing an image", "正在分析图片");
    case "translate": return t ? text(`translating ${t}`, `正在翻译 ${t}`) : text("translating a document", "正在翻译文档");
    case "todo": return text("updating todos", "正在更新待办");
    case "ask": return text("asking a question", "正在提问");
    case "memory": return text("accessing memory", "正在读写记忆");
    case "program": return t ? text(`running program ${t}`, `正在运行程序 ${t}`) : text("running a program", "正在运行程序");
    case "skill": return t ? text(`using skill ${t}`, `正在使用技能 ${t}`) : text("using a skill", "正在使用技能");
    case "other": return t ? text(`using ${t}`, `正在使用 ${t}`) : text("using a tool", "正在使用工具");
  }
}

/** Identifying target of a call for its bucket, "" when it has none. */
/** What a computer_use call operates, by name: "Calculator", "the screen", "Chrome", "Lab VM's screen". */
function computerUseName(args: Args, text: Text): string {
  const call = callTarget(args);
  const machine = call.machine ? machineLabel(call.machine) : "";
  if (call.family === "window") {
    const app = pick(callStep(args), "app");
    return app && machine ? text(`${app} on ${machine}`, `${machine} 上的 ${app}`) : app ?? machine;
  }
  if (call.family === "screen") {
    if (machine) return text(`${machine}'s screen`, `${machine} 的屏幕`);
    return text("the screen", "屏幕");
  }
  const own = USER_BROWSERS[call.browser];
  if (own) return own.short;
  if (call.family === "browser") return machine ? text(`the browser on ${machine}`, `${machine} 上的浏览器`) : "";
  return machine || call.target;
}

/** A computer_use call that names the application it operates. */
function operatesApp(args: Args): boolean {
  return callTarget(args).family === "window" && !!pick(callStep(args), "app");
}

function targetOf(kind: Kind, tool: string, args: Args, text: Text, plain = false): string {
  switch (kind) {
    case "command": return plain ? pick(args, "description") ?? "" : "";
    case "read":
    case "translate": return filePath(args) ?? "";
    case "search": return pick(args, "pattern", "query", "regex", "glob", "symbol") ?? "";
    case "fetch": return pick(args, "url") ?? "";
    case "agent": return "";
    case "peer": return "";
    case "program": return pick(args, "name", "program", "path") ?? "";
    case "skill": return pick(args, "name", "skill") ?? "";
    case "computer":
      if (tool === "computer_use") return computerUseName(args, text);
      return pick(args, "app") ?? "";
    case "other": return tool;
    default: return "";
  }
}


/** Where the spawned agents stand: "done" for one, counts for several.
 *  A lone running agent says so in the phrase itself. */
function spawnStatusNote(states: string[], text: Text): string {
  if (states.length === 0) return "";
  const live = states.filter((s) => isAgentLive(s)).length;
  const failed = states.filter((s) => s === "errored" || s === "failed").length;
  const cancelled = states.filter((s) => s === "cancelled").length;
  const done = states.length - live - failed - cancelled;
  if (states.length === 1) {
    return live ? "" : failed ? text("failed", "失败")
      : cancelled ? text("cancelled", "已取消") : text("done", "已完成");
  }
  return [
    done ? text(`${done} done`, `${done} 个已完成`) : "",
    live ? text(`${live} running`, `${live} 个运行中`) : "",
    failed ? text(`${failed} failed`, `${failed} 个失败`) : "",
    cancelled ? text(`${cancelled} cancelled`, `${cancelled} 个已取消`) : "",
  ].filter(Boolean).join(text(", ", "，"));
}

export function capitalise(s: string): string {
  return s.charAt(0).toUpperCase() + s.slice(1);
}

/** The calls of a group that run or ran by kind, in order of first
 *  appearance, the one in progress, and how many have not run. Task
 *  bookkeeping calls say nothing here: the task block shows them. */
function groupFacts(all: AssistantBlock[], options: ToolGroupOptions) {
  const { text, plain, spawnNames = [], spawnStates = [], spawnHeads = [], sessionId, turnFiles } = options;
  const blocks = all.filter((b) => !isTaskTool(b));
  const turn = options.turnBlocks ?? blocks;
  const buckets = new Map<Kind, Bucket>();
  const notRun = new Map<CallWords, number>();
  let thinking = 0;
  let failed = 0;
  let order = 0;
  let spawnBlocks = 0;
  // Agents a send_message reached, by branch head or name. A message, or a
  // watch, talks to an agent that already exists: several to one agent, or
  // to one this group spawned, are still that one agent.
  const messaged = new Set<string>();
  const bucket = (kind: Kind): Bucket => {
    let b = buckets.get(kind);
    if (!b) {
      b = { kind, first: order, calls: 0, targets: new Set(), anonymous: 0 };
      buckets.set(kind, b);
    }
    return b;
  };
  blocks.forEach((b) => {
    order++;
    if (b.type === "thinking") { thinking++; return; }
    if (b.type !== "tool") return;
    const words = callWords(b);
    if (words.heading) { notRun.set(words, (notRun.get(words) ?? 0) + 1); return; }
    if (b.state === "failed") failed++;
    const { tool, args } = callFacts(b);
    const running = words.tone === "running";
    if (FILE_WRITERS.has(tool)) {
      for (const op of fileOps(b, turn, turnFiles)) {
        const target = bucket(op.kind);
        target.calls++;
        if (op.path) target.targets.add(op.path);
        else target.anonymous++;
        if (running) target.running = op.path;
      }
      return;
    }
    // A send the tool turned down reached no one.
    if (tool === "send_message" && (b.result ?? "").startsWith("[send_message ")) return;
    const to = tool === "send_message" ? pick(args, "to") : undefined;
    const conversation = to?.includes(":") ? to.slice(0, to.indexOf(":")) : undefined;
    if (sessionId && conversation && conversation !== sessionId) {
      // Another conversation is a peer, not a sub-agent: count it once
      // however many messages and watches went to it.
      const peer = bucket("peer");
      peer.calls++;
      peer.targets.add(conversation);
      if (running) peer.running = "";
      return;
    }
    const kind = kindOf(tool, text, args);
    const target = bucket(kind);
    target.calls++;
    if (tool === "send_message") {
      const to = pick(args, "to");
      if (to) messaged.add(to.slice(to.lastIndexOf(":") + 1));
      else spawnBlocks++;
    } else if (kind === "agent") spawnBlocks++;
    const value = targetOf(kind, tool, args, text, plain);
    if (value) target.targets.add(value);
    else if (kind !== "agent") target.anonymous++;
    if (value && kind === "computer" && tool === "computer_use" && !operatesApp(args)) {
      (target.notApps ??= new Set()).add(value);
    }
    if (running) target.running = value;
  });
  const known = new Set([...spawnNames, ...spawnHeads.filter((h): h is string => !!h)]);
  const others = [...messaged].filter((key) => !known.has(key)).length;
  if (spawnNames.length > 0 || spawnBlocks > 0 || others > 0) {
    const agents = bucket("agent");
    spawnNames.forEach((name) => agents.targets.add(name));
    agents.anonymous = Math.max(0, Math.max(spawnBlocks, spawnNames.length) - agents.targets.size) + others;
    // A lone agent still at work reads as the group's live phrase.
    if (spawnStates.length === 1 && isAgentLive(spawnStates[0]) && agents.running === undefined) {
      agents.running = spawnNames[0] ?? "";
    }
  }
  const ordered = [...buckets.values()].sort((a, b) => a.first - b.first);
  const current = ordered.filter((b) => b.running !== undefined);
  const live: Bucket | undefined = current[current.length - 1];
  return { blocks, turn, ordered, live, notRun, thinking, failed };
}

/** What the group is doing right now, in the present tense ("editing
 *  agent-list.module.css"); "" when no call is in progress. */
export function livePhrase(blocks: AssistantBlock[], options: ToolGroupOptions): string {
  const { live } = groupFacts(blocks, options);
  return live ? presentPhrase(live, options.text, options.plain) : "";
}

export interface InlineEditSummary {
  /** Whether the call carries renderable diff/change details for an inline drawer. */
  hasDiff: boolean;
  /** Applied +/- counts for the collapsed step header (null when unknown or not applied). */
  added: number | null;
  removed: number | null;
  /** Short target label when `presentTool` has no top-level path (multi-file `apply_patch`). */
  target?: string;
}

const INLINE_UNIFIED_HUNK = /(?:^|\\n)@@ -\d+(?:,\d+)? \+\d+(?:,\d+)? @@/m;

function shortDiffPath(p: string): string {
  const separator = p.includes("\\") ? "\\" : "/";
  const parts = p.split(/[\\/]/).filter(Boolean);
  return parts.length > 3 ? ["…", ...parts.slice(-3)].join(separator) : p;
}

function hasEmbeddedUnifiedDiff(args: Args, result?: string): boolean {
  for (const key of ["unified_diff", "diff", "patch"]) {
    const val = args[key];
    if (typeof val === "string" && INLINE_UNIFIED_HUNK.test(val)) return true;
  }
  return typeof result === "string" && INLINE_UNIFIED_HUNK.test(result);
}

/** Fast WeakMap-backed check for whether a file-edit tool block can expand an
 *  inline diff drawer and what +/- stats to show on its collapsed row head. */
export function inlineEditSummary(block: AssistantBlock, text: Text): InlineEditSummary | null {
  if (block.type !== "tool") return null;
  const facts = callFacts(block);
  const tool = facts.tool;
  if (!FILE_WRITERS.has(tool)) return null;
  const applied = block.state !== "failed" && block.state !== "not_run";
  const result = typeof block.result === "string" ? block.result : undefined;

  if (tool === "edit") {
    const symbol = str(facts.args.symbol);
    const oldText = typeof facts.args.old_string === "string" ? facts.args.old_string : "";
    const newText = typeof facts.args.new_string === "string" ? facts.args.new_string : "";
    if (symbol && oldText.length === 0 && countLines(newText) > 0) {
      return {
        hasDiff: true,
        added: applied ? countLines(newText) : null,
        removed: null,
      };
    }
    const counts = editCounts(block, facts);
    if (counts && (counts.added > 0 || counts.removed > 0)) {
      return {
        hasDiff: true,
        added: applied ? counts.added : null,
        removed: applied ? counts.removed : null,
      };
    }
    return hasEmbeddedUnifiedDiff(facts.args, result)
      ? { hasDiff: true, added: null, removed: null }
      : { hasDiff: false, added: null, removed: null };
  }

  if (tool === "write") {
    if (hasEmbeddedUnifiedDiff(facts.args, result)) {
      return { hasDiff: true, added: null, removed: null };
    }
    const content = typeof facts.args.content === "string" ? facts.args.content : "";
    const lines = countLines(content);
    return lines > 0
      ? { hasDiff: true, added: applied ? lines : null, removed: null }
      : { hasDiff: false, added: null, removed: null };
  }

  // apply_patch
  const patchRaw = pick(facts.args, "patch", "input") ?? "";
  if (facts.patch.length > 0) {
    const hasMove = patchRaw.includes("*** Move to:");
    const renderable = facts.patch.some((s) => s.op === "delete" || s.added > 0 || s.removed > 0) || hasMove;
    const target = facts.patch.length === 1
      ? shortDiffPath(facts.patch[0].path)
      : text(`${facts.patch.length} files`, `${facts.patch.length} 个文件`);
    if (!renderable) return { hasDiff: false, added: null, removed: null, target };
    const hasDelete = facts.patch.some((s) => s.op === "delete");
    const added = applied && !facts.patch.every((s) => s.op === "delete")
      ? facts.patch.reduce((sum, s) => sum + s.added, 0)
      : null;
    const removed = applied && !hasDelete
      ? facts.patch.reduce((sum, s) => sum + s.removed, 0)
      : null;
    return { hasDiff: true, added, removed, target };
  }
  return hasEmbeddedUnifiedDiff(facts.args, result) || INLINE_UNIFIED_HUNK.test(patchRaw)
    ? { hasDiff: true, added: null, removed: null }
    : { hasDiff: false, added: null, removed: null };
}

/** Summarise one folded group of thinking and tool blocks. */
export function summarizeToolGroup(all: AssistantBlock[], options: ToolGroupOptions): ToolGroupSummary {
  const { text, plain, active = false, spawnStates = [], turnFiles } = options;
  const { blocks, turn, ordered, live, notRun, thinking, failed } = groupFacts(all, options);
  const phrases = ordered.filter((b) => b !== live).map((b) => pastPhrase(b, text, plain));
  for (const [words, count] of notRun) phrases.push(headingOf(words.heading!, count, text));
  if (live) phrases.push(presentPhrase(live, text, plain) + "…");
  let label: string;
  if (phrases.length > 0) label = capitalise(phrases.join(text(", ", "，")));
  else if (thinking > 0) label = active ? text("Thinking…", "思考中…") : text("Thought", "思考");
  else label = plain ? text("Steps", "步骤") : text("Execution", "执行过程");
  const states = spawnStatusNote(spawnStates, text);
  if (states) label += " · " + states;
  return { label, failed, ...(plain ? { added: null, removed: null } : badge(blocks, turn, turnFiles)) };
}
