"use client";

import { useEffect, useRef, useState } from "react";
import { useTranslation } from "@/lib/i18n";
import { themeCss } from "@/lib/chat/markdown/visual-frames";
import { exportSvgToPng } from "@/lib/documents/svg-export";
import { ImagePreview } from "./image-preview";
import previewStyles from "../preview.module.css";

function themeScheme(): "light" | "dark" {
  return getComputedStyle(document.documentElement).colorScheme.includes("dark") ? "dark" : "light";
}

/** SVG preview: defaults to safe <img> zoom/pan rendering, with an optional
 *  isolated `/visual-frame` sandbox toggle for inspecting scripted/interactive SVGs. */
export function SvgPreview({
  sourceUrl,
  path,
  svgSource,
  hideDownload = false,
}: {
  sourceUrl: string;
  path: string;
  svgSource?: string;
  hideDownload?: boolean;
}) {
  const { text } = useTranslation();
  const [sandboxed, setSandboxed] = useState(false);
  const [exporting, setExporting] = useState(false);
  const iframeRef = useRef<HTMLIFrameElement>(null);

  useEffect(() => {
    if (!sandboxed || !svgSource) return;
    const onMessage = (event: MessageEvent) => {
      const iframe = iframeRef.current;
      if (!iframe || event.source !== iframe.contentWindow) return;
      const data = event.data as { opVisual?: number; type?: string } | null;
      if (!data || data.opVisual !== 1) return;
      if (data.type === "ready") {
        iframe.contentWindow?.postMessage(
          { opVisual: 1, type: "render", html: svgSource, css: themeCss(), scheme: themeScheme() },
          "*",
        );
      }
    };
    window.addEventListener("message", onMessage);
    return () => window.removeEventListener("message", onMessage);
  }, [sandboxed, svgSource]);

  const sandboxToggle = svgSource ? (
    <div className="inline-flex shrink-0 items-center gap-0.5">
      <button
        type="button"
        aria-pressed={sandboxed}
        onClick={() => setSandboxed((value) => !value)}
      >
        {sandboxed ? text("Static image", "静态图片") : text("Interactive sandbox", "交互沙箱")}
      </button>
      <button
        type="button"
        disabled={exporting}
        onClick={() => {
          setExporting(true);
          void exportSvgToPng(svgSource, path).catch(() => undefined).finally(() => setExporting(false));
        }}
      >
        {text("Export PNG", "导出 PNG")}
      </button>
    </div>
  ) : null;

  if (!sandboxed || !svgSource) {
    return <ImagePreview sourceUrl={sourceUrl} path={path} extraToolbar={sandboxToggle} hideDownload={hideDownload} />;
  }

  return (
    <div className="flex h-full min-h-0 flex-col">
      <div
        className={previewStyles.subtoolbar}
        role="toolbar"
        aria-label={text("SVG sandbox controls", "SVG 沙箱控制")}
      >
        {sandboxToggle}
        <span className={previewStyles.meta}>
          {text("Running in isolated sandbox (no app access)", "运行在隔离沙箱中（无权访问应用数据）")}
        </span>
        <span className="flex-1" />
        {!hideDownload ? (
          <a href={sourceUrl} download={path.split("/").pop()}>
            {text("Download original", "下载原文件")}
          </a>
        ) : null}
      </div>
      <div className="min-h-0 flex-1 overflow-auto p-4">
        <iframe
          key={svgSource}
          ref={iframeRef}
          title={path}
          src="/visual-frame"
          sandbox="allow-scripts"
          referrerPolicy="no-referrer"
          className="h-full min-h-80 w-full rounded-md border border-(--border-subtle) bg-(--bg-primary)"
        />
      </div>
    </div>
  );
}

export default SvgPreview;
