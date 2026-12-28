"use client";

import { useCallback, useEffect, useMemo, useRef, useState } from "react";
import { applicationRequest } from "@/lib/net/applications";
import { refreshApplications, useApplicationList } from "@/lib/net/application-list";
import { useChanged } from "@/lib/net/ws/changes";
import { useApplicationLauncher } from "@/components/applications/use-application-launcher";

import { useTranslation } from "@/lib/i18n";
import { showToast } from "@/lib/format-utils/toast";
import { useSessionStore } from "@/lib/session-store";
import { useSimpleView } from "@/lib/interface-view/store";
import { newSession } from "@/lib/runtime-bridge/session/conversations";
import { useCenterTabs } from "@/lib/tabs/center-tabs-store";
import styles from "./pages.module.css";
import { Launchpad, type LaunchItem } from "./launchpad/launchpad";
import { artFor, toneFor } from "@/components/applications/application-icon";
import { BUILTIN_TABS, applicationTitle } from "@/components/applications/application-rows";
import { embedAvailable } from "@/lib/desktop/embedded-window/embedded-window";

export function NewTabPage() {
  const { text, locale } = useTranslation();
  const simple = useSimpleView();
  const openBuiltinTab = useCenterTabs((state) => state.openBuiltinTab);
  const openRunTab = useCenterTabs((state) => state.openRunTab);
  const openWindowTab = useCenterTabs((state) => state.openWindowTab);
  const currentSessionId = useSessionStore((state) => state.currentSessionId);

  // The last list paints at once; this page only refreshes it.
  const { applications, builtin } = useApplicationList();
  const [error, setError] = useState("");
  const { launch, dialog } = useApplicationLauncher();
  const launchRef = useRef(launch);
  launchRef.current = launch;
  const refresh = useCallback(() => refreshApplications()
    .then(() => setError(""))
    .catch(reason => setError(String(reason.message ?? reason))), []);
  useEffect(() => {
    void refresh();
    window.addEventListener("focus", refresh);
    return () => { window.removeEventListener("focus", refresh); };
  }, [refresh]);
  // An application installed, switched or removed anywhere (another window, the CLI).
  useChanged("applications", refresh);

  const items = useMemo<LaunchItem[]>(() => [
    { id: "builtin:files", title: text("Files", "文件"), art: "files", open: () => openBuiltinTab("files") },
    {
      id: "builtin:chat", title: text("New chat", "新建对话"), art: "chat",
      open: () => {
        const draftId = useCenterTabs.getState().claimDraftSessionTab();
        newSession(draftId);
      },
    },
    { id: "builtin:browser", title: text("Browser", "浏览器"), art: "browser", open: () => openBuiltinTab("browser") },
    ...(simple ? [] : [{ id: "builtin:terminal", title: text("Terminal", "终端"), art: "terminal" as const, open: () => openBuiltinTab("terminal") }]),
    {
      id: "builtin:run",
      title: text("Run graph", "运行图"),
      art: "analysis" as const,
      open: () => {
        const target = currentSessionId || useSessionStore.getState().activeChatKey;
        if (!target || target.startsWith("local_")) {
          showToast(text("Open a chat first to inspect its run graph", "请先打开一个对话以查看其运行图"), { tone: "warn" });
          return;
        }
        openRunTab(target);
      },
    },
    // Another application's window, in a tab (desktop App only).
    ...(embedAvailable() ? [{ id: "builtin:window", title: text("App window", "应用窗口"), art: "window" as const, open: openWindowTab }] : []),
    // Built-in applications with a window of their own (the browser is above).
    ...builtin.filter(application => application.enabled && application.id !== "browser" && BUILTIN_TABS[application.id])
      .map((application): LaunchItem => ({
        id: `builtin:${application.id}`,
        title: applicationTitle(application, locale === "zh") || application.id,
        art: artFor(application.icon),
        tone: toneFor(application.icon, application.id),
        open: () => openBuiltinTab(BUILTIN_TABS[application.id]!),
      })),
    ...applications.filter(application => application.enabled && !application.hidden).map((application): LaunchItem => ({
      id: `app:${application.id}`,
      title: applicationTitle(application, locale === "zh"),
      art: artFor(application.icon),
      tone: toneFor(application.icon, application.id),
      open: () => void launchRef.current(application),
      // Taking an application off the Launchpad is the "Show in new tab"
      // switch on the Applications page, so it can be brought back there.
      remove: () => void applicationRequest(`/api/applications/${encodeURIComponent(application.id)}`, "PATCH", { hidden: true })
        .then(() => refreshApplications({ fresh: true }))
        .catch(reason => setError(String(reason.message ?? reason))),
    })),
  ], [applications, builtin, currentSessionId, openBuiltinTab, openRunTab, openWindowTab, text, locale, simple]);

  return (
    <div className={styles.ntp}>
      <Launchpad items={items} />
      {dialog}
      {error && <p role="alert" className={styles.ntpError}>{error}</p>}
    </div>
  );
}
