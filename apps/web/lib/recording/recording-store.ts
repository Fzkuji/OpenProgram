/**
 * Demonstration recordings on the web side.
 *
 * The worker records (the workflow_recording application); the desktop shell shows the
 * floating bar. This store keeps the one recording in progress and, per
 * composer, the finished recording waiting to be sent with the next
 * message. A composer is keyed by its bound session id, or "focused" for
 * the main composer.
 */
import { create } from "zustand";

import { desktopBridge, type RecordingSummary } from "@/lib/desktop/bridge/bridge-api";
import { showToast } from "@/lib/format-utils/toast";
import { translateText } from "@/lib/i18n";
import { errorDetailText } from "@/lib/net/error-text";

export const RECORDING_TAG = "recorded-demonstration";

interface RecordingState {
  /** The recording in progress, the composer that started it, and the new
   *  chat it is for when the App's browser is recorded. */
  active: { id: string; composer: string; chat?: string } | null;
  /** Finished recordings waiting in a composer. */
  pending: Record<string, RecordingSummary>;
  setActive(active: RecordingState["active"]): void;
  setPending(composer: string, summary: RecordingSummary | null): void;
}

export const useRecordingStore = create<RecordingState>((set) => ({
  active: null,
  pending: {},
  setActive: (active) => set({ active }),
  setPending: (composer, summary) => set((state) => {
    const pending = { ...state.pending };
    if (summary) pending[composer] = summary;
    else delete pending[composer];
    return { pending };
  }),
}));

export function composerKey(bound: string | null): string {
  return bound ?? "focused";
}

/** The worker's answer to starting a recording. */
interface RecordingStartReply {
  id?: unknown;
  max_seconds?: unknown;
  error?: unknown;
  capability?: unknown;
  /** The recording that is in progress already, when that is the reason. */
  active?: unknown;
}

export interface RecordingStartError {
  message: string;
  /** The system access capability to open in System Settings, if one is missing. */
  capability?: string;
}

/** Start a recording and its bar. `browser` records the App's browser instead
 *  of the whole computer; it is called once the recording runs and answers
 *  with the new chat the result is for. */
export async function startRecording(
  composer: string,
  options: { mic: boolean; deviceId?: string; browser?: () => string },
): Promise<RecordingStartError | null> {
  const bridge = desktopBridge();
  if (!bridge?.recording) {
    return { message: translateText("Recording needs the OpenProgram desktop app.", "录制需要 OpenProgram 桌面 App。") };
  }
  const { browser } = options;
  const ask = async () => {
    const response = await fetch("/api/recordings", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(browser ? { purpose: "routine", source: "browser" } : { purpose: "workflow" }),
    });
    return { response, body: await response.json().catch(() => ({})) as RecordingStartReply };
  };
  let answer: Awaited<ReturnType<typeof ask>>;
  try {
    answer = await ask();
    // One without a bar was left behind when the App ended: it is stopped, and
    // what it holds is offered before anything new is recorded.
    if (answer.response.status === 409 && typeof answer.body.active === "string"
        && await bridge.recording.barOpen?.().catch(() => true) === false) {
      const left = await stoppedRecording(answer.body.active);
      if (left?.steps) {
        const { openNewChat } = await import("@/lib/tabs/navigation/open-session");
        if (browser) openNewChat({ fresh: true });
        useRecordingStore.getState().setPending(composer, left);
        showToast(translateText(
          `The App ended during an earlier recording. Its ${left.steps} ${left.steps === 1 ? "step waits" : "steps wait"} in this chat. Remove it there, or start again for a new recording.`,
          `App 在之前的一次录制中退出。那次录制的 ${left.steps} 个步骤已放在这个对话里。可以在那里移除，或再次开始新的录制。`));
        return null;
      }
      answer = await ask();
    }
  } catch {
    return { message: translateText("Could not reach the Worker.", "无法连接 Worker。") };
  }
  const { response, body } = answer;
  if (!response.ok || typeof body.id !== "string" || !body.id) {
    return {
      message: errorDetailText(body.error, translateText("The recording could not start.", "无法开始录制。")),
      capability: typeof body.capability === "string" ? body.capability : undefined,
    };
  }
  useRecordingStore.getState().setActive({ id: body.id, composer });
  const opened = await bridge.recording.openBar({
    id: body.id, maxSeconds: Number(body.max_seconds) || 600, mic: options.mic, deviceId: options.deviceId,
    ...(browser ? { browser: true } : {}),
  }).catch(() => false);
  if (!opened) {
    await fetch(`/api/recordings/${body.id}/discard`, { method: "POST" }).catch(() => {});
    useRecordingStore.getState().setActive(null);
    return { message: translateText("The recording bar could not open.", "无法打开录制条。") };
  }
  if (browser) useRecordingStore.getState().setActive({ id: body.id, composer, chat: browser() });
  return null;
}

let listening = false;

/** The recording a bar left when it closed by itself: stopped, with the steps it has. */
async function stoppedRecording(id: string): Promise<RecordingSummary | null> {
  try {
    const response = await fetch(`/api/recordings/${encodeURIComponent(id)}/stop`, { method: "POST" });
    return response.ok ? await response.json() as RecordingSummary : null;
  } catch {
    return null;
  }
}

/** End the recording in progress from the App itself, as the bar's Stop does. */
export function stopRecording(): void {
  void desktopBridge()?.recording?.askStop?.().catch(() => false);
}

/** Route the bar's result to the composer that started the recording. */
export function listenForRecordingResults(): void {
  const bridge = desktopBridge();
  if (listening || !bridge?.recording) return;
  listening = true;
  bridge.recording.onFinished((result) => {
    const { active, setActive, setPending } = useRecordingStore.getState();
    const composer = active && active.id === result.id ? active.composer : "focused";
    const chat = active?.id === result.id ? active.chat : undefined;
    setActive(null);
    void (async () => {
      const summary = result.summary ?? (result.error && result.id ? await stoppedRecording(result.id) : null);
      if (!summary) {
        if (result.error) showToast(result.error, { tone: "error" });
        return;
      }
      if (chat) {
        if (!summary.steps) {
          showToast(translateText("Nothing was done in the App's browser, so there is no recording.",
            "没有在 App 的浏览器里进行操作，因此没有录制内容。"));
          return;
        }
        // The page is in front: back to the chat the recording waits in.
        const { openNewChat } = await import("@/lib/tabs/navigation/open-session");
        openNewChat({ draft: chat });
      }
      setPending(composer, summary);
    })();
  });
}

/** Screenshots sent to the model with a recording (describe.MAX_MODEL_IMAGES). */
const MAX_MODEL_IMAGES = 12;

/** The block the optimistic bubble shows until the server's real one arrives. */
export function recordingPlaceholder(summary: RecordingSummary): string {
  return `<${RECORDING_TAG} id="${summary.id}" steps="${summary.steps}" `
    + `duration_ms="${summary.duration_ms}" images="${Math.min(summary.images, MAX_MODEL_IMAGES)}"></${RECORDING_TAG}>`;
}

export function formatDuration(ms: number): string {
  const seconds = Math.max(0, ms) / 1000;
  if (seconds < 60) return `${seconds.toFixed(1)} s`;
  const minutes = Math.floor(seconds / 60);
  return `${minutes}:${String(Math.floor(seconds % 60)).padStart(2, "0")}`;
}
