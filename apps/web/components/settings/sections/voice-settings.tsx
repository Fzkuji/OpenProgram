"use client";

/**
 * Voice — which microphone and speech-to-text engine write down what is said,
 * and what reads answers aloud (`tts.*`, lib/voice/read-aloud.ts).
 *
 * Engine, language and model are the `voice.*` settings (state.settings);
 * the status card shows what `auto` resolves to and which engines work
 * on this computer (/api/voice/status). The microphone button itself has no
 * options of its own: everything about it is set here.
 */
import { useShortcutLabel } from "@/lib/keybindings/use-keybindings";
import { errorDetailText } from "@/lib/net/error-text";
import { jsonFetch } from "@/lib/net/fetch-client";
import { refreshSettings, revalidateSettings, useSettingsData } from "@/lib/prefs/settings-cache";
import { VOICE_STATUS_URL } from "@/lib/settings/settings-urls";
import Link from "next/link";
import { useEffect, useState } from "react";

import { Badge } from "@/components/ui/badge";
import { Button } from "@/components/ui/button";
import { Input } from "@/components/ui/input";
import { Switch } from "@/components/ui/switch";
import { desktopBridge } from "@/lib/desktop/bridge/bridge-api";
import { renderInlineCode } from "@/lib/format-utils/inline-text";
import { useTranslation } from "@/lib/i18n";
import { toggleReading, useReadAloud } from "@/lib/voice/on-demand";
import { SPOKEN_LANGUAGES, type SpokenLanguage } from "@/lib/voice/spoken-languages";
import { chooseSystemVoice, useSystemVoice } from "@/lib/voice/system-voice";
import { SettingsDropdown, type DropdownOption } from "./general-section";
import { LiveControlSection } from "./live-control-section";
import { MicrophoneSetting } from "./microphone-setting";
import { ApiKey } from "../providers/auth/api-key";
import { SettingsPage, SettingsRow, SettingsSection } from "../settings-ui";

type Engine = "auto" | "openai" | "groq" | "local";
type Language = "auto" | SpokenLanguage;
type CloudPolicy = "local_only" | "ask_before_cloud" | "cloud_allowed";
type AudioAttachmentMode = "auto" | "transcribe" | "native" | "path_only";

interface EngineRow {
  id: Exclude<Engine, "auto">;
  available: boolean;
  detail: string;
  /** The local engine and its model are here; absent for the other engines. */
  model_ready?: boolean;
  /** How far a download of the local engine's model is, 0 to 1; absent while none runs. */
  progress?: number | null;
}

/** A configuration can name another service, such as one an earlier version offered. */
type Reader = "none" | "openai" | "elevenlabs" | (string & {});

/** The engine that reads aloud; absent from an older Worker. */
interface SpeechStatus {
  provider: Reader;
  voice: string;
  engines: { id: string; available: boolean }[];
}

interface VoiceStatus {
  speech?: SpeechStatus;
  engine: Engine;
  language: Language;
  model: string;
  cloud_policy?: CloudPolicy;
  cloud_approved_providers?: string[];
  auto_transcribe_voice_messages?: boolean;
  max_auto_transcribe_minutes?: number;
  audio_attachment_mode?: AudioAttachmentMode;
  resolved_engine: Exclude<Engine, "auto"> | null;
  resolved_model: string;
  engines: EngineRow[];
  default_models: Record<Exclude<Engine, "auto">, string>;
}

const NO_VOICES: readonly SpeechSynthesisVoice[] = [];
const SAMPLE = "voice-sample";
/** Radix takes no empty value for an option. */
const DEFAULT_VOICE = "default";

/** The voices this browser offers; the list can arrive after the page. */
function useSystemVoices(): readonly SpeechSynthesisVoice[] {
  const [voices, setVoices] = useState(NO_VOICES);
  useEffect(() => {
    const synthesis = window.speechSynthesis as SpeechSynthesis | undefined;
    if (!synthesis) return;
    const read = () => { const offered = synthesis.getVoices(); if (offered.length) setVoices(offered); };
    read();
    synthesis.addEventListener?.("voiceschanged", read);
    return () => synthesis.removeEventListener?.("voiceschanged", read);
  }, []);
  return voices;
}

export function VoiceSettings() {
  const { text } = useTranslation();
  const holdKey = useShortcutLabel("input.voice");
  const dictateKey = useShortcutLabel("app.dictate");
  const rewriteKey = useShortcutLabel("app.rewriteSelection");
  // Kept across visits and read as Settings opens: the page shows at once.
  const status = useSettingsData<VoiceStatus>(VOICE_STATUS_URL);
  // The model field follows the kept value until it is edited.
  const [modelDraft, setModelDraft] = useState<string | null>(null);
  const model = modelDraft ?? status?.model ?? "";
  const setModel = setModelDraft;
  const [message, setMessage] = useState("");
  const [maxMinutesDraft, setMaxMinutesDraft] = useState<string | null>(null);
  const [voiceDraft, setVoiceDraft] = useState<string | null>(null);
  const cloudPolicy: CloudPolicy = status?.cloud_policy ?? "ask_before_cloud";
  const approvedProviders = status?.cloud_approved_providers ?? [];
  const autoTranscribeVoice = status?.auto_transcribe_voice_messages ?? true;
  const maxAutoMinutes = status?.max_auto_transcribe_minutes ?? 30;
  const maxMinutesValue = maxMinutesDraft ?? String(maxAutoMinutes);
  const audioMode: AudioAttachmentMode = status?.audio_attachment_mode ?? "auto";
  const speech = status?.speech;
  const voices = useSystemVoices();
  const systemVoice = useSystemVoice((s) => s.uri);
  const sampling = useReadAloud((s) => s.id === SAMPLE);
  const talkKey = useShortcutLabel("chat.voiceConversation");
  const [unreachable, setUnreachable] = useState(false);
  const missing = status === undefined;
  useEffect(() => {
    if (!missing) return;
    let live = true;
    void revalidateSettings(VOICE_STATUS_URL).then((loaded) => { if (live) setUnreachable(!loaded); });
    return () => { live = false; };
  }, [missing]);

  async function save(key: string, value: unknown) {
    setMessage("");
    try {
      const result = await jsonFetch<{ error?: unknown }>("/api/settings", {
        method: "POST",
        body: JSON.stringify({ key, value }),
      });
      if (result.error) throw new Error(errorDetailText(result.error, key));
      await refreshSettings(VOICE_STATUS_URL);
      if (key === "voice.model") {
        setModelDraft((cur) => (cur?.trim() === String(value) ? null : cur));
      }
      if (key === "voice.max_auto_transcribe_minutes") {
        setMaxMinutesDraft((cur) => (cur?.trim() === String(value) ? null : cur));
      }
      if (key === "tts.voice") {
        setVoiceDraft((cur) => (cur?.trim() === String(value) ? null : cur));
      }
    } catch (error) {
      const reason = (error as Error).message;
      setMessage(text(`Save failed: ${reason}`, `保存失败：${reason}`));
    }
  }

  // A voice belongs to its engine: another engine starts with its own default.
  async function chooseReader(value: Reader) {
    if (speech?.voice) await save("tts.voice", "");
    await save("tts.provider", value);
  }

  const readerName = (id: Reader) => ({
    none: text("System voice", "系统语音"),
    openai: "OpenAI",
    elevenlabs: "ElevenLabs",
  } as Record<string, string>)[id] ?? id;
  const readerHint = (current: SpeechStatus) => {
    if (current.provider === "none") {
      return text("The voices of this computer. The text stays here.", "使用这台电脑自带的语音，文字不会离开本机。");
    }
    const engine = current.engines.find((row) => row.id === current.provider);
    if (!engine) {
      return text("OpenProgram does not offer this service, so nothing is read aloud. Choose another one.",
        "OpenProgram 不提供这项服务，目前无法朗读，请换一个。");
    }
    if (!engine.available) {
      return current.provider === "openai"
        ? text("No API key. Add one in Settings → Model Services.", "没有 API key，请在 设置 → 模型服务 里添加。")
        : text("No API key. Add one below.", "没有 API key，请在下方添加。");
    }
    return text(
      `The text is sent to ${readerName(current.provider)}. The terminal's plain chat reads each reply with it too.`,
      `文字会发给 ${readerName(current.provider)}。终端的纯文本聊天也会用它读出每条回复。`,
    );
  };
  const readerOptions: DropdownOption<Reader>[] = [...new Set<Reader>(["none", "openai", "elevenlabs", speech?.provider ?? "none"])]
    .map((id) => ({ value: id, label: readerName(id) }));
  // A voice that was removed from the system stays chosen until another one is.
  const voiceOptions: DropdownOption<string>[] = [
    { value: DEFAULT_VOICE, label: text("By the language of the text", "按文字的语言选择") },
    ...voices.map((voice) => ({ value: voice.voiceURI, label: `${voice.name} (${voice.lang})` })),
    ...(systemVoice && !voices.some((voice) => voice.voiceURI === systemVoice)
      ? [{ value: systemVoice, label: text("Not installed any more", "已不在系统中") }] : []),
  ];
  const sample = text("This is how replies sound.", "回复读出来就是这样。");

  const engineName = (id: Engine) => ({
    auto: text("Auto", "自动"),
    openai: "OpenAI",
    groq: "Groq",
    local: text("Local whisper.cpp", "本机 whisper.cpp"),
  })[id];

  const engineOptions: DropdownOption<Engine>[] = (["auto", "openai", "groq", "local"] as Engine[])
    .map((id) => ({ value: id, label: engineName(id) }));
  const languageOptions: DropdownOption<Language>[] = [
    { value: "auto", label: text("Detect automatically", "自动识别") },
    ...SPOKEN_LANGUAGES.map(({ code, name }) => ({ value: code, label: name })),
  ];
  const cloudPolicyOptions: DropdownOption<CloudPolicy>[] = [
    { value: "local_only", label: text("Local only", "仅本机处理") },
    { value: "ask_before_cloud", label: text("Ask before cloud", "云端前询问") },
    { value: "cloud_allowed", label: text("Allow cloud", "允许云端") },
  ];
  const cloudPolicyHint: Record<CloudPolicy, string> = {
    local_only: text(
      "Audio never leaves this computer. Cloud STT/TTS engines and server dictation fallback are disabled.",
      "音频不会离开本机。已禁用云端转写/朗读服务以及系统听写服务端回退。",
    ),
    ask_before_cloud: text(
      "Uses a ready local model silently; asks for confirmation before uploading audio to an unapproved cloud provider.",
      "本机模型就绪时静默在本地处理；首次发送音频到未授权云端服务前先询问确认。",
    ),
    cloud_allowed: text(
      "Allows configured cloud speech providers automatically when selected or in Auto order.",
      "按配置或自动选择顺序自动使用已配置的云端语音服务。",
    ),
  };
  const audioModeOptions: DropdownOption<AudioAttachmentMode>[] = [
    { value: "auto", label: text("Auto", "自动") },
    { value: "transcribe", label: text("Transcribe to text", "转写为文字") },
    { value: "native", label: text("Native audio when supported", "优先原生音频") },
    { value: "path_only", label: text("Keep file path only", "仅保留文件路径") },
  ];
  const providerLabel = (id: string) => ({
    openai: "OpenAI",
    groq: "Groq",
    elevenlabs: "ElevenLabs",
  } as Record<string, string>)[id] ?? id;

  const detail = (row: EngineRow) => {
    if (row.id === "local") {
      if (!row.available) return text("whisper.cpp is not installed — run `brew install whisper-cpp`.", "未安装 whisper.cpp，运行 `brew install whisper-cpp` 安装。");
      if (typeof row.progress === "number") {
        const percent = Math.round(row.progress * 100);
        return text(`Downloading the model, ${percent}%.`, `正在下载模型，${percent}%。`);
      }
      if (row.model_ready) return text("Installed, model downloaded.", "已安装，模型已下载。");
      return row.detail.includes("whisper.cpp")
        ? text("whisper.cpp and the model download on first use.", "第一次使用时下载 whisper.cpp 和模型。")
        : text("Installed; the model downloads on first use.", "已安装，第一次使用时下载模型。");
    }
    return row.available
      ? text("API key set.", "已设置 API key。")
      : text("No API key — add one in Settings → Model Services.", "没有 API key，请在 设置 → 模型服务 里添加。");
  };

  return (
    <SettingsPage
      title={text("Voice", "语音")}
      description={text(
        `Speak into the microphone in the bottom-left corner of the input box${holdKey ? `, or hold ${holdKey} while typing` : ""}. Each phrase is transcribed when you pause and lands in the box for you to edit and send.`,
        `点输入框左下角的麦克风说话${holdKey ? `，或在输入时按住 ${holdKey}` : ""}。每说完一句停顿一下就会转写，文字落进输入框，改完再发。`,
      )}
    >
      {missing && unreachable ? (
        <div className="flex flex-wrap items-center gap-3 text-fs-sm text-text-muted" role="alert">
          {text("The voice settings could not be loaded: OpenProgram's Worker does not answer.", "无法读取语音设置：OpenProgram 的后台没有响应。")}
          <Button variant="elevated" size="sm"
            onClick={() => void refreshSettings(VOICE_STATUS_URL).then((loaded) => setUnreachable(!loaded))}>
            {text("Try again", "重试")}
          </Button>
        </div>
      ) : null}
      {status ? <>
      <SettingsSection title={text("Speech to text", "语音转文字")}>
        <MicrophoneSetting status={status} />
        <SettingsRow
          label={text("Engine", "识别服务")}
          description={status.resolved_engine
            ? text(
              `In use: ${engineName(status.resolved_engine)} · ${status.resolved_model}`,
              `当前使用：${engineName(status.resolved_engine)} · ${status.resolved_model}`,
            )
            : text("No engine is usable yet.", "还没有可用的识别服务。")}
        >
          <SettingsDropdown
            label={text("Engine", "识别服务")}
            value={status.engine}
            options={engineOptions}
            onChange={(value) => void save("voice.engine", value)}
          />
        </SettingsRow>
        <SettingsRow label={text("Spoken language", "说话语言")}>
          <SettingsDropdown
            label={text("Spoken language", "说话语言")}
            value={status.language}
            options={languageOptions}
            onChange={(value) => void save("voice.language", value)}
          />
        </SettingsRow>
        {status.engine !== "auto" ? (
          <SettingsRow
            label={text("Model", "模型")}
            description={text(
              `Empty uses ${status.default_models[status.engine]}.`,
              `留空使用 ${status.default_models[status.engine]}。`,
            )}
          >
            <Input
              className="font-mono"
              spellCheck={false}
              placeholder={status.default_models[status.engine]}
              value={model}
              onChange={(event) => setModel(event.target.value)}
              onBlur={() => {
                if (model.trim() !== status.model) void save("voice.model", model.trim());
              }}
            />
          </SettingsRow>
        ) : null}
      </SettingsSection>

      <SettingsSection
        title={text("Privacy & audio messages", "隐私与语音消息")}
        description={text(
          "Controls whether voice messages and uploaded audio files may be sent to cloud speech providers, and how incoming audio is prepared.",
          "控制语音消息与上传音频文件是否允许发送给云端语音服务，以及入站音频的处理方式。",
        )}
      >
        <SettingsRow
          label={text("Cloud audio privacy policy", "云端语音隐私策略")}
          description={cloudPolicyHint[cloudPolicy]}
        >
          <SettingsDropdown
            label={text("Cloud audio privacy policy", "云端语音隐私策略")}
            value={cloudPolicy}
            options={cloudPolicyOptions}
            onChange={(value) => void save("voice.cloud_policy", value)}
          />
        </SettingsRow>
        {cloudPolicy === "ask_before_cloud" && approvedProviders.length > 0 ? (
          <SettingsRow
            label={text("Approved cloud providers", "已授权的云端语音服务商")}
            description={text(
              "Audio may be sent to these providers without asking again.",
              "以下云端服务商已获得授权，再次使用时不再重复询问。",
            )}
          >
            <div className="flex flex-wrap items-center gap-2">
              {approvedProviders.map((provider) => (
                <Badge key={provider} variant="default">{providerLabel(provider)}</Badge>
              ))}
              <Button
                type="button"
                variant="elevated"
                size="sm"
                onClick={() => void save("voice.cloud_approved_providers", [])}
              >
                {text("Revoke all", "全部撤销")}
              </Button>
            </div>
          </SettingsRow>
        ) : null}
        <SettingsRow
          label={text("Auto-transcribe voice messages", "自动转写语音消息")}
          description={text(
            "Automatically transcribe voice notes sent from iOS and chat channels according to the privacy policy.",
            "按上方隐私策略自动转写来自 iOS 与聊天渠道的语音消息。",
          )}
        >
          <Switch
            aria-label={text("Auto-transcribe voice messages", "自动转写语音消息")}
            checked={autoTranscribeVoice}
            onCheckedChange={(checked) => void save("voice.auto_transcribe_voice_messages", checked)}
          />
        </SettingsRow>
        <SettingsRow
          label={text("Uploaded audio files", "上传音频附件处理方式")}
          description={text(
            "How uploaded MP3, WAV, M4A, OGG, and FLAC files are provided to the model. Keep file path only skips automatic transcription.",
            "控制上传的 MP3、WAV、M4A、OGG、FLAC 文件如何提供给模型。“仅保留文件路径”不会自动转写。",
          )}
        >
          <SettingsDropdown
            label={text("Uploaded audio files", "上传音频附件处理方式")}
            value={audioMode}
            options={audioModeOptions}
            onChange={(value) => void save("voice.audio_attachment_mode", value)}
          />
        </SettingsRow>
        <SettingsRow
          label={text("Max automatic transcription length", "自动转写最大时长（分钟）")}
          description={text(
            "Recordings longer than this (1–240 minutes) stay saved as files without automatic transcription.",
            "超过此时长（1–240 分钟）的录音仅保留原文件，不自动转写。",
          )}
        >
          <Input
            type="number"
            min={1}
            max={240}
            className="w-24 font-mono"
            aria-label={text("Max automatic transcription length", "自动转写最大时长（分钟）")}
            value={maxMinutesValue}
            onChange={(event) => setMaxMinutesDraft(event.target.value)}
            onBlur={() => {
              const trimmed = maxMinutesValue.trim();
              if (!trimmed) {
                setMessage("");
                setMaxMinutesDraft(null);
                return;
              }
              const parsed = Number.parseInt(trimmed, 10);
              if (!Number.isFinite(parsed) || String(parsed) !== trimmed || parsed < 1 || parsed > 240) {
                setMessage(text("Enter a whole number between 1 and 240.", "请输入 1 到 240 之间的整数。"));
                return;
              }
              setMessage("");
              if (parsed !== maxAutoMinutes) {
                void save("voice.max_auto_transcribe_minutes", parsed);
              } else {
                setMaxMinutesDraft(null);
              }
            }}
          />
        </SettingsRow>
      </SettingsSection>

      <SettingsSection title={text("Engines on this computer", "这台电脑上的识别服务")}>
        {[...status.engines]
          .sort((a, b) => Number(b.available) - Number(a.available))
          .map((row) => (
            <SettingsRow key={row.id} label={engineName(row.id)} description={renderInlineCode(detail(row))}>
              {row.available ? (
                <Badge variant="success" dot>{text("Ready", "可用")}</Badge>
              ) : (
                <span className="text-fs-xs text-text-muted">{text("Not set up", "未配置")}</span>
              )}
            </SettingsRow>
          ))}
      </SettingsSection>

      {desktopBridge()?.dictation ? (
        <SettingsSection
          title={text("In any program", "在任何程序中")}
          description={text(
            "Off until you set a shortcut. Press it to start and again to finish, or hold it while you speak.",
            "设置快捷键后才会启用。按一次开始，再按一次结束；也可以按住说话，松开结束。",
          )}
        >
          {([
            [text("Dictate at the cursor", "在光标处听写"), text("What you say is written where the cursor is. Esc discards it.", "说的话写到光标所在的位置，按 Esc 放弃。"), dictateKey],
            [text("Rewrite the selected text", "改写选中的文字"), text("Say or type what to change. The text goes to the model you used last.", "说出或输入要怎样修改，文字会发给最近使用的模型。"), rewriteKey],
          ] as const).map(([label, description, key]) => (
            <SettingsRow key={label} label={label} description={description}>
              <Button asChild variant="elevated" size="sm">
                <Link href="/settings/keyboard" aria-label={text(`${label}: shortcut`, `${label}：快捷键`)}>
                  {key ?? text("Set shortcut", "设置快捷键")}
                </Link>
              </Button>
            </SettingsRow>
          ))}
        </SettingsSection>
      ) : null}
      <LiveControlSection />

      {speech ? (
        <SettingsSection
          title={text("Read aloud", "朗读")}
          description={text(
            `The speaker button under an answer reads it to you. The wave button in an empty input box${talkKey ? ` or ${talkKey}` : ""} starts a voice conversation, which uses the engine above and this voice.`,
            `点回答下方的喇叭按钮，即可朗读这条回答。空输入框里的声波按钮${talkKey ? `或 ${talkKey}` : ""}开始语音对话，使用上面的识别服务和这里的语音。`,
          )}
        >
          <SettingsRow label={text("Voice service", "朗读服务")} description={renderInlineCode(readerHint(speech))}>
            <SettingsDropdown
              label={text("Voice service", "朗读服务")}
              value={speech.provider}
              options={readerOptions}
              onChange={(value) => void chooseReader(value)}
            />
          </SettingsRow>
          {speech.provider === "elevenlabs" ? (
            <div className="py-4">
              <ApiKey
                envVar="ELEVENLABS_API_KEY"
                configured={Boolean(speech.engines.find((row) => row.id === "elevenlabs")?.available)}
                onChanged={() => void refreshSettings(VOICE_STATUS_URL)}
              />
            </div>
          ) : null}
          {speech.provider === "none" ? (
            <SettingsRow
              label={text("Voice", "语音")}
              description={voices.length
                ? text("For this device. It reads text in its own language; other text gets the system's default.",
                  "只对这台设备生效。它朗读自己语言的文字，其他语言用系统默认语音。")
                : text("This browser offers no voice. Choose a voice service above.", "这个浏览器没有可用的语音，请在上面选择朗读服务。")}
            >
              {voices.length ? (
                <SettingsDropdown
                  label={text("Voice", "语音")}
                  value={systemVoice || DEFAULT_VOICE}
                  options={voiceOptions}
                  onChange={(value) => chooseSystemVoice(value === DEFAULT_VOICE ? "" : value)}
                />
              ) : null}
            </SettingsRow>
          ) : null}
          <SettingsRow label={text("Try it", "试听")} description={sample}>
            <Button variant="elevated" size="sm" onClick={() => void toggleReading(SAMPLE, sample)}>
              {sampling ? text("Stop", "停止") : text("Play", "播放")}
            </Button>
          </SettingsRow>
          {speech.provider !== "none" ? (
            <SettingsRow
              label={text("Voice", "语音")}
              description={text("Its name or id. Empty uses the default.", "语音的名称或 ID，留空使用默认语音。")}
            >
              <Input
                className="font-mono"
                spellCheck={false}
                aria-label={text("Voice", "语音")}
                value={voiceDraft ?? speech.voice}
                onChange={(event) => setVoiceDraft(event.target.value)}
                onBlur={() => {
                  const chosen = (voiceDraft ?? speech.voice).trim();
                  if (chosen !== speech.voice) void save("tts.voice", chosen);
                }}
              />
            </SettingsRow>
          ) : null}
        </SettingsSection>
      ) : null}
      </> : null}

      {message ? <p className="text-fs-xs text-danger-soft">{message}</p> : null}
    </SettingsPage>
  );
}
