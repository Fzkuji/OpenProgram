"use client";

import { Suspense, useCallback, useEffect, useRef, useState } from "react";
import { useSearchParams } from "next/navigation";
import { ChevronUp, Mic, MicOff, Play, Square, X } from "lucide-react";

import { Button } from "@/components/ui/button";
import { MorphLabel, MotionDrawer } from "@/components/ui/disclosure-motion";
import { Input } from "@/components/ui/input";
import { POPOVER_SURFACE } from "@/components/ui/menu/menu-styles";
import { SimpleSelect } from "@/components/ui/select";
import { ToggleGroup, ToggleGroupItem } from "@/components/ui/toggle-group";
import {
  desktopBridge,
  type NativeActionCue,
  type NativeControl,
} from "@/lib/desktop/bridge/bridge-api";
import { useTranslation } from "@/lib/i18n";
import {
  DuplexVoiceController,
  shouldStopMicOnSessionStopped,
  type DuplexSessionSnapshot,
} from "@/lib/live-control/duplex-audio";
import {
  DEFAULT_LIVE_CONTROL_MODE,
  resolveInitialLiveControlMode,
  type LiveControlMode,
  type LiveControlSnapshot,
} from "@/lib/live-control/live-control-application";
import { liveControlJobText } from "@/lib/live-control/live-control-text";
import { waitForOwnerAuthBootstrap } from "@/lib/net/auth/owner-auth-bootstrap";
import { recoverOwnerAuth } from "@/lib/net/auth/owner-auth-recovery";
import { errorDetailText } from "@/lib/net/error-text";
import { jsonFetch } from "@/lib/net/fetch-client";
import { dictating } from "@/lib/voice/microphone-use";
import { VoiceRecorder } from "@/lib/voice/recorder";
import { cn } from "@/lib/utils";
import styles from "./live-control.module.css";

interface VoiceModelStatus {
  setting?: string;
  resolved?: string | null;
  transport?: "realtime" | "cascaded";
  openai_key?: boolean;
  google_key?: boolean;
  gemini_verified?: boolean;
  choices?: string[];
}

interface HudSnapshot extends LiveControlSnapshot {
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
  default_mode?: LiveControlMode;
  active?: HudSnapshot | null;
  voice_model?: VoiceModelStatus;
}

interface MissingPermission {
  capability: string;
  reason: string;
}

interface SseEnvelope {
  type?: string;
  snapshot?: HudSnapshot;
  event?: {
    session_id?: string;
    type?: string;
    data?: {
      control?: NativeControl;
      cue?: NativeActionCue;
    };
  };
}

const REOPEN_SSE_MS = 2000;
const VOICE_MODEL_SETTING_KEY = "live_control.voice_model";
const VOICE_LEVEL_SPEAKING_THRESHOLD = 0.015;
// Match Electron host's MAX_HEIGHT cap (apps/desktop/main/windows/live-control-bar.js).
const LIVE_CONTROL_MAX_HEIGHT = 340;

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

function LiveControlHud() {
  const { text } = useTranslation();
  const params = useSearchParams();
  const queryMode = params.get("mode");
  const initialTargetApp = params.get("targetApp") || "";

  const [snapshot, publishSnapshot] = useState<HudSnapshot | null>(null);
  const [voiceModel, setVoiceModel] = useState<VoiceModelStatus>({
    setting: "auto",
    resolved: null,
    transport: "cascaded",
  });
  const [inputText, setInputText] = useState("");
  const [micOn, setMicOn] = useState(false);
  const [speaking, setSpeaking] = useState(false);
  const [expanded, setExpanded] = useState(false);
  const [errorMsg, setErrorMsg] = useState("");
  const [missingPermission, setMissingPermission] = useState<MissingPermission | null>(null);
  const [selectPopupOpen, setSelectPopupOpen] = useState(false);

  const recorderRef = useRef<VoiceRecorder | null>(null);
  const duplexRef = useRef<DuplexVoiceController | null>(null);
  const sessionIdRef = useRef<string | null>(null);
  const replacingSessionIdRef = useRef<string | null>(null);
  const snapshotRef = useRef<HudSnapshot | null>(null);
  const teardownSentRef = useRef<string | null>(null);
  const sseRef = useRef<EventSource | null>(null);
  const sseReopenTimerRef = useRef<ReturnType<typeof setTimeout> | undefined>(undefined);
  const mountedRef = useRef(true);

  const setSnapshot = useCallback((incoming: HudSnapshot) => {
    if (!mountedRef.current || sessionIdRef.current !== incoming.id) return;
    snapshotRef.current = incoming;
    publishSnapshot(incoming);
  }, []);

  const stopMic = useCallback(() => {
    duplexRef.current?.stop();
    duplexRef.current = null;
    recorderRef.current?.cancel();
    recorderRef.current = null;
    setMicOn(false);
    setSpeaking(false);
  }, []);

  const openSystemSettings = useCallback(async (capability: string) => {
    try {
      await jsonFetch(`/api/system/access/${encodeURIComponent(capability)}?open_settings=true`, {
        method: "POST",
      });
    } catch {
      setErrorMsg(text("Could not open System Settings.", "无法打开系统设置。"));
    }
  }, [text]);

  const refreshVoiceStatus = useCallback(async () => {
    try {
      const status = await jsonFetch<StatusPayload>("/api/live-control/status", { cache: "no-store" });
      if (status.voice_model) setVoiceModel(status.voice_model);
      return status;
    } catch {
      return null;
    }
  }, []);

  const connectSseRef = useRef<(id: string) => Promise<void>>(async () => {});

  const connectSse = useCallback(
    async (id: string) => {
      await waitForOwnerAuthBootstrap();
      if (!mountedRef.current || sessionIdRef.current !== id) return;
      clearTimeout(sseReopenTimerRef.current);
      sseRef.current?.close();
      const source = new EventSource(`/api/live-control/sessions/${encodeURIComponent(id)}/events`);
      sseRef.current = source;
      source.onmessage = (ev) => {
        if (sseRef.current !== source || sessionIdRef.current !== id) {
          source.close();
          return;
        }
        try {
          const parsed = JSON.parse(ev.data) as SseEnvelope;
          if (parsed.snapshot && parsed.snapshot.id !== id) return;
          if (parsed.event?.session_id && parsed.event.session_id !== id) return;
          const isStopped =
            parsed.type === "session.stopped" ||
            parsed.event?.type === "session.stopped" ||
            parsed.snapshot?.state === "stopped";
          if (
            isStopped &&
            !shouldStopMicOnSessionStopped({
              eventSessionId: id,
              activeSessionId: sessionIdRef.current,
              replacingSessionId: replacingSessionIdRef.current,
              isCurrentSource: sseRef.current === source,
            })
          ) {
            source.close();
            return;
          }
          if (parsed.snapshot) {
            setSnapshot(parsed.snapshot);
          }
          const ctrl = parsed.event?.data?.control;
          if (ctrl && typeof ctrl.session_id === "string") {
            desktopBridge()?.nativeControl?.(ctrl);
          }
          const cue = parsed.event?.data?.cue;
          if (cue && typeof cue.session_id === "string") {
            desktopBridge()?.nativeActionCue?.(cue);
          }
          if (isStopped) {
            stopMic();
            clearTimeout(sseReopenTimerRef.current);
            source.close();
            if (sseRef.current === source) sseRef.current = null;
            const stoppedId = sessionIdRef.current ?? id;
            clearOverlayForSession(stoppedId);
            if (sessionIdRef.current === stoppedId) {
              sessionIdRef.current = null;
            }
            if (stoppedId && teardownSentRef.current !== stoppedId) {
              teardownSentRef.current = stoppedId;
              void jsonFetch(`/api/live-control/sessions/${encodeURIComponent(stoppedId)}/stop`, {
                method: "POST",
              }).catch(() => {});
            }
          }
        } catch {
          // ignore malformed SSE frame
        }
      };
      source.onerror = () => {
        if (!mountedRef.current || source.readyState !== EventSource.CLOSED) return;
        if (sseRef.current !== source) return;
        sseReopenTimerRef.current = setTimeout(() => {
          void recoverOwnerAuth().finally(() => {
            if (mountedRef.current && sseRef.current === source && sessionIdRef.current === id) void connectSseRef.current(id);
          });
        }, REOPEN_SSE_MS);
      };
    },
    [setSnapshot, stopMic],
  );

  useEffect(() => {
    connectSseRef.current = connectSse;
  }, [connectSse]);

  const ensureSession = useCallback(async () => {
    try {
      const status = await jsonFetch<StatusPayload>("/api/live-control/status", { cache: "no-store" });
      if (status.voice_model) setVoiceModel(status.voice_model);
      if (status.available === false) {
        setMissingPermission({
          capability: status.capability || "accessibility",
          reason: status.reason || text("Missing required macOS permission.", "缺少必需的系统权限。"),
        });
        return null;
      }
      setMissingPermission(null);
      if (status.active && status.active.state !== "stopped") {
        sessionIdRef.current = status.active.id;
        setSnapshot(status.active);
        return status.active.id;
      }
      const startMode = resolveInitialLiveControlMode(queryMode, status.default_mode);
      const snap = await jsonFetch<HudSnapshot>("/api/live-control/sessions", {
        method: "POST",
        body: JSON.stringify({
          mode: startMode,
          ...(initialTargetApp ? { target_app: initialTargetApp } : {}),
        }),
      });
      sessionIdRef.current = snap.id;
      setSnapshot(snap);
      return snap.id;
    } catch (err) {
      setErrorMsg(
        err instanceof Error && err.message
          ? err.message
          : text("Live Control is unavailable.", "实时控制不可用。"),
      );
      return null;
    }
  }, [initialTargetApp, queryMode, setSnapshot, text]);

  useEffect(() => {
    mountedRef.current = true;
    document.documentElement.style.background = "transparent";
    document.body.style.background = "transparent";

    const releaseOnHide = () => {
      if (document.hidden) stopMic();
    };
    const releaseOnCloseOrError = () => {
      stopMic();
    };
    document.addEventListener("visibilitychange", releaseOnHide);
    window.addEventListener("pagehide", releaseOnCloseOrError);
    window.addEventListener("beforeunload", releaseOnCloseOrError);
    window.addEventListener("error", releaseOnCloseOrError);
    window.addEventListener("unhandledrejection", releaseOnCloseOrError);

    void (async () => {
      const id = await ensureSession();
      if (!id || !mountedRef.current) return;
      await connectSse(id);
    })();

    return () => {
      mountedRef.current = false;
      document.removeEventListener("visibilitychange", releaseOnHide);
      window.removeEventListener("pagehide", releaseOnCloseOrError);
      window.removeEventListener("beforeunload", releaseOnCloseOrError);
      window.removeEventListener("error", releaseOnCloseOrError);
      window.removeEventListener("unhandledrejection", releaseOnCloseOrError);
      clearTimeout(sseReopenTimerRef.current);
      sseRef.current?.close();
      sseRef.current = null;
      stopMic();
      clearOverlayForSession(sessionIdRef.current);
    };
  }, [connectSse, ensureSession, stopMic]);

  const showGeminiDisclosure =
    voiceModel.setting === "google/gemini-live-1" ||
    voiceModel.resolved === "google/gemini-live-1";

  // Watch portalled Select listboxes so Electron expands up to LIVE_CONTROL_MAX_HEIGHT
  // for popup headroom while a dropdown is open.
  useEffect(() => {
    const checkPopup = () => {
      const nodes = document.querySelectorAll<HTMLElement>('[role="listbox"]');
      let open = false;
      for (const node of nodes) {
        if (node.getAttribute("data-state") === "closed") continue;
        const rect = node.getBoundingClientRect();
        if (rect.width > 0 && rect.height > 0) {
          open = true;
          break;
        }
      }
      setSelectPopupOpen(open);
    };
    const observer = new MutationObserver(checkPopup);
    observer.observe(document.body, { childList: true, subtree: false });
    return () => observer.disconnect();
  }, []);

  useEffect(() => {
    const drawerExtra = expanded ? (showGeminiDisclosure ? 80 : 44) : 0;
    const baseHeight = 76 + (missingPermission ? 74 : 0) + drawerExtra;
    const height = Math.min(
      LIVE_CONTROL_MAX_HEIGHT,
      selectPopupOpen ? LIVE_CONTROL_MAX_HEIGHT : baseHeight,
    );
    desktopBridge()?.liveControl?.resizeBar(height);
  }, [expanded, missingPermission, showGeminiDisclosure, selectPopupOpen]);

  const sendUtterance = useCallback(async (raw: string) => {
    const cleaned = raw.trim();
    const id = sessionIdRef.current ?? (await ensureSession());
    if (!cleaned || !id) return;
    setErrorMsg("");
    try {
      await jsonFetch(`/api/live-control/sessions/${encodeURIComponent(id)}/utterance`, {
        method: "POST",
        body: JSON.stringify({ text: cleaned }),
      });
    } catch (err) {
      setErrorMsg(
        err instanceof Error && err.message
          ? err.message
          : text("Could not send command.", "发送指令失败。"),
      );
    }
  }, [ensureSession, text]);

  const uploadPhraseWav = useCallback(async (curId: string, wav: Blob) => {
    await waitForOwnerAuthBootstrap();
    const sendOnce = () =>
      fetch(`/api/live-control/sessions/${encodeURIComponent(curId)}/audio`, {
        method: "POST",
        headers: { "Content-Type": "audio/wav" },
        body: wav,
      });
    try {
      let resp = await sendOnce();
      if (resp.status === 401 && (await recoverOwnerAuth())) {
        resp = await sendOnce();
      }
      if (!resp.ok) {
        const body = (await resp.json().catch(() => ({}))) as { error?: unknown };
        setErrorMsg(
          errorDetailText(
            body.error,
            text("Speech transcription failed.", "语音转写失败。"),
          ),
        );
      }
    } catch {
      setErrorMsg(text("Cannot reach worker for speech transcription.", "无法连接 Worker 进行语音转写。"));
    }
  }, [text]);

  const updateVoiceModel = useCallback(
    async (value: string) => {
      setErrorMsg("");
      try {
        await jsonFetch("/api/settings", {
          method: "POST",
          body: JSON.stringify({ key: VOICE_MODEL_SETTING_KEY, value }),
        });
        if (micOn) {
          stopMic();
        }
        await refreshVoiceStatus();
      } catch (err) {
        setErrorMsg(
          err instanceof Error && err.message
            ? err.message
            : text("Could not save voice model.", "保存语音模型失败。"),
        );
      }
    },
    [micOn, refreshVoiceStatus, stopMic, text],
  );

  const toggleMic = useCallback(async () => {
    if (micOn) {
      duplexRef.current?.stop();
      duplexRef.current = null;
      recorderRef.current?.stop();
      recorderRef.current = null;
      setMicOn(false);
      setSpeaking(false);
      return;
    }

    const latestStatus = await refreshVoiceStatus();
    const vm = latestStatus?.voice_model ?? voiceModel;
    const resolvedModel = vm.transport === "realtime" && vm.resolved ? vm.resolved : null;

    if (resolvedModel) {
      const controller = new DuplexVoiceController({
        stopSession: async (oldId) => {
          replacingSessionIdRef.current = oldId;
          teardownSentRef.current = oldId;
          clearTimeout(sseReopenTimerRef.current);
          sseRef.current?.close();
          sseRef.current = null;
          clearOverlayForSession(oldId);
          await jsonFetch(`/api/live-control/sessions/${encodeURIComponent(oldId)}/stop`, {
            method: "POST",
            body: JSON.stringify({ replaced: true }),
          }).catch(() => {});
        },
        startRealtimeSession: async ({ mode, driveConsent, realtimeModel }) => {
          await waitForOwnerAuthBootstrap();
          const snap = await jsonFetch<HudSnapshot>("/api/live-control/sessions", {
            method: "POST",
            body: JSON.stringify({
              mode,
              transport: "realtime",
              realtime_model: realtimeModel,
              continues: replacingSessionIdRef.current ?? undefined,
              ...(driveConsent ? { drive_consent: true } : {}),
              ...(initialTargetApp ? { target_app: initialTargetApp } : {}),
            }),
          });
          return snap;
        },
      });
      duplexRef.current = controller;
      try {
        const snap = await controller.start({
          currentSnapshot: (snapshotRef.current as DuplexSessionSnapshot | null) ?? null,
          realtimeModel: resolvedModel,
          wsUrlForSession: wsUrlForLiveControl,
          onLevel: (level) => setSpeaking(level >= VOICE_LEVEL_SPEAKING_THRESHOLD),
          onSession: (nextSnap) => {
            const hudSnap = nextSnap as HudSnapshot;
            replacingSessionIdRef.current = null;
            sessionIdRef.current = hudSnap.id;
            teardownSentRef.current = null;
            setSnapshot(hudSnap);
            void connectSse(hudSnap.id);
          },
          onError: (reason) => setErrorMsg(reason),
          onClose: () => {
            if (duplexRef.current === controller) {
              duplexRef.current = null;
            }
            setMicOn(false);
            setSpeaking(false);
          },
        });
        replacingSessionIdRef.current = null;
        sessionIdRef.current = snap.id;
        setMicOn(true);
        setErrorMsg("");
      } catch (err) {
        if (replacingSessionIdRef.current && sessionIdRef.current === replacingSessionIdRef.current) {
          sessionIdRef.current = null;
        }
        replacingSessionIdRef.current = null;
        if (duplexRef.current === controller) {
          duplexRef.current = null;
        }
        setMicOn(false);
        setSpeaking(false);
        setErrorMsg(
          err instanceof Error && err.message
            ? err.message
            : text("Microphone access denied.", "麦克风权限被拒绝。"),
        );
      }
      return;
    }

    const id = sessionIdRef.current ?? (await ensureSession());
    if (!id) return;
    try {
      const rec = new VoiceRecorder({
        onLevel(_level, isSpeaking) {
          // What someone dictates is not for the session.
          const elsewhere = dictating();
          if (elsewhere) rec.restart();
          setSpeaking(isSpeaking && !elsewhere);
        },
        onPhrase(wav) {
          const curId = sessionIdRef.current;
          if (!curId) return;
          void uploadPhraseWav(curId, wav);
        },
      });
      await rec.start();
      recorderRef.current = rec;
      setMicOn(true);
      setErrorMsg("");
    } catch {
      setErrorMsg(text("Microphone access denied.", "麦克风权限被拒绝。"));
    }
  }, [connectSse, ensureSession, initialTargetApp, micOn, refreshVoiceStatus, setSnapshot, text, uploadPhraseWav, voiceModel]);

  // HTTP actions can complete after a newer SSE frame or a session change.
  // Apply replies and errors only to the snapshot on which the action began.
  const postSnapshot = useCallback(async (
    action: "/mode" | "/pause" | "/resume",
    fallback?: string,
    body?: Record<string, unknown>,
  ): Promise<boolean> => {
    const id = sessionIdRef.current;
    const before = snapshotRef.current;
    if (!id || !before || before.id !== id) return false;
    const current = () => mountedRef.current && sessionIdRef.current === id && snapshotRef.current === before;
    try {
      const next = await jsonFetch<HudSnapshot>(
        `/api/live-control/sessions/${encodeURIComponent(id)}${action}`,
        { method: "POST", ...(body && { body: JSON.stringify(body) }) },
      );
      if (!current() || next.id !== id) return false;
      setSnapshot(next);
      return true;
    } catch (err) {
      if (fallback && current()) {
        setErrorMsg(err instanceof Error && err.message ? err.message : fallback);
      }
      return false;
    }
  }, [setSnapshot]);

  // Choosing the mode is the consent to it.
  const switchMode = useCallback(async (mode: LiveControlMode) => {
    if (await postSnapshot("/mode", text("Mode switch failed.", "切换模式失败。"), {
      mode, ...(mode === "drive" ? { drive_consent: true } : {}),
    })) setErrorMsg("");
  }, [postSnapshot, text]);

  const togglePause = useCallback(async () => {
    if (!snapshot) return;
    const action = snapshot.state === "paused" ? "/resume" : "/pause";
    await postSnapshot(action, text("Could not update session state.", "更新对话状态失败。"));
  }, [postSnapshot, snapshot, text]);

  const stopCurrentRun = useCallback(async () => {
    stopMic();
    await postSnapshot("/pause", text("Could not stop the current run.", "无法停止当前任务。"));
  }, [postSnapshot, stopMic, text]);

  const stopAndClose = useCallback(async () => {
    stopMic();
    const id = sessionIdRef.current;
    sessionIdRef.current = null;
    clearOverlayForSession(id);
    if (id && teardownSentRef.current !== id) {
      teardownSentRef.current = id;
      await jsonFetch(`/api/live-control/sessions/${encodeURIComponent(id)}/stop`, {
        method: "POST",
      }).catch(() => {});
    }
    desktopBridge()?.liveControl?.closeBar();
  }, [stopMic]);

  // Dismiss locally opened HUD drawers on Escape when no Select popup owns Escape.
  useEffect(() => {
    const onKeyDown = (event: KeyboardEvent) => {
      if (event.key !== "Escape" || selectPopupOpen) return;
      if (expanded) {
        event.preventDefault();
        setExpanded(false);
      }
    };
    window.addEventListener("keydown", onKeyDown);
    return () => window.removeEventListener("keydown", onKeyDown);
  }, [expanded, selectPopupOpen]);

  const stateKey = micOn && speaking ? "listening" : (snapshot?.state ?? "idle");
  const isActiveRun =
    stateKey === "listening"
    || stateKey === "working";
  const isPaused = stateKey === "paused";
  const stateText =
    stateKey === "idle" ? text("Ready", "就绪")
    : stateKey === "listening" ? text("Listening", "聆听中")
    : stateKey === "working" ? text("Working", "执行中")
    : stateKey === "paused" ? text("Paused", "已暂停")
    : stateKey === "stopped" ? text("Stopped", "已停止")
    : stateKey === "error" ? text("Error", "出错")
    : stateKey;
  const currentMode = snapshot?.mode ?? DEFAULT_LIVE_CONTROL_MODE;
  const missingCapabilityLabel = missingPermission?.capability === "screen_recording"
    ? text("Screen Recording permission required", "缺少“屏幕录制”权限")
    : missingPermission?.capability === "accessibility"
      ? text("Accessibility permission required", "缺少“辅助功能”权限")
      : text("System permission required", "缺少系统权限");
  const drawerLabel = expanded
    ? text("Hide", "收起")
    : text("Voice", "语音");
  const voiceOptions = [
    {
      value: "auto",
      label: voiceModel.openai_key
        ? text("Auto (OpenAI Realtime)", "自动（OpenAI 实时语音）")
        : voiceModel.google_key && voiceModel.gemini_verified
          ? text("Auto (Gemini Live)", "自动（Gemini 实时语音）")
          : text("Auto (Turn-by-turn)", "自动（逐句转写）"),
    },
    { value: "openai/gpt-realtime-2.1", label: text("OpenAI Realtime", "OpenAI 实时语音") },
    {
      value: "google/gemini-live-1",
      label: voiceModel.gemini_verified
        ? text("Gemini Live", "Gemini 实时语音")
        : text("Gemini Live (Unverified)", "Gemini 实时语音（未验证）"),
    },
    { value: "cascaded", label: text("Turn-by-turn", "逐句转写") },
  ];

  return (
    <div className="fixed inset-0 flex items-end justify-center p-6 pointer-events-none">
      <div
        data-live-control-hud=""
        className={cn(
          POPOVER_SURFACE,
          styles.hud,
          // Concentric outer/inner radii: rounded-2xl (16px) = p-2 (8px) + rounded-md (8px) inner cards.
          "w-full max-w-[560px] max-h-full overflow-y-auto rounded-2xl p-2 flex flex-col gap-2 pointer-events-auto",
        )}
      >
        <div className="flex items-center gap-1.5">
          <span
            className="inline-flex shrink-0 items-center gap-1.5 px-2 py-0.5 rounded-full text-fs-2xs font-semibold bg-bg-secondary text-text-primary whitespace-nowrap"
            data-testid="live-control-state"
          >
            <span className={styles.dot} data-state={stateKey} />
            {stateText}
          </span>

          <form
            className="flex-1 min-w-0 sm:min-w-[240px] flex items-center"
            onSubmit={(e) => {
              e.preventDefault();
              void sendUtterance(inputText);
              setInputText("");
            }}
          >
            <Input
              className="h-(--ui-button-h-sm) w-full bg-bg-input text-fs-sm"
              value={inputText}
              onChange={(e) => setInputText(e.target.value)}
              placeholder={text("Tell Live Control what to do…", "输入或说出要执行的操作…")}
            />
          </form>

          <Button
            type="button"
            variant="elevated"
            size="icon-sm"
            aria-pressed={micOn}
            aria-label={micOn ? text("Mute microphone", "关闭麦克风") : text("Voice input", "开启语音输入")}
            title={micOn ? text("Mute microphone", "关闭麦克风") : text("Voice input", "开启语音输入")}
            onClick={() => void toggleMic()}
          >
            {micOn ? <Mic size={14} /> : <MicOff size={14} />}
          </Button>

          {isPaused ? (
            <Button
              type="button"
              variant="elevated"
              size="icon-sm"
              onClick={() => void togglePause()}
              aria-label={text("Resume", "继续")}
              title={text("Resume", "继续")}
            >
              <Play size={14} />
            </Button>
          ) : null}

          {isActiveRun ? (
            <Button
              type="button"
              variant="destructive"
              size="icon-sm"
              onClick={() => void stopCurrentRun()}
              aria-label={text("Stop current run", "停止当前任务")}
              title={text("Stop current run", "停止当前任务")}
            >
              <Square size={12} />
            </Button>
          ) : null}

          <Button
            type="button"
            variant="ghost"
            size="icon-sm"
            onClick={() => void stopAndClose()}
            aria-label={text("Close Live Control", "关闭实时控制")}
            title={text("Close Live Control", "关闭实时控制")}
          >
            <X size={14} />
          </Button>
        </div>

        <MotionDrawer open={Boolean(missingPermission)}>
          {missingPermission ? (
            <div className={cn(styles.confirmCard, "flex items-center justify-between gap-2 px-2.5 py-2 rounded-md text-fs-xs")}>
              <div className="min-w-0 flex-1">
                <div className="font-semibold truncate">{missingCapabilityLabel}</div>
                <div className="text-fs-2xs text-text-secondary truncate">{missingPermission.reason}</div>
              </div>
              <div className="flex items-center gap-1.5">
                <Button
                  type="button"
                  size="sm"
                  onClick={() => void openSystemSettings(missingPermission.capability)}
                >
                  {text("Open System Settings", "打开系统设置")}
                </Button>
              </div>
            </div>
          ) : null}
        </MotionDrawer>

        <div className="flex items-center justify-between gap-2 text-fs-2xs text-text-secondary">
          <ToggleGroup
            type="single"
            variant="segmented"
            size="xs"
            value={currentMode}
            onValueChange={(value) => {
              if (value && value !== currentMode) void switchMode(value as LiveControlMode);
            }}
            aria-label={text("Control mode", "控制模式")}
            className="shrink-0"
          >
            <ToggleGroupItem value="dry-run" className="px-2 text-fs-xs">
              {text("Guide", "指导")}
            </ToggleGroupItem>
            <ToggleGroupItem value="background" className="px-2 text-fs-xs">
              {text("Background", "后台")}
            </ToggleGroupItem>
            <ToggleGroupItem value="drive" className="px-2 text-fs-xs">
              {text("Drive", "接管")}
            </ToggleGroupItem>
          </ToggleGroup>
          <span className={cn("min-w-0 flex-1 truncate", errorMsg ? "text-destructive" : undefined)}>
            {errorMsg || (snapshot?.job && liveControlJobText(snapshot.job)) || text("Esc ×2 stops everything", "双击 Esc 立即终止")}
          </span>
          <span className="inline-flex items-center gap-2 shrink-0">
            <Button
              type="button"
              variant="ghost"
              size="xs"
              aria-expanded={expanded}
              onClick={() => setExpanded((v) => !v)}
            >
              <MorphLabel text={drawerLabel} />
              <ChevronUp
                size={12}
                className="op-disclosure-chev"
                data-open={expanded ? "true" : "false"}
              />
            </Button>
          </span>
        </div>

        <MotionDrawer open={expanded}>
          <div className="flex flex-col gap-2 border-t border-border-light pt-1.5">
            <div className="flex items-center justify-between gap-2 text-fs-2xs text-text-secondary">
              <span className="shrink-0">{text("Voice model", "语音模型")}</span>
              <SimpleSelect
                size="sm"
                className="text-fs-xs"
                value={voiceModel.setting || "auto"}
                onValueChange={(value) => void updateVoiceModel(value)}
                options={voiceOptions}
                aria-label={text("Voice model", "语音模型")}
              />
            </div>
            {showGeminiDisclosure ? (
              <div className="text-fs-2xs text-text-secondary leading-snug">
                {text(
                  "On Google's free tier, audio and screen frames sent to Gemini may be used by Google to improve its products.",
                  "使用 Google 免费额度时，发送给 Gemini 的音频和屏幕画面可能会被 Google 用于改进产品。",
                )}
              </div>
            ) : null}
          </div>
        </MotionDrawer>
      </div>
    </div>
  );
}

export default function Page() {
  return (
    <Suspense>
      <LiveControlHud />
    </Suspense>
  );
}
