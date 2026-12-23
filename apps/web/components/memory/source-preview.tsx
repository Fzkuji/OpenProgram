"use client";
import { useEffect, useRef, useState } from "react";
import { Button } from "@/components/ui/button";
import { DelayedLoading } from "@/components/ui/delayed-skeleton";
import { Dialog, DialogContent, DialogFooter, DialogHeader, DialogTitle } from "@/components/ui/dialog";
import { openSessionAtMessage } from "@/lib/chat/history/reveal-message";
import { cn } from "@/lib/utils";
import { renderMarkdown } from "./markdown/markdown";
import { useTranslation } from "@/lib/i18n";
import styles from "./memory-page.module.css";
import { useMemoryUrl } from "./data/api";
import { errorDetailText } from "@/lib/net/error-text";

type Turn = { message_id: string; role: string; speaker: string; at?: string | null; text: string; cited: boolean };
type Cited = { turns?: Turn[]; error?: string; session_id?: string; message_id?: string };

function formatTurnAt(at: string, locale: string): string {
  const parsed = new Date(at);
  if (Number.isNaN(parsed.getTime())) return at.slice(0, 16).replace("T", " ");
  return parsed.toLocaleString(locale === "zh" ? "zh-CN" : "en-US", {
    month: "short",
    day: "numeric",
    hour: "2-digit",
    minute: "2-digit",
  });
}

/** A footnote cites a chat message (`/s/<session>#<message>`); every Memory view shows it here before leaving. */
export function MemorySourcePreview({ children }: { children: React.ReactNode }) {
  const { locale, text } = useTranslation();
  const api = useMemoryUrl();
  const [source, setSource] = useState<Cited | null>(null);
  const generation = useRef(0);
  useEffect(() => () => { generation.current++; }, []);
  const close = () => {
    generation.current++;
    setSource(null);
  };
  async function onClick(event: React.MouseEvent) {
    const anchor = (event.target as HTMLElement).closest("a[href]") as HTMLAnchorElement | null;
    if (!anchor) return;
    const target = new URL(anchor.href, window.location.href);
    if (target.origin !== window.location.origin || !target.pathname.startsWith("/s/") || !target.hash) return;
    event.preventDefault();
    const request = ++generation.current;
    setSource({});
    try {
      const response = await fetch(api("/api/memory/source?" + new URLSearchParams({ ref: target.pathname + target.hash })));
      const data = await response.json() as Cited & { deleted?: boolean; error?: unknown };
      if (request !== generation.current) return;
      if (data.deleted) {
        anchor.textContent = text("Original session deleted", "原会话已删除");
        setSource({ error: text("Original session deleted. The memory remains available.", "原会话已删除，记忆本身仍保留。") });
      } else if (!response.ok) setSource({ error: errorDetailText(data.error, text("Source unavailable", "来源不可用")) });
      else setSource({ ...data, error: undefined, turns: Array.isArray(data.turns) ? data.turns : [] });
    } catch (error) { if (request === generation.current) setSource({ error: String(error) }); }
  }
  const loading = source !== null && !source.error && !source.turns;
  return <div style={{ display: "contents" }} onClick={onClick}>
    {children}
    <Dialog open={source !== null} onOpenChange={open => { if (!open) close(); }}>
      <DialogContent className={cn(styles.sourceDialog, "flex flex-col gap-0 overflow-hidden p-0")}>
        <DialogHeader className="shrink-0 border-b border-border px-4 pt-4 pb-3 pr-10">
          <DialogTitle>{text("Memory source", "记忆来源")}</DialogTitle>
        </DialogHeader>
        <div className="min-h-0 flex-1 overflow-y-auto px-4 py-3">
          {loading ? (
            <DelayedLoading loading rows={3} />
          ) : source?.error ? (
            <p role="alert" className="text-fs-base text-destructive">{source.error}</p>
          ) : source?.turns ? (
            source.turns.length === 0 ? (
              <p className="text-fs-sm text-text-muted">{text("No messages to preview.", "没有可预览的消息。")}</p>
            ) : (
            <div className="flex flex-col gap-[8px]">
              {source.turns.map(turn => <section key={turn.message_id} className={turn.cited ? styles.sourceTurnCited : styles.sourceTurn}>
                <div className={styles.sourceTurnMeta}>
                  <span>{turn.speaker}</span>
                  {turn.at && <time dateTime={turn.at}>{formatTurnAt(turn.at, locale)}</time>}
                </div>
                <div className={styles.markdown} dangerouslySetInnerHTML={{ __html: renderMarkdown(turn.text) }} />
              </section>)}
            </div>
            )
          ) : null}
        </div>
        <DialogFooter className="m-0 shrink-0">
          <Button type="button" variant="elevated" onClick={close}>
            {text("Close", "关闭")}
          </Button>
          {source?.session_id && (
            <Button
              type="button"
              variant="default"
              onClick={() => {
                const sessionId = source.session_id!;
                const messageId = source.message_id ?? null;
                close();
                openSessionAtMessage(sessionId, messageId);
              }}
            >
              {text("Open original session", "打开原会话")}
            </Button>
          )}
        </DialogFooter>
      </DialogContent>
    </Dialog>
  </div>;
}
