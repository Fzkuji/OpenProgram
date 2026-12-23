import { isLive } from "../transcript/model/row-status.ts";
/** Which rows of a transcript are drawn.
 *
 *  Rows near the view are; every other one holds its place at its measured
 *  height, or at ROW_ESTIMATE_PX until it has been measured once. What is
 *  drawn therefore follows the size of the view, not of the conversation.
 */

// ponytail: fixed 40 / 1600px; raise overscan if scroll-restore holes appear.
export const RECYCLE_MIN_ROWS = 40;
export const OVERSCAN_PX = 1600;
export const LIST_LEAD_PX = 24;

export type WindowNode = { kind: "row"; id: string };

export type HeightWrite = "first" | "update" | "same";

/** One sessionStorage blob, isolated by chatKey. */
export const CHAT_HEIGHTS_STORAGE_KEY = "chatHeightsByKey";
export const HEIGHT_PERSIST_MS = 200;

interface StorageLike {
  getItem(key: string): string | null;
  setItem(key: string, value: string): void;
}

type StoredChat = { w?: number; h: Record<string, number> };

const EMPTY: ReadonlyMap<string, number> = new Map();
const byChat = new Map<string, Map<string, number>>();
const widthByChat = new Map<string, number>();
const hydrated = new Set<string>();
const dirty = new Set<string>();
let persistTimer: ReturnType<typeof setTimeout> | null = null;
let boundStorage: StorageLike | null | undefined;

export function bindHeightStorage(storage: StorageLike | null): void {
  boundStorage = storage;
}

function activeStorage(): StorageLike | null {
  if (boundStorage !== undefined) return boundStorage;
  try {
    return typeof sessionStorage !== "undefined" ? sessionStorage : null;
  } catch {
    return null;
  }
}

function parseBucket(raw: unknown): StoredChat | null {
  if (!raw || typeof raw !== "object" || Array.isArray(raw)) return null;
  const rec = raw as { w?: unknown; h?: unknown };
  if (!rec.h || typeof rec.h !== "object" || Array.isArray(rec.h)) return null;
  const h: Record<string, number> = {};
  for (const [id, value] of Object.entries(rec.h as Record<string, unknown>)) {
    if (typeof value === "number" && Number.isFinite(value) && value >= 0) {
      h[id] = value;
    }
  }
  const w = rec.w;
  const width = typeof w === "number" && Number.isFinite(w) && w > 0
    ? Math.round(w)
    : undefined;
  if (Object.keys(h).length === 0 && width == null) return null;
  return width != null ? { w: width, h } : { h };
}

function readStore(storage: StorageLike): Record<string, StoredChat> {
  try {
    const parsed = JSON.parse(storage.getItem(CHAT_HEIGHTS_STORAGE_KEY) || "{}");
    if (!parsed || typeof parsed !== "object" || Array.isArray(parsed)) return {};
    const out: Record<string, StoredChat> = {};
    for (const [chatKey, raw] of Object.entries(parsed)) {
      const bucket = parseBucket(raw);
      if (bucket) out[chatKey] = bucket;
    }
    return out;
  } catch {
    return {};
  }
}

function writeStore(
  storage: StorageLike,
  data: Record<string, StoredChat>,
): void {
  try {
    storage.setItem(CHAT_HEIGHTS_STORAGE_KEY, JSON.stringify(data));
  } catch {
    /* Session storage can be unavailable in hardened browser contexts. */
  }
}

function dumpChat(chatKey: string): StoredChat | null {
  const map = byChat.get(chatKey);
  if (!map || map.size === 0) return null;
  const h: Record<string, number> = {};
  for (const [id, value] of map) {
    if (Number.isFinite(value) && value >= 0) h[id] = value;
  }
  if (Object.keys(h).length === 0) return null;
  const w = widthByChat.get(chatKey);
  return w != null ? { w, h } : { h };
}

export function flushHeightPersist(): void {
  if (persistTimer != null) {
    clearTimeout(persistTimer);
    persistTimer = null;
  }
  if (dirty.size === 0) return;
  const storage = activeStorage();
  const pending = [...dirty];
  dirty.clear();
  if (!storage) return;
  const data = readStore(storage);
  for (const chatKey of pending) {
    const bucket = dumpChat(chatKey);
    if (bucket) data[chatKey] = bucket;
    else delete data[chatKey];
  }
  writeStore(storage, data);
}

function schedulePersist(chatKey: string): void {
  dirty.add(chatKey);
  if (persistTimer != null) return;
  persistTimer = setTimeout(flushHeightPersist, HEIGHT_PERSIST_MS);
}

function hydrate(chatKey: string): void {
  if (hydrated.has(chatKey)) return;
  hydrated.add(chatKey);
  if (byChat.has(chatKey)) return;
  const storage = activeStorage();
  if (!storage) return;
  const bucket = readStore(storage)[chatKey];
  if (!bucket) return;
  if (bucket.w != null) widthByChat.set(chatKey, bucket.w);
  byChat.set(chatKey, new Map(Object.entries(bucket.h)));
}

function mapFor(chatKey: string): Map<string, number> {
  hydrate(chatKey);
  let map = byChat.get(chatKey);
  if (!map) {
    map = new Map();
    byChat.set(chatKey, map);
  }
  return map;
}

export function heightsFor(chatKey: string | null): ReadonlyMap<string, number> {
  if (!chatKey) return EMPTY;
  hydrate(chatKey);
  return byChat.get(chatKey) ?? EMPTY;
}

export function getRowHeight(chatKey: string, id: string): number | undefined {
  hydrate(chatKey);
  return byChat.get(chatKey)?.get(id);
}

export function setRowHeight(
  chatKey: string,
  id: string,
  height: number,
): HeightWrite {
  if (!chatKey || !id || !Number.isFinite(height) || height < 0) return "same";
  const map = mapFor(chatKey);
  const prev = map.get(id);
  if (prev === height) return "same";
  map.set(id, height);
  schedulePersist(chatKey);
  return prev === undefined ? "first" : "update";
}

/** Record the transcript column's width. Returns true when it changed.
 *  Heights from the old width stay as estimates for rows that are not on
 *  screen: each row re-measures when it renders again, and the list keeps
 *  the reader's place when an estimate above the viewport turns out wrong.
 *  Dropping them instead would re-render every row after each resize.
 *  No-op when width is unknown (keep memory / persisted rows). */
export function noteChatWidth(chatKey: string, width: number): boolean {
  if (!chatKey || !Number.isFinite(width) || width <= 0) return false;
  const w = Math.round(width);
  hydrate(chatKey);
  const prev = widthByChat.get(chatKey);
  if (prev === w) return false;
  widthByChat.set(chatKey, w);
  if (byChat.get(chatKey)?.size) schedulePersist(chatKey);
  return prev != null;
}

export function forgetHeightMemory(): void {
  byChat.clear();
  widthByChat.clear();
  hydrated.clear();
  dirty.clear();
  if (persistTimer != null) {
    clearTimeout(persistTimer);
    persistTimer = null;
  }
}

export function clearHeights(chatKey?: string): void {
  if (chatKey) {
    byChat.delete(chatKey);
    widthByChat.delete(chatKey);
    hydrated.delete(chatKey);
    dirty.delete(chatKey);
    const storage = activeStorage();
    if (storage) {
      const data = readStore(storage);
      if (data[chatKey]) {
        delete data[chatKey];
        writeStore(storage, data);
      }
    }
    return;
  }
  byChat.clear();
  widthByChat.clear();
  hydrated.clear();
  dirty.clear();
  if (persistTimer != null) {
    clearTimeout(persistTimer);
    persistTimer = null;
  }
  const storage = activeStorage();
  if (storage) writeStore(storage, {});
}

if (typeof window !== "undefined") {
  window.addEventListener("pagehide", flushHeightPersist);
}

/** Singleton transcript is on screen — not a settings route, not a
 *  file/web-only pane, not the DAG perspective (`#chatArea` is `none`). */
export function hostPaintsRows(
  showChat: boolean,
  sessionPaneIndex: number,
  dagView: boolean,
): boolean {
  return showChat && sessionPaneIndex >= 0 && !dagView;
}

export type AlwaysLiveMsg = {
  kind?: string;
  slot?: string;
  status?: string;
};

export function collectAlwaysLive(
  ids: readonly string[],
  lookup: (id: string) => AlwaysLiveMsg | undefined,
  extra?: readonly (string | null | undefined)[],
): Set<string> {
  const always = new Set<string>();
  if (extra) {
    for (const id of extra) if (id) always.add(id);
  }
  for (const id of ids) {
    const m = lookup(id);
    if (!m) continue;
    if (m.kind === "compaction" && m.slot === "card") always.add(id);
    if (isLive(m.status)) always.add(id);
  }
  if (ids.length) always.add(ids[ids.length - 1]!);
  return always;
}

/** A row never measured stands this tall until it paints. On the high side:
 *  a conversation still filling in above the view should not look shorter
 *  than it is (history-autoload loads an older page near the top). */
export const ROW_ESTIMATE_PX = 200;
/** About the least a row takes, for counting the rows that fill a view. */
const ROW_MIN_PX = 48;

export type WindowOptions = {
  nodes: WindowNode[];
  heights: ReadonlyMap<string, number>;
  scrollTop: number;
  viewH: number;
  always: ReadonlySet<string>;
  listLen: number;
  overscan?: number;
  recycleMin?: number;
  lead?: number;
  /** While a conversation opens: how many rows, counted from the end, may
   *  paint besides the ones on screen (useTranscriptOpening). */
  tailRows?: number;
};

/** The rows a conversation shown at its end paints first: from the end,
 *  enough to fill the view. A row not measured counts as a short one, so
 *  the view is filled even when they are. */
export function rowsToFill(
  nodes: readonly WindowNode[],
  heights: ReadonlyMap<string, number>,
  viewH: number,
): number {
  let covered = 0;
  let rows = 0;
  for (let i = nodes.length - 1; i >= 0 && covered < viewH; i--) {
    covered += heights.get(nodes[i]!.id) ?? ROW_MIN_PX;
    rows += 1;
  }
  return rows;
}

/** The rows to mount: the ones in and near the view (lists of `recycleMin`
 *  rows or more). While a conversation opens (`tailRows`), only the last
 *  rows and the ones on screen paint. The rest wait as placeholders. */
export function decideLiveRows(opts: WindowOptions): Set<string> | null {
  const live = windowRows(opts);
  const tail = opts.tailRows;
  if (tail === undefined || !Number.isFinite(tail)) return live;
  const opening = new Set<string>(opts.always);
  const from = Math.max(0, Math.ceil(opts.nodes.length - tail));
  // At the end the visible rows are already included in the tail. No
  // scroll offset needs translating through the heights of earlier pages.
  if (!Number.isFinite(opts.scrollTop)) {
    for (let i = from; i < opts.nodes.length; i++) {
      const { id } = opts.nodes[i]!;
      if (!live || live.has(id)) opening.add(id);
    }
    return opening;
  }
  // Rows on screen paint even mid-opening: a view scrolled up never shows
  // a placeholder. Never-measured rows stand at ROW_ESTIMATE_PX, as drawn.
  const top = opts.scrollTop;
  let y = opts.lead ?? LIST_LEAD_PX;
  opts.nodes.forEach((node, i) => {
    const h = opts.heights.get(node.id) ?? ROW_ESTIMATE_PX;
    const onScreen = y + h >= top && y <= top + opts.viewH;
    y += h;
    if (live !== null && !live.has(node.id)) return;
    if (i >= from || onScreen) opening.add(node.id);
  });
  return opening;
}

/** Where the view stands: so many pixels into a row, or at the end of the
 *  transcript (null). A place holds while turns are added or let go at
 *  either end, which a scroll offset does not. */
export type ViewPlace = { id: string; offset: number } | null;

/** The row under an offset from the top of the list, and how far into it. */
function rowAt(nodes: readonly WindowNode[], heights: ReadonlyMap<string, number>, top: number, lead: number): { index: number; offset: number } {
  let y = lead;
  for (let index = 0; index < nodes.length; index++) {
    const h = heights.get(nodes[index]!.id) ?? ROW_ESTIMATE_PX;
    if (y + h > top || index === nodes.length - 1) return { index, offset: top - y };
    y += h;
  }
  return { index: 0, offset: 0 };
}

export function placeAt(nodes: readonly WindowNode[], heights: ReadonlyMap<string, number>, top: number, lead = LIST_LEAD_PX): ViewPlace {
  const { index, offset } = rowAt(nodes, heights, top, lead);
  const node = nodes[index];
  return node ? { id: node.id, offset } : null;
}

/** The scroll offset of a place; Infinity is the end, and undefined a place
 *  in a row the transcript no longer has. */
export function topOfPlace(
  nodes: readonly WindowNode[], heights: ReadonlyMap<string, number>, place: ViewPlace, lead = LIST_LEAD_PX,
): number | undefined {
  if (!place) return Infinity;
  let y = lead;
  for (const node of nodes) {
    if (node.id === place.id) return y + place.offset;
    y += heights.get(node.id) ?? ROW_ESTIMATE_PX;
  }
  return undefined;
}

function windowRows(opts: WindowOptions): Set<string> | null {
  const recycleMin = opts.recycleMin ?? RECYCLE_MIN_ROWS;
  if (opts.listLen < recycleMin) return null;

  const { nodes, heights } = opts;
  const live = new Set<string>(opts.always);
  if (opts.viewH <= 0) {
    for (const node of nodes) live.add(node.id);
    return live;
  }
  const overscan = opts.overscan ?? OVERSCAN_PX;
  /** Draw rows one way from `at`, which starts `from` pixels beyond the edge
   *  the walk sets out at, through the `view` ahead of it and the overscan
   *  past that. In the view a row not measured yet counts as a short one, so
   *  the view is filled whatever they turn out to be; past it as an average
   *  one, so a page read above draws the rows the reader is near, not all. */
  const walk = (at: number, step: 1 | -1, from: number, view: number) => {
    for (let y = from; at >= 0 && at < nodes.length && y <= view + overscan; at += step) {
      const { id } = nodes[at]!;
      live.add(id);
      y += heights.get(id) ?? (y < view ? ROW_MIN_PX : ROW_ESTIMATE_PX);
    }
  };
  // The first render of a conversation has no view of its own and sits at
  // the end, where every opening lands.
  if (!Number.isFinite(opts.scrollTop)) {
    walk(nodes.length - 1, -1, 0, opts.viewH);
    return live;
  }
  const { index, offset } = rowAt(nodes, heights, opts.scrollTop, opts.lead ?? LIST_LEAD_PX);
  walk(index, 1, -offset, opts.viewH);
  walk(index - 1, -1, offset, 0);
  return live;
}

/** Drop measurements when data pages are evicted, not just DOM rows. */
export function retainRowHeights(chatKey: string, ids: ReadonlySet<string>): void {
  heightsFor(chatKey);
  const heights = byChat.get(chatKey);
  if (!heights) return;
  for (const key of heights.keys()) {
    if (!ids.has(key)) heights.delete(key);
  }
  dirty.add(chatKey);
}
