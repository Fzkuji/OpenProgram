"use client";

import { Download, ImageDown, Play } from "lucide-react";
import { PreviewToolbar, ToolbarButton, ToolbarSeparator, ToolbarSpacer } from "../toolbar/preview-toolbar";
import { fileName } from "@/lib/files/prose-file-paths";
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
    <span className="inline-flex shrink-0 items-center gap-0.5">
      <ToolbarButton icon={Play} label={text("Run its scripts", "运行图里的脚本")}
        tip={sandboxed ? text("Back to the still image", "回到静态图片") : text("Run its scripts in an isolated sandbox", "在隔离沙箱里运行图里的脚本")}
        pressed={sandboxed} onClick={() => setSandboxed((value) => !value)} />
      <ToolbarButton icon={ImageDown} label={text("Export PNG", "导出 PNG")} disabled={exporting}
        onClick={() => {
          setExporting(true);
          void exportSvgToPng(svgSource, path).catch(() => undefined).finally(() => setExporting(false));
        }} />
    </span>
  ) : null;

  if (!sandboxed || !svgSource) {
    return <ImagePreview sourceUrl={sourceUrl} path={path} extraToolbar={sandboxToggle} hideDownload={hideDownload} />;
  }

  return (
    <div className="flex h-full min-h-0 flex-col">
      <PreviewToolbar label={text("SVG sandbox controls", "SVG 沙箱控制")}>
        {sandboxToggle}
        <ToolbarSeparator />
        <span className={previewStyles.meta}>
          {text("Running in isolated sandbox (no app access)", "运行在隔离沙箱中（无权访问应用数据）")}
        </span>
        <ToolbarSpacer />
        {!hideDownload ? <ToolbarButton icon={Download} label={text("Download original", "下载原文件")} href={sourceUrl} download={fileName(path)} /> : null}
      </PreviewToolbar>
      <div className="min-h-0 flex-1 overflow-auto p-4">
        <iframe
          key={svgSource}
          ref={iframeRef}
          title={path}
          src="/visual-frame"
          sandbox="allow-scripts"
          referrerPolicy="no-referrer"
          className="h-full min-h-80 w-full rounded-md border border-(--border-light) bg-(--bg-primary)"
        />
      </div>
    </div>
  );
}

export default SvgPreview;
