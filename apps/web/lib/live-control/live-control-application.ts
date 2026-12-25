/**
 * Live Control is the built-in application `live_control`
 * (openprogram/programs/applications/live_control). UI triggers are shown only
 * while it is enabled; disabled, `/api/live-control/*` returns 404.
 */
import type { BuiltinApplication } from "@/lib/net/applications";

export const LIVE_CONTROL_APPLICATION = "live_control";

export type LiveControlMode = "dry-run" | "background" | "drive";

export const DEFAULT_LIVE_CONTROL_MODE: LiveControlMode = "background";

export interface LiveControlNeedsDrive {
  command: string;
  error?: string;
  at?: number;
}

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

export interface LiveControlStep {
  command: string;
  verb: string;
  via: string;
  ok: boolean;
  error?: string | null;
  needs_drive?: boolean;
  spoken?: string | null;
  timing?: { total_ms?: number } | null;
  at?: number;
}

export interface LiveControlConfirmation {
  id: string;
  command: string;
  reason: string;
  risk?: number | null;
  /** Why a single step is asked about (live-control-text.ts), and the button or the keys it is about. */
  code?: string;
  detail?: string;
  /** "program": whether Live Control may operate `app` at all, asked before its first step there. */
  kind?: "program";
  app?: string;
  /** Whether a permission rule can keep the answer for later sessions. */
  can_always?: boolean;
  deadline_at: number;
  timeout_s: number;
}

export interface LiveControlSnapshot {
  id: string;
  state: "idle" | "listening" | "thinking" | "working" | "confirming" | "paused" | "stopped" | "error";
  mode: LiveControlMode;
  transport?: "cascaded" | "realtime";
  ambient_filter?: boolean;
  drive_consent: boolean;
  target_app?: string | null;
  display_id?: number | null;
  planner_model: string;
  decider_model: string;
  task: string;
  spoken?: string;
  error?: string | null;
  steps: LiveControlStep[];
  pending_confirmations: LiveControlConfirmation[];
  needs_drive?: LiveControlNeedsDrive | null;
  notice?: LiveControlNotice | null;
  last_timing?: { total_ms?: number } | null;
  frames_captured?: number;
}

/** Whether the listed built-in applications have live_control enabled. */
export function liveControlEnabled(builtin: readonly BuiltinApplication[]): boolean {
  return builtin.some((application) => application.id === LIVE_CONTROL_APPLICATION && application.enabled);
}

/** Remaining whole seconds (0..timeout) for an active confirmation pill. */
export function remainingConfirmSeconds(confirmation: Pick<LiveControlConfirmation, "deadline_at">, nowMs = Date.now()): number {
  const remaining = Math.ceil(confirmation.deadline_at - nowMs / 1000);
  return Math.max(0, remaining);
}

/** Compute the floating HUD height (excluding outer shadow gutter) for its current sections. */
export function computeHudHeight(
  snapshot: Pick<LiveControlSnapshot, "pending_confirmations" | "steps"> | null,
  expandedSteps: boolean,
  drivePrompt = false,
  needsDrivePrompt = false,
  missingPermission = false,
): number {
  const base = 76;
  const driveHeight = drivePrompt ? 74 : 0;
  const needsDriveHeight = needsDrivePrompt ? 74 : 0;
  const permHeight = missingPermission ? 74 : 0;
  const confirmHeight = snapshot && snapshot.pending_confirmations.length > 0 ? 74 : 0;
  const stepCount = expandedSteps && snapshot && snapshot.steps.length > 0 ? Math.min(3, snapshot.steps.length) : 0;
  const stepsHeight = stepCount > 0 ? 28 + stepCount * 24 : 0;
  return Math.min(360, base + driveHeight + needsDriveHeight + permHeight + confirmHeight + stepsHeight);
}
