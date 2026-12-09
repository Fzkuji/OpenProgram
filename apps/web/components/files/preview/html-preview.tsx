"use client";

import { useEffect, useLayoutEffect, useRef, useState } from "react";
import { useTranslation } from "@/lib/i18n";
import { themeCss } from "@/lib/chat/markdown/visual-frames";
import previewStyles from "./preview.module.css";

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
      <div className={previewStyles.subtoolbar} role="toolbar" aria-label={text("Page preview controls", "网页预览控制")}>
        <button type="button" onClick={() => setReloadSeq((n) => n + 1)}>
          {text("Reload", "重新加载")}
        </button>
        <span className={previewStyles.sep} aria-hidden="true" />
        <div className="inline-flex shrink-0 items-center gap-0.5">
          <button type="button" aria-pressed={viewport === "full"} onClick={() => setViewport("full")}>
            {text("Full", "自适应")}
          </button>
          <button type="button" aria-pressed={viewport === "tablet"} onClick={() => setViewport("tablet")}>
            768px
          </button>
          <button type="button" aria-pressed={viewport === "mobile"} onClick={() => setViewport("mobile")}>
            390px
          </button>
        </div>
        <span className="flex-1" />
        {useDraftFrame ? (
          <span className={previewStyles.meta}>
            {text("Live draft sandbox", "实时草稿沙箱预览")}
          </span>
        ) : null}
      </div>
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
            frameWidth ? "shrink-0 rounded-md border border-(--border-subtle)" : "w-full flex-1"
          }`}
        />
      </div>
    </div>
  );
}

export default HtmlPreview;
