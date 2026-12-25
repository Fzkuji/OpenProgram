"use client";

import { useEffect, useState } from "react";

import { FieldError } from "@/components/ui/field";
import { SimpleSelect } from "@/components/ui/select";
import { Switch } from "@/components/ui/switch";
import type { DesktopTerminalShell } from "@/lib/desktop/desktop-bridge-types";
import { useDesktopBridge } from "@/lib/desktop/use-desktop-bridge";
import { useTranslation } from "@/lib/i18n";
import { SettingsRow, SettingsSection } from "../settings-ui";

/** The choice that leaves Claude Code to the system's shell. */
const AUTOMATIC = "automatic";

/** The shells of the App's terminals, and whether their text outlives the App. Desktop app only. */
export function DesktopTerminalSection() {
  const { text } = useTranslation();
  const api = useDesktopBridge()?.terminal;
  const [shells, setShells] = useState<DesktopTerminalShell[]>([]);
  const [chosen, setChosen] = useState<string | null>(null);
  const [forClaude, setForClaude] = useState<string | null>(null);
  const [keep, setKeep] = useState<boolean | null>(null);
  const [error, setError] = useState("");

  useEffect(() => {
    let active = true;
    void api?.shells?.().then((result) => {
      if (!active || !result.ok) return;
      setShells(result.shells);
      setChosen(result.default_shell);
      setForClaude(result.claude_shell ?? null);
    }).catch(() => {});
    void api?.keepText?.().then((result) => { if (active && result.ok) setKeep(result.keep); }).catch(() => {});
    return () => { active = false; };
  }, [api]);

  if (!api || (!shells.length && keep === null)) return null;

  const notSaved = () => setError(text("The setting was not saved.", "设置没有保存。"));
  /** Show the choice at once and take it back when it was not saved. */
  const save = (change: () => void, back: () => void, stored: Promise<{ ok: boolean }> | undefined) => {
    setError("");
    change();
    void stored?.then((result) => { if (!result.ok) { back(); notSaved(); } }).catch(() => { back(); notSaved(); });
  };
  const options = shells.map((shell) => ({ value: shell.id, label: shell.label }));

  return (
    <SettingsSection title={text("Terminal", "终端")}>
      {shells.length && api.setDefaultShell ? (
        <SettingsRow label={text("Default shell", "默认 shell")}
          description={text("The shell of new Terminal tabs.", "新终端标签页使用的 shell。")}>
          <SimpleSelect label={text("Default shell", "默认 shell")} value={chosen ?? ""} options={options}
            onValueChange={(id) => save(() => setChosen(id), () => setChosen(chosen), api.setDefaultShell?.(id))} />
        </SettingsRow>
      ) : null}
      {shells.length && api.setClaudeShell ? (
        <SettingsRow label={text("Shell for Claude Code", "Claude Code 使用的 shell")}
          description={text(
            "Where the Claude Code tab starts the command claude, from the next start of the tab on.",
            "Claude Code 标签页在哪个 shell 中启动 claude 命令，从下次启动该标签页起生效。",
          )}>
          <SimpleSelect label={text("Shell for Claude Code", "Claude Code 使用的 shell")} value={forClaude ?? AUTOMATIC}
            options={[{ value: AUTOMATIC, label: text("Automatic", "自动") }, ...options]}
            onValueChange={(id) => {
              const next = id === AUTOMATIC ? null : id;
              save(() => setForClaude(next), () => setForClaude(forClaude), api.setClaudeShell?.(next));
            }} />
        </SettingsRow>
      ) : null}
      {keep !== null ? (
        <SettingsRow label={text("Keep terminal text after a restart", "重启后保留终端文本")} htmlFor="desktop-terminal-keep-text"
          description={text(
            "Terminals show their earlier text and start in the folder they were last in. What they print, passwords and keys included, is stored on this computer. Turning this off deletes what is kept.",
            "终端会显示之前的文本，并在上次所在的文件夹中启动。终端输出的内容（包括其中的密码和密钥）会存储在这台电脑上。关闭后会删除已保留的内容。",
          )}>
          <Switch id="desktop-terminal-keep-text" checked={keep}
            onCheckedChange={(next) => save(() => setKeep(next), () => setKeep(keep), api.keepText?.(next).then((result) => {
              if (result.ok || result.keep !== next) return result;
              // The setting holds, and a file of the kept text could not be deleted.
              setError(text("Some of the kept text could not be deleted. Turn the setting on and off again to retry.",
                "部分已保留的文本无法删除。可重新打开再关闭此设置重试。"));
              return { ok: true };
            }))} />
        </SettingsRow>
      ) : null}
      {error ? <FieldError className="py-4">{error}</FieldError> : null}
    </SettingsSection>
  );
}
