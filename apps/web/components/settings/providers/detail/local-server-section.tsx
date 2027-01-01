"use client";

import { useState } from "react";

import { Badge } from "@/components/ui/badge";
import { Button } from "@/components/ui/button";
import { Card, CardContent } from "@/components/ui/card";
import { FieldDescription, FieldError } from "@/components/ui/field";
import { Input } from "@/components/ui/input";
import { Switch } from "@/components/ui/switch";
import { SettingsHeading, SettingsRow } from "@/components/settings/settings-ui";
import { useTranslation } from "@/lib/i18n";
import { errorDetailText } from "@/lib/net/error-text";
import { setCachedSettings, useSettingsData } from "@/lib/prefs/settings-cache";
import {
  defaultLocalServerCommandPlaceholder,
  formatServerCommand,
  type ProviderConfig,
  type ProviderConfigPatch,
} from "@/lib/settings/provider-config";
import { providerConfigUrl } from "@/lib/settings/settings-urls";

import type { Provider } from "../types";

/** Local server lifecycle controls on a local provider's detail page:
 *  auto-start on demand (`server_autostart`) and optional launch command
 *  (`server_command`) via GET/POST `/api/providers/{id}/config`. */
export function LocalServerSection({
  provider,
  onChanged,
}: {
  provider: Provider;
  onChanged: () => void;
}) {
  const { text } = useTranslation();
  const configUrl = providerConfigUrl(provider.id);
  const config = useSettingsData<ProviderConfig>(configUrl);
  const [optimisticAutostart, setOptimisticAutostart] = useState<boolean | null>(null);
  const [draftCommand, setDraftCommand] = useState<string | null>(null);
  const [savingAutostart, setSavingAutostart] = useState(false);
  const [savingCommand, setSavingCommand] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [commandSaved, setCommandSaved] = useState(false);

  const autostart = optimisticAutostart ?? Boolean(config?.server_autostart);
  const savedCommand = formatServerCommand(config?.server_command);
  const commandValue = draftCommand ?? savedCommand;
  const commandDirty = draftCommand !== null && draftCommand.trim() !== savedCommand.trim();
  const builtInDefault = (config?.server_default_command ?? "").trim();
  const placeholderCommand =
    builtInDefault
    || defaultLocalServerCommandPlaceholder(provider.id)
    || text("e.g. ollama serve", "例如 ollama serve");
  const isRemoteHost = config?.server_loopback === false;
  const busy = savingAutostart || savingCommand;

  async function patchConfig(patch: ProviderConfigPatch): Promise<ProviderConfig | null> {
    const response = await fetch(configUrl, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(patch),
    });
    const data = await response.json().catch((): { error?: unknown } => ({})) as ProviderConfig & { error?: unknown };
    if (!response.ok || data.error) {
      setError(errorDetailText(data.error, text("Could not save local server settings.", "无法保存本地服务设置。")));
      return null;
    }
    setCachedSettings<ProviderConfig>(configUrl, () => data);
    setError(null);
    return data;
  }

  async function toggleAutostart(next: boolean) {
    setError(null);
    setCommandSaved(false);
    setOptimisticAutostart(next);
    setSavingAutostart(true);
    try {
      const updated = await patchConfig({ server_autostart: next });
      if (updated) onChanged();
    } catch {
      setError(text("Could not save local server settings. Check the connection and try again.", "无法保存本地服务设置，请检查连接后重试。"));
    } finally {
      setOptimisticAutostart(null);
      setSavingAutostart(false);
    }
  }

  async function saveCommand() {
    setError(null);
    setCommandSaved(false);
    setSavingCommand(true);
    try {
      const updated = await patchConfig({ server_command: commandValue.trim() });
      if (updated) {
        setDraftCommand(null);
        setCommandSaved(true);
        onChanged();
      }
    } catch {
      setError(text("Could not save the launch command. Check the connection and try again.", "无法保存启动命令，请检查连接后重试。"));
    } finally {
      setSavingCommand(false);
    }
  }

  const autostartDescription = isRemoteHost
    ? text(
      "Auto-start applies only to loopback addresses on this machine (127.0.0.1 / localhost). This provider currently points to a remote host.",
      "按需自动启动仅适用于本机回环地址（127.0.0.1 / localhost）。当前服务商指向远程主机。",
    )
    : autostart && !commandValue.trim() && !builtInDefault
      ? text(
        "Set a launch command below so OpenProgram can start this server when needed.",
        "请在下方填写启动命令，以便 OpenProgram 在需要时启动该服务。",
      )
      : text(
        "Start this server in the background when a request needs it and it is not answering; a running server is left untouched.",
        "当请求需要该服务且服务未响应时在后台启动；如果服务已在运行则保持不变。",
      );

  const commandDescription = builtInDefault
    ? text(
      `Optional override. Leave blank to use the built-in default: ${builtInDefault}`,
      `可选覆盖。留空以使用内置默认命令：${builtInDefault}`,
    )
    : text(
      "Optional shell command used to start this local server (for example, when a model path or port flag is required).",
      "用于启动该本地服务的可选命令（例如需要指定模型路径或端口参数时）。",
    );

  const autostartId = `local-server-autostart-${provider.id}`;
  const commandId = `local-server-command-${provider.id}`;

  return (
    <section
      className="flex flex-col gap-3"
      aria-label={text("Local server", "本地服务")}
      data-local-server-section
    >
      <SettingsHeading
        title={text("Local server", "本地服务")}
        description={text(
          "Manage automatic startup and launch commands for this local provider.",
          "管理此本地服务商的按需自动启动与启动命令。",
        )}
        action={typeof config?.server_running === "boolean" ? (
          <Badge
            variant={config.server_running ? "success" : "secondary"}
            dot
            data-server-running={String(config.server_running)}
          >
            {config.server_running ? text("Running", "运行中") : text("Not running", "未运行")}
          </Badge>
        ) : undefined}
      />
      <Card className="gap-0 py-0">
        <CardContent className="divide-y divide-border">
          <SettingsRow
            htmlFor={autostartId}
            label={text("Auto-start when needed", "按需自动启动")}
            description={autostartDescription}
          >
            <Switch
              id={autostartId}
              checked={autostart}
              disabled={busy || isRemoteHost}
              aria-label={text("Auto-start when needed", "按需自动启动")}
              onCheckedChange={(checked) => void toggleAutostart(checked)}
            />
          </SettingsRow>
          <SettingsRow
            stacked
            htmlFor={commandId}
            label={text("Launch command", "启动命令")}
            description={commandDescription}
          >
            <div className="flex items-center gap-2">
              <Input
                id={commandId}
                className="flex-1 font-mono"
                type="text"
                placeholder={placeholderCommand}
                value={commandValue}
                disabled={busy}
                aria-label={text("Launch command", "启动命令")}
                onChange={(e) => {
                  setDraftCommand(e.target.value);
                  setCommandSaved(false);
                  setError(null);
                }}
                onKeyDown={(e) => {
                  if (e.key === "Enter" && commandDirty && !busy) {
                    e.preventDefault();
                    void saveCommand();
                  }
                }}
              />
              <Button
                type="button"
                variant="elevated"
                disabled={busy || !commandDirty}
                onClick={() => void saveCommand()}
              >
                {savingCommand ? text("Saving…", "保存中…") : text("Save", "保存")}
              </Button>
            </div>
            {commandSaved ? (
              <FieldDescription role="status">{text("Saved", "已保存")}</FieldDescription>
            ) : null}
          </SettingsRow>
        </CardContent>
      </Card>
      {error ? <FieldError role="alert">{error}</FieldError> : null}
    </section>
  );
}
