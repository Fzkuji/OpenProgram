"use client";

/**
 * Live Web Preview on a JSON Canvas 1.0 `link` card.
 *
 * Keeps `type: "link"` 100% spec-compatible; the optional persisted
 * `livePreview?: boolean` field is preserved as an unknown field by JSON
 * Canvas 1.0 editors. Iframes are rendered ONLY for `http:` / `https:` URLs
 * with strict sandboxing and `referrerPolicy="no-referrer"`.
 */

import { useState } from "react";
import { ExternalLink, Eye, Globe, RotateCw, ShieldAlert } from "lucide-react";
import { useTranslation } from "@/lib/i18n";
import type { CanvasLinkNode } from "@/lib/workbench/json-canvas";
import { isSafeHttpUrl, linkHostname } from "@/lib/workbench/live-cards";
import styles from "./workbench-preview.module.css";

export function LiveWebCard({
  node,
  live,
  editable,
  onUpdate,
  onOpenTab,
}: {
  node: CanvasLinkNode;
  live: boolean;
  editable?: boolean;
  onUpdate?: (patch: { livePreview?: boolean }) => void;
  onOpenTab?: () => void;
}) {
  const { text } = useTranslation();
  const safeUrl = isSafeHttpUrl(node.url) ? node.url.trim() : null;
  const persistedPreview = node.livePreview === true;
  // Local override allows toggling preview even on read-only boards.
  const [localPreview, setLocalPreview] = useState<boolean | null>(null);
  const previewing = Boolean(safeUrl) && (localPreview ?? persistedPreview);
  const [reloadNonce, setReloadNonce] = useState(0);
  const [loadFailedKey, setLoadFailedKey] = useState<string | null>(null);
  const frameKey = `${safeUrl ?? ""}:${reloadNonce}`;
  const loadFailed = loadFailedKey === frameKey;

  const togglePreview = () => {
    if (!safeUrl) return;
    const next = !previewing;
    if (editable && onUpdate) {
      setLocalPreview(null);
      onUpdate({ livePreview: next });
    } else {
      setLocalPreview(next);
    }
    setLoadFailedKey(null);
  };

  const reload = () => {
    setLoadFailedKey(null);
    setReloadNonce((n) => n + 1);
  };

  if (!safeUrl) {
    return (
      <div className={styles.liveCard} data-live={live || undefined}>
        <div className={styles.liveCardBar}>
          <ShieldAlert size={14} className={styles.liveCardGlyph} aria-hidden="true" />
          <span className={styles.liveCardTitle}>{text("Blocked URL", "已拦截的链接")}</span>
        </div>
        <div className="flex min-w-0 flex-1 flex-col justify-center gap-1.5 overflow-hidden px-4 py-3.5">
          <span className={styles.linkUrl}>{node.url}</span>
          <span className={styles.muted}>
            {text(
              "Only http and https links can be previewed or opened.",
              "仅支持预览或打开 http 与 https 链接。",
            )}
          </span>
        </div>
      </div>
    );
  }

  return (
    <div className={styles.liveCard} data-live={live || undefined}>
      <div className={styles.liveCardBar}>
        <Globe size={14} className={styles.liveCardGlyph} aria-hidden="true" />
        <span className={styles.liveCardTitle} data-tip={safeUrl}>
          {linkHostname(safeUrl)}
        </span>
        <div className="inline-flex shrink-0 items-center gap-0.5">
          <button
            type="button"
            className={styles.liveCardIconBtn}
            aria-pressed={previewing}
            aria-label={previewing ? text("Show link summary", "显示链接摘要") : text("Live web preview", "实时网页预览")}
            data-tip={previewing ? text("Show link summary", "显示链接摘要") : text("Live web preview", "实时网页预览")}
            tabIndex={live ? 0 : -1}
            onClick={togglePreview}
          >
            <Eye size={14} aria-hidden="true" />
          </button>
          {previewing && (
            <button
              type="button"
              className={styles.liveCardIconBtn}
              aria-label={text("Reload preview", "重新加载预览")}
              data-tip={text("Reload preview", "重新加载预览")}
              tabIndex={live ? 0 : -1}
              onClick={reload}
            >
              <RotateCw size={14} aria-hidden="true" />
            </button>
          )}
          {onOpenTab && (
            <button
              type="button"
              className={styles.liveCardIconBtn}
              aria-label={text("Open in browser tab", "在浏览器标签页打开")}
              data-tip={text("Open in browser tab", "在浏览器标签页打开")}
              tabIndex={live ? 0 : -1}
              onClick={onOpenTab}
            >
              <ExternalLink size={14} aria-hidden="true" />
            </button>
          )}
        </div>
      </div>

      <div className="relative flex min-h-0 min-w-0 flex-1 flex-col overflow-hidden">
        {previewing ? (
          <>
            <div className={styles.webFrameWrap}>
              <iframe
                key={frameKey}
                className={styles.webFrame}
                title={linkHostname(safeUrl)}
                src={safeUrl}
                sandbox="allow-scripts allow-same-origin allow-forms allow-popups"
                referrerPolicy="no-referrer"
                style={live ? undefined : { pointerEvents: "none" }}
                onError={() => setLoadFailedKey(frameKey)}
              />
            </div>
            <div className={styles.webHintBar}>
              <span className="min-w-0 flex-1 truncate">
                {loadFailed
                  ? text("This site blocked embedded preview.", "该站点禁止嵌入预览。")
                  : text("Blank or blocked? Sites may forbid embedding.", "如果显示空白，该站点可能禁止嵌入。")}
              </span>
              {onOpenTab && (
                <button
                  type="button"
                  className={styles.webHintLink}
                  tabIndex={live ? 0 : -1}
                  onClick={onOpenTab}
                >
                  <ExternalLink size={12} aria-hidden="true" />
                  <span>{text("Open in browser tab", "在浏览器标签页打开")}</span>
                </button>
              )}
            </div>
          </>
        ) : (
          <div className="flex min-w-0 flex-1 flex-col justify-center gap-1.5 overflow-hidden px-4 py-3.5">
            <span className={styles.linkUrl}>{safeUrl}</span>
            <span className={styles.muted}>
              {text("Double-click to interact or open in a browser tab.", "双击可交互，或在浏览器标签页打开。")}
            </span>
          </div>
        )}
      </div>
    </div>
  );
}
