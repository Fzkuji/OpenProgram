"use client";

import { useQuery } from "@tanstack/react-query";
import Link from "next/link";
import { useState } from "react";

import { Button } from "@/components/ui/button";
import { FieldError } from "@/components/ui/field";
import { SimpleSelect } from "@/components/ui/select";
import { desktopBridge } from "@/lib/desktop/bridge/bridge-api";
import { useTranslation } from "@/lib/i18n";
import { useShortcutLabel } from "@/lib/keybindings/use-keybindings";
import { useLiveControlAvailable } from "@/lib/live-control/use-live-control-bar";
import { PICKER_QUERY_KEY } from "@/lib/models/provider-state";
import { api } from "@/lib/net/api";
import { errorDetailText } from "@/lib/net/error-text";
import { jsonFetch } from "@/lib/net/fetch-client";
import { refreshSettings, useSettingsData } from "@/lib/prefs/settings-cache";
import { SETTINGS_URL } from "@/lib/settings/settings-urls";
import { SettingsRow, SettingsSection } from "../settings-ui";

interface Row {
  key: string;
  value?: unknown;
  choices?: string[];
  choice_labels?: Record<string, { en: string; zh: string }>;
}

function TargetLocation({ row, save }: { row: Row; save: (key: string, value: string) => Promise<void> }) {
  const { text } = useTranslation();
  const { data: picker } = useQuery({
    queryKey: PICKER_QUERY_KEY, queryFn: api.listPickerModels,
  });

  const selected = String(row.value || "auto");
  const models = [
    { value: "auto", label: text("Follow the task model", "跟随任务模型") },
    { value: "local", label: text("No additional model", "不使用额外模型") },
    ...(picker?.models ?? []).filter((m) => m.enabled && m.capabilities.includes("vision")).map((m) => ({
      value: `${m.provider}/${m.id}`, label: `${m.name} · ${m.providerLabel || m.provider}`,
    })),
  ];
  if (!models.some((m) => m.value === selected)) models.push({ value: selected, label: selected });

  return (
    <SettingsRow label={text("Target location", "目标定位")} description={text(
      "Starting next session, if local controls and text cannot locate a target, send the current image and target description to this model. Voice settings stay the same.",
      "下次开始实时控制时生效。本机用控件和文字找不到目标时，将当前画面和目标描述发给所选模型。语音设置不变。",
    )}>
      <SimpleSelect aria-label={text("Target location", "目标定位")} value={selected} options={models}
        onValueChange={(value) => void save(row.key, value)} />
    </SettingsRow>
  );
}

/** Live Control: its system-wide shortcut, what it does on the screen, who hears the voice, and what it may operate.
 *  Shown where it can run and is enabled. */
export function LiveControlSection() {
  const { text } = useTranslation();
  const available = useLiveControlAvailable();
  const shortcut = useShortcutLabel("app.liveControl");
  const settings = useSettingsData<{ settings?: Row[] }>(available ? SETTINGS_URL : null);
  const [error, setError] = useState("");
  const vision = settings?.settings?.find((item) => item.key === "live_control.vision_model");
  if (!available) return null;

  const save = async (key: string, value: string) => {
    setError("");
    try {
      const reply = await jsonFetch<{ error?: unknown }>("/api/settings", { method: "POST", body: JSON.stringify({ key, value }) });
      if (reply.error) throw new Error(errorDetailText(reply.error, key));
      await refreshSettings(SETTINGS_URL);
    } catch (failure) {
      const reason = failure instanceof Error ? failure.message : String(failure);
      setError(text(`Save failed: ${reason}`, `保存失败：${reason}`));
    }
  };
  const choice = (key: string, label: string, description: string) => {
    const row = settings?.settings?.find((item) => item.key === key);
    if (!row) return null;
    return (
      <SettingsRow label={label} description={description}>
        <SimpleSelect
          aria-label={label}
          value={String(row.value ?? "")}
          options={(row.choices ?? []).map((value) => ({
            value, label: row.choice_labels?.[value] ? text(row.choice_labels[value].en, row.choice_labels[value].zh) : value,
          }))}
          onValueChange={(value) => void save(key, value)}
        />
      </SettingsRow>
    );
  };

  return (
    <SettingsSection
      title={text("Live Control", "实时控制")}
      description={text(
        "Speak or type while the agent looks at the screen and operates it. Start it from the + menu of the input box or the tray icon. Pressing Esc twice stops it in any program.",
        "一边说话或输入，一边让 Agent 查看并操作屏幕。从输入框的 + 菜单或托盘图标开始。在任何程序中连按两次 Esc 即可停止。",
      )}
    >
      {desktopBridge()?.liveControl ? (
        <SettingsRow label={text("Start or stop", "开始或结束")} description={text("Works in any program.", "在任何程序中都有效。")}>
          <Button asChild variant="elevated" size="sm">
            <Link href="/settings/keyboard" aria-label={text("Live Control: shortcut", "实时控制：快捷键")}>
              {shortcut ?? text("Set shortcut", "设置快捷键")}
            </Link>
          </Button>
        </SettingsRow>
      ) : null}
      {choice("live_control.mode", text("On the screen", "在屏幕上"),
        text("Used when Live Control starts.", "实时控制开始时采用。"))}
      {choice("live_control.voice_model", text("Voice", "语音"),
        text("What hears you while Live Control is on. The screen is sent to the model of the session.",
          "实时控制期间由谁听你说话。屏幕画面会发给该次对话的模型。"))}
      {vision ? <TargetLocation row={vision} save={save} /> : null}
      <SettingsRow label={text("Programs it may operate", "允许操作的程序")}
        description={text("It works in every program without asking. A rule can keep it out of one.",
          "在所有程序中直接操作，不会询问。可以用权限规则禁止某个程序。")}>
        <Button asChild variant="elevated" size="sm">
          <Link href="/settings/permissions">{text("Permissions", "权限")}</Link>
        </Button>
      </SettingsRow>
      {error ? <FieldError className="py-4">{error}</FieldError> : null}
    </SettingsSection>
  );
}
