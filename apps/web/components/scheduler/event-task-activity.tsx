"use client";

/** An event task's checks in its window: the last and the next one, what waits, and
 *  the list of what started it and why something did not. */
import { useEffect, useState } from "react";
import { Play, RefreshCw } from "lucide-react";

import { recentTime } from "@/components/right-sidebar/running/running-format";
import { Button } from "@/components/ui/button";
import { DelayedLoading } from "@/components/ui/delayed-skeleton";
import { useTranslation } from "@/lib/i18n";
import { checkNow, readState, runNewest } from "./event-task-api";
import { activityDetail, activityWords, type EventState } from "./event-task-model";
import styles from "./scheduler-page.module.css";

const READ_AGAIN_MS = 10_000;

/** Another task or language starts afresh: the caller gives it a key of both. */
export function EventTaskActivity({ taskId, enabled, checked }: {
  taskId: string;
  enabled: boolean;
  /** The task is checked at intervals; a chat message arrives by itself. */
  checked: boolean;
}) {
  const { text, locale } = useTranslation();
  const zh = locale === "zh";
  const [state, setState] = useState<EventState | null>(null);
  const [working, setWorking] = useState<"" | "check" | "run">("");
  const [said, setSaid] = useState<{ text: string; failed: boolean } | null>(null);

  // Read while the window is open: a check goes on in the background.
  useEffect(() => {
    const controller = new AbortController();
    let timer = 0;
    const read = async () => {
      try {
        setState(await readState(taskId, zh, controller.signal));
      } catch (reason) {
        if (controller.signal.aborted) return;
        console.warn("[scheduler] event state not read", reason);
      }
      if (!controller.signal.aborted) timer = window.setTimeout(() => void read(), READ_AGAIN_MS);
    };
    void read();
    return () => { controller.abort(); window.clearTimeout(timer); };
  }, [taskId, zh]);

  async function act(what: "check" | "run") {
    setWorking(what);
    setSaid(null);
    try {
      const next = await (what === "check" ? checkNow : runNewest)(taskId, zh);
      if (next.busy) { setSaid({ text: text("A check is going on.", "正在检查。"), failed: false }); return; }
      setState(next);
      if (!next.error) {
        setSaid({ failed: false, text: next.started_now
          ? text(`Started a run for ${next.started_now} ${next.started_now === 1 ? "event" : "events"}.`, `已为 ${next.started_now} 个事件启动运行。`)
          : next.waiting ? text("Events are waiting to run.", "有事件正在等待运行。") : text("Nothing new.", "没有新内容。") });
      }
    } catch (reason) {
      setSaid({ text: reason instanceof Error ? reason.message : String(reason), failed: true });
    } finally {
      setWorking("");
    }
  }

  const facts = state && [
    checked && (state.checked_at ? text(`Checked ${recentTime(state.checked_at, text)}`, `上次检查 ${recentTime(state.checked_at, text)}`) : enabled ? text("First check soon", "即将进行首次检查") : ""),
    checked && enabled && state.next_check ? text(`next ${recentTime(state.next_check, text)}`, `下次 ${recentTime(state.next_check, text)}`) : "",
    text(`${state.runs_last_hour} of ${state.most_runs} runs this hour`, `本小时已运行 ${state.runs_last_hour}/${state.most_runs} 次`),
    state.waiting ? text(`${state.waiting} waiting`, `${state.waiting} 个等待中`) : "",
  ].filter(Boolean).join(" · ");

  return (
    <section aria-label={text("What started it", "触发记录")} className="flex min-h-0 flex-col gap-[8px]">
      <div className="flex flex-wrap items-center gap-[8px]">
        {checked && <Button variant="elevated" size="sm" disabled={!enabled || !!working} onClick={() => void act("check")}><RefreshCw aria-hidden />{working === "check" ? text("Checking…", "检查中…") : text("Check now", "立即检查")}</Button>}
        {checked && <Button variant="elevated" size="sm" disabled={!!working} onClick={() => void act("run")}><Play aria-hidden />{working === "run" ? text("Starting…", "启动中…") : text("Run with the newest", "用最新内容运行")}</Button>}
      </div>
      {facts && <p className={styles.calendarNote}>{facts}</p>}
      {state?.error && <p className={styles.error} role="alert">{state.error[zh ? 1 : 0]}</p>}
      {said && <p className={said.failed ? styles.error : styles.calendarNote} role={said.failed ? "alert" : "status"}>{said.text}</p>}
      {!state ? <DelayedLoading loading delayMs={300} rows={3} /> : (state.activity ?? []).length === 0 ? (
        <p className={styles.calendarNote}>{text("Nothing has happened yet.", "还没有发生任何事件。")}</p>
      ) : (
        <ol className="m-0 flex max-h-[240px] list-none flex-col gap-[8px] overflow-y-auto p-0">
          {(state.activity ?? []).map((row, index) => (
            <li key={`${row.at}-${index}`} className="flex gap-[10px] text-fs-sm">
              <time className="w-[88px] shrink-0 text-text-secondary">{recentTime(row.at, text)}</time>
              <span className="min-w-0 [overflow-wrap:anywhere]">
                <span className={row.what === "failed" || row.what === "refused" ? "text-destructive" : row.what === "passed" ? "text-text-secondary" : "text-text-primary"}>{activityWords(row, text)}</span>
                {activityDetail(row, text) && <span className="block text-fs-xs text-text-secondary">{activityDetail(row, text)}</span>}
              </span>
            </li>
          ))}
        </ol>
      )}
    </section>
  );
}
