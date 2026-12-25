"use client";

import { useEffect, useId, useState, type FormEvent } from "react";
import Link from "next/link";
import { X } from "lucide-react";

import { Badge } from "@/components/ui/badge";
import { Button } from "@/components/ui/button";
import { FieldError } from "@/components/ui/field";
import { Input } from "@/components/ui/input";
import { SimpleSelect } from "@/components/ui/select";
import { Switch } from "@/components/ui/switch";
import type { SelectionToolbarSettings } from "@/lib/desktop/bridge/bridge-api";
import { SELECTION_LANGUAGES } from "@/lib/desktop/selection-languages";
import { useDesktopBridge } from "@/lib/desktop/use-desktop-bridge";
import { useTranslation } from "@/lib/i18n";
import { useShortcutLabel } from "@/lib/keybindings/use-keybindings";
import { jsonFetch } from "@/lib/net/fetch-client";
import { SettingsRow, SettingsSection } from "../settings-ui";

/** The toolbar beside text selected in any program (desktop App): its switch, the language it translates into and the
 *  programs where it stays away. */
export function SelectionToolbarSection() {
  const { text } = useTranslation();
  const api = useDesktopBridge()?.selectionToolbar;
  const key = useShortcutLabel("app.selectionToolbar");
  const nameId = useId();
  const [settings, setSettings] = useState<SelectionToolbarSettings | null>(null);
  /** Why no selection can be read here; "" when it can, or when the Worker has not answered. */
  const [reason, setReason] = useState("");
  const [name, setName] = useState("");
  const [error, setError] = useState("");

  useEffect(() => {
    if (!api) return;
    let live = true;
    void api.settings().then((now) => { if (live) setSettings(now); }).catch(() => {});
    void jsonFetch<{ available: boolean; reason: string }>("/api/selection/support")
      .then((support) => { if (live) setReason(support.available ? "" : support.reason); }).catch(() => {});
    // Switched off from the toolbar or the tray menu.
    const stop = api.onChanged((now) => { if (live) setSettings(now); });
    return () => { live = false; stop(); };
  }, [api]);

  if (!api || !settings) return null;

  const change = async (patch: Partial<SelectionToolbarSettings>): Promise<boolean> => {
    setError("");
    try {
      const now = await api.settings(patch);
      if (now) setSettings(now);
      return true;
    } catch (failure) {
      setError(text("The change could not be saved: ", "无法保存更改：") + (failure instanceof Error ? failure.message : String(failure)));
      return false;
    }
  };
  const add = async (event: FormEvent) => {
    event.preventDefault();
    if (name.trim() && await change({ excluded: [...settings.excluded, name.trim()] })) setName("");
  };
  const impossible = reason === "wayland" || reason === "unsupported";
  const note = reason === "no-access"
    ? text("macOS lets OpenProgram read the selection once it is allowed under Accessibility.", "在“辅助功能”中允许 OpenProgram 后，macOS 才会让它读取选中的文字。")
    : impossible
      ? text("Not available on this desktop: under Wayland no program can read another program's selection.", "此桌面环境不支持：在 Wayland 下，程序无法读取其他程序中选中的文字。")
      : "";

  return (
    <SettingsSection
      title={text("Toolbar for selected text", "选中文字工具栏")}
      description={text(
        "Select text with the mouse in any program, and a small toolbar translates, explains or rewrites it, or asks about it. The text goes to the model you used last, and only when you press a button.",
        "在任何程序中用鼠标选中文字后，会出现一个小工具栏，可以翻译、解释、改写或就其提问。只有按下按钮后，文字才会发给最近使用的模型。",
      )}
    >
      <SettingsRow label={text("Show the toolbar", "显示工具栏")} description={note || undefined} htmlFor="selection-toolbar-enabled">
        <span className="inline-flex items-center gap-2">
          {reason === "no-access" ? (
            <Button asChild variant="elevated" size="sm">
              <Link href="/settings/permissions">{text("Permissions", "权限")}</Link>
            </Button>
          ) : null}
          <Switch id="selection-toolbar-enabled" checked={settings.enabled} disabled={impossible && !settings.enabled}
            onCheckedChange={(enabled) => void change({ enabled })} />
        </span>
      </SettingsRow>
      <SettingsRow
        label={text("Open it with the keyboard", "用键盘打开")}
        description={text("Opens it for the text selected now, also while the toolbar is off.", "为当前选中的文字打开工具栏；工具栏关闭时也可使用。")}
      >
        <Button asChild variant="elevated" size="sm">
          <Link href="/settings/keyboard" aria-label={text("Toolbar for selected text: shortcut", "选中文字工具栏：快捷键")}>
            {key ?? text("Set shortcut", "设置快捷键")}
          </Link>
        </Button>
      </SettingsRow>
      <SettingsRow label={text("Translate into", "翻译为")}
        description={text("Text that already is in this language is translated into English, or from English into your system's language.",
          "如果文字已是此语言，则译为英语；如果此语言是英语，则译为系统的另一种语言。")}>
        <SimpleSelect
          aria-label={text("Translate into", "翻译为")}
          value={settings.translateTo}
          options={[{ value: "", label: text("Language of the interface", "界面语言") }, ...SELECTION_LANGUAGES]}
          onValueChange={(translateTo) => void change({ translateTo })}
        />
      </SettingsRow>
      <SettingsRow
        stacked
        label={text("Programs where it stays away", "不显示工具栏的程序")}
        description={text("What you select with the mouse in these programs is not read; only the toolbar's shortcut works there. The toolbar's More button adds the program you are in.",
          "不会读取你在这些程序中用鼠标选中的文字，只有工具栏的快捷键在其中有效。点工具栏的“更多”按钮可以添加当前程序。")}
      >
        <div className="flex flex-col gap-3">
          <ul className="flex flex-wrap gap-1.5" aria-label={text("Programs where it stays away", "不显示工具栏的程序")}>
            {settings.excluded.map((program) => (
              <li key={program}>
                <Badge variant="secondary" className="gap-1 pr-0.5">
                  {program}
                  <Button type="button" variant="ghost" size="icon-xs" aria-label={text(`Remove ${program}`, `移除 ${program}`)}
                    onClick={() => void change({ excluded: settings.excluded.filter((other) => other !== program) })}>
                    <X aria-hidden="true" />
                  </Button>
                </Badge>
              </li>
            ))}
          </ul>
          <form className="flex items-center gap-2" onSubmit={(event) => void add(event)}>
            <Input id={nameId} value={name} maxLength={200} className="max-w-[260px]" onChange={(event) => setName(event.target.value)}
              aria-label={text("Name of a program", "程序名称")} placeholder={text("Name of a program, for example Word", "程序名称，例如 Word")} />
            <Button type="submit" variant="elevated" size="sm" disabled={!name.trim()}>{text("Add", "添加")}</Button>
          </form>
        </div>
      </SettingsRow>
      {error ? <FieldError className="py-4">{error}</FieldError> : null}
    </SettingsSection>
  );
}
