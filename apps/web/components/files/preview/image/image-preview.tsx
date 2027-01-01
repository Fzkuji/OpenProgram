"use client";
import { useState, type ReactNode } from "react";
import { WandSparkles } from "lucide-react";
import { useTranslation } from "@/lib/i18n";
import { showToast } from "@/lib/format-utils/toast";
import { useSessionStore } from "@/lib/session-store";
import { absolutePathIn, fileName } from "@/lib/files/prose-file-paths";
import { ToolbarButton } from "../toolbar/preview-toolbar";
import { ImageZoomShell } from "./image-zoom-shell";

/** Names the image in the chat's composer; the description the person adds
 *  goes to the `image_generate` tool, which saves the result as a new file.
 *  A project file is named by its whole path, because the chat can work in
 *  another folder than the one the image is in. */
function EditInChat({ path, projectId, savedPath }: { path: string; projectId: string | null; savedPath?: () => Promise<string | null> }) {
  const { text } = useTranslation();
  const chat = useSessionStore((state) => state.activeChatKey ?? state.currentSessionId);
  if (!chat) return null;
  return (
    <ToolbarButton icon={WandSparkles} label={text("Edit by description", "用描述修改")}
      tip={text("Describe the change in the chat; the original file stays", "在对话里描述要改什么，原文件保留")}
      onClick={() => {
        void (async () => {
          const saved = savedPath ? await savedPath() : null;
          if (savedPath && !saved) return; // The window says why the edits could not be saved.
          const [{ appendToComposer }, { projectAbsPath }] = await Promise.all([
            import("@/components/chat/messages/editing/quote-to-chat"), import("@/components/files/tree/file-tree-query"),
          ]);
          const root = projectId && !saved ? await projectAbsPath(projectId) : null;
          const image = saved ?? (root ? absolutePathIn(root, path) : path);
          appendToComposer(chat, text(`Edit the image "${image}". Change:`, `修改图片“${image}”，要改的是：`));
          showToast(text("The image is in the chat. Describe the change there.", "图片已加入对话，请在那里描述要改什么。"));
        })();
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
  projectId = null,
  savedPath,
}: {
  sourceUrl: string;
  path: string;
  extraToolbar?: ReactNode;
  hideDownload?: boolean;
  /** The path names a file the chat's tools can read: offer to change the
   *  picture by describing the change. */
  editInChat?: boolean;
  /** The project `path` is relative to; none for an absolute path. */
  projectId?: string | null;
  /** Saves the edits of the picture and answers its absolute path. */
  savedPath?: () => Promise<string | null>;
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
      extraToolbar={editInChat ? <>{extraToolbar}<EditInChat path={path} projectId={projectId} savedPath={savedPath} /></> : extraToolbar}
    >
      {({ fit, scale }) => {
        const scaledWidth = size?.width ? Math.max(1, Math.round(size.width * scale)) : undefined;
        const scaledHeight = size?.height ? Math.max(1, Math.round(size.height * scale)) : undefined;
        const imageEl = !failed ? (
          <img
            src={sourceUrl}
            alt={path}
            decoding="async"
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
                  ? {
                      width: size.width,
                      height: size.height,
                      maxWidth: "none",
                      display: "block",
                      transform: `scale(${scale})`,
                      transformOrigin: "top left",
                      willChange: "transform",
                    }
                  : { transform: `scale(${scale})`, transformOrigin: "top center", maxWidth: "100%", display: "block" }
            }
          />
        ) : null;
        return (
          <div className={fit ? "flex h-full w-full min-h-0 items-center justify-center" : "flex min-h-full items-start justify-center"}>
            {!failed ? (
              <div
                data-zoom-stage=""
                className={fit ? "flex h-full w-full min-h-0 items-center justify-center" : undefined}
                style={!fit && scaledWidth && scaledHeight ? { width: scaledWidth, height: scaledHeight, position: "relative", flexShrink: 0 } : undefined}
              >
                {imageEl}
              </div>
            ) : null}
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
        );
      }}
    </ImageZoomShell>
  );
}
