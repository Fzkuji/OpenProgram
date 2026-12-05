"use client";
/** Dialog for previewing and archiving inactive chats older than N days. */

import { useEffect, useState } from "react";
import { Button } from "@/components/ui/button";
import {
  Dialog,
  DialogContent,
  DialogDescription,
  DialogFooter,
  DialogHeader,
  DialogTitle,
} from "@/components/ui/dialog";
import { useTranslation } from "@/lib/i18n";
import { wsRequest } from "@/lib/net/ws/ws-request";
import { useCurrentSessionId } from "../use-window-globals";

interface ArchiveStaleResult {
  ok: boolean;
  action?: string;
  dry_run?: boolean;
  older_than_days?: number;
  count?: number;
  protected_count?: number;
  session_ids?: string[];
  error?: string;
}

const DAY_CHOICES = [7, 30, 90] as const;

export function ArchiveStaleDialog({
  open,
  onClose,
}: {
  open: boolean;
  onClose: () => void;
}) {
  const { text } = useTranslation();
  const currentId = useCurrentSessionId();
  const [days, setDays] = useState<number>(30);
  const [busy, setBusy] = useState(false);
  const [submitError, setSubmitError] = useState("");
  const [resultState, setResultState] = useState<{
    days: number;
    count: number;
    protectedCount: number;
    error: string;
  } | null>(null);

  useEffect(() => {
    if (!open) return;
    const controller = new AbortController();
    void wsRequest<ArchiveStaleResult>(
      "archive_stale_sessions",
      {
        older_than_days: days,
        dry_run: true,
        current_session_id: currentId ?? undefined,
      },
      "archive_stale_sessions_result",
      { requestId: true, signal: controller.signal },
    )
      .then((res) => {
        if (controller.signal.aborted) return;
        if (!res?.ok) {
          setResultState({
            days,
            count: 0,
            protectedCount: 0,
            error: res?.error || text("Failed to preview chats.", "预览会话失败。"),
          });
          return;
        }
        setResultState({
          days,
          count: res.count ?? 0,
          protectedCount: res.protected_count ?? 0,
          error: "",
        });
      })
      .catch((err) => {
        if (controller.signal.aborted) return;
        setResultState({
          days,
          count: 0,
          protectedCount: 0,
          error: err instanceof Error ? err.message : text("Failed to preview chats.", "预览会话失败。"),
        });
      });
    return () => controller.abort();
  }, [open, days, currentId, text]);

  if (!open) return null;

  const previewing = resultState?.days !== days;
  const count = previewing ? 0 : (resultState?.count ?? 0);
  const protectedCount = previewing ? 0 : (resultState?.protectedCount ?? 0);
  const error = submitError || (previewing ? "" : (resultState?.error ?? ""));

  async function handleArchive() {
    if (busy || previewing || count === 0) return;
    setBusy(true);
    setSubmitError("");
    try {
      const res = await wsRequest<ArchiveStaleResult>(
        "archive_stale_sessions",
        {
          older_than_days: days,
          dry_run: false,
          current_session_id: currentId ?? undefined,
        },
        "archive_stale_sessions_result",
        { requestId: true },
      );
      if (!res?.ok) {
        setSubmitError(res?.error || text("Archive failed.", "归档失败。"));
        return;
      }
      onClose();
    } catch (err) {
      setSubmitError(err instanceof Error ? err.message : text("Archive failed.", "归档失败。"));
    } finally {
      setBusy(false);
    }
  }

  return (
    <Dialog open={open} onOpenChange={(next) => { if (!next && !busy) onClose(); }}>
      <DialogContent className="max-w-[420px]">
        <DialogHeader>
          <DialogTitle>{text("Archive old chats", "归档旧会话")}</DialogTitle>
          <DialogDescription>
            {text(
              "Move inactive conversations out of Recents. You can still search or restore them from History anytime.",
              "将长期无活动的会话移出侧边栏。仍可随时在“历史记录”中搜索或取消归档。",
            )}
          </DialogDescription>
        </DialogHeader>

        <div className="grid gap-3 py-1">
          <div className="flex items-center gap-1.5">
            <span className="text-fs-xs text-text-muted mr-1">
              {text("Inactive for", "无活动超过")}
            </span>
            {DAY_CHOICES.map((d) => {
              const active = days === d;
              return (
                <button
                  key={d}
                  type="button"
                  disabled={busy}
                  onClick={() => setDays(d)}
                  className={`rounded-md px-2.5 py-1 text-fs-xs transition-colors cursor-pointer border ${
                    active
                      ? "bg-bg-selected text-text-bright border-border-active"
                      : "bg-bg-tertiary text-text-secondary border-border hover:text-text-primary"
                  }`}
                >
                  {text(`${d} days`, `${d} 天`)}
                </button>
              );
            })}
          </div>

          <div className="rounded-md border border-border bg-bg-tertiary px-3 py-2.5 text-fs-xs">
            {previewing ? (
              <span className="text-text-muted">
                {text("Counting inactive chats…", "正在统计可归档会话…")}
              </span>
            ) : error ? (
              <span className="text-status-error">{error}</span>
            ) : (
              <div className="grid gap-1">
                <div className="text-text-primary font-medium">
                  {count === 0
                    ? text(`No chats inactive for ${days}+ days.`, `没有超过 ${days} 天无活动的会话。`)
                    : text(`${count} chats ready to archive`, `有 ${count} 个会话可归档`)}
                </div>
                <div className="text-text-muted">
                  {protectedCount > 0
                    ? text(
                        `${protectedCount} pinned, unread, running, or active Goal chats will stay untouched.`,
                        `已自动保护 ${protectedCount} 个置顶、未读、运行中或含活跃 Goal 的会话。`,
                      )
                    : text(
                        "Pinned, unread, running, and active Goal chats are always protected.",
                        "置顶、未读、运行中及含活跃 Goal 的会话始终受保护。",
                      )}
                </div>
              </div>
            )}
          </div>
        </div>

        <DialogFooter>
          <Button type="button" variant="elevated" disabled={busy} onClick={onClose}>
            {text("Cancel", "取消")}
          </Button>
          <Button
            type="button"
            disabled={busy || previewing || count === 0}
            onClick={() => void handleArchive()}
          >
            {busy
              ? text("Archiving…", "正在归档…")
              : text(count > 0 ? `Archive ${count}` : "Archive", count > 0 ? `归档 ${count} 个` : "归档")}
          </Button>
        </DialogFooter>
      </DialogContent>
    </Dialog>
  );
}
