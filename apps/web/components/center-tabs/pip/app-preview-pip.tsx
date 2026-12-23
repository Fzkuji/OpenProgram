"use client";

import { useCallback, useRef, useState } from "react";
import { ExternalLink, X } from "lucide-react";

import { useTranslation } from "@/lib/i18n";
import { cn } from "@/lib/utils";
import { HoverTip, TipBody } from "@/components/ui/tooltip";
import { useCenterTabs } from "@/lib/tabs/center-tabs-store";
import { usePreviewController, usePreviewDock } from "./preview-controller";
import {
  followCurrentBranch,
  hideResourcePreview,
  selectResourcePreview,
} from "@/lib/chat/resources/session-resources";
import { nativeWindowFrameUrl, useNativeWindows, type NativeWindow } from "@/lib/browser/control/native-window-store";
import { embedAvailable } from "@/lib/desktop/embedded-window/embedded-window";
import { PIP_RESIZE_DIRS, type PipResizeDir, type WebTabPipRect } from "@/lib/browser/web-tab/web-tab-pip-store";
import { TerminalMirror } from "@/components/session-resources/terminal-resources";
import { ApplicationTabPane } from "@/components/center-tabs/pages/application-tab-pane";
import { LiveWindowView, type LiveWindowProblem } from "@/components/center-tabs/window/live-window-view";

import styles from "../browser/browser.module.css";
import {
  PIP_ACTIONS, PIP_CHROME, PIP_ICON, PIP_ICON_BUTTON, PIP_MODE, PIP_STAGE, PipFrame, PipMoreMenu, usePipGestures,
} from "./web-tab-pip";

/** Only an image fallback needs frame updates. A live window has its own stream. */
function WindowPicture({ owner }: { owner: Pick<NativeWindow, "sessionId" | "windowId" | "pid" | "appName"> }) {
  const frame = useNativeWindows(s => {
    const current = s.windows[owner.sessionId];
    return current?.windowId === owner.windowId && current.pid === owner.pid && current.appName === owner.appName
      ? nativeWindowFrameUrl(current) : null;
  });
  return frame
    ? <img key={frame} className={styles.webPipShot} style={{ display: "block" }} src={frame} alt="" />
    : <div className={cn(styles.webPipFallback, "text-fs-2xs text-text-muted")} />;
}

/** The chat preview of what the Agent uses besides web pages: another
 *  application's window, a terminal, or a built-in application. Same frame,
 *  place, gestures and header controls as the web page preview
 *  (web-tab-pip.tsx); only the inside differs. An app window shows its live
 *  picture and takes input where the platform allows (the screenshot the
 *  Agent last took where it cannot be seen live), a terminal takes typing,
 *  an application runs as it does in its tab. "Open in tab" shows the same
 *  thing in a tab of its own. */
export function AppPreviewPip() {
  const { text } = useTranslation();
  const { app, activeId, paneSet, kind, expanded } = usePreviewController();
  const { owner, sessionId, branchId, pref, target, appWindow, shownTerminal, application } = app;
  const live = kind === "app";
  const { dockSlot, dockedHere } = usePreviewDock(live, expanded, sessionId);
  const rootRef = useRef<HTMLDivElement>(null);
  const presentedRef = useRef<WebTabPipRect | null>(null);
  const [problem, setProblem] = useState<{ target: string; problem: LiveWindowProblem } | null>(null);
  const subject = JSON.stringify([sessionId, branchId, target, appWindow?.pid, appWindow?.appName, shownTerminal?.generation]);
  const { dragRef, onDragPointerDown, onDragPointerMove, onDragPointerUp, onDragPointerCancel } = usePipGestures({
    rootRef, presentedRef, live, expanded, dockedHere, subject,
  });
  const onProblem = useCallback((next: LiveWindowProblem) => setProblem({ target: subject, problem: next }), [subject]);

  if (!sessionId || !owner || !live || !target) return null;
  const title = appWindow ? appWindow.appName
    : application ? application.title || text("Application", "应用")
      : shownTerminal?.preset === "claude" ? "Claude Code" : text("Terminal", "终端");
  const kindLabel = appWindow ? text("Desktop app", "桌面应用")
    : application ? text("Application", "应用") : text("Terminal", "终端");
  const openLabel = text("Open in tab", "在标签页打开");
  const openHint = appWindow ? text("Show this window in a tab of its own", "在单独的标签页里显示这个窗口")
    : application ? text("Show this application in a tab of its own", "在单独的标签页里显示这个应用")
      : text("Show this terminal in a tab of its own", "在单独的标签页里显示这个终端");
  const hideLabel = text("Close preview", "关闭小窗");
  const hideHint = text("Hides the preview; the agent keeps working", "只隐藏小窗；Agent 继续工作");
  const resizeLabels: Record<PipResizeDir, string> = {
    n: text("Resize from top", "从顶部调整大小"),
    ne: text("Resize from top right", "从右上角调整大小"),
    e: text("Resize from right", "从右侧调整大小"),
    se: text("Resize from bottom right", "从右下角调整大小"),
    s: text("Resize from bottom", "从底部调整大小"),
    sw: text("Resize from bottom left", "从左下角调整大小"),
    w: text("Resize from left", "从左侧调整大小"),
    nw: text("Resize from top left", "从左上角调整大小"),
  };
  const pinned = pref?.mode === "manual";
  const toggleFollow = () => {
    if (pinned) followCurrentBranch(sessionId, branchId);
    else selectResourcePreview(sessionId, branchId, target);
  };
  const openInTab = () => {
    const store = useCenterTabs.getState();
    if (appWindow) store.openWindowTabFor({ id: appWindow.windowId, app: appWindow.appName, title: appWindow.windowTitle || appWindow.appName });
    else if (application) store.openApplicationTab(application.applicationId, application.instanceId, title, sessionId);
    else if (shownTerminal) store.openTerminalResourceTab(shownTerminal.terminal_id, title, sessionId);
  };
  const windowProblem = problem && problem.target === subject ? problem.problem : null;

  let body: React.ReactNode;
  if (shownTerminal) {
    body = <TerminalMirror key={`${shownTerminal.terminal_id}:${shownTerminal.generation}`} resource={shownTerminal} interactive />;
  } else if (application) {
    body = <div className="absolute inset-0"><ApplicationTabPane key={application.instanceId} instanceId={application.instanceId} /></div>;
  } else if (appWindow && embedAvailable() && !windowProblem) {
    body = <LiveWindowView key={subject} pid={appWindow.pid} windowId={appWindow.windowId} app={appWindow.appName}
      place={false} className="absolute inset-0" onProblem={onProblem} />;
  } else if (windowProblem?.kind === "closed" || windowProblem?.kind === "replaced") {
    body = <div className={cn(styles.webPipFallback, "text-fs-2xs text-text-muted")}>
      {text("This window was closed.", "这个窗口已经关闭了。")}
    </div>;
  } else {
    body = appWindow && <WindowPicture key={subject} owner={appWindow} />;
  }

  return (
    <PipFrame
      frameRef={rootRef}
      dragRef={dragRef}
      presentedRef={presentedRef}
      live={live}
      expanded={expanded}
      tabId={target}
      ownerTabId={owner.id}
      paneSet={paneSet}
      activeId={activeId}
      dockedHere={dockedHere}
      dockSlot={dockSlot}
      title={title}
      state="readonly"
      kind={appWindow ? "native-window" : application ? "application" : "terminal"}
    >
      <div
        className={PIP_CHROME}
        onPointerDown={(event) => onDragPointerDown("move", event)}
        onPointerMove={onDragPointerMove}
        onPointerUp={onDragPointerUp}
        onPointerCancel={onDragPointerCancel}
        onLostPointerCapture={onDragPointerCancel}
      >
        <span className={cn(styles.webPipTitle, "truncate text-fs-xs font-medium text-text-primary")}>{title}</span>
        {title !== kindLabel && (
          <small className={cn(PIP_MODE, "@max-[208px]/pip:hidden")}>{kindLabel}</small>
        )}
        <div className={PIP_ACTIONS} onPointerDown={(event) => event.stopPropagation()}>
          <HoverTip label={<TipBody title={openLabel} detail={openHint} />}>
            <button type="button" className={PIP_ICON_BUTTON} onClick={openInTab} aria-label={openLabel}>
              <ExternalLink size={14} className={PIP_ICON} aria-hidden="true" />
            </button>
          </HoverTip>
          <PipMoreMenu
            key={`${sessionId}:${branchId}`}
            showLabel={text("Show actions", "显示操作")}
            following={!pinned}
            onToggleFollow={toggleFollow}
          />
          <HoverTip label={<TipBody title={hideLabel} detail={hideHint} />}>
            <button
              type="button"
              className={cn(PIP_ICON_BUTTON, "-mr-1")}
              onClick={() => hideResourcePreview(sessionId, branchId)}
              aria-label={hideLabel}
            >
              <X size={14} className={PIP_ICON} aria-hidden="true" />
            </button>
          </HoverTip>
        </div>
      </div>
      <div className={cn("overflow-hidden relative flex-1 min-h-0 flex flex-col", PIP_STAGE)}>
        <div className={styles.webPipBody}>{body}</div>
      </div>
      {dockedHere ? null : PIP_RESIZE_DIRS.map((dir) => (
        <div
          key={dir}
          className={styles.webPipResize}
          data-dir={dir}
          data-pip-resize={dir}
          role="separator"
          aria-orientation={dir === "e" || dir === "w" ? "vertical" : "horizontal"}
          aria-label={resizeLabels[dir]}
          onPointerDown={(event) => onDragPointerDown("resize", event, dir)}
          onPointerMove={onDragPointerMove}
          onPointerUp={onDragPointerUp}
          onPointerCancel={onDragPointerCancel}
          onLostPointerCapture={onDragPointerCancel}
        />
      ))}
    </PipFrame>
  );
}
