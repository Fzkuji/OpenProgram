/**
 * Pure types and live-update pub-sub for the center `run` tab.
 *
 * `tree_update` frames arrive over the shared WebSocket inside `chat_response`
 * envelopes (frames/chat.ts). The `run` tab subscribes here so it updates
 * node-by-node during a live run without polling on a tight timer.
 */
import type { TNode } from "../../components/chat/messages/execution/tree-types.ts";

export interface RunDagGraphNode {
  id: string;
  predecessor?: string | null;
  caller?: string | null;
  role?: string | null;
  name?: string | null;
  display?: string | null;
  status?: string | null;
  is_error?: boolean;
  _tier?: number;
  _depth?: number;
  _lane?: number;
  branch_name?: string;
  created_at?: number;
}

export interface RunRootSummary {
  id: string;
  name: string;
  status: string;
  duration_ms?: number;
  start_time?: number;
}

export interface RunDagSummary {
  total: number;
  running: number;
  completed: number;
  error: number;
  interrupted: number;
  paused: number;
  duration_ms: number;
}

export interface RunDagPayload {
  ok: boolean;
  session_id: string;
  root_node_id: string | null;
  mode: "run" | "session";
  tree: TNode | null;
  graph: RunDagGraphNode[];
  runs: RunRootSummary[];
  summary: RunDagSummary;
  truncated?: boolean;
  error?: string;
}

export interface RunDagTreeUpdateEvent {
  sessionId: string;
  msgId?: string;
  funcName?: string;
  tree: TNode;
}

type RunDagListener = (event: RunDagTreeUpdateEvent) => void;

const listeners = new Set<RunDagListener>();

export function subscribeRunDagUpdate(listener: RunDagListener): () => void {
  listeners.add(listener);
  return () => {
    listeners.delete(listener);
  };
}

export function emitRunDagUpdate(event: RunDagTreeUpdateEvent): void {
  for (const listener of listeners) {
    try {
      listener(event);
    } catch {
      /* isolate listener errors */
    }
  }
}

export interface RunDagTurnEndEvent {
  sessionId: string;
  msgId?: string;
  type: "result" | "error" | "cancelled";
}

type RunDagTurnEndListener = (event: RunDagTurnEndEvent) => void;

const turnEndListeners = new Set<RunDagTurnEndListener>();

export function subscribeRunDagTurnEnd(listener: RunDagTurnEndListener): () => void {
  turnEndListeners.add(listener);
  return () => {
    turnEndListeners.delete(listener);
  };
}

export function emitRunDagTurnEnd(event: RunDagTurnEndEvent): void {
  for (const listener of turnEndListeners) {
    try {
      listener(event);
    } catch {
      /* isolate listener errors */
    }
  }
}
