"use client";
import { useCallback, useEffect, useMemo, useState } from "react";
import { useRouter } from "next/navigation";
import {
  DropdownMenu,
  DropdownMenuContent,
  DropdownMenuItem,
  DropdownMenuSeparator,
  DropdownMenuTrigger,
} from "@/components/ui/dropdown-menu";
import { MoreHorizontal, Pin } from "lucide-react";
import { applicationRequest, type ApplicationDefinition } from "@/lib/net/applications";
import { refreshApplications, useApplicationList } from "@/lib/net/application-list";
import { sharedRead } from "@/lib/net/shared-get";
import { useFunctions } from "@/lib/abilities/functions-store";
import { appPinKey, setProgramsMetaCache, togglePinnedKey } from "@/lib/abilities/pinned-items";
import type { FunctionsMeta } from "@/lib/types";
import { useTranslation } from "@/lib/i18n";
import { useCenterTabs } from "@/lib/tabs/center-tabs-store";
import { Button } from "@/components/ui/button";
import { HoverTip } from "@/components/ui/tooltip";
import { Switch } from "@/components/ui/switch";
import { SearchInput } from "@/components/ui/search-input";
import { ConfirmDialog } from "@/components/ui/confirm-dialog";
import { Dialog, DialogContent, DialogDescription, DialogFooter, DialogHeader, DialogTitle } from "@/components/ui/dialog";
import { MenuIcon, MenuRow } from "@/components/ui/menu/menu-parts";
import {
  ITEM_DESC, ITEM_TITLE, ITEM_TWO_LINE, MENU_ITEM_STATES, MENU_PANEL, MENU_SEPARATOR, itemCls,
} from "@/components/ui/menu/menu-styles";
import { BoxesIcon, FolderOpenIcon, PlusIcon, RefreshCwIcon, SearchIcon } from "@/components/animated-icons";
import {
  MANAGE_HEADER_SEARCH,
  ManageEmptyState,
  ManagePage,
  ManagePageHeader,
  ManageSubnav,
  managePageStyles as shared,
} from "@/components/ui/manage-page";
import { retryDelay } from "@/lib/abilities/kept-read";
import { useFolderPicker } from "@/components/ui/folder-picker";
import { requestProgramSelection } from "@/components/programs/programs-selection";
import { ApplicationIcon } from "./application-icon";
import { useApplicationLauncher } from "./use-application-launcher";
import { ExportDialog, exportable } from "./export-dialog";
import { applicationRows, type ApplicationFilter, type ApplicationRow } from "./application-rows";
import { LIVE_CONTROL_APPLICATION } from "@/lib/live-control/live-control-application";
import { useLiveControlStore } from "@/lib/live-control/live-control-store";
import { useLiveControlAvailable } from "@/lib/live-control/use-live-control-bar";
import styles from "./applications-page.module.css";
import { Input } from "@/components/ui/input";
import { Checkbox } from "@/components/ui/checkbox";

const menuItem = itemCls(false) + " " + MENU_ITEM_STATES;
const dangerItem = itemCls(false, true) + " " + MENU_ITEM_STATES;

export function ApplicationsPage() {
  const { text, locale } = useTranslation();
  const router = useRouter();
  const launcher = useApplicationLauncher(() => router.push("/chat"));
  const { pickFolder, folderPickerDialog } = useFolderPicker();
  const { applications: listed, builtin, loaded } = useApplicationList();
  const favorites = useFunctions((state) => state.meta.favorites || []);
  const [filter, setFilter] = useState<ApplicationFilter>("all");
  const [query, setQuery] = useState("");
  const [installing, setInstalling] = useState(false);
  const [directory, setDirectory] = useState("");
  const [replace, setReplace] = useState(false);
  const [trust, setTrust] = useState(false);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState("");
  const [installError, setInstallError] = useState("");
  const [notice, setNotice] = useState("");
  const [uninstalling, setUninstalling] = useState<ApplicationRow | null>(null);
  const [exporting, setExporting] = useState<ApplicationRow | null>(null);
  const refresh = useCallback(() => refreshApplications({ fresh: true }), []);
  // The kept list (localStorage) draws at once and is read again behind it;
  // a failed read keeps it and is tried again quietly.
  useEffect(() => {
    let stopped = false;
    let retry: ReturnType<typeof setTimeout> | undefined;
    const read = (attempt: number) => {
      refreshApplications().catch((reason) => {
        if (stopped) return;
        console.warn("[applications] list read failed; trying again", reason);
        retry = setTimeout(() => read(attempt + 1), retryDelay(attempt));
      });
    };
    read(0);
    return () => { stopped = true; clearTimeout(retry); };
  }, []);
  useEffect(() => {
    let stopped = false;
    const before = useFunctions.getState().meta;
    void sharedRead("/api/programs/meta", () => applicationRequest<FunctionsMeta>("/api/programs/meta"))
      .then((loadedMeta) => {
        if (stopped || !loadedMeta || typeof loadedMeta !== "object") return;
        if (useFunctions.getState().meta !== before) return;
        setProgramsMetaCache(loadedMeta);
      })
      .catch(() => undefined);
    return () => { stopped = true; };
  }, []);

  const rows = useMemo(() => applicationRows(listed, builtin, locale === "zh"), [listed, builtin, locale]);
  const builtinCount = useMemo(() => rows.filter(row => row.builtin).length, [rows]);
  const installedCount = rows.length - builtinCount;
  const shown = useMemo(() => {
    const needle = query.trim().toLowerCase();
    return rows.filter((row) => {
      if (filter !== "all" && (filter === "builtin") !== row.builtin) return false;
      if (!needle) return true;
      return [row.title, row.id, row.description, row.source]
        .some((value) => value.toLowerCase().includes(needle));
    });
  }, [rows, filter, query]);
  const enabledCount = rows.filter(row => row.enabled).length;

  async function change(action: () => Promise<unknown>, message: string) {
    if (busy) return false;
    setBusy(true); setError(""); setNotice("");
    try { await action(); await refresh(); setNotice(message); return true; }
    catch (reason) { setError(reason instanceof Error ? reason.message : String(reason)); return false; }
    finally { setBusy(false); }
  }
  async function chooseDirectory() {
    setInstallError("");
    try { const selected = await pickFolder(); if (selected) { setDirectory(selected); setReplace(false); setTrust(false); } }
    catch (reason) { setInstallError(reason instanceof Error ? reason.message : String(reason)); }
  }
  function openInstall(source = "") {
    setDirectory(source); setReplace(Boolean(source)); setTrust(false); setInstallError(""); setInstalling(true);
  }
  function closeInstall() {
    if (busy) return;
    setInstalling(false);
    setInstallError("");
  }
  async function submitInstall() {
    if (busy) return;
    setBusy(true); setInstallError(""); setNotice("");
    try {
      await applicationRequest("/api/applications/install", "POST", { path: directory.trim(), replace, trust });
      await refresh();
      setNotice(text("Application installed", "应用已安装"));
      setInstalling(false);
    } catch (reason) {
      setInstallError(reason instanceof Error ? reason.message : String(reason));
    } finally {
      setBusy(false);
    }
  }
  const update = (row: ApplicationRow, patch: Partial<Pick<ApplicationDefinition, "enabled" | "hidden">>) => void change(
    () => applicationRequest(`/api/applications/${encodeURIComponent(row.id)}`, "PATCH", patch),
    text("Application settings saved", "应用设置已保存"),
  );
  const liveControlAvailable = useLiveControlAvailable();
  function canOpenRow(row: ApplicationRow) {
    return Boolean(row.definition || row.builtinTab || (row.id === LIVE_CONTROL_APPLICATION && liveControlAvailable));
  }
  function open(row: ApplicationRow) {
    if (row.id === LIVE_CONTROL_APPLICATION && liveControlAvailable) {
      void useLiveControlStore.getState().start();
      router.push("/chat");
      return;
    }
    if (row.definition) void launcher.launch(row.definition);
    else if (row.builtinTab) { useCenterTabs.getState().openBuiltinTab(row.builtinTab); router.push("/chat"); }
  }
  function showInAbilities(row: ApplicationRow) {
    requestProgramSelection(row.builtin ? { name: row.id } : { applicationId: row.id });
    router.push("/programs");
  }

  return <ManagePage>
    <ManagePageHeader
      title={text("Applications", "应用")}
      toolbar={(
        <SearchInput
          className={MANAGE_HEADER_SEARCH}
          value={query}
          onChange={setQuery}
          placeholder={text("Search applications…", "搜索应用…")}
          aria-label={text("Search applications", "搜索应用")}
        />
      )}
      actions={[
        { label: text("Refresh", "刷新"), onClick: () => void change(refresh, ""), icon: RefreshCwIcon, iconOnly: true, disabled: busy },
      ]}
    />
    <ManageSubnav
      tabs={[
        { id: "all", label: text("All", "全部"), count: loaded ? rows.length : undefined },
        { id: "builtin", label: text("Built in", "内置"), count: loaded ? builtinCount : undefined },
        { id: "installed", label: text("Installed", "已安装"), count: loaded ? installedCount : undefined },
      ]}
      activeTab={filter}
      onTabChange={id => setFilter(id as ApplicationFilter)}
      summary={loaded && rows.length > 0 ? text(`${enabledCount} of ${rows.length} enabled`, `${enabledCount}/${rows.length} 个已启用`) : undefined}
      action={{
        label: text("Install…", "安装…"),
        onClick: () => openInstall(),
        icon: PlusIcon,
        primary: true,
        disabled: busy,
      }}
      ariaLabel={text("Show applications", "显示的应用")}
      panelId="applications-panel"
    />
    {error && <div role="alert" className={shared.errorBar}>{error}</div>}
    {notice && <div role="status" className={styles.notice}>{notice}</div>}
    <div
      id="applications-panel"
      role="tabpanel"
      aria-labelledby={`applications-panel-tab-${filter}`}
      className={shared.body}
    >
      <div className="flex flex-col gap-[24px] w-full">
        {launcher.dialog}{folderPickerDialog}
        {/* Nothing until the first list arrives: an empty state then would be untrue. */}
        {!loaded ? null : shown.length === 0 ? (
          query.trim() ? (
            <ManageEmptyState
              compact
              icon={<SearchIcon size={20} />}
              title={text("No matching applications", "没有匹配的应用")}
              description={text("Try a different search.", "换个关键词试试。")}
            />
          ) : (
            <ManageEmptyState
              compact
              icon={<BoxesIcon size={20} />}
              title={filter === "installed" ? text("No applications installed", "尚未安装应用") : text("No applications", "没有应用")}
              description={text("Install one from a local folder with Install…. Tools are managed in Abilities.", "可通过“安装…”从本地文件夹安装。工具在能力页管理。")}
            />
          )
        ) : (
          <section className="flex flex-col" aria-label={text("Applications", "应用")}>
            {shown.map(row => {
              const pinKey = appPinKey(row.id);
              const pinned = favorites.includes(pinKey);
              const canPin = Boolean(row.definition || row.builtinTab) && (row.enabled || pinned);
              return <div className={styles.application} data-disabled={row.enabled ? undefined : ""} key={row.key} role="group" aria-label={row.title}>
              <span className={styles.appIcon}><ApplicationIcon icon={row.icon} id={row.id} size={44} /></span>
              <div className={styles.appMain}>
                <div className={`${styles.appTitle} flex items-baseline gap-[8px] min-w-0`}>
                  <h3>{row.title}</h3>
                  <span className={styles.appMeta}>{[
                    row.builtin ? text("built in", "内置") : row.version,
                    row.scope === "project" ? text("Per project", "按项目") : text("Global", "全局"),
                  ].filter(Boolean).join(" · ")}</span>
                </div>
                {row.description && <p className={styles.description}>{row.description}</p>}
              </div>
              <div className={`${styles.appActions} flex items-center gap-[10px] flex-none`}>
                {canOpenRow(row) && <Button variant="elevated" disabled={busy || !row.enabled} onClick={() => open(row)}>{text("Open", "打开")}</Button>}
                {canPin ? (
                  <Button
                    type="button"
                    variant="ghost"
                    size="icon-xs"
                    aria-pressed={pinned}
                    aria-label={pinned ? text(`Unpin ${row.title} from sidebar`, `从侧栏取消固定${row.title}`) : text(`Pin ${row.title} to sidebar`, `将${row.title}固定到侧栏`)}
                    data-tip={pinned ? text("Unpin from sidebar", "从侧栏取消固定") : text("Pin to sidebar", "固定到侧栏")}
                    className={pinned ? "text-primary" : "text-text-muted"}
                    onClick={() => void togglePinnedKey(pinKey)}
                  >
                    <Pin size={14} fill={pinned ? "currentColor" : "none"} aria-hidden />
                  </Button>
                ) : (
                  <span className="inline-block size-(--ui-button-h-xs) shrink-0" aria-hidden="true" />
                )}
                <Switch checked={row.enabled} disabled={busy} aria-label={text(`Enable ${row.title}`, `启用${row.title}`)} onCheckedChange={checked => update(row, { enabled: checked })} />
                <DropdownMenu>
                  <DropdownMenuTrigger asChild>
                    <Button variant="ghost" size="icon-xs" aria-label={text(`More for ${row.title}`, `${row.title} 的更多操作`)}><MoreHorizontal aria-hidden /></Button>
                  </DropdownMenuTrigger>
                  <DropdownMenuContent side="bottom" align="end" sideOffset={4} className={MENU_PANEL + " min-w-[220px] max-w-[300px]"}>
                    {canPin && <DropdownMenuItem className={menuItem} onSelect={() => void togglePinnedKey(pinKey)}>
                      <MenuRow glyph="pin" label={pinned ? text("Unpin from sidebar", "从侧栏取消固定") : text("Pin to sidebar", "固定到侧栏")} />
                    </DropdownMenuItem>}
                    <DropdownMenuItem className={menuItem} onSelect={() => showInAbilities(row)}>
                      <MenuRow glyph="layers" label={text("Show in Abilities", "在能力中显示")} />
                    </DropdownMenuItem>
                    {row.definition && <DropdownMenuItem className={menuItem} disabled={busy} onSelect={() => update(row, { hidden: !row.definition?.hidden })}>
                      <MenuRow glyph={row.definition.hidden ? "eye" : "eye-closed"} label={row.definition.hidden ? text("Show in new tab", "在新标签页显示") : text("Hide from new tab", "从新标签页隐藏")} />
                    </DropdownMenuItem>}
                    {exportable(row) && <DropdownMenuItem className={menuItem} disabled={busy} onSelect={() => setExporting(row)}>
                      <MenuRow glyph="export" label={text("Install as desktop app…", "安装为桌面应用…")} />
                    </DropdownMenuItem>}
                    {!row.builtin && row.source && <DropdownMenuItem className={menuItem + " " + ITEM_TWO_LINE} disabled={busy} onSelect={() => { openInstall(row.source); setNotice(text("Review the source, then install to update.", "请审查来源，然后安装以完成更新。")); }}>
                      <MenuIcon glyph="refresh" className="mt-0.5 self-start" />
                      <span className="min-w-0 flex-1 text-left">
                        <span className={ITEM_TITLE}>{text("Update from source", "从来源更新")}</span>
                        <HoverTip label={row.source}>
                          <span className={ITEM_DESC + " block truncate"}>{row.source}</span>
                        </HoverTip>
                      </span>
                    </DropdownMenuItem>}
                    {!row.builtin && <>
                      <DropdownMenuSeparator className={MENU_SEPARATOR} />
                      <DropdownMenuItem className={dangerItem} disabled={busy} onSelect={() => setUninstalling(row)}>
                        <MenuRow glyph="trash-bin-minimalistic" danger label={text("Uninstall", "卸载")} />
                      </DropdownMenuItem>
                    </>}
                  </DropdownMenuContent>
                </DropdownMenu>
              </div>
            </div>;
            })}
          </section>
        )}
      </div>
    </div>

    <Dialog open={installing} onOpenChange={next => { if (!next) closeInstall(); }}>
      <DialogContent className="sm:max-w-[520px]">
        <form className="grid gap-[10px]" onSubmit={event => { event.preventDefault(); void submitInstall(); }}>
          <DialogHeader>
            <DialogTitle>{text("Install from a folder", "从文件夹安装")}</DialogTitle>
            <DialogDescription>{text("Applications have their own interface and saved data. Enabled applications appear on the new tab page.", "应用拥有自己的界面和数据。已启用的应用会显示在新标签页。")}</DialogDescription>
          </DialogHeader>
          <label className={styles.fieldLabel} htmlFor="application-directory">{text("Application directory", "应用目录")}</label>
          <div className={`${styles.directory} flex gap-[8px]`}>
            <Input id="application-directory" className="flex-1 max-[760px]:flex-none" value={directory} onChange={event => { setDirectory(event.target.value); setTrust(false); if (installError) setInstallError(""); }} placeholder={text("Local directory containing application.json", "包含 application.json 的本地目录")} required disabled={busy} />
            <Button type="button" variant="elevated" disabled={busy} onClick={() => void chooseDirectory()}>
              <FolderOpenIcon size={16} aria-hidden />{text("Browse", "浏览")}
            </Button>
          </div>
          <div className={`${styles.checks} grid gap-[6px] mt-[2px]`}>
            <label><Checkbox checked={replace} onCheckedChange={value => setReplace(value === true)} disabled={busy} />{text("Replace the installed version from this source", "替换此来源的已安装版本")}</label>
            <label><Checkbox checked={trust} onCheckedChange={value => setTrust(value === true)} disabled={busy} />{text("I reviewed and trust this application's Python code to run locally", "我已审查并信任此应用的 Python 代码在本机运行")}</label>
          </div>
          {installError && <p role="alert" className={styles.dialogError}>{installError}</p>}
          <DialogFooter>
            <Button type="button" variant="elevated" disabled={busy} onClick={closeInstall}>{text("Cancel", "取消")}</Button>
            <Button type="submit" disabled={busy || !directory.trim()}>{busy ? text("Working…", "处理中…") : text("Install application", "安装应用")}</Button>
          </DialogFooter>
        </form>
      </DialogContent>
    </Dialog>

    <ExportDialog row={exporting} onClose={() => setExporting(null)} pickFolder={pickFolder} />

    {uninstalling && <ConfirmDialog
      destructive
      title={text(`Uninstall ${uninstalling.title}?`, `卸载${uninstalling.title}？`)}
      description={text("Its menu entry and running operations go; its saved data is kept, and installing it again restores it.", "菜单入口和运行中的操作会移除；已保存的数据保留，重新安装即可恢复。")}
      confirmLabel={text("Uninstall", "卸载")}
      onCancel={() => setUninstalling(null)}
      onConfirm={() => {
        const row = uninstalling;
        setUninstalling(null);
        void change(() => applicationRequest(`/api/applications/${encodeURIComponent(row.id)}`, "DELETE"), text("Application uninstalled; saved data retained", "应用已卸载，已保存的数据保留"));
      }}
    />}
  </ManagePage>;
}
