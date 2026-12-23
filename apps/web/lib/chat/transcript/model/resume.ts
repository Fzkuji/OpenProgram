/** Coming back to a conversation: what a client says of the rows it holds, and
 *  the rows it has after the answer (`transcript/resume.py`).
 *
 *  The answer to `since` has the form of a first read. A row the client holds
 *  is only named in it, and a reply that went on is sent from the part the
 *  client has. */
import { isSettled } from "./row-status.ts";
import type { AssistantBlock, ChatMsg, ChatToolCall } from "./rows.ts";
import { withToolBodies } from "./turn-rows.ts";
import type { HeldReply, Row, Since, Turn } from "./wire-types.generated.ts";

/** What the rows around a row say of it: an answer names all of it. */
const AROUND = [
  "order", "steeringReplyId", "continuedBy", "continues", "coveredBy",
  "siblingIndex", "siblingTotal", "prevSiblingId", "nextSiblingId",
] as const;

function heldReply(row: ChatMsg): HeldReply | undefined {
  const last = row.blocks?.at(-1);
  if (!row.blocks || !last?.id) return undefined;
  const held: HeldReply = {
    blocks: row.blocks.length, last: last.id, content: row.content?.length ?? 0, thinking: row.thinking?.length ?? 0,
  };
  if (last.type === "text" || last.type === "thinking") held.text = last.text?.length ?? 0;
  return held;
}

/** The `since` of a `load_session`: `stamp` is of the last read of the newest
 *  turns or the last update taken, `first` and `last` the turns held. */
export function positionOf(stamp: string, first: string, last: string, rows: Iterable<ChatMsg>): Since {
  const replies: Since["replies"] = {};
  for (const row of rows) {
    const held = row.role === "assistant" && !row.localAnchor && !isSettled(row.status) ? heldReply(row) : undefined;
    if (held) replies[row.id] = held;
  }
  return { stamp, first, last, replies };
}

function goneOn(row: Row, held: ChatMsg): ChatMsg | undefined {
  const { kept, ...fields } = row;
  if (!kept) return undefined;
  const had = held.blocks ?? [];
  const hadTools = held.tools ?? [];
  if (had.length < kept.blocks || hadTools.length < kept.tools) return undefined;
  const sent = (row.blocks ?? []) as AssistantBlock[];
  const blocks = [...had.slice(0, kept.blocks), ...sent];
  if (kept.text) {
    const before = had[kept.blocks]?.text;
    if (before === undefined || before.length < kept.text) return undefined;
    blocks[kept.blocks] = { ...sent[0], text: before.slice(0, kept.text) + (sent[0].text ?? "") };
  }
  const next = { ...fields, blocks } as unknown as ChatMsg;
  const tools = next.tools ? [...hadTools.slice(0, kept.tools), ...next.tools] : undefined;
  if (tools) next.tools = tools;
  for (const change of kept.changed) {
    blocks[change.index] = change.block as AssistantBlock;
    if (tools && change.toolIndex !== undefined) tools[change.toolIndex] = change.tool as unknown as ChatToolCall;
  }
  for (const field of ["content", "thinking"] as const) {
    const length = kept[field];
    if (length) next[field] = (held[field] ?? "").slice(0, length) + (next[field] ?? "");
  }
  return withToolBodies(next);
}

function asBefore(row: Row, held: ChatMsg): ChatMsg {
  const { same: _same, ...around } = row;
  const next: Record<string, unknown> = { ...held };
  for (const field of AROUND) delete next[field];
  return { ...next, ...around } as unknown as ChatMsg;
}

/** The turns of an answer with every row as it is. Undefined when it names a
 *  row this client does not hold: then a read without `since` is needed. */
export function wholeTurns(turns: readonly Turn[], rows: Readonly<Record<string, ChatMsg>>): Turn[] | undefined {
  const found: Turn[] = [];
  for (const turn of turns) {
    const whole: Row[] = [];
    for (const row of turn.rows) {
      const held = row.id === undefined ? undefined : rows[row.id];
      const next = row.same ? held && asBefore(row, held) : row.kept ? held && goneOn(row, held) : row;
      if (!next) return undefined;
      whole.push(next as unknown as Row);
    }
    found.push({ ...turn, rows: whole });
  }
  return found;
}
