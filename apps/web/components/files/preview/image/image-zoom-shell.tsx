"use client";

import { useRef, useState, type ReactNode } from "react";
import { useTranslation } from "@/lib/i18n";
import previewStyles from "../preview.module.css";

export type ImageBgMode = "auto" | "grid" | "light" | "dark";
const BG_CYCLE: ImageBgMode[] = ["auto", "grid", "light", "dark"];

export interface ImageZoomState {
  fit: boolean;
  scale: number;
  rotation: number;
}

/** Shared zoom, pan, rotate, and background-surface shell for raster, SVG,
 *  Mermaid, and layered image previews. Keeps Fit mode as the resting layout. */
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

  const zoomTo = (next: number) => {
    setFit(false);
    setScale(Math.max(0.25, Math.min(8, Math.round(next * 100) / 100)));
  };

  const stepZoom = (delta: number) => {
    const base = fit ? 1 : scale;
    zoomTo(base + delta);
  };

  const rotateNext = () => setRotation((value) => (value + 90) % 360);
  const cycleBg = () => setBgMode((cur) => BG_CYCLE[(BG_CYCLE.indexOf(cur) + 1) % BG_CYCLE.length]);

  const bgLabel =
    bgMode === "auto" ? text("Grid", "透明底")
      : bgMode === "grid" ? text("Bg: Grid", "背景：棋盘格")
        : bgMode === "light" ? text("Bg: Light", "背景：浅色")
          : text("Bg: Dark", "背景：深色");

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
      <div
        className={previewStyles.subtoolbar}
        role="toolbar"
        aria-label={text("Image preview controls", "图片预览控制")}
      >
        <div className="inline-flex shrink-0 items-center gap-0.5">
          <button
            type="button"
            aria-label={text("Zoom out", "缩小")}
            onClick={() => stepZoom(-0.25)}
          >
            −
          </button>
          <button
            type="button"
            aria-label={fit ? text("Actual size (100%)", "原始尺寸 (100%)") : text("Fit to window", "适应窗口")}
            data-tip={fit ? text("Click for 100%", "点击切换到 100%") : text("Click to fit", "点击适应窗口")}
            onClick={() => {
              if (fit) zoomTo(1);
              else setFit(true);
            }}
          >
            {fit ? text("Fit", "适应") : `${Math.round(scale * 100)}%`}
          </button>
          <button
            type="button"
            aria-label={text("Zoom in", "放大")}
            onClick={() => stepZoom(0.25)}
          >
            +
          </button>
        </div>
        <span className={previewStyles.sep} aria-hidden="true" />
        <button
          type="button"
          aria-pressed={rotation !== 0}
          aria-label={text("Rotate 90 degrees", "顺时针旋转 90°")}
          data-tip={text("Rotate 90° (R)", "顺时针旋转 90° (R)")}
          onClick={rotateNext}
        >
          {rotation ? `${rotation}°` : text("Rotate", "旋转")}
        </button>
        <button
          type="button"
          aria-pressed={bgMode !== "auto"}
          data-tip={text("Cycle canvas background", "切换画布背景（棋盘格/浅色/深色）")}
          onClick={cycleBg}
        >
          {bgLabel}
        </button>
        {extraToolbar ? (
          <>
            <span className={previewStyles.sep} aria-hidden="true" />
            {extraToolbar}
          </>
        ) : null}
        <span className="flex-1" />
        {meta ? <span className={previewStyles.meta}>{meta}</span> : null}
        {downloadUrl ? (
          <a href={downloadUrl} download={downloadName}>
            {text("Download original", "下载原文件")}
          </a>
        ) : null}
      </div>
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
          const viewport = viewportRef.current;
          const drag = dragRef.current;
          if (!viewport || !drag) return;
          viewport.scrollLeft = drag.left - (event.clientX - drag.x);
          viewport.scrollTop = drag.top - (event.clientY - drag.y);
        }}
        onPointerUp={(event) => {
          const viewport = viewportRef.current;
          dragRef.current = null;
          if (viewport?.hasPointerCapture(event.pointerId)) viewport.releasePointerCapture(event.pointerId);
        }}
        onPointerCancel={() => {
          dragRef.current = null;
        }}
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
