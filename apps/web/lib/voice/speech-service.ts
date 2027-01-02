/**
 * What the pages ask the Worker about speech: whether a phrase can be written
 * down now, the phrase as text, and why a service gave nothing, in the
 * reader's language (interfaces/speech/speech_to_text.py, text_to_speech.py).
 */
import { errorDetailText } from "../net/error-text.ts";

export type Text = (en: string, zh: string) => string;

/** One service that writes speech down, as GET /api/voice/status gives it. */
export interface RecognizerRow {
  id: string;
  available: boolean;
  /** The local engine only. */
  model_ready?: boolean;
  download_mb?: number;
  /** How far a download in progress is, 0 to 1; null while none runs. */
  progress?: number | null;
}

/** GET /api/voice/status, as far as speaking needs it. */
export interface VoiceStatus {
  resolved_engine?: string | null;
  engines?: RecognizerRow[];
  speech?: { provider?: string; engines?: { id: string; available: boolean }[] };
  cloud_policy?: string;
  cloud_approved_providers?: string[];
}

export const VOICE_SETTINGS = "/settings/voice";
export const FEATURE_SETTINGS = "/settings/features";

const SERVICES: Record<string, string> = { openai: "OpenAI", groq: "Groq", elevenlabs: "ElevenLabs" };

/** The wait before a phrase is sent again to a Worker that did not answer. */
const RETRY_MS = 1500;
/** Whisper's words for sound without speech: "[BLANK_AUDIO]", "(music)". */
const NO_SPEECH = /^(?:\s*[[(（【*♪][^\])）】*♪]*[\])）】*♪])+\s*$/;

/** The service that writes speech down now; undefined when there is none or the Worker is an older one. */
export function recognizerOf(status: VoiceStatus | null | undefined): RecognizerRow | undefined {
  return status?.engines?.find((row) => row.id === status.resolved_engine);
}

/** Whether the first phrase has to wait until the speech model is on this computer. */
export function waitsForModel(status: VoiceStatus | null | undefined): boolean {
  const row = recognizerOf(status);
  return row?.id === "local" && row.model_ready === false;
}

/** Why nothing can be written down now, and the settings page that helps; null when it can.
 *  `mayDownload`: the first phrase may wait for the local engine's model. */
export function recognizerProblem(status: VoiceStatus, text: Text, mayDownload = false): { message: string; href: string } | null {
  if (!status.resolved_engine) {
    return {
      message: text("No speech engine is set up. Choose one in Settings → Voice.", "还没有可用的语音识别服务，请在 设置 → 语音 里选择。"),
      href: VOICE_SETTINGS,
    };
  }
  const row = recognizerOf(status);
  if (row && !row.available) {
    const name = SERVICES[row.id];
    return {
      message: name
        ? text(`There is no API key for ${name}. Add one in Settings → Model Services, or choose another engine in Settings → Voice.`,
          `没有 ${name} 的 API key。请在 设置 → 模型服务 里添加，或在 设置 → 语音 里换一个识别服务。`)
        : text("whisper.cpp is not installed. Choose another engine in Settings → Voice.", "未安装 whisper.cpp，请在 设置 → 语音 里换一个识别服务。"),
      href: VOICE_SETTINGS,
    };
  }
  if (mayDownload || !waitsForModel(status)) return null;
  if (typeof row?.progress === "number") {
    const percent = Math.round(row.progress * 100);
    return {
      message: text(`The speech model is still being downloaded (${percent}%). Settings → Features shows the progress.`,
        `语音识别模型还在下载（${percent}%），进度见 设置 → 功能。`),
      href: FEATURE_SETTINGS,
    };
  }
  return {
    message: text(
      "The speech model for this computer is not downloaded yet. Download it in Settings → Features, or choose another engine in Settings → Voice.",
      "本机的语音识别模型还没有下载。请在 设置 → 功能 里下载，或在 设置 → 语音 里换一个服务。",
    ),
    href: FEATURE_SETTINGS,
  };
}

/** The cloud services among `ids` that `ask_before_cloud` has to ask about first. */
export function unapprovedServices(status: VoiceStatus | null | undefined, ...ids: (string | null | undefined)[]): string[] {
  if (status?.cloud_policy !== "ask_before_cloud") return [];
  const approved = status.cloud_approved_providers ?? [];
  return [...new Set(ids)].filter((id): id is string => !!id && id in SERVICES && !approved.includes(id));
}

/** "OpenAI", or "Groq and ElevenLabs". */
export function serviceNames(ids: string[], text: Text): string {
  return ids.map((id) => SERVICES[id] ?? id).join(text(" and ", " 和 "));
}

interface Failure { error?: unknown; detail?: unknown; code?: unknown; service?: unknown }

/** Why a speech service gave nothing. The Worker's sentence is English; its `code` says it in Chinese. */
function failureText(body: Failure, fallback: string, text: Text, own: Record<string, string>): string {
  const reason = errorDetailText(body.error || body.detail, fallback);
  const service = typeof body.service === "string" ? body.service : "";
  const chinese: Record<string, string> = {
    no_key: `没有 ${service} 的 API key。`,
    key_refused: `${service} 拒绝了这个 API key。`,
    limit: `${service} 的额度已用完或请求过多。`,
    unreachable: `无法连接 ${service}。`,
    ...own,
  };
  return text(reason, chinese[String(body.code)] ?? reason);
}

/** Why a text was not turned into speech (POST /api/voice/speak). */
export function readerFailureText(body: Failure, fallback: string, text: Text): string {
  return failureText(body, fallback, text, { no_engine: "没有选择可用的朗读服务。" });
}

/** One recorded phrase as text; "" for sound without speech. Throws the reason in the reader's language.
 *  A Worker that cannot be reached is asked once more: it may be restarting. */
export async function transcribePhrase(wav: Blob, text: Text): Promise<string> {
  const post = () => fetch("/api/voice/transcribe", {
    method: "POST", headers: { "Content-Type": "audio/wav" }, body: wav,
  });
  let response: Response;
  try {
    response = await post().catch(async () => {
      await new Promise((resolve) => setTimeout(resolve, RETRY_MS));
      return post();
    });
  } catch {
    throw new Error(text("OpenProgram's Worker does not answer.", "OpenProgram 的后台没有响应。"));
  }
  const body = await response.json().catch(() => ({})) as Failure & { text?: unknown };
  if (!response.ok || body.error) {
    throw new Error(failureText(body, text("Transcription failed.", "转写失败。"), text, {
      no_engine: "还没有可用的语音识别服务，请在 设置 → 语音 里选择。",
      too_long: "这段录音太长，无法一次转写。",
      download: "语音识别模型没有下载成功，请在 设置 → 功能 里重试。",
      slow: "本机转写超过了 5 分钟。请在 设置 → 语音 里换一个较小的模型或其他服务。",
      local: "本机的 whisper.cpp 转写失败。",
    }));
  }
  const said = typeof body.text === "string" ? body.text.trim() : "";
  return NO_SPEECH.test(said) ? "" : said;
}
