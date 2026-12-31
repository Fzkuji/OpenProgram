"use client";

import { useMemo, useState } from "react";
import styles from "../plugins.module.css";
import { usePluginsStore, type PluginRow } from "@/lib/abilities/plugins-store";
import { useTranslation } from "@/lib/i18n";
import { Badge } from "@/components/ui/badge";
import { Button } from "@/components/ui/button";
import { Switch } from "@/components/ui/switch";
import { SearchInput } from "@/components/ui/search-input";
import { ManageEmptyState, ManageRow } from "@/components/ui/manage-page";
import { BlocksIcon, SearchIcon } from "@/components/animated-icons";
import { PluginOptionsDialog } from "../dialogs/plugin-options-dialog";
import { ValidatePluginDialog } from "../dialogs/validate-plugin";
import { PluginDetailDialog } from "../dialogs/plugin-detail";
import { confirmAction } from "@/components/ui/confirm-dialog";

function TrustBadge({ level }: { level: string }) {
  const { text } = useTranslation();
  if (level === "verified")
    return <Badge variant="success" dot>{text("verified", "已验证")}</Badge>;
  if (level === "community")
    return <Badge variant="warning" dot>{text("community", "社区")}</Badge>;
  return <Badge variant="destructive" dot>{text("untrusted", "未信任")}</Badge>;
}

export function InstalledList({ externalFilter }: { externalFilter?: string } = {}) {
  const { text } = useTranslation();
  const { plugins, toggle, setTrust, uninstall, reload } = usePluginsStore();
  const [optsDialog, setOptsDialog] = useState<PluginRow | null>(null);
  const [validateDialog, setValidateDialog] = useState<PluginRow | null>(null);
  const [detailDialog, setDetailDialog] = useState<PluginRow | null>(null);
  const [busy, setBusy] = useState<string>("");
  const [filter, setFilter] = useState("");
  const [notice, setNotice] = useState("");
  const filterValue = externalFilter !== undefined ? externalFilter : filter;

  const shown = useMemo(() => {
    const q = filterValue.trim().toLowerCase();
    if (!q) return plugins;
    return plugins.filter(
      (p) =>
        p.name.toLowerCase().includes(q) ||
        (p.description || "").toLowerCase().includes(q) ||
        (p.source || "").toLowerCase().includes(q),
    );
  }, [plugins, filterValue]);

  const tryToggle = async (p: PluginRow) => {
    setBusy(p.name);
    try {
      const turn = async () => (await toggle(p.name, !p.enabled)) as { error?: string; code?: string };
      let r = await turn();
      if (r?.error && r.code === "trust") {
        if (!(await confirmAction({
          title: text(`Trust ${p.name} and turn it on?`, `信任并启用 ${p.name}？`),
          description: r.error,
          confirmLabel: text("Trust and turn on", "信任并启用"),
        }))) return;
        await setTrust(p.name, "community");
        r = await turn();
      }
      if (r?.error) setNotice(r.error);
    } catch (e) {
      setNotice(e instanceof Error ? e.message : String(e));
    } finally {
      setBusy("");
    }
  };

  if (plugins.length === 0) {
    return (
      <ManageEmptyState
        compact
        icon={<BlocksIcon size={20} />}
        title={text("No plugins yet", "还没有插件")}
        description={text("Install from Discover, or add a local folder with Add plugin.", "可以在“发现”中安装，或通过“添加插件”添加本地文件夹。")}
      />
    );
  }

  return (
    <div>
      {externalFilter === undefined && (
      <div className="mb-3">
        <SearchInput
          value={filter}
          onChange={setFilter}
          placeholder={text("Search plugins...", "搜索插件...")}
        />
      </div>
      )}
      {notice && (
        <div role="alert" className={`${styles.errorBox} flex items-start justify-between gap-3`}>
          <span className="min-w-0 flex-1 break-words">{notice}</span>
          <Button type="button" variant="ghost" size="xs" onClick={() => setNotice("")}>
            {text("Dismiss", "关闭")}
          </Button>
        </div>
      )}
      <div className="space-y-1">
      {shown.map((p) => (
        <ManageRow
          key={p.name}
          icon={<BlocksIcon size={16} />}
          name={p.name}
          description={p.description}
          onClick={() => setDetailDialog(p)}
          meta={
            <>
              <Badge variant="outline">v{p.version}</Badge>
              <TrustBadge level={p.trust} />
              {p.error && (
                <Badge variant="destructive" dot>{text("error", "错误")}</Badge>
              )}
            </>
          }
          actions={
            <Switch
              checked={p.enabled}
              disabled={busy === p.name}
              onCheckedChange={() => { void tryToggle(p); }}
              aria-label={p.enabled ? text(`Disable ${p.name}`, `禁用 ${p.name}`) : text(`Enable ${p.name}`, `启用 ${p.name}`)}
            />
          }
        />
      ))}
      {shown.length === 0 && (
        <ManageEmptyState compact icon={<SearchIcon size={20} />} title={text("No matching plugins", "没有匹配的插件")} description={text("Try a different search.", "换个关键词试试。")} />
      )}
      </div>

      {optsDialog && (
        <PluginOptionsDialog name={optsDialog.name} onClose={() => setOptsDialog(null)} />
      )}
      {validateDialog && (
        <ValidatePluginDialog name={validateDialog.name} onClose={() => setValidateDialog(null)} />
      )}
      {detailDialog && (
        <PluginDetailDialog
          plugin={detailDialog}
          busy={busy === detailDialog.name}
          onClose={() => setDetailDialog(null)}
          onOptions={() => { const target = detailDialog; setDetailDialog(null); setOptsDialog(target); }}
          onValidate={() => { const target = detailDialog; setDetailDialog(null); setValidateDialog(target); }}
          onReload={async () => {
            setBusy(detailDialog.name);
            try { await reload(detailDialog.name); } finally { setBusy(""); }
          }}
          onUninstall={async () => {
            if (!(await confirmAction({
              title: text("Uninstall this plugin?", "卸载这个插件？"),
              description: text(
                "Its trust level and settings are deleted. Its data is moved to plugin-data/.removed.",
                "它的信任等级和设置会被删除，数据会移到 plugin-data/.removed。",
              ),
              confirmLabel: text("Uninstall", "卸载"),
              destructive: true,
            }))) return;
            const target = detailDialog;
            setDetailDialog(null);
            setBusy(target.name);
            try {
              const r = await uninstall(target.name);
              if (!r.success) setNotice(r.log);
            } finally {
              setBusy("");
            }
          }}
        />
      )}
    </div>
  );
}
