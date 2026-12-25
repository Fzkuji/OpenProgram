"use client";

import { Code, ImageDown, Workflow } from "lucide-react";
import { PreviewToolbar, ToolbarButton, ToolbarChoice, ToolbarSpacer } from "./toolbar/preview-toolbar";
import { useEffect, useState } from "react";
import { useTranslation } from "@/lib/i18n";
import { renderMermaidSource } from "@/lib/chat/markdown/mermaid";
import { exportSvgToPng } from "@/lib/documents/svg-export";
import { ImagePreview } from "./image/image-preview";
import previewStyles from "./preview.module.css";

function ensureSvgPixelSize(svg: string): string {
  const withXmlns = /\bxmlns\s*=/i.test(svg)
    ? svg
    : svg.replace(/<svg\b/i, '<svg xmlns="http://www.w3.org/2000/svg"');
  const openTag = /<svg\b([^>]*)>/i.exec(withXmlns);
  if (!openTag) return withXmlns;
  const attrs = openTag[1] ?? "";
  const viewBoxMatch = /\bviewBox\s*=\s*["']([^"']+)["']/i.exec(attrs);
  const parts = viewBoxMatch?.[1]?.trim().split(/[\s,]+/).map(Number);
  if (!parts || parts.length !== 4 || parts.some((n) => !Number.isFinite(n)) || parts[2] <= 0 || parts[3] <= 0) {
    return withXmlns;
  }
  const pxW = String(Math.ceil(parts[2]));
  const pxH = String(Math.ceil(parts[3]));
  const widthAttr = /\bwidth\s*=\s*["']([^"']+)["']/i.exec(attrs);
  const heightAttr = /\bheight\s*=\s*["']([^"']+)["']/i.exec(attrs);
  let nextAttrs = attrs;
  if (!widthAttr) nextAttrs += ` width="${pxW}"`;
  else if (widthAttr[1].trim().endsWith("%")) nextAttrs = nextAttrs.replace(widthAttr[0], `width="${pxW}"`);
  if (!heightAttr) nextAttrs += ` height="${pxH}"`;
  else if (heightAttr[1].trim().endsWith("%")) nextAttrs = nextAttrs.replace(heightAttr[0], `height="${pxH}"`);
  if (nextAttrs === attrs) return withXmlns;
  return withXmlns.slice(0, openTag.index) + `<svg${nextAttrs}>` + withXmlns.slice(openTag.index + openTag[0].length);
}

/** Rendered preview for standalone `.mmd` / `.mermaid` diagram files, reusing
 *  the app's Mermaid theme setup and `ImagePreview` zoom/pan/rotate/background shell. */
export function MermaidPreview({
  source,
  path,
  hideDownload = false,
  inDocumentWindow = false,
  readOnly = false,
  fallback,
}: {
  source: string;
  path: string;
  hideDownload?: boolean;
  inDocumentWindow?: boolean;
  readOnly?: boolean;
  fallback: React.ReactNode;
}) {
  const { text } = useTranslation();
  const [result, setResult] = useState<{ source: string; svg: string | null } | null>(null);
  const [showSource, setShowSource] = useState(false);
  const [exporting, setExporting] = useState(false);
  const showSourceToggle = !(inDocumentWindow && !readOnly);

  useEffect(() => {
    let active = true;
    void renderMermaidSource(source)
      .then((svg) => {
        if (active) setResult({ source, svg });
      })
      .catch(() => {
        if (active) setResult({ source, svg: null });
      });
    return () => { active = false; };
  }, [source]);

  const ready = result?.source === source;
  const svg = ready ? result.svg : null;

  if (!ready) return null;

  if (!svg || showSource) {
    return (
      <div className="flex h-full min-h-0 flex-col">
        <PreviewToolbar label={text("Mermaid controls", "Mermaid 控制")}>
          {svg ? (
            <ToolbarChoice showLabels label={text("View", "视图")} value="source" onChange={(value) => setShowSource(value === "source")}
              options={[{ value: "diagram", label: text("Diagram", "图表"), icon: Workflow }, { value: "source", label: text("Source", "源码"), icon: Code }]} />
          ) : (
            <span role="alert" className={previewStyles.meta}>
              {text("Unable to parse Mermaid diagram; showing source.", "无法解析 Mermaid 图表，已显示源码。")}
            </span>
          )}
          <ToolbarSpacer />
          {/* one language: a product's name */}
          <span className={previewStyles.meta}>Mermaid</span>
        </PreviewToolbar>
        <div className="min-h-0 flex-1 overflow-auto">{fallback}</div>
      </div>
    );
  }

  const sizedSvg = ensureSvgPixelSize(svg);
  const svgUrl = `data:image/svg+xml;charset=utf-8,${encodeURIComponent(sizedSvg)}`;

  return (
    <ImagePreview
      sourceUrl={svgUrl}
      path={path}
      hideDownload={hideDownload}
      extraToolbar={
        <span className="inline-flex shrink-0 items-center gap-0.5">
          {showSourceToggle ? <ToolbarButton icon={Code} label={text("Source", "源码")} onClick={() => setShowSource(true)} /> : null}
          <ToolbarButton icon={ImageDown} label={text("Export PNG", "导出 PNG")} disabled={exporting}
            onClick={() => {
              setExporting(true);
              void exportSvgToPng(sizedSvg, path).catch(() => undefined).finally(() => setExporting(false));
            }} />
        </span>
      }
    />
  );
}

export default MermaidPreview;
