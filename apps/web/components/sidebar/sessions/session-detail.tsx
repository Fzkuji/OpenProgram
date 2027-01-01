"use client";

import { memo, useCallback, useEffect, useLayoutEffect, useRef, useState, useSyncExternalStore, type ReactNode, type RefObject } from "react";
import { ChevronDown } from "lucide-react";
import { keepPreviousData, useQuery } from "@tanstack/react-query";

import { doingOf, doingWords } from "@/components/chat/messages/execution/doing";
import {
  filterUnreconciledPreparing,
  useSessionToolPreparing,
  type ToolPreparingEntry,
} from "@/lib/chat/tool-preparing";
import { AgentMark } from "@/components/chat/top-bar/chips/model-mark";
import { MachineIcon, useMachineName } from "@/components/machines/machine-icon";
import { useAppActivity, type AppActivity } from "@/lib/chat/run/app-activity";
import { isCompacting } from "@/lib/chat/run/run-operation";
import { isLive } from "@/lib/chat/transcript/model/row-status";
import { runningConversations, subscribeRunningConversations } from "@/lib/chat/run/running-conversations";
import { AGO, watchNow } from "@/lib/clock/use-now";
import { ELAPSED_CADENCE, formatElapsed } from "@/lib/format-utils/elapsed";
import { decodeHtmlEntities, stripPreviewMarkdown } from "@/lib/format-utils/inline-text";
import { useTranslation } from "@/lib/i18n";
import { agoText, timeOf, type Text } from "@/lib/i18n/format";
import { LOCAL_ID, ensureMachines, findMachine, useMachines } from "@/lib/machines/store";
import { agentName, gatewayModel, listedModel } from "@/lib/models/harnesses";
import { wsRequest } from "@/lib/net/ws/ws-request";
import { useSessionStore } from "@/lib/session-store";
import type { AssistantBlock, ConvSummary } from "@/lib/session-store";
import { conversationState, stateWords } from "@/lib/session-store/conversation-state";
import { conversationRows } from "@/lib/session-store/conversation-table";
import { activityTs } from "@/lib/session-store/conversation-views";
import { readCachedLocalHarnesses } from "@/lib/session-store/session-ui-snapshot";
import { readLocal, writeLocal } from "@/lib/storage/local-storage";
import { readAheadOfOpening } from "@/lib/tabs/navigation/preload-session";
import { MovesOn } from "../moves";
import styles from "../sidebar.module.css";
import { useWideList } from "../use-wide-list";
import { labelFor, type LegacyConv } from "./helpers";
import { StateDot } from "./state-dot";

const DETAIL_LINE = "flex h-[18px] min-w-0 items-center gap-1.5";
const DETAIL_ICON = "-ml-7 mr-1.5 flex w-4 flex-none justify-center";

/** The pointer rests this long on a chat before its details take the place:
 *  crossing the list to somewhere else shows nothing on the way. */
const SHOW_AFTER_MS = 80;
/** After the pointer left the list, the open chat's come back. */
const BACK_AFTER_MS = 250;
/** Where a synced chat also lives, by its source. */
const ALSO_IN: Record<string, string> = {
  codex: "ChatGPT", "claude-code": "Claude Code", "deepseek-harness": "DeepSeek Harness",
  antigravity: "Antigravity", cursor: "Cursor", hermes: "Hermes",
};
/** How often a running chat's details are read again. One whose reply this
 *  page holds says from that reply what it is doing, so it asks less often. */
const REFRESH_MS = 5000;
const REFRESH_HELD_MS = 10_000;
const FOLDED_KEY = "openprogram.sidebar-detail-folded";
let foldedNow: boolean | null = null;
const foldListeners = new Set<() => void>();
const readFolded = (): boolean => foldedNow ??= readLocal(FOLDED_KEY) === "1";
function watchFolded(listener: () => void): () => void {
  foldListeners.add(listener);
  return () => { foldListeners.delete(listener); };
}
function setFolded(folded: boolean): void {
  foldedNow = folded;
  writeLocal(FOLDED_KEY, folded ? "1" : "0");
  for (const listener of foldListeners) listener();
}

/** A low window keeps its room for the list: there the details are their first line alone. */
const LOW_WINDOW = "(max-height: 620px)";
const isLow = (): boolean => window.matchMedia?.(LOW_WINDOW).matches ?? false;
function watchLow(listener: () => void): () => void {
  const query = window.matchMedia?.(LOW_WINDOW);
  query?.addEventListener("change", listener);
  return () => query?.removeEventListener("change", listener);
}

/** What `get_session_glance` answers (websocket_actions/session/glance.py). */
interface Glance {
  session_id: string;
  turns: number;
  prompt: string;
  reply: string;
  started_at?: number | null;
  completed_at?: number | null;
  /** Of an answer that is being written, its open calls and its last block; else null. */
  now?: AssistantBlock[] | null;
  steps?: { title: string; done: number; total: number; current: string } | null;
  question?: string;
}

type DetailClickRef = RefObject<((event: MouseEvent) => void) | null>;

const ITEM = "[data-conv-row], [data-square]";
const idOf = (item: HTMLElement) => item.dataset.square ?? item.dataset.convRow!;

/** The chat the pointer rests on in the list, or the keyboard is on; null
 *  for neither. One set of listeners for the whole list: a row or square has
 *  nothing of its own to mount. */
function usePointedChat(detailClickRef: DetailClickRef): string | null {
  const [pointed, setPointed] = useState<string | null>(null);
  useEffect(() => {
    const list = document.getElementById("convList");
    if (!list) return;
    const canHover = window.matchMedia("(hover: hover)");
    let timer: number | undefined;
    let next: string | null = null;
    let hovered: string | null = null;
    const point = (id: string | null) => {
      if (id === next) return;
      next = id;
      window.clearTimeout(timer);
      timer = window.setTimeout(() => setPointed(id), id ? SHOW_AFTER_MS : BACK_AFTER_MS);
    };
    const over = (event: PointerEvent) => {
      if (event.pointerType === "touch" || !canHover.matches || document.querySelector("[data-dragging]")) return;
      // Between two chats the last one stays: the gaps are a few pixels wide.
      const item = (event.target as Element).closest<HTMLElement>(ITEM);
      if (item) {
        hovered = idOf(item);
        point(hovered);
      }
    };
    // A native list listener runs before React handles the row click at its
    // root. Let the same React event select the row and show its details.
    const pick = (event: MouseEvent) => {
      if (!hovered || ("pointerType" in event && event.pointerType === "touch")) return;
      const item = (event.target as Element).closest<HTMLElement>(ITEM);
      if (!item || idOf(item) !== hovered) return;
      window.clearTimeout(timer);
      next = hovered;
      setPointed(hovered);
    };
    const leave = () => { hovered = null; point(null); };
    const blur = () => point(null);
    const focus = (event: FocusEvent) => {
      const target = event.target as Element;
      const item = target.matches(":focus-visible") ? target.closest<HTMLElement>(ITEM) : null;
      if (item) point(idOf(item));
    };
    list.addEventListener("pointerover", over);
    list.addEventListener("pointerleave", leave);
    list.addEventListener("focusin", focus);
    list.addEventListener("focusout", blur);
    detailClickRef.current = pick;
    return () => {
      window.clearTimeout(timer);
      list.removeEventListener("pointerover", over);
      list.removeEventListener("pointerleave", leave);
      list.removeEventListener("focusin", focus);
      list.removeEventListener("focusout", blur);
      detailClickRef.current = null;
    };
  }, [detailClickRef]);
  return pointed;
}

const newest = (rows: readonly ConvSummary[]): string | null =>
  rows.reduce<ConvSummary | null>((best, row) => row.archived || (best && activityTs(best) >= activityTs(row)) ? best : row, null)?.id ?? null;

/**
 * One chat's details at the foot of the sidebar: the chat under the pointer,
 * else the open one. A drawer over the list's foot: it has one height whatever
 * it shows, and the list keeps its box and has room for it at its end, so
 * neither pointing at a chat nor folding the drawer to its first line moves a
 * chat in view. A touch screen points at nothing and has no such place
 * (sidebar.module.css .detail).
 */
export const SessionDetail = memo(function SessionDetail({
  detailClickRef,
  viewRef,
}: {
  detailClickRef: DetailClickRef;
  /** Parent `.view` container so `data-detail-state` avoids `:has(> .detail)` selectors. */
  viewRef?: RefObject<HTMLDivElement | null>;
}) {
  const { text } = useTranslation();
  const pointed = usePointedChat(detailClickRef);
  const wide = useWideList();
  const detailRef = useRef<HTMLElement>(null);
  // Subscribe to the visible conversation only. A click can point to its
  // row before the route catches up. A new chat falls back to the last one.
  const id = useSessionStore((s) => [pointed, s.currentSessionId, s.lastSessionId].find((each) => each && s.conversations[each])
    ?? newest(conversationRows(s.conversations)));
  const low = useSyncExternalStore(watchLow, isLow, () => false);
  const folded = useSyncExternalStore(watchFolded, readFolded, () => false) || low;
  const detailState = !id ? null : folded ? "folded" : wide ? "wide" : "open";
  useLayoutEffect(() => {
    const view = viewRef?.current ?? detailRef.current?.parentElement;
    if (!view) return;
    if (detailState) view.setAttribute("data-detail-state", detailState);
    else view.removeAttribute("data-detail-state");
    return () => { view.removeAttribute("data-detail-state"); };
  }, [viewRef, detailState]);
  useEffect(() => { void ensureMachines(); }, []);
  useEffect(() => { if (pointed) readAheadOfOpening(pointed); }, [pointed]);
  // No chats at all: nothing to point at either.
  if (!id) return null;
  return (
    <section ref={detailRef} aria-label={text("Conversation details", "对话详情")} className={`rail-open-only rail-open-width @container ${styles.detail}`}
      data-session-detail={id ?? ""} data-folded={folded || undefined} data-flip="detail" data-wide-list={wide}>
      <MovesOn form={String(folded)} />
      <Details id={id} folded={folded} low={low} />
      {low ? null : <button type="button" className={styles.detailFold} onClick={() => setFolded(!folded)} aria-expanded={!folded}
        aria-label={folded ? text("Show details", "展开详情") : text("Hide details", "收起详情")}
        data-tip={folded ? text("Show details", "展开详情") : text("Hide details", "收起详情")}>
        <ChevronDown size={14} aria-hidden="true" style={{ transform: folded ? "rotate(180deg)" : "none" }} />
      </button>}
    </section>
  );
});

/** What the reply being written in this page's rows is doing; "" when the page
 *  holds none, as for a chat that was never opened here. */
function heldDoing(
  state: Pick<ReturnType<typeof useSessionStore.getState>, "messageOrder" | "rowsByView">,
  id: string,
  compacting: boolean,
  preparing: readonly ToolPreparingEntry[],
  text: Text,
): string {
  const last = state.rowsByView[id]?.[state.messageOrder[id]?.at(-1) ?? ""];
  if (last?.role !== "assistant" || !isLive(last.status)) return "";
  const blocks = last.blocks ?? [];
  return doingWords(doingOf(blocks, { retry: last.retryStatus, compacting, preparing: filterUnreconciledPreparing(preparing, blocks) }), text);
}

/** What a running chat is doing: `now` is its answer's, `activity` what the
 *  app it is answered in tells. Nothing when what runs is on another branch. */
function doingIn(
  now: AssistantBlock[] | null | undefined,
  activity: AppActivity | undefined,
  compacting: boolean,
  preparing: readonly ToolPreparingEntry[],
  text: Text,
): string {
  if (!now && !compacting && preparing.length === 0 && activity?.state === "waiting") {
    return activity.tasks?.[0]?.label || text("Waiting for a background task", "等待后台任务");
  }
  const blocks = now ?? (activity && (activity.tool ? [{ type: "tool" as const, tool: activity.tool, state: "running" as const }] : []));
  const unreconciled = filterUnreconciledPreparing(preparing, blocks ?? undefined);
  return blocks || compacting || unreconciled.length > 0
    ? doingWords(doingOf(blocks ?? [], { compacting, preparing: unreconciled }), text)
    : "";
}

/** The clock can tick without changing a label such as "1 mo ago". */
function useDetailTime(text: Text, running: boolean, at: number | undefined): string {
  const from = timeOf(at)?.getTime();
  const cadence = running ? ELAPSED_CADENCE : AGO;
  const subscribe = useCallback((notify: () => void) =>
    from === undefined ? () => {} : watchNow(cadence, from, notify), [cadence, from]);
  const read = () => {
    if (from === undefined) return "";
    return running ? formatElapsed(Math.max(0, Date.now() - from) / 1000, text) : agoText(text, at);
  };
  return useSyncExternalStore(subscribe, read, read);
}

function Details({ id, folded, low }: { id: string; folded: boolean; low: boolean }) {
  const { t, text } = useTranslation();
  const nameOf = useMachineName();
  const conv = useSessionStore((s) => s.conversations[id]) as LegacyConv | undefined;
  const task = useSessionStore((s) => s.runningTasks[id]);
  const activity = useAppActivity((s) => s.bySession[id]);
  const machine = useMachines((s) => findMachine(s.items, conv?.machine_id ?? LOCAL_ID));
  const isRunning = () => runningConversations().has(id);
  const running = useSyncExternalStore(subscribeRunningConversations, isRunning, isRunning);
  const state = conversationState(conv ?? {}, running);
  // What the list knows shows at once; the rest follows, and is kept for the next look.
  // A page that has just loaded draws the kept list before it is connected: it asks once it is.
  const connected = useSessionStore((s) => s.wsStatus === "open");
  const preparing = useSessionToolPreparing(id, state === "working");
  const held = useSessionStore((s) => state === "working" ? heldDoing(s, id, isCompacting(task), preparing, text) : "");
  const { data } = useQuery({
    // Read again when a turn begins, ends or asks; between those, by the interval.
    queryKey: ["session-glance", id, running ? task?.started_at : conv?.updated_at, state],
    queryFn: () => wsRequest<Glance>("get_session_glance", { session_id: id }, "session_glance",
      (reply) => reply.session_id === id, 8000, { requestId: true }),
    placeholderData: (previous, query) => query?.queryKey[1] === id ? keepPreviousData(previous) : undefined,
    refetchInterval: running ? held ? REFRESH_HELD_MS : REFRESH_MS : false,
    enabled: connected,
    staleTime: (query) => running || !query.state.data ? 0 : 60_000,
    retry: false,
  });
  const model = useModelName(conv);
  const started = running ? task?.started_at ?? data?.started_at ?? activity?.since : undefined;
  const time = useDetailTime(text, running, running ? started : conv && activityTs(conv));
  if (!conv) return null;

  // One that waits says that and its question; only one that works is doing something.
  const doing = state === "working" ? held || doingIn(data?.now, activity, isCompacting(task), preparing, text) : "";
  const took = !running && data?.started_at && data.completed_at && data.completed_at - data.started_at >= 1
    ? text(`took ${formatElapsed(data.completed_at - data.started_at)}`, `用时 ${formatElapsed(data.completed_at - data.started_at, text)}`) : "";
  const local = !conv.machine_id || conv.machine_id === LOCAL_ID;
  const agent = conv.harness ? agentName(conv.harness) ?? conv.harness : "";
  // A chat synced from an app is that app's too, while it runs there.
  const also = conv.source && conv.source === conv.harness ? ALSO_IN[conv.source] : undefined;
  const steps = data?.steps;
  const place = [nameOf(local ? { id: LOCAL_ID, name: "", enabled: true } : machine, conv.machine_id ?? ""), conv.project].filter(Boolean).join(" › ");
  const turns = data?.turns ? text(`${data.turns} ${data.turns === 1 ? "turn" : "turns"}`, `${data.turns} 轮`) : "";
  const about = [model, agent, also && also !== agent && text(`also in ${also}`, `也在 ${also} 里`)].filter(Boolean).join(" · ");
  const word = state === "idle" ? "" : stateWords(state, text);
  const status = [word, time, took].filter(Boolean).join(" · ");
  const now_ = steps?.current || doing;
  const titleText = decodeHtmlEntities(labelFor(conv, t("sidebar.untitled")));
  const questionText = data?.question ? stripPreviewMarkdown(data.question) : "";
  const promptText = data?.prompt ? stripPreviewMarkdown(data.prompt) : "";
  const replyText = data?.reply ? decodeHtmlEntities(data.reply) : "";
  // Beside the title in a narrow sidebar it is the time alone: the mark has said the state.
  const room = folded && time ? "hidden @min-[340px]:inline" : undefined;
  const when = <span className={styles.detailTime} data-flip="detail:time" data-tip={room && status}>
    {word ? <span className={room}>{word}{time ? " · " : ""}</span> : null}{time}{took ? <span className={room}>{` · ${took}`}</span> : null}
  </span>;
  return (
    <>
      <div className={styles.detailHead}>
        <span className="flex size-[16px] shrink-0 items-center justify-center">
          {state !== "idle" ? <StateDot state={state} diameter={8} /> : <i aria-hidden="true" className="size-[6px] rounded-full bg-text-muted opacity-50" />}
        </span>
        <span
          className="truncate font-medium text-text-primary"
          onPointerEnter={(event) => {
            const el = event.currentTarget;
            if (el.scrollWidth > el.clientWidth) el.dataset.tip = titleText;
            else delete el.dataset.tip;
          }}
        >{titleText}</span>
        {folded ? when : null}
      </div>
      {low ? null : <div className={styles.detailBody} inert={folded}>
        <div className={styles.detailStatus} data-flip="detail:status">
          <div className={DETAIL_LINE} data-detail-state={state}>
            {/* Away in the first line, it leaves its room: what stands after it stays. */}
            {folded ? <span aria-hidden="true" className={`${styles.detailTime} invisible`}>{status}</span> : when}
            {now_ ? <span className="truncate" data-detail-doing="">{now_}</span> : null}
            {steps ? <span className="ml-auto shrink-0">{steps.done}/{steps.total}</span> : null}
          </div>
          <div className={styles.detailBar} data-steps={steps ? "" : undefined}>
            {steps ? <i style={{ transform: `scaleX(${steps.total ? steps.done / steps.total : 0})` }} /> : null}
          </div>
        </div>
        <div className={styles.detailWords} data-flip="detail:words">
          {state === "needs_input" && questionText
            ? <p className={styles.detailQuestion}>{questionText}</p>
            : <>
                {promptText ? <p className="shrink-0 truncate text-text-muted"><Who>{text("You", "你")}</Who>{promptText}</p> : null}
                {/* An answer is read from its end: what came of it, and where one being written is now. */}
                {replyText ? <p className={styles.detailReply}><span>{replyText}</span></p> : null}
              </>}
        </div>
        <div className={styles.detailAbout + " mt-1.5"} data-flip="detail:about">
          <div className={DETAIL_LINE}>
            <span className={DETAIL_ICON}><MachineIcon machine={local ? null : machine} size={14} quiet /></span>
            <span className="truncate">{place}</span>
            {turns ? <span className="ml-auto shrink-0">{turns}</span> : null}
          </div>
          <div className={DETAIL_LINE}>
            <span className={DETAIL_ICON}>{conv.harness ? <AgentMark harness={conv.harness} size={14} /> : null}</span>
            <span className="truncate">{about}</span>
          </div>
        </div>
      </div>}
    </>
  );
}

const Who = ({ children }: { children: ReactNode }) => <span className="mr-[6px] text-text-secondary">{children}</span>;

/** The chat's model as the model chip names it, or nothing for an agent's own default. */
function useModelName(conv: LegacyConv | undefined): string | null {
  if (!conv?.model) return null;
  // DeepSeek Harness names a model with its provider (`deepseek-official:deepseek-flash`).
  const raw = gatewayModel(conv.model)?.model ?? conv.model;
  const named = conv.harness === "deepseek-harness" ? raw.split(":").pop() ?? raw : raw;
  if (named.toLowerCase() === "default") return null;
  // As last read: a look at the card starts no agent.
  return listedModel(readCachedLocalHarnesses()?.find((harness) => harness.id === conv.harness), raw)?.label ?? named;
}
