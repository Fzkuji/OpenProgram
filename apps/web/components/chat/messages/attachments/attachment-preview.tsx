"use client";

/**
 * AttachmentPreview — open one chat attachment, whichever kind it is.
 *
 * The body is the existing `FileViewer` in absolute-path mode, so an
 * attachment gets exactly the renderers a project file gets: image, PDF
 * in the browser's own viewer, rendered markdown, line-numbered code,
 * and a name+size+download card for anything binary. Nothing here
 * decides how a file looks — that judgement stays in one place.
 *
 * An overlay rather than a center file tab: a chat attachment is
 * usually a glance (does this screenshot show what I meant?), and an
 * overlay keeps the reading position in the transcript. Files worth
 * living with belong in the project tree, which already has tabs.
 */
import { useCallback, useEffect, useState } from "react";
import { ChevronLeft, ChevronRight, X } from "lucide-react";

import { DocumentWindow } from "@/components/files/surfaces/lazy-document-window";
import { Button } from "@/components/ui/button";
import {
  Dialog,
  DialogContent,
  DialogDescription,
  DialogTitle,
} from "@/components/ui/dialog";
import { HoverTip } from "@/components/ui/tooltip";
import { useTranslation } from "@/lib/i18n";
import { absRawFileUrl } from "@/lib/files/files-shared";
import { useRowSessionId } from "../list/transcript-view-scope";

export interface PreviewAttachmentItem {
  path: string;
  filename: string;
}

export function AttachmentPreview({
  path,
  sessionId: ownerSessionId,
  filename,
  items,
  initialIndex = 0,
  onClose,
}: {
  path: string;
  sessionId?: string | null;
  filename: string;
  /** Optional sibling attachment list for Previous/Next switching. */
  items?: readonly PreviewAttachmentItem[];
  initialIndex?: number;
  onClose: () => void;
}) {
  const { text } = useTranslation();
  const sessionId = useRowSessionId();
  const [capturedSessionId] = useState(ownerSessionId === undefined ? sessionId : ownerSessionId);
  const list = items && items.length > 0 ? items : [{ path, filename }];
  const [index, setIndex] = useState(() =>
    Math.max(0, Math.min(initialIndex, list.length - 1)),
  );
  const total = list.length;
  const active = list[Math.max(0, Math.min(index, total - 1))] ?? { path, filename };

  const goPrev = useCallback(() => {
    setIndex((cur) => (cur - 1 + total) % total);
  }, [total]);

  const goNext = useCallback(() => {
    setIndex((cur) => (cur + 1) % total);
  }, [total]);

  useEffect(() => {
    if (total <= 1) return;
    const onKeyDown = (event: KeyboardEvent) => {
      const target = event.target as HTMLElement | null;
      if (target?.closest("input, textarea, select, [contenteditable]")) return;
      if (event.key === "ArrowLeft") {
        event.preventDefault();
        goPrev();
      } else if (event.key === "ArrowRight") {
        event.preventDefault();
        goNext();
      }
    };
    window.addEventListener("keydown", onKeyDown);
    return () => window.removeEventListener("keydown", onKeyDown);
  }, [total, goPrev, goNext]);

  return (
    <Dialog open onOpenChange={(open) => { if (!open) onClose(); }}>
      <DialogContent
        showCloseButton={false}
        className="attach-preview-panel gap-0 p-0 sm:max-w-[min(900px,92vw)]"
      >
        <div className="attach-preview-head">
          <DialogTitle className="attach-preview-name">
            {active.filename}
          </DialogTitle>
          <DialogDescription className="sr-only">
            {text("Attachment preview", "附件预览")}
          </DialogDescription>
          {total > 1 ? (
            <div className="attach-preview-nav">
              <HoverTip label={text("Previous attachment", "上一个附件")}>
                <Button
                  type="button"
                  variant="ghost"
                  size="icon-xs"
                  aria-label={text("Previous attachment", "上一个附件")}
                  onClick={goPrev}
                >
                  <ChevronLeft size={14} />
                </Button>
              </HoverTip>
              <span className="attach-preview-count">
                {index + 1} / {total}
              </span>
              <HoverTip label={text("Next attachment", "下一个附件")}>
                <Button
                  type="button"
                  variant="ghost"
                  size="icon-xs"
                  aria-label={text("Next attachment", "下一个附件")}
                  onClick={goNext}
                >
                  <ChevronRight size={14} />
                </Button>
              </HoverTip>
            </div>
          ) : null}
          <Button asChild variant="elevated" size="xs">
            <a
              href={absRawFileUrl(active.path, capturedSessionId ?? undefined)}
              download={active.filename}
              onClick={(e) => e.stopPropagation()}
            >
              {text("Download", "下载")}
            </a>
          </Button>
          <HoverTip label={text("Close preview", "关闭预览")}>
            <Button
              type="button"
              variant="ghost"
              size="icon-xs"
              onClick={onClose}
              aria-label={text("Close preview", "关闭预览")}
            >
              <X size={14} />
            </Button>
          </HoverTip>
        </div>
        <div className="attach-preview-body">
          <DocumentWindow
            key={active.path}
            projectId=""
            path={active.path}
            sessionId={capturedSessionId ?? undefined}
            readOnly
            previewSessionId={capturedSessionId ?? undefined}
            onPageOpened={onClose}
            onGone={onClose}
          />
        </div>
      </DialogContent>
    </Dialog>
  );
}
