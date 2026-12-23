/** Text frames waiting for the next paint, placed by offset into every view
 *  holding their row. A frame that shows one was lost asks for one read. */
import { applyBlockCitations, applyTextFrame, type TextFrame, type ViewRows } from "@/lib/chat/transcript/model/apply-transcript-update";
import { useSessionStore, type ChatMsg } from "@/lib/session-store";

let queued: TextFrame[] = [];
// A minimized window can stop painting between two frames. Keep the same
// fallback as the socket drain, and bound work even if timers are throttled.
const FLUSH_MS = 32;
const MAX_BATCH = 256;
type Scheduled = { timer: ReturnType<typeof setTimeout>; frame?: number };
let scheduled: Scheduled | undefined;
let onGap: (view: string) => void = () => {};

/** Who repairs a view that lost a frame. */
export function onTextFrameGap(handler: (view: string) => void): void {
  onGap = handler;
}

function viewsHolding(rowId: string): string[] {
  const { rowsByView } = useSessionStore.getState();
  return Object.keys(rowsByView).filter((view) => rowsByView[view][rowId]);
}

/** Whether a row differs from itself only in how far its last block's text
 *  goes. The first text of a block, a block before the last, or the end of
 *  a retry notice changes more than that block. */
function onlyOpenTextGrew(before: ChatMsg, after: ChatMsg): boolean {
  const was = before.blocks ?? [], now = after.blocks ?? [];
  const last = now.length - 1;
  return last >= 0 && was.length === now.length && before.retryStatus === after.retryStatus
    && !!was[last].text && was[last].type === now[last].type
    && now.every((block, at) => at === last || block === was[at]);
}

/** Place one row's frames in order. Return the row needing a repair, if any. */
function placeFrames(view: string, before: ChatMsg, frames: readonly TextFrame[]): ChatMsg | undefined {
  const store = useSessionStore.getState();
  const rowId = before.id;
  // A previous holder's synchronous subscribers may have closed this view
  // or replaced its read, even with a new row under the same id.
  if (store.rowsByView[view]?.[rowId] !== before) return;
  const heldFrames = store.heldFramesByView[view];
  // A frame touches its own row only, so the reducer is given only that row.
  let placed: ViewRows = { order: [rowId], rows: { [rowId]: before }, overlays: store.overlaysByView[view], heldFrames };
  let gap = false;
  for (const frame of frames) {
    const next = applyTextFrame(placed, frame);
    placed = next;
    gap = gap || next.gap;
  }
  const row = placed.rows[rowId];
  if (placed.heldFrames === heldFrames && (row === before || onlyOpenTextGrew(before, row))) {
    if (row !== before) store.writeRowText(view, row);
  } else store.writeView(view, {
    order: store.messageOrder[view] ?? [], rows: { ...store.rowsByView[view], [rowId]: row },
    overlays: placed.overlays, heldFrames: placed.heldFrames,
  });
  return gap ? row : undefined;
}

/** Commit every queued frame now. */
export function flushTextFrames(): void {
  if (scheduled) {
    const { frame, timer } = scheduled;
    scheduled = undefined;
    clearTimeout(timer);
    if (frame !== undefined) globalThis.cancelAnimationFrame?.(frame);
  }
  if (!queued.length) return;
  const batch = queued;
  queued = [];
  const { rowsByView } = useSessionStore.getState();
  const views = Object.keys(rowsByView);
  let gaps: Map<string, ChatMsg[]> | undefined;
  const place = (rowId: string, frames: readonly TextFrame[]) => {
    for (const view of views) {
      const row = rowsByView[view][rowId];
      if (!row) continue;
      const gap = placeFrames(view, row, frames);
      if (gap) {
        const held = (gaps ??= new Map()).get(view);
        if (held) held.push(gap);
        else gaps.set(view, [gap]);
      }
    }
  };

  // A reply usually owns the entire batch. Group only interleaved rows.
  const first = batch[0].rowId;
  if (batch.length === 1 || batch.every((frame) => frame.rowId === first)) {
    place(first, batch);
  } else {
    const byRow = new Map<string, TextFrame[]>();
    for (const frame of batch) {
      const frames = byRow.get(frame.rowId);
      if (frames) frames.push(frame);
      else byRow.set(frame.rowId, [frame]);
    }
    for (const [rowId, frames] of byRow) place(rowId, frames);
  }
  if (!gaps) return;
  for (const [view, missing] of gaps) {
    const current = useSessionStore.getState().rowsByView[view];
    if (current && missing.some((row) => current[row.id] === row)) onGap(view);
  }
}

export function queueTextFrame(frame: TextFrame): void {
  queued.push(frame);
  if (queued.length >= MAX_BATCH) { flushTextFrames(); return; }
  if (scheduled) return;
  const request = globalThis.requestAnimationFrame;
  if (typeof request !== "function") { flushTextFrames(); return; }
  const flush = () => { if (scheduled === batch) flushTextFrames(); };
  const batch: Scheduled = { timer: setTimeout(flush, FLUSH_MS) };
  scheduled = batch;
  batch.frame = request(flush);
}

/** Set client-only fields on a row in every view holding it. */
export function patchHeldRow(rowId: string, fields: Partial<ChatMsg>): void {
  flushTextFrames();
  for (const view of viewsHolding(rowId)) {
    useSessionStore.getState().applyLocalChange(view, { kind: "local_patch", rowId, fields });
  }
}

/** One more credential switch over a reply, in every view holding its row. */
export function appendCredentialNotice(rowId: string, notice: NonNullable<ChatMsg["credentialNotices"]>[number]): void {
  flushTextFrames();
  const store = useSessionStore.getState();
  for (const view of viewsHolding(rowId)) {
    const held = store.rowsByView[view][rowId];
    store.applyLocalChange(view, {
      kind: "local_patch", rowId,
      fields: { credentialNotices: [...(held?.credentialNotices ?? []), notice], retryStatus: undefined },
    });
  }
}

/** Sources land on the block their `text_end` closes, after the text before it. */
export function placeCitations(rowId: string, itemId: string, citations: unknown[]): void {
  flushTextFrames();
  const store = useSessionStore.getState();
  for (const view of viewsHolding(rowId)) {
    const before: ViewRows = {
      order: store.messageOrder[view] ?? [], rows: store.rowsByView[view],
      overlays: store.overlaysByView[view], heldFrames: store.heldFramesByView[view],
    };
    const after = applyBlockCitations(before, rowId, itemId, citations);
    if (after !== before) store.writeView(view, after);
  }
}
