/**
 * Deterministic layered layout and summary helpers for the `run` tab DAG.
 *
 * Pure TypeScript (zero DOM / React imports) so it is directly unit-testable
 * in Node. Walks a projected `TNode` execution tree (`projections/dag.py`)
 * and enriches node coordinates/metadata using optional `graph/builder.py`
 * structural rows.
 */
import type { TNode } from "../../components/chat/messages/execution/tree-types.ts";
import type { RunDagGraphNode, RunDagSummary } from "./run-dag-events.ts";

export interface PositionedRunNode {
  id: string;
  parentId: string | null;
  depth: number;
  x: number;
  y: number;
  width: number;
  height: number;
  node: TNode;
  lane?: number;
  childIds: string[];
  statusTone: "running" | "completed" | "error" | "interrupted" | "paused";
  kindLabel: string;
  preview: string;
}

export interface RunDagEdge {
  id: string;
  fromId: string;
  toId: string;
  x1: number;
  y1: number;
  x2: number;
  y2: number;
  active: boolean;
  error: boolean;
}

export interface RunDagLayout {
  nodes: PositionedRunNode[];
  edges: RunDagEdge[];
  byId: Map<string, PositionedRunNode>;
  width: number;
  height: number;
  summary: RunDagSummary;
}

export const NODE_WIDTH = 220;
export const NODE_HEIGHT = 68;
export const COL_GAP = 56;
export const ROW_GAP = 22;
export const CANVAS_PAD = 32;

export function normalizeRunStatus(status?: string): PositionedRunNode["statusTone"] {
  const s = (status || "completed").toLowerCase();
  if (s === "running" || s === "queued" || s === "pending" || s === "cancelling") return "running";
  if (s === "error" || s === "failed") return "error";
  if (s === "interrupted") return "interrupted";
  if (s === "paused") return "paused";
  return "completed";
}

export function nodeKindLabel(node: TNode): string {
  const t = (node.node_type || "").toLowerCase();
  if (t === "root") return "root";
  if (t === "user") return "user";
  if (t === "llm" || t === "exec") return "llm";
  if (t === "code" || t === "tool") return "code";
  return node.children?.length ? "call" : "step";
}

export function summarizeRunTree(tree: TNode | null): RunDagSummary {
  const summary: RunDagSummary = {
    total: 0,
    running: 0,
    completed: 0,
    error: 0,
    interrupted: 0,
    paused: 0,
    duration_ms: 0,
  };
  if (!tree) return summary;
  const walk = (node: TNode) => {
    summary.total += 1;
    const tone = normalizeRunStatus(node.status);
    summary[tone] += 1;
    if (typeof node.duration_ms === "number" && Number.isFinite(node.duration_ms) && node.duration_ms >= 0) {
      summary.duration_ms = Math.max(summary.duration_ms, Math.round(node.duration_ms));
    }
    for (const child of node.children ?? []) walk(child);
  };
  walk(tree);
  return summary;
}

export function formatIoValue(value: unknown): string {
  if (value === undefined || value === null) return "";
  if (typeof value === "string") return value;
  try {
    return JSON.stringify(value, null, 2);
  } catch {
    return String(value);
  }
}

function previewTextOf(node: TNode): string {
  const raw = node.error
    ?? (typeof node.output === "string" && node.output.trim() ? node.output : undefined)
    ?? (typeof node.stream_preview === "string" && node.stream_preview.trim() ? node.stream_preview : undefined)
    ?? (typeof node.raw_reply === "string" && node.raw_reply.trim() ? node.raw_reply : undefined)
    ?? "";
  const compact = String(raw).replace(/\s+/g, " ").trim();
  if (compact) return compact.length > 68 ? `${compact.slice(0, 67)}…` : compact;
  if (node.params && typeof node.params === "object") {
    const keys = Object.keys(node.params).filter((k) => k !== "_content");
    if (keys.length > 0) return keys.slice(0, 3).join(", ");
  }
  return "";
}

/**
 * Lay out a projected `TNode` tree left-to-right by depth. Each leaf occupies
 * one row; parent nodes vertically center over their children so subtrees
 * never overlap and reading order matches execution order top-to-bottom.
 */
export function layoutRunDag(
  tree: TNode | null,
  graphRows: readonly RunDagGraphNode[] = [],
): RunDagLayout {
  const empty: RunDagLayout = {
    nodes: [],
    edges: [],
    byId: new Map(),
    width: 0,
    height: 0,
    summary: summarizeRunTree(null),
  };
  if (!tree) return empty;

  const laneById = new Map<string, number>();
  for (const row of graphRows) {
    if (typeof row.id === "string" && typeof row._lane === "number") {
      laneById.set(row.id, row._lane);
    }
  }

  const seenIds = new Set<string>();
  let fallbackSeq = 0;
  const assignId = (node: TNode): string => {
    const raw = typeof node.path === "string" && node.path.trim() ? node.path.trim() : "";
    let candidate = raw || `node_${fallbackSeq++}`;
    while (seenIds.has(candidate)) candidate = `${candidate}_${fallbackSeq++}`;
    seenIds.add(candidate);
    return candidate;
  };

  interface BuildNode {
    id: string;
    parentId: string | null;
    depth: number;
    rowY: number;
    node: TNode;
    children: BuildNode[];
  }

  let nextRow = 0;
  let maxDepth = 0;

  const build = (node: TNode, parentId: string | null, depth: number): BuildNode => {
    const id = assignId(node);
    if (depth > maxDepth) maxDepth = depth;
    const rawKids = Array.isArray(node.children) ? node.children : [];
    const children = rawKids.map((child) => build(child, id, depth + 1));
    let rowY: number;
    if (children.length === 0) {
      rowY = nextRow * (NODE_HEIGHT + ROW_GAP);
      nextRow += 1;
    } else {
      const first = children[0].rowY;
      const last = children[children.length - 1].rowY;
      rowY = (first + last) / 2;
    }
    return { id, parentId, depth, rowY, node, children };
  };

  const root = build(tree, null, 0);
  const nodes: PositionedRunNode[] = [];
  const edges: RunDagEdge[] = [];
  const byId = new Map<string, PositionedRunNode>();

  const collect = (item: BuildNode) => {
    const x = CANVAS_PAD + item.depth * (NODE_WIDTH + COL_GAP);
    const y = CANVAS_PAD + item.rowY;
    const statusTone = normalizeRunStatus(item.node.status);
    const positioned: PositionedRunNode = {
      id: item.id,
      parentId: item.parentId,
      depth: item.depth,
      x,
      y,
      width: NODE_WIDTH,
      height: NODE_HEIGHT,
      node: item.node,
      lane: laneById.get(item.id),
      childIds: item.children.map((c) => c.id),
      statusTone,
      kindLabel: nodeKindLabel(item.node),
      preview: previewTextOf(item.node),
    };
    nodes.push(positioned);
    byId.set(positioned.id, positioned);
    for (const child of item.children) {
      collect(child);
      const target = byId.get(child.id)!;
      edges.push({
        id: `${positioned.id}->${target.id}`,
        fromId: positioned.id,
        toId: target.id,
        x1: positioned.x + positioned.width,
        y1: positioned.y + positioned.height / 2,
        x2: target.x,
        y2: target.y + target.height / 2,
        active: target.statusTone === "running",
        error: target.statusTone === "error",
      });
    }
  };

  collect(root);
  const width = CANVAS_PAD * 2 + (maxDepth + 1) * NODE_WIDTH + maxDepth * COL_GAP;
  const maxRowBottom = nodes.reduce((max, n) => Math.max(max, n.y + n.height), 0);
  const height = maxRowBottom + CANVAS_PAD;

  return {
    nodes,
    edges,
    byId,
    width,
    height,
    summary: summarizeRunTree(tree),
  };
}

/** Collect ancestor and direct-child edge ids connected to `selectedId`. */
export function relatedEdgeIds(layout: RunDagLayout, selectedId: string | null): Set<string> {
  const result = new Set<string>();
  if (!selectedId) return result;
  const node = layout.byId.get(selectedId);
  if (!node) return result;
  // Highlight direct children edges
  for (const childId of node.childIds) result.add(`${node.id}->${childId}`);
  // Highlight path back to root
  let cur: PositionedRunNode | undefined = node;
  const visited = new Set<string>();
  while (cur?.parentId && !visited.has(cur.id)) {
    visited.add(cur.id);
    result.add(`${cur.parentId}->${cur.id}`);
    cur = layout.byId.get(cur.parentId);
  }
  return result;
}
