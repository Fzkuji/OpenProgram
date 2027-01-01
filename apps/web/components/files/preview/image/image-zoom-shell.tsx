"use client";

import { useEffect, useRef, useState, type ReactNode } from "react";
import { useTranslation } from "@/lib/i18n";
import previewStyles from "../preview.module.css";
import { Download, Grid2x2, RotateCw } from "lucide-react";
import { MoreMenu, PreviewToolbar, ToolbarButton, ToolbarSeparator, ToolbarSpacer, ZoomMenu } from "../toolbar/preview-toolbar";

export type ImageBgMode = "auto" | "grid" | "light" | "dark";

export interface ImageZoomState {
  fit: boolean;
  scale: number;
  rotation: number;
}

/** Shared zoom, pan, rotate, and background-surface shell for raster, SVG,
 *  Mermaid, and layered image previews. Keeps Fit mode as the resting layout
 *  and rAF-coalesces high-frequency pointer pan updates for locked 120Hz. */
export function ImageZoomShell({
  meta,
  downloadUrl,
  downloadName,
  extraToolbar,
  children,
}: {
  meta?: string;
  downloadUrl?: string;
  downloadName?: string;
  extraToolbar?: ReactNode;
  children: (zoom: ImageZoomState) => ReactNode;
}) {
  const { text } = useTranslation();
  const [fit, setFit] = useState(true);
  const [scale, setScale] = useState(1);
  const [rotation, setRotation] = useState(0);
  const [bgMode, setBgMode] = useState<ImageBgMode>("auto");
  const viewportRef = useRef<HTMLDivElement>(null);
  const dragRef = useRef<{ x: number; y: number; left: number; top: number } | null>(null);
  const pendingPanRef = useRef<{ left: number; top: number } | null>(null);
  const panRafRef = useRef<number>(0);

  useEffect(() => () => {
    if (panRafRef.current) {
      cancelAnimationFrame(panRafRef.current);
      panRafRef.current = 0;
    }
  }, []);

  const flushPan = () => {
    panRafRef.current = 0;
    const viewport = viewportRef.current;
    const pending = pendingPanRef.current;
    pendingPanRef.current = null;
    if (!viewport || !pending) return;
    viewport.scrollLeft = pending.left;
    viewport.scrollTop = pending.top;
  };

  const stopPan = (pointerId?: number) => {
    const viewport = viewportRef.current;
    dragRef.current = null;
    if (panRafRef.current) {
      cancelAnimationFrame(panRafRef.current);
      flushPan();
    } else {
      pendingPanRef.current = null;
    }
    if (pointerId !== undefined && viewport?.hasPointerCapture(pointerId)) {
      viewport.releasePointerCapture(pointerId);
    }
  };

  const zoomTo = (next: number) => {
    setFit(false);
    setScale(Math.max(0.25, Math.min(8, Math.round(next * 100) / 100)));
  };

  const stepZoom = (delta: number) => {
    const base = fit ? 1 : scale;
    zoomTo(base + delta);
  };

  const rotateNext = () => setRotation((value) => (value + 90) % 360);

  const bgStyle =
    bgMode === "grid"
      ? {
          backgroundImage:
            "repeating-conic-gradient(var(--bg-secondary) 0 25%, var(--bg-tertiary) 0 50%)",
          backgroundSize: "16px 16px",
        }
      : bgMode === "light"
        ? { backgroundColor: "var(--document-paper)" }
        : bgMode === "dark"
          ? { backgroundColor: "color-mix(in srgb, var(--bg-primary) 12%, black)" }
          : undefined;

  return (
    <div className="flex h-full min-h-0 flex-col">
      <PreviewToolbar label={text("Image preview controls", "图片预览控制")}>
        <ZoomMenu percent={Math.round(scale * 100)} readout={fit ? text("Fit", "适应") : undefined}
          onStep={(direction) => stepZoom(direction * 0.25)}
          onPick={(value) => { if (value === "fit") setFit(true); else zoomTo(Number(value)); }}
          choices={[
            { value: "fit", label: text("Fit to window", "适应窗口"), checked: fit },
            ...[25, 50, 100, 200, 400].map((value, index) => ({ value: String(value / 100), label: `${value}%`, separated: index === 0, checked: !fit && Math.round(scale * 100) === value })),
          ]} />
        <ToolbarSeparator />
        <ToolbarButton icon={RotateCw} label={rotation ? text(`Rotate 90° · now ${rotation}°`, `顺时针旋转 90° · 当前 ${rotation}°`) : text("Rotate 90°", "顺时针旋转 90°")}
          pressed={rotation !== 0} keys="R" onClick={rotateNext} />
        {extraToolbar ? <><ToolbarSeparator />{extraToolbar}</> : null}
        <ToolbarSpacer />
        {meta ? <span className={previewStyles.meta}>{meta}</span> : null}
        <MoreMenu items={[
          { key: "bg-auto", label: text("Background: as the image", "背景：跟随图片"), icon: Grid2x2, checked: bgMode === "auto", onSelect: () => setBgMode("auto") },
          { key: "bg-grid", label: text("Background: grid", "背景：棋盘格"), checked: bgMode === "grid", onSelect: () => setBgMode("grid") },
          { key: "bg-light", label: text("Background: light", "背景：浅色"), checked: bgMode === "light", onSelect: () => setBgMode("light") },
          { key: "bg-dark", label: text("Background: dark", "背景：深色"), checked: bgMode === "dark", onSelect: () => setBgMode("dark") },
          downloadUrl ? { key: "download", label: text("Download original", "下载原文件"), icon: Download, href: downloadUrl, download: downloadName, separated: true } : null,
        ]} />
      </PreviewToolbar>
      <div
        ref={viewportRef}
        tabIndex={0}
        className={`relative flex min-h-0 flex-1 justify-center overflow-auto p-4 outline-none ${fit ? "items-center" : "items-start"}`}
        style={{
          cursor: !fit ? "grab" : undefined,
          ...bgStyle,
        }}
        onKeyDown={(event) => {
          const target = event.target as HTMLElement | null;
          if (target && (target.tagName === "INPUT" || target.tagName === "TEXTAREA" || target.isContentEditable)) return;
          if (event.key === "+" || event.key === "=") { event.preventDefault(); stepZoom(0.25); }
          else if (event.key === "-" || event.key === "_") { event.preventDefault(); stepZoom(-0.25); }
          else if (event.key === "0") { event.preventDefault(); setFit(true); }
          else if (event.key === "1") { event.preventDefault(); zoomTo(1); }
          else if (event.key.toLowerCase() === "r") { event.preventDefault(); rotateNext(); }
        }}
        onWheel={(event) => {
          if (!event.ctrlKey && !event.metaKey) return;
          event.preventDefault();
          stepZoom(event.deltaY < 0 ? 0.2 : -0.2);
        }}
        onDoubleClick={() => {
          if (fit) zoomTo(1);
          else setFit(true);
        }}
        onPointerDown={(event) => {
          const viewport = viewportRef.current;
          if (fit || !viewport || event.button !== 0) return;
          dragRef.current = {
            x: event.clientX,
            y: event.clientY,
            left: viewport.scrollLeft,
            top: viewport.scrollTop,
          };
          viewport.setPointerCapture(event.pointerId);
        }}
        onPointerMove={(event) => {
          const drag = dragRef.current;
          if (!drag) return;
          pendingPanRef.current = {
            left: drag.left - (event.clientX - drag.x),
            top: drag.top - (event.clientY - drag.y),
          };
          if (!panRafRef.current) {
            panRafRef.current = requestAnimationFrame(flushPan);
          }
        }}
        onPointerUp={(event) => stopPan(event.pointerId)}
        onPointerCancel={() => stopPan()}
      >
        <div
          className={fit ? "flex h-full w-full items-center justify-center" : undefined}
          style={rotation ? { transform: `rotate(${rotation}deg)`, transformOrigin: "center center" } : undefined}
        >
          {children({ fit, scale, rotation })}
        </div>
      </div>
    </div>
  );
}
