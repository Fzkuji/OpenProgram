"use client";

/**
 * Voice — which speech-to-text engine the composer microphone uses.
 *
 * Engine, language and model are the `voice.*` settings (state.settings);
 * the status card shows what `auto` resolves to and which engines work
 * on this computer (/api/voice/status). The microphone itself has no
 * options of its own: everything about it is set here.
 */
import { useShortcutLabel } from "@/lib/keybindings/use-keybindings";
import { errorDetailText } from "@/lib/net/error-text";
import { jsonFetch } from "@/lib/net/fetch-client";
import { refreshSettings, useSettingsData } from "@/lib/prefs/settings-cache";
import { VOICE_STATUS_URL } from "@/lib/settings/settings-urls";
import { useState } from "react";

import { Badge } from "@/components/ui/badge";
import { Input } from "@/components/ui/input";
import { renderInlineCode } from "@/lib/format-utils/inline-text";
import { useTranslation } from "@/lib/i18n";
import { SPOKEN_LANGUAGES, type SpokenLanguage } from "@/lib/voice/spoken-languages";
import { SettingsDropdown, type DropdownOption } from "./general-section";
import { SettingsPage, SettingsRow, SettingsSection } from "../settings-ui";

type Engine = "auto" | "openai" | "groq" | "local";
type Language = "auto" | SpokenLanguage;

interface EngineRow {
  id: Exclude<Engine, "auto">;
  available: boolean;
  detail: string;
}

interface VoiceStatus {
  engine: Engine;
  language: Language;
  model: string;
  resolved_engine: Exclude<Engine, "auto"> | null;
  resolved_model: string;
  engines: EngineRow[];
  default_models: Record<Exclude<Engine, "auto">, string>;
}

export function VoiceSettings() {
  const { text } = useTranslation();
  const holdKey = useShortcutLabel("input.voice");
  // Kept across visits and read as Settings opens: the page shows at once.
  const status = useSettingsData<VoiceStatus>(VOICE_STATUS_URL);
  // The model field follows the kept value until it is edited.
  const [modelDraft, setModelDraft] = useState<string | null>(null);
  const model = modelDraft ?? status?.model ?? "";
  const setModel = setModelDraft;
  const [message, setMessage] = useState("");

  async function save(key: string, value: string) {
    setMessage("");
    try {
      const result = await jsonFetch<{ error?: unknown }>("/api/settings", {
        method: "POST",
        body: JSON.stringify({ key, value }),
      });
      if (result.error) throw new Error(errorDetailText(result.error, key));
      await refreshSettings(VOICE_STATUS_URL);
      if (key === "voice.model") setModelDraft(null);
    } catch (error) {
      const reason = (error as Error).message;
      setMessage(text(`Save failed: ${reason}`, `保存失败：${reason}`));
    }
  }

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

  const detail = (row: EngineRow) => {
    if (row.id === "local") {
      if (!row.available) return text("whisper.cpp is not installed — run `brew install whisper-cpp`.", "未安装 whisper.cpp，运行 `brew install whisper-cpp` 安装。");
      if (row.detail === "model ready") return text("Installed, model downloaded.", "已安装，模型已下载。");
      return row.detail.startsWith("downloads whisper.cpp")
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
      {status ? <>
      <SettingsSection title={text("Speech to text", "语音转文字")}>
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
      </> : null}

      {message ? <p className="text-fs-xs text-danger-soft">{message}</p> : null}
    </SettingsPage>
  );
}
