"use client";

import React, { useEffect, useState } from "react";
import { Terminal } from "lucide-react";

import { POPOVER_SURFACE } from "@/components/ui/menu/menu-styles";
import { useAppActivity, type AppBackgroundTask } from "@/lib/chat/run/app-activity";
import { useTranslation } from "@/lib/i18n";

export function formatRemaining(endsAt: number, nowSec: number, text: (en: string, zh: string) => string): string {
  const left = Math.max(0, Math.ceil(endsAt - nowSec));
  if (left <= 0) return text("due", "即将触发");
  const h = Math.floor(left / 3600);
  const m = Math.floor((left % 3600) / 60);
  const s = left % 60;
  if (h > 0) return text(`${h}h ${m}m left`, `剩余 ${h} 小时 ${m} 分`);
  if (m > 0) return text(s > 0 ? `${m}m ${s}s left` : `${m}m left`, s > 0 ? `剩余 ${m} 分 ${s} 秒` : `剩余 ${m} 分钟`);
  return text(`${s}s left`, `剩余 ${s} 秒`);
}

export function formatWaitingSummary(
  tasks: readonly AppBackgroundTask[],
  text: (en: string, zh: string) => string,
): string {
  const timers = tasks.filter((t) => t.kind === "timer");
  const commands = tasks.filter((t) => t.kind !== "timer");
  const parts: string[] = [];
  if (timers.length === 1) {
    parts.push(timers[0].label);
  } else if (timers.length > 1) {
    parts.push(text(`${timers.length} timers`, `${timers.length} 个计时器`));
  }
  if (commands.length === 1) {
    parts.push(
      timers.length > 0
        ? text("1 task running", "1 个任务运行中")
        : commands[0].label,
    );
  } else if (commands.length > 1) {
    parts.push(text(`${commands.length} tasks running`, `${commands.length} 个任务运行中`));
  }
  if (parts.length === 0) return text("Waiting for background task", "等待后台任务");
  return text(`Waiting for ${parts.join(", ")}`, `正在等待 ${parts.join("，")}`);
}

export function AppWaitingStatus({ sessionId }: { sessionId: string }) {
  const { text } = useTranslation();
  const activity = useAppActivity((s) => s.bySession[sessionId]);
  const [open, setOpen] = useState(false);
  const [nowSec, setNowSec] = useState(() => Date.now() / 1000);

  const tasks = activity?.tasks ?? [];
  const visible = Boolean(activity && tasks.length > 0 && activity.state === "waiting");
  const hasTimers = visible && tasks.some((t) => t.kind === "timer" && typeof t.ends_at === "number");

  useEffect(() => {
    if (!hasTimers || !open) return;
    let id: ReturnType<typeof setInterval> | null = null;
    const stop = () => {
      if (id !== null) {
        clearInterval(id);
        id = null;
      }
    };
    const start = () => {
      stop();
      if (typeof document !== "undefined" && document.hidden) return;
      id = setInterval(() => {
        if (typeof document !== "undefined" && document.hidden) return;
        setNowSec(Date.now() / 1000);
      }, 1000);
    };
    const onVisibility = () => {
      if (typeof document !== "undefined" && document.hidden) {
        stop();
      } else {
        setNowSec(Date.now() / 1000);
        start();
      }
    };
    start();
    if (typeof document !== "undefined") {
      document.addEventListener("visibilitychange", onVisibility);
    }
    return () => {
      stop();
      if (typeof document !== "undefined") {
        document.removeEventListener("visibilitychange", onVisibility);
      }
    };
  }, [hasTimers, open]);

  if (!visible) return null;

  const summary = formatWaitingSummary(tasks, text);

  return (
    <div
      className="relative mt-2 inline-flex flex-col items-start"
      onMouseEnter={() => { setNowSec(Date.now() / 1000); setOpen(true); }}
      onMouseLeave={() => setOpen(false)}
    >
      {open && (
        <div
          role="region"
          aria-label={text("Background Tasks", "后台任务")}
          className={`absolute bottom-full left-0 z-30 mb-2 min-w-[260px] max-w-[360px] rounded-lg px-3.5 py-2.5 ${POPOVER_SURFACE}`}
        >
          <div className="mb-2 text-fs-xs font-medium text-text-muted">
            {text("Background Tasks", "后台任务")}
          </div>
          <ul className="flex flex-col gap-2">
            {tasks.map((task) => (
              <li key={task.id} className="flex items-center gap-2 text-fs-sm text-text-primary">
                <Terminal size={14} className="shrink-0 text-text-muted" aria-hidden="true" />
                <span className="truncate">{task.label}</span>
                {task.kind === "timer" && typeof task.ends_at === "number" && (
                  <span className="ml-auto shrink-0 text-fs-xs text-text-muted">
                    {formatRemaining(task.ends_at, nowSec, text)}
                  </span>
                )}
              </li>
            ))}
          </ul>
        </div>
      )}
      <button
        type="button"
        className="inline-flex cursor-pointer items-center gap-1.5 border-0 bg-transparent p-0 text-fs-sm text-text-muted transition-colors hover:text-text-secondary"
        aria-expanded={open}
        onClick={() => {
          setNowSec(Date.now() / 1000);
          setOpen((v) => !v);
        }}
      >
        <span>{summary}</span>
      </button>
    </div>
  );
}
