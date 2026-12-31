"use client";

/**
 * Chat turn submit + stop.
 *
 * `submit` first recognizes a whole-input registered function expression,
 * then a slash command (during a run and while a request waits too), then
 * a reply to a waiting request, or a message. A message has its long-paste
 * tokens and `@path` mentions expanded and goes to the send queue
 * (lib/chat/send/send-queue.ts), which writes it to the socket at once when it
 * can and keeps it until the Worker has it. During a run the Worker adds it to
 * the running turn or keeps it for the next one.
 *
 * `stop` sends `execution.cancel` for the current execution, patches the
 * live assistant to cancelled, and clears runningTask so the composer is
 * free at once. Server cancelled still wins on reload.
 */
import { sayStopNotSent, sayStopRequested } from "@/lib/chat/run/stop-notices";
import { executionStops, sendStops } from "@/lib/chat/run/stop-records";
import { sendExecutionCancel, sendRequestCancel } from "@/lib/execution/cancel-execution";
import { getPendingUserRequestId } from "@/lib/chat/send/pending-user-text";
import { useCallback } from "react";

import { addToDraft } from "@/lib/chat/add-to-draft";
import { selectViewRows, useSessionStore } from "@/lib/session-store";
import { stopOverlay } from "@/lib/chat/transcript/model/apply-transcript-update";
import { getSocket } from "@/lib/net/ws/socket";
import { parseFunctionInvocation } from "@/lib/execution/function-invocation";
import { showToast } from "@/lib/format-utils/toast";
import { awaitingAdmission } from "@/lib/chat/send/chat-admission";
import { captureSendBranch, enqueueMessage, selectedSendBranch } from "@/lib/chat/send/send-queue";
import { STOPPED } from "@/lib/chat/send/queue-storage";
import { openDecisionFor, protectedFormOpen, sendWaitAnswer } from "@/lib/chat/decisions/answer-wait";
import { translateText } from "@/lib/i18n";
import { useFunctions } from "@/lib/abilities/functions-store";
import { attachmentsBlockSend } from "../attach/attachment-session-cache";
import { expandAtMentions, type MentionScope } from "../attach/mention/at-mention";
import { expandPasteTokens, expandPasteTokensDelimited, missingPasteIds, takePastedSpans } from "../paste/paste-store";
import { elementsForBody } from "@/lib/chat/send/paste-elements";
import "./send-chat-message";
import { composerKey, recordingPlaceholder, useRecordingStore } from "@/lib/recording/recording-store";
import { defaultScrollerKey, noteTakeLatest } from "@/lib/chat/history/chat-scroll";
import { resolveFnFormSessionId } from "../modes/fn-form/session-target";
import type { useComposerAttachments } from "../attach/use-composer-attachments";
import type { useSlashMenu } from "../slash/use-slash-menu";
import type { FunctionDispatcher } from "../modes/fn-form/use-function-dispatch";
import { isSettled } from "@/lib/chat/transcript/model/row-status";
import { chosenComparison, closeCompare, compareCode, loadCompareCode, toggleCompare } from "@/lib/chat/compare/compare-state";
import { operationCancelCommand } from "@/lib/chat/run/run-operation";
import { beginsReply } from "@/lib/research/command";

type Attachments = ReturnType<typeof useComposerAttachments>;

export interface ChatSubmitOptions {
  bound: string | null;
  input: string;
  activeChatKey: string | null;
  currentSessionId: string | null;
  isRunning: boolean;
  noEnabledModels: boolean;
  promptNeedModel(): void;
  send(payload: unknown): boolean;
  setComposerInputFor(ownerKey: string | null, value: string): void;
  setHistoryIndex(index: number): void;
  slash: ReturnType<typeof useSlashMenu>;
  pendingImages: Attachments["pendingImages"];
  pendingDocs: Attachments["pendingDocs"];
  clearAttachmentsAfterSubmit: Attachments["clearAfterSubmit"];
  thinking: string;
  webSearchEnabled: boolean;
  fastEnabled: boolean;
  fastSupported: boolean;
  dispatchFunction: FunctionDispatcher;
  /** Where `@path` mentions resolve: this chat's working directory. */
  mentionScope?: MentionScope | null;
  /** `/voice`: start or end the voice conversation of a chat. */
  toggleVoice?: (chat: string) => void;
}

/** Where a message typed during a run goes: `steer` adds it to the current
 *  turn at its next step (Enter, the send button); `queue` keeps it for the
 *  next turn (⌘/Ctrl+Enter). */
export type RunningSendMode = "queue" | "steer";

/** A message that does not come from the composer: it is sent as typed text
 *  is, and the draft, attachments and recording there stay as they are. */
export interface SubmitPayload {
  text: string;
  images?: Attachments["pendingImages"];
}

// Preparation belongs to the draft owner across focused and bound composers.
const preparingSends = new Map<string | null, {
  intent: string; stopped: boolean; keepDraft: boolean; branch: ReturnType<typeof captureSendBranch>;
}>();

function socketOpen(): boolean {
  return getSocket()?.readyState === WebSocket.OPEN;
}

export function draftOf(owner: string | null): string {
  const drafts = useSessionStore.getState().composerDrafts;
  return (owner ? drafts[owner] : drafts.__new__) ?? "";
}

const sayStillPreparing = () => showToast(translateText(
  "An earlier message is still preparing. This draft was not sent; send it again when preparation finishes.",
  "上一条消息仍在准备中，这份草稿没有发送。请在准备完成后重新发送。",
), { tone: "error" });

export function useChatSubmit({
  bound,
  input: draftInput,
  activeChatKey,
  currentSessionId,
  isRunning,
  noEnabledModels,
  promptNeedModel,
  send,
  setComposerInputFor,
  setHistoryIndex,
  slash,
  pendingImages: draftImages,
  pendingDocs: draftDocs,
  clearAttachmentsAfterSubmit,
  thinking,
  webSearchEnabled,
  fastEnabled,
  fastSupported,
  dispatchFunction,
  mentionScope = null,
  toggleVoice,
}: ChatSubmitOptions) {
  const serviceTier = fastEnabled && fastSupported ? "priority" : "default";

  // A slash command belongs to this composer's conversation like a typed
  // message does, and takes the same way: a draft's local_* id and its
  // permission mode, Agent, project and folders ride along. One that is an
  // ordinary turn (/skill, /task, /merge) waits for a running one. One the
  // server runs (`command`: /goal, /rename …) runs beside it, and has no
  // bubble until the server says it is a message: a command that only
  // answers (/goal status) leaves just its reply line.
  const sendSlash = useCallback((text: string, command: boolean): boolean => {
    const owner = activeChatKey ?? currentSessionId;
    const branchId = selectedSendBranch(owner);
    if (!owner || branchId === undefined) return false;
    const queuedId = enqueueMessage(owner, {
      text, branchId, thinking, webSearchEnabled, serviceTier, background: bound !== null, ...(command ? { command } : {}),
    });
    noteTakeLatest({
      sessionId: owner,
      scrollerKey: defaultScrollerKey(owner, bound !== null),
      turnSeed: `queue:${queuedId}`,
      reason: "send",
    });
    return Boolean(queuedId);
  }, [activeChatKey, currentSessionId, thinking, webSearchEnabled, serviceTier, bound]);

  /** Run `text` as a slash command. False when it names no command; true
   *  when it was one (the draft is cleared only when it ran). For a command
   *  that is not the draft (`own`) the draft stays: what the command writes
   *  into the composer, or its text when it could not run, comes after it. */
  const runSlash = useCallback((text: string, own = false): boolean => {
    const owner = activeChatKey ?? currentSessionId;
    const outcome = slash.runCommand(text, {
      busy: isRunning || Boolean(openDecisionFor(owner)),
      sendChat: (command) => sendSlash(command, false),
      sendCommand: (command) => sendSlash(command, true),
      toggleVoice: () => { if (owner) toggleVoice?.(owner); },
      toggleCompare: (keep) => { if (owner) toggleCompare(owner, keep); },
      ...(own ? { setInput: (value: string) => addToDraft(owner, value) } : {}),
    });
    if (!outcome) return false;
    if (own) {
      if (outcome === "failed") addToDraft(owner, text);
      return true;
    }
    if (outcome === "ran") setComposerInputFor(owner, "");
    if (outcome === "ran" || outcome === "filled") setHistoryIndex(-1);
    slash.close();
    return true;
  }, [activeChatKey, currentSessionId, slash, isRunning, sendSlash, setComposerInputFor, setHistoryIndex, toggleVoice]);

  /** Send the draft, or `own` in its place. False when nothing was sent and
   *  `own` is still the caller's to keep; the draft then stays in its box. */
  const submit = useCallback(async (runningMode: RunningSendMode = "steer", own?: SubmitPayload): Promise<boolean> => {
    const submitOwnerKey = activeChatKey ?? currentSessionId;
    const input = own ? own.text : draftInput;
    const pendingImages = own ? own.images ?? [] : draftImages;
    const pendingDocs = own ? [] : draftDocs;
    // `own` can follow another send within one render.
    const running = isRunning || Boolean(own && submitOwnerKey && useSessionStore.getState().runningTasks[submitOwnerKey]);
    // The models chosen above the box are for the draft; text sent for it goes to one.
    const compare = own ? undefined : chosenComparison(submitOwnerKey);
    const recordingKey = composerKey(bound);
    const recording = own ? null : useRecordingStore.getState().pending[recordingKey];
    const trimmed = input.trim();
    const invocation = parseFunctionInvocation(
      trimmed,
      useFunctions.getState().functions,
    );
    if (invocation.kind === "invalid") {
      useSessionStore.getState().openFnForm(invocation.fn, invocation.prefill);
      showToast(translateText(`Invalid function call: ${invocation.error}`, `函数调用无效：${invocation.error}`), { tone: "error" });
      return true;
    }
    if (invocation.kind === "valid") {
      if (pendingImages.length > 0 || pendingDocs.length > 0) {
        showToast(translateText(
          "Attachments cannot be added to a direct function call. Remove them or send a normal message.",
          "直接调用函数时不能添加附件。请移除附件，或发送普通消息。",
        ), { tone: "error" });
        return false;
      }
      const accepted = dispatchFunction(invocation.fn, invocation.kwargs);
      if (!accepted) return false;
      if (submitOwnerKey) {
        noteTakeLatest({
          sessionId: submitOwnerKey,
          scrollerKey: defaultScrollerKey(submitOwnerKey, bound !== null),
          turnSeed: `slash:${Date.now()}`,
          reason: "send",
        });
      }
      if (own) return true;
      setComposerInputFor(submitOwnerKey, "");
      setHistoryIndex(-1);
      slash.close();
      return true;
    }
    // Slash dispatch is decided by the REGISTRY (runCommand returns false
    // when the first word names nothing), not by whether the menu happens
    // to be open: the menu closes on the space that begins the arguments,
    // so gating on it sent every `/cmd <args>` to the model as prose. A
    // message that merely starts with `/` still goes out as a normal turn.
    // It comes before the run and request checks below: `/compact 5000`
    // typed during a run is still a command, not text for the model.
    // The question of a research goes the way of a message, with its pasted
    // text and its files, and waits while a turn runs. The Worker runs the
    // command.
    const asMessage = beginsReply(trimmed);
    if (trimmed.startsWith("/") && !asMessage && runSlash(trimmed, Boolean(own))) return true;
    // What is typed here goes to the agent, and while a protected form is open
    // it may be the password.
    if (!own && protectedFormOpen(submitOwnerKey)) {
      showToast(translateText(
        "Text typed here goes to the agent. Fill in the protected form above, or cancel it first.",
        "在这里输入的内容会交给 Agent。请填写上方的受保护表单，或先取消它。"), { tone: "error" });
      return false;
    }
    // A run that waits on a request in this conversation takes what is typed
    // here as the reply to it (the card's "tell the agent instead"): a new
    // turn would leave that run waiting behind it.
    // The send can reach the socket before React delivers isRunning: a second
    // submit in that gap is a message of its own.
    const taken = running || Boolean(submitOwnerKey && awaitingAdmission(submitOwnerKey));
    const waiting = !taken && !asMessage ? openDecisionFor(submitOwnerKey) : null;
    if (waiting && submitOwnerKey) {
      if (!trimmed) return false;
      if (pendingImages.length > 0 || pendingDocs.length > 0) {
        showToast(translateText(
          "The agent is waiting on the request above. Answer it, or send text without attachments to reply.",
          "agent 正在等上面的请求。先答复它，或者只发文字作为回复。"), { tone: "error" });
        return false;
      }
      if (missingPasteIds(trimmed).size > 0) return false;
      const reply = expandPasteTokens(trimmed);
      if (!own) {
        setComposerInputFor(submitOwnerKey, "");
        setHistoryIndex(-1);
      }
      const sent = await sendWaitAnswer(waiting, "execution.wait.decline", reply, translateText,
        (id) => useSessionStore.getState().dequeueDecision(id));
      if (sent) {
        noteTakeLatest({
          sessionId: submitOwnerKey,
          scrollerKey: defaultScrollerKey(submitOwnerKey, bound !== null),
          turnSeed: `wait:${Date.now()}`,
          reason: "send",
        });
      }
      // Not delivered: the text goes back into the box, never lost, unless
      // something newer was typed there meanwhile. It goes back as typed,
      // paste chips included, while their content is still kept.
      if (!sent && !own && !draftOf(submitOwnerKey).trim()) {
        setComposerInputFor(submitOwnerKey, missingPasteIds(trimmed).size > 0 ? reply : trimmed);
      }
      return Boolean(sent);
    }
    if (compare && compareCode()?.comparisonReady(submitOwnerKey, pendingImages.length > 0) === false) return false;
    if (!submitOwnerKey) return false;
    const branch = captureSendBranch(submitOwnerKey);
    if (branch() === undefined) {
      showToast(translateText("Wait for this branch’s settings to load before sending.", "请等当前分支的设置加载后再发送。"));
      return false;
    }
    if (recording && (running || !socketOpen())) {
      showToast(running
        ? translateText("Send the recording after the current turn finishes.", "请在当前轮次结束后再发送录音。")
        : translateText("Not connected. Send the recording after the connection is back.", "未连接。请在连接恢复后再发送录音。"), { tone: "error" });
      return false;
    }
    // Allow image-only submits — the LLM can answer "describe this
    // screenshot" without text. Otherwise require at least one of
    // text, an attached image or a recording.
    if (!trimmed && pendingImages.length === 0 && pendingDocs.length === 0 && !recording) return false;
    // No enabled model → don't send. Routing a turn with nothing
    // enabled would silently run on a pinned default (the user disabled
    // everything on purpose). Point them at the top-bar picker instead.
    if (!running && noEnabledModels) {
      promptNeedModel();
      return false;
    }
    // Block submit while any attachment is still being decoded or a
    // read failed. Sending would drop the item or deliver an empty
    // payload; keep the draft so the user can wait, retry, or remove.
    if (attachmentsBlockSend(pendingImages, pendingDocs)) return false;
    // Block submit if any paste token in the draft has lost its
    // backing content. The chip row renders these in red and the send
    // button is disabled, but an Enter-key submit can come before that.
    if (missingPasteIds(trimmed).size > 0) return false;
    const intent = JSON.stringify({ input, branch: branch(), thinking, compare, webSearchEnabled, serviceTier,
      images: pendingImages.map(({ id }) => id), docs: pendingDocs.map(({ id }) => id) });
    const previous = own ? undefined : preparingSends.get(submitOwnerKey);
    if (previous) {
      if (previous.intent !== intent) {
        // This draft was not sent, even when its text is the same.
        previous.keepDraft = true;
        sayStillPreparing();
      }
      return false;
    }
    const preparation = { intent, stopped: false, keepDraft: false, branch };
    if (!own) preparingSends.set(submitOwnerKey, preparation);
    try {
      // Expand long-paste tokens (``[Pasted #N +M lines]``) back into the
      // outgoing text: clearing the draft may drop their stored content.
      // Pasted spans stay delimited until every rewrite has run, so their
      // final position can be recorded for the collapsed bubble.
      let body = expandPasteTokensDelimited(trimmed);
      // Then resolve ``@path`` mentions to references via the worker's
      // HTTP API. Mentions that fail to resolve stay as the original
      // ``@path`` token (no silent data loss).
      try {
        body = (await expandAtMentions(body, mentionScope)).text;
      } catch {
        /* network blip — send the raw text */
      }
      const pasted = takePastedSpans(body);
      // Measured on the body: attachment markers are prepended when it is
      // sent, and the records count from the end of the message. Behind the
      // command of a research its files stand at the end instead.
      const textElements = asMessage && pendingImages.length + pendingDocs.length > 0 ? [] : elementsForBody(pasted.text, pasted.spans);
      const queuedId = enqueueMessage(submitOwnerKey, {
        branchId: branch(),
        text: pasted.text,
        ...(textElements.length > 0 ? { textElements } : {}),
        images: pendingImages,
        docs: pendingDocs,
        ...(recording ? { recording: { id: recording.id, placeholder: recordingPlaceholder(recording) } } : {}),
        thinking,
        webSearchEnabled,
        serviceTier,
        // A bound (split-pane) composer writes the same payload but must not
        // flip the focused shell's welcome/run singletons.
        background: bound !== null,
        ...(compare ? { compare } : {}),
        // Several models answer a message of their own, not one added to this turn.
        ...(running && runningMode === "steer" && !compare && !asMessage ? { now: true } : {}),
        ...(preparation.stopped ? { deliveryError: true, deliveryReason: STOPPED } : {}),
      }, pendingImages.length + pendingDocs.length);
      if (!queuedId) return false;
      if (compare) closeCompare(submitOwnerKey);
      if (recording && useRecordingStore.getState().pending[recordingKey]?.id === recording.id) {
        useRecordingStore.getState().setPending(recordingKey, null);
      }
      if (!own) {
        // Files and text added while the mentions resolved stay in the box.
        clearAttachmentsAfterSubmit(submitOwnerKey, {
          imageIds: pendingImages.map((image) => image.id),
          docIds: pendingDocs.map((doc) => doc.id),
        });
        if (!preparation.keepDraft && draftOf(submitOwnerKey) === input) setComposerInputFor(submitOwnerKey, "");
        setHistoryIndex(-1);
        slash.close();
      }
      // The submitting scroller follows now: a message that waits changes no
      // transcript row yet.
      noteTakeLatest({
        sessionId: submitOwnerKey,
        scrollerKey: defaultScrollerKey(submitOwnerKey, bound !== null),
        turnSeed: `queue:${queuedId}`,
        reason: "send",
      });
      return true;
    } finally {
      if (preparingSends.get(submitOwnerKey) === preparation) preparingSends.delete(submitOwnerKey);
    }
  }, [
    clearAttachmentsAfterSubmit,
    activeChatKey,
    currentSessionId,
    draftInput,
    isRunning,
    noEnabledModels,
    draftDocs,
    draftImages,
    promptNeedModel,
    setComposerInputFor,
    slash,
    thinking,
    webSearchEnabled,
    dispatchFunction,
    bound,
    setHistoryIndex,
    mentionScope,
    runSlash,
    serviceTier,
  ]);

  function stop() {
    const targetSessionId = resolveFnFormSessionId(
      currentSessionId,
      activeChatKey,
    );
    if (!targetSessionId) return;
    // One message, one Stop: the other models that answer it stop too.
    void loadCompareCode().then((models) => models.stopComparisonOf(targetSessionId));
    stopSession(targetSessionId, send);
  }

  return { submit, stop, runSlash };
}

/**
 * Cancel the run on `sessionId`. Shared by the composer button, Esc in
 * the composer and the queued-row "cancel current and send now" action.
 * Occupancy is released on cancel intent (Claude Code): the assistant is
 * patched to cancelled and runningTask is cleared at 0ms so the composer
 * is free at once. The Worker starts what waits when the turn has let go.
 * A server cancelled record still wins on reload.
 */
export function stopSession(
  targetSessionId: string,
  send: (payload: unknown) => boolean,
): void {
  const store = useSessionStore.getState();
  const task = store.runningTasks[targetSessionId];
  const branch = selectedSendBranch(targetSessionId);
  // The first turn can name its execution before the draft ACK names
  // the branch. Only a checkout or a known mismatch suspends Stop.
  if (branch === undefined || (branch && task?.branch_id && task.branch_id !== branch)) {
    showToast(translateText("Wait for this branch’s run status to load before stopping.", "请等当前分支的运行状态加载后再停止。"));
    return;
  }
  const operationCancel = operationCancelCommand(targetSessionId, task);
  if (operationCancel) {
    // /compact or a rewind has no execution: Stop names the operation.
    if (!send(operationCancel)) {
      sayStopNotSent();
      return;
    }
    sayStopRequested();
    store.setRunningTaskFor(targetSessionId, null);
    return;
  }
  const waiting = task ? null : openDecisionFor(targetSessionId);
  if (waiting) {
    // The run waits on a request: stopping it cancels that run.
    const sent = sendExecutionCancel(send, waiting.executionId, waiting.expectedVersion);
    if (!sent) {
      sayStopNotSent();
      return;
    }
    store.dequeueDecision(waiting.id);
    sayStopRequested();
    return;
  }
  const executionId = task?.execution_id || "";
  const expectedVersion = task?.status_version;
  const commandId = crypto.randomUUID();
  const rows = selectViewRows(targetSessionId)(store);
  const direct = executionId ? rows[executionId] : undefined;
  let optimisticMessage = direct;
  if (!optimisticMessage) {
    const ids = store.messageOrder[targetSessionId] || [];
    for (let i = ids.length - 1; i >= 0; i--) {
      const m = rows[ids[i]];
      if (!m || m.role !== "assistant") continue;
      if (isSettled(m.status) || m.status === "cancelling") break;
      optimisticMessage = m;
      break;
    }
  }
  // 1. Tell the server first so the model HTTP stream can abort. A stop
  //    names its execution; the version is only what the page last saw
  //    (a reconnect's run state may hand over the ids alone).
  const cancelSent = Boolean(executionId);
  if (executionId) {
    executionStops[commandId] = {
      sessionId: targetSessionId,
      task: { ...task },
      messageId: optimisticMessage?.id,
      previousMessageStatus: optimisticMessage?.status,
    };
    // A transport exception does not establish that the run stopped.
    const sent = sendExecutionCancel(send, executionId, typeof expectedVersion === "number" ? expectedVersion : 0, commandId);
    if (!sent) {
      delete executionStops[commandId];
      showToast(translateText("Could not send the stop request. The task may still be running; reconnect and try again.",
        "停止请求没有发出，任务可能仍在运行。请重新连接后再试。"), { tone: "error" });
      // Keep the task, reply and queue intact so Stop remains retryable.
      return;
    }
  } else if (task) {
    // The Stop button can win the ACK/activation race while the task still
    // has only its local placeholder. The stop names the send at once (the
    // Worker keeps it for the send's admission); the session-level record
    // keeps chat_ack from showing that turn as running again.
    // A function run or retry names its own request; a chat send the one
    // waiting for its ACK.
    const requestId = task.client_request_id || getPendingUserRequestId(targetSessionId);
    const byRequest = Boolean(requestId)
      && sendRequestCancel(send, targetSessionId, requestId as string, commandId);
    sendStops[targetSessionId] = {
      ...(requestId ? { clientRequestId: requestId } : {}),
      ...(task.msg_id ? { targetMessageId: task.msg_id } : {}),
      messageId: optimisticMessage?.id,
      previousMessageStatus: optimisticMessage?.status,
      ...(byRequest ? { commandId } : {}),
    };
  }
  if (task) {
    const preparation = preparingSends.get(targetSessionId);
    if (preparation && preparation.branch() === selectedSendBranch(targetSessionId)) preparation.stopped = true;
    sayStopRequested();
  }
  // 2. Patch the live assistant to cancelled. Keep streamed text.
  //    Only the server-issued execution identity can identify the exact
  //    assistant message. A message id is not an execution owner.
  const stopClears = cancelSent ? [{ until_command_rejected: commandId }] : [];
  if (direct) {
    const s = direct.status;
    if (s !== "done" && s !== "completed" && s !== "cancelled" && s !== "error") {
      store.applyLocalChange(targetSessionId, stopOverlay(executionId, stopClears));
    }
    store.setRunningTaskFor(targetSessionId, null);
    return;
  }
  if (optimisticMessage) {
    store.applyLocalChange(targetSessionId, stopOverlay(optimisticMessage.id, stopClears));
  }
  // 3. Drop the running task so the composer is free.
  //    Leaving a cancelling flag on the task was the composer lock.
  store.setRunningTaskFor(targetSessionId, null);
}
