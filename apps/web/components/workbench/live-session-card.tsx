"use client";

/**
 * Live Conversation (`session`) card on a Workbench board.
 *
 * Reuses OpenProgram's real pure-React chat transcript (`TranscriptRows`,
 * `useHistoryWindow`, `useRowWindow`, `useChatAreaStick`) and scoped
 * `<Composer />` inside `<SessionScopeProvider sid={sessionId}>`, without
 * touching the singleton `#chatView` DOM or the center tab store's `activeId`.
 * Each card uses its own `scrollKey` so multiple cards can even display the
 * same conversation side by side without fighting over scroll state.
 */

import { useEffect, useMemo, useRef, useState } from "react";
import { ExternalLink, MessageSquare, RefreshCw } from "lucide-react";
import { Composer } from "@/components/chat/composer";
import { BotStatus, BotTyping } from "@/components/chat/messages/bubbles/bot-message";
import { JumpLatestButton } from "@/components/chat/messages/list/jump-latest-button";
import { OperationStatusIndicator, PendingReplyIndicator, TranscriptSkeleton } from "@/components/chat/messages/list/rows/list-states";
import { TranscriptReadStatus, useTranscriptReadSettled } from "@/components/chat/messages/list/transcript-read-status";
import { TranscriptRows } from "@/components/chat/messages/list/transcript-rows";
import { BotViewContext } from "@/components/chat/messages/list/transcript-view-scope";
import { useChatAreaStick } from "@/components/chat/messages/list/use-chat-area-stick";
import { useHistoryWindow } from "@/components/chat/messages/list/use-history-window";
import { useRowWindow } from "@/components/chat/messages/list/use-row-window";
import { Button } from "@/components/ui/button";
import { Popover, PopoverContent, PopoverTrigger } from "@/components/ui/popover";
import { COMPOSER_RESERVE_SHRINK_EVENT, COMPOSER_TUCK_SHIFT_EVENT, composerSliding, visibleComposerHeight } from "@/lib/chat/history/chat-scroll";
import { HISTORY_PROTOCOL, holdsHistoryWindow, useSessionHistory } from "@/lib/chat/history/session-history";
import { operationStatusText } from "@/lib/chat/run/run-operation";
import { useBotTimeLabels, useBotView } from "@/lib/chat/transcript/use-bot-view";
import { useTranslation } from "@/lib/i18n";
import { requestSessionLoad } from "@/lib/runtime-bridge/session/session-load";
import { selectRow, useMessageIds, useSessionStore } from "@/lib/session-store";
import { SessionScopeProvider } from "@/lib/session-store/session-scope";
import { sessionCardTitle, type CanvasSessionNode } from "@/lib/workbench/live-cards";
import { cn } from "@/lib/utils";
import { SessionPickerContent } from "./live-card-pickers";
import styles from "./workbench-preview.module.css";

export function LiveSessionCard({
  node,
  projectId,
  live,
  editable,
  onUpdate,
  onOpenTab,
}: {
  node: CanvasSessionNode;
  projectId: string;
  live: boolean;
  editable?: boolean;
  onUpdate?: (patch: { sessionId: string; title?: string }) => void;
  onOpenTab?: (sessionId: string, title: string) => void;
}) {
  const { text } = useTranslation();
  const sessionId = node.sessionId?.trim() || "";
  const [headerPickerOpen, setHeaderPickerOpen] = useState(false);
  const [emptyPickerOpen, setEmptyPickerOpen] = useState(false);

  const conv = useSessionStore((s) => (sessionId ? s.conversations[sessionId] : undefined));
  const sessionsListed = useSessionStore((s) => s.sessionsListed);
  const ids = useMessageIds(sessionId || null);
  const readStatus = useSessionStore((s) => (sessionId ? s.transcriptReadStatus[sessionId] : undefined));
  const readSettled = useTranscriptReadSettled(sessionId || null);
  const loadingId = useSessionStore((s) => s.transcriptLoadingId);
  const historyLoaded = useSessionHistory((s) => Boolean(sessionId && s.pages[sessionId]));
  const isRunning = useSessionStore((s) => Boolean(sessionId && s.runningTasks[sessionId] != null));
  const runStartedAt = useSessionStore((s) => (sessionId ? s.runningTasks[sessionId]?.started_at : undefined));
  const operationText = useSessionStore((s) =>
    operationStatusText(sessionId ? s.runningTasks[sessionId] : null, text),
  );
  const lastId = ids.at(-1) ?? null;
  const lastRole = useSessionStore((s) =>
    !selectRow(sessionId || null, lastId)(s)?.steeringReplyId
      ? (selectRow(sessionId || null, lastId)(s)?.role ?? null)
      : null,
  );

  const paneRef = useRef<HTMLDivElement | null>(null);
  const areaRef = useRef<HTMLDivElement | null>(null);
  const columnRef = useRef<HTMLDivElement | null>(null);
  const composerHostRef = useRef<HTMLDivElement | null>(null);
  const scrollKey = sessionId ? `wb-session:${node.id}:${sessionId}` : null;

  useHistoryWindow(sessionId || null, Boolean(sessionId), areaRef, scrollKey);

  useEffect(() => {
    if (!sessionId) return;
    const read = () => requestSessionLoad({ action: "load_session", session_id: sessionId, history_version: HISTORY_PROTOCOL });
    if (!holdsHistoryWindow(useSessionHistory.getState().pages[sessionId])) read();
    const reconnect = (event: Event) => {
      if ((event as CustomEvent).detail?.connected) read();
    };
    window.addEventListener("op:browser-connection", reconnect);
    return () => window.removeEventListener("op:browser-connection", reconnect);
  }, [sessionId]);

  useEffect(() => {
    const host = composerHostRef.current;
    const pane = paneRef.current;
    if (!host || !pane) return;
    const target = host.firstElementChild as HTMLElement | null;
    if (!target) return;
    const apply = () => {
      if (composerSliding(target)) return;
      if (target.offsetHeight > 0) {
        const raw = Math.round(visibleComposerHeight(target));
        const value = raw + 20;
        const was = parseFloat(pane.style.getPropertyValue("--peer-composer-h"));
        if (value === was) return;
        if (value < was) pane.dispatchEvent(new Event(COMPOSER_RESERVE_SHRINK_EVENT, { bubbles: true }));
        pane.style.setProperty("--peer-composer-h", `${value}px`);
        pane.style.setProperty("--main-composer-height", `${raw}px`);
      }
    };
    apply();
    const ro = new ResizeObserver(apply);
    ro.observe(target);
    target.addEventListener(COMPOSER_TUCK_SHIFT_EVENT, apply);
    return () => {
      ro.disconnect();
      target.removeEventListener(COMPOSER_TUCK_SHIFT_EVENT, apply);
    };
  }, [sessionId, live]);

  const { showJump, jumpToLatest } = useChatAreaStick(scrollKey, lastId, true, {
    sessionId: sessionId || null,
    areaRef,
    columnRef,
  });
  const botView = useBotView(sessionId || null);
  const timeLabels = useBotTimeLabels(sessionId || null, ids, botView);
  const botContext = useMemo(() => (botView ? { breaks: timeLabels } : null), [botView, timeLabels]);
  const targets = useMemo(() => [], []);
  const { liveRows, notifyMeasured } = useRowWindow({
    viewKey: sessionId || null,
    chatKey: scrollKey,
    ids,
    paintRows: true,
    targets,
    areaRef,
  });

  const title = sessionCardTitle(conv?.title, node.title, text("Conversation", "对话"));
  const showPending = isRunning && lastRole === "user";
  const showSkeleton = Boolean(
    sessionId
    && ids.length === 0
    && !historyLoaded
    && !readSettled
    && (readStatus === "loading" || readStatus === "error" || readStatus === "disconnected" || (!readStatus && loadingId === sessionId)),
  );
  const sessionMissing = !sessionId || (
    ids.length === 0
    && !conv
    && sessionsListed
    && (readSettled || readStatus === "error")
  );

  const pickSession = (next: { id: string; title: string }) => {
    setHeaderPickerOpen(false);
    setEmptyPickerOpen(false);
    onUpdate?.({ sessionId: next.id, ...(next.title ? { title: next.title } : {}) });
  };

  return (
    <div className={styles.liveCard} data-live={live || undefined}>
      <div className={styles.liveCardBar}>
        <MessageSquare size={14} className={styles.liveCardGlyph} aria-hidden="true" />
        <span className={styles.liveCardTitle} data-tip={sessionId ? `${title} (${sessionId})` : title}>
          {title}
        </span>
        {isRunning && (
          <span
            className={styles.sessionStatusDot}
            role="status"
            aria-label={text("Running", "运行中")}
            data-tip={text("Running", "运行中")}
          />
        )}
        <div className="inline-flex shrink-0 items-center gap-0.5">
          {editable && onUpdate && !sessionMissing && (
            <Popover open={headerPickerOpen} onOpenChange={setHeaderPickerOpen}>
              <PopoverTrigger asChild>
                <button
                  type="button"
                  className={styles.liveCardIconBtn}
                  aria-label={text("Switch conversation", "切换对话")}
                  data-tip={text("Switch conversation", "切换对话")}
                  tabIndex={live ? 0 : -1}
                >
                  <RefreshCw size={14} aria-hidden="true" />
                </button>
              </PopoverTrigger>
              <PopoverContent
                align="end"
                sideOffset={6}
                collisionPadding={12}
                className="flex w-[min(320px,calc(100vw-64px))] min-w-[220px] flex-col gap-1 rounded-xl p-1"
              >
                <SessionPickerContent projectId={projectId} onPick={pickSession} />
              </PopoverContent>
            </Popover>
          )}
          {onOpenTab && sessionId && !sessionMissing && (
            <button
              type="button"
              className={styles.liveCardIconBtn}
              aria-label={text("Open in tab", "在标签页打开")}
              data-tip={text("Open in tab", "在标签页打开")}
              tabIndex={live ? 0 : -1}
              onClick={() => onOpenTab(sessionId, title)}
            >
              <ExternalLink size={14} aria-hidden="true" />
            </button>
          )}
        </div>
      </div>

      {sessionMissing ? (
        <div className={styles.sessionEmpty}>
          <MessageSquare size={24} aria-hidden="true" />
          <span>{text("Session not found or deleted.", "对话不存在或已被删除。")}</span>
          {editable && onUpdate && (
            <Popover open={emptyPickerOpen} onOpenChange={setEmptyPickerOpen}>
              <PopoverTrigger asChild>
                <Button type="button" variant="elevated" size="sm" tabIndex={live ? 0 : -1}>
                  {text("Pick another conversation", "选择其他对话")}
                </Button>
              </PopoverTrigger>
              <PopoverContent
                align="center"
                sideOffset={6}
                collisionPadding={12}
                className="flex w-[min(320px,calc(100vw-64px))] min-w-[220px] flex-col gap-1 rounded-xl p-1"
              >
                <SessionPickerContent projectId={projectId} onPick={pickSession} />
              </PopoverContent>
            </Popover>
          )}
        </div>
      ) : (
        <div
          ref={paneRef}
          className={cn("peer-session-pane", styles.sessionCardPane)}
          style={live ? undefined : { pointerEvents: "none" }}
        >
          <TranscriptReadStatus sessionId={sessionId} />
          <div
            ref={areaRef}
            tabIndex={live ? 0 : -1}
            className="chat-area peer-session-area"
            style={{ flex: 1, minHeight: 0, minWidth: 0, overflowY: "auto" }}
          >
            <div ref={columnRef} className="chat-messages" style={{ minWidth: 0, minHeight: "100%" }}>
              {showSkeleton ? (
                <TranscriptSkeleton sessionId={sessionId} />
              ) : ids.length === 0 ? (
                <div className={styles.sessionEmpty}>
                  {readStatus === "error" || readStatus === "disconnected" || !historyLoaded
                    ? null
                    : text("Send a message to start", "发送消息以开始对话")}
                </div>
              ) : (
                <BotViewContext.Provider value={botContext}>
                  <TranscriptRows
                    sessionId={sessionId}
                    viewKey={sessionId}
                    ids={ids}
                    chatKey={scrollKey}
                    liveRows={liveRows}
                    areaRef={areaRef}
                    onMeasured={notifyMeasured}
                  />
                </BotViewContext.Provider>
              )}
              {operationText ? (
                botView ? <BotStatus label={operationText} /> : <OperationStatusIndicator label={operationText} timestamp={runStartedAt} />
              ) : showPending ? (
                botView ? <BotTyping /> : <PendingReplyIndicator timestamp={runStartedAt} />
              ) : null}
              <div data-turn-stage="" aria-hidden="true" style={{ flex: "none", height: 0 }} />
            </div>
          </div>
          <JumpLatestButton
            visible={live && showJump && ids.length > 0}
            isRunning={isRunning}
            onJump={jumpToLatest}
          />
          {live && (
            <div ref={composerHostRef} className="peer-session-composer-host">
              <SessionScopeProvider sid={sessionId}>
                <Composer sessionId={sessionId} />
              </SessionScopeProvider>
            </div>
          )}
        </div>
      )}
    </div>
  );
}
