"use client";

/**
 * In-chat Live Control session store (Codex / Skydive minimal interaction model).
 *
 * Lives directly inside the existing chat window and Composer — no separate
 * floating control window. The engine underneath automatically chooses the
 * least-intrusive native execution channel (background Accessibility vs.
 * foreground cursor vs. transparent screen annotations) while exposing only
 * the minimal Skydive controls to the user: active status, pause/resume,
 * stop, natural-language voice/text steering, and high-risk confirmation.
 */
import { create } from "zustand";

import type { VoiceLevel } from "@/components/chat/composer/voice/use-voice-input";
import {
  desktopBridge,
  type FloatingComposerBounds,
  type FloatingComposerDraftPayload,
  type NativeActionCue,
  type NativeControl,
} from "@/lib/desktop/bridge/bridge-api";
import {
  DuplexVoiceController,
  shouldStopMicOnSessionStopped,
  type DuplexSessionSnapshot,
} from "@/lib/live-control/duplex-audio";
import {
  DEFAULT_LIVE_CONTROL_MODE,
  type LiveControlNeedsDrive,
  type LiveControlSnapshot,
} from "@/lib/live-control/live-control-application";
import { createLiveConfirmations, scheduleConfirmationExpiry, type ConfirmationNotice } from "./confirmations";
import { waitForOwnerAuthBootstrap } from "@/lib/net/auth/owner-auth-bootstrap";
import { recoverOwnerAuth } from "@/lib/net/auth/owner-auth-recovery";
import { errorDetailText } from "@/lib/net/error-text";
import { jsonFetch } from "@/lib/net/fetch-client";
import { useSessionStore } from "@/lib/session-store";
import { dictating } from "@/lib/voice/microphone-use";
import type { VoiceRecorder } from "@/lib/voice/recorder";

export interface LiveControlAudioSnapshot extends LiveControlSnapshot {
  realtime_model?: string | null;
  annotations?: Array<Record<string, unknown>>;
  audio?: {
    input_rate?: number;
    output_rate?: number;
  };
}

export interface LivePlannerModelOption {
  id: string;
  name: string;
  provider?: string;
}

interface StatusPayload {
  available?: boolean;
  reason?: string;
  capability?: string | null;
  active?: LiveControlAudioSnapshot | null;
  models?: {
    planners?: LivePlannerModelOption[];
  };
  voice_model?: {
    setting?: string;
    resolved?: string | null;
    transport?: "realtime" | "cascaded";
  };
}

interface SseEnvelope {
  type?: string;
  snapshot?: LiveControlAudioSnapshot;
  event?: {
    session_id?: string;
    type?: string;
    data?: {
      id?: string;
      control?: NativeControl;
      cue?: NativeActionCue;
      command?: string;
      error?: string;
      at?: number;
    };
  };
}

export interface MissingLivePermission {
  capability: string;
  reason: string;
}

export interface LiveControlStoreState {
  active: boolean;
  starting: boolean;
  floatingSurface: boolean;
  floatingRemote: boolean;
  floatingRevealed: boolean;
  snapshot: LiveControlAudioSnapshot | null;
  plannerModels: LivePlannerModelOption[];
  micOn: boolean;
  speaking: boolean;
  transcribing: boolean;
  lastTranscript: string;
  levels: VoiceLevel[];
  errorMsg: string;
  confirmNotice: ConfirmationNotice | null;
  missingPermission: MissingLivePermission | null;
  needsDrive: LiveControlNeedsDrive | null;

  start: (originSessionId?: string, opts?: { inFloatingSurface?: boolean }) => Promise<void>;
  stop: () => Promise<void>;
  toggle: (originSessionId?: string) => Promise<void>;
  syncFloatingClosed: (payload?: FloatingComposerDraftPayload) => void;
  setFloatingRevealed: (revealed: boolean) => void;
  setPlannerModel: (modelId: string) => Promise<void>;
  clearOverlay: () => Promise<void>;
  pause: () => Promise<void>;
  resume: () => Promise<void>;
  sendUtterance: (rawText: string) => Promise<boolean>;
  toggleMic: () => Promise<void>;
  respondToConfirmation: (id: string, confirmId: string, approved: boolean) => Promise<void>;
  approveForegroundClick: () => Promise<void>;
  dismissNeedsDrive: () => Promise<void>;
  openSystemSettings: (capability: string) => Promise<void>;
  clearError: () => void;
}

/** The same surface must own the decision when shown and when submitted. */
export function canShowLiveControlDecision(state: LiveControlStoreState): boolean {
  return state.active && !state.floatingRemote && (!state.floatingSurface || state.floatingRevealed);
}

const REOPEN_SSE_MS = 2000;
const VOICE_LEVEL_SPEAKING_THRESHOLD = 0.015;
const MAX_LEVEL_SAMPLES = 24;

let sseSource: EventSource | null = null;
let sseReopenTimer: ReturnType<typeof setTimeout> | undefined;
let recorder: VoiceRecorder | null = null;
let duplex: DuplexVoiceController | null = null;
let activeSessionId: string | null = null;
let replacingSessionId: string | null = null;
let floatingExitedSubscribed = false;
let inFlightAudio = 0;

const confirmations = createLiveConfirmations<LiveControlAudioSnapshot>();

export function watchDecisionDeadline(snapshot: LiveControlAudioSnapshot | null) {
  return scheduleConfirmationExpiry(snapshot, (current) => {
    if (useLiveControlStore.getState().snapshot !== current) return;
    useLiveControlStore.setState({ snapshot: confirmations.receive(current, current), confirmNotice: null });
  });
}

function isLiveSnapshot(value: unknown): value is LiveControlAudioSnapshot {
  if (!value || typeof value !== "object") return false;
  const obj = value as Record<string, unknown>;
  return typeof obj.id === "string" && obj.id.length > 0 && typeof obj.state === "string";
}

// Action replies have no snapshot version. Apply one only if the snapshot
// current when the action started is still current. An older empty reply
// cannot prove that a prompt delivered by SSE has since been resolved.
function applySessionUpdate(
  before: LiveControlAudioSnapshot | null, incoming: unknown,
  patch?: Pick<Partial<LiveControlStoreState>, "errorMsg" | "needsDrive">,
) {
  if (!before || useLiveControlStore.getState().snapshot !== before) return;
  if (activeSessionId && activeSessionId !== before.id) return;
  if (!isLiveSnapshot(incoming) || incoming.id !== before.id) return;
  useLiveControlStore.setState({ ...patch, snapshot: confirmations.receive(incoming, before) });
}

function currentDraftSnapshot(matchedArea?: HTMLElement | null, fallbackKey?: string | null): FloatingComposerDraftPayload {
  const sessionState = useSessionStore.getState();
  const draftKey =
    (fallbackKey && fallbackKey.trim())
    || sessionState.activeChatKey
    || sessionState.currentSessionId
    || "__new__";
  const textareaValue = matchedArea?.querySelector<HTMLTextAreaElement>("textarea")?.value;
  const draftText =
    typeof textareaValue === "string"
      ? textareaValue
      : (sessionState.composerDrafts[draftKey] ?? "");
  return { draftKey, draftText };
}

function ensureFloatingExitedListener() {
  if (floatingExitedSubscribed || typeof window === "undefined") return;
  const onFloatingExited = desktopBridge()?.liveControl?.onFloatingExited;
  if (!onFloatingExited) return;
  floatingExitedSubscribed = true;
  onFloatingExited((payload) => {
    useLiveControlStore.getState().syncFloatingClosed(payload);
  });
}

function wsUrlForLiveControl(sessionId: string): string {
  const proto = window.location.protocol === "https:" ? "wss:" : "ws:";
  return `${proto}//${window.location.host}/ws/live-control/${encodeURIComponent(sessionId)}`;
}

function clearOverlayForSession(sessionId: string | null) {
  if (!sessionId) return;
  desktopBridge()?.nativeControl?.({
    session_id: sessionId,
    window_id: 0,
    active: false,
    app_name: "",
    frame: null,
    buttons: null,
    occluders: [],
  });
}

function pushLevel(prev: VoiceLevel[], level: number, isSpeaking?: boolean): VoiceLevel[] {
  const sample: VoiceLevel = {
    level: Math.min(1, Math.max(0, level)),
    speaking: isSpeaking ?? level > VOICE_LEVEL_SPEAKING_THRESHOLD,
  };
  const next = prev.length >= MAX_LEVEL_SAMPLES ? prev.slice(prev.length - MAX_LEVEL_SAMPLES + 1) : prev.slice();
  next.push(sample);
  return next;
}

function stopLocalMic(flush = false) {
  duplex?.stop();
  duplex = null;
  const activeRecorder = recorder;
  recorder = null;
  if (flush) {
    activeRecorder?.stop();
  } else {
    activeRecorder?.cancel();
  }
  useLiveControlStore.setState({ micOn: false, speaking: false, levels: [] });
}

function closeSse() {
  clearTimeout(sseReopenTimer);
  sseReopenTimer = undefined;
  sseSource?.close();
  sseSource = null;
}

async function connectSse(id: string) {
  await waitForOwnerAuthBootstrap();
  if (activeSessionId !== id) return;
  closeSse();
  const source = new EventSource(`/api/live-control/sessions/${encodeURIComponent(id)}/events`);
  sseSource = source;
  source.onmessage = (ev) => {
    if (sseSource !== source || activeSessionId !== id) {
      source.close();
      return;
    }
    try {
      const parsed = JSON.parse(ev.data) as SseEnvelope;
      if (parsed.snapshot && parsed.snapshot.id !== id) return;
      if (parsed.event?.session_id && parsed.event.session_id !== id) return;
      const isStopped =
        parsed.type === "session.stopped"
        || parsed.event?.type === "session.stopped"
        || parsed.snapshot?.state === "stopped";
      if (
        isStopped
        && !shouldStopMicOnSessionStopped({
          eventSessionId: id,
          activeSessionId,
          replacingSessionId,
          isCurrentSource: sseSource === source,
        })
      ) {
        source.close();
        return;
      }
      if (parsed.snapshot) {
        const resolvedId = parsed.event?.type === "confirmation.resolved" ? parsed.event.data?.id : undefined;
        const snap = confirmations.receive(parsed.snapshot, useLiveControlStore.getState().snapshot, resolvedId);
        const patch: Partial<LiveControlStoreState> = { snapshot: snap };
        if (snap.mode !== "background") {
          patch.needsDrive = null;
        } else if (snap.needs_drive) {
          patch.needsDrive = snap.needs_drive;
        }
        if (snap.state === "paused" || snap.state === "stopped") {
          patch.confirmNotice = null;
        }
        useLiveControlStore.setState(patch);
      }
      if (isStopped) {
        const wasFloatingSurface = useLiveControlStore.getState().floatingSurface;
        stopLocalMic();
        clearOverlayForSession(id);
        closeSse();
        activeSessionId = null;
        useLiveControlStore.setState({
          active: false,
          floatingRevealed: false,
          snapshot: null,
          transcribing: false,
          lastTranscript: "",
          needsDrive: null,
          confirmNotice: null,
        });
        if (wasFloatingSurface) {
          void desktopBridge()?.liveControl?.exitFloating?.(currentDraftSnapshot());
        }
        return;
      }
      const evType = parsed.event?.type;
      const data = parsed.event?.data;
      if (evType === "overlay.update" && data?.control) {
        desktopBridge()?.nativeControl?.(data.control);
      } else if (evType === "overlay.cue" && data?.cue) {
        desktopBridge()?.nativeActionCue?.(data.cue);
      } else if (evType === "action.needs_drive" && data?.command) {
        useLiveControlStore.setState({
          needsDrive: { command: data.command, error: data.error, at: data.at },
        });
      } else if (evType === "action.needs_drive.cleared") {
        useLiveControlStore.setState({ needsDrive: null });
      }
    } catch {
      // Ignore malformed SSE keepalive frames.
    }
  };
  source.onerror = () => {
    source.close();
    if (sseSource !== source || activeSessionId !== id) return;
    sseSource = null;
    void recoverOwnerAuth().finally(() => {
      if (activeSessionId !== id || sseSource) return;
      clearTimeout(sseReopenTimer);
      sseReopenTimer = setTimeout(() => {
        if (activeSessionId === id && !sseSource) void connectSse(id);
      }, REOPEN_SSE_MS);
    });
  };
}

export const useLiveControlStore = create<LiveControlStoreState>((set, get) => ({
  active: false,
  starting: false,
  floatingSurface: false,
  floatingRemote: false,
  floatingRevealed: false,
  snapshot: null,
  plannerModels: [],
  micOn: false,
  speaking: false,
  transcribing: false,
  lastTranscript: "",
  levels: [],
  errorMsg: "",
  confirmNotice: null,
  missingPermission: null,
  needsDrive: null,

  setFloatingRevealed(revealed: boolean) {
    set({ floatingRevealed: revealed });
  },

  syncFloatingClosed(payload?: FloatingComposerDraftPayload) {
    if (payload && typeof payload.draftText === "string") {
      const sessionState = useSessionStore.getState();
      const targetKey =
        (payload.draftKey && payload.draftKey.trim())
        || sessionState.activeChatKey
        || sessionState.currentSessionId
        || "__new__";
      sessionState.setComposerInputFor(targetKey, payload.draftText);
    }
    stopLocalMic(false);
    closeSse();
    activeSessionId = null;
    replacingSessionId = null;
    inFlightAudio = 0;
    set({
      active: false,
      starting: false,
      floatingSurface: false,
      floatingRemote: false,
      floatingRevealed: false,
      snapshot: null,
      transcribing: false,
      lastTranscript: "",
      errorMsg: "",
      confirmNotice: null,
      missingPermission: null,
      needsDrive: null,
    });
  },

  async start(originSessionId?: string, opts?: { inFloatingSurface?: boolean }) {
    if (get().starting) return;
    const inFloatingSurface = Boolean(opts?.inFloatingSurface);

    // On macOS Electron from the main window, morph out into the transparent
    // frameless floating Composer window (which mounts the exact same real
    // <Composer> component and runs start(..., { inFloatingSurface: true })).
    if (!inFloatingSurface && typeof window !== "undefined") {
      const enterFloating = desktopBridge()?.liveControl?.enterFloating;
      if (enterFloating) {
        ensureFloatingExitedListener();
        const areas = Array.from(document.querySelectorAll<HTMLElement>("[data-composer-input-area]"));
        const visibleAreas = areas.filter((node) => {
          const rect = node.getBoundingClientRect();
          return rect.width > 0 && rect.height > 0;
        });
        const matchedArea =
          (originSessionId
            ? visibleAreas.find((node) =>
                Boolean(node.querySelector(`[data-composer-session="${CSS.escape(originSessionId)}"]`)),
              )
            : undefined)
          ?? visibleAreas[0]
          ?? null;
        let composerBounds: FloatingComposerBounds | undefined;
        if (matchedArea) {
          const areaRect = matchedArea.getBoundingClientRect();
          const boxEl =
            matchedArea.querySelector<HTMLElement>("[data-composer-session]")
            ?? matchedArea;
          const boxRect = boxEl.getBoundingClientRect();
          const computedPadBottom = parseFloat(window.getComputedStyle(matchedArea).paddingBottom) || 12;
          const left = boxRect.width > 0 ? boxRect.left : areaRect.left;
          const width = boxRect.width > 0 ? boxRect.width : areaRect.width;
          const clientBottom = areaRect.bottom - computedPadBottom;
          const chromeTop = Math.max(0, window.outerHeight - window.innerHeight);
          const winScreenX = typeof globalThis.screenX === "number" ? globalThis.screenX : 0;
          const winScreenY = typeof globalThis.screenY === "number" ? globalThis.screenY : 0;
          composerBounds = {
            x: Math.round(winScreenX + left),
            y: Math.round(winScreenY + chromeTop + areaRect.top),
            width: Math.round(width),
            height: Math.round(areaRect.height),
            clientLeft: Math.round(left),
            clientTop: Math.round(areaRect.top),
            clientBottom: Math.round(clientBottom),
          };
        }
        const sessionState = useSessionStore.getState();
        const { draftKey, draftText } = currentDraftSnapshot(matchedArea, originSessionId);
        const pendingProjectId = draftKey ? (sessionState.pendingProjectsByChat[draftKey] ?? null) : null;
        const composerSettings = draftKey ? (sessionState.composerSettingsBySession[draftKey] ?? null) : null;

        set({
          active: true,
          starting: false,
          floatingSurface: false,
          floatingRemote: true,
          floatingRevealed: false,
        });
        const entered = await enterFloating({
          sessionId: originSessionId || undefined,
          draftKey,
          draftText,
          pendingProjectId,
          composerSettings: composerSettings ? ({ ...composerSettings } as Record<string, unknown>) : null,
          composerBounds,
        }).catch(() => false);
        if (entered) return;
        set({ floatingRemote: false });
      }
    }

    const hasRevealSignal = Boolean(
      inFloatingSurface && typeof window !== "undefined" && desktopBridge()?.liveControl?.onFloatingRevealed,
    );
    set({
      active: true,
      starting: true,
      floatingSurface: inFloatingSurface,
      floatingRemote: false,
      floatingRevealed: inFloatingSurface ? (hasRevealSignal ? get().floatingRevealed : true) : false,
      errorMsg: "",
      missingPermission: null,
      confirmNotice: null,
    });
    try {
      await waitForOwnerAuthBootstrap();
      const status = await jsonFetch<StatusPayload>("/api/live-control/status", { cache: "no-store" });
      if (Array.isArray(status.models?.planners)) {
        set({ plannerModels: status.models.planners });
      }
      if (status.available === false) {
        if (status.capability) {
          set({
            starting: false,
            missingPermission: {
              capability: status.capability,
              reason: status.reason || "需要授予 macOS 系统权限后才能控制桌面。",
            },
          });
          return;
        }
        set({
          starting: false,
          errorMsg: status.reason || "当前环境暂不可用实时控制。",
        });
        return;
      }

      if (status.active && status.active.state !== "stopped") {
        activeSessionId = status.active.id;
        set({ starting: false, snapshot: confirmations.receive(status.active, get().snapshot), needsDrive: status.active.needs_drive ?? null });
        void connectSse(status.active.id);
        return;
      }

      const transport = status.voice_model?.transport === "realtime" ? "realtime" : "cascaded";
      const snap = await jsonFetch<LiveControlAudioSnapshot>("/api/live-control/sessions", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({
          mode: DEFAULT_LIVE_CONTROL_MODE,
          transport,
          drive_consent: false,
          origin_session_id: originSessionId || undefined,
        }),
      });
      activeSessionId = snap.id;
      set({ starting: false, snapshot: confirmations.receive(snap, get().snapshot), needsDrive: snap.needs_drive ?? null });
      void connectSse(snap.id);
    } catch (err) {
      set({
        starting: false,
        errorMsg: errorDetailText(err, "无法启动实时控制。"),
      });
    }
  },

  async stop() {
    const id = activeSessionId ?? get().snapshot?.id ?? null;
    const wasFloatingSurface = get().floatingSurface;
    const wasFloatingRemote = get().floatingRemote;
    if (wasFloatingRemote && !wasFloatingSurface) {
      set({
        active: false,
        starting: false,
        floatingSurface: false,
        floatingRemote: false,
        floatingRevealed: false,
        snapshot: null,
        errorMsg: "",
        confirmNotice: null,
        missingPermission: null,
        needsDrive: null,
      });
      void desktopBridge()?.liveControl?.exitFloating?.();
      return;
    }

    const draftPayload = wasFloatingSurface ? currentDraftSnapshot() : undefined;
    stopLocalMic(false);
    closeSse();
    clearOverlayForSession(id);
    activeSessionId = null;
    replacingSessionId = null;
    inFlightAudio = 0;
    // On the floating surface, keep `floatingSurface: true` until the window
    // closes so Composer does not re-enable tuck or remount LiveControlStrip
    // mid-exit glide; flip `floatingRevealed: false` so the strip collapses smoothly.
    set({
      active: false,
      starting: false,
      floatingSurface: wasFloatingSurface,
      floatingRemote: false,
      floatingRevealed: false,
      snapshot: null,
      transcribing: false,
      lastTranscript: "",
      errorMsg: "",
      confirmNotice: null,
      missingPermission: null,
      needsDrive: null,
    });
    if (id) {
      try {
        await jsonFetch(`/api/live-control/sessions/${encodeURIComponent(id)}/stop`, { method: "POST" });
      } catch {
        // Session may already be stopped.
      }
    }
    if (wasFloatingSurface) {
      void desktopBridge()?.liveControl?.exitFloating?.(draftPayload);
    }
  },

  async toggle(originSessionId?: string) {
    if (get().active) {
      await get().stop();
    } else {
      await get().start(originSessionId);
    }
  },

  async setPlannerModel(modelId: string) {
    const before = get().snapshot;
    const id = activeSessionId ?? before?.id;
    const cleaned = modelId.trim();
    if (!id || !cleaned) return;
    try {
      const snap = await jsonFetch<LiveControlAudioSnapshot>(
        `/api/live-control/sessions/${encodeURIComponent(id)}/model`,
        {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ planner_model: cleaned }),
        },
      );
      applySessionUpdate(before, snap, { errorMsg: "" });
    } catch (err) {
      set({ errorMsg: errorDetailText(err, "切换模型失败。") });
    }
  },

  async clearOverlay() {
    const before = get().snapshot;
    const id = activeSessionId ?? before?.id;
    if (!id) return;
    try {
      const snap = await jsonFetch<LiveControlAudioSnapshot>(
        `/api/live-control/sessions/${encodeURIComponent(id)}/overlay`,
        {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ op: "clear" }),
        },
      );
      applySessionUpdate(before, snap);
    } catch {
      // Best-effort clear.
    }
  },

  async pause() {
    const before = get().snapshot;
    const id = activeSessionId ?? before?.id;
    if (!id) return;
    try {
      const snap = await jsonFetch<LiveControlAudioSnapshot>(
        `/api/live-control/sessions/${encodeURIComponent(id)}/pause`,
        { method: "POST" },
      );
      applySessionUpdate(before, snap, { errorMsg: "" });
    } catch (err) {
      set({ errorMsg: errorDetailText(err, "暂停失败。") });
    }
  },

  async resume() {
    const before = get().snapshot;
    const id = activeSessionId ?? before?.id;
    if (!id) return;
    try {
      const snap = await jsonFetch<LiveControlAudioSnapshot>(
        `/api/live-control/sessions/${encodeURIComponent(id)}/resume`,
        { method: "POST" },
      );
      applySessionUpdate(before, snap, { errorMsg: "" });
    } catch (err) {
      set({ errorMsg: errorDetailText(err, "恢复失败。") });
    }
  },

  async sendUtterance(rawText: string) {
    const trimmed = rawText.trim();
    const before = get().snapshot;
    const id = activeSessionId ?? before?.id;
    if (!trimmed || !id) return false;
    set({ errorMsg: "", lastTranscript: trimmed });
    try {
      const resp = await jsonFetch<unknown>(
        `/api/live-control/sessions/${encodeURIComponent(id)}/utterance`,
        {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ text: trimmed }),
        },
      );
      // `/utterance` returns `{ accepted, action }`, not a full snapshot;
      // preserve the active snapshot and let SSE deliver the state transition.
      applySessionUpdate(before, resp);
      return true;
    } catch (err) {
      set({ errorMsg: errorDetailText(err, "发送指令失败。") });
      return false;
    }
  },

  async toggleMic() {
    if (get().micOn) {
      // Flush any phrase currently in progress so clicking mic off sends what was just said.
      stopLocalMic(true);
      return;
    }
    const id = activeSessionId ?? get().snapshot?.id;
    const snap = get().snapshot;
    if (!id || !snap) return;
    set({ errorMsg: "" });

    let resolvedModel: string | null = snap.transport === "realtime" ? (snap.realtime_model ?? null) : null;
    try {
      const status = await jsonFetch<StatusPayload>("/api/live-control/status", { cache: "no-store" });
      if (status.voice_model?.transport === "realtime" && status.voice_model.resolved) {
        resolvedModel = status.voice_model.resolved;
      }
    } catch {
      // Fall back to existing snapshot transport.
    }

    if (resolvedModel) {
      const controller = new DuplexVoiceController({
        stopSession: async (oldId) => {
          replacingSessionId = oldId;
          closeSse();
          clearOverlayForSession(oldId);
          await jsonFetch(`/api/live-control/sessions/${encodeURIComponent(oldId)}/stop`, {
            method: "POST",
          }).catch(() => {});
        },
        startRealtimeSession: async ({ mode, driveConsent, realtimeModel }) => {
          await waitForOwnerAuthBootstrap();
          const next = await jsonFetch<LiveControlAudioSnapshot>("/api/live-control/sessions", {
            method: "POST",
            headers: { "Content-Type": "application/json" },
            body: JSON.stringify({
              mode,
              transport: "realtime",
              realtime_model: realtimeModel,
              ...(driveConsent ? { drive_consent: true } : {}),
            }),
          });
          return next;
        },
      });
      duplex = controller;
      try {
        await controller.start({
          currentSnapshot: (get().snapshot as DuplexSessionSnapshot | null) ?? null,
          realtimeModel: resolvedModel,
          wsUrlForSession: wsUrlForLiveControl,
          onLevel: (level: number) => {
            set((state) => ({
              speaking: level >= VOICE_LEVEL_SPEAKING_THRESHOLD,
              levels: pushLevel(state.levels, level),
            }));
          },
          onSession: (nextSnap: DuplexSessionSnapshot) => {
            const fullSnap = nextSnap as LiveControlAudioSnapshot;
            replacingSessionId = null;
            activeSessionId = fullSnap.id;
            set({ snapshot: confirmations.receive(fullSnap, get().snapshot) });
            void connectSse(fullSnap.id);
          },
          onError: (reason: string) => {
            set({ errorMsg: reason });
          },
          onClose: () => {
            if (duplex === controller) {
              duplex = null;
              set({ micOn: false, speaking: false, levels: [] });
            }
          },
        });
        set({ micOn: true });
      } catch (err) {
        stopLocalMic();
        set({ errorMsg: errorDetailText(err, "无法启动实时语音。") });
      }
      return;
    }

    try {
      const { VoiceRecorder: RecorderCtor } = await import("@/lib/voice/recorder");
      const rec = new RecorderCtor({
        onLevel: (level: number, isSpeaking: boolean) => {
          // What someone dictates is not for the session.
          if (dictating()) {
            rec.restart();
            [level, isSpeaking] = [0, false];
          }
          set((state) => ({
            speaking: isSpeaking || level > VOICE_LEVEL_SPEAKING_THRESHOLD,
            levels: pushLevel(state.levels, level, isSpeaking),
          }));
        },
        onPhrase: (wav: Blob) => {
          const before = get().snapshot;
          const curId = activeSessionId ?? before?.id;
          if (!curId) return;
          inFlightAudio += 1;
          set({ transcribing: true, errorMsg: "" });
          void fetch(`/api/live-control/sessions/${encodeURIComponent(curId)}/audio`, {
            method: "POST",
            headers: { "Content-Type": "audio/wav" },
            body: wav,
            credentials: "include",
          })
            .then(async (resp) => {
              const payload = (await resp.json().catch(() => null)) as
                | (Record<string, unknown> & { text?: unknown; error?: unknown; detail?: unknown })
                | null;
              if (!resp.ok || payload?.error) {
                set({
                  errorMsg: errorDetailText(
                    payload?.error ?? payload?.detail,
                    `语音转写失败 (HTTP ${resp.status})。`,
                  ),
                });
                return;
              }
              applySessionUpdate(before, payload);
              const heard = typeof payload?.text === "string" ? payload.text.trim() : "";
              if (heard) {
                set({ lastTranscript: heard, errorMsg: "" });
              }
            })
            .catch((err) => {
              set({ errorMsg: errorDetailText(err, "语音上传失败，请检查后台连接。") });
            })
            .finally(() => {
              inFlightAudio = Math.max(0, inFlightAudio - 1);
              set({ transcribing: inFlightAudio > 0 });
            });
        },
      });
      recorder = rec;
      await rec.start();
      set({ micOn: true });
    } catch (err) {
      stopLocalMic(false);
      set({ errorMsg: errorDetailText(err, "无法访问麦克风。") });
    }
  },

  respondToConfirmation: (id, confirmId, approved) => confirmations.respond(id, confirmId, approved, {
    current: () => {
      const state = get();
      return canShowLiveControlDecision(state) && (!activeSessionId || activeSessionId === state.snapshot?.id)
        ? state.snapshot : null;
    },
    publish: (confirmNotice, snapshot) => set({
      confirmNotice, ...(snapshot && { snapshot }), ...(confirmNotice?.pending && { errorMsg: "" }),
    }),
  }),

  async approveForegroundClick() {
    const before = get().snapshot;
    const id = activeSessionId ?? before?.id;
    if (!id) return;
    set({ errorMsg: "" });
    try {
      const snap = await jsonFetch<LiveControlAudioSnapshot>(
        `/api/live-control/sessions/${encodeURIComponent(id)}/mode`,
        {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ mode: "drive", drive_consent: true }),
        },
      );
      applySessionUpdate(before, snap, { needsDrive: null });
    } catch (err) {
      set({ errorMsg: errorDetailText(err, "无法切换前台操作。") });
    }
  },

  async dismissNeedsDrive() {
    const id = activeSessionId ?? get().snapshot?.id;
    set({ needsDrive: null });
    if (!id) return;
    try {
      await jsonFetch(`/api/live-control/sessions/${encodeURIComponent(id)}/needs-drive/dismiss`, {
        method: "POST",
      });
    } catch {
      // Best-effort dismiss.
    }
  },

  async openSystemSettings(capability: string) {
    try {
      await jsonFetch(`/api/system/access/${encodeURIComponent(capability)}?open_settings=true`, {
        method: "POST",
      });
    } catch {
      set({ errorMsg: "无法打开系统设置。" });
    }
  },

  clearError() {
    set({ errorMsg: "" });
  },
}));
