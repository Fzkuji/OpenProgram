"use client";

import { useState } from "react";
import styles from "../plugins.module.css";
import { Button } from "@/components/ui/button";
import { confirmAction } from "@/components/ui/confirm-dialog";
import { ManageEmptyState } from "@/components/ui/manage-page";
import { CheckIcon, SearchIcon } from "@/components/animated-icons";
import { usePluginsStore, type PluginRow } from "@/lib/abilities/plugins-store";
import { useTranslation } from "@/lib/i18n";
import { PluginDetailDialog } from "../dialogs/plugin-detail";
import { PluginOptionsDialog } from "../dialogs/plugin-options-dialog";
import { ValidatePluginDialog } from "../dialogs/validate-plugin";

export function PluginErrors({ filter }: { filter?: string } = {}) {
  const { text } = useTranslation();
  const { errors, plugins, reload, uninstall, refresh } = usePluginsStore();
  const [busyName, setBusyName] = useState("");
  const [dismissed, setDismissed] = useState<Set<string>>(() => new Set());
  const [detailName, setDetailName] = useState<string | null>(null);
  const [optsName, setOptsName] = useState<string | null>(null);
  const [validateName, setValidateName] = useState<string | null>(null);
  const [actionErr, setActionErr] = useState("");

  const pluginByName = new Map<string, PluginRow>(plugins.map((p) => [p.name, p]));
  const rows: Array<[string, string]> = [];
  for (const p of plugins) {
    if (p.error && !dismissed.has(p.name)) rows.push([p.name, p.error]);
  }
  for (const [k, v] of Object.entries(errors)) {
    if (!dismissed.has(k) && !rows.find((r) => r[0] === k)) rows.push([k, v]);
  }
  const q = (filter || "").trim().toLowerCase();
  const shown = q
    ? rows.filter(([name, msg]) => name.toLowerCase().includes(q) || msg.toLowerCase().includes(q))
    : rows;

  const detailPlugin = detailName ? pluginByName.get(detailName) ?? null : null;

  async function handleReload(name: string) {
    setBusyName(name);
    setActionErr("");
    try {
      await reload(name);
    } catch (e) {
      setActionErr(e instanceof Error ? e.message : String(e));
    } finally {
      setBusyName("");
    }
  }

  async function handleRetryRefresh(name: string) {
    setBusyName(name);
    setActionErr("");
    try {
      await refresh();
    } catch (e) {
      setActionErr(e instanceof Error ? e.message : String(e));
    } finally {
      setBusyName("");
    }
  }

  async function handleUninstall(name: string) {
    if (!(await confirmAction({
      title: text("Uninstall this plugin?", "卸载这个插件？"),
      description: text(
        "Its trust level and settings are deleted. Its data is moved to plugin-data/.removed.",
        "它的信任等级和设置会被删除，数据会移到 plugin-data/.removed。",
      ),
      confirmLabel: text("Uninstall", "卸载"),
      destructive: true,
    }))) return;
    setDetailName(null);
    setBusyName(name);
    setActionErr("");
    try {
      const res = await uninstall(name);
      if (!res.success) setActionErr(res.log);
    } finally {
      setBusyName("");
    }
  }

  if (rows.length === 0) {
    return (
      <ManageEmptyState
        compact
        icon={<CheckIcon size={20} />}
        title={text("No issues", "没有问题")}
        description={text("Plugins that fail to load or validate are listed here.", "加载或校验失败的插件会显示在这里。")}
      />
    );
  }
  if (shown.length === 0) {
    return <ManageEmptyState compact icon={<SearchIcon size={20} />} title={text("No matching issues", "没有匹配的问题")} description={text("Try a different search.", "换个关键词试试。")} />;
  }
  return (
    <div className="space-y-2">
      {actionErr && (
        <div role="alert" className={styles.errorBox}>
          {actionErr}
        </div>
      )}
      {shown.map(([name, msg]) => {
        const plugin = pluginByName.get(name);
        const isBusy = busyName === name;
        return (
          <div key={name} className={styles.errorBox}>
            <div className="mb-2 flex flex-wrap items-center justify-between gap-2">
              <strong className="min-w-0 break-all">{name}</strong>
              <div className="flex shrink-0 flex-wrap items-center gap-1.5">
                {plugin && (
                  <Button
                    type="button"
                    variant="elevated"
                    size="xs"
                    disabled={isBusy}
                    onClick={() => setDetailName(name)}
                  >
                    {text("Open details", "查看详情")}
                  </Button>
                )}
                <Button
                  type="button"
                  variant="elevated"
                  size="xs"
                  disabled={isBusy}
                  onClick={() => void (plugin ? handleReload(name) : handleRetryRefresh(name))}
                >
                  {isBusy
                    ? text("Retrying…", "重试中…")
                    : plugin
                      ? text("Reload", "重新加载")
                      : text("Retry", "重试")}
                </Button>
                <Button
                  type="button"
                  variant="ghost"
                  size="xs"
                  disabled={isBusy}
                  onClick={() => setDismissed((prev) => new Set(prev).add(name))}
                >
                  {text("Dismiss", "忽略")}
                </Button>
              </div>
            </div>
            <pre className="m-0 overflow-x-auto whitespace-pre-wrap break-words font-mono text-fs-xs">
              {msg}
            </pre>
          </div>
        );
      })}
      {detailPlugin && (
        <PluginDetailDialog
          plugin={detailPlugin}
          busy={busyName === detailPlugin.name}
          onClose={() => setDetailName(null)}
          onOptions={() => { const target = detailPlugin.name; setDetailName(null); setOptsName(target); }}
          onValidate={() => { const target = detailPlugin.name; setDetailName(null); setValidateName(target); }}
          onReload={() => handleReload(detailPlugin.name)}
          onUninstall={() => handleUninstall(detailPlugin.name)}
        />
      )}
      {optsName && (
        <PluginOptionsDialog name={optsName} onClose={() => setOptsName(null)} />
      )}
      {validateName && (
        <ValidatePluginDialog name={validateName} onClose={() => setValidateName(null)} />
      )}
    </div>
  );
}
