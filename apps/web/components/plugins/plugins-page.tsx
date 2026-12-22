"use client";

import { useEffect, useState } from "react";
import styles from "./plugins.module.css";
import { ManagePageHeader, ManageSubnav, managePageStyles as shared } from "@/components/ui/manage-page";
import { usePluginsStore } from "@/lib/abilities/plugins-store";
import { useTranslation } from "@/lib/i18n";
import { Dialog, DialogContent, DialogFooter, DialogHeader, DialogTitle } from "@/components/ui/dialog";
import { Button } from "@/components/ui/button";
import { PlusIcon } from "@/components/animated-icons";
import { InstalledList } from "./views/installed-list";
import { SimpleSelect } from "@/components/ui/select";
import { MarketplaceBrowser } from "./views/marketplace-browser";
import { PluginErrors } from "./views/plugin-errors";
import { Input } from "@/components/ui/input";
import { Label } from "@/components/ui/label";

export function PluginsPage({
  embedded,
  query,
  installOpen: installOpenProp,
  onInstallClose,
}: {
  embedded?: boolean;
  query?: string;
  installOpen?: boolean;
  onInstallClose?: () => void;
} = {}) {
  const { t, text } = useTranslation();
  const { tab, setTab, refresh, plugins, errors, ready } = usePluginsStore();
  const [localInstallOpen, setLocalInstallOpen] = useState(false);
  const installOpen = installOpenProp ?? localInstallOpen;
  const closeInstall = onInstallClose ?? (() => setLocalInstallOpen(false));

  useEffect(() => {
    refresh();
  }, [refresh]);

  const issueNames = new Set([
    ...Object.keys(errors),
    ...plugins.filter((plugin) => plugin.error).map((plugin) => plugin.name),
  ]);
  const errCount = issueNames.size;
  const enabledCount = plugins.filter((p) => p.enabled && p.loaded && !p.error).length;

  const tabs = [
    { id: "installed", label: text("Installed", "已安装"), count: ready ? plugins.length : undefined },
    { id: "marketplace", label: text("Discover", "发现") },
    { id: "errors", label: text("Issues", "问题"), count: ready ? errCount : undefined },
  ];

  const body = (
    <>
      {/* Until the first list arrives the panel stays empty: an empty-state
          line then would be untrue. Later visits draw the kept list at once. */}
      {tab === "installed" && ready && <InstalledList externalFilter={query} />}
      {tab === "marketplace" && <MarketplaceBrowser externalFilter={query} />}
      {tab === "errors" && ready && <PluginErrors filter={query} />}
    </>
  );

  const content = (
    <>
      <ManageSubnav
        tabs={tabs}
        activeTab={tab}
        onTabChange={(id) => setTab(id as typeof tab)}
        summary={ready ? text(
          `${enabledCount} available · ${errCount} ${errCount === 1 ? "issue" : "issues"}`,
          `可用 ${enabledCount} 个 · ${errCount} 个问题`,
        ) : undefined}
        action={{
          label: text("Add plugin", "添加插件"),
          onClick: () => setLocalInstallOpen(true),
          icon: PlusIcon,
          primary: true,
        }}
        ariaLabel={text("Plugin sections", "插件分区")}
        panelId="plugins-panel"
      />
      <div
        id="plugins-panel"
        role="tabpanel"
        aria-labelledby={`plugins-panel-tab-${tab}`}
        className={shared.body}
      >{body}</div>
      {installOpen && <ManualInstallDialog onClose={closeInstall} />}
    </>
  );

  if (embedded) return content;

  return (
    <div className="main" style={{ minWidth: 0, overflow: "hidden" }}>
    <div className={shared.view}>
      <ManagePageHeader
        title={t("nav.plugins")}
        actions={[
          { label: t("sidebar.refresh"), onClick: () => { void refresh(); } },
        ]}
      />
      {content}
    </div>
    </div>
  );
}

function ManualInstallDialog({ onClose }: { onClose: () => void }) {
  const { t, text } = useTranslation();
  const install = usePluginsStore((s) => s.install);
  const [source, setSource] = useState("pip");
  const [spec, setSpec] = useState("");
  const [ref, setRef] = useState("");
  const [busy, setBusy] = useState(false);
  const [log, setLog] = useState("");

  const submit = async () => {
    if (!spec.trim()) return;
    setBusy(true);
    try {
      const r = await install(source, spec.trim(), ref.trim() || undefined);
      setLog(r.log);
      if (r.success) {
        // 留窗显示成功，并允许关闭
      }
    } catch (e) {
      setLog(e instanceof Error ? e.message : String(e));
    } finally {
      setBusy(false);
    }
  };

  return (
    <Dialog open onOpenChange={(open) => { if (!open) onClose(); }}>
      <DialogContent className={styles.dialog} aria-describedby={undefined}>
        <DialogHeader><DialogTitle>{text("Manual plugin install", "手动安装插件")}</DialogTitle></DialogHeader>
        <div className={styles.dialogBody}>
          <div className="flex flex-col gap-3">
            <div className="flex items-end gap-2 max-[640px]:flex-col max-[640px]:items-stretch">
              <div className="flex shrink-0 flex-col gap-1.5">
                <Label htmlFor="plugin-install-source">{text("Source", "来源")}</Label>
                <SimpleSelect
                  id="plugin-install-source"
                  label={text("Source", "来源")}
                  className="w-[130px] shrink-0 max-[640px]:w-full"
                  value={source}
                  onValueChange={setSource}
                  options={[
                    { value: "pip", label: "pip" },
                    { value: "npm", label: "npm" },
                    { value: "git", label: "git" },
                    { value: "path", label: text("path (local)", "path（本地）") },
                  ]}
                />
              </div>
              <div className="flex min-w-0 flex-1 flex-col gap-1.5">
                <Label htmlFor="plugin-install-spec">
                  {source === "path"
                    ? text("Local path", "本地路径")
                    : source === "git"
                      ? text("Repository URL", "仓库 URL")
                      : text("Package", "包名")}
                </Label>
                <Input
                  id="plugin-install-spec"
                  placeholder={
                    source === "path"
                      ? "/absolute/path/to/plugin"
                      : source === "git"
                        ? "https://github.com/user/repo.git"
                        : "package-name"
                  }
                  value={spec}
                  onChange={(e) => setSpec(e.target.value)}
                />
              </div>
            </div>
            {source === "git" && (
              <div className="flex flex-col gap-1.5">
                <Label htmlFor="plugin-install-ref">{text("Ref (optional)", "Ref（可选）")}</Label>
                <Input
                  id="plugin-install-ref"
                  placeholder={text("branch, tag, or commit sha", "分支、标签或 commit sha")}
                  value={ref}
                  onChange={(e) => setRef(e.target.value)}
                />
              </div>
            )}
            {log && (
              <pre className="max-h-[240px] overflow-auto rounded-md border border-border bg-bg-secondary p-2.5 font-mono text-fs-xs">
                {log}
              </pre>
            )}
          </div>
        </div>
        <DialogFooter>
          <Button variant="elevated" onClick={onClose} disabled={busy}>
            {log ? text("Close", "关闭") : t("sidebar.cancel")}
          </Button>
          <Button onClick={submit} disabled={busy || !spec.trim()}>
            {busy ? text("Installing...", "安装中...") : text("Install", "安装")}
          </Button>
        </DialogFooter>
      </DialogContent>
    </Dialog>
  );
}
