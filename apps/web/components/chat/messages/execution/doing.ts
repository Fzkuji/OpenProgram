/** What a reply that is being written is doing, and how that is said: the one
 *  place for the details in the sidebar, the work chart and a sub-agent's row.
 *  The server sends the state of each call (call-state.ts). */
import type { Text } from "../../../../lib/i18n/format.ts";
import { callNote } from "../../../../lib/chat/transcript/model/call-state.ts";
import type { AssistantBlock, RetryStatus } from "../../../../lib/chat/transcript/model/rows.ts";
import { capitalise, livePhrase } from "./tool-group-summary.ts";
import { parseToolArgs } from "./tool-presentation.ts";

export type Doing =
  | { kind: "compacting" | "writing" | "thinking" }
  | { kind: "retrying"; retry: RetryStatus }
  | { kind: "call"; call: AssistantBlock };

/** Text that stands last comes before a call that is still marked running:
 *  the reply has gone on past it. */
export function doingOf(blocks: readonly AssistantBlock[], { retry, compacting }: { retry?: RetryStatus; compacting?: boolean } = {}): Doing {
  if (compacting) return { kind: "compacting" };
  if (retry) return { kind: "retrying", retry };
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
    case "writing": return text("Writing the reply", "正在写回复");
    case "call": {
      const { command, cmd } = parseToolArgs(doing.call.input);
      const run = command ?? cmd;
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
