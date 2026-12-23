import type { ChatMsg, TurnFileSummary } from "../../../../lib/session-store/types.ts";
import { maskSecrets } from "../../../../lib/chat/transcript/secret-mask.ts";
import { isLive } from "../../../../lib/chat/transcript/model/row-status.ts";
import { placedAnchor, railRange, type TaskSegment } from "../../../../lib/chat/transcript/task-blocks.ts";
import { fileWriteState, type FileWriteState } from "../turn-files/turn-files-presentation.ts";

/** A task the turn's reply worked on: an entry of the rail's preview. */
export type RailTask = {
  id: string;
  title: string;
  /** The reply holding the task's block. */
  anchor: string;
  /** Step count, or the steps this reply covered when the task spans several. */
  steps?: number;
  from?: number;
  to?: number;
};

export type RailMsg = {
  id: string;
  content: string;
  preview: string;
  assistantId?: string;
  assistantSummary?: string;
  assistantTurnFiles?: TurnFileSummary;
  assistantFileWriteState?: FileWriteState;
  assistantReverted?: boolean;
  /** The turn is pinned as a chapter: its tick takes the theme accent. */
  chapter?: boolean;
  /** The tasks of the turn, in order; absent when it declared none. */
  tasks?: RailTask[];
  /** Set on a steered input: the reply whose body hosts its rendered bubble. */
  steeringParentId?: string;
};

const LEGACY_RAIL_SEP = "\u241f";

function steerSummary(reply: ChatMsg, blockIndex: number): string | undefined {
  if (isLive(reply.status)) return undefined;
  const blocks = reply.blocks ?? [];
  for (let k = blockIndex + 1; k < blocks.length; k++) {
    const block = blocks[k];
    if (block.type === "steering") break;
    if (block.type === "text" && block.text) {
      const trimmed = block.text.trim().slice(0, 200);
      if (trimmed) return trimmed;
    }
  }
  return undefined;
}

/** Build ordered rail entries from view order, preserving parent prompt
 *  summaries across mid-turn steers and listing steers at visual position. */
export function buildRailRows(
  order: readonly string[],
  rows: Readonly<Record<string, ChatMsg | undefined>>,
  segments: readonly TaskSegment[],
): RailMsg[] {
  const out: RailMsg[] = [];
  const emitted = new Set<string>();
  const seenReplies = new Set<string>();

  const emitSteers = (reply: ChatMsg) => {
    if (seenReplies.has(reply.id)) return;
    seenReplies.add(reply.id);
    const blocks = reply.blocks ?? [];
    for (let k = 0; k < blocks.length; k++) {
      const block = blocks[k];
      if (block.type !== "steering" || !block.message_id || emitted.has(block.message_id)) continue;
      const sm = rows[block.message_id];
      const sContent = maskSecrets((sm?.content ?? block.text) || "");
      const sPreview = sContent.replace(/\s+/g, " ").trim();
      if (!sPreview) continue;
      emitted.add(block.message_id);
      out.push({
        id: block.message_id,
        content: sContent,
        preview: sPreview.slice(0, 60),
        assistantId: reply.id,
        assistantSummary: steerSummary(reply, k),
        assistantFileWriteState: "none",
        assistantReverted: false,
        chapter: Boolean(sm?.chapterPinnedAt),
        steeringParentId: reply.id,
      });
    }
  };

  for (let i = 0; i < order.length; i++) {
    const m = rows[order[i]];
    if (!m) continue;
    // Orphan assistant reply whose prompt is above the window: still emit its steers.
    if (m.role === "assistant" && (m.blocks ?? []).some((b) => b.type === "steering")) {
      emitSteers(m);
      continue;
    }
    if (m.role !== "user" || m.rowKind === "silent") continue;
    // Steered inputs are emitted chronologically alongside their reply.
    if (m.steeringReplyId && rows[m.steeringReplyId]) continue;
    if (emitted.has(order[i])) continue;

    const content = maskSecrets(m.content || "");
    const preview = content.replace(/\s+/g, " ").trim();
    if (!preview) continue;

    const replies = new Set<string>();
    const replyList: ChatMsg[] = [];
    for (let j = i + 1; j < order.length; j++) {
      const a = rows[order[j]];
      if (!a) continue;
      if (a.role === "user" && a.rowKind !== "silent" && !(a.steeringReplyId && rows[a.steeringReplyId])) break;
      if (a.role === "assistant") {
        replies.add(a.id);
        replyList.push(a);
      }
    }

    const tasks: RailTask[] = [];
    if (segments.length) {
      for (const segment of segments) {
        if (segment.legacy || segment.scope) continue;
        const anchor = placedAnchor(segment.anchorId, rows as Record<string, ChatMsg>);
        if (!replies.has(anchor) || tasks.some((task) => task.id === segment.taskId && task.anchor === anchor)) continue;
        tasks.push({ id: segment.taskId, title: segment.title, anchor, ...railRange(segment) });
      }
    }

    let assistantId: string | undefined;
    let assistantSummary: string | undefined;
    let assistantTurnFiles: TurnFileSummary | undefined;
    let assistantFileWriteState: FileWriteState = "none";
    let assistantReverted = false;
    for (const a of replyList) {
      if (a.rowKind !== "assistant" && a.rowKind !== "silent") continue;
      assistantId = a.id;
      if (!isLive(a.status)) {
        const blocks = a.blocks ?? [];
        const answer = tasks.some((task) => task.anchor === a.id)
          ? blocks.slice(blocks.findLastIndex((b) => b.type === "tool") + 1)
          : blocks;
        const t = answer.find((b) => b.type === "text")?.text ?? (answer === blocks ? a.content : "") ?? "";
        assistantSummary = t.trim().slice(0, 200);
      }
      assistantTurnFiles = a.turnFiles;
      assistantFileWriteState = fileWriteState(a.blocks);
      assistantReverted = Boolean(a.reverted);
      break;
    }

    emitted.add(order[i]);
    out.push({
      id: order[i],
      content,
      preview: preview.slice(0, 60),
      assistantId,
      assistantSummary: assistantSummary || undefined,
      assistantTurnFiles,
      assistantFileWriteState,
      assistantReverted,
      chapter: Boolean(m.chapterPinnedAt),
      tasks,
    });

    for (const reply of replyList) emitSteers(reply);
  }
  return out;
}

export function packRailRow(row: RailMsg): string {
  const arr: unknown[] = [
    row.id,
    row.content,
    row.preview,
    row.assistantId ?? "",
    row.assistantSummary ?? "",
    row.assistantTurnFiles ?? null,
    row.assistantFileWriteState ?? "none",
    Boolean(row.assistantReverted),
    Boolean(row.chapter),
    row.tasks?.length ? row.tasks : null,
  ];
  if (row.steeringParentId) arr.push(row.steeringParentId);
  return JSON.stringify(arr);
}

export function unpackRailRow(packed: string): RailMsg {
  if (!packed.startsWith("[")) {
    const [id, content, preview, assistantId, assistantSummary] =
      packed.split(LEGACY_RAIL_SEP);
    return {
      id,
      content,
      preview,
      assistantId: assistantId || undefined,
      assistantSummary: assistantSummary || undefined,
      assistantFileWriteState: "none",
    };
  }
  const [
    id,
    content,
    preview,
    assistantId,
    assistantSummary,
    assistantTurnFiles,
    assistantFileWriteState,
    assistantReverted,
    chapter,
    tasks,
    steeringParentId,
  ] = JSON.parse(packed);
  return {
    id,
    content,
    preview,
    assistantId: assistantId || undefined,
    assistantSummary: assistantSummary || undefined,
    assistantTurnFiles: assistantTurnFiles || undefined,
    assistantFileWriteState: assistantFileWriteState || "none",
    assistantReverted: Boolean(assistantReverted),
    chapter: Boolean(chapter),
    ...(Array.isArray(tasks) && tasks.length ? { tasks } : {}),
    ...(typeof steeringParentId === "string" && steeringParentId ? { steeringParentId } : {}),
  };
}
