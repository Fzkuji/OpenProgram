"use client";

import { memo, useEffect, useMemo, useState } from "react";
import { AppWindow, Box, ExternalLink, FileText, Globe, LayoutDashboard, Monitor, PictureInPicture2, Server, TerminalSquare, X } from "lucide-react";
import { SectionHeader } from "@/components/sidebar/sessions/section-header";
import { applicationRows, type ApplicationRow } from "@/components/applications/application-rows";
import { ExportDialog, exportable } from "@/components/applications/export-dialog";
import { useFolderPicker } from "@/components/ui/folder-picker";
import { getApplicationList, useApplicationList, refreshApplications } from "@/lib/net/application-list";
import { useWebTabPip } from "@/lib/browser/web-tab/web-tab-pip-store";
import { useCenterTabs } from "@/lib/tabs/center-tabs-store";
import {
  existingResourceTabId,
  getPreviewPreference,
  groupSessionResources,
  hideResourcePreview,
  optimisticallyCloseBrowserResource,
  previewTabId,
  requestCloseBrowserResource,
  resourceDisplayTitle,
  resourceIsOperating,
  resourceSessionId,
  previewResource,
  recoverSessionResources,
  sessionResourceRows,
  terminalResourceRows,
  backgroundTerminalRows,
  useBrowserResourceStore,
  type SessionResource,
} from "@/lib/chat/resources/session-resources";
import { revealExistingWebTab } from "@/lib/browser/web-tab/web-page-management";
import { desktopBridge, retryRestoreWebTab } from "@/lib/desktop/desktop-bridge";
import { useSessionResources } from "@/lib/chat/resources/use-session-resources";
import { writeLocal } from "@/lib/storage/local-storage";
import { useTranslation } from "@/lib/i18n";
import { dateText } from "@/lib/i18n/format";
import { useTerminalResources } from "@/lib/desktop/terminal-resources";
import { BackgroundTerminalView, loadXterm, TerminalResourceView } from "./terminal-resources";
import { useManagedProcesses } from "@/lib/execution/use-managed-processes";
import { stopProcess } from "@/lib/net/execution/process-client";
import { ApplicationResourceView } from "./application-resource";
import { AddResourceMenu } from "./add-resource-menu";
import { pinnedResourceUrl } from "@/lib/chat/resources/pinned-resources";
import { jsonFetch } from "@/lib/net/fetch-client";
import { useResourceSelection } from "@/lib/framework/resource-selection";
import { pruneWebResourceThumbnails, refreshWebResourceThumbnail, useWebResourceThumbnails, watchWebResourceThumbnails } from "@/lib/browser/web-tab/web-resource-thumbnails";
import styles from "./session-resources.module.css";
import { Button } from "@/components/ui/button";
import { DelayedLoading } from "@/components/ui/delayed-skeleton";
import { MotionDrawer } from "@/components/ui/disclosure-motion";
import { HoverTip } from "@/components/ui/tooltip";
import { SidebarNotice } from "@/components/right-sidebar/sidebar-notice";
import { useRailPanelActivity } from "@/components/right-sidebar/use-deferred-rail-active";
import type { CenterTab } from "@/lib/tabs/center-tabs-store";
import type { TerminalResource } from "@/lib/desktop/terminal-resources";
import type { WebResourceThumbnail } from "@/lib/browser/web-tab/web-resource-thumbnails";

const NO_TABS: CenterTab[] = [];
const NO_TERMINALS: Record<string, TerminalResource> = {};
const NO_SHOTS: Record<string, WebResourceThumbnail> = {};

function retryRecoverablePage(row: SessionResource, tabs: { id: string }[]): void {
  if (row.status !== "unknown" && row.status !== "restore_failed") return;
  if (row.kind !== "web" && row.source !== "browser") return;
  const tabId = existingResourceTabId(row, tabs);
  if (!tabId) return;
  const bridge = desktopBridge();
  if (!bridge) return;
  void retryRestoreWebTab(bridge, tabId).catch(() => undefined);
}

/** `active` is false while the panel is mounted but not shown (the right
 *  panel collapsed, or the window hidden): the list keeps what it shows,
 *  and nothing in it polls, streams or takes pictures until it is shown
 *  again. When dormant with no open inline resource viewer, the list unmounts
 *  its live store subscriptions (`useSessionResources`, `useCenterTabs`,
 *  `useTerminalResources`, etc.) after the close fade settles so hidden tabs
 *  cause zero re-renders. */
export const SessionResourcesPanel = memo(function SessionResourcesPanel({
  sessionId: scope,
  active = true,
}: {
  sessionId?: string | null;
  active?: boolean;
}) {
  const { live, keepRendered } = useRailPanelActivity(active);
  const [hasSelectedViewer, setHasSelectedViewer] = useState(false);
  const mounted = keepRendered || hasSelectedViewer;
  const fallbackSessionId = useCenterTabs((s) =>
    scope !== undefined || !mounted
      ? null
      : resourceSessionId(s.tabs.find((tab) => tab.id === s.activeId)),
  );
  const sessionId = scope !== undefined ? scope : fallbackSessionId;
  if (!mounted) return <section className={styles.panel} />;
  return (
    <SessionResourceList
      key={sessionId || "no-session"}
      sessionId={sessionId}
      active={live}
      keepRendered={keepRendered}
      onSelectedChange={setHasSelectedViewer}
    />
  );
});

function ownerTabIdFor(sessionId: string | null): string | null {
  if (!sessionId) return null;
  const tab = useCenterTabs.getState().tabs.find(item => item.kind === "session" && item.sessionId === sessionId);
  return tab?.id || null;
}

function bindPreview(sessionId: string, row: SessionResource | undefined, hidden: boolean) {
  const ownerTabId = ownerTabIdFor(sessionId);
  const tabId = previewTabId(row);
  if (hidden || !tabId || !ownerTabId) {
    if (hidden) useWebTabPip.getState().hide();
    return;
  }
  useWebTabPip.getState().show(tabId, ownerTabId);
}

function previewInConversation(sessionId: string, row: SessionResource) {
  const ownerTabId = ownerTabIdFor(sessionId);
  const tabs = useCenterTabs.getState();
  const active = tabs.tabs.find(item => item.id === tabs.activeId);
  if (ownerTabId && active?.kind === "web") tabs.setActive(ownerTabId);
  bindPreview(sessionId, row, false);
}

const DEFAULT_GROUPS = ["web", "application", "terminal"];

function SessionResourceList({
  sessionId,
  active,
  keepRendered,
  onSelectedChange,
}: {
  sessionId: string | null;
  active: boolean;
  keepRendered: boolean;
  onSelectedChange?: (hasSelected: boolean) => void;
}) {
  const { text } = useTranslation();
  const tabs = useCenterTabs((s) => (keepRendered ? s.tabs : NO_TABS));
  const backend = useSessionResources(keepRendered ? sessionId : null);
  useBrowserResourceStore((s) => (keepRendered ? s.ingestClock : 0));
  const terminals = useTerminalResources((s) => (keepRendered ? s.rows : NO_TERMINALS));
  const collapseKey = `openprogram.resource-groups:${sessionId || "no-session"}`;
  const [collapsed, setCollapsed] = useState<Record<string, boolean>>(() => {
    try {
      const value = JSON.parse(localStorage.getItem(collapseKey) || "{}");
      return value && typeof value === "object" && !Array.isArray(value) ? value : {};
    } catch { return {}; }
  });
  const [selected, setSelected] = useState<SessionResource | null>(null);
  useEffect(() => {
    onSelectedChange?.(selected !== null);
  }, [selected, onSelectedChange]);
  useEffect(() => () => { onSelectedChange?.(false); }, [onSelectedChange]);
  const [, render] = useState(0);
  const viewingProcess = selected?.source === "process" ? selected.sourceId : null;
  const programs = useManagedProcesses(active && !!sessionId, sessionId, viewingProcess);
  // The list holds what is going now: the one being viewed stays after it ended.
  const viewed = programs.detail?.process;
  const endedTerminal = viewed && !programs.items.some(item => item.id === viewed.id) ? viewed : null;
  const rows = useMemo(() => {
    if (!keepRendered) return [];
    return sessionResourceRows(tabs, [...backend.rows, ...terminalResourceRows(Object.values(terminals), sessionId),
      ...backgroundTerminalRows(endedTerminal ? [...programs.items, endedTerminal] : programs.items, sessionId, viewingProcess)], sessionId);
  }, [keepRendered, tabs, backend.rows, terminals, sessionId, endedTerminal, programs.items, viewingProcess]);
  // A terminal listed here may be opened next: its code is fetched now, so it draws at once.
  const listsTerminal = active && rows.some(row => row.source === "terminal" || row.source === "process");
  useEffect(() => { if (listsTerminal) void loadXterm().catch(() => undefined); }, [listsTerminal]);
  const selectView = (row: SessionResource) => {
    if (!sessionId) return;
    hideResourcePreview(sessionId, backend.currentBranchId);
    useWebTabPip.getState().hide();
    setSelected(row);
  };
  const requested = useResourceSelection((s) => (keepRendered ? s.id : null));
  const requestRevision = useResourceSelection((s) => (keepRendered ? s.revision : 0));
  useEffect(() => {
    if (!keepRendered) return;
    if (!requested) { setSelected(null); return; }
    const row = rows.find(item => item.id === requested);
    if (row?.source === "browser" || row?.source === "web") {
      setSelected(null);
      if (sessionId) previewInConversation(sessionId, row);
    } else if (row) selectView(row);
    // An explicit command selects the current descriptor once, never a replacement.
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [requested, requestRevision, keepRendered]);
  const names: Record<string, string> = {
    application: text("Application", "应用"), terminal: text("Terminal", "终端"), web: text("Webpage", "网页"),
    desktop: text("Desktop", "桌面"), machine: text("Device", "设备"),
    workbench: text("Workbench", "工作台"), file: text("File", "文件"),
  };
  const viewedBranch = backend.currentBranchId;
  const pref = keepRendered && sessionId ? getPreviewPreference(sessionId, viewedBranch) : null;
  // A group, header included, is listed only when it has something in it.
  const loaded = backend.loaded;
  const groups = useMemo(() => {
    if (!keepRendered) return [];
    return groupSessionResources(rows, viewedBranch, sessionId ? DEFAULT_GROUPS : []).filter(group => group.rows.length > 0).map(group => ({
      ...group, title: names[group.key] || text("Other resources", "其他资源"),
    }));
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [keepRendered, rows, viewedBranch, sessionId, text]);
  const icons = { terminal: TerminalSquare, web: Globe, desktop: Monitor, machine: Server, workbench: LayoutDashboard, file: FileText };
  const thumbnails = useWebResourceThumbnails((s) => (keepRendered ? s.shots : NO_SHOTS));
  // A web row shows its page as it was after the Agent's last operation:
  // a settled operation takes a new picture, one still in flight keeps the
  // previous picture (or takes a first one).
  const thumbnailWork = useMemo(() => {
    if (!active) return [];
    return groups.flatMap(group => group.rows).flatMap(row => {
      const tabId = previewTabId(row);
      if (!tabId || !tabs.some(item => item.id === tabId)) return [];
      // A page still being restored has nothing to show yet; its status
      // change is part of the key, so the picture is taken once it opens.
      if (["restoring", "unknown", "restore_failed"].includes(row.status)) return [];
      const operation = row.lastOperation;
      const operationId = operation && operation.phase !== "dispatched" ? operation.id : thumbnails[tabId]?.operationId ?? null;
      return [[tabId, operationId, row.status] as const];
    });
  }, [active, groups, tabs, thumbnails]);
  const thumbnailKey = thumbnailWork.map(([tabId, operationId, status]) => `${tabId}:${operationId}:${status}`).join("|");
  useEffect(() => {
    if (!active) return;
    const take = () => { for (const [tabId, operationId] of thumbnailWork) refreshWebResourceThumbnail(tabId, operationId); };
    // A page that finishes loading is pictured at once (the watch); an
    // operation is pictured after a short paint delay. Nothing is pictured
    // again on a timer: the row changes (conversation.resources) when the
    // Agent operates the page, and that takes the next picture.
    const stop = watchWebResourceThumbnails(new Map(thumbnailWork.map(([tabId, operationId]) => [tabId, operationId])));
    const timer = window.setTimeout(take, 150);
    return () => { stop(); window.clearTimeout(timer); };
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [thumbnailKey, active]);
  // Showing a page (its preview or its tab) means it is loaded: picture it now.
  const pipTabId = useWebTabPip((s) => (active ? s.tabId : null));
  const activeTabId = useCenterTabs((s) => (active ? s.activeId : null));
  useEffect(() => {
    if (!active) return;
    const shown = thumbnailWork.filter(([tabId]) => tabId === pipTabId || tabId === activeTabId);
    if (!shown.length) return;
    const timer = window.setTimeout(() => {
      for (const [tabId, operationId] of shown) refreshWebResourceThumbnail(tabId, operationId);
    }, 120);
    return () => window.clearTimeout(timer);
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [pipTabId, activeTabId, active]);
  useEffect(() => {
    if (!active) return;
    pruneWebResourceThumbnails(new Set(tabs.map(item => item.id)));
  }, [active, tabs]);
  const [exportingApp, setExportingApp] = useState<ApplicationRow | null>(null);
  const { pickFolder, folderPickerDialog } = useFolderPicker();
  const { locale } = useTranslation();
  const hasApplicationRow = rows.some(row => row.source === "application" && Boolean(row.applicationId));
  const appList = useApplicationList(hasApplicationRow);
  const listedApps = appList?.applications, builtinApps = appList?.builtin;
  const exportableApps = useMemo(() => {
    const map = new Map<string, ApplicationRow>();
    if (!hasApplicationRow) return map;
    const listed = Array.isArray(listedApps) ? listedApps : [];
    const builtin = Array.isArray(builtinApps) ? builtinApps : [];
    for (const appRow of applicationRows(listed, builtin, locale === "zh")) {
      if (exportable(appRow)) map.set(appRow.id, appRow);
    }
    return map;
  }, [hasApplicationRow, listedApps, builtinApps, locale]);
  const installApplicationById = async (applicationId: string) => {
    const cached = exportableApps.get(applicationId);
    if (cached) {
      setExportingApp(cached);
      return;
    }
    try {
      const listed = await refreshApplications({ fresh: true });
      const builtin = getApplicationList().builtin;
      const match = applicationRows(Array.isArray(listed) ? listed : [], Array.isArray(builtin) ? builtin : [], locale === "zh")
        .find(item => item.id === applicationId);
      if (match && exportable(match)) setExportingApp(match);
    } catch {
      /* server unreachable */
    }
  };
  const statusName = (row: SessionResource) => {
    const pageRow = row.kind === "web" || row.source === "browser" || row.source === "web";
    if (pageRow && row.status === "restoring") return text("Restoring page…", "正在恢复网页…");
    if (pageRow && row.status === "restore_failed") return text("Could not restore page", "网页恢复失败");
    return ({
      open: text("Open", "已打开"), idle: text("Idle", "空闲"), in_use: text("In use", "使用中"),
      attached: text("Attached", "已关联"), running: text("Running", "运行中"),
      starting: text("Starting", "启动中"), stopping: text("Stopping", "停止中"),
      exited: text("Exited", "已退出"), closed: text("Closed", "已关闭"), released: text("Released", "已释放"),
      stopped: text("Stopped", "已停止"), failed: text("Failed", "失败"),
      unknown: text("Reconnect", "需要重新连接"),
    } as Record<string, string>)[row.status] || row.status;
  };

  if (!sessionId) {
    return (
      <section aria-label={text("Session resources", "对话资源")} className="flex h-full flex-col">
        <SidebarNotice>{text("Open a conversation to see its resources.", "打开一个对话以查看其资源。")}</SidebarNotice>
      </section>
    );
  }

  return <section className={styles.panel} aria-label={text("Session resources", "对话资源")}>
    {loaded && groups.length > 0 && <div className="-mb-1 flex justify-end pt-1"><AddResourceMenu sessionId={sessionId} /></div>}
    <div className={`${styles.list} flex-1 overflow-y-auto min-h-0`}>
      {!loaded && (
        <DelayedLoading
          loading
          delayMs={180}
          rows={3}
          compact
          className="px-2 pt-1"
          label={text("Loading resources…", "正在加载资源…")}
        />
      )}
      {loaded && groups.length === 0 && <AddResourceMenu sessionId={sessionId} variant="empty" />}
      {groups.map(group => {
        const open = loaded && collapsed[group.key] !== true;
        const toggleGroup = () => {
          if (!loaded) return;
          if (collapsed[group.key] === open) return;
          const next = { ...collapsed, [group.key]: open };
          setCollapsed(next);
          writeLocal(collapseKey, JSON.stringify(next));
        };
        return <div key={group.key} className={`group/sec ${styles.groupBlock} min-w-0`}
          data-resource-group={group.key}>
        <SectionHeader
          name={group.title}
          className={styles.sectionHeader}
          collapsible
          collapsed={!open}
          onToggle={toggleGroup}
          actions={loaded ? <span className="flex items-center gap-[8px]">
            <small className={styles.groupCount}>{group.rows.length}</small>
          </span> : undefined}
        />
        <MotionDrawer open={open}>
        {group.rows.map(row => {
          const Icon = icons[row.kind as keyof typeof icons] || Box;
          const tab = previewTabId(row) ? tabs.find(item => item.id === previewTabId(row)) : undefined;
          const operating = resourceIsOperating(row);
          const title = resourceDisplayTitle(row, tab);
          const thumbnail = tab ? thumbnails[tab.id] : undefined;
          const subtitle = row.source === "pinned" ? row.target : [
            row.source === "process" ? text("Background terminal", "后台终端") : names[row.kind] || row.kind,
            operating ? text("Operating", "操作中") : statusName(row),
            row.agentName === "main" ? text("Main agent", "主 Agent") : row.agentName,
            thumbnail && text(`Snapshot ${dateText(text, thumbnail.at, "time")}`, `快照 ${dateText(text, thumbnail.at, "time")}`),
          ].filter(Boolean).join(" · ");
          return <div key={row.id} className={styles.row} data-resource-kind={row.kind}
            data-active={pref?.targetId === row.id && !pref.hidden}>
            <HoverTip label={row.target} disabled={!row.target}>
              <button type="button" className={styles.page} data-resource-target={row.target}
                aria-pressed={pref?.targetId === row.id && !pref.hidden}
                onClick={() => {
                  if (!sessionId) return;
                  if (row.source === "pinned") {
                    if (row.projectId) useCenterTabs.getState().openFileTab(row.projectId, row.target);
                  } else if (row.kind === "web" || row.source === "browser") {
                    setSelected(null);
                    previewResource(sessionId, viewedBranch, row.id);
                    bindPreview(sessionId, row, false);
                    retryRecoverablePage(row, tabs);
                    render(value => value + 1);
                  } else selectView(row);
                }}>{thumbnail
                  ? <img className={styles.thumbnail} src={thumbnail.url} alt="" aria-hidden="true" />
                  : tab
                    // A web row without a picture yet keeps the picture's place,
                    // so every row's title starts at the same x.
                    ? <span className={styles.thumbnailSlot} aria-hidden="true"><Icon size={16} /></span>
                    : <Icon size={16} aria-hidden="true" />}<span><strong>{title}</strong>
                <small>{subtitle}</small></span></button>
            </HoverTip>
            {operating && <span className={styles.dot} aria-hidden="true" />}
            {row.source === "application" && row.applicationId && (exportableApps.has(row.applicationId) || !appList?.loaded) && (
              <HoverTip label={text("Install as Desktop App", "安装为桌面应用")}>
                <Button
                  type="button"
                  variant="ghost"
                  size="icon-xs"
                  aria-label={`${text("Install as Desktop App", "安装为桌面应用")}: ${title}`}
                  onClick={() => void installApplicationById(row.applicationId!)}
                >
                  <AppWindow size={14} aria-hidden="true" />
                </Button>
              </HoverTip>
            )}
            {row.source === "pinned" && sessionId && (
              <HoverTip label={text("Remove from Resources (the file stays)", "从资源中移除（文件保留）")}>
                <Button type="button" variant="ghost" size="icon-xs"
                  aria-label={`${text("Remove from Resources", "从资源中移除")}: ${title}`}
                  onClick={() => {
                    void jsonFetch(pinnedResourceUrl(sessionId, row.sourceId), { method: "DELETE" })
                      .then(() => recoverSessionResources(sessionId)).catch(() => undefined);
                  }}><X size={14} /></Button>
              </HoverTip>
            )}
            {tab && (
              <HoverTip label={text("Preview in conversation", "在对话中预览")}>
                <Button type="button" variant="ghost" size="icon-xs"
                  aria-label={`${text("Preview in conversation", "在对话中预览")}: ${title}`}
                  onClick={() => {
                    if (!sessionId) return;
                    setSelected(null);
                    previewResource(sessionId, viewedBranch, row.id);
                    previewInConversation(sessionId, row);
                    retryRecoverablePage(row, tabs);
                    render(value => value + 1);
                  }}><PictureInPicture2 size={14} aria-hidden="true" /></Button>
              </HoverTip>
            )}
            {tab && (
              <HoverTip label={text("Open in tab", "在标签中打开")}>
                <Button type="button" variant="ghost" size="icon-xs"
                  aria-label={`${text("Open in tab", "在标签中打开")}: ${title}`}
                  onClick={() => {
                    const tabId = existingResourceTabId(row, tabs);
                    if (tabId) revealExistingWebTab(tabId, useCenterTabs.getState());
                    retryRecoverablePage(row, tabs);
                    if (!tabId) render(value => value + 1);
                  }}><ExternalLink size={14} aria-hidden="true" /></Button>
              </HoverTip>
            )}
            {(tab || row.resourceId) && (
              <HoverTip label={text("Close webpage", "关闭网页")}>
                <Button type="button" variant="ghost" size="icon-xs" aria-label={`${text("Close webpage", "关闭网页")}: ${title}`}
                  onClick={() => {
                    const resourceId = row.resourceId || row.sourceId;
                    optimisticallyCloseBrowserResource(resourceId, row.generation || 0);
                    if (tab) useCenterTabs.getState().closeTab(tab.id);
                    const conversationSessionId = row.conversationSessionId || sessionId;
                    if (conversationSessionId && row.resourceId) {
                      void requestCloseBrowserResource({ conversationSessionId, resourceId: row.resourceId })
                        .then(() => render(value => value + 1));
                    }
                    if (pref?.targetId === row.id) {
                      hideResourcePreview(sessionId!, viewedBranch);
                      useWebTabPip.getState().hide();
                    }
                    render(value => value + 1);
                  }}><X size={14} /></Button>
              </HoverTip>
            )}
          </div>;
        })}
        </MotionDrawer>
      </div>;
      })}

    </div>
    {selected?.source === "terminal" && sessionId && terminals[selected.sourceId]?.generation === selected.terminalGeneration
      && terminals[selected.sourceId]?.session_ids.includes(sessionId) &&
      <TerminalResourceView key={`${selected.sourceId}:${terminals[selected.sourceId].generation}`}
        resource={terminals[selected.sourceId]} sessionId={sessionId} active={active} onHide={() => setSelected(null)} />}
    {selected?.source === "application" && selected.applicationInstanceId
      && rows.some(row => row.id === selected.id && row.applicationDigest === selected.applicationDigest)
      && <ApplicationResourceView
        resource={selected}
        exportableRow={selected.applicationId
          ? (exportableApps.get(selected.applicationId) ?? (appList?.loaded ? null : undefined))
          : null}
        onInstall={setExportingApp}
        onHide={() => setSelected(null)}
      />}
    {selected?.source === "process" && programs.detail?.process.id === selected.sourceId &&
      <BackgroundTerminalView key={selected.sourceId} process={programs.detail.process} output={programs.detail.output}
        onHide={() => setSelected(null)}
        onStop={() => { void stopProcess(selected.sourceId, sessionId).finally(() => { void programs.refresh(); }); }} />}
    {selected && !["terminal", "application", "process"].includes(selected.source) && <div className={styles.detail}>
      <Button type="button" variant="ghost" size="icon-xs" className="float-right" aria-label={text("Close resource details", "关闭资源详情")} onClick={() => setSelected(null)}><X size={14} /></Button>
      <strong>{selected.title}</strong><p>{names[selected.kind] || selected.kind} · {statusName(rows.find(row => row.id === selected.id) || selected)}</p>
      <p>{selected.target}</p>
    </div>}
    <ExportDialog row={exportingApp} onClose={() => setExportingApp(null)} pickFolder={pickFolder} />
    {folderPickerDialog}
  </section>;
}
