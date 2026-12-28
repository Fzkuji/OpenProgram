/**
 * A workbench is a JSON Canvas 1.0 file (https://jsoncanvas.org/spec/1.0/),
 * the format Obsidian's Canvas reads and writes. Nodes are kept as the
 * objects the file holds: fields this code does not know about, and nodes
 * it cannot draw, are written back unchanged, so saving never loses what
 * another editor (or an agent) put there.
 *
 * Every operation here is pure: it returns a new document and leaves the
 * one it was given alone. Array order is z-order, first drawn first.
 */

import { translateText } from "../i18n/index.ts";

export type CanvasSide = "top" | "right" | "bottom" | "left";
export type CanvasEnd = "none" | "arrow";

export interface CanvasNodeBase {
  id: string;
  type: string;
  x: number;
  y: number;
  width: number;
  height: number;
  /** "1"–"6" (red, orange, yellow, green, cyan, purple) or a hex colour. */
  color?: string;
  [field: string]: unknown;
}
export interface CanvasTextNode extends CanvasNodeBase { type: "text"; text: string }
/** ``file`` is a path from the project root, as in an Obsidian vault. */
export interface CanvasFileNode extends CanvasNodeBase { type: "file"; file: string; subpath?: string }
export interface CanvasLinkNode extends CanvasNodeBase { type: "link"; url: string }
export interface CanvasGroupNode extends CanvasNodeBase { type: "group"; label?: string }
export type CanvasNode = CanvasTextNode | CanvasFileNode | CanvasLinkNode | CanvasGroupNode | CanvasNodeBase;

export interface CanvasEdge {
  id: string;
  fromNode: string;
  toNode: string;
  fromSide?: CanvasSide;
  toSide?: CanvasSide;
  fromEnd?: CanvasEnd;
  toEnd?: CanvasEnd;
  color?: string;
  label?: string;
  [field: string]: unknown;
}

export interface CanvasDoc {
  nodes: CanvasNode[];
  edges: CanvasEdge[];
  [field: string]: unknown;
}

export interface Rect { x: number; y: number; width: number; height: number }
export interface Point { x: number; y: number }

export const MIN_NODE_WIDTH = 80;
export const MIN_NODE_HEIGHT = 48;

export function emptyCanvas(): CanvasDoc {
  return { nodes: [], edges: [] };
}

/** An empty or blank file is an empty workbench; anything that is not a
 *  JSON object is refused rather than overwritten. */
export function parseCanvas(source: string): { doc: CanvasDoc; error: null } | { doc: null; error: string } {
  if (!source.trim()) return { doc: emptyCanvas(), error: null };
  let value: unknown;
  try {
    value = JSON.parse(source);
  } catch (failure) {
    return { doc: null, error: failure instanceof Error ? failure.message : String(failure) };
  }
  if (!value || typeof value !== "object" || Array.isArray(value)) return { doc: null, error: translateText("A canvas file holds one JSON object.", "画布文件只包含一个 JSON 对象。") };
  const raw = value as Record<string, unknown>;
  if (raw.nodes !== undefined && !Array.isArray(raw.nodes)) return { doc: null, error: translateText("\"nodes\" must be an array.", "“nodes”必须是数组。") };
  if (raw.edges !== undefined && !Array.isArray(raw.edges)) return { doc: null, error: translateText("\"edges\" must be an array.", "“edges”必须是数组。") };
  return { doc: { ...raw, nodes: (raw.nodes ?? []) as CanvasNode[], edges: (raw.edges ?? []) as CanvasEdge[] }, error: null };
}

/** Tab-indented, like Obsidian, so the file diffs line by line. */
export function serializeCanvas(doc: CanvasDoc): string {
  return `${JSON.stringify(doc, null, "\t")}\n`;
}

const finite = (value: unknown): value is number => typeof value === "number" && Number.isFinite(value);

/** A node the workbench can place: an id, a type and a finite rectangle. */
export function isDrawable(node: unknown): node is CanvasNode {
  if (!node || typeof node !== "object") return false;
  const n = node as Record<string, unknown>;
  return typeof n.id === "string" && typeof n.type === "string"
    && finite(n.x) && finite(n.y) && finite(n.width) && finite(n.height) && n.width > 0 && n.height > 0;
}

export function isTextNode(node: CanvasNode): node is CanvasTextNode { return node.type === "text"; }
export function isFileNode(node: CanvasNode): node is CanvasFileNode { return node.type === "file" && typeof node.file === "string"; }

/** JSON Canvas has no folder node: a folder is a file node whose path ends
 *  in "/" (other canvas apps show it as a file they cannot find). */
export function isFolderPath(path: string): boolean { return path.endsWith("/"); }
export function folderPath(path: string): string { return `${path.replace(/\/+$/, "")}/`; }
export function isLinkNode(node: CanvasNode): node is CanvasLinkNode { return node.type === "link" && typeof node.url === "string"; }
export function isGroupNode(node: CanvasNode): node is CanvasGroupNode { return node.type === "group"; }

export function drawableNodes(doc: CanvasDoc): CanvasNode[] {
  return doc.nodes.filter(isDrawable);
}

/** 16 hex characters, the shape of Obsidian's ids. */
export function newNodeId(taken?: Iterable<string>): string {
  const used = new Set(taken ?? []);
  for (;;) {
    const bytes = new Uint8Array(8);
    globalThis.crypto.getRandomValues(bytes);
    const id = Array.from(bytes, (b) => b.toString(16).padStart(2, "0")).join("");
    if (!used.has(id)) return id;
  }
}

function allIds(doc: CanvasDoc): string[] {
  return [...doc.nodes.map((n) => String((n as { id?: unknown }).id ?? "")), ...doc.edges.map((e) => String(e.id ?? ""))];
}

/** A node to add: position and id are chosen when left out. */
export interface NewNode { type: string; width: number; height: number; id?: string; x?: number; y?: number; [field: string]: unknown }

/** Adds nodes centred on ``at`` (one after another, stepped down and right
 *  so none lands exactly on another), returning the document and the ids. */
export function addNodes(doc: CanvasDoc, nodes: NewNode[], at: Point): { doc: CanvasDoc; ids: string[] } {
  const taken = new Set(allIds(doc));
  const origins = new Set(drawableNodes(doc).map((n) => `${Math.round(n.x)},${Math.round(n.y)}`));
  const added: CanvasNode[] = [];
  for (const node of nodes) {
    const id = node.id && !taken.has(node.id) ? node.id : newNodeId(taken);
    taken.add(id);
    let x = node.x ?? Math.round(at.x - node.width / 2);
    let y = node.y ?? Math.round(at.y - node.height / 2);
    if (node.x === undefined && node.y === undefined) {
      while (origins.has(`${x},${y}`)) { x += 32; y += 32; }
    }
    origins.add(`${x},${y}`);
    added.push({ ...node, id, x, y } as CanvasNode);
  }
  // Groups go under everything so they never cover what they hold.
  const groups = added.filter((n) => n.type === "group");
  const rest = added.filter((n) => n.type !== "group");
  return { doc: { ...doc, nodes: [...groups, ...doc.nodes, ...rest] }, ids: added.map((n) => n.id) };
}

export function updateNode(doc: CanvasDoc, id: string, patch: object): CanvasDoc {
  return { ...doc, nodes: doc.nodes.map((n) => (n as { id?: unknown }).id === id ? { ...n, ...patch, id } as CanvasNode : n) };
}

export function moveNodes(doc: CanvasDoc, ids: Iterable<string>, dx: number, dy: number): CanvasDoc {
  const moving = new Set(ids);
  if (!moving.size || (dx === 0 && dy === 0)) return doc;
  return {
    ...doc,
    nodes: doc.nodes.map((n) => isDrawable(n) && moving.has(n.id) ? { ...n, x: Math.round(n.x + dx), y: Math.round(n.y + dy) } : n),
  };
}

export type Corner = "nw" | "ne" | "sw" | "se";

/** The rectangle after dragging one corner by (dx, dy), never below the
 *  minimum size; the opposite corner stays where it was. */
export function resizedRect(rect: Rect, corner: Corner, dx: number, dy: number, keepRatio = false): Rect {
  const right = rect.x + rect.width;
  const bottom = rect.y + rect.height;
  const east = corner === "ne" || corner === "se";
  const south = corner === "sw" || corner === "se";
  let width = east ? rect.width + dx : rect.width - dx;
  let height = south ? rect.height + dy : rect.height - dy;
  if (keepRatio && rect.width > 0 && rect.height > 0) {
    // The side that changed more leads; the other follows the shape, and
    // neither goes under the smallest card.
    const byWidth = width / rect.width;
    const byHeight = height / rect.height;
    const scale = Math.max(Math.abs(byWidth - 1) >= Math.abs(byHeight - 1) ? byWidth : byHeight,
      MIN_NODE_WIDTH / rect.width, MIN_NODE_HEIGHT / rect.height);
    width = rect.width * scale;
    height = rect.height * scale;
  } else {
    width = Math.max(MIN_NODE_WIDTH, width);
    height = Math.max(MIN_NODE_HEIGHT, height);
  }
  const x = east ? rect.x : right - width;
  const y = south ? rect.y : bottom - height;
  return { x: Math.round(x), y: Math.round(y), width: Math.round(width), height: Math.round(height) };
}

/** A card for a picture of ``natural`` size: its shape, no larger than ``fit``. */
export function fittedSize(natural: { width: number; height: number }, fit: number): { width: number; height: number } {
  if (!(natural.width > 0) || !(natural.height > 0)) return { width: fit, height: fit };
  const scale = Math.min(1, fit / Math.max(natural.width, natural.height));
  const grow = Math.max(1, MIN_NODE_WIDTH / (natural.width * scale), MIN_NODE_HEIGHT / (natural.height * scale));
  return { width: Math.round(natural.width * scale * grow), height: Math.round(natural.height * scale * grow) };
}

/** Removes nodes and every edge that touched them. */
export function removeNodes(doc: CanvasDoc, ids: Iterable<string>): CanvasDoc {
  const gone = new Set(ids);
  if (!gone.size) return doc;
  return {
    ...doc,
    nodes: doc.nodes.filter((n) => !gone.has(String((n as { id?: unknown }).id))),
    edges: doc.edges.filter((e) => !gone.has(e.id) && !gone.has(e.fromNode) && !gone.has(e.toNode)),
  };
}

/** Moves nodes to the top of the stack, keeping groups below non-groups. */
export function bringToFront(doc: CanvasDoc, ids: Iterable<string>): CanvasDoc {
  const lifted = new Set(ids);
  const id = (n: CanvasNode) => String((n as { id?: unknown }).id);
  const stay = doc.nodes.filter((n) => !lifted.has(id(n)));
  const up = doc.nodes.filter((n) => lifted.has(id(n)));
  const lastGroup = stay.reduce((last, n, i) => n.type === "group" ? i : last, -1);
  const upGroups = up.filter((n) => n.type === "group");
  const upRest = up.filter((n) => n.type !== "group");
  const nodes = [...stay.slice(0, lastGroup + 1), ...upGroups, ...stay.slice(lastGroup + 1), ...upRest];
  return { ...doc, nodes };
}

export function rectOf(node: Rect): Rect {
  return { x: node.x, y: node.y, width: node.width, height: node.height };
}

export function contains(outer: Rect, inner: Rect): boolean {
  return inner.x >= outer.x && inner.y >= outer.y
    && inner.x + inner.width <= outer.x + outer.width && inner.y + inner.height <= outer.y + outer.height;
}

export function intersects(a: Rect, b: Rect): boolean {
  return a.x < b.x + b.width && b.x < a.x + a.width && a.y < b.y + b.height && b.y < a.y + a.height;
}

/** What moves when these nodes are dragged: the nodes themselves plus,
 *  for a group, everything lying wholly inside it (as Obsidian does). */
export function dragSet(doc: CanvasDoc, ids: Iterable<string>): string[] {
  const nodes = drawableNodes(doc);
  const out = new Set(ids);
  for (const group of nodes) {
    if (!out.has(group.id) || group.type !== "group") continue;
    for (const n of nodes) if (n.id !== group.id && contains(group, n)) out.add(n.id);
  }
  return [...out];
}

export function boundsOf(rects: Rect[]): Rect | null {
  if (!rects.length) return null;
  const x = Math.min(...rects.map((r) => r.x));
  const y = Math.min(...rects.map((r) => r.y));
  const right = Math.max(...rects.map((r) => r.x + r.width));
  const bottom = Math.max(...rects.map((r) => r.y + r.height));
  return { x, y, width: right - x, height: bottom - y };
}

export function sidePoint(rect: Rect, side: CanvasSide): Point {
  switch (side) {
    case "top": return { x: rect.x + rect.width / 2, y: rect.y };
    case "bottom": return { x: rect.x + rect.width / 2, y: rect.y + rect.height };
    case "left": return { x: rect.x, y: rect.y + rect.height / 2 };
    case "right": return { x: rect.x + rect.width, y: rect.y + rect.height / 2 };
  }
}

/** The side of ``rect`` that faces ``toward``. */
export function facingSide(rect: Rect, toward: Point): CanvasSide {
  const cx = rect.x + rect.width / 2;
  const cy = rect.y + rect.height / 2;
  const dx = (toward.x - cx) / Math.max(1, rect.width);
  const dy = (toward.y - cy) / Math.max(1, rect.height);
  if (Math.abs(dx) >= Math.abs(dy)) return dx >= 0 ? "right" : "left";
  return dy >= 0 ? "bottom" : "top";
}

export type NewEdge = Omit<CanvasEdge, "id" | "fromNode" | "toNode"> & { fromNode: string; toNode: string };

export function addEdge(doc: CanvasDoc, edge: NewEdge): CanvasDoc {
  if (edge.fromNode === edge.toNode) return doc;
  const duplicate = doc.edges.some((e) => e.fromNode === edge.fromNode && e.toNode === edge.toNode);
  if (duplicate) return doc;
  return { ...doc, edges: [...doc.edges, { ...edge, id: newNodeId(allIds(doc)) }] };
}

export function removeEdges(doc: CanvasDoc, ids: Iterable<string>): CanvasDoc {
  const gone = new Set(ids);
  return gone.size ? { ...doc, edges: doc.edges.filter((e) => !gone.has(e.id)) } : doc;
}

/** Updates one edge in place without mutating the input document. Keys explicitly
 *  set to `undefined` are removed from the resulting edge object. Unknown fields
 *  on the edge are preserved. */
export function updateEdge(doc: CanvasDoc, id: string, patch: Partial<Omit<CanvasEdge, "id">>): CanvasDoc {
  let changed = false;
  const edges = doc.edges.map((edge) => {
    if (edge.id !== id) return edge;
    changed = true;
    const next: Record<string, unknown> = { ...edge };
    for (const [key, value] of Object.entries(patch)) {
      if (key === "id") continue;
      if (value === undefined) delete next[key];
      else next[key] = value;
    }
    return next as CanvasEdge;
  });
  return changed ? { ...doc, edges } : doc;
}

/** Reverses an edge's direction (fromNode <-> toNode, fromSide <-> toSide,
 *  fromEnd <-> toEnd) while keeping its id, label, color, and unknown fields. */
export function reverseEdge(doc: CanvasDoc, id: string): CanvasDoc {
  let changed = false;
  const edges = doc.edges.map((edge) => {
    if (edge.id !== id) return edge;
    changed = true;
    const next: Record<string, unknown> = {
      ...edge,
      fromNode: edge.toNode,
      toNode: edge.fromNode,
    };
    const prevFromSide = edge.fromSide;
    const prevToSide = edge.toSide;
    if (prevToSide === undefined) delete next.fromSide;
    else next.fromSide = prevToSide;
    if (prevFromSide === undefined) delete next.toSide;
    else next.toSide = prevFromSide;
    const prevFromEnd = edge.fromEnd;
    const prevToEnd = edge.toEnd;
    if (prevToEnd === undefined) delete next.fromEnd;
    else next.fromEnd = prevToEnd;
    if (prevFromEnd === undefined) delete next.toEnd;
    else next.toEnd = prevFromEnd;
    return next as CanvasEdge;
  });
  return changed ? { ...doc, edges } : doc;
}

/** Cubic Bezier control points for an edge leaving `a` along `sa` and entering
 *  `b` along `sb`. Shared by the interactive board and the SVG exporter. */
export function edgeControlPoints(a: Point, sa: CanvasSide, b: Point, sb: CanvasSide): { c1: Point; c2: Point } {
  const reach = Math.max(40, Math.hypot(b.x - a.x, b.y - a.y) * 0.4);
  const out = (p: Point, side: CanvasSide): Point => ({
    x: p.x + (side === "right" ? reach : side === "left" ? -reach : 0),
    y: p.y + (side === "bottom" ? reach : side === "top" ? -reach : 0),
  });
  return { c1: out(a, sa), c2: out(b, sb) };
}

/** Exact point at t = 0.5 along the cubic Bezier edge curve. */
export function edgeMidpoint(a: Point, sa: CanvasSide, b: Point, sb: CanvasSide): Point {
  const { c1, c2 } = edgeControlPoints(a, sa, b, sb);
  return {
    x: 0.125 * a.x + 0.375 * c1.x + 0.375 * c2.x + 0.125 * b.x,
    y: 0.125 * a.y + 0.375 * c1.y + 0.375 * c2.y + 0.125 * b.y,
  };
}

/** Default grid snap step (matches the board dot grid). */
export const GRID_SIZE = 24;

export function snapValue(value: number, step = GRID_SIZE): number {
  if (!Number.isFinite(step) || step <= 0) return Math.round(value);
  return Math.round(value / step) * step;
}

export function snapRect(rect: Rect, step = GRID_SIZE): Rect {
  return {
    x: snapValue(rect.x, step),
    y: snapValue(rect.y, step),
    width: Math.max(MIN_NODE_WIDTH, snapValue(rect.width, step)),
    height: Math.max(MIN_NODE_HEIGHT, snapValue(rect.height, step)),
  };
}

/** Normalises any two opposite corners into a positive-size rectangle. */
export function normalizeRect(a: Point, b: Point): Rect {
  const x = Math.min(a.x, b.x);
  const y = Math.min(a.y, b.y);
  return { x, y, width: Math.abs(b.x - a.x), height: Math.abs(b.y - a.y) };
}

/** Returns ids of all drawable nodes whose rectangles intersect `marquee`. */
export function nodesInRect(doc: CanvasDoc, marquee: Rect): string[] {
  return drawableNodes(doc).filter((n) => intersects(n, marquee)).map((n) => n.id);
}

export interface AlignmentGuide {
  axis: "x" | "y";
  /** World-space x (for vertical guide) or y (for horizontal guide). */
  value: number;
  /** Spanning interval along the perpendicular axis. */
  from: number;
  to: number;
}

/** Finds smart alignment guides matching `movingBounds` against `siblings`
 *  (left/centerX/right and top/centerY/bottom) within `threshold` world units.
 *  Returns the snap delta `(dx, dy)` and world-space guide segments to draw. */
export function computeSnapGuides(
  movingBounds: Rect,
  siblings: Rect[],
  threshold = 6,
): { dx: number; dy: number; guides: AlignmentGuide[] } {
  if (!siblings.length || threshold <= 0) return { dx: 0, dy: 0, guides: [] };

  const xAnchors = [movingBounds.x, movingBounds.x + movingBounds.width / 2, movingBounds.x + movingBounds.width];
  const yAnchors = [movingBounds.y, movingBounds.y + movingBounds.height / 2, movingBounds.y + movingBounds.height];

  let bestDx: number | null = null;
  let bestXDist = threshold + Number.EPSILON;
  let bestXValue = 0;

  let bestDy: number | null = null;
  let bestYDist = threshold + Number.EPSILON;
  let bestYValue = 0;

  for (const sib of siblings) {
    const sx = [sib.x, sib.x + sib.width / 2, sib.x + sib.width];
    for (const ma of xAnchors) {
      for (const sa of sx) {
        const delta = sa - ma;
        const dist = Math.abs(delta);
        if (dist <= threshold && dist < bestXDist) {
          bestXDist = dist;
          bestDx = delta;
          bestXValue = sa;
        }
      }
    }
    const sy = [sib.y, sib.y + sib.height / 2, sib.y + sib.height];
    for (const ma of yAnchors) {
      for (const sa of sy) {
        const delta = sa - ma;
        const dist = Math.abs(delta);
        if (dist <= threshold && dist < bestYDist) {
          bestYDist = dist;
          bestDy = delta;
          bestYValue = sa;
        }
      }
    }
  }

  const dx = bestDx ?? 0;
  const dy = bestDy ?? 0;
  const snapped: Rect = {
    x: movingBounds.x + dx,
    y: movingBounds.y + dy,
    width: movingBounds.width,
    height: movingBounds.height,
  };
  const guides: AlignmentGuide[] = [];
  const eps = 0.5;

  if (bestDx !== null) {
    let from = snapped.y;
    let to = snapped.y + snapped.height;
    for (const sib of siblings) {
      const sx = [sib.x, sib.x + sib.width / 2, sib.x + sib.width];
      if (sx.some((v) => Math.abs(v - bestXValue) <= eps)) {
        from = Math.min(from, sib.y);
        to = Math.max(to, sib.y + sib.height);
      }
    }
    guides.push({ axis: "x", value: bestXValue, from, to });
  }

  if (bestDy !== null) {
    let from = snapped.x;
    let to = snapped.x + snapped.width;
    for (const sib of siblings) {
      const sy = [sib.y, sib.y + sib.height / 2, sib.y + sib.height];
      if (sy.some((v) => Math.abs(v - bestYValue) <= eps)) {
        from = Math.min(from, sib.x);
        to = Math.max(to, sib.x + sib.width);
      }
    }
    guides.push({ axis: "y", value: bestYValue, from, to });
  }

  return { dx, dy, guides };
}

export type AlignMode = "left" | "centerH" | "right" | "top" | "centerV" | "bottom";
export type DistributeAxis = "horizontal" | "vertical";

/** Aligns 2 or more selected drawable nodes relative to their shared bounding box. */
export function alignNodes(doc: CanvasDoc, ids: Iterable<string>, mode: AlignMode): CanvasDoc {
  const picked = new Set(ids);
  const targets = drawableNodes(doc).filter((n) => picked.has(n.id));
  if (targets.length < 2) return doc;
  const box = boundsOf(targets);
  if (!box) return doc;
  const centerX = box.x + box.width / 2;
  const centerY = box.y + box.height / 2;
  const updates = new Map<string, { x: number; y: number }>();
  for (const n of targets) {
    let x = n.x;
    let y = n.y;
    switch (mode) {
      case "left": x = box.x; break;
      case "centerH": x = centerX - n.width / 2; break;
      case "right": x = box.x + box.width - n.width; break;
      case "top": y = box.y; break;
      case "centerV": y = centerY - n.height / 2; break;
      case "bottom": y = box.y + box.height - n.height; break;
    }
    updates.set(n.id, { x: Math.round(x), y: Math.round(y) });
  }
  return {
    ...doc,
    nodes: doc.nodes.map((n) => {
      const next = isDrawable(n) ? updates.get(n.id) : undefined;
      return next ? { ...n, x: next.x, y: next.y } : n;
    }),
  };
}

/** Distributes 3 or more selected drawable nodes with equal spacing along an axis,
 *  keeping the outermost nodes anchored. */
export function distributeNodes(doc: CanvasDoc, ids: Iterable<string>, axis: DistributeAxis): CanvasDoc {
  const picked = new Set(ids);
  const targets = drawableNodes(doc).filter((n) => picked.has(n.id));
  if (targets.length < 3) return doc;
  const horiz = axis === "horizontal";
  const sorted = [...targets].sort((a, b) => horiz ? (a.x - b.x) || (a.y - b.y) : (a.y - b.y) || (a.x - b.x));
  const first = sorted[0];
  const last = sorted[sorted.length - 1];
  const span = horiz ? (last.x + last.width) - first.x : (last.y + last.height) - first.y;
  const totalSize = sorted.reduce((sum, n) => sum + (horiz ? n.width : n.height), 0);
  const gap = (span - totalSize) / (sorted.length - 1);
  const updates = new Map<string, { x: number; y: number }>();
  let cursor = horiz ? first.x : first.y;
  for (let i = 0; i < sorted.length; i += 1) {
    const n = sorted[i];
    if (i === 0) {
      updates.set(n.id, { x: n.x, y: n.y });
      cursor += (horiz ? n.width : n.height) + gap;
    } else if (i === sorted.length - 1) {
      updates.set(n.id, { x: n.x, y: n.y });
    } else {
      updates.set(n.id, horiz ? { x: Math.round(cursor), y: n.y } : { x: n.x, y: Math.round(cursor) });
      cursor += (horiz ? n.width : n.height) + gap;
    }
  }
  return {
    ...doc,
    nodes: doc.nodes.map((n) => {
      const next = isDrawable(n) ? updates.get(n.id) : undefined;
      return next ? { ...n, x: next.x, y: next.y } : n;
    }),
  };
}

export interface CanvasClipboard {
  nodes: CanvasNode[];
  edges: CanvasEdge[];
}

function cloneJson<T>(value: T): T {
  return JSON.parse(JSON.stringify(value)) as T;
}

/** Extracts selected drawable nodes and any edges whose endpoints are both inside
 *  the selection, deep-cloned so subsequent edits never alias the source doc. */
export function extractSubgraph(doc: CanvasDoc, ids: Iterable<string>): CanvasClipboard {
  const picked = new Set(ids);
  const nodes = drawableNodes(doc).filter((n) => picked.has(n.id)).map((n) => cloneJson(n));
  const nodeIds = new Set(nodes.map((n) => n.id));
  const edges = doc.edges
    .filter((e) => nodeIds.has(e.fromNode) && nodeIds.has(e.toNode))
    .map((e) => cloneJson(e));
  return { nodes, edges };
}

/** Validates untrusted JSON parsed from the clipboard as a CanvasClipboard payload. */
export function parseClipboard(raw: string): CanvasClipboard | null {
  if (!raw.trim()) return null;
  let value: unknown;
  try {
    value = JSON.parse(raw);
  } catch {
    return null;
  }
  if (!value || typeof value !== "object" || Array.isArray(value)) return null;
  const obj = value as Record<string, unknown>;
  if (!Array.isArray(obj.nodes) || !Array.isArray(obj.edges)) return null;
  const nodes = obj.nodes.filter(isDrawable);
  if (!nodes.length) return null;
  const edges = obj.edges.filter((e): e is CanvasEdge => Boolean(
    e && typeof e === "object"
    && typeof (e as CanvasEdge).fromNode === "string"
    && typeof (e as CanvasEdge).toNode === "string",
  ));
  return { nodes, edges };
}

/** Inserts cloned nodes and internal edges into `doc` with fresh unique ids.
 *  When `at` is supplied, centers the inserted nodes' bounding box on `at`;
 *  otherwise shifts them by `offset` (default `{ x: 32, y: 32 }`). */
export function insertClipboard(
  doc: CanvasDoc,
  clip: CanvasClipboard,
  options?: { offset?: Point; at?: Point },
): { doc: CanvasDoc; ids: string[] } {
  const sourceNodes = clip.nodes.filter(isDrawable);
  if (!sourceNodes.length) return { doc, ids: [] };
  const taken = new Set(allIds(doc));
  const idMap = new Map<string, string>();
  const box = boundsOf(sourceNodes);
  const dx = options?.at && box ? Math.round(options.at.x - (box.x + box.width / 2)) : Math.round(options?.offset?.x ?? 32);
  const dy = options?.at && box ? Math.round(options.at.y - (box.y + box.height / 2)) : Math.round(options?.offset?.y ?? 32);

  const addedNodes: CanvasNode[] = sourceNodes.map((node) => {
    const id = newNodeId(taken);
    taken.add(id);
    idMap.set(node.id, id);
    return { ...cloneJson(node), id, x: Math.round(node.x + dx), y: Math.round(node.y + dy) };
  });

  const addedEdges: CanvasEdge[] = [];
  for (const edge of clip.edges) {
    const fromNode = idMap.get(edge.fromNode);
    const toNode = idMap.get(edge.toNode);
    if (!fromNode || !toNode) continue;
    const id = newNodeId(taken);
    taken.add(id);
    addedEdges.push({ ...cloneJson(edge), id, fromNode, toNode });
  }

  const groups = addedNodes.filter((n) => n.type === "group");
  const rest = addedNodes.filter((n) => n.type !== "group");
  return {
    doc: {
      ...doc,
      nodes: [...groups, ...doc.nodes, ...rest],
      edges: [...doc.edges, ...addedEdges],
    },
    ids: addedNodes.map((n) => n.id),
  };
}

/** Duplicates the given nodes (and internal edges connecting them), offset by
 *  `(32, 32)` by default, preserving all unknown fields. */
export function duplicateNodes(doc: CanvasDoc, ids: Iterable<string>, offset: Point = { x: 32, y: 32 }): { doc: CanvasDoc; ids: string[] } {
  return insertClipboard(doc, extractSubgraph(doc, ids), { offset });
}

/** Filters drawable nodes by title, text, file path, URL, group/terminal label,
 *  custom title, cwd, or node type (case-insensitive substring match). */
export function searchNodes(doc: CanvasDoc, query: string): CanvasNode[] {
  const nodes = drawableNodes(doc);
  const needle = query.trim().toLowerCase();
  if (!needle) return [...nodes].reverse();
  return [...nodes].reverse().filter((node) => {
    const haystacks: string[] = [nodeTitle(node), node.type];
    if (isTextNode(node) && typeof node.text === "string") haystacks.push(node.text);
    if (isFileNode(node)) haystacks.push(node.file);
    if (isLinkNode(node)) haystacks.push(node.url);
    if (typeof node.label === "string") haystacks.push(node.label);
    if (typeof node.title === "string") haystacks.push(node.title);
    if (typeof node.cwd === "string") haystacks.push(node.cwd);
    if (typeof node.sessionId === "string") haystacks.push(node.sessionId);
    return haystacks.some((s) => s.toLowerCase().includes(needle));
  });
}

/** The six preset colours of the spec, by number. */
export const PRESET_COLORS = ["1", "2", "3", "4", "5", "6"] as const;

/** A short name for a node, as its card title shows it. */
export function nodeTitle(node: CanvasNode): string {
  if (isFileNode(node)) return node.file.replace(/\/+$/, "").split("/").pop() || node.file;
  if (isLinkNode(node)) {
    try { return new URL(node.url).hostname || node.url; } catch { return node.url; }
  }
  if (isGroupNode(node)) return typeof node.label === "string" ? node.label : "";
  if (isTextNode(node)) return String(node.text ?? "").split("\n").find((line) => line.trim())?.replace(/^#+\s*/, "").slice(0, 60) ?? "";
  if (typeof node.title === "string" && node.title.trim()) return node.title.trim();
  if (typeof node.label === "string" && node.label.trim()) return node.label.trim();
  return node.type;
}
