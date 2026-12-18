/** Text frames waiting for the next paint, placed by offset into every view
 *  holding their row. A frame that shows one was lost asks for one read. */
import { applyBlockCitations, applyTextFrame, type TextFrame, type ViewRows } from "@/lib/chat/transcript/apply-transcript-update";
import { useSessionStore, type ChatMsg } from "@/lib/session-store";

let queued: TextFrame[] = [];
let raf = 0;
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

/** Place one row's frames in one view, in order. True when one was lost. */
function placeFrames(view: string, rowId: string, frames: readonly TextFrame[]): boolean {
  const store = useSessionStore.getState();
  const before = store.rowsByView[view][rowId];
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
  return gap;
}

/** Commit every queued frame now. */
export function flushTextFrames(): void {
  if (raf) {
    globalThis.cancelAnimationFrame?.(raf);
    raf = 0;
  }
  if (!queued.length) return;
  const byRow = new Map<string, TextFrame[]>();
  for (const frame of queued) {
    const frames = byRow.get(frame.rowId);
    if (frames) frames.push(frame);
    else byRow.set(frame.rowId, [frame]);
  }
  queued = [];
  const gaps = new Set<string>();
  for (const [rowId, frames] of byRow) {
    for (const view of viewsHolding(rowId)) if (placeFrames(view, rowId, frames)) gaps.add(view);
  }
  for (const view of gaps) onGap(view);
}

export function queueTextFrame(frame: TextFrame): void {
  queued.push(frame);
  if (raf) return;
  const request = globalThis.requestAnimationFrame;
  if (typeof request !== "function") { flushTextFrames(); return; }
  raf = request(() => { raf = 0; flushTextFrames(); });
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
