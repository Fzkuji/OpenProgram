"use client";

/**
 * The research of a conversation above its input box: the plan that waits
 * for the person, what is searched and read while the agent works, against
 * the limits, and the report when it is written. The agent's turn itself is
 * stopped with the composer's own Stop button.
 */
import { lazy, Suspense, useState } from "react";
import { X } from "lucide-react";

import { Button } from "@/components/ui/button";
import { confirmAction } from "@/components/ui/confirm-dialog";
import { Spinner } from "@/components/ui/spinner";
import { SolarIcon } from "@/components/solar-icons";
import { SECONDS, useNow } from "@/lib/clock/use-now";
import { showToast } from "@/lib/format-utils/toast";
import { useTranslation } from "@/lib/i18n";
import { navigate } from "@/lib/nav/navigate";
import {
  activityText, changeResearch, dismiss, isDismissed, progressParts, reasonText, reportPath, statusText, useSessionResearch,
  type Research,
} from "@/lib/research/research-state";
import styles from "./research.module.css";

const ResearchDialog = lazy(() => import("./research-dialog").then((m) => ({ default: m.ResearchDialog })));

/** `onCommand` sends a command as this composer's message, so the turn runs with what is chosen here. */
export function ResearchBar({ sessionId, onCommand }: { sessionId: string | null; onCommand: (command: string) => void }) {
  const research = useSessionResearch(sessionId);
  if (!sessionId || !research || research.status === "cancelled") return null;
  return <Bar key={research.id} sessionId={sessionId} research={research} onCommand={onCommand} />;
}

function Bar({ sessionId, research, onCommand }: { sessionId: string; research: Research; onCommand: (command: string) => void }) {
  const { text } = useTranslation();
  const [dialog, setDialog] = useState(false);
  const [busy, setBusy] = useState(false);
  const [closed, setClosed] = useState<number | null>(null);
  const now = useNow(research.active_since ? SECONDS : null, (research.active_since ?? 0) * 1000);
  const { status } = research;
  const working = status === "planning" || status === "researching" || status === "writing";
  if (status === "done" && (closed === (research.report?.version ?? 0) || isDismissed(research))) return null;

  async function change(body: Record<string, unknown>) {
    setBusy(true);
    try {
      await changeResearch(sessionId, research.id, body, text);
    } catch (error) {
      showToast(error instanceof Error ? error.message : String(error), { tone: "error", sessionId });
    } finally {
      setBusy(false);
    }
  }

  async function end() {
    const sure = await confirmAction({
      title: text("End this research without a report?", "结束这项研究，不写报告？"),
      description: text("The sources read so far stay on its page.", "目前已阅读的来源会保留在研究页面中。"),
      confirmLabel: text("End research", "结束研究"),
    });
    if (sure) await change({ action: "cancel" });
  }

  const questions = research.plan?.questions ?? [];
  const showsProgress = status !== "planned" && status !== "planning" && status !== "done";
  const reason = reasonText(research, text);
  const open = () => navigate(reportPath(sessionId, research.id));

  return (
    <section className={styles.card} aria-label={text("Research", "研究")} data-research-status={status}>
      <div className="flex min-w-0 flex-wrap items-center gap-x-2 gap-y-1">
        <div className="flex min-w-0 flex-[1_1_220px] items-center gap-2">
          {working && research.active_since ? <Spinner /> : <SolarIcon name="book-2" size={16} aria-hidden="true" />}
          <span className={styles.state} role="status">{statusText(research, text)}</span>
          <span className={styles.title} data-tip={research.title}>{research.title}</span>
        </div>
        <div className="ml-auto flex flex-wrap gap-1">
          {status === "planned" ? <>
            <Button variant="ghost" size="sm" disabled={busy} onClick={() => void end()}>{text("End", "结束")}</Button>
            <Button variant="elevated" size="sm" onClick={() => setDialog(true)}>{text("Change…", "修改…")}</Button>
            <Button size="sm" onClick={() => onCommand("/research start")}>{text("Start research", "开始研究")}</Button>
          </> : null}
          {status === "researching" ? <>
            <Button variant="ghost" size="sm" onClick={() => setDialog(true)}>{text("Limits…", "上限…")}</Button>
            <Button variant="elevated" size="sm" disabled={busy || !research.source_count} onClick={() => void change({ action: "finish" })}>
              {text("Write the report now", "现在写报告")}
            </Button>
          </> : null}
          {status === "stopped" ? <>
            <Button variant="ghost" size="sm" disabled={busy} onClick={() => void end()}>{text("End", "结束")}</Button>
            <Button variant="ghost" size="sm" onClick={() => setDialog(true)}>{text("Change…", "修改…")}</Button>
            {research.source_count ? (
              <Button variant="elevated" size="sm" onClick={() => onCommand("/research finish")}>{text("Write the report", "写报告")}</Button>
            ) : null}
            <Button size="sm" onClick={() => onCommand("/research continue")}>{text("Continue", "继续")}</Button>
          </> : null}
          {status === "done" || (showsProgress && research.source_count) ? (
            <Button variant={status === "done" ? "default" : "ghost"} size="sm" onClick={open}>
              {status === "done" ? text("Open the report", "打开报告") : text("Sources", "来源")}
            </Button>
          ) : null}
          {status === "done" ? (
            <Button variant="ghost" size="icon-sm" aria-label={text("Close this line", "关闭此行")} onClick={() => {
              dismiss(research);
              setClosed(research.report?.version ?? 0);
            }}><X aria-hidden="true" /></Button>
          ) : null}
        </div>
      </div>
      {reason ? <p className={styles.warn}>{reason}</p> : null}
      {status === "planned" ? (
        <ol className={styles.questions}>{questions.map((question, index) => <li key={index}>{question}</li>)}</ol>
      ) : null}
      {status === "planned" ? <p className={styles.muted}>{limitsText(research, text)}</p> : null}
      {showsProgress ? <p className={styles.muted}>{progressParts(research, now, text).join(" · ")}</p> : null}
      {working && activityText(research, text) ? <p className={`${styles.muted} truncate`}>{activityText(research, text)}</p> : null}
      {status === "done" && research.report ? (
        <p className={styles.muted}>
          {text(
            `${research.report.cited} sources cited · ${research.report.unsourced_count} statements without a source`,
            `引用 ${research.report.cited} 个来源 · ${research.report.unsourced_count} 句陈述无来源`,
          )}
        </p>
      ) : null}
      {dialog ? <Suspense><ResearchDialog sessionId={sessionId} research={research} onClose={() => setDialog(false)} /></Suspense> : null}
    </section>
  );
}

function limitsText(research: Research, text: (en: string, zh: string) => string): string {
  const { minutes, sources, cost_usd: cost } = research.limits;
  const parts = [
    minutes ? text(`${minutes} minutes`, `${minutes} 分钟`) : "",
    sources ? text(`${sources} sources`, `${sources} 个来源`) : "",
    cost ? `$${cost}` : "",
  ].filter(Boolean);
  return parts.length ? text(`At most ${parts.join(", ")}; then the report is written.`, `最多 ${parts.join("、")}，之后写报告。`)
    : text("No limits.", "没有上限。");
}
