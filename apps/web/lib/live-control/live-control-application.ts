/**
 * Live Control is the built-in application `live_control`
 * (openprogram/programs/applications/live_control). UI triggers are shown only
 * while it is enabled; disabled, `/api/live-control/*` returns 404.
 */
import type { BuiltinApplication } from "@/lib/net/applications";

export const LIVE_CONTROL_APPLICATION = "live_control";

export type LiveControlMode = "dry-run" | "background" | "drive";

export const DEFAULT_LIVE_CONTROL_MODE: LiveControlMode = "background";

/** Resolve the initial Live Control mode on HUD open.
 * Remembers `background` or `dry-run` (Guide); never remembers or auto-starts `drive`.
 */
export function resolveInitialLiveControlMode(
  queryMode: string | null | undefined,
  savedMode: string | null | undefined,
): LiveControlMode {
  if (queryMode === "dry-run" || queryMode === "background") return queryMode;
  if (savedMode === "dry-run" || savedMode === "background") return savedMode;
  return DEFAULT_LIVE_CONTROL_MODE;
}

/** What the user is told about a step or about held keys: a code (live-control-text.ts), and the program or the keys. */
export interface LiveControlNotice {
  code: string;
  app: string;
  at: number;
}

/** The task an Agent does in the conversation, or did last. */
export interface LiveControlJob {
  id: string;
  /** `done`: it gave its answer; `asking`: the answer is a question. */
  status: "queued" | "running" | "done" | "asking" | "failed" | "stopped";
  /** What it does now, as a short command (live-control-text.ts). */
  doing: string;
  /** Its question, its last words or the reason, shortened; only while it is `asking` or `failed`. */
  text?: string;
  conversation: string;
  /** The name of the model that does it in place of the one picked for the conversation. */
  stand_in?: string;
}

/** Whether the task is still being worked on. */
export function liveControlJobRuns(job: LiveControlJob | null | undefined): boolean {
  return job?.status === "queued" || job?.status === "running";
}

/** One entry of the conversation with Live Control, oldest first. */
export interface LiveControlTalkEntry {
  /** The same for as long as its text grows. */
  id: number | string;
  role: "user" | "assistant" | "step";
  /** What was said; of a step, its command line. */
  text: string;
  ok?: boolean;
  /** How many steps in a row it stands for. */
  count?: number;
  /** The name of the control the step was for. */
  label?: string;
}

export interface LiveControlSnapshot {
  id: string;
  state: "connecting" | "idle" | "listening" | "working" | "paused" | "stopped" | "error";
  mode: LiveControlMode;
  transport?: "cascaded" | "realtime";
  ambient_filter?: boolean;
  drive_consent: boolean;
  target_app?: string | null;
  display_id?: number | null;
  /** The model that does the work. */
  planner_model: string;
  decider_model: string;
  /** What was said and done, at most the newest 30. */
  talk: LiveControlTalkEntry[];
  /** The conversation all of it is kept in; empty until something was said, where none was open. */
  conversation: string;
  /** The newest one; null when there was none. */
  job: LiveControlJob | null;
  /** A sentence, or a code (live-control-text.ts). */
  error?: string | null;
  /** The live voice connection has failed for good. */
  reconnectable?: boolean;
  /** What paused it; empty while it is not paused. */
  paused_by?: "user" | "voice_command" | "escape" | "";
  notice?: LiveControlNotice | null;
}

/** Whether the listed built-in applications have live_control enabled. */
export function liveControlEnabled(builtin: readonly BuiltinApplication[]): boolean {
  return builtin.some((application) => application.id === LIVE_CONTROL_APPLICATION && application.enabled);
}
