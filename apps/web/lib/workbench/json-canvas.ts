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
  return node.type;
}
