"use client";
import { useState, type ReactNode } from "react";
import { WandSparkles } from "lucide-react";
import { useTranslation } from "@/lib/i18n";
import { showToast } from "@/lib/format-utils/toast";
import { useSessionStore } from "@/lib/session-store";
import { fileName } from "@/lib/files/prose-file-paths";
import { ToolbarButton } from "../toolbar/preview-toolbar";
import { ImageZoomShell } from "./image-zoom-shell";

/** Names the image in the chat's composer; the description the person adds
 *  goes to the `image_generate` tool, which saves the result as a new file. */
function EditInChat({ path }: { path: string }) {
  const { text } = useTranslation();
  const chat = useSessionStore((state) => state.activeChatKey ?? state.currentSessionId);
  if (!chat) return null;
  return (
    <ToolbarButton icon={WandSparkles} label={text("Edit by description", "用描述修改")}
      tip={text("Describe the change in the chat; the original file stays", "在对话里描述要改什么，原文件保留")}
      onClick={() => {
        void import("@/components/chat/messages/editing/quote-to-chat").then(({ appendToComposer }) => {
          appendToComposer(chat, text(`Edit the image "${path}". Change:`, `修改图片“${path}”，要改的是：`));
          showToast(text("The image is in the chat. Describe the change there.", "图片已加入对话，请在那里描述要改什么。"));
        });
      }} />
  );
}

/** SVG remains an image resource, never document-controlled inline markup. */
export function ImagePreview({
  sourceUrl,
  path,
  extraToolbar,
  hideDownload = false,
  editInChat = false,
}: {
  sourceUrl: string;
  path: string;
  extraToolbar?: ReactNode;
  hideDownload?: boolean;
  /** The path names a file the chat's tools can read: offer to change the
   *  picture by describing the change. */
  editInChat?: boolean;
}) {
  const { text } = useTranslation();
  const [failed, setFailed] = useState(false);
  const [size, setSize] = useState<{ width: number; height: number } | null>(null);
  const meta = size && size.width > 0 && size.height > 0 ? `${size.width} × ${size.height}` : undefined;
  return (
    <ImageZoomShell
      meta={meta}
      downloadUrl={hideDownload ? undefined : sourceUrl}
      downloadName={fileName(path)}
      extraToolbar={editInChat ? <>{extraToolbar}<EditInChat path={path} /></> : extraToolbar}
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
              <a href={sourceUrl} download={fileName(path)}>
                {text("Download original", "下载原文件")}
              </a>
            </div>
          )}
        </div>
      )}
    </ImageZoomShell>
  );
}
