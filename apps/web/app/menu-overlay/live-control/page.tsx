"use client";

import { Suspense, useCallback, useEffect, useMemo, useRef, useState } from "react";
import { useSearchParams } from "next/navigation";
import { ArrowUpRight, ChevronUp, Mic, MicOff, Play, SendHorizontal, Square, X } from "lucide-react";

import { Button } from "@/components/ui/button";
import { Checkbox } from "@/components/ui/checkbox";
import { MorphLabel, MotionDrawer } from "@/components/ui/disclosure-motion";
import { Input } from "@/components/ui/input";
import { POPOVER_SURFACE } from "@/components/ui/menu/menu-styles";
import { SimpleSelect, type SimpleSelectOption } from "@/components/ui/select";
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
  computeHudHeight,
  remainingConfirmSeconds,
  resolveInitialLiveControlMode,
  type LiveControlMode,
  type LiveControlNeedsDrive,
  type LiveControlSnapshot,
} from "@/lib/live-control/live-control-application";
import { createLiveConfirmations, noticeForPrompt, scheduleConfirmationExpiry, type ConfirmationNotice } from "@/lib/live-control/confirmations";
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

interface HandoffCardRecord {
  handoff_id: string;
  task: string;
  target_session_id: string | null;
  target_project_id: string | null;
  target_title: string;
  with_screenshot: boolean;
  has_screenshot: boolean;
  status: "draft" | "queued" | "running" | "done" | "failed" | "cancelled";
  result_preview: string;
  error: string | null;
  fallback_notice: string | null;
}

interface QuickEntryTargetsResponse {
  projects?: Array<{ id: string; name: string; is_default?: boolean }>;
  recent_sessions?: Array<{ id: string; title: string; project_name?: string }>;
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
      id?: string;
      control?: NativeControl;
      cue?: NativeActionCue;
      handoff?: HandoffCardRecord;
      command?: string;
      error?: string;
      at?: number;
    };
  };
}

const NEW_CONV_TARGET = "__new__";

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
  const initialOriginSessionId = params.get("sessionId") || "";

  const [snapshot, publishSnapshot] = useState<HudSnapshot | null>(null);
  const [voiceModel, setVoiceModel] = useState<VoiceModelStatus>({
    setting: "auto",
    resolved: null,
    transport: "cascaded",
  });
  const [inputText, setInputText] = useState("");
  const [micOn, setMicOn] = useState(false);
  const [speaking, setSpeaking] = useState(false);
  const [expandedSteps, setExpandedSteps] = useState(false);
  const [errorMsg, setErrorMsg] = useState("");
  const [notice, setConfirmNotice] = useState<ConfirmationNotice | null>(null);
  const [nowMs, setNowMs] = useState(() => Date.now());
  const [drivePrompt, setDrivePrompt] = useState(false);
  const [handoffCard, setHandoffCard] = useState<HandoffCardRecord | null>(null);
  const [handoffTask, setHandoffTask] = useState("");
  const [handoffTarget, setHandoffTarget] = useState(initialOriginSessionId || NEW_CONV_TARGET);
  const [handoffScreenshot, setHandoffScreenshot] = useState(true);
  const [handoffTargets, setHandoffTargets] = useState<QuickEntryTargetsResponse>({});
  const [handoffSending, setHandoffSending] = useState(false);
  const [needsDrive, setNeedsDrive] = useState<LiveControlNeedsDrive | null>(null);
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

  const [confirmations] = useState(createLiveConfirmations<HudSnapshot>);
  const respondToConfirmation = (id: string, confirmId: string, approved: boolean) => confirmations.respond(id, confirmId, approved, {
    current: () => mountedRef.current && snapshotRef.current?.id === sessionIdRef.current
      ? snapshotRef.current : null,
    publish: (feedback, next) => {
      if (!mountedRef.current) return;
      setConfirmNotice(feedback);
      if (next) {
        snapshotRef.current = next;
        publishSnapshot(next);
      }
    },
  });
  const setSnapshot = useCallback((incoming: HudSnapshot, resolvedId?: string) => {
    if (!mountedRef.current || sessionIdRef.current !== incoming.id) return;
    const next = confirmations.receive(incoming, snapshotRef.current, resolvedId);
    snapshotRef.current = next;
    publishSnapshot(next);
  }, [confirmations]);

  useEffect(() => scheduleConfirmationExpiry(snapshot, (current) => {
    if (snapshotRef.current === current) setSnapshot(current);
  }), [snapshot, setSnapshot]);

  const loadHandoffTargets = useCallback(async () => {
    try {
      const data = await jsonFetch<QuickEntryTargetsResponse>("/api/chat/quick-entry/targets", { cache: "no-store" });
      setHandoffTargets(data || {});
    } catch {
      // Keep default new-conversation target when targets cannot be fetched.
    }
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
            const resolvedId = parsed.event?.type === "confirmation.resolved" ? parsed.event.data?.id : undefined;
            setSnapshot(parsed.snapshot, resolvedId);
            if (parsed.snapshot.mode !== "background") {
              setNeedsDrive(null);
            } else {
              setNeedsDrive(parsed.snapshot.needs_drive ?? null);
            }
          }
          if (parsed.event?.type === "mode.needs_drive") {
            setNeedsDrive({
              command: String(parsed.event.data?.command || ""),
              error: String(parsed.event.data?.error || ""),
              at: parsed.event.data?.at,
            });
          } else if (
            parsed.event?.type === "mode.changed"
            || parsed.event?.type === "mode.needs_drive_dismissed"
          ) {
            setNeedsDrive(null);
          }
          const ctrl = parsed.event?.data?.control;
          if (ctrl && typeof ctrl.session_id === "string") {
            desktopBridge()?.nativeControl?.(ctrl);
          }
          const cue = parsed.event?.data?.cue;
          if (cue && typeof cue.session_id === "string") {
            desktopBridge()?.nativeActionCue?.(cue);
          }
          const incomingHandoff = parsed.event?.data?.handoff;
          if (incomingHandoff && typeof incomingHandoff.handoff_id === "string") {
            setHandoffCard(incomingHandoff);
            if (incomingHandoff.status === "draft") {
              setHandoffTask(incomingHandoff.task);
              setHandoffTarget(incomingHandoff.target_session_id || initialOriginSessionId || NEW_CONV_TARGET);
              setHandoffScreenshot(incomingHandoff.with_screenshot);
              void loadHandoffTargets();
            }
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
    [initialOriginSessionId, loadHandoffTargets, setSnapshot, stopMic],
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
        setNeedsDrive(status.active.needs_drive ?? null);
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
      setNeedsDrive(snap.needs_drive ?? null);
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
    const hasSteps = Boolean(snapshot?.steps.length);
    const drawerExtra = expandedSteps ? (showGeminiDisclosure ? 80 : 44) : 0;
    const handoffHeight = handoffCard && handoffCard.status !== "cancelled" ? 132 : 0;
    const baseHeight = computeHudHeight(
      snapshot,
      expandedSteps && hasSteps,
      Boolean(drivePrompt),
      Boolean(needsDrive && (snapshot?.mode ?? DEFAULT_LIVE_CONTROL_MODE) === "background"),
      Boolean(missingPermission),
    ) + drawerExtra + handoffHeight;
    const height = Math.min(
      LIVE_CONTROL_MAX_HEIGHT,
      selectPopupOpen ? LIVE_CONTROL_MAX_HEIGHT : baseHeight,
    );
    desktopBridge()?.liveControl?.resizeBar(height);
  }, [snapshot, expandedSteps, drivePrompt, handoffCard, needsDrive, missingPermission, showGeminiDisclosure, selectPopupOpen]);

  const openHandoffDraft = useCallback(async () => {
    const id = sessionIdRef.current ?? (await ensureSession());
    if (!id) return;
    const seedTask = inputText.trim() || snapshot?.task?.trim() || "";
    setErrorMsg("");
    void loadHandoffTargets();
    try {
      const rec = await jsonFetch<HandoffCardRecord>(
        `/api/live-control/sessions/${encodeURIComponent(id)}/handoffs`,
        {
          method: "POST",
          body: JSON.stringify({
            task: seedTask,
            target_session_id: initialOriginSessionId || null,
            with_screenshot: true,
            allow_empty: true,
          }),
        },
      );
      setHandoffCard(rec);
      setHandoffTask(rec.task);
      setHandoffTarget(rec.target_session_id || NEW_CONV_TARGET);
      setHandoffScreenshot(rec.with_screenshot);
      if (seedTask) setInputText("");
    } catch (err) {
      setErrorMsg(
        err instanceof Error && err.message
          ? err.message
          : text("Could not prepare handoff.", "准备任务交接失败。"),
      );
    }
  }, [ensureSession, initialOriginSessionId, inputText, loadHandoffTargets, snapshot?.task, text]);

  const submitHandoff = useCallback(async () => {
    const id = sessionIdRef.current;
    if (!id || !handoffCard || handoffSending) return;
    setHandoffSending(true);
    setErrorMsg("");
    try {
      const targetSessionId = handoffTarget === NEW_CONV_TARGET ? null : handoffTarget;
      const rec = await jsonFetch<HandoffCardRecord>(
        `/api/live-control/sessions/${encodeURIComponent(id)}/handoffs/${encodeURIComponent(handoffCard.handoff_id)}/submit`,
        {
          method: "POST",
          body: JSON.stringify({
            task: handoffTask,
            target_session_id: targetSessionId,
            with_screenshot: handoffScreenshot,
          }),
        },
      );
      setHandoffCard(rec);
    } catch (err) {
      setErrorMsg(
        err instanceof Error && err.message
          ? err.message
          : text("Please click Send with your mouse to confirm.", "请用鼠标点击发送以确认交接。"),
      );
    } finally {
      setHandoffSending(false);
    }
  }, [handoffCard, handoffScreenshot, handoffSending, handoffTarget, handoffTask, text]);

  const cancelHandoff = useCallback(async () => {
    const id = sessionIdRef.current;
    if (!id || !handoffCard) {
      setHandoffCard(null);
      return;
    }
    try {
      await jsonFetch(
        `/api/live-control/sessions/${encodeURIComponent(id)}/handoffs/${encodeURIComponent(handoffCard.handoff_id)}/cancel`,
        { method: "POST" },
      );
    } catch {
      // Ignore cancel errors if already finished.
    }
    setHandoffCard(null);
  }, [handoffCard]);

  const openTargetConversation = useCallback((sessionId: string) => {
    const bridge = desktopBridge();
    if (bridge?.liveControl?.openSession) {
      void bridge.liveControl.openSession(sessionId);
      return;
    }
    window.open(`/chat?open_session=${encodeURIComponent(sessionId)}`, "_blank", "noopener,noreferrer");
  }, []);

  const handoffTargetOptions = useMemo<SimpleSelectOption[]>(() => {
    const opts: SimpleSelectOption[] = [
      { value: NEW_CONV_TARGET, label: text("New conversation (Default)", "新建对话（默认项目）") },
    ];
    const recent = handoffTargets.recent_sessions ?? [];
    for (const s of recent) {
      opts.push({
        value: s.id,
        label: s.title || s.id,
      });
    }
    if (
      initialOriginSessionId &&
      !opts.some((o) => o.value === initialOriginSessionId)
    ) {
      opts.splice(1, 0, {
        value: initialOriginSessionId,
        label: text("Current conversation", "当前对话"),
      });
    }
    return opts;
  }, [handoffTargets.recent_sessions, initialOriginSessionId, text]);

  useEffect(() => {
    if (!snapshot?.pending_confirmations.length) return;
    const timer = setInterval(() => setNowMs(Date.now()), 500);
    return () => clearInterval(timer);
  }, [snapshot?.pending_confirmations.length]);

  const sendUtterance = useCallback(async (raw: string) => {
    const cleaned = raw.trim();
    const id = sessionIdRef.current ?? (await ensureSession());
    if (!cleaned || !id) return;
    setErrorMsg("");
    try {
      await jsonFetch(`/api/live-control/sessions/${encodeURIComponent(id)}/utterance`, {
        method: "POST",
        body: JSON.stringify({ text: cleaned, final: true }),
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
    action: "/mode" | "/needs-drive/dismiss" | "/pause" | "/resume",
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

  const switchMode = useCallback(async (mode: LiveControlMode, driveConsent = false) => {
    if (!sessionIdRef.current) return;
    if (mode === "drive" && !driveConsent && !snapshot?.drive_consent) {
      setDrivePrompt(true);
      return;
    }
    setDrivePrompt(false);
    if (await postSnapshot("/mode", text("Mode switch failed.", "切换模式失败。"), {
      mode, ...(driveConsent ? { drive_consent: true } : {}),
    })) {
      setNeedsDrive(null);
      setErrorMsg("");
    }
  }, [postSnapshot, snapshot?.drive_consent, text]);

  const dismissNeedsDrive = useCallback(async () => {
    setNeedsDrive(null);
    // The next SSE snapshot reconciles a failed dismissal.
    await postSnapshot("/needs-drive/dismiss");
  }, [postSnapshot]);

  const togglePause = useCallback(async () => {
    if (!snapshot) return;
    const action = snapshot.state === "paused" ? "/resume" : "/pause";
    await postSnapshot(action, text("Could not update session state.", "更新会话状态失败。"));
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
      if (handoffCard && handoffCard.status !== "cancelled") {
        event.preventDefault();
        if (handoffCard.status === "draft" || handoffCard.status === "queued" || handoffCard.status === "failed") {
          void cancelHandoff();
        } else {
          setHandoffCard(null);
        }
      } else if (drivePrompt) {
        event.preventDefault();
        setDrivePrompt(false);
      } else if (needsDrive) {
        event.preventDefault();
        void dismissNeedsDrive();
      } else if (expandedSteps) {
        event.preventDefault();
        setExpandedSteps(false);
      }
    };
    window.addEventListener("keydown", onKeyDown);
    return () => window.removeEventListener("keydown", onKeyDown);
  }, [cancelHandoff, dismissNeedsDrive, drivePrompt, expandedSteps, handoffCard, needsDrive, selectPopupOpen]);

  const activeConfirm = snapshot?.pending_confirmations[0] ?? null;
  const confirmNotice = noticeForPrompt(snapshot, notice);
  const recentSteps = snapshot?.steps.slice(-3) ?? [];
  const stateKey = micOn && speaking ? "listening" : (snapshot?.state ?? "idle");
  const isActiveRun =
    stateKey === "listening"
    || stateKey === "thinking"
    || stateKey === "working"
    || stateKey === "confirming";
  const isPaused = stateKey === "paused";
  const stateText =
    stateKey === "idle" ? text("Ready", "就绪")
    : stateKey === "listening" ? text("Listening", "聆听中")
    : stateKey === "thinking" ? text("Thinking", "思考中")
    : stateKey === "working" ? text("Working", "执行中")
    : stateKey === "confirming" ? text("Confirm", "待确认")
    : stateKey === "paused" ? text("Paused", "已暂停")
    : stateKey === "stopped" ? text("Stopped", "已停止")
    : stateKey === "error" ? text("Error", "出错")
    : stateKey;
  const currentMode = snapshot?.mode ?? DEFAULT_LIVE_CONTROL_MODE;
  const showNeedsDrive = Boolean(needsDrive && currentMode === "background");
  const missingCapabilityLabel = missingPermission?.capability === "screen_recording"
    ? text("Screen Recording permission required", "缺少“屏幕录制”权限")
    : missingPermission?.capability === "accessibility"
      ? text("Accessibility permission required", "缺少“辅助功能”权限")
      : text("System permission required", "缺少系统权限");
  const drawerLabel = expandedSteps
    ? text("Hide", "收起")
    : recentSteps.length > 0
      ? text(`${recentSteps.length} steps`, `${recentSteps.length} 步`)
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

          <Button
            type="button"
            variant="elevated"
            size="icon-sm"
            onClick={() => void openHandoffDraft()}
            aria-label={text("Hand off to Agent", "交给对话中的 Agent")}
            title={text("Hand off to Agent", "交给对话中的 Agent")}
          >
            <SendHorizontal size={14} />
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

        <MotionDrawer open={showNeedsDrive}>
          {showNeedsDrive ? (
            <div data-live-control-card="warn" className={cn(styles.warnCard, "flex items-center justify-between gap-2 px-2.5 py-2 rounded-md text-fs-xs")}>
              <div className="min-w-0 flex-1">
                <div className="font-semibold truncate">
                  {text("This step requires taking over the mouse", "这一步需要接管鼠标")}
                </div>
                <div className="text-fs-2xs text-text-secondary truncate">
                  {needsDrive?.command || text("Background delivery could not reach this target.", "后台方式无法触达该目标。")}
                </div>
              </div>
              <div className="flex items-center gap-1.5 shrink-0">
                <Button type="button" size="sm" variant="elevated" onClick={() => void dismissNeedsDrive()}>
                  {text("Skip", "跳过")}
                </Button>
                <Button type="button" size="sm" onClick={() => void switchMode("drive", true)}>
                  {text("Drive", "接管")}
                </Button>
              </div>
            </div>
          ) : null}
        </MotionDrawer>

        <MotionDrawer open={drivePrompt}>
          <div data-live-control-card="warn" className={cn(styles.warnCard, "flex items-center justify-between gap-2 px-2.5 py-2 rounded-md text-fs-xs")}>
            <div className="min-w-0 flex-1">
              <div className="font-semibold truncate">{text("Allow Drive mode?", "允许接管真实键鼠？")}</div>
              <div className="text-fs-2xs text-text-secondary">
                {text(
                  "Drive moves your real pointer and keyboard. Move mouse or press Esc ×2 to take back.",
                  "接管模式会操作真实鼠标与键盘；移动鼠标或双击 Esc 可随时取回控制。",
                )}
              </div>
            </div>
            <div className="flex items-center gap-1.5 shrink-0">
              <Button type="button" size="sm" variant="elevated" onClick={() => setDrivePrompt(false)}>
                {text("Cancel", "取消")}
              </Button>
              <Button type="button" size="sm" onClick={() => void switchMode("drive", true)}>
                {text("Allow", "允许")}
              </Button>
            </div>
          </div>
        </MotionDrawer>

        <MotionDrawer open={Boolean(handoffCard && handoffCard.status !== "cancelled")}>
          {handoffCard && handoffCard.status !== "cancelled" ? (
            <div
              data-live-control-card="neutral"
              data-handoff-card=""
              className={cn(styles.neutralCard, "flex flex-col gap-1.5 px-2.5 py-2 rounded-md text-fs-xs")}
            >
              {handoffCard.status === "draft" || handoffCard.status === "failed" ? (
                <>
                  <div className="flex items-center justify-between gap-2">
                    <span className="font-semibold">
                      {text("Hand off to conversation Agent", "将任务交给对话里的 Agent")}
                    </span>
                    <SimpleSelect
                      size="sm"
                      value={handoffTarget}
                      onValueChange={setHandoffTarget}
                      options={handoffTargetOptions}
                      aria-label={text("Target conversation", "目标对话")}
                    />
                  </div>
                  <Input
                    className="h-(--ui-button-h-sm) bg-bg-input text-fs-xs"
                    value={handoffTask}
                    onChange={(e) => setHandoffTask(e.target.value)}
                    placeholder={text("Task for Agent…", "输入交给 Agent 的任务…")}
                  />
                  {handoffCard.fallback_notice || handoffCard.error ? (
                    <div className={cn("text-fs-2xs", handoffCard.error ? "text-destructive" : "text-text-secondary")}>
                      {handoffCard.error || handoffCard.fallback_notice}
                    </div>
                  ) : null}
                  <div className="flex items-center justify-between gap-2">
                    <label className="inline-flex items-center gap-1.5 text-fs-2xs text-text-secondary cursor-pointer">
                      <Checkbox
                        checked={handoffScreenshot}
                        onCheckedChange={(v) => setHandoffScreenshot(v === true)}
                      />
                      <span>{text("Attach current screenshot", "附上当前截图")}</span>
                    </label>
                    <div className="flex items-center gap-1.5">
                      <Button type="button" size="sm" variant="elevated" onClick={() => void cancelHandoff()}>
                        {text("Cancel", "取消")}
                      </Button>
                      <Button
                        type="button"
                        size="sm"
                        disabled={handoffSending || !handoffTask.trim()}
                        onClick={() => void submitHandoff()}
                      >
                        {text("Send", "发送")}
                      </Button>
                    </div>
                  </div>
                </>
              ) : (
                <div className="flex items-center justify-between gap-2">
                  <div className="min-w-0 flex-1">
                    <div className="font-semibold truncate">
                      {handoffCard.status === "queued"
                        ? text(`Queued for "${handoffCard.target_title}"…`, `排队中：「${handoffCard.target_title}」…`)
                        : text(`Handed off to "${handoffCard.target_title}"`, `已交给「${handoffCard.target_title}」`)}
                    </div>
                    {handoffCard.result_preview ? (
                      <div className="text-fs-2xs text-text-secondary truncate">{handoffCard.result_preview}</div>
                    ) : handoffCard.fallback_notice ? (
                      <div className="text-fs-2xs text-text-secondary truncate">{handoffCard.fallback_notice}</div>
                    ) : null}
                  </div>
                  <div className="flex items-center gap-1.5 shrink-0">
                    {handoffCard.status === "queued" ? (
                      <Button type="button" size="sm" variant="elevated" onClick={() => void cancelHandoff()}>
                        {text("Cancel", "取消")}
                      </Button>
                    ) : null}
                    {handoffCard.target_session_id ? (
                      <Button
                        type="button"
                        size="sm"
                        variant="elevated"
                        onClick={() => openTargetConversation(handoffCard.target_session_id!)}
                      >
                        <ArrowUpRight size={12} />
                        {text("Open", "打开")}
                      </Button>
                    ) : null}
                    <Button
                      type="button"
                      size="icon-sm"
                      variant="ghost"
                      onClick={() => setHandoffCard(null)}
                      aria-label={text("Dismiss handoff", "关闭交接提示")}
                    >
                      <X size={12} />
                    </Button>
                  </div>
                </div>
              )}
            </div>
          ) : null}
        </MotionDrawer>

        <MotionDrawer open={Boolean(activeConfirm)}>
          {snapshot && activeConfirm ? (
            <div data-live-control-card="danger" className={cn(styles.confirmCard, "flex items-center justify-between gap-2 px-2.5 py-2 rounded-md text-fs-xs")}>
              <div className="min-w-0 flex-1">
                <div className="flex items-center gap-1.5 min-w-0">
                  <span className="font-mono font-semibold truncate">{activeConfirm.command}</span>
                  <span className="text-fs-2xs text-text-secondary shrink-0">
                    · {(activeConfirm as { app?: string }).app || snapshot?.target_app || text("Current app", "当前应用")}
                  </span>
                </div>
                <div className="text-fs-2xs text-text-secondary">
                  {activeConfirm.reason} · {remainingConfirmSeconds(activeConfirm, nowMs)}s
                </div>
                {confirmNotice?.text ? (
                  <div className="text-fs-2xs text-destructive mt-0.5">{confirmNotice.text}</div>
                ) : null}
              </div>
              <div className="flex items-center gap-1.5 shrink-0">
                <Button type="button" size="sm" variant="elevated" disabled={confirmNotice?.pending} onClick={() => void respondToConfirmation(snapshot.id, activeConfirm.id, false)}>
                  {text("Cancel", "取消")}
                </Button>
                <Button type="button" size="sm" disabled={confirmNotice?.pending} onClick={() => void respondToConfirmation(snapshot.id, activeConfirm.id, true)}>
                  {text("Confirm", "允许")}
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
            {errorMsg || snapshot?.spoken || text("Esc ×2 stops everything", "双击 Esc 立即终止")}
          </span>
          <span className="inline-flex items-center gap-2 shrink-0">
            {snapshot?.last_timing?.total_ms != null ? `${Math.round(snapshot.last_timing.total_ms)} ms` : null}
            <Button
              type="button"
              variant="ghost"
              size="xs"
              aria-expanded={expandedSteps}
              onClick={() => setExpandedSteps((v) => !v)}
            >
              <MorphLabel text={drawerLabel} />
              <ChevronUp
                size={12}
                className="op-disclosure-chev"
                data-open={expandedSteps ? "true" : "false"}
              />
            </Button>
          </span>
        </div>

        <MotionDrawer open={expandedSteps}>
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
            {recentSteps.length > 0 ? (
              <div className="flex flex-col gap-1 border-t border-border-light pt-1.5">
                {recentSteps.map((s, idx) => (
                  <div key={`${s.command}-${idx}`} className="flex items-center justify-between gap-2 text-fs-2xs leading-snug">
                    <span className="font-mono text-text-primary truncate">
                      {s.ok ? "✓" : "✕"} {s.command}
                    </span>
                    <span className="text-text-secondary shrink-0">{s.via}</span>
                  </div>
                ))}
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
