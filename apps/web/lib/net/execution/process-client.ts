import type { OutputAnswer } from "@/lib/execution/program-output";
import { jsonFetch } from "../fetch-client";

export type ActiveToolCall = {
  id: string; execution_id: string; session_id: string; tool_call_id?: string | null;
  name: string; description: string; command: string; prompt?: string; started_at: number;
  status: "running" | "unknown";
};

export type ManagedProcess = {
  id: string;
  session_id: string | null;
  execution_id: string | null;
  tool_call_id?: string | null;
  command: string;
  display?: { name: string; kind: "executable" | "script" | "module" | "snippet" | "unknown" };
  cwd: string | null;
  status: string;
  started_at: number;
  ended_at: number | null;
  pid: number | null;
  exit_code: number | null;
  backend_id: string;
  truncated: boolean;
  can_stop?: boolean;
  /** Started with a pseudo-terminal, so its output carries terminal control codes. */
  tty?: boolean;
  /** A bash call returned while it was still running: a background terminal. */
  background?: boolean;
  /** What the command does, in the model's words ("Evaluate 100 samples"). */
  title?: string | null;
  /** The page a web preview serves, once its server answers. */
  page?: string | null;
  /** How far it is, read from its output (openprogram/host/processes/progress.py). */
  progress?: ProcessProgress | null;
  /** The last line of output with text, without escape codes. */
  last_line?: string | null;
  /** The images of a tool call's result, as files of the conversation. */
  images?: { path: string; mime: string }[];
  /** The sub-agents its execution is part of, nearest first; on a listed program only. */
  sub_agents?: string[];
};

/** ``current`` of ``total``; ``total`` null means the amount is unknown. */
export type ProcessProgress = {
  source: "marker" | "osc" | "bar" | "counter";
  state: "normal" | "error" | "paused" | "indeterminate";
  current: number | null;
  total: number | null;
  /** What is counted ("samples", "epochs") or, for a bar, its description. */
  label?: string | null;
  unit?: string | null;
  /** Items per second and seconds left, when known. */
  rate?: number | null;
  eta?: number | null;
  updated_at: number;
};
export const processIsActive = (process: ManagedProcess) =>
  ["starting", "running", "stopping", "unknown"].includes(process.status);
/** The programs going now and the calls not returned yet. */
export const getSessionProcesses = (sessionId: string, signal?: AbortSignal) =>
  jsonFetch<{ items: ManagedProcess[]; calls?: ActiveToolCall[]; now: number }>(`/api/session/${encodeURIComponent(sessionId)}/processes`, { signal, cache: "no-store" });
/** A program's record, and its output from byte `from` on. */
export const getProcess = (id: string, from: number, signal?: AbortSignal, sessionId?: string | null) =>
  jsonFetch<{ process: ManagedProcess } & OutputAnswer>(`/api/process/${encodeURIComponent(id)}?from=${from}${sessionId ? `&session_id=${encodeURIComponent(sessionId)}` : ""}`, { signal, cache: "no-store" });
export const stopProcess = (id: string, sessionId?: string | null) =>
  jsonFetch<{ process: ManagedProcess }>(`/api/process/${encodeURIComponent(id)}/stop${sessionId ? `?session_id=${encodeURIComponent(sessionId)}` : ""}`, { method: "POST", body: JSON.stringify({}), headers: { "Content-Type": "application/json" } });
