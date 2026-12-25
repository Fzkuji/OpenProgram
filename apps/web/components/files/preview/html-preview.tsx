"use client";

import { useEffect, useLayoutEffect, useRef, useState } from "react";
import { useTranslation } from "@/lib/i18n";
import { themeCss } from "@/lib/chat/markdown/visual-frames";
import previewStyles from "./preview.module.css";
import { Monitor, RotateCw, Share, Smartphone, Tablet } from "lucide-react";
import { openShareDialog } from "@/lib/share/share-dialog-state";
import { PreviewToolbar, ToolbarButton, ToolbarChoice, ToolbarSeparator, ToolbarSpacer } from "./toolbar/preview-toolbar";

type ViewportPreset = "full" | "tablet" | "mobile";

function themeScheme(): "light" | "dark" {
  return getComputedStyle(document.documentElement).colorScheme.includes("dark") ? "dark" : "light";
}

/** Sandboxed HTML preview for any browser (works without the Electron shell).
 *  Saved files load via `/api/file-page` (`sandbox allow-scripts`, opaque origin);
 *  unsaved local drafts preview via `/visual-frame` postMessage without flashing
 *  or remounting the iframe on each keystroke. */
export function HtmlPreview({
  projectId,
  path,
  readOnly,
  sessionId,
  draftContent,
  hasLocalChanges,
}: {
  projectId: string;
  path: string;
  readOnly: boolean;
  sessionId?: string;
  draftContent?: string;
  hasLocalChanges?: boolean;
}) {
  const { text } = useTranslation();
  const iframeRef = useRef<HTMLIFrameElement>(null);
  const readyRef = useRef(false);
  const latestDraftRef = useRef(draftContent);
  useLayoutEffect(() => {
    latestDraftRef.current = draftContent;
  }, [draftContent]);
  const [viewport, setViewport] = useState<ViewportPreset>("full");
  const [reloadSeq, setReloadSeq] = useState(0);
  const useDraftFrame = Boolean(hasLocalChanges && draftContent !== undefined);
  const pageSrc = readOnly
    ? `/api/file-page?path=${encodeURIComponent(path)}${sessionId ? `&session_id=${encodeURIComponent(sessionId)}` : ""}`
    : `/api/file-page?project_id=${encodeURIComponent(projectId)}&path=${encodeURIComponent(path)}`;

  useEffect(() => {
    readyRef.current = false;
    if (!useDraftFrame) return;
    const onMessage = (event: MessageEvent) => {
      const iframe = iframeRef.current;
      if (!iframe || event.source !== iframe.contentWindow) return;
      const data = event.data as { opVisual?: number; type?: string } | null;
      if (!data || data.opVisual !== 1) return;
      if (data.type === "ready") {
        readyRef.current = true;
        if (latestDraftRef.current !== undefined) {
          iframe.contentWindow?.postMessage(
            { opVisual: 1, type: "render", html: latestDraftRef.current, css: themeCss(), scheme: themeScheme() },
            "*",
          );
        }
      }
    };
    window.addEventListener("message", onMessage);
    return () => window.removeEventListener("message", onMessage);
  }, [useDraftFrame, reloadSeq]);

  useEffect(() => {
    if (!useDraftFrame || draftContent === undefined || !readyRef.current) return;
    const timer = setTimeout(() => {
      iframeRef.current?.contentWindow?.postMessage(
        { opVisual: 1, type: "render", html: draftContent, css: themeCss(), scheme: themeScheme() },
        "*",
      );
    }, 150);
    return () => clearTimeout(timer);
  }, [useDraftFrame, draftContent]);

  const frameWidth = viewport === "mobile" ? 390 : viewport === "tablet" ? 768 : undefined;

  return (
    <div className={`${previewStyles.preview} flex h-full min-h-0 flex-col`}>
      <PreviewToolbar label={text("Page preview controls", "网页预览控制")}>
        <ToolbarButton icon={RotateCw} label={text("Reload", "重新加载")} onClick={() => setReloadSeq((n) => n + 1)} />
        <ToolbarSeparator />
        <ToolbarChoice label={text("Page width", "页面宽度")} value={viewport} onChange={setViewport}
          options={[
            { value: "full", label: text("Fit the pane", "自适应"), icon: Monitor },
            { value: "tablet", label: text("Tablet · 768px", "平板 · 768px"), icon: Tablet },
            { value: "mobile", label: text("Phone · 390px", "手机 · 390px"), icon: Smartphone },
          ]} />
        <ToolbarSpacer />
        <ToolbarButton icon={Share} label={text("Share by link", "用链接分享")}
          onClick={() => openShareDialog({ kind: "page", path, ...(readOnly ? { sessionId } : { projectId }) })} />
        {useDraftFrame ? <span className={previewStyles.meta}>{text("Live draft sandbox", "实时草稿沙箱预览")}</span> : null}
      </PreviewToolbar>
      <div className={`flex min-h-0 flex-1 overflow-auto ${frameWidth ? "justify-center bg-(--bg-secondary) p-3" : ""}`}>
        <iframe
          key={`${useDraftFrame ? "draft" : pageSrc}:${reloadSeq}`}
          ref={iframeRef}
          title={path}
          src={useDraftFrame ? "/visual-frame" : pageSrc}
          sandbox="allow-scripts"
          referrerPolicy="no-referrer"
          style={frameWidth ? { width: frameWidth, maxWidth: "100%" } : undefined}
          className={`h-full min-h-0 border-0 bg-(--bg-primary) ${
            frameWidth ? "shrink-0 rounded-md border border-(--border-light)" : "w-full flex-1"
          }`}
        />
      </div>
    </div>
  );
}

export default HtmlPreview;
