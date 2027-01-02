"use client";

/**
 * Messages that have not started yet, as one raised card docked above the
 * input box. First the Worker's list for the selected branch
 * (lib/chat/send/waiting-messages.ts), which every device shows alike, then the
 * rows of this window the Worker has not taken (lib/chat/send/send-queue.ts).
 *
 * Each row is one line: a tag says what becomes of the message, then the text,
 * then hover actions (add to this turn, retry, edit, remove). Clicking the text
 * expands the full message and its attachments. The heading collapses the
 * card; "Clear all" removes every row that is not being edited. Dragging a
 * row's line, or Alt+↑/↓ on its text, changes the order in which the Worker
 * starts the messages; a row going into the turn or being edited cannot be moved.
 *
 * A message open for editing does not start: the Worker keeps it, and those
 * after it, until it is saved or given up. If it left the list meanwhile, the
 * editor stays with the text, which can go as a new message.
 */

import { useEffect, useRef, useState } from "react";
import { Reorder, useDragControls } from "framer-motion";
import { useTranslation } from "@/lib/i18n";
import { dateText } from "@/lib/i18n/format";
import { MotionDrawer } from "@/components/ui/disclosure-motion";
import { branchUnknown, lockedRow, sendBranch, sendFromOutside, useSendQueue, type QueuedMessage } from "@/lib/chat/send/send-queue";
import { STOPPED, UNCONFIRMED } from "@/lib/chat/send/queue-storage";
import { changeWaitingMessage, useWaitingMessages, waitingIn } from "@/lib/chat/send/waiting-messages";
import { buildAttachmentEnvelope } from "@/lib/chat/send/attachment-marker";
import { queuedFilesReady, queuedHasAttachments, snapshotQueuedAttachments } from "@/lib/chat/send/queued-attachments";
import { sendRefusalNotice } from "@/lib/chat/send/send-refusal-notice";
import { WAITING_MESSAGES, workerSupports } from "@/lib/net/ws/worker-capabilities";
import type { WaitingMessage } from "@/lib/net/ws/wire.generated";
import { showToast } from "@/lib/format-utils/toast";
import { CornerDownRight, Pencil, X, Paperclip, ChevronRight, RotateCcw } from "lucide-react";
import { HoverTip } from "@/components/ui/tooltip";
import { Button } from "@/components/ui/button";
import { cn } from "@/lib/utils";
import { AttachmentStrip } from "../../composer/attach/strip/attachment-strip";
import { useComposerAttachments } from "../../composer/attach/use-composer-attachments";
import { attachmentsBlockSend } from "../../composer/attach/attachment-session-cache";
import { AttachmentChips } from "../attachments/user-attachments";
import { parseAttachments, type ParsedAttachment } from "@/lib/chat/transcript/message-attachments";
import { maskSecrets } from "@/lib/chat/transcript/secret-mask";
import { useSessionStore } from "@/lib/session-store";
import styles from "./queued-messages.module.css";
import editorStyles from "./message-editor.module.css";

const NO_ROWS: QueuedMessage[] = [];

type Text = ReturnType<typeof useTranslation>["text"];
type Tone = "steer" | "next" | "wait" | "error";
/** The tag, the optional visible note under the line, and the full status
 *  sentence announced to screen readers. */
interface RowState { tone: Tone; tag: string; note?: string; status: string }

function waitingState(message: WaitingMessage, text: Text): RowState {
  const next = text("Next turn", "下一轮");
  const queued = text("Queued", "排队中");
  if (message.editing) {
    const note = text("Being edited", "正在编辑");
    return { tone: "wait", tag: text("On hold", "已暂停"), note, status: note };
  }
  if (message.state === "into_turn") {
    return { tone: "steer", tag: text("This turn", "插入当前轮"),
      status: text("Waiting to add to current turn…", "等待补充到当前轮…") };
  }
  if (message.state === "held") {
    const note = message.note || refusalNote(message.code, text);
    return { tone: "error", tag: text("Not sent", "未发送"), note, status: note };
  }
  if (message.waits_for === "answer") {
    const note = text("Sends after the open request is answered", "处理完待回复的请求后发送");
    return { tone: "next", tag: next, note, status: note };
  }
  if (message.waits_for === "limit") {
    const at = dateText(text, message.until, "dayTime");
    const note = at ? text(`Sends when the usage limit resets, ${at}`, `用量限制重置后发送，${at}`)
      : text("Sends when the usage limit resets", "用量限制重置后发送");
    return { tone: "wait", tag: text("Usage limit", "用量限制"), note, status: note };
  }
  if (message.waits_for === "archived") {
    const note = text("Sends when the conversation is taken out of the archive", "对话取消归档后发送");
    return { tone: "wait", tag: text("Archived", "已归档"), note, status: note };
  }
  if (message.waits_for === "restart") {
    const note = text("Sends when it is known whether the interrupted turn continues", "确定被中断的轮次是否继续后发送");
    return { tone: "next", tag: next, note, status: note };
  }
  if (message.waits_for) return { tone: "next", tag: next, note: message.note, status: queued };
  const starting = text("Starting", "正在开始");
  return { tone: "wait", tag: starting, note: message.note, status: starting };
}

/** Why a message was not sent, in a sentence. */
function refusalNote(code: string | undefined, text: Text, words?: string): string {
  if (code === STOPPED) return text("Stopped before it was sent", "发送前已停止");
  if (code === "request_conflict") return text("This request ID was used for a different message. Edit to send.", "此请求 ID 已用于另一条消息，请编辑后发送。");
  return sendRefusalNotice(code, text) || words || text("Retry or edit", "可重试或编辑");
}

/** `branch` is the selected one; undefined while it is not read. */
function unsentState(row: QueuedMessage, text: Text, connected: boolean, branch: string | null | undefined): RowState {
  const onHold = text("On hold", "已暂停");
  const notSent = text("Not sent", "未发送");
  const unconfirmed = text("Delivery unconfirmed", "发送结果待确认");
  if (row.steerCommand) {
    const note = text("Checking whether the earlier turn received it", "正在确认之前的轮次是否已收到");
    return { tone: "wait", tag: text("Checking", "确认中"), note, status: note };
  }
  if (row.attachmentsPending) {
    const status = text("Loading attachments…", "正在读取附件…");
    return { tone: "wait", tag: status, status };
  }
  if (row.storedAttachmentIds && row.deliveryReason !== "request_conflict") {
    const note = text("Couldn't load attachments. Edit to attach the files again.", "无法读取附件。可编辑消息并重新添加附件。");
    return { tone: "error", tag: row.deliveryReason === UNCONFIRMED ? unconfirmed : notSent, note, status: note };
  }
  if (row.deliveryReason === UNCONFIRMED) return { tone: "error", tag: unconfirmed, status: unconfirmed };
  if (branchUnknown(row, branch)) {
    const note = branch === undefined ? text("Loading branch settings…", "正在加载分支设置…")
      : text("Branch unknown. Edit to queue on this branch.", "原分支未知。编辑后可在当前分支排队。");
    return { tone: "wait", tag: onHold, note, status: note };
  }
  if (row.deliveryError) {
    const note = refusalNote(row.deliveryReason, text, row.note);
    return { tone: "error", tag: notSent, note, status: note };
  }
  if (!connected) {
    const note = text("Sends when the connection is back", "连接恢复后发送");
    return { tone: "wait", tag: text("Waiting for connection", "等待连接"), note, status: note };
  }
  // A computer with an earlier version keeps no messages.
  const older = workerSupports(WAITING_MESSAGES) === false;
  if (older && row.branchId != null && row.branchId !== branch) {
    const note = text("Switch back to the original branch to send.", "切回原分支后可发送。");
    return { tone: "wait", tag: onHold, note, status: note };
  }
  if (row.busy || (older && !row.sending)) {
    return { tone: "next", tag: text("Next turn", "下一轮"), status: text("Queued", "排队中") };
  }
  const sending = text("Sending", "正在发送");
  return { tone: "wait", tag: sending, status: sending };
}

type EditorAttachments = Omit<
  ReturnType<typeof useComposerAttachments>,
  "composerRootRef" | "fileInputRef"
>;

function EditorForm({ sessionId, value, setValue, composerRootRef, fileInputRef, attachments, kept = [], onRemoveKept, note, blocked, saveLabel, onSave, onCancel }: {
  sessionId: string; value: string; setValue(value: string): void;
  composerRootRef: React.MutableRefObject<HTMLDivElement | null>;
  fileInputRef: React.RefObject<HTMLInputElement | null>;
  attachments: EditorAttachments;
  /** Files of the message that are already on the computer the Worker runs on. */
  kept?: ParsedAttachment[]; onRemoveKept?(index: number): void;
  note?: string; blocked: boolean; saveLabel: string; onSave(): void; onCancel(): void;
}) {
  const { text } = useTranslation();
  return <div className={styles.editor} ref={composerRootRef} data-file-drop=""
    onDragOver={attachments.onDragOver} onDragLeave={attachments.onDragLeave} onDrop={attachments.onDrop}>
    {kept.length > 0 && <div className="flex flex-wrap gap-[6px] p-[8px_12px_0]">{kept.map((item, index) =>
      <div className={`${editorStyles.existingItem} flex items-center min-w-0 max-w-full`} key={`${index}:${item.filename}`}>
        <AttachmentChips items={[item]} sessionId={sessionId} />
        <Button variant="ghost" size="icon-xs" type="button" aria-label={text(`Remove ${item.filename}`, `移除 ${item.filename}`)}
          onClick={() => onRemoveKept?.(index)}><X size={14} /></Button>
      </div>)}</div>}
    <AttachmentStrip sessionId={sessionId} pendingImages={attachments.pendingImages} pendingDocs={attachments.pendingDocs}
      imageError={attachments.imageError} fileInputRef={fileInputRef} onFileInputChange={attachments.onFileInputChange}
      onRemoveImage={attachments.removeImage} onRemoveDoc={attachments.removeDoc} onDismissError={() => attachments.setImageError(null)} />
    {note && <div role="status" className={styles.note} data-tone="error">{note}</div>}
    <textarea autoFocus aria-label={text("Edit queued message", "编辑排队消息")}
      value={value} rows={3} onChange={event => setValue(event.target.value)}
      onPaste={event => {
        if (event.clipboardData.files.length) {
          event.preventDefault(); void attachments.addFiles(Array.from(event.clipboardData.files));
        }
      }}
      onKeyDown={event => {
        if (event.key === "Escape") { event.preventDefault(); onCancel(); }
        if (event.key === "Enter" && (event.metaKey || event.ctrlKey)) { event.preventDefault(); if (!blocked) onSave(); }
      }} />
    <div className="flex items-center gap-[6px] px-[8px] pb-[8px]">
      <Button type="button" variant="elevated" size="sm" onClick={attachments.onPickImages}><Paperclip size={14} />{text("Add attachment", "添加附件")}</Button>
      <span className="flex-1" />
      <Button type="button" variant="elevated" size="sm" onClick={onCancel}>{text("Cancel", "取消")}</Button>
      <Button type="button" size="sm" onClick={onSave} disabled={blocked}>{saveLabel}</Button>
    </div>
  </div>;
}

/** Run `cleanup` once the component is really gone: a remount in the same
 *  moment (React's development check) keeps what the editor holds. */
function useWhenGone(cleanup: () => void): void {
  const mounted = useRef(false);
  const latest = useRef(cleanup);
  useEffect(() => { latest.current = cleanup; });
  useEffect(() => {
    mounted.current = true;
    return () => {
      mounted.current = false;
      queueMicrotask(() => { if (!mounted.current) latest.current(); });
    };
  }, []);
}

function UnsentEditor({ row, sessionId }: { row: QueuedMessage; sessionId: string }) {
  const { text } = useTranslation();
  const [value, setValue] = useState(row.text);
  const branch = useSessionStore(s => sendBranch(s.composerSettingsBySession?.[sessionId]));
  const unowned = branchUnknown(row, branch);
  const [initial] = useState(() => snapshotQueuedAttachments(row));
  const { composerRootRef, fileInputRef, ...attachments } = useComposerAttachments(`queue:${sessionId}:${row.id}`, initial);
  const cancel = () => {
    const queue = useSendQueue.getState();
    queue.endEdit(sessionId, row.id);
    queue.drain(sessionId);
  };
  useWhenGone(cancel);
  const needsFiles = Boolean(row.storedAttachmentIds) && !queuedFilesReady({ images: attachments.pendingImages, docs: attachments.pendingDocs });
  const blocked = needsFiles || (unowned && !branch) || Boolean(attachmentsBlockSend(attachments.pendingImages, attachments.pendingDocs))
    || (!value.trim() && !attachments.pendingImages.length && !attachments.pendingDocs.length && !row.recording);
  const save = () => {
    const queue = useSendQueue.getState();
    queue.updateDraft(sessionId, row.id, {
      text: value.trim(), images: attachments.pendingImages, docs: attachments.pendingDocs,
      ...(unowned && branch ? { assignBranch: branch } : {}),
    });
    queue.drain(sessionId);
  };
  return <EditorForm sessionId={sessionId} value={value} setValue={setValue}
    composerRootRef={composerRootRef} fileInputRef={fileInputRef} attachments={attachments} blocked={blocked}
    note={needsFiles ? text("Attach the files again before saving.", "请重新添加附件后再保存。") : undefined}
    saveLabel={unowned ? text("Queue on this branch", "在当前分支排队") : text("Save", "保存")} onSave={save} onCancel={cancel} />;
}

const LEFT_THE_LIST = ["waiting_message_gone", "waiting_message_taken"];

/** Edits a message the Worker keeps, as it was when the editor opened. */
function WaitingEditor({ message, sessionId, onClose }: { message: WaitingMessage; sessionId: string; onClose(): void }) {
  const { text } = useTranslation();
  const [initial] = useState(() => parseAttachments(message.text, true));
  const [value, setValue] = useState(initial.text);
  const [kept, setKept] = useState(initial.attachments);
  const [refusal, setRefusal] = useState<{ code: string; error: string } | null>(null);
  const [saving, setSaving] = useState(false);
  const { composerRootRef, fileInputRef, ...attachments } = useComposerAttachments(`queue:${sessionId}:${message.id}`, NO_FILES);
  const { id } = message;
  const saved = useRef(false);
  useWhenGone(() => {
    if (!saved.current) void changeWaitingMessage(sessionId, id, { do: "release" });
  });
  // The Worker gives an edit up with the connection it came by.
  const connected = useSessionStore((s) => s.wsStatus === "open");
  const lost = useRef(false);
  useEffect(() => {
    if (!connected) { lost.current = true; return; }
    if (!lost.current) return;
    lost.current = false;
    void changeWaitingMessage(sessionId, id, { do: "edit" }).then((refused) => { if (refused?.code) setRefusal(refused); });
  }, [connected, sessionId, id]);
  const gone = LEFT_THE_LIST.includes(refusal?.code ?? "");
  const blocked = saving || Boolean(attachmentsBlockSend(attachments.pendingImages, attachments.pendingDocs))
    || (!value.trim() && !kept.length && !attachments.pendingImages.length && !attachments.pendingDocs.length && !initial.recordings.length);
  const save = async () => {
    // The markers of the files that stay go back into the text. The Worker
    // writes those of the files it is sent.
    const markers = [...kept, ...initial.recordings].flatMap(({ raw }) => raw ? [raw] : []);
    const withMarkers = (more: string[] = []) => [[...markers, ...more].join("\n"), value.trim()].filter(Boolean).join("\n\n");
    if (gone) {
      if (!sendFromOutside(sessionId, withMarkers(), { images: attachments.pendingImages, docs: attachments.pendingDocs })) return;
      saved.current = true;
      onClose();
      return;
    }
    setSaving(true);
    const envelope = buildAttachmentEnvelope(attachments.pendingImages, attachments.pendingDocs);
    const byPath = buildAttachmentEnvelope([], attachments.pendingDocs.filter((doc) => doc.sourcePath || typeof doc.dataB64 !== "string"));
    const payload = [...envelope.imagesPayload, ...envelope.docsPayload];
    const refused = await changeWaitingMessage(sessionId, id, {
      do: "edit", text: withMarkers(byPath.mentions), files: kept.flatMap((item) => item.sourcePath || item.path || []),
      ...(payload.length ? { attachments: payload } : {}),
    });
    setSaving(false);
    if (refused) { setRefusal(refused); return; }
    saved.current = true;
    onClose();
  };
  return <EditorForm sessionId={sessionId} value={value} setValue={setValue}
    composerRootRef={composerRootRef} fileInputRef={fileInputRef} attachments={attachments}
    kept={kept} onRemoveKept={(index) => setKept(kept.filter((_, at) => at !== index))}
    note={refusal?.error} blocked={blocked}
    saveLabel={gone ? text("Send as a new message", "作为新消息发送") : text("Save", "保存")}
    onSave={() => void save()} onCancel={onClose} />;
}
const NO_FILES = { images: [], docs: [] };

function RowAction({ label, onClick, disabled, children }: {
  label: string; onClick(): void; disabled?: boolean; children: React.ReactNode;
}) {
  return <HoverTip label={label}>
    <Button type="button" variant="ghost" size="icon-xs" disabled={disabled} onClick={onClick} aria-label={label}>
      {children}
    </Button>
  </HoverTip>;
}

/** One line of the card. `editor` takes the line's place while it is edited. */
function QueueRow({ id, state, body, at, files, fileCount, badge, recording, sessionId, movable = false, onMove, onDropped, editor, children }: {
  id: string; state: RowState; body: string; at: number; sessionId: string;
  /** Files still in this window, and how many the message has. */
  files?: Pick<QueuedMessage, "images" | "docs">; fileCount: number;
  badge?: React.ReactNode; recording?: boolean;
  movable?: boolean; onMove?(delta: -1 | 1): void; onDropped?(): void;
  editor?: React.ReactNode;
  /** The hover actions. */
  children: React.ReactNode;
}) {
  const { text } = useTranslation();
  const [expanded, setExpanded] = useState(false);
  const inputRef = useRef<HTMLInputElement>(null);
  const controls = useDragControls();
  // The click that ends a drag must not also toggle the row open.
  const dragged = useRef(false);
  // Display only: the message still goes with its secrets intact.
  const parsed = parseAttachments(maskSecrets(body));
  const firstLine = parsed.text.split("\n").find(line => line.trim()) ?? "";
  if (editor) {
    return <Reorder.Item as="article" value={id} dragListener={false} className={styles.row}
      data-queued-message={id} data-editing="true"
      aria-label={text("Queued message", "排队消息")}>
      {editor}
      <span role="status" className={styles.srOnly}>{text("Editing · send paused", "编辑中，暂停发送")}</span>
    </Reorder.Item>;
  }
  return <Reorder.Item as="article" value={id} dragListener={false} dragControls={controls}
    className={styles.row} data-queued-message={id} data-tone={state.tone}
    aria-label={text("Queued message", "排队消息")}
    whileDrag={{ boxShadow: "var(--shadow)", zIndex: 1 }}
    transition={{ type: "spring", stiffness: 600, damping: 40 }}
    onDragStart={() => { dragged.current = true; }}
    onDragEnd={() => {
      window.setTimeout(() => { dragged.current = false; }, 50);
      onDropped?.();
    }}>
    <div className="relative flex items-center gap-[8px] min-h-[36px] p-[0_8px_0_14px]" onPointerDown={(event) => {
      if (!movable || event.button !== 0) return;
      if ((event.target as Element).closest(`.${styles.actions}`)) return;
      controls.start(event);
    }}>
      <span className={styles.tag} data-tone={state.tone}>
        {state.tone === "steer" || state.tone === "wait" ? <i aria-hidden="true" /> : null}
        {state.tag}
      </span>
      {fileCount > 0 && <span className={styles.files}><Paperclip size={12} aria-hidden="true" />{fileCount}</span>}
      {badge}
      <button type="button" className={styles.text} aria-expanded={expanded}
        aria-keyshortcuts={movable ? "Alt+ArrowUp Alt+ArrowDown" : undefined}
        onClick={() => { if (!dragged.current) setExpanded(!expanded); }}
        onKeyDown={(event) => {
          if (!movable || !event.altKey || (event.key !== "ArrowUp" && event.key !== "ArrowDown")) return;
          event.preventDefault();
          onMove?.(event.key === "ArrowUp" ? -1 : 1);
        }}>
        {recording && text("Recording attached", "已附加录制")}
        {recording && firstLine && " · "}
        {firstLine || (!recording && text("Attachments", "附件"))}
      </button>
      <div className={styles.actions}>
        <span className="message-timestamp">
          {dateText(text, at, "time")}
        </span>
        {children}
      </div>
    </div>
    {state.note && <div className={styles.note} data-tone={state.tone}>{state.note}</div>}
    <span role="status" className={styles.srOnly}>{state.status}</span>
    <MotionDrawer open={expanded}>
      <div className="flex flex-col gap-[6px] p-[0_14px_10px]">
        {files && queuedHasAttachments(files) && <AttachmentStrip sessionId={sessionId} readOnly pendingImages={files.images ?? []} pendingDocs={files.docs ?? []}
          imageError={null} fileInputRef={inputRef} onFileInputChange={() => {}}
          onRemoveImage={() => {}} onRemoveDoc={() => {}} onDismissError={() => {}} />}
        <AttachmentChips sessionId={sessionId} items={parsed.attachments} />
        {parsed.text && <div className={styles.content}>{parsed.text}</div>}
      </div>
    </MotionDrawer>
  </Reorder.Item>;
}

function WaitingRow({ message, sessionId, running, editing, onEdit, onEditDone, ...order }: {
  message: WaitingMessage; sessionId: string; running: boolean; editing: boolean;
  onEdit(): void; onEditDone(): void; movable: boolean; onMove(delta: -1 | 1): void; onDropped(): void;
}) {
  const { text } = useTranslation();
  const [asking, setAsking] = useState(false);
  const ask = async (change: "edit" | "withdraw" | "now" | "start") => {
    setAsking(true);
    const refused = await changeWaitingMessage(sessionId, message.id, { do: change });
    setAsking(false);
    if (refused) showToast(refused.error, { tone: "error", sessionId });
    return !refused;
  };
  const held = message.state === "held";
  const delayed = message.state === "waiting" && (message.waits_for === "limit" || message.waits_for === "archived");
  const canSteer = running && message.state === "waiting" && !message.editing && (message.waits_for === "turn" || message.waits_for === "answer");
  return <QueueRow {...order} id={message.id} sessionId={sessionId} state={waitingState(message, text)} body={message.text}
    at={message.queued_at} fileCount={message.files.length}
    editor={editing ? <WaitingEditor message={message} sessionId={sessionId} onClose={onEditDone} /> : undefined}>
    {canSteer && <RowAction label={text("Add to this turn", "插入当前轮")} disabled={asking}
      onClick={() => void ask("now")}><CornerDownRight size={14} /></RowAction>}
    {(held || delayed) && <RowAction label={held ? text("Retry send", "重试发送") : text("Send now", "立即发送")} disabled={asking}
      onClick={() => void ask("start")}><RotateCcw size={14} /></RowAction>}
    <RowAction label={text("Edit queued message", "编辑排队消息")} disabled={asking}
      onClick={() => void ask("edit").then((opened) => { if (opened) onEdit(); })}><Pencil size={14} /></RowAction>
    <RowAction label={text("Remove from queue", "从队列移除")} disabled={asking}
      onClick={() => void ask("withdraw")}><X size={14} /></RowAction>
  </QueueRow>;
}

function UnsentRow({ row, sessionId }: { row: QueuedMessage; sessionId: string }) {
  const { text } = useTranslation();
  const connected = useSessionStore((s) => s.wsStatus === "open");
  const branch = useSessionStore(s => sendBranch(s.composerSettingsBySession?.[sessionId]));
  const queue = useSendQueue.getState();
  const busy = lockedRow(row) || row.attachmentsPending;
  const canRetry = !busy && row.deliveryError && row.deliveryReason !== "request_conflict" && !branchUnknown(row, branch);
  return <QueueRow id={row.id} sessionId={sessionId} state={unsentState(row, text, connected, branch)} body={row.text}
    at={row.queuedAt} files={row} fileCount={(row.images?.length ?? 0) + (row.docs?.length ?? 0)} recording={Boolean(row.recording)}
    badge={row.compare && <span className={styles.tag} data-tone="next" data-tip={row.compare.columns.map(({ model }) => model).join(", ")}>
      {text(`${row.compare.columns.length} models`, `${row.compare.columns.length} 个模型`)}
    </span>}
    editor={row.editing ? <UnsentEditor row={row} sessionId={sessionId} /> : undefined}>
    {canRetry && <RowAction label={row.storedAttachmentIds ? text("Retry with attachments", "重试读取附件并发送") : text("Retry send", "重试发送")}
      onClick={() => queue.retryDraft(sessionId, row.id)}><RotateCcw size={14} /></RowAction>}
    <RowAction label={text("Edit queued message", "编辑排队消息")} disabled={busy}
      onClick={() => queue.beginEdit(sessionId, row.id)}><Pencil size={14} /></RowAction>
    <RowAction label={text("Remove from queue", "从队列移除")} disabled={busy}
      onClick={() => queue.removeDraft(sessionId, row.id)}><X size={14} /></RowAction>
  </QueueRow>;
}

/** Those of `ids` the transcript shows, joined so the value compares. */
function shownInTranscript(sessionId: string, ids: string[]) {
  return (s: ReturnType<typeof useSessionStore.getState>) => {
    if (!ids.length) return "";
    const wanted = new Set(ids);
    const rows = s.rowsByView[sessionId] ?? {};
    return (s.messageOrder[sessionId] ?? []).map((rowId) => rows[rowId]?.clientRequestId ?? "")
      .filter((id) => wanted.has(id)).join("\n");
  };
}

export function QueuedMessages({ sessionId }: { sessionId: string | null }) {
  const { text } = useTranslation();
  const list = useWaitingMessages(waitingIn(sessionId));
  const unsent = useSendQueue(s => sessionId ? s.queues[sessionId] ?? NO_ROWS : NO_ROWS);
  const [collapsed, setCollapsed] = useState(false);
  const [clearing, setClearing] = useState(false);
  /** Messages being edited here, as they were when the editor opened. */
  const [edits, setEdits] = useState<WaitingMessage[]>([]);
  /** The order while a row is dragged and until the Worker answered. */
  const [order, setOrder] = useState<string[] | null>(null);
  const branch = useSessionStore(s => sendBranch(sessionId ? s.composerSettingsBySession?.[sessionId] : undefined));
  const running = useSessionStore(s => Boolean(sessionId && s.runningTasks[sessionId]));
  const sent = useSessionStore(shownInTranscript(sessionId ?? "",
    [...list.map(({ id }) => id), ...unsent.flatMap((row) => row.sending ? [row.request.requestId] : [])])).split("\n");
  if (!sessionId) return null;

  const isEdited = (id: string) => edits.some((edit) => edit.id === id);
  const listed = [
    ...list.filter((message) => isEdited(message.id)
      || ((!message.branch_id || message.branch_id === branch) && !sent.includes(message.id))),
    // One that left the list keeps its editor.
    ...edits.filter((edit) => !list.some(({ id }) => id === edit.id)),
  ];
  const place = (id: string) => { const at = order?.indexOf(id) ?? -1; return at < 0 ? listed.length : at; };
  const waiting = order ? [...listed].sort((a, b) => place(a.id) - place(b.id)) : listed;
  const rows = unsent.filter((row) => !(row.sending && sent.includes(row.request.requestId))
    && !list.some(({ id }) => id === row.request.requestId));
  const count = waiting.length + rows.length;
  if (!count) return null;

  const pinned = (message: WaitingMessage) => message.state === "into_turn" || Boolean(message.editing) || isEdited(message.id);
  const movable = waiting.filter((message) => !pinned(message)).length > 1;
  const reorder = (ids: string[]) => setOrder(ids.filter((id) => waiting.some((message) => message.id === id)));
  const move = async (id: string, ids: string[]) => {
    const before = ids.slice(ids.indexOf(id) + 1).find((other) => list.some((message) => message.id === other));
    const now = listed.map((message) => message.id);
    if (now[now.indexOf(id) + 1] !== before) {
      setOrder(ids);
      const refused = await changeWaitingMessage(sessionId, id, { do: "move", ...(before ? { before } : {}) });
      if (refused) showToast(refused.error, { tone: "error", sessionId });
    }
    setOrder(null);
  };
  const step = (id: string, delta: -1 | 1) => {
    const ids = waiting.map((message) => message.id);
    const index = ids.indexOf(id);
    // Past the next row that can move too: the place among others says nothing.
    let target = index + delta;
    while (waiting[target] && pinned(waiting[target])) target += delta;
    if (!waiting[target]) return;
    ids.splice(index, 1);
    ids.splice(target, 0, id);
    void move(id, ids);
  };
  const clear = async () => {
    setClearing(true);
    let refused: { code: string; error: string } | null = null;
    // From the last: the Worker must not start one that is about to go.
    for (const message of waiting.filter((item) => !item.editing && !isEdited(item.id)).reverse()) {
      const answer = await changeWaitingMessage(sessionId, message.id, { do: "withdraw" });
      if (answer && answer.code !== "waiting_message_gone") refused = answer;
    }
    if (refused) showToast(refused.error, { tone: "error", sessionId });
    const queue = useSendQueue.getState();
    queue.clearDrafts(sessionId);
    queue.drain(sessionId);
    setClearing(false);
  };
  const adding = waiting.filter((message) => message.state === "into_turn").length;
  const editing = edits.length > 0 || rows.some(row => row.editing);
  const clearable = waiting.some((message) => !message.editing && !isEdited(message.id)) || rows.some(row => !lockedRow(row));
  return <section className={`${styles.card} composer-queue`} data-queued-messages aria-label={text("Queued messages", "排队消息")}>
    <button type="button" className={styles.heading} disabled={editing} aria-expanded={!collapsed}
      onClick={() => setCollapsed(!collapsed)}>
      <span className={styles.title}>
        {text(`${count} queued ${count === 1 ? "message" : "messages"}`, `${count} 条排队消息`)}
      </span>
      {adding > 0 && <span className={styles.sub}>
        {text(`· ${adding} adding to this turn`, `· ${adding} 条插入当前轮`)}
      </span>}
      <span className="flex-1" />
      <span className={styles.chevron} aria-hidden="true">
        <ChevronRight size={14} className={cn("op-disclosure-chev", !collapsed && "rotate-90")} />
      </span>
    </button>
    <MotionDrawer open={!collapsed}>
      <Reorder.Group as="div" axis="y" className={styles.list} values={[...waiting, ...rows].map(row => row.id)} onReorder={reorder}>
        {waiting.map((message) => <WaitingRow key={message.id} message={edits.find(({ id }) => id === message.id) ?? message}
          sessionId={sessionId} running={running} editing={isEdited(message.id)}
          onEdit={() => setEdits((all) => [...all.filter(({ id }) => id !== message.id), message])}
          onEditDone={() => setEdits((all) => all.filter(({ id }) => id !== message.id))}
          movable={movable && !pinned(message)} onMove={(delta) => step(message.id, delta)}
          onDropped={() => { if (order) void move(message.id, order); }} />)}
        {rows.map((row) => <UnsentRow key={row.id} row={row} sessionId={sessionId} />)}
      </Reorder.Group>
      <div className={styles.foot}>
        <Button type="button" variant="destructive" size="xs" disabled={!clearable || clearing} onClick={() => void clear()}>
          {text("Clear all", "全部清除")}
        </Button>
      </div>
    </MotionDrawer>
  </section>;
}
