"use client";

/**
 * In-chat Live Control session store (Codex / Skydive minimal interaction model).
 *
 * Lives directly inside the existing chat window and Composer — no separate
 * floating control window. The engine underneath automatically chooses the
 * least-intrusive native execution channel (background Accessibility vs.
 * foreground cursor vs. transparent screen annotations) while exposing only
 * the minimal Skydive controls to the user: active status, pause/resume,
 * stop, and natural-language voice/text steering. It never asks for a click.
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
  VOICE_ENDED,
  type DuplexSessionSnapshot,
} from "@/lib/live-control/duplex-audio";
import { liveControlJobRuns, type LiveControlSnapshot } from "@/lib/live-control/live-control-application";
import { lastAsked } from "./live-control-talk";
import { liveControlEndText, liveControlErrorText, liveControlRefusal, liveVoiceErrorText } from "./live-control-text";
import { microphoneReady } from "./microphone-ready";
import { followDraft, tellDraftSaved } from "./saved-draft";
import { waitForOwnerAuthBootstrap } from "@/lib/net/auth/owner-auth-bootstrap";
import { recoverOwnerAuth } from "@/lib/net/auth/owner-auth-recovery";
import { showToast } from "@/lib/format-utils/toast";
import { translateText } from "@/lib/i18n";
import { errorDetailText } from "@/lib/net/error-text";
import { HttpError, jsonFetch } from "@/lib/net/fetch-client";
import { isPrivateChat } from "@/lib/chat/private-chats";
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

interface StatusPayload {
  available?: boolean;
  reason?: string;
  capability?: string | null;
  code?: string | null;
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
    session_id?: string;
    type?: string;
    data?: {
      control?: NativeControl;
      cue?: NativeActionCue;
      reason?: string;
    };
  };
}

export interface MissingLivePermission {
  capability: string;
  reason: string;
}

interface LiveControlStartOptions {
  inFloatingSurface?: boolean;
  /** Whether the microphone opens by itself where that needs no question; true unless said otherwise. */
  listen?: boolean;
}

export interface LiveControlStoreState {
  active: boolean;
  starting: boolean;
  floatingSurface: boolean;
  floatingRemote: boolean;
  floatingRevealed: boolean;
  /** Preserve only the open drawers while returning to the original editor. */
  returningDetails: "strip" | "talk" | null;
  /** Only in the host window, while its floating editor is moving. */
  movingComposerKey: string | null;
  snapshot: LiveControlAudioSnapshot | null;
  micOn: boolean;
  micConnecting: boolean;
  /** The microphone will open by itself once the session that is starting is there. */
  micExpected: boolean;
  /** The instruction on its way to the session, or "". */
  sending: string;
  speaking: boolean;
  transcribing: boolean;
  levels: VoiceLevel[];
  errorMsg: string;
  missingPermission: MissingLivePermission | null;
  /** The ended task whose line is over. */
  seenJob: string;
  /** The notice that is over, by its time. */
  seenNotice: number;
  /** The session's error that is said in other words, or over. */
  seenError: string;

  start: (originSessionId?: string, opts?: LiveControlStartOptions) => Promise<void>;
  stop: () => Promise<void>;
  toggle: (originSessionId?: string) => Promise<void>;
  syncFloatingClosed: (payload?: FloatingComposerDraftPayload) => void;
  setFloatingRevealed: (revealed: boolean) => void;
  clearOverlay: () => Promise<void>;
  pause: () => Promise<void>;
  resume: () => Promise<void>;
  sendUtterance: (rawText: string) => Promise<boolean>;
  /** `unasked`: opening Live Control turns it on, which keeps the message of the start. */
  toggleMic: (unasked?: boolean) => Promise<void>;
  leaveRealPointer: () => Promise<void>;
  openSystemSettings: (capability: string) => Promise<void>;
  closeJob: () => void;
  closeNotice: () => void;
}

/** The floating composer shows the transcript above the editor while the microphone is on or connecting. */
export function isLiveControlTalking(state: LiveControlStoreState): boolean {
  return state.floatingSurface && state.floatingRevealed && state.active
    && (state.micOn || state.micConnecting || state.micExpected);
}

function returningDetails(state: LiveControlStoreState): LiveControlStoreState["returningDetails"] {
  if (!state.floatingSurface || !state.floatingRevealed || !desktopBridge()?.liveControl?.onFloatingExiting) return null;
  return isLiveControlTalking(state) ? "talk" : "strip";
}

/** The session is over and its floating window is on its way back. The draft in it goes to the chat's own input box, unsent. */
export function isLiveControlClosing(state: Pick<LiveControlStoreState, "active" | "floatingSurface">): boolean {
  return state.floatingSurface && !state.active;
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
let originSession: string | undefined;
// The New chat it was started in, while the server has no conversation for it.
let originDraft: string | undefined;
let floatingExitedSubscribed = false;
let inFlightAudio = 0;
// Settled once the start under way has a session or has failed.
let startRun: Promise<void> = Promise.resolve();
// Counts the openings of the microphone: one that was stopped meanwhile does not go on.
let micRun = 0;
// The live voice connection failed since the start: speech is recorded and transcribed instead.
let transcribeInstead = false;
// When the microphone was last opened anew by itself after the live voice connection had failed.
let reopenedAt = Number.NEGATIVE_INFINITY;
// A connection that fails again this soon will go on failing.
const REOPEN_ONCE_MS = 60_000;
// The live voice connection closed without a word of the Worker since: when that has restarted, the microphone goes on.
let micDropped = false;

function isLiveSnapshot(value: unknown): value is LiveControlAudioSnapshot {
  if (!value || typeof value !== "object") return false;
  const obj = value as Record<string, unknown>;
  return typeof obj.id === "string" && obj.id.length > 0 && typeof obj.state === "string";
}

// Action replies have no snapshot version. Apply one only if the snapshot
// current when the action started is still current.
function applySessionUpdate(
  before: LiveControlAudioSnapshot | null, incoming: unknown,
  patch?: Pick<Partial<LiveControlStoreState>, "errorMsg">,
) {
  if (!before || useLiveControlStore.getState().snapshot !== before) return;
  if (activeSessionId && activeSessionId !== before.id) return;
  if (!isLiveSnapshot(incoming) || incoming.id !== before.id) return;
  useLiveControlStore.setState({ ...patch, snapshot: incoming });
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

function draftShown(): string | undefined {
  const key = useSessionStore.getState().activeChatKey;
  return key && key !== "__new__" ? key : undefined;
}

/** The server has named the conversation: it goes on there after a restart too, and the New chat it was opened in is that chat now. */
function followConversation(conversation: string | undefined) {
  if (!conversation || conversation === originSession) return;
  originSession = conversation;
  if (conversation === originDraft) tellDraftSaved(conversation);
  originDraft = undefined;
}

interface NewSession {
  transport: "realtime" | "cascaded";
  mode?: string;
  driveConsent?: boolean;
  realtimeModel?: string;
  /** The session this one takes the place of: its talk and its work go on. */
  continues?: string;
}

/** A session on the server; null when the user ended Live Control while it was starting. */
async function createSession(options: NewSession): Promise<LiveControlAudioSnapshot | null> {
  // The bar is a window of its own; a page opens in the App window it was started from.
  const handoff = await desktopBridge()?.liveControl?.getHandoff?.().catch(() => null);
  const snap = await jsonFetch<LiveControlAudioSnapshot>("/api/live-control/sessions", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({
      origin_window_id: handoff?.windowId || desktopBridge()?.windowId,
      // Without a mode the server uses the one chosen in Settings.
      mode: options.mode,
      transport: options.transport,
      realtime_model: options.realtimeModel,
      drive_consent: Boolean(options.driveConsent),
      origin_session_id: originSession || undefined,
      draft_id: originDraft,
      project_id: originDraft && useSessionStore.getState().pendingProjectsByChat[originDraft],
      private: isPrivateChat(originDraft || originSession) || undefined,
      continues: options.continues,
    }),
  });
  if (useLiveControlStore.getState().active) return snap;
  await jsonFetch(`/api/live-control/sessions/${encodeURIComponent(snap.id)}/stop`, { method: "POST" }).catch(() => {});
  return null;
}

/** Whether only the live voice connection kept a session from starting. */
function voiceConnectionFailed(error: unknown): boolean {
  return error instanceof HttpError
    && (error.status >= 500 || error.code === "model_disabled" || Boolean(error.code?.includes("realtime")));
}

function voiceFallbackText(error: unknown): string {
  const reason = errorDetailText(error, translateText("no connection", "无法连接"));
  return translateText(
    `The live voice connection failed (${reason}). What you say is transcribed instead, and typing works as before.`,
    `实时语音连接失败（${reason}）。你说的话将改为转写后发送，输入文字不受影响。`,
  );
}

function ensureFloatingExitedListener() {
  if (floatingExitedSubscribed || typeof window === "undefined") return;
  const live = desktopBridge()?.liveControl;
  if (!live?.onFloatingExited) return;
  floatingExitedSubscribed = true;
  live.onComposerMotion?.(({ draftKey, paintId }) => {
    useLiveControlStore.setState({ movingComposerKey: draftKey });
    if (paintId !== undefined) {
      // Paint the source change under the opaque bar before it moves or closes.
      window.requestAnimationFrame(() => window.requestAnimationFrame(() => live.composerPainted?.(paintId)));
    }
  });
  live.onHandoffDraft?.(({ draftKey, draftText }) => {
    useSessionStore.getState().setComposerInputFor(draftKey, draftText);
  });
  live.onFloatingExited((payload) => {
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
  micRun += 1;
  micDropped = false;
  useLiveControlStore.setState({ micOn: false, micConnecting: false, speaking: false, levels: [] });
}

function stopLocalSession() {
  const before = useLiveControlStore.getState();
  stopLocalMic(false);
  closeSse();
  clearOverlayForSession(activeSessionId ?? before.snapshot?.id ?? null);
  activeSessionId = null;
  replacingSessionId = null;
  inFlightAudio = 0;
  useLiveControlStore.setState({
    ...NO_SESSION,
    active: false,
    starting: false,
    returningDetails: returningDetails(before),
    floatingRemote: false,
    floatingRevealed: false,
    errorMsg: "",
    missingPermission: null,
  });
}

/** A native stop (tray, shortcut or home menu) must not request another exit. */
export function beginFloatingReturn() {
  const state = useLiveControlStore.getState();
  if (state.floatingSurface && state.active) stopLocalSession();
}

/** Opening Live Control is to be heard, as far as that asks the user nothing. */
async function listenFromStart(id: string) {
  try {
    if (!(await microphoneReady())) return;
    const { active, micOn, toggleMic } = useLiveControlStore.getState();
    if (active && !micOn && activeSessionId === id) await toggleMic(true);
  } finally {
    useLiveControlStore.setState({ micExpected: false });
  }
}

/** The session that takes an instruction or the voice. One that is starting is waited for, a missing one
 * is started again. Null when there is none, which the bar explains, or when the user has ended it. */
async function ensureSession(): Promise<string | null> {
  const store = useLiveControlStore.getState;
  const current = () => activeSessionId ?? store().snapshot?.id ?? null;
  if (current()) return current();
  if (store().starting) await startRun;
  else if (store().active && !store().floatingRemote) {
    await store().start(originSession, { inFloatingSurface: store().floatingSurface, listen: false });
  }
  const { active, floatingRemote, errorMsg, missingPermission } = store();
  if (!active) return null;
  if (!current() && !floatingRemote && !errorMsg && !missingPermission) {
    useLiveControlStore.setState({
      errorMsg: translateText("Live Control did not start. Try again.", "实时控制没有启动，请重试。"),
    });
  }
  return current();
}

/** Say why the session is over, for as long as the window that says it needs to come back. */
function tellEnd(reason: string | undefined) {
  const text = liveControlEndText(reason);
  if (text) showToast(text, { duration: 6000 });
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
    const dropped = micDropped;
    micDropped = false;
    let reopening = false;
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
        const previous = useLiveControlStore.getState().snapshot;
        const snap = parsed.snapshot;
        const patch: Partial<LiveControlStoreState> = { snapshot: snap };
        if (!snap.error) patch.seenError = "";
        // What the user says next puts away how the task before ended.
        if (previous?.job && !liveControlJobRuns(previous.job) && lastAsked(snap.talk) !== lastAsked(previous.talk)) {
          patch.seenJob = previous.job.id;
        }
        useLiveControlStore.setState(patch);
        followConversation(snap.conversation);
        // The server has given up on its voice connection. Opening the microphone again connects the same session anew;
        // where that fails too, what is said is transcribed.
        const { micOn, micConnecting, toggleMic } = useLiveControlStore.getState();
        reopening = Boolean(snap.reconnectable && !isStopped && (dropped || (duplex && (micOn || micConnecting))));
        if (reopening && !micConnecting) {
          transcribeInstead ||= performance.now() - reopenedAt < REOPEN_ONCE_MS;
          reopenedAt = performance.now();
          stopLocalMic();
          void toggleMic(true);
        }
      }
      if (isStopped) {
        const wasFloatingSurface = useLiveControlStore.getState().floatingSurface;
        const reason = parsed.snapshot?.error || parsed.event?.data?.reason || undefined;
        stopLocalSession();
        if (wasFloatingSurface) {
          void desktopBridge()?.liveControl?.exitFloating?.({ ...currentDraftSnapshot(), reason });
        } else {
          tellEnd(reason);
        }
        return;
      }
      if (connectionLost) {
        connectionLost = false;
        useLiveControlStore.setState({ errorMsg: "" });
      }
      const evType = parsed.event?.type;
      const data = parsed.event?.data;
      if (evType === "overlay.control" && data?.control) {
        desktopBridge()?.nativeControl?.(data.control);
      } else if (evType === "overlay.cue" && data?.cue) {
        desktopBridge()?.nativeActionCue?.(data.cue);
      } else if (evType === "realtime.failed" && !reopening) {
        useLiveControlStore.setState({ errorMsg: liveVoiceErrorText(VOICE_ENDED), seenError: parsed.snapshot?.error ?? "" });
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
        if (activeSessionId === id && !sseSource) void reconnect(id);
      }, REOPEN_SSE_MS);
    });
  };
}

// The bar says that OpenProgram's Worker does not answer.
let connectionLost = false;

/** Follow the session again, or start one in its place when the Worker that held it has restarted. */
async function reconnect(id: string) {
  try {
    await jsonFetch(`/api/live-control/sessions/${encodeURIComponent(id)}`, { cache: "no-store" });
  } catch (err) {
    if (activeSessionId !== id) return;
    if (!(err instanceof HttpError)) {
      connectionLost = true;
      useLiveControlStore.setState({
        errorMsg: translateText("OpenProgram's Worker does not answer. Nothing is operated until it is back.",
          "OpenProgram 的后台没有响应。恢复之前不会执行任何操作。"),
      });
    }
    if (err instanceof HttpError && err.status === 404) {
      connectionLost = false;
      const { floatingSurface, micOn, start } = useLiveControlStore.getState();
      const listen = micOn || micDropped;
      stopLocalMic();
      clearOverlayForSession(id);
      activeSessionId = null;
      useLiveControlStore.setState(NO_SESSION);
      await start(originSession, { inFloatingSurface: floatingSurface, listen });
      if (useLiveControlStore.getState().snapshot) {
        useLiveControlStore.setState({
          errorMsg: translateText("OpenProgram's Worker restarted, which ended the task. Say or type it again to go on.",
            "OpenProgram 的后台已重启，任务随之结束。要继续，请重新下达指令。"),
        });
      }
      return;
    }
  }
  if (activeSessionId === id && !sseSource) void connectSse(id);
}

/** Open the microphone, over the live voice connection where there is one; `run` is this opening (micRun). */
async function openMicrophone(run: number) {
  const { getState: get, setState: set } = useLiveControlStore;
  if (!(await ensureSession()) || run !== micRun) return;
  const snap = get().snapshot;
  if (!snap) return;

  let resolvedModel: string | null = snap.transport === "realtime" ? (snap.realtime_model ?? null) : null;
  try {
    const status = await jsonFetch<StatusPayload>("/api/live-control/status", { cache: "no-store" });
    if (transcribeInstead) {
      resolvedModel = null;
    } else if (status.voice_model?.transport === "realtime" && status.voice_model.resolved) {
      resolvedModel = status.voice_model.resolved;
    }
  } catch {
    // Fall back to existing snapshot transport.
  }
  if (run !== micRun) return;

  let fallback = "";
  if (resolvedModel) {
    const replaced = get().snapshot;
    const controller = new DuplexVoiceController({
      stopSession: async (oldId) => {
        replacingSessionId = oldId;
        closeSse();
        clearOverlayForSession(oldId);
        // Its work goes on for the session that takes its place.
        await jsonFetch(`/api/live-control/sessions/${encodeURIComponent(oldId)}/stop`, {
          method: "POST",
          body: JSON.stringify({ replaced: true }),
        }).catch(() => {});
      },
      startRealtimeSession: async ({ mode, driveConsent, realtimeModel }) => {
        const next = await createSession({
          transport: "realtime", mode, driveConsent, realtimeModel, continues: replaced?.id,
        });
        if (!next) throw new Error(translateText("Live Control has ended.", "实时控制已结束。"));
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
          set({ errorMsg: liveVoiceErrorText(reason) });
        },
        onClose: () => {
          if (duplex === controller) {
            duplex = null;
            micDropped = true;
            set({ micOn: false, speaking: false, levels: [] });
          }
        },
      });
      set({ micOn: true });
      return;
    } catch (err) {
      if (run !== micRun) return;
      duplex = null;
      const ended = replacingSessionId !== null;
      replacingSessionId = null;
      if (ended) {
        // The session it was to take the place of is over: without another one, typing would not reach anything.
        try {
          const next = await createSession({
            transport: "cascaded", mode: replaced?.mode, driveConsent: replaced?.drive_consent, continues: replaced?.id,
          });
          if (!next) return;
          activeSessionId = next.id;
          set({ snapshot: next });
          void connectSse(next.id);
        } catch (failure) {
          activeSessionId = null;
          set({
            snapshot: null,
            errorMsg: liveControlErrorText(failure, translateText("Live Control could not be started.", "无法启动实时控制。")),
          });
          return;
        }
      }
      if (typeof DOMException !== "undefined" && err instanceof DOMException) {
        set({ errorMsg: liveControlErrorText(err, "") });
        return;
      }
      transcribeInstead = true;
      fallback = voiceFallbackText(err);
    }
  }

  try {
    const { VoiceRecorder: RecorderCtor } = await import("@/lib/voice/recorder");
    if (run !== micRun) return;
    const rec = new RecorderCtor({
      onEnded: () => {
        if (recorder !== rec) return;
        stopLocalMic();
        set({ errorMsg: liveVoiceErrorText("microphone") });
      },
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
                errorMsg: liveControlRefusal(typeof payload?.code === "string" ? payload.code : null) || errorDetailText(
                  payload?.error ?? payload?.detail,
                  translateText(`The speech could not be transcribed (HTTP ${resp.status}).`, `语音转写失败 (HTTP ${resp.status})。`),
                ),
              });
              return;
            }
            applySessionUpdate(before, payload);
            const heard = typeof payload?.text === "string" ? payload.text.trim() : "";
            if (heard) set({ errorMsg: "" });
          })
          .catch((err) => {
            set({ errorMsg: liveControlErrorText(err, translateText("The recording was not sent. Check that OpenProgram's Worker is running.", "语音上传失败，请确认 OpenProgram 的后台在运行。")) });
          })
          .finally(() => {
            inFlightAudio = Math.max(0, inFlightAudio - 1);
            set({ transcribing: inFlightAudio > 0 });
          });
      },
    });
    recorder = rec;
    await rec.start();
    // Stopped while it was opening, when there was nothing to close yet.
    if (run !== micRun) return rec.cancel();
    set({ micOn: true, ...(fallback && { errorMsg: fallback }) });
  } catch (err) {
    if (run !== micRun) return;
    stopLocalMic(false);
    set({ errorMsg: liveControlErrorText(err, translateText("The microphone could not be opened.", "无法访问麦克风。")) });
  }
}

/** What no longer holds once there is no session. */
const NO_SESSION = {
  snapshot: null, micExpected: false, transcribing: false, sending: "",
} satisfies Partial<LiveControlStoreState>;

export const useLiveControlStore = create<LiveControlStoreState>((set, get) => ({
  active: false,
  starting: false,
  floatingSurface: false,
  floatingRemote: false,
  floatingRevealed: false,
  returningDetails: null,
  movingComposerKey: null,
  snapshot: null,
  micOn: false,
  micConnecting: false,
  micExpected: false,
  sending: "",
  speaking: false,
  transcribing: false,
  levels: [],
  errorMsg: "",
  missingPermission: null,
  seenJob: "",
  seenNotice: 0,
  seenError: "",

  setFloatingRevealed(revealed: boolean) {
    set({ floatingRevealed: revealed, returningDetails: null });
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
      ...NO_SESSION,
      active: false,
      starting: false,
      floatingSurface: false,
      floatingRemote: false,
      floatingRevealed: false,
      returningDetails: null,
      movingComposerKey: null,
      errorMsg: "",
      missingPermission: null,
    });
    tellEnd(payload?.reason);
  },

  async start(originSessionId?: string, opts?: LiveControlStartOptions) {
    if (get().starting) return startRun;
    originSession = originSessionId;
    // A start in place of a lost session belongs to the chat of the first one, whatever is shown now.
    if (!get().active) originDraft = originSessionId ? undefined : draftShown();
    if (originDraft) followDraft(originDraft);
    transcribeInstead = false;
    connectionLost = false;
    const inFloatingSurface = Boolean(opts?.inFloatingSurface);

    // From the App's main window, morph out into the transparent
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
        const sessionState = useSessionStore.getState();
        const owner = originSessionId || sessionState.activeChatKey;
        const matchedArea = (owner && visibleAreas.find((node) =>
          node.dataset.composerKey === owner ||
          node.querySelector<HTMLElement>("[data-composer-session]")?.dataset.composerSession === owner,
        )) || visibleAreas[0] || null;
        let composerBounds: FloatingComposerBounds | undefined;
        if (matchedArea) {
          const areaRect = matchedArea.getBoundingClientRect();
          const boxEl =
            matchedArea.querySelector<HTMLElement>("[data-composer-box]")
            ?? matchedArea.querySelector<HTMLElement>("[data-composer-session]")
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
          windowId: desktopBridge()?.windowId,
          sessionId: originSessionId || undefined,
          draftKey,
          draftText,
          pendingProjectId,
          composerSettings: composerSettings ? ({ ...composerSettings } as Record<string, unknown>) : null,
          composerBounds,
          reducedMotion: window.matchMedia?.("(prefers-reduced-motion: reduce)").matches,
        }).catch(() => false);
        if (entered) return;
        set({ floatingRemote: false });
      }
    }

    const hasRevealSignal = Boolean(
      inFloatingSurface && typeof window !== "undefined" && desktopBridge()?.liveControl?.onFloatingRevealed,
    );
    let settled = () => {};
    startRun = new Promise((resolve) => { settled = resolve; });
    set({
      active: true,
      starting: true,
      floatingSurface: inFloatingSurface,
      returningDetails: null,
      floatingRemote: false,
      floatingRevealed: inFloatingSurface ? (hasRevealSignal ? get().floatingRevealed : true) : false,
      errorMsg: "",
      missingPermission: null,
    });
    if (inFloatingSurface && opts?.listen !== false) {
      void microphoneReady().then((ready) => { if (ready && get().starting) set({ micExpected: true }); });
    }
    try {
      await waitForOwnerAuthBootstrap();
      const status = await jsonFetch<StatusPayload>("/api/live-control/status", { cache: "no-store" });
      if (!get().active) return;
      if (status.available === false) {
        if (status.capability) {
          set({
            starting: false,
            missingPermission: {
              capability: status.capability,
              reason: status.reason || translateText("macOS has to allow OpenProgram to operate the desktop.",
                "需要授予 macOS 系统权限后才能控制桌面。"),
            },
          });
          return;
        }
        set({
          starting: false,
          errorMsg: liveControlRefusal(status.code) || status.reason
            || translateText("Live Control cannot run here.", "当前环境无法使用实时控制。"),
        });
        return;
      }

      if (status.active && status.active.state !== "stopped") {
        activeSessionId = status.active.id;
        set({ starting: false, snapshot: status.active });
        void connectSse(status.active.id);
        if (opts?.listen !== false) void listenFromStart(status.active.id);
        return;
      }

      const transport = status.voice_model?.transport === "realtime" ? "realtime" : "cascaded";
      let fallback = "";
      const snap = await createSession({ transport }).catch((err: unknown) => {
        if (transport !== "realtime" || !voiceConnectionFailed(err) || !get().active) throw err;
        transcribeInstead = true;
        fallback = voiceFallbackText(err);
        return createSession({ transport: "cascaded" });
      });
      if (!snap) return;
      activeSessionId = snap.id;
      set({
        starting: false, snapshot: snap, errorMsg: fallback, seenError: "",
      });
      void connectSse(snap.id);
      if (opts?.listen !== false) void listenFromStart(snap.id);
    } catch (err) {
      set({
        starting: false,
        errorMsg: liveControlErrorText(err, translateText("Live Control could not be started.", "无法启动实时控制。")),
      });
    } finally {
      if (!get().snapshot) set({ micExpected: false });
      settled();
    }
  },

  async stop() {
    const id = activeSessionId ?? get().snapshot?.id ?? null;
    const wasFloatingSurface = get().floatingSurface;
    const wasFloatingRemote = get().floatingRemote;
    if (wasFloatingRemote && !wasFloatingSurface) {
      set({
        ...NO_SESSION,
        active: false,
        starting: false,
        floatingSurface: false,
        floatingRemote: false,
        floatingRevealed: false,
        errorMsg: "",
        missingPermission: null,
      });
      void desktopBridge()?.liveControl?.exitFloating?.();
      return;
    }

    const draftPayload = wasFloatingSurface ? currentDraftSnapshot() : undefined;
    stopLocalSession();
    if (wasFloatingSurface) {
      const live = desktopBridge()?.liveControl;
      const exit = live?.exitFloating?.(draftPayload);
      // The native return stops the Worker itself. Keep the id-specific
      // request for older shells and rejected handoffs.
      if (live?.onFloatingReturning && await exit?.catch(() => false)) return;
    }
    if (id) {
      try {
        await jsonFetch(`/api/live-control/sessions/${encodeURIComponent(id)}/stop`, { method: "POST", keepalive: true });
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
      set({ errorMsg: liveControlErrorText(err, translateText("Live Control could not be paused.", "暂停失败。")) });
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
      set({ errorMsg: liveControlErrorText(err, translateText("Live Control could not go on.", "恢复失败。")) });
    }
  },

  async sendUtterance(rawText: string) {
    const trimmed = rawText.trim();
    if (!trimmed) return false;
    set({ errorMsg: "", seenError: "", sending: trimmed });
    try {
      const id = await ensureSession();
      if (!id) return false;
      const before = get().snapshot;
      const resp = await jsonFetch<{ accepted?: boolean } | null>(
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
      if (resp?.accepted === false) {
        set({ errorMsg: translateText("The instruction was not taken. Try again.", "指令没有被接受，请重试。") });
        return false;
      }
      // An error of the instruction before is over, though the snapshot that says so is still on its way.
      if (before?.error && get().snapshot === before) set({ snapshot: { ...before, error: null } });
      return true;
    } catch (err) {
      set({ errorMsg: liveControlErrorText(err, translateText("The instruction was not sent. Try again.", "指令没有发送，请重试。")) });
      return false;
    } finally {
      set({ sending: "" });
    }
  },

  async toggleMic(unasked = false) {
    if (get().micOn) {
      // Flush any phrase currently in progress so clicking mic off sends what was just said.
      stopLocalMic(true);
      return;
    }
    if (get().micConnecting) return;
    const run = ++micRun;
    set({ micConnecting: true, ...(!unasked && { errorMsg: "" }) });
    try {
      await openMicrophone(run);
    } finally {
      if (run === micRun) set({ micConnecting: false });
    }
  },

  /** Go on without the real pointer and keyboard, which the user had handed over. */
  async leaveRealPointer() {
    const before = get().snapshot;
    const id = activeSessionId ?? before?.id;
    if (!id) return;
    try {
      const snap = await jsonFetch<LiveControlAudioSnapshot>(`/api/live-control/sessions/${encodeURIComponent(id)}/mode`, {
        method: "POST",
        body: JSON.stringify({ mode: "background", drive_consent: false }),
      });
      applySessionUpdate(before, snap, { errorMsg: "" });
    } catch (err) {
      set({ errorMsg: liveControlErrorText(err, translateText("The mouse and keyboard could not be taken back.", "无法收回鼠标和键盘。")) });
    }
  },

  async openSystemSettings(capability: string) {
    try {
      await jsonFetch(`/api/system/access/${encodeURIComponent(capability)}?open_settings=true`, {
        method: "POST",
      });
    } catch {
      set({ errorMsg: translateText("System Settings could not be opened.", "无法打开系统设置。") });
    }
  },

  closeJob() {
    set({ seenJob: get().snapshot?.job?.id ?? "" });
  },

  closeNotice() {
    set({ seenNotice: get().snapshot?.notice?.at ?? 0 });
  },
}));
