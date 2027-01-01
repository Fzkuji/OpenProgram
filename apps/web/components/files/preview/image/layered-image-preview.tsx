"use client";

import { PageStepper } from "../toolbar/preview-toolbar";
import { fileName } from "@/lib/files/prose-file-paths";
import { useEffect, useRef, useState } from "react";
import { useTranslation } from "@/lib/i18n";

import { PreviewReadError, readPreviewBytes } from "@/lib/documents/read-preview-bytes";
import { isPermanent, retryDelay } from "@/lib/abilities/kept-read";
import { ImageZoomShell } from "./image-zoom-shell";

const MAX_PIXELS = 16_000_000;

type UtifModule = {
  decode: (value: ArrayBuffer) => Array<Record<string, unknown>>;
  decodeImage: (value: ArrayBuffer, ifd: Record<string, unknown>) => void;
  toRGBA8: (ifd: Record<string, unknown>) => ArrayLike<number>;
};

type TiffSession = {
  kind: "tiff";
  buffer: ArrayBuffer;
  utif: UtifModule;
  ifds: Array<Record<string, unknown>>;
};

type PreviewData = {
  width: number;
  height: number;
  pixels: Uint8ClampedArray;
  layers: string[];
  pageCount: number;
  tiff?: TiffSession;
};

function errorCode(code: "UNSUPPORTED_IMAGE" | "IMAGE_RESOURCE_LIMIT" | "CORRUPT_IMAGE") {
  return code;
}

function imagePixels(value: unknown, width: number, height: number): Uint8ClampedArray {
  const candidate = value && typeof value === "object" && "data" in value ? (value as { data: unknown }).data : value;
  if (!candidate || typeof (candidate as { length?: unknown }).length !== "number") throw new Error(errorCode("CORRUPT_IMAGE"));
  const pixels = new Uint8ClampedArray(candidate as ArrayLike<number>);
  if (pixels.length !== width * height * 4) throw new Error(errorCode("CORRUPT_IMAGE"));
  return pixels;
}

function psdHeader(buffer: ArrayBuffer) {
  const bytes = new Uint8Array(buffer);
  if (bytes.length < 26 || String.fromCharCode(...bytes.slice(0, 4)) !== "8BPS") throw new Error(errorCode("UNSUPPORTED_IMAGE"));
  const view = new DataView(buffer);
  return { channels: view.getUint16(12), height: view.getUint32(14), width: view.getUint32(18), depth: view.getUint16(22), mode: view.getUint16(24) };
}

function tiffNumber(ifd: Record<string, unknown>, key: string): number {
  const value = ifd[key];
  const n = Array.isArray(value) ? value[0] : value;
  return typeof n === "number" && Number.isFinite(n) ? n : 0;
}

function decodeTiffPage(session: TiffSession, pageIndex: number): { width: number; height: number; pixels: Uint8ClampedArray } {
  const ifd = session.ifds[pageIndex];
  const width = tiffNumber(ifd ?? {}, "t256");
  const height = tiffNumber(ifd ?? {}, "t257");
  const bits = tiffNumber(ifd ?? {}, "t258");
  const samples = tiffNumber(ifd ?? {}, "t277");
  if (!ifd || width < 1 || height < 1 || width * height > MAX_PIXELS || bits !== 8 || (samples !== 0 && samples > 4)) {
    throw new Error(errorCode("UNSUPPORTED_IMAGE"));
  }
  session.utif.decodeImage(session.buffer, ifd);
  const pixels = imagePixels(session.utif.toRGBA8(ifd), width, height);
  return { width, height, pixels };
}

async function decode(buffer: ArrayBuffer, path: string): Promise<PreviewData> {
  const ext = path.split(".").pop()?.toLowerCase();
  if (ext === "psd") {
    const header = psdHeader(buffer);
    if (header.width < 1 || header.height < 1 || header.width * header.height > MAX_PIXELS || header.depth !== 8 || header.mode !== 3 || (header.channels !== 3 && header.channels !== 4)) throw new Error(errorCode("UNSUPPORTED_IMAGE"));
    const mod = await import("ag-psd");
    const psd = (mod as unknown as { default?: typeof mod }).default ?? mod;
    const parsed = psd.readPsd(buffer, { skipThumbnail: true, skipLayerImageData: true, useImageData: true });
    const pixels = imagePixels(parsed.imageData, header.width, header.height);
    const layers: string[] = [];
    const visit = (items: unknown) => {
      if (!Array.isArray(items)) return;
      for (const item of items) {
        if (!item || typeof item !== "object") continue;
        const layer = item as { name?: unknown; children?: unknown };
        if (typeof layer.name === "string" && layer.name.trim()) layers.push(layer.name);
        visit(layer.children);
      }
    };
    visit(parsed.children);
    return { width: header.width, height: header.height, pixels, layers, pageCount: 1 };
  }
  if (ext === "tif" || ext === "tiff") {
    const mod = await import("utif");
    const UTIF = (mod as unknown as { default?: UtifModule }).default ?? (mod as unknown as UtifModule);
    const ifds = UTIF.decode(buffer) as Array<Record<string, unknown>>;
    const session: TiffSession = { kind: "tiff", buffer, utif: UTIF, ifds: ifds ?? [] };
    const page = decodeTiffPage(session, 0);
    return { ...page, layers: [], pageCount: session.ifds.length, tiff: session };
  }
  throw new Error(errorCode("UNSUPPORTED_IMAGE"));
}

export function LayeredImagePreview({ sourceUrl, path, hideDownload = false }: { sourceUrl: string; path: string; hideDownload?: boolean }) {
  const { text } = useTranslation();
  const canvasRef = useRef<HTMLCanvasElement>(null);
  const [data, setData] = useState<PreviewData | null>(null);
  const [pageIndex, setPageIndex] = useState(0);
  const [error, setError] = useState<string | null>(null);

  useEffect(() => {
    const controller = new AbortController();
    let active = true;
    let timer: ReturnType<typeof setTimeout> | undefined;
    setData(null);
    setPageIndex(0);
    setError(null);
    const attempt = async (n: number) => {
      let bytes: Uint8Array;
      try {
        bytes = await readPreviewBytes(sourceUrl, controller.signal);
      } catch (cause) {
        if (!active || controller.signal.aborted) return;
        if (cause instanceof Error && cause.message === "PREVIEW_RESOURCE_LIMIT") { setError(cause.message); return; }
        if (cause instanceof PreviewReadError && isPermanent({ status: cause.status })) { setError("CORRUPT_IMAGE"); return; }
        console.warn("image preview read failed; reading again", { path, cause });
        timer = setTimeout(() => void attempt(n + 1), retryDelay(n));
        return;
      }
      if (!active) return;
      try {
        const decoded = await decode(bytes.buffer as ArrayBuffer, path);
        if (active) setData(decoded);
      } catch (cause) {
        if (!active) return;
        const code = cause instanceof Error && ["UNSUPPORTED_IMAGE", "PREVIEW_RESOURCE_LIMIT", "CORRUPT_IMAGE"].includes(cause.message) ? cause.message : "CORRUPT_IMAGE";
        setError(code);
      }
    };
    void attempt(0);
    return () => { active = false; if (timer) clearTimeout(timer); controller.abort(); };
  }, [sourceUrl, path]);

  useEffect(() => {
    if (!data || !canvasRef.current) return;
    const canvas = canvasRef.current;
    canvas.width = data.width;
    canvas.height = data.height;
    const context = canvas.getContext("2d");
    if (!context) { setError("CORRUPT_IMAGE"); return; }
    context.putImageData(new ImageData(data.pixels as unknown as ImageDataArray, data.width, data.height), 0, 0);
    return () => { canvas.width = 0; canvas.height = 0; };
  }, [data]);

  const switchPage = (next: number) => {
    if (!data?.tiff || next < 0 || next >= data.pageCount) return;
    try {
      const page = decodeTiffPage(data.tiff, next);
      setPageIndex(next);
      setData({ ...data, ...page });
    } catch {
      setError("UNSUPPORTED_IMAGE");
    }
  };

  if (error) {
    return (
      <div role="alert" className="p-4">
        <p>{text("This image cannot be previewed.", "无法预览此图片。")}</p>
        <p>
          {error === "PREVIEW_RESOURCE_LIMIT"
            ? text("The file exceeds the 64 MiB preview limit.", "文件超过 64 MiB 预览限制。")
            : error === "UNSUPPORTED_IMAGE"
              ? text("This image uses unsupported color settings or exceeds 16 million pixels.", "图片颜色设置不受支持，或超过 1600 万像素。")
              : text("The file could not be read or decoded.", "无法读取或解码文件。")}
        </p>
        <p><a href={sourceUrl} download={fileName(path)}>{text("Download original", "下载原文件")}</a></p>
      </div>
    );
  }
  if (!data) return null;

  const title = !data.tiff
    ? text("PSD composite", "PSD 合成图")
    : pageIndex === 0
      ? text("TIFF first page", "TIFF 首页")
      : text(`TIFF page ${pageIndex + 1}`, `TIFF 第 ${pageIndex + 1} 页`);

  const extraToolbar = data.tiff && data.pageCount > 1 ? (
    <PageStepper page={pageIndex + 1} total={data.pageCount} onGo={(page) => { if (Number.isFinite(page)) switchPage(Math.min(data.pageCount, Math.max(1, page)) - 1); }} />
  ) : null;

  return (
    <ImageZoomShell
      meta={`${title} · ${data.width} × ${data.height}`}
      downloadUrl={hideDownload ? undefined : sourceUrl}
      downloadName={fileName(path)}
      extraToolbar={extraToolbar}
    >
      {({ fit, scale }) => {
        const scaledWidth = Math.max(1, Math.round(data.width * scale));
        const scaledHeight = Math.max(1, Math.round(data.height * scale));
        const canvasEl = (
          <canvas
            ref={canvasRef}
            aria-label={path}
            style={
              fit
                ? { maxWidth: "100%", height: "auto", imageRendering: "auto", display: "block" }
                : {
                    width: data.width,
                    height: data.height,
                    maxWidth: "none",
                    imageRendering: "auto",
                    display: "block",
                    transform: `scale(${scale})`,
                    transformOrigin: "top left",
                    willChange: "transform",
                  }
            }
          />
        );
        return (
          <div className="flex flex-col items-center gap-3">
            <div
              data-zoom-stage=""
              style={!fit ? { width: scaledWidth, height: scaledHeight, position: "relative", flexShrink: 0 } : undefined}
            >
              {canvasEl}
            </div>
            {data.layers.length ? (
              <div className="w-full max-w-md rounded-md border border-(--border-light) bg-(--bg-secondary) p-3 text-fs-xs">
                <p className="mb-1 font-medium text-(--text-primary)">{text("Layers", "图层")}</p>
                <ul className="list-disc space-y-0.5 pl-4 text-(--text-secondary)">
                  {data.layers.map((layer, index) => <li key={`${layer}-${index}`}>{layer}</li>)}
                </ul>
              </div>
            ) : null}
          </div>
        );
      }}
    </ImageZoomShell>
  );
}

export default LayeredImagePreview;
