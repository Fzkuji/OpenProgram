"use client";
import { pendingBranchSettings } from "@/lib/agents/branch-settings";
import { useActionIconAnimation } from "./use-action-icon-animation";

/**
 * Per-message hover action bar — React port of the legacy
 * `message-actions.js` / `-edit.js` / `-nav.js` trio.
 *
 * Sits in the message's `.message-actions-footer`, revealed on hover
 * (`.message:hover .message-actions`). Holds a timestamp badge and Copy,
 * then per role: a user message has Edit (a new version of the message,
 * files untouched), Rewind to here (lib/chat/rewind/rewind-actions.ts) and
 * Fork from here; a reply has
 * Read aloud (lib/voice/read-aloud.ts), Share up to here (a link, lib/share/shared-links.ts), Add to a collection (a note, lib/knowledge/note-from-reply.ts), Regenerate and Pin as chapter (which pins the turn above it: the pin is
 * stored on that turn's user message, lib/chat/transcript/chapter-pin.ts);
 * last the `< N/M >` sibling-version navigator. Quoting is the
 * text selection's (editing/quote-to-chat.tsx); copying the conversation
 * is in the conversation's ⋯ menu (pane/view-controls.tsx).
 *
 * Regenerate / Edit / checkout hit the REST endpoints and then re-request
 * the conversation over the shared WS — the server moves HEAD and
 * `load_session` re-feeds the React store.
 */
import {
  cloneElement,
  isValidElement,
  useRef,
  useState,
  type ReactElement,
  type ReactNode,
} from "react";

import { selectRow, selectViewRows, useSessionStore, type ChatMsg } from "@/lib/session-store";
import { translateText, useTranslation } from "@/lib/i18n";
import { dateText } from "@/lib/i18n/format";
import { showToast } from "@/lib/format-utils/toast";
import { copyText } from "@/lib/clipboard";
import { copiedParts, rememberCopiedMessage } from "@/lib/chat/clipboard/copied-message";
import { forkFromMessage, requestRewind } from "@/lib/chat/rewind/rewind-actions";
import { disabledReason, isRewindable } from "@/lib/chat/rewind/rewind-logic";
import { useForkDisabled, useRewindAllowed, useRewindDisabled } from "@/lib/chat/rewind/use-rewind-disabled";
import { setRunActive } from "@/lib/chat/run/run-slot";
import { rowToShow } from "@/lib/chat/history/row-to-show";
import { followCheckout, sendRuntimeCommand } from "@/lib/runtime-bridge/session/session-load";
import { cn } from "@/lib/utils";
import { buttonVariants } from "@/components/ui/button";
import { HoverTip, TipBody } from "@/components/ui/tooltip";
import { formatMessageTime } from "@/lib/chat/transcript/message-time";
import { turnUserMessageId } from "@/lib/chat/transcript/chapter";
import { setTurnChapter } from "@/lib/chat/transcript/chapter-pin";
import { BookPlus, GitFork, Share, Square, Volume2 } from "lucide-react";
import { toggleReading, useReadAloud } from "@/lib/voice/on-demand";
import {
  BookmarkIcon,
  CheckIcon,
  CopyIcon,
  RefreshCwIcon,
  SquarePenIcon,
  UndoIcon,
} from "@/components/animated-icons";
import { useSimpleView } from "@/lib/interface-view/store";
import { openReplyNote } from "@/lib/knowledge/note-from-reply";
import { openShareDialog } from "@/lib/share/share-dialog-state";
import { PinReplyToWorkbenchButton } from "@/components/workbench/pin-to-workbench";
import { isLive } from "@/lib/chat/transcript/model/row-status";
import { useRowSessionId } from "../list/transcript-view-scope";
import { LiveControlMark } from "./live-control-mark";
import { errorDetailText } from "@/lib/net/error-text";
import { diskFullRefusal } from "@/lib/settings/disk-full";
import { useQuery } from "@tanstack/react-query";
import { answeredBy, autoLabel, autoReason, classLabel } from "@/lib/models/auto-model";
import { PICKER_QUERY_KEY } from "@/lib/models/provider-state";
import { api } from "@/lib/net/api";

/** Commands go out as they are; a `load_session` goes through the managed
 *  session read, since the transcript applies only the reply to a read it
 *  registered. */
function wsSend(payload: unknown): boolean {
  return sendRuntimeCommand(payload);
}

// Tools / action glyphs are the animated line icons (pqoqubbw, in
// ../../animated-icons). ActionButton drives the entire hover/focus target.
// chevL/chevR stay static (tiny ‹ › nav carets — not worth animating).
export const SVG = {
  copy: <CopyIcon />,
  check: <CheckIcon />,
  retry: <RefreshCwIcon />,
  pencil: <SquarePenIcon />,
  undo: <UndoIcon />,
  fork: <GitFork aria-hidden />,
  pin: <BookmarkIcon />,
  share: <Share aria-hidden />,
  note: <BookPlus aria-hidden />,
  speak: <Volume2 aria-hidden />,
  stopSpeaking: <Square aria-hidden />,
  chevL: (
    <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="2" strokeLinecap="round" strokeLinejoin="round">
      <polyline points="15 18 9 12 15 6" />
    </svg>
  ),
  chevR: (
    <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="2" strokeLinecap="round" strokeLinejoin="round">
      <polyline points="9 18 15 12 9 6" />
    </svg>
  ),
};

/** The SF Symbol of each action glyph, for the phone app's iOS menu
 *  (components/phone/phone-message-menu.tsx). */
const SYMBOLS = new Map<unknown, string>([
  [SVG.copy, "doc.on.doc"],
  [SVG.check, "checkmark"],
  [SVG.retry, "arrow.clockwise"],
  [SVG.pencil, "square.and.pencil"],
  [SVG.undo, "arrow.uturn.backward"],
  [SVG.fork, "arrow.triangle.branch"],
  [SVG.pin, "bookmark"],
  [SVG.share, "square.and.arrow.up"],
  [SVG.speak, "speaker.wave.2"],
  [SVG.stopSpeaking, "stop"],
]);

function postJson(url: string, body: unknown): Promise<unknown> {
  return fetch(url, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(body),
  }).then((r) => {
    if (!r.ok) {
      return r.json().then((e) => {
        const reply = e as { error?: unknown; detail?: unknown; code?: unknown } | null;
        throw new Error(diskFullRefusal(reply?.code, translateText) ?? errorDetailText(reply?.error ?? reply?.detail, r.statusText));
      });
    }
    return r.json();
  });
}

/** Official ghost round icon button at the size closest to the 26px
 *  design (icon-xs, 24px); the glyph keeps its 16px size through
 *  message-actions.css. */
const ACTION_BUTTON_CLASS = buttonVariants({ variant: "ghost", size: "icon-xs" });

/** A message action whose whole button controls its shared animated icon.
 *  The label shows as a HoverTip (never a native title) and stays the
 *  button's aria-label. `detail` is the tip's second line. With
 *  `disabledReason` the button is disabled and the tip is that one line,
 *  on a wrapper because a disabled button gets no pointer events. */
export function ActionButton({
  icon,
  title,
  detail,
  disabledReason,
  onClick,
  disabled,
  extraClass,
  pressed,
}: {
  icon: ReactNode;
  title: string;
  detail?: string;
  disabledReason?: string;
  onClick: () => void;
  disabled?: boolean;
  extraClass?: string;
  /** A toggle's state, exposed as aria-pressed. */
  pressed?: boolean;
}) {
  const off = disabled || Boolean(disabledReason);
  const { ref, handlers } = useActionIconAnimation(off);
  const node = isValidElement(icon)
    ? cloneElement(icon as ReactElement, { ref } as Record<string, unknown>)
    : icon;
  const button = (
    <button
      type="button"
      className={cn(ACTION_BUTTON_CLASS, "message-action-btn", extraClass)}
      aria-label={title}
      aria-description={disabledReason ? undefined : detail}
      aria-pressed={pressed}
      data-symbol={SYMBOLS.get(icon)}
      disabled={off}
      onClick={onClick}
      {...handlers}
    >
      {node}
    </button>
  );
  return (
    <HoverTip label={disabledReason ? <TipBody title={disabledReason} /> : <TipBody title={title} detail={detail} />}>
      {disabledReason ? <span className="inline-flex" tabIndex={0}>{button}</span> : button}
    </HoverTip>
  );
}

/** The < > sibling-version arrow: the same ghost round button as
 *  ActionButton, with a HoverTip instead of a native title. */
export function NavButton({
  dir,
  label,
  disabled,
  onClick,
}: {
  dir: "prev" | "next";
  label: string;
  disabled?: boolean;
  onClick: () => void;
}) {
  return (
    <HoverTip label={<TipBody title={label} />}>
      <button
        type="button"
        className={cn(ACTION_BUTTON_CLASS, "message-nav-btn")}
        data-nav={dir}
        data-symbol={dir === "prev" ? "chevron.left" : "chevron.right"}
        aria-label={label}
        disabled={disabled}
        onClick={onClick}
      >
        {dir === "prev" ? SVG.chevL : SVG.chevR}
      </button>
    </HoverTip>
  );
}

export function MessageTimestamp({ timestamp }: { timestamp?: number }) {
  const { text } = useTranslation();
  const fullTime = dateText(text, timestamp, "exact");
  if (!fullTime) return null;
  return (
    <span
      className="message-timestamp"
      data-tip={fullTime}
      aria-label={fullTime}
      tabIndex={0}
    >
      {formatMessageTime(text, timestamp)}
    </span>
  );
}

/** The model that wrote a reply, or that failed to, beside its time: the one
 *  Auto chose, or the one picked by name. */
export function MessageModel({ modelRef, autoChoice, status }: Pick<ChatMsg, "modelRef" | "autoChoice"> & Partial<Pick<ChatMsg, "status">>) {
  return modelRef ? <ModelName modelRef={modelRef} autoChoice={autoChoice} failed={status === "error"} /> : null;
}

function ModelName({ modelRef, autoChoice, failed }: { modelRef: string; autoChoice?: ChatMsg["autoChoice"]; failed: boolean }) {
  const { text: tr } = useTranslation();
  const { data } = useQuery({ queryKey: PICKER_QUERY_KEY, queryFn: api.listPickerModels });
  const by = answeredBy(modelRef, data?.models);
  if (!by) return null;
  const why = autoChoice ? `${autoLabel(tr)}${tr(": ", "：")}${autoReason(autoChoice.why, tr)}` : "";
  const detail = autoChoice ? tr(`${why}. ${modelRef}, class ${classLabel(autoChoice.tier, tr)}`, `${why}。${modelRef}，等级：${classLabel(autoChoice.tier, tr)}`) : modelRef;
  return (
    <HoverTip label={<TipBody title={failed ? tr(`Sent to ${by.name}`, `已发给 ${by.name}`) : tr(`Answered by ${by.name}`, `由 ${by.name} 回答`)} detail={detail} />}>
      <span className="message-model" data-technical="" data-message-model={modelRef} tabIndex={0}>{why ? `${by.name} · ${why}` : by.name}</span>
    </HoverTip>
  );
}

/** Rewind to here. It alone reads whether the conversation is running, so
 *  a run starting or ending redraws this button and not every action bar. */
function RewindButton({ sessionId, msg }: { sessionId: string; msg: ChatMsg }) {
  const { text: tr } = useTranslation();
  const cause = useRewindDisabled(sessionId);
  return (
    <ActionButton
      icon={SVG.undo}
      title={tr("Rewind to here", "回退到这里")}
      detail={tr(
        "Takes this message and everything after it out of the conversation.",
        "把这条消息及之后的内容撤出对话。",
      )}
      disabledReason={cause ? disabledReason(cause, tr) : undefined}
      onClick={() => void requestRewind(sessionId, msg.id, msg.content ?? "")}
    />
  );
}

/** Read aloud, and Stop while this reply is read. It alone reads which reply
 *  that is, so starting one redraws two buttons and not every action bar. */
function ReadAloudButton({ msg }: { msg: ChatMsg }) {
  const { text: tr } = useTranslation();
  const reading = useReadAloud((s) => s.id === msg.id);
  return (
    <ActionButton
      icon={reading ? SVG.stopSpeaking : SVG.speak}
      title={reading ? tr("Stop reading", "停止朗读") : tr("Read aloud", "朗读")}
      pressed={reading}
      onClick={() => void toggleReading(msg.id, msg.content ?? "")}
    />
  );
}

export function MessageActions({
  msg,
  onEdit,
  sessionIdOverride,
  hideTimestamp = false,
  className,
  ariaHidden = false,
}: {
  msg: ChatMsg;
  onEdit?: () => void;
  sessionIdOverride?: string;
  hideTimestamp?: boolean;
  className?: string;
  ariaHidden?: boolean;
}) {
  const { text: tr } = useTranslation();
  const sessionId = useRowSessionId(sessionIdOverride);
  const simple = useSimpleView();
  const isPrivate = useSessionStore((s) => Boolean(sessionId && s.conversations?.[sessionId]?.private));
  const [copied, setCopied] = useState(false);
  const [busy, setBusy] = useState(false);
  // The POST can finish before the branch read, and recovery may keep this row.
  const branchPending = useSessionStore((s) =>
    Boolean(sessionId && s.composerSettingsBySession?.[sessionId]?.branchSettingsPending),
  );
  const versionBusy = busy || branchPending;
  // The server refuses a retry while a turn runs. One boolean, so the frames
  // of the run do not redraw every action row.
  // One pin request at a time; the store already shows the new state, so
  // the button does not grey out while the server answers.
  const pinBusy = useRef(false);
  // A reply pins the turn above it: the user message that opened the turn.
  // Both reads are scalars, so streaming deltas elsewhere do not re-render.
  const turnUserId = useSessionStore((s) =>
    msg.role === "assistant" && sessionId
      ? turnUserMessageId(s.messageOrder?.[sessionId], selectViewRows(sessionId)(s), msg.id)
      : undefined,
  );
  const chapterPinned = useSessionStore((s) =>
    Boolean(selectRow(sessionId, turnUserId)(s)?.chapterPinnedAt),
  );
  const sent = Boolean(sessionId) && isRewindable(msg);
  const rewindAllowed = useRewindAllowed(sessionId);
  const rewindable = sent && rewindAllowed;
  const forkCause = useForkDisabled(sent ? sessionId : null, msg.id);
  const runActive = useSessionStore((s) => Boolean(sessionId && s.runningTasks?.[sessionId]));
  const runActiveReason = runActive
    ? tr("Wait for the current response to finish", "请等待当前回复完成")
    : undefined;

  function copy() {
    // The clipboard takes the text; the message's images and files are
    // remembered beside it and attached again where that text is pasted.
    const { text, files } = copiedParts(msg.content || "");
    if (!text) return;
    void copyText(text).then((ok) => {
      if (!ok) {
        showToast(tr("Could not copy the message", "未能复制消息"), { tone: "error" });
        return;
      }
      rememberCopiedMessage(text, sessionId ?? null, files);
      setCopied(true);
      setTimeout(() => setCopied(false), 1200);
    });
  }

  function retry() {
    if (!sessionId || !msg.id || busy || runActive) return;
    setBusy(true);
    postJson("/api/chat/retry", { session_id: sessionId, msg_id: msg.id })
      .then(() => {
        if (useSessionStore.getState().currentSessionId === sessionId) setRunActive(true);
        wsSend({ action: "load_session", session_id: sessionId });
      })
      .catch((err) => {
        console.error("[message-actions] retry failed:", err);
        const reason = err instanceof Error ? err.message : "";
        showToast(reason
          ? tr(`Could not regenerate the reply: ${reason}`, `未能重新生成回复：${reason}`)
          : tr("Could not regenerate the reply", "未能重新生成回复"), { tone: "error" });
      })
      .finally(() => setBusy(false));
  }

  function toggleChapter() {
    if (!sessionId || !turnUserId || pinBusy.current) return;
    const pin = !chapterPinned;
    pinBusy.current = true;
    void setTurnChapter(sessionId, turnUserId, pin).then((ok) => {
      pinBusy.current = false;
      if (!ok) {
        showToast(
          pin
            ? tr("Could not pin the chapter", "未能钉为章节")
            : tr("Could not unpin the chapter", "未能取消章节"),
          { tone: "error" },
        );
      }
    });
  }

  function checkout(targetId: string | undefined, dir: -1 | 1) {
    if (!sessionId || !targetId || versionBusy) return;
    setBusy(true);
    // 0ms feedback (interaction-feedback policy): advance the < N/M >
    // label to the target version immediately so the click registers,
    // rather than waiting the checkout POST + load_session round-trip that
    // swaps the whole transcript. The reload rebuilds this row from the
    // target branch (its content backfills); on failure we revert the
    // label + re-enable the nav.
    const store = useSessionStore.getState();
    store.applyLocalChange(sessionId, {
      kind: "overlay_set", rowId: msg.id,
      fields: { siblingIndex: (msg.siblingIndex ?? 0) + dir }, clear: ["until_read"],
    });
    Promise.resolve(pendingBranchSettings(sessionId)).then(() => postJson("/api/chat/checkout", { session_id: sessionId, msg_id: targetId }))
      .then((reply) => {
        rowToShow.message = targetId;
        followCheckout(sessionId, reply);
      })
      .catch((err) => {
        console.error("[message-actions] checkout failed:", err);
        useSessionStore.getState().applyLocalChange(sessionId, { kind: "overlay_clear", rowId: msg.id });
        showToast(tr("Version switch failed.", "版本切换失败。"), { tone: "error" });
      })
      .finally(() => setBusy(false));
  }

  // The other models of a comparison are versions of its message too: they
  // are switched in its columns (compare/comparison-columns.tsx).
  const versions = msg.siblingTotal ?? 0;
  const total = msg.compare && versions <= (msg.compare.columns?.length ?? 4) ? 0 : versions;
  const idx = msg.siblingIndex ?? 0;

  return (
    <div
      className={cn("message-actions", chapterPinned && "is-chapter-pinned", className)}
      aria-hidden={ariaHidden || undefined}
    >
      {hideTimestamp ? null : <MessageTimestamp timestamp={msg.timestamp} />}
      {msg.role === "assistant" && msg.live_control ? <LiveControlMark className="message-timestamp" /> : null}
      {hideTimestamp || msg.role !== "assistant" || !msg.modelRef ? null : <MessageModel modelRef={msg.modelRef} autoChoice={msg.autoChoice} status={msg.status} />}
      <ActionButton
        icon={copied ? SVG.check : SVG.copy}
        title={tr("Copy", "复制")}
        extraClass={copied ? "is-copied" : undefined}
        onClick={copy}
      />
      {msg.role === "assistant" && msg.content?.trim() ? <ReadAloudButton msg={msg} /> : null}
      {msg.role === "assistant" ? (
        <ActionButton
          icon={SVG.retry}
          title={tr("Regenerate", "重新生成")}
          disabled={busy || runActive}
          disabledReason={runActiveReason}
          onClick={retry}
        />
      ) : null}
      {/* A chapter that is pinned can be unpinned in either view. */}
      {turnUserId && (!simple || chapterPinned) ? (
        <ActionButton
          icon={SVG.pin}
          title={chapterPinned ? tr("Unpin chapter", "取消章节") : tr("Pin as chapter", "钉为章节")}
          pressed={chapterPinned}
          extraClass={chapterPinned ? "is-chapter" : undefined}
          onClick={toggleChapter}
        />
      ) : null}
      {onEdit ? (
        <ActionButton
          icon={SVG.pencil}
          title={tr("Edit message", "编辑消息")}
          disabled={runActive}
          disabledReason={runActiveReason}
          onClick={() => {
            if (!runActive) onEdit();
          }}
        />
      ) : null}
      {rewindable ? <RewindButton sessionId={sessionId!} msg={msg} /> : null}
      {sent && !forkCause && !simple ? (
        <ActionButton
          icon={SVG.fork}
          title={tr("Fork from here", "从这里分叉")}
          detail={tr("Starts a new conversation from this point. This one stays as it is.", "从这里开启新对话，这段对话保持不变。")}
          onClick={() => void forkFromMessage(sessionId!, msg.id)}
        />
      ) : null}
      {msg.role === "assistant" && sessionId && !isPrivate && !isLive(msg.status) ? (
        <ActionButton
          icon={SVG.share}
          title={tr("Share up to here", "分享到此处")}
          detail={tr("A link to a copy of the conversation up to this reply.", "生成一个链接，打开截至这条回复的对话副本。")}
          onClick={() => openShareDialog({ kind: "conversation", sessionId, messageId: msg.id })}
        />
      ) : null}
      {msg.role === "assistant" && sessionId && !isPrivate && !isLive(msg.status) && msg.content?.trim() ? (
        <ActionButton
          icon={SVG.note}
          title={tr("Add to a collection", "添加到知识库")}
          detail={tr("Keeps this reply as a note that conversations can search.", "把这条回复保存为对话可以搜索的笔记。")}
          onClick={() => openReplyNote(copiedParts(msg.content || "").text)}
        />
      ) : null}
      {msg.role === "assistant" && sessionId && !isPrivate && !isLive(msg.status) && msg.content?.trim() ? (
        <PinReplyToWorkbenchButton sessionId={sessionId} content={msg.content || ""} />
      ) : null}
      {total > 1 ? (
        <div className="message-nav">
          <NavButton
            dir="prev"
            label={tr("Previous version", "上一个版本")}
            disabled={versionBusy || idx <= 1}
            onClick={() => checkout(msg.prevSiblingId, -1)}
          />
          <span className="message-nav-label">
            {idx} / {total}
          </span>
          <NavButton
            dir="next"
            label={tr("Next version", "下一个版本")}
            disabled={versionBusy || idx >= total}
            onClick={() => checkout(msg.nextSiblingId, 1)}
          />
        </div>
      ) : null}
    </div>
  );
}
