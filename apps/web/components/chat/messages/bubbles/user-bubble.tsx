"use client";

/**
 * User message bubble — React port of legacy `addUserMessage` markup.
 * Plain text content (escaped); user turns are never markdown-rendered.
 *
 * The hover action bar is the React <MessageActions />; the pencil
 * swaps the content into an inline editor that POSTs `/api/chat/edit`
 * (a React port of legacy `message-actions-edit.js`).
 */
import { useState, type MouseEvent } from "react";
import { CircleAlert } from "lucide-react";

import { useSessionStore, type ChatMsg } from "@/lib/session-store";
import { useTranslation } from "@/lib/i18n";
import { MotionDrawer } from "@/components/ui/disclosure-motion";
import { useUserProfile } from "@/lib/prefs/user-profile";

import { LiveControlMark } from "./live-control-mark";
import { MessageActions } from "./message-actions";
import { AttachmentChips } from "../attachments/user-attachments";
import { parseAttachments } from "@/lib/chat/transcript/message-attachments";
import { MessageEditor } from "../editing/message-editor";
import { RewindContextMenu } from "../../rewind/rewind-context-menu";
import { RecordingCard } from "../../recording/recording-card";
import { renderUserMarkdown } from "./markdown";
import { collapsePastedSpans, pasteSentinel } from "@/lib/chat/send/paste-elements";
import { collapseSecrets, maskSecrets, secretParts, secretSentinel } from "@/lib/chat/transcript/secret-mask";
import { channelName, isChannelSource, speakerName, splitRoomEvent, splitRoomHistory, stripLegacySpeakerLabel } from "@/lib/chat/transcript/channel-speaker";
import { buttonVariants } from "@/components/ui/button";
import { sendRefusalNotice } from "@/lib/chat/send/send-refusal-notice";
import { SolarIcon } from "@/components/solar-icons";
import { useRowSessionId } from "../list/transcript-view-scope";

/** Send a message that never reached the backend again, through the send
 *  queue (it goes as soon as the session is idle), in place of its row. */
async function resend(sessionId: string, msg: ChatMsg): Promise<void> {
  const { resendReturned } = await import("@/lib/chat/send/send-queue");
  // An ACK or another Retry can settle this row while the queue loads.
  const store = useSessionStore.getState();
  const row = store.rowsByView[sessionId]?.[msg.id];
  if (row?.role !== "user" || row.status !== "error" || row.errorReason === "request_conflict"
    || row.clientRequestId !== msg.clientRequestId || row.content !== msg.content) return;
  store.applyLocalChange(sessionId, { kind: "local_remove", rowId: row.id });
  resendReturned(sessionId, row.content, row.clientRequestId);
}

/** Under a send that got no ACK: it says so, and offers to send it again
 *  when the text alone is the message (files need the composer). */
function NotSent({ msg, sessionId, withFiles }: { msg: ChatMsg; sessionId?: string | null; withFiles: boolean }) {
  const { text } = useTranslation();
  const uncertain = msg.errorReason === "unconfirmed" || msg.errorReason === "disconnected";
  const conflict = msg.errorReason === "request_conflict";
  const diskFull = msg.errorReason === "disk_full";
  const label = diskFull
    ? text("Not sent: the disk is full. Free some space, for example in Settings, Storage, then try again.",
      "未发送：磁盘已满。请先释放空间（例如在“设置”的“存储”里），然后重试。")
    : conflict
    ? text("Not sent. This request ID was used for a different message.", "未发送。此请求 ID 已用于另一条消息。")
    : uncertain ? text("Delivery unconfirmed", "发送结果待确认")
      : sendRefusalNotice(msg.errorReason, text) ?? text("Not sent", "未发送");
  return (
    <div className="user-not-sent" role="status">
      <CircleAlert size={14} aria-hidden="true" />
      <span>{label}{msg.errorDetail && !diskFull ? `: ${msg.errorDetail}` : ""}</span>
      {sessionId && !withFiles && !conflict ? (
        <button
          type="button"
          className={buttonVariants({ variant: "ghost", size: "xs" })}
          onClick={() => void resend(sessionId, msg)}
        >
          {text("Retry", "重试")}
        </button>
      ) : null}
    </div>
  );
}

function escapeAttr(value: string): string {
  return value.replace(/&/g, "&amp;").replace(/"/g, "&quot;").replace(/</g, "&lt;").replace(/>/g, "&gt;");
}

/** Replace each sentinel left by collapsePastedSpans with a chip button
 *  whose tooltip previews the pasted text. */
function withPasteChips(html: string, spans: { label: string; text: string }[], hint: string): string {
  let out = html;
  spans.forEach((span, index) => {
    const masked = maskSecrets(span.text);
    const preview = masked.slice(0, 400) + (masked.length > 400 ? "…" : "");
    const chip = `<button type="button" class="user-paste-chip" title="${escapeAttr(`${hint}\n\n${preview}`)}">`
      + `<span class="user-paste-chip-icon" aria-hidden="true">¶</span>${escapeAttr(span.label)}</button>`;
    out = out.split(pasteSentinel(index)).join(chip);
  });
  return out;
}

const ICON = '<svg width="15" height="15" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" '
  + 'stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">';
const EYE = ICON + '<path d="M2.062 12.348a1 1 0 0 1 0-.696 10.75 10.75 0 0 1 19.876 0 1 1 0 0 1 0 .696 10.75 10.75 0 0 1-19.876 0"/>'
  + '<circle cx="12" cy="12" r="3"/></svg>';
const EYE_OFF = ICON + '<path d="M10.733 5.076a10.744 10.744 0 0 1 11.205 6.575 1 1 0 0 1 0 .696 10.747 10.747 0 0 1-1.444 2.49"/>'
  + '<path d="M14.084 14.158a3 3 0 0 1-4.242-4.242"/>'
  + '<path d="M17.479 17.499a10.75 10.75 0 0 1-15.417-5.151 1 1 0 0 1 0-.696 10.75 10.75 0 0 1 4.446-5.143"/>'
  + '<path d="m2 2 20 20"/></svg>';

/** Replace each secret sentinel with the masked secret and an eye button
 *  that shows or hides it. */
function withSecrets(html: string, secrets: string[], revealed: ReadonlySet<number>, labels: [string, string, string]): string {
  let out = html;
  secrets.forEach((secret, index) => {
    const shown = revealed.has(index);
    const parts = secretParts(secret);
    const body = shown
      ? escapeAttr(secret)
      : `${escapeAttr(parts.shown)}<span class="user-secret-dots" role="img" aria-label="${escapeAttr(labels[2])}">${"●".repeat(parts.dots)}</span>`;
    const span = `<span class="user-secret"><span class="user-secret-text">${body}</span>`
      + `<button type="button" class="user-secret-toggle" data-secret-index="${index}" aria-pressed="${shown}" `
      + `aria-label="${escapeAttr(shown ? labels[1] : labels[0])}">${shown ? EYE_OFF : EYE}</button></span>`;
    out = out.split(secretSentinel(index)).join(span);
  });
  return out;
}

const MD_OPEN = '<span class="md-rendered">';

/** Split a rendered user message into its opening paragraph and the blocks
 *  after it. Each block of `.md-rendered` is a grid item, so a label beside
 *  it can never share its first line; the opening paragraph is lifted out
 *  instead. `lead` is null when the message opens with another block (a
 *  list, a code block); plain text (no markdown wrapper) is all lead. */
export function splitLeadParagraph(html: string): { lead: string | null; rest: string } {
  if (!html.startsWith(MD_OPEN)) return { lead: html, rest: "" };
  if (!html.startsWith(MD_OPEN + "<p>")) return { lead: null, rest: html };
  const start = MD_OPEN.length + 3;
  const end = html.indexOf("</p>", start);
  if (end < 0) return { lead: null, rest: html };
  const after = html.slice(end + 4).replace(/^\s+/, "");
  return {
    lead: html.slice(start, end),
    rest: after === "</span>" ? "" : MD_OPEN + after,
  };
}

/** The message that set a Goal starts with the Goal label, on the first
 *  line of its text: the label and the opening paragraph are one paragraph,
 *  and the blocks after it follow as in any message. The label is drawn,
 *  not part of the message: copy and edit see the objective alone. */
function GoalLabel() {
  const { text } = useTranslation();
  return (
    <span className="user-goal-label">
      <SolarIcon name="target" size={16} motionPreset="none" />
      {text("Goal", "目标")}
    </span>
  );
}

export function UserMarkdown({ html, goal, onClick }: { html: string; goal: boolean; onClick: (event: MouseEvent<HTMLDivElement>) => void }) {
  if (!goal) return <div className="user-md" onClick={onClick} dangerouslySetInnerHTML={{ __html: html }} />;
  const { lead, rest } = splitLeadParagraph(html);
  return (
    <div className="user-goal" onClick={onClick}>
      <p className="user-goal-lead">
        <GoalLabel />
        {lead !== null ? <span className="user-md" dangerouslySetInnerHTML={{ __html: lead }} /> : null}
      </p>
      {rest ? <div className="user-md" dangerouslySetInnerHTML={{ __html: rest }} /> : null}
    </div>
  );
}

const GROUP_WINDOW_SECONDS = 300;

function normalizeUnixSeconds(timestamp?: number): number | null {
  if (typeof timestamp !== "number" || !Number.isFinite(timestamp) || timestamp <= 0) {
    return null;
  }
  return timestamp > 1e12 ? timestamp / 1000 : timestamp;
}

/** Whether a transcript row produces no visible turn element, so burst
 *  adjacency skips over it when pairing consecutive user bubbles. */
export function isHiddenTranscriptRow(
  row?: ChatMsg,
  rowsById?: Readonly<Record<string, ChatMsg | undefined>>,
): boolean {
  if (!row) return true;
  if (row.rowKind === "silent") return true;
  if (row.steeringReplyId || row.goalVerification) return true;
  if (row.continuedBy && (!rowsById || rowsById[row.continuedBy])) return true;
  return false;
}

/** Whether a reply and the one drawn next to it (`side`: 1 after, -1 before)
 *  read as one: the end of a background command started the later of the
 *  two, and nobody wrote in between. */
export function goesOnFrom(
  order: readonly string[] | undefined,
  rows: Readonly<Record<string, ChatMsg | undefined>> | undefined,
  id: string,
  side: 1 | -1,
): boolean {
  if (!order || !rows) return false;
  let at = order.indexOf(id);
  if (at < 0) return false;
  do at += side; while (at >= 0 && at < order.length && isHiddenTranscriptRow(rows[order[at]], rows));
  const beside = rows[order[at]];
  const later = side === 1 ? beside : rows[id];
  return beside?.role === "assistant" && !!later?.calledBy && rows[later.calledBy]?.source === "process_exit";
}

/** Consecutive user bubbles group tightly within 5 minutes when they belong
 *  to the same speaker/channel and neither is an exceptional standalone row. */
export function canGroupUserMessages(first?: ChatMsg, second?: ChatMsg): boolean {
  if (!first || !second) return false;
  if (first.role !== "user" || second.role !== "user") return false;
  if (isHiddenTranscriptRow(first) || isHiddenTranscriptRow(second)) return false;
  if (first.steering || second.steering) return false;
  if (first.startsGoal || second.startsGoal) return false;
  if (first.status === "error" || second.status === "error") return false;
  if (second.chapterPinnedAt) return false;
  if ((first.source ?? "") !== (second.source ?? "")) return false;
  if (!first.live_control !== !second.live_control) return false;
  if ((first.speaker ?? "") !== (second.speaker ?? "")) return false;
  const t1 = normalizeUnixSeconds(first.timestamp);
  const t2 = normalizeUnixSeconds(second.timestamp);
  if (t1 !== null && t2 !== null && Math.abs(t2 - t1) > GROUP_WINDOW_SECONDS) {
    return false;
  }
  return true;
}

function useUserBurstFlags(
  sessionId: string | null | undefined,
  msg: ChatMsg,
): { groupedPrev: boolean; groupedNext: boolean } {
  const mask = useSessionStore((s) => {
    if (!sessionId || !s?.messageOrder || !s?.rowsByView) return 0;
    const order = s.messageOrder[sessionId];
    const rows = s.rowsByView[sessionId];
    if (!order || !rows) return 0;
    const idx = order.indexOf(msg.id);
    if (idx < 0) return 0;
    let prev: ChatMsg | undefined;
    for (let i = idx - 1; i >= 0; i -= 1) {
      const candidate = rows[order[i]];
      if (!isHiddenTranscriptRow(candidate, rows)) {
        prev = candidate;
        break;
      }
    }
    let next: ChatMsg | undefined;
    for (let i = idx + 1; i < order.length; i += 1) {
      const candidate = rows[order[i]];
      if (!isHiddenTranscriptRow(candidate, rows)) {
        next = candidate;
        break;
      }
    }
    return (canGroupUserMessages(prev, msg) ? 1 : 0) | (canGroupUserMessages(msg, next) ? 2 : 0);
  });
  return {
    groupedPrev: (mask & 1) !== 0,
    groupedNext: (mask & 2) !== 0,
  };
}

export function UserBubble({
  msg,
  sessionIdOverride,
  pendingPreviews,
}: {
  msg: ChatMsg;
  sessionIdOverride?: string;
  pendingPreviews?: ReadonlyMap<string, string>;
}) {
  const sessionId = useRowSessionId(sessionIdOverride);
  const { text } = useTranslation();
  const [editing, setEditing] = useState(false);
  const profile = useUserProfile();
  const { groupedPrev, groupedNext } = useUserBurstFlags(sessionId, msg);

  // Pull attachment markers out of the prose so they render as chips
  // (Claude-Code style) instead of raw "[attached: …]" / inlined <file>
  // text. msg.content itself is untouched — this is display-only.
  // Pasted spans (Codex text_elements) show as one collapsed chip each
  // until the user expands them; the model always received the full text.
  const [pastesExpanded, setPastesExpanded] = useState(false);
  // A channel message names its sender above the bubble, not in the text.
  const channel = isChannelSource(msg.source) ? msg.source : null;
  const roomEvent = channel ? splitRoomEvent(msg.content) : { roomEvent: false, rest: msg.content };
  const room = channel
    ? splitRoomHistory(stripLegacySpeakerLabel(roomEvent.rest, msg.speaker))
    : { history: [], rest: msg.content };
  const content = room.rest;
  const [historyOpen, setHistoryOpen] = useState(false);
  const sender = channel ? speakerName(msg.speaker) : "";
  const collapsed = !pastesExpanded && msg.pastedElements?.length
    ? collapsePastedSpans(content, msg.pastedElements)
    : { content, spans: [] as { label: string; text: string }[] };
  const { attachments, text: proseText, recordings } = parseAttachments(collapsed.content);
  // Access tokens and private keys show masked, each with an eye button.
  const { content: cleanText, secrets } = collapseSecrets(proseText);
  const [revealState, setRevealState] = useState(() => ({
    sessionId, messageId: msg.id, proseText, indices: new Set<number>(),
  }));
  // Indices identify secrets only within this exact rendered message.
  const sameRevealScope = revealState.sessionId === sessionId
    && revealState.messageId === msg.id && revealState.proseText === proseText;
  const revealed = sameRevealScope ? revealState.indices : new Set<number>();
  if (!sameRevealScope) {
    setRevealState({ sessionId, messageId: msg.id, proseText, indices: revealed });
  }

  // A send still waiting for its ACK, or one that never got it.
  const pending = msg.status === "pending";
  const notSent = msg.status === "error";
  const showFooter = !editing && !notSent && !groupedNext;
  const hasBubbleBody = Boolean(cleanText) || room.history.length > 0 || recordings.length > 0;
  const attachmentOnly = !editing && attachments.length > 0 && !hasBubbleBody;
  const detachedAbove = !editing && attachments.length > 0 && hasBubbleBody;
  const bubbleContent = (
    <div className={"message-content" + (attachmentOnly ? " is-attachment-only" : "")}>
      {editing ? (
        <MessageEditor msg={msg} sessionId={sessionId} onDone={() => setEditing(false)} />
      ) : (
        <>
          {room.history.length ? (
            <div className="user-room-history">
              <button
                type="button"
                className="user-room-history-toggle"
                aria-expanded={historyOpen}
                onClick={() => setHistoryOpen((open) => !open)}
              >
                {text(
                  `${room.history.length} earlier ${room.history.length === 1 ? "message" : "messages"} in the chat`,
                  `群里之前的 ${room.history.length} 条消息`,
                )}
              </button>
              <MotionDrawer open={historyOpen}>
                <ul className="user-room-history-list">
                  {room.history.map((line, index) => (
                    <li key={index}>
                      <span className="user-room-history-speaker">{line.speaker}</span>
                      {line.content}
                    </li>
                  ))}
                </ul>
              </MotionDrawer>
            </div>
          ) : null}
          {recordings.map((recording) => <RecordingCard key={recording.id} info={recording} />)}
          {attachmentOnly ? (
            <AttachmentChips variant="detached" sessionId={sessionId} items={attachments} pendingPreviews={pendingPreviews} />
          ) : null}
          {cleanText ? (
            <UserMarkdown
              goal={msg.startsGoal === true}
              onClick={(event) => {
                const target = event.target as Element;
                if (target.closest?.(".user-paste-chip")) setPastesExpanded(true);
                const toggle = target.closest?.<HTMLElement>(".user-secret-toggle");
                if (toggle) {
                  const index = Number(toggle.dataset.secretIndex);
                  setRevealState((prev) => {
                    const next = new Set(prev.indices);
                    if (!next.delete(index)) next.add(index);
                    return { ...prev, indices: next };
                  });
                }
              }}
              html={withSecrets(
                withPasteChips(renderUserMarkdown(cleanText), collapsed.spans, text("Show pasted text", "展开粘贴内容")),
                secrets,
                revealed,
                [text("Show secret", "显示密钥"), text("Hide secret", "隐藏密钥"), text("hidden", "已隐藏")],
              )}
            />
          ) : null}
          {!notSent ? (
            <MessageActions
              sessionIdOverride={sessionIdOverride}
              msg={msg}
              className="user-msg-actions"
              ariaHidden={pending}
              onEdit={() => setEditing(true)}
            />
          ) : null}
        </>
      )}
    </div>
  );
  return (
    <RewindContextMenu msg={msg} sessionId={sessionId} enabled={!editing && !pending && !notSent}>
    <div
      className={
        "message user"
        + (editing ? " is-editing" : "")
        + (pending ? " is-pending" : "")
        + (groupedPrev && !editing ? " is-grouped-prev" : "")
        + (groupedNext && !editing ? " is-grouped-next" : "")
      }
      data-msg-id={msg.id}
      /* Same per-turn article semantics as the assistant bubble, so
         screen-reader users can step through the transcript turn by
         turn and hear who is speaking. */
      role="article"
      aria-label={sender || profile.name || text("User", "用户")}
    >
      {channel && !editing && !groupedPrev ? (
        <div className="user-channel-speaker">
          {[
            channelName(channel, text),
            sender,
            // Not addressed to the bot: its reply stays here, unposted.
            roomEvent.roomEvent ? text("overheard", "旁听") : "",
          ].filter(Boolean).join(" · ")}
        </div>
      ) : null}
      {msg.live_control && !editing && !groupedPrev ? <LiveControlMark className="user-channel-speaker" /> : null}
      {detachedAbove ? (
        <AttachmentChips variant="detached" sessionId={sessionId} items={attachments} pendingPreviews={pendingPreviews} />
      ) : null}
      {bubbleContent}
      {notSent && !editing ? (
        <NotSent msg={msg} sessionId={sessionId} withFiles={attachments.length > 0 || recordings.length > 0} />
      ) : null}
      {showFooter ? <div className="message-actions-footer" aria-hidden="true" /> : null}
    </div>
    </RewindContextMenu>
  );
}
