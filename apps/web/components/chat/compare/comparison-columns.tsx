"use client";

/**
 * A sent comparison under its message: one column per model with its reply,
 * status, time, tokens and cost, and what can be done with it: stop it, ask
 * again, ask another model in its place, go on from its reply. Once a reply
 * was taken over, or the conversation went on, one line stands for it, and
 * the reply of the branch shown is drawn as any other.
 *
 * Each reply is a transcript row: of the conversation's own view for the
 * column it shows, else of that branch's view (cards/sub-agent-transcript.tsx).
 */
import { useCallback, useEffect, useMemo, useState } from "react";
import { ChevronDown, ChevronUp, CornerDownRight, RotateCcw, Square } from "lucide-react";

import { Badge } from "@/components/ui/badge";
import { Button } from "@/components/ui/button";
import { CopyButton } from "@/components/ui/copy-button";
import {
  DropdownMenu, DropdownMenuContent, DropdownMenuItem, DropdownMenuTrigger,
} from "@/components/ui/dropdown-menu";
import { MenuRow } from "@/components/ui/menu/menu-parts";
import { MENU_PANEL, itemCls } from "@/components/ui/menu/menu-styles";
import { Spinner } from "@/components/ui/spinner";
import { HoverTip } from "@/components/ui/tooltip";
import { useAgentModels } from "@/components/agents/model-picker";
import {
  columnFacts, readComparison, retryColumn, showComparison, stopComparison, takeColumn, takenOf, useCompare, withoutReply,
  type ComparedColumn, type Comparison, type Text,
} from "@/lib/chat/compare/compare-models";
import { comparisonShown } from "@/lib/chat/compare/shown";
import { isSettled } from "@/lib/chat/transcript/model/row-status";
import { subAgentChatKey } from "@/lib/chat/transcript/sub-agent-transcripts";
import { useNow } from "@/lib/clock/use-now";
import { formatEffortLabel } from "@/lib/effort/effort-color";
import { ELAPSED_CADENCE } from "@/lib/format-utils/elapsed";
import { useTranslation } from "@/lib/i18n";
import { isAuto } from "@/lib/models/auto-model";
import { isHarnessProvider } from "@/lib/models/harnesses";
import { selectRow, useSessionStore, type ChatMsg } from "@/lib/session-store";
import { cn } from "@/lib/utils";

import { useBranchRows } from "../messages/cards/sub-agent-transcript";
import { MessageRow } from "../messages/list/rows/message-rows";
import { TranscriptScopeContext, type TranscriptScope } from "../messages/list/transcript-view-scope";
import styles from "./compare.module.css";

/** How long to wait before asking again for a column whose reply has ended
 *  while the Worker is still settling it. */
const SETTLE_MS = [300, 1200, 4000];
/** How often a comparison is read while a model answers: nothing announces that a
 *  model on a branch that is not shown has ended. */
const RUNNING_MS = 5000;

export function ComparisonColumns({ msg, sessionId }: { msg: ChatMsg; sessionId: string }) {
  const { text } = useTranslation();
  const compare = msg.compare!;
  const comparison = useCompare((s) => s.states[compare.id]?.comparison);
  const online = useSessionStore((s) => s.wsStatus === "open");
  const shown = useCompare((s) => s.shown[msg.id]);
  const taken = useCompare((s) => takenOf(s, compare));
  const open = useSessionStore((s) => comparisonShown(s, sessionId, msg, taken, shown));
  // A column added, asked again or taken over in another window changes the message's row.
  const stamp = JSON.stringify(compare);
  const [unread, setUnread] = useState(false);
  const read = useCallback(() => {
    void readComparison(sessionId, msg.id).then((found) => setUnread(!found));
  }, [sessionId, msg.id]);
  const question = online ? [sessionId, msg.id, stamp].join("\n") : null;
  const [asked, setAsked] = useState(question);
  if (asked !== question) {
    setAsked(question);
    if (question !== null) setUnread(false);
  }
  useEffect(() => { if (question !== null) read(); }, [question, read]);

  const columns = comparison?.columns ?? [];
  const running = columns.filter((column) => column.status === "running").length;
  const answering = running > 0;
  useEffect(() => {
    if (!online || !answering) return;
    const poll = () => {
      if (typeof document !== "undefined" && document.hidden) return;
      void readComparison(sessionId, compare.id);
    };
    const timer = setInterval(poll, RUNNING_MS);
    const onVisibility = () => {
      if (typeof document !== "undefined" && !document.hidden) void readComparison(sessionId, compare.id);
    };
    if (typeof document !== "undefined") document.addEventListener("visibilitychange", onVisibility);
    return () => {
      clearInterval(timer);
      if (typeof document !== "undefined") document.removeEventListener("visibilitychange", onVisibility);
    };
  }, [online, answering, sessionId, compare.id]);
  const current = columns.find((column) => column.msg_id === msg.id);
  const count = columns.length || compare.columns?.length || 0;
  if (!comparison && !count) return null;

  return (
    <section className={styles.comparison} aria-label={text("Compared models", "模型比较")} data-comparison={compare.id}>
      <div className={styles.bar}>
        <span role="status">
          {running
            ? text(`${running} of ${count} models are answering`, `${count} 个模型中 ${running} 个正在回答`)
            : open || !current
              ? text(`${count} models`, `${count} 个模型`)
              : text(`${count} models compared, going on with ${current.name}`, `比较了 ${count} 个模型，从 ${current.name} 继续`)}
        </span>
        {comparison && open ? (
          <span>{comparison.tools === "read_only" ? text("· read-only tools", "· 只读工具") : text("· no tools", "· 不使用工具")}</span>
        ) : null}
        {running ? (
          <Button variant="ghost" size="xs" onClick={() => void stopComparison(sessionId, compare.id)}>
            <Square aria-hidden="true" />{text("Stop all", "全部停止")}
          </Button>
        ) : null}
        {comparison ? (
          <Button variant="ghost" size="xs" aria-expanded={open} onClick={() => showComparison(msg.id, !open)}>
            {open ? <ChevronUp aria-hidden="true" /> : <ChevronDown aria-hidden="true" />}
            {open ? text("Hide the comparison", "收起比较") : text("Show all replies", "显示全部回复")}
          </Button>
        ) : null}
      </div>
      {!open ? null : !comparison ? (unread ? (
        <p className={styles.muted} role="alert">
          {text("The replies could not be read.", "无法读取这些回复。")}
          <Button variant="link" size="xs" onClick={() => { setUnread(false); read(); }}>{text("Try again", "重试")}</Button>
        </p>
      ) : <Spinner />) : (
        <div className={styles.columns}>
          {columns.map((column, index) => (
            <Column key={column.msg_id ?? index} column={column} index={index} comparison={comparison}
              sessionId={sessionId} shownBranch={column.msg_id === msg.id} text={text} />
          ))}
        </div>
      )}
    </section>
  );
}

function Facts({ column, text }: { column: ComparedColumn; text: Text }) {
  const running = column.status === "running" && Boolean(column.started_at);
  const now = useNow(running ? ELAPSED_CADENCE : null, (column.started_at ?? 0) * 1000);
  return <p className={styles.facts}>{columnFacts(column, now, text)}</p>;
}

function Column({ column, index, comparison, sessionId, shownBranch, text }: {
  column: ComparedColumn;
  index: number;
  comparison: Comparison;
  sessionId: string;
  /** The conversation shows this column's branch now. */
  shownBranch: boolean;
  text: Text;
}) {
  const running = column.status === "running";
  const taken = comparison.taken === index;
  const viewKey = shownBranch || !column.reply_id ? sessionId : subAgentChatKey(sessionId, column.reply_id);
  const reply = useSessionStore(selectRow(viewKey, column.reply_id));
  const settled = Boolean(reply && isSettled(reply.status));
  // The row says that the reply ended; its cost and final status come from the Worker.
  useEffect(() => {
    if (!running || !settled) return;
    const timers = SETTLE_MS.map((wait) => setTimeout(() => void readComparison(sessionId, comparison.id), wait));
    return () => timers.forEach(clearTimeout);
  }, [running, settled, sessionId, comparison.id]);

  const answered = column.status === "done" || running || Boolean(column.status !== "failed" && reply?.content?.trim());
  return (
    <article className={styles.column} data-taken={taken ? "" : undefined} data-status={column.status} aria-label={column.name}>
      <header className="flex min-w-0 items-center gap-1.5 pl-3 pr-2 pt-2">
        {running ? <Spinner /> : null}
        <span className={styles.name} data-tip={column.model}>{column.name}</span>
        {column.effort ? <Badge variant="secondary">{formatEffortLabel(column.effort)}</Badge> : null}
      </header>
      <Facts column={column} text={text} />
      <div className={styles.body}>
        {!column.reply_id ? (
          <p className={styles.muted}>{withoutReply(column, text)}</p>
        ) : shownBranch ? <Reply sessionId={sessionId} viewKey={viewKey} id={column.reply_id} />
          : <OtherBranchReply sessionId={sessionId} viewKey={viewKey} id={column.reply_id} running={running} without={withoutReply(column, text)} />}
      </div>
      <footer className="flex flex-wrap items-center gap-1 px-2 pb-2 pt-1">
        {running ? (
          <Button variant="ghost" size="xs" onClick={() => void stopComparison(sessionId, comparison.id, index)}>
            <Square aria-hidden="true" />{text("Stop", "停止")}
          </Button>
        ) : null}
        {!answered || !column.reply_id ? null : taken && shownBranch ? (
          <Badge variant="secondary">{text("Going on from here", "从这里继续")}</Badge>
        ) : (
          <HoverTip label={text(
            "The conversation goes on from this reply, with this model. The others stay as branches.",
            "对话从这条回复继续，并使用这个模型。其他回复保留为分支。",
          )}>
            <Button variant="elevated" size="xs" onClick={() => void takeColumn(sessionId, comparison.id, index)}>
              <CornerDownRight aria-hidden="true" />{text("Continue with this reply", "从这条回复继续")}
            </Button>
          </HoverTip>
        )}
        {running ? null : <AskAgain column={column} index={index} comparison={comparison} sessionId={sessionId} text={text} />}
        {reply?.content ? <CopyButton value={reply.content} label={text("Copy the reply", "复制回复")} /> : null}
      </footer>
    </article>
  );
}

/** Ask the same model again, or another one in its place. */
function AskAgain({ column, index, comparison, sessionId, text }: {
  column: ComparedColumn; index: number; comparison: Comparison; sessionId: string; text: Text;
}) {
  const { models } = useAgentModels();
  const compared = new Set(comparison.columns.map((item) => item.model));
  const others = models.filter((row) => !isAuto(row.provider) && !isHarnessProvider(row.provider) && !compared.has(`${row.provider}/${row.id}`));
  return (
    <DropdownMenu>
      <DropdownMenuTrigger asChild>
        <Button variant="ghost" size="xs"><RotateCcw aria-hidden="true" />{text("Ask again", "重新提问")}</Button>
      </DropdownMenuTrigger>
      <DropdownMenuContent align="start" className={cn(MENU_PANEL, "z-(--z-popover) max-h-80 max-w-[320px] overflow-auto")}>
        <DropdownMenuItem className={itemCls(false)} onSelect={() => void retryColumn(sessionId, comparison.id, index)}>
          <MenuRow label={text(`Ask ${column.name} again`, `重新询问 ${column.name}`)} />
        </DropdownMenuItem>
        {others.map((row) => (
          <DropdownMenuItem key={`${row.provider}/${row.id}`} className={itemCls(false)}
            onSelect={() => void retryColumn(sessionId, comparison.id, index, { model: `${row.provider}/${row.id}` })}>
            <MenuRow label={text(`Ask ${row.name || row.id} instead`, `改问 ${row.name || row.id}`)} />
          </DropdownMenuItem>
        ))}
      </DropdownMenuContent>
    </DropdownMenu>
  );
}

/** The reply row alone: its message stands above the columns, and what came
 *  after it on its branch belongs to that branch. */
function Reply({ sessionId, viewKey, id }: { sessionId: string; viewKey: string; id: string }) {
  const scope = useMemo<TranscriptScope>(() => ({ sessionId, viewKey, embedded: true }), [sessionId, viewKey]);
  return <TranscriptScopeContext.Provider value={scope}><MessageRow id={id} /></TranscriptScopeContext.Provider>;
}

/** `without` stands there while the branch has no reply. */
function OtherBranchReply({ sessionId, viewKey, id, running, without }: {
  sessionId: string; viewKey: string; id: string; running: boolean; without: string;
}) {
  const read = useBranchRows(sessionId, id, { headId: id, awaited: running });
  const held = useSessionStore((s) => Boolean(selectRow(viewKey, id)(s)));
  if (held) return <Reply sessionId={sessionId} viewKey={viewKey} id={id} />;
  return read ? <p className={styles.muted}>{without}</p> : <Spinner />;
}
