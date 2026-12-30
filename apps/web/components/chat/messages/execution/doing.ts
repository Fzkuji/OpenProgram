/** What a reply that is being written is doing, and how that is said: the one
 *  place for the details in the sidebar, the work chart and a sub-agent's row.
 *  The server sends the state of each call (call-state.ts). */
import type { Text } from "../../../../lib/i18n/format.ts";
import { callNote } from "../../../../lib/chat/transcript/model/call-state.ts";
import type { AssistantBlock, RetryStatus } from "../../../../lib/chat/transcript/model/rows.ts";
import type { ToolPreparingEntry } from "../../../../lib/chat/tool-preparing.ts";
import { basename, capitalise, livePhrase } from "./tool-group-summary.ts";
import { parseToolArgs, presentTool, unwrapToolSearch } from "./tool-presentation.ts";

export type Doing =
  | { kind: "compacting" | "writing" | "thinking" }
  | { kind: "retrying"; retry: RetryStatus }
  | { kind: "preparing"; entry: ToolPreparingEntry }
  | { kind: "call"; call: AssistantBlock };

function latestUnreconciledPreparing(
  preparing: readonly ToolPreparingEntry[] | undefined,
  blocks: readonly AssistantBlock[],
): ToolPreparingEntry | undefined {
  if (!preparing || preparing.length === 0) return undefined;
  let known: Set<string> | null = null;
  for (const block of blocks) {
    if (block.type === "tool" && block.tool_call_id) {
      (known ??= new Set()).add(block.tool_call_id);
    }
  }
  let latestAny: ToolPreparingEntry | undefined;
  let latestSpeculative: ToolPreparingEntry | undefined;
  for (const entry of preparing) {
    if (known?.has(entry.tool_call_id)) continue;
    latestAny = entry;
    if (entry.phase === "speculative_running") latestSpeculative = entry;
  }
  return latestSpeculative ?? latestAny;
}

/** Synthesize minimal JSON input from `target_hint` when compact `input` has not arrived yet. */
export function preparingInput(
  entry: Pick<ToolPreparingEntry, "tool" | "input" | "target_hint">,
): string | undefined {
  if (entry.input) return entry.input;
  const hint = entry.target_hint?.trim();
  if (!hint) return undefined;
  switch (entry.tool) {
    case "bash":
      return JSON.stringify({ command: hint });
    case "grep":
    case "glob":
      return JSON.stringify({ pattern: hint });
    case "web_search":
    case "semble_search":
    case "semble_find_related":
    case "search_knowledge":
      return JSON.stringify({ query: hint });
    case "web_fetch":
      return JSON.stringify({ url: hint });
    case "tool_search":
      return JSON.stringify({ select: hint });
    default:
      return JSON.stringify({ path: hint });
  }
}

export function formatPreparingBytes(bytes: number): string {
  if (bytes < 1024) return `${bytes} B`;
  const kb = bytes / 1024;
  return kb < 10 ? `${kb.toFixed(1)} KB` : `${Math.round(kb)} KB`;
}

export function formatPreparingMetrics(
  entry: Pick<ToolPreparingEntry, "bytes" | "lines">,
  text: Text,
): string {
  const parts: string[] = [];
  if (typeof entry.lines === "number" && entry.lines > 0) {
    parts.push(entry.lines === 1 ? text("1 line", "1 行") : text(`${entry.lines} lines`, `${entry.lines} 行`));
  }
  if (typeof entry.bytes === "number" && entry.bytes > 0) {
    parts.push(formatPreparingBytes(entry.bytes));
  }
  return parts.join(" · ");
}

function preparingVerb(tool: string, fallbackTitle: string, text: Text): string {
  switch (tool) {
    case "edit": return text("Preparing edit", "准备修改");
    case "write": return text("Preparing write", "准备写入");
    case "apply_patch": return text("Preparing patch", "准备应用补丁");
    case "read":
    case "pdf": return text("Preparing read", "准备读取");
    case "list": return text("Preparing folder list", "准备列出目录");
    case "bash":
    case "terminal_use":
    case "execute_code":
    case "ptc_execute": return text("Preparing command", "准备运行命令");
    case "grep":
    case "glob":
    case "semble_search":
    case "semble_find_related": return text("Preparing search", "准备搜索");
    case "web_search": return text("Preparing web search", "准备网页搜索");
    case "web_fetch": return text("Preparing fetch", "准备抓取网页");
    case "tool_search": return text("Loading tools", "准备加载工具");
    case "wait_agents": return text("Preparing agent wait", "准备等待子 Agent");
    case "context_manage": return text("Preparing context update", "准备更新上下文");
    case "chat_send": return text("Preparing message", "准备发送消息");
    default: return text(`Preparing ${fallbackTitle}`, `准备${fallbackTitle}`);
  }
}

/** Human-readable status phrase for one ephemeral preparing or speculative-read call. */
export function preparingWords(entry: ToolPreparingEntry, text: Text): string {
  const input = preparingInput(entry);
  const rawArgs = parseToolArgs(input);
  const unwrapped = unwrapToolSearch(entry.tool, rawArgs);
  if (entry.phase === "speculative_running") {
    const run = unwrapped.args.command ?? unwrapped.args.cmd;
    if (typeof run === "string" && run.trim()) return runningCommand(run, text);
    const phrase = livePhrase([{ type: "tool", tool: entry.tool, input, state: "running" }], { text });
    if (phrase) return capitalise(phrase);
  }
  const view = presentTool(entry.tool, input, text);
  const verb = preparingVerb(unwrapped.name, view.title, text);
  const rawTarget = view.target || entry.target_hint;
  const target = rawTarget && (unwrapped.name === "edit" || unwrapped.name === "write"
      || unwrapped.name === "apply_patch" || unwrapped.name === "read" || unwrapped.name === "pdf")
    ? basename(rawTarget)
    : rawTarget;
  const metrics = formatPreparingMetrics(entry, text);
  const head = target ? `${verb} ${target}` : verb;
  return metrics ? `${head} · ${metrics}` : head;
}

/** Text that stands last comes before a call that is still marked running:
 *  the reply has gone on past it. Active preparing / speculative-read calls
 *  always come after earlier settled text. */
export function doingOf(
  blocks: readonly AssistantBlock[],
  { retry, compacting, preparing }: {
    retry?: RetryStatus;
    compacting?: boolean;
    preparing?: readonly ToolPreparingEntry[];
  } = {},
): Doing {
  if (compacting) return { kind: "compacting" };
  if (retry) return { kind: "retrying", retry };
  const activePreparing = latestUnreconciledPreparing(preparing, blocks);
  if (activePreparing) return { kind: "preparing", entry: activePreparing };
  const last = blocks.at(-1);
  if (last?.type === "text" && last.text?.trim()) return { kind: "writing" };
  const call = blocks.findLast((block) => block.state === "running") ?? blocks.findLast((block) => block.state === "waiting");
  return call ? { kind: "call", call } : { kind: "thinking" };
}

export function doingWords(doing: Doing, text: Text): string {
  switch (doing.kind) {
    case "compacting": return text("Compacting the context", "正在压缩上下文");
    case "retrying": {
      const { attempt, maxAttempts } = doing.retry;
      return maxAttempts ? text(`Retrying (${attempt}/${maxAttempts})`, `重试中（${attempt}/${maxAttempts}）`)
        : text(`Retrying (${attempt})`, `重试中（第 ${attempt} 次）`);
    }
    case "preparing": return preparingWords(doing.entry, text);
    case "writing": return text("Writing the reply", "正在写回复");
    case "call": {
      const unwrapped = unwrapToolSearch(doing.call.tool || "", parseToolArgs(doing.call.input));
      const run = unwrapped.args.command ?? unwrapped.args.cmd;
      const words = callNote(doing.call, text)
        ?? (typeof run === "string" && run.trim() ? runningCommand(run, text) : capitalise(livePhrase([doing.call], { text })));
      if (words) return words;
    }
  }
  return text("Thinking", "正在思考");
}

/** A command by the program and what it works on, without its options or what follows it. */
export function runningCommand(command: string, text: Text): string {
  // A part that only sets up where or how the rest runs is not what runs.
  const parts = command.split(/\s*(?:&&|\|\||;|\|)\s*/).filter(Boolean);
  const first = parts.find((part) => !/^(?:cd|pushd|export|source|set|\.)(?:\s|$)/.test(part)) ?? parts[0] ?? command;
  const named = (first.split(/\s+/).filter((word) => !/^-./.test(word)).join(" ") || command).slice(0, 200);
  return text(`Running ${named}`, `正在运行 ${named}`);
}
