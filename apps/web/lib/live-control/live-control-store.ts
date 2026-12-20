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
import { waitForOwnerAuthBootstrap } from "@/lib/net/auth/owner-auth-bootstrap";
import { recoverOwnerAuth } from "@/lib/net/auth/owner-auth-recovery";
import { errorDetailText } from "@/lib/net/error-text";
import { jsonFetch } from "@/lib/net/fetch-client";
import type { VoiceRecorder } from "@/lib/voice/recorder";

export interface LiveControlAudioSnapshot extends LiveControlSnapshot {
  realtime_model?: string | null;
  audio?: {
    input_rate?: number;
    output_rate?: number;
  };
}

interface StatusPayload {
  available?: boolean;
  reason?: string;
  capability?: string | null;
  active?: LiveControlAudioSnapshot | null;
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
    type?: string;
    data?: {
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
  snapshot: LiveControlAudioSnapshot | null;
  micOn: boolean;
  speaking: boolean;
  levels: VoiceLevel[];
  errorMsg: string;
  confirmNotice: { confirmId: string; text: string } | null;
  missingPermission: MissingLivePermission | null;
  needsDrive: LiveControlNeedsDrive | null;

  start: (originSessionId?: string) => Promise<void>;
  stop: () => Promise<void>;
  toggle: (originSessionId?: string) => Promise<void>;
  pause: () => Promise<void>;
  resume: () => Promise<void>;
  sendUtterance: (rawText: string) => Promise<boolean>;
  toggleMic: () => Promise<void>;
  confirm: (confirmId: string, approved: boolean) => Promise<void>;
  approveForegroundClick: () => Promise<void>;
  dismissNeedsDrive: () => Promise<void>;
  openSystemSettings: (capability: string) => Promise<void>;
  clearError: () => void;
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

function pushLevel(prev: VoiceLevel[], level: number): VoiceLevel[] {
  const sample: VoiceLevel = {
    level: Math.min(1, Math.max(0, level)),
    speaking: level > VOICE_LEVEL_SPEAKING_THRESHOLD,
  };
  const next = prev.length >= MAX_LEVEL_SAMPLES ? prev.slice(prev.length - MAX_LEVEL_SAMPLES + 1) : prev.slice();
  next.push(sample);
  return next;
}

function stopLocalMic() {
  duplex?.stop();
  duplex = null;
  recorder?.cancel();
  recorder = null;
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
    if (sseSource !== source) {
      source.close();
      return;
    }
    try {
      const parsed = JSON.parse(ev.data) as SseEnvelope;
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
        const snap = parsed.snapshot;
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
        stopLocalMic();
        clearOverlayForSession(id);
        closeSse();
        activeSessionId = null;
        useLiveControlStore.setState({
          active: false,
          snapshot: null,
          needsDrive: null,
          confirmNotice: null,
        });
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
    if (sseSource === source) sseSource = null;
    if (activeSessionId !== id) return;
    void recoverOwnerAuth().finally(() => {
      if (activeSessionId !== id) return;
      clearTimeout(sseReopenTimer);
      sseReopenTimer = setTimeout(() => {
        if (activeSessionId === id) void connectSse(id);
      }, REOPEN_SSE_MS);
    });
  };
}

export const useLiveControlStore = create<LiveControlStoreState>((set, get) => ({
  active: false,
  starting: false,
  snapshot: null,
  micOn: false,
  speaking: false,
  levels: [],
  errorMsg: "",
  confirmNotice: null,
  missingPermission: null,
  needsDrive: null,

  async start(originSessionId?: string) {
    if (get().starting) return;
    set({ active: true, starting: true, errorMsg: "", missingPermission: null, confirmNotice: null });
    try {
      await waitForOwnerAuthBootstrap();
      const status = await jsonFetch<StatusPayload>("/api/live-control/status", { cache: "no-store" });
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
        set({ starting: false, snapshot: status.active, needsDrive: status.active.needs_drive ?? null });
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
      set({ starting: false, snapshot: snap, needsDrive: snap.needs_drive ?? null });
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
    stopLocalMic();
    closeSse();
    clearOverlayForSession(id);
    activeSessionId = null;
    replacingSessionId = null;
    set({
      active: false,
      starting: false,
      snapshot: null,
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
  },

  async toggle(originSessionId?: string) {
    if (get().active) {
      await get().stop();
    } else {
      await get().start(originSessionId);
    }
  },

  async pause() {
    const id = activeSessionId ?? get().snapshot?.id;
    if (!id) return;
    try {
      const snap = await jsonFetch<LiveControlAudioSnapshot>(
        `/api/live-control/sessions/${encodeURIComponent(id)}/pause`,
        { method: "POST" },
      );
      set({ snapshot: snap, errorMsg: "" });
    } catch (err) {
      set({ errorMsg: errorDetailText(err, "暂停失败。") });
    }
  },

  async resume() {
    const id = activeSessionId ?? get().snapshot?.id;
    if (!id) return;
    try {
      const snap = await jsonFetch<LiveControlAudioSnapshot>(
        `/api/live-control/sessions/${encodeURIComponent(id)}/resume`,
        { method: "POST" },
      );
      set({ snapshot: snap, errorMsg: "" });
    } catch (err) {
      set({ errorMsg: errorDetailText(err, "恢复失败。") });
    }
  },

  async sendUtterance(rawText: string) {
    const trimmed = rawText.trim();
    const id = activeSessionId ?? get().snapshot?.id;
    if (!trimmed || !id) return false;
    set({ errorMsg: "" });
    try {
      const snap = await jsonFetch<LiveControlAudioSnapshot>(
        `/api/live-control/sessions/${encodeURIComponent(id)}/utterance`,
        {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ text: trimmed }),
        },
      );
      set({ snapshot: snap });
      return true;
    } catch (err) {
      set({ errorMsg: errorDetailText(err, "发送指令失败。") });
      return false;
    }
  },

  async toggleMic() {
    if (get().micOn) {
      stopLocalMic();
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
            set({ snapshot: fullSnap });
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
        onLevel: (level: number) => {
          set((state) => ({
            speaking: level > VOICE_LEVEL_SPEAKING_THRESHOLD,
            levels: pushLevel(state.levels, level),
          }));
        },
        onPhrase: (wav: Blob) => {
          const curId = activeSessionId ?? get().snapshot?.id;
          if (!curId) return;
          void fetch(`/api/live-control/sessions/${encodeURIComponent(curId)}/audio`, {
            method: "POST",
            headers: { "Content-Type": "audio/wav" },
            body: wav,
            credentials: "include",
          })
            .then((resp) => (resp.ok ? (resp.json() as Promise<LiveControlAudioSnapshot>) : null))
            .then((updated) => {
              if (updated) set({ snapshot: updated });
            })
            .catch(() => {
              // Keep recorder running across transient upload errors.
            });
        },
      });
      recorder = rec;
      await rec.start();
      set({ micOn: true });
    } catch (err) {
      stopLocalMic();
      set({ errorMsg: errorDetailText(err, "无法访问麦克风。") });
    }
  },

  async confirm(confirmId: string, approved: boolean) {
    const id = activeSessionId ?? get().snapshot?.id;
    if (!id) return;
    set({ confirmNotice: null, errorMsg: "" });
    try {
      const snap = await jsonFetch<LiveControlAudioSnapshot>(
        `/api/live-control/sessions/${encodeURIComponent(id)}/confirm/${encodeURIComponent(confirmId)}`,
        {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ approved }),
        },
      );
      set({ snapshot: snap });
    } catch (err) {
      const msg = errorDetailText(err, "请亲自点击确认按钮。");
      set({ confirmNotice: { confirmId, text: msg } });
    }
  },

  async approveForegroundClick() {
    const id = activeSessionId ?? get().snapshot?.id;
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
      set({ snapshot: snap, needsDrive: null });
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
