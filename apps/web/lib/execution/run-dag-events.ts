/**
 * Pure types and live-update pub-sub for the center `run` tab.
 *
 * A running turn or Program reaches the page as `transcript_update` frames
 * (frames/transcripts.ts). The `run` tab hears of each one here and reads its
 * graph again, at most every half second.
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

type RunDagListener = (sessionId: string) => void;

const listeners = new Set<RunDagListener>();

/** Hear that something in a conversation changed, and its graph with it. */
export function subscribeRunDagUpdate(listener: RunDagListener): () => void {
  listeners.add(listener);
  return () => {
    listeners.delete(listener);
  };
}

export function emitRunDagUpdate(sessionId: string): void {
  for (const listener of listeners) {
    try {
      listener(sessionId);
    } catch {
      /* isolate listener errors */
    }
  }
}

/** Reads again after a change: `gapMs` after the first one, never two at a
 *  time. A change does not put off a read that is due, so a run that writes
 *  without a pause is still shown as it goes. */
export function createLiveReader(read: () => Promise<unknown>, gapMs = 500): { request(): void; stop(): void } {
  let timer: ReturnType<typeof setTimeout> | undefined;
  let reading = false;
  let again = false;
  let stopped = false;
  const request = () => {
    if (stopped || timer !== undefined) return;
    if (reading) { again = true; return; }
    timer = setTimeout(() => {
      timer = undefined;
      reading = true;
      void read().catch(() => undefined).then(() => {
        reading = false;
        if (!again) return;
        again = false;
        request();
      });
    }, gapMs);
  };
  return { request, stop: () => { stopped = true; clearTimeout(timer); } };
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
