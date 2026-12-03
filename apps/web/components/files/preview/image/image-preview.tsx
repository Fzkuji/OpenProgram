"use client";
import { useState, type ReactNode } from "react";
import { useTranslation } from "@/lib/i18n";
import { ImageZoomShell } from "./image-zoom-shell";

/** SVG remains an image resource, never document-controlled inline markup. */
export function ImagePreview({
  sourceUrl,
  path,
  extraToolbar,
  hideDownload = false,
}: {
  sourceUrl: string;
  path: string;
  extraToolbar?: ReactNode;
  hideDownload?: boolean;
}) {
  const { text } = useTranslation();
  const [failed, setFailed] = useState(false);
  const [size, setSize] = useState<{ width: number; height: number } | null>(null);
  const meta = size && size.width > 0 && size.height > 0 ? `${size.width} × ${size.height}` : undefined;
  return (
    <ImageZoomShell
      meta={meta}
      downloadUrl={hideDownload ? undefined : sourceUrl}
      downloadName={path.split("/").pop()}
      extraToolbar={extraToolbar}
    >
      {({ fit, scale }) => (
        <div className={fit ? "flex h-full w-full min-h-0 items-center justify-center" : "flex min-h-full items-start justify-center"}>
          {!failed && (
            <img
              src={sourceUrl}
              alt={path}
              onLoad={(event) => {
                const img = event.currentTarget;
                if (img.naturalWidth > 0 && img.naturalHeight > 0) {
                  setSize({ width: img.naturalWidth, height: img.naturalHeight });
                }
              }}
              onError={() => setFailed(true)}
              style={
                fit
                  ? { width: size?.width, maxWidth: "100%", maxHeight: "100%", height: "auto", objectFit: "contain", display: "block" }
                  : size?.width
                    ? { width: Math.max(1, Math.round(size.width * scale)), maxWidth: "none", height: "auto", display: "block" }
                    : { transform: `scale(${scale})`, transformOrigin: "top center", maxWidth: "100%", display: "block" }
              }
            />
          )}
          {failed && (
            <div className="flex flex-col items-center gap-2 text-center">
              <p role="alert">
                {text(
                  "This image could not be displayed. It may be damaged or unsupported.",
                  "无法显示此图片。文件可能已损坏，或格式不受支持。",
                )}
              </p>
              {hideDownload ? (
                <a href={sourceUrl} download={path.split("/").pop()}>
                  {text("Download original", "下载原文件")}
                </a>
              ) : null}
            </div>
          )}
        </div>
      )}
    </ImageZoomShell>
  );
}
