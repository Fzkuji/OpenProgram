"use client";

/**
 * Chat turn submit + stop.
 *
 * `submit` first recognizes a whole-input registered function expression,
 * then a slash command (during a run and while a request waits too), then
 * a reply to a waiting request, a mid-run queue/steer decision, or a normal
 * turn. A normal turn
 * expands long-paste tokens and `@path` mentions, converts pending docs
 * into path mentions plus `type:"document"` attachments, and hands the
 * payload to `sendChatMessage` — the bridge that fires the optimistic user
 * bubble, welcome-hide and running flip before the WS write. With the
 * socket closed the message waits in the send queue instead and goes out
 * after the reconnect.
 *
 * A send whose connection closed before the server answered comes back into
 * the draft. Sent again unedited, by either path, it repeats its request id
 * (returned-sends.ts).
 *
 * `stop` sends `execution.cancel` for the current execution, patches the
 * live assistant to cancelled, and clears runningTask so the composer is
 * free at once. The send queue waits until the server releases the turn.
 * Server cancelled still wins on reload.
 */
import { sayStopNotSent, sayStopRequested } from "@/lib/chat/run/stop-notices";
import { executionStops, sendStops } from "@/lib/chat/run/stop-records";
import { sendExecutionCancel, sendRequestCancel } from "@/lib/execution/cancel-execution";
import { getPendingUserRequestId, type SendRejection } from "@/lib/chat/send/pending-user-text";
import { useCallback, useEffect } from "react";

import { addToDraft } from "@/lib/chat/add-to-draft";
import { selectViewRows, useSessionStore } from "@/lib/session-store";
import { stopOverlay } from "@/lib/chat/transcript/model/apply-transcript-update";
import { getSocket } from "@/lib/net/ws/socket";
import { parseFunctionInvocation } from "@/lib/execution/function-invocation";
import { showToast } from "@/lib/format-utils/toast";
import { awaitingAdmission } from "@/lib/chat/send/chat-admission";
import { captureSendBranch, enqueueMessage, selectedSendBranch, holdDrainAfterStop, holdSteeringForStop, settleDeliveredDrafts, stopPending, useSendQueue } from "@/lib/chat/send/send-queue";
import { observeSteerTarget, steerQueuedMessage } from "@/lib/chat/send/steer-message";
import { openDecisionFor, protectedFormOpen, sendWaitAnswer } from "@/lib/chat/decisions/answer-wait";
import { translateText } from "@/lib/i18n";
import { sendRefusalNotice } from "@/lib/chat/send/send-refusal-notice";
import { wsRequest } from "@/lib/net/ws/ws-request";
import { useFunctions } from "@/lib/abilities/functions-store";
import { queuedMessagePayload } from "@/lib/chat/send/queued-attachments";
import { attachmentsBlockSend } from "../attach/attachment-session-cache";
import { expandAtMentions, type MentionScope } from "../attach/mention/at-mention";
import { expandPasteTokens, expandPasteTokensDelimited, missingPasteIds, takePastedSpans } from "../paste/paste-store";
import { elementsForBody } from "@/lib/chat/send/paste-elements";
import {
  awaitsRepeatSupport, forgetReturnedDrafts, holdComposer, mayBeRunning, unansweredDraft, type ReturnedDraft, type SendSettings,
} from "@/lib/chat/send/returned-sends";
import { sendChatMessage } from "./send-chat-message";
import { composerKey, recordingPlaceholder, useRecordingStore } from "@/lib/recording/recording-store";
import { defaultScrollerKey, noteTakeLatest } from "@/lib/chat/history/chat-scroll";
import { resolveFnFormSessionId } from "../modes/fn-form/session-target";
import type { SubmittedAttachments, useComposerAttachments } from "../attach/use-composer-attachments";
import type { useSlashMenu } from "../slash/use-slash-menu";
import type { FunctionDispatcher } from "../modes/fn-form/use-function-dispatch";
import { isSettled } from "@/lib/chat/transcript/model/row-status";
import { chosenComparison, closeCompare, compareCode, loadCompareCode, toggleCompare } from "@/lib/chat/compare/compare-state";
import type { CompareRequest } from "@/lib/chat/compare/comparison-facts";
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
  detachAttachmentsForSubmit: Attachments["detachForSubmit"];
  attachmentIds: Attachments["attachmentIds"];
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
 *  turn at its next safe point (Enter, the send button); `queue` holds it
 *  for the next turn (⌘/Ctrl+Enter). */
export type RunningSendMode = "queue" | "steer";

/** A message that does not come from the composer: it is sent as typed text
 *  is, and the draft, attachments and recording there stay as they are. */
export interface SubmitPayload {
  text: string;
  images?: Attachments["pendingImages"];
}

// Preparation belongs to the draft owner across focused and bound composers.
const preparingSends = new Map<string | null, {
  token: symbol; intent: string; preserveDraft: boolean;
  stopped?: boolean; branch?: ReturnType<typeof captureSendBranch>;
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

/** A command given while a turn runs goes beside it, outside the wait of an
 *  ordinary send. The Worker answers it only when it did not take it. */
function sendCommandBesideTurn(owner: string | null, text: string): boolean {
  if (!socketOpen()) return false;
  void wsRequest<{ status?: string; error_code?: string }>(
    "chat", { ...(owner ? { session_id: owner } : {}), text }, "chat_ack", { requestId: true },
  ).then((reply) => {
    if (reply?.status !== "error") return;
    const refusal = sendRefusalNotice(reply.error_code, translateText);
    showToast(refusal ?? translateText("Delivery unconfirmed", "发送结果待确认"), { tone: "error", sessionId: owner ?? undefined });
    if (refusal) addToDraft(owner, text);
  });
  return true;
}

/** The settings a composer's send carries. A resend under other settings is
 *  another request. */
function sendSettings(owner: string | null, controls: { thinking: string; webSearchEnabled: boolean; serviceTier: string }, compare?: CompareRequest): SendSettings {
  const stored = useSessionStore.getState().composerSettingsBySession[owner ?? "__new__"];
  return {
    thinking: controls.thinking, webSearch: controls.webSearchEnabled, serviceTier: controls.serviceTier,
    permission: stored?.permission_mode || null, sandbox: stored?.sandbox ?? null,
    agent: stored?.agentInvocation ? JSON.stringify(stored.agentInvocation) : null,
    compare: compare ? JSON.stringify(compare) : null,
  };
}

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
  detachAttachmentsForSubmit,
  attachmentIds,
  thinking,
  webSearchEnabled,
  fastEnabled,
  fastSupported,
  dispatchFunction,
  mentionScope = null,
  toggleVoice,
}: ChatSubmitOptions) {
  const owner = activeChatKey ?? currentSessionId;
  // Lets the server's answer to a returned send take its copy out again.
  useEffect(() => {
    if (!owner) return;
    const recording = () => useRecordingStore.getState().pending[composerKey(bound)]?.id ?? null;
    return holdComposer(owner, {
      fileIds: attachmentIds,
      recording,
      clear: (sessionId, draft) => {
        clearAttachmentsAfterSubmit(sessionId, { imageIds: draft.fileIds, docIds: draft.fileIds });
        if (draft.recording && recording() === draft.recording) {
          useRecordingStore.getState().setPending(composerKey(bound), null);
        }
      },
    });
  }, [owner, bound, attachmentIds, clearAttachmentsAfterSubmit]);
  useEffect(() => { if (owner) settleDeliveredDrafts(owner); }, [owner, draftImages, draftDocs]);

  const serviceTier = fastEnabled && fastSupported ? "priority" : "default";
  /** The id a slash command sent now repeats, and its way back into the
   *  composer, which it leaves when it is sent. Beside a newer draft a
   *  command with a row is retried there; one without is added after it. */
  const commandRequest = useCallback((sessionId: string, text: string, hasRow: boolean) => {
    const draft: ReturnedDraft = {
      text, fileIds: [], recording: null, settings: sendSettings(sessionId, { thinking, webSearchEnabled, serviceTier }),
    };
    return {
      request: unansweredDraft(sessionId, selectedSendBranch(sessionId), draft),
      onReject: ({ code, request, leaving }: SendRejection = {}) => {
        if (code === "session_deleted") return;
        if (request && (code === "request_conflict" || request.branchId !== selectedSendBranch(sessionId))) {
          enqueueMessage(sessionId, {
            text, branchId: request.branchId, request, thinking, webSearchEnabled, serviceTier,
            background: bound !== null, deliveryError: true,
            deliveryReason: code === "request_conflict" ? code : request.outcome === "unanswered" ? "unconfirmed" : undefined,
          });
          return;
        }
        if (!draftOf(sessionId).trim()) setComposerInputFor(sessionId, text);
        else if (!hasRow || leaving) addToDraft(sessionId, text);
        return draft;
      },
    };
  }, [bound, thinking, webSearchEnabled, serviceTier, setComposerInputFor]);

  // A chat-type slash command (/skill, /task, /merge) is an ordinary turn:
  // it takes the same path as a typed message, and during a run, while a
  // request waits or while disconnected it waits in the send queue.
  const sendSlashChat = useCallback((text: string): boolean => {
    const owner = activeChatKey ?? currentSessionId;
    if (!owner || selectedSendBranch(owner) === undefined) return false;
    const settings = {
      thinking,
      webSearchEnabled,
      serviceTier,
      background: bound !== null,
    };
    const { request, onReject } = commandRequest(owner, text, true);
    if (request && request.branchId !== selectedSendBranch(owner)) return false;
    if (isRunning || awaitingAdmission(owner) || stopPending(owner)
      || openDecisionFor(owner) || !socketOpen() || awaitsRepeatSupport(request)) {
      const queuedId = enqueueMessage(owner, { text, ...settings, injecting: false, ...(request ? { request } : {}) });
      if (queuedId) {
        forgetReturnedDrafts(owner, selectedSendBranch(owner));
        // Held only for the Worker's announcement: the drain asks for it.
        if (awaitsRepeatSupport(request)) useSendQueue.getState().drain(owner);
        noteTakeLatest({
          sessionId: owner,
          scrollerKey: defaultScrollerKey(owner, bound !== null),
          turnSeed: `queue:${queuedId}`,
          reason: "send",
        });
      }
      return Boolean(queuedId);
    }
    const handled = sendChatMessage({ text, sessionId: owner, ...settings, request, onReject });
    if (handled) forgetReturnedDrafts(owner, selectedSendBranch(owner));
    return handled;
  }, [activeChatKey, currentSessionId, thinking, webSearchEnabled, serviceTier, bound, isRunning, commandRequest]);

  // A backend-run command (/goal, /rename …) belongs to this composer's
  // conversation like a typed message does. When idle it takes the same
  // send: a draft's local_* id and its permission mode, Agent, project and
  // folders ride along, so the server runs it in the draft (creating the
  // conversation under that id when it starts a turn) and the bubble shows
  // as soon as the server accepts it as a message (chat_ack): a command
  // that only answers (/goal status) leaves its reply line and no bubble.
  // During a run or a waiting request it goes now, beside the turn: the
  // server runs it before it reserves one.
  const sendSlashCommand = useCallback((text: string): boolean => {
    const owner = activeChatKey ?? currentSessionId;
    if (isRunning || openDecisionFor(owner)) {
      return sendCommandBesideTurn(owner, text);
    }
    const returned = owner ? commandRequest(owner, text, false) : undefined;
    // Whether the first attempt ran is not known yet: the text stays.
    if (returned?.request && (returned.request.branchId !== selectedSendBranch(owner)
      || awaitsRepeatSupport(returned.request))) return false;
    const handled = sendChatMessage({
      text,
      sessionId: owner,
      thinking,
      webSearchEnabled,
      serviceTier,
      background: bound !== null,
      bubble: false,
      ...returned,
    });
    if (handled) forgetReturnedDrafts(owner, selectedSendBranch(owner));
    return handled;
  }, [activeChatKey, currentSessionId, thinking, webSearchEnabled, serviceTier, bound, isRunning, commandRequest]);

  /** Run `text` as a slash command. False when it names no command; true
   *  when it was one (the draft is cleared only when it ran). For a command
   *  that is not the draft (`own`) the draft stays: what the command writes
   *  into the composer, or its text when it could not run, comes after it. */
  const runSlash = useCallback((text: string, own = false): boolean => {
    const owner = activeChatKey ?? currentSessionId;
    const outcome = slash.runCommand(text, {
      busy: isRunning || Boolean(openDecisionFor(owner)),
      sendChat: sendSlashChat,
      sendCommand: sendSlashCommand,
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
  }, [activeChatKey, currentSessionId, slash, isRunning, sendSlashChat, sendSlashCommand, setComposerInputFor, setHistoryIndex, toggleVoice]);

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
    const settings = sendSettings(submitOwnerKey, { thinking, webSearchEnabled, serviceTier }, compare);
    const submitted: ReturnedDraft = {
      text: input,
      fileIds: [...pendingImages, ...pendingDocs].map(({ id }) => id),
      recording: own ? null : useRecordingStore.getState().pending[composerKey(bound)]?.id ?? null,
      settings,
    };
    const repeats = own ? undefined : unansweredDraft(submitOwnerKey, selectedSendBranch(submitOwnerKey), submitted);
    if (repeats && repeats.branchId !== selectedSendBranch(submitOwnerKey)) {
      showToast(translateText(
        "Switch back to the original branch to retry, or edit this draft to send a new message.",
        "请切回原分支重试，或编辑草稿后在当前分支发送新消息。",
      ));
      return false;
    }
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
    // text and its files, and waits in the queue while a turn runs. The
    // Worker runs the command.
    const asMessage = beginsReply(trimmed);
    if (trimmed.startsWith("/") && !asMessage && runSlash(trimmed, Boolean(own))) return true;
    // What is typed here goes to the agent, and while a protected form is open
    // it may be the password. The run is still going then, so this comes
    // before the queue as well.
    if (!own && protectedFormOpen(submitOwnerKey)) {
      showToast(translateText(
        "Text typed here goes to the agent. Fill in the protected form above, or cancel it first.",
        "在这里输入的内容会交给 Agent。请填写上方的受保护表单，或先取消它。"), { tone: "error" });
      return false;
    }
    // A run that waits on a request in this conversation takes what is typed
    // here as the reply to it (the card's "tell the agent instead"): a new
    // turn would leave that run waiting behind it.
    // The send can reach the socket before React delivers isRunning.
    // A second submit in that gap has its own place in the FIFO.
    const awaitingRelease = Boolean(submitOwnerKey
      && (stopPending(submitOwnerKey) || (!running && awaitingAdmission(submitOwnerKey))));
    const waiting = !running && !awaitingRelease && !asMessage ? openDecisionFor(submitOwnerKey) : null;
    if (waiting && submitOwnerKey) {
      if (mayBeRunning(repeats)) {
        showToast(translateText(
          "This message may already have been sent. Answer the request above or edit the draft to reply.",
          "这条消息可能已经发出。请先处理上方的请求，或编辑草稿后再回复。",
        ));
        return false;
      }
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
    const branch = captureSendBranch(submitOwnerKey);
    if (branch() === undefined) {
      showToast(translateText("Wait for this branch’s settings to load before sending.", "请等当前分支的设置加载后再发送。"));
      return false;
    }
    // During a run every plain-text send first gets one retained queue row.
    // A queue send leaves it there; a steer send marks that same row injecting
    // until the durable command receipt accepts it or releases it for normal drain.
    // Attachments travel with either: saved to the session and named by path.
    // With the socket closed a message waits in the same queue, and the
    // reconnect sends it. So does one that may repeat an unanswered send,
    // until the Worker said whether it recognises a repeat. `own` text always
    // takes a row: one that is refused or gets no answer stays in the queue,
    // and the composer keeps its draft.
    const waits = !socketOpen() || awaitsRepeatSupport(repeats) || Boolean(own)
      || (asMessage && Boolean(openDecisionFor(submitOwnerKey)));
    if (running || awaitingRelease || waits) {
      if (submitted.recording) {
        showToast(running || awaitingRelease
          ? translateText("Send the recording after the current turn finishes.", "请在当前轮次结束后再发送录音。")
          : translateText("Not connected. Send the recording after the connection is back.", "未连接。请在连接恢复后再发送录音。"), { tone: "error" });
        return false;
      }
      if ((!trimmed && pendingImages.length === 0 && pendingDocs.length === 0) || !submitOwnerKey) return false;
      if (!running && noEnabledModels) {
        promptNeedModel();
        return false;
      }
      if (attachmentsBlockSend(pendingImages, pendingDocs)) return false;
      // Queue and steer bypass the ordinary send below. Capture the full
      // paste now: clearing the draft may GC its backing entry, and neither
      // queue drain nor steer may send an unresolved placeholder.
      if (missingPasteIds(trimmed).size > 0) return false;
      const intent = JSON.stringify({ queue: input, branch: branch(),
        images: pendingImages.map(({ id }) => id), docs: pendingDocs.map(({ id }) => id) });
      if (!own && preparingSends.has(submitOwnerKey)) {
        if (preparingSends.get(submitOwnerKey)!.intent !== intent) {
          sayStillPreparing();
        }
        return false;
      }
      const preparationToken = Symbol("queue preparation");
      // Several models answer a message of their own, not one added to this turn.
      const steer = running && !awaitingRelease && !compare && runningMode === "steer" && !asMessage && !mayBeRunning(repeats);
      const observed = steer
        ? observeSteerTarget(submitOwnerKey, useSessionStore.getState().runningTasks[submitOwnerKey] ?? null)
        : null;
      const preparation = { token: preparationToken, intent, preserveDraft: false, stopped: false, branch };
      if (!own) preparingSends.set(submitOwnerKey, preparation);
      try {
        // The queued text is what a sent message would carry: `@path`
        // mentions resolved, pasted spans recorded to show collapsed.
        let body = expandPasteTokensDelimited(trimmed);
        try {
          body = (await expandAtMentions(body, mentionScope)).text;
        } catch {
          /* network blip — queue the raw text */
        }
        const pasted = takePastedSpans(body);
        const textElements = asMessage && pendingImages.length + pendingDocs.length > 0 ? [] : elementsForBody(pasted.text, pasted.spans);
        const queuedId = enqueueMessage(submitOwnerKey, {
          branchId: branch(),
          text: pasted.text,
          ...(textElements.length > 0 ? { textElements } : {}),
          images: pendingImages,
          docs: pendingDocs,
          thinking,
          webSearchEnabled,
          serviceTier,
          background: bound !== null,
          injecting: false,
          ...(observed?.replaced ? { steerError: "ended" as const } : {}),
          ...(steer && preparation.stopped ? { steerError: "cancelled" as const } : {}),
          ...(repeats ? { request: repeats } : {}),
          ...(compare ? { compare } : {}),
        }, pendingImages.length + pendingDocs.length);
        if (!queuedId) return false;
        if (compare && submitOwnerKey) closeCompare(submitOwnerKey);
        if (!own) {
          forgetReturnedDrafts(submitOwnerKey, branch());
          clearAttachmentsAfterSubmit(submitOwnerKey, {
            imageIds: pendingImages.map(image => image.id),
            docIds: pendingDocs.map(doc => doc.id),
          });
          // Text typed while the mentions resolved stays in the box.
          if (draftOf(submitOwnerKey) === input) setComposerInputFor(submitOwnerKey, "");
          setHistoryIndex(-1);
        }
        // This accepted submit does not reach sendChatMessage until queue drain
        // (and a successful steer may never reach it). Follow the submitting
        // scroller now, even though messageOrder/lastId has not changed yet.
        noteTakeLatest({
          sessionId: submitOwnerKey,
          scrollerKey: defaultScrollerKey(submitOwnerKey, bound !== null),
          turnSeed: `queue:${queuedId}`,
          reason: "send",
        });
        if (observed && !observed.replaced && !preparation.stopped) {
          void steerQueuedMessage(submitOwnerKey, queuedId, observed.target);
        } else if (running || socketOpen()) {
          // The run may have ended or the socket reopened during preparation.
          useSendQueue.getState().drain(submitOwnerKey);
        }
      } finally {
        observed?.close();
        if (preparingSends.get(submitOwnerKey)?.token === preparationToken) {
          preparingSends.delete(submitOwnerKey);
        }
      }
      return true;
    }
    // Allow image-only submits — the LLM can answer "describe this
    // screenshot" without text. Otherwise require at least one of
    // text, an attached image or a recording.
    const recordingKey = composerKey(bound);
    const recording = useRecordingStore.getState().pending[recordingKey];
    if (!trimmed && pendingImages.length === 0 && pendingDocs.length === 0 && !recording) {
      return false;
    }
    // No enabled model → don't send. Routing a turn with nothing
    // enabled would silently run on a pinned default (the user disabled
    // everything on purpose). Point them at the top-bar picker instead.
    if (noEnabledModels) {
      promptNeedModel();
      return false;
    }
    // Block submit while any attachment is still being decoded or a
    // read failed. Sending would drop the item or deliver an empty
    // payload; keep the draft so the user can wait, retry, or remove.
    if (attachmentsBlockSend(pendingImages, pendingDocs)) {
      return false;
    }
    // Block submit if any paste token in the draft has lost its
    // backing content. The chip row renders these in red and the
    // ``sendDisabled`` guard below also disables the send button, but
    // re-check here so an Enter-key submit can't slip through if the
    // chip refresh hadn't fired yet.
    if (missingPasteIds(trimmed).size > 0) return false;
    const intent = JSON.stringify({ input, branch: branch(),
      images: pendingImages.map(({ id, order, sourcePath }) => ({ id, order, sourcePath })),
      docs: pendingDocs.map(({ id, order, sourcePath }) => ({ id, order, sourcePath })), thinking, compare,
      webSearchEnabled, fastEnabled, fastSupported });
    const previous = preparingSends.get(submitOwnerKey);
    if (previous) {
      if (previous.intent !== intent) {
        previous.preserveDraft = true;
        sayStillPreparing();
      }
      return false;
    }
    const preparationToken = Symbol("send preparation");
    const preparation = { token: preparationToken, intent, preserveDraft: false };
    preparingSends.set(submitOwnerKey, preparation);
    try {
      // Expand long-paste tokens (``[Pasted #N +M lines]``) back into
      // the outgoing text so the LLM receives the real content. The
      // entries stay in the store — they're now GC'd by the
      // composerDrafts effect once no draft references them anymore.
      // Pasted spans stay delimited until every rewrite has run, so their
      // final position can be recorded for the collapsed bubble.
      let expanded = expandPasteTokensDelimited(trimmed);
      // Then resolve ``@path`` mentions to references via the worker's
      // HTTP API. Mentions that fail to resolve stay as the
      // original ``@path`` token (no silent data loss).
      try {
        const mentionResult = await expandAtMentions(expanded, mentionScope);
        expanded = mentionResult.text;
      } catch {
        /* network blip — fall through with raw text */
      }
      const pasted = takePastedSpans(expanded);
      expanded = pasted.text;
      // Measured on the body: attachment markers are prepended below, and
      // the records count from the end of the message.
      // Behind the command of a research its files stand at the end instead.
      const textElements = asMessage && pendingImages.length + pendingDocs.length > 0 ? [] : elementsForBody(expanded, pasted.spans);
      // Attached docs are referenced by PATH, never inlined. Electron files
      // use the original native path captured at drop/pick time. Plain-browser
      // files have no source path, so their bytes ride as a document attachment
      // and the backend appends the saved session-workdir path. Images retain
      // their multimodal payload and get an original-path marker when available.
      const demonstration = recording ? { id: recording.id, placeholder: recordingPlaceholder(recording) } : undefined;
      const payload = queuedMessagePayload({
        text: expanded, images: pendingImages, docs: pendingDocs, recording: demonstration,
      });
      const capturedAttachmentIds = {
        imageIds: pendingImages.map((image) => image.id),
        docIds: pendingDocs.map((doc) => doc.id),
      };
      const originalDraft = input;
      // Its pasted spans in full: their content may be dropped once no draft
      // names them, before a rejection gives the draft back.
      const expandedDraft = expandPasteTokens(input);
      const hasSubmittedAttachments = pendingImages.length + pendingDocs.length > 0;
      // Set once the socket accepts the frame: the files leave the composer
      // with the text, and only an ACK or a rejection decides their fate.
      let submittedAttachments: SubmittedAttachments | null = null;
      if (branch() !== selectedSendBranch(submitOwnerKey)) {
        showToast(translateText("Branch changed. Review the draft before sending.", "分支已切换，请确认草稿后再发送。"));
        return false;
      }
      const branchId = branch();
      /** The rejected message as a row of the queue, to retry or to edit. */
      const keepInQueue = (sessionId: string, code: string | undefined, request: SendRejection["request"]): void => {
        enqueueMessage(sessionId, {
          branchId, recording: demonstration, text: pasted.text, textElements, images: pendingImages, docs: pendingDocs,
          thinking, webSearchEnabled, background: bound !== null,
          serviceTier, request, deliveryError: true, ...(compare ? { compare } : {}),
          deliveryReason: code === "request_conflict" ? code : request?.outcome === "unanswered" ? "unconfirmed" : undefined,
        });
        submittedAttachments?.release();
      };
      const handled = sendChatMessage({
        branchId,
        recording: payload.recording,
        text: payload.text,
        textElements: textElements.length > 0 ? textElements : undefined,
        sessionId: submitOwnerKey,
        // A bound (split-pane) composer writes the same payload but must not
        // flip the focused shell's welcome/run singletons.
        background: bound !== null,
        attachments: payload.attachments.length > 0 ? payload.attachments : undefined,
        thinking,
        webSearchEnabled,
        serviceTier,
        request: repeats,
        ...(compare ? { compare } : {}),
        // Native path-only docs have no inline WS attachment payload, but they
        // still belong to this attachment turn for run_active handling.
        hasAttachments: hasSubmittedAttachments,
        onAck: () => {
          if (!submitOwnerKey && recording && useRecordingStore.getState().pending[recordingKey]?.id === recording.id) {
            useRecordingStore.getState().setPending(recordingKey, null);
          }
          // Remove only the submitted attachments; keep newer draft edits.
          if (submittedAttachments) submittedAttachments.release();
          else clearAttachmentsAfterSubmit(submitOwnerKey, capturedAttachmentIds);
        },
        onSent: () => {
          // The main composer's recording slot is shared across chats.
          // Once written to the socket, only this send owns the reference.
          if (submitOwnerKey && recording && useRecordingStore.getState().pending[recordingKey]?.id === recording.id) {
            useRecordingStore.getState().setPending(recordingKey, null);
          }
          if (hasSubmittedAttachments) {
            submittedAttachments = detachAttachmentsForSubmit(submitOwnerKey, capturedAttachmentIds);
          }
          const currentDraft = submitOwnerKey
            ? useSessionStore.getState().composerDrafts[submitOwnerKey] ?? ""
            : useSessionStore.getState().composerDrafts.__new__ ?? "";
          if (!preparation.preserveDraft && currentDraft === originalDraft) {
            setComposerInputFor(submitOwnerKey, "");
          }
          if (compare && submitOwnerKey) closeCompare(submitOwnerKey);
        },
        onReject: ({ code, request, leaving } = {}) => {
          if (code === "session_deleted") {
            submittedAttachments?.release();
            return;
          }
          // Another branch or composer may now own the visible draft.
          // Preserve files and recordings with the original request.
          if (submitOwnerKey && (demonstration || code === "request_conflict" || branchId !== selectedSendBranch(submitOwnerKey))) {
            keepInQueue(submitOwnerKey, code, request);
            return;
          }
          const text = missingPasteIds(originalDraft).size > 0 ? expandedDraft : originalDraft;
          // What was written since is another message: this one, with its
          // files, waits beside it in the queue for a retry or an edit.
          if (submitOwnerKey && !leaving && (draftOf(submitOwnerKey) || attachmentIds(submitOwnerKey)?.length)) {
            keepInQueue(submitOwnerKey, code, request);
            return;
          }
          submittedAttachments?.restore();
          if (compare && submitOwnerKey && !leaving) compareCode()?.openCompare(submitOwnerKey, compare);
          if (!draftOf(submitOwnerKey)) setComposerInputFor(submitOwnerKey, text);
          // Its "Not sent" row, which keeps it beside newer text, ends with the page.
          else if (leaving) addToDraft(submitOwnerKey, text);
          return { ...submitted, text };
        },
      });
      // The bridge already writes this exact socket. A false result means the
      // write did not complete; keep the captured draft + attachments intact so
      // the user can retry after reconnect instead of writing the same socket
      // again through the raw helper.
      if (!handled) return false;
      forgetReturnedDrafts(submitOwnerKey, branch());
      setHistoryIndex(-1);
      slash.close();
      return true;
    } finally {
      if (preparingSends.get(submitOwnerKey)?.token === preparationToken) {
        preparingSends.delete(submitOwnerKey);
      }
    }
  }, [
    clearAttachmentsAfterSubmit,
    detachAttachmentsForSubmit,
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
    fastEnabled,
    fastSupported,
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
 * is free at once. Queued messages wait until the server has released the
 * turn (holdDrainAfterStop); sent earlier, the server refuses them.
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
    holdDrainAfterStop(targetSessionId);
    sayStopRequested();
    store.setRunningTaskFor(targetSessionId, null, "never");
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
    holdDrainAfterStop(targetSessionId, waiting.executionId);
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
    if (preparation?.branch && preparation.branch() === selectedSendBranch(targetSessionId)) preparation.stopped = true;
    holdSteeringForStop(targetSessionId);
    holdDrainAfterStop(targetSessionId, executionId);
  }
  if (task) sayStopRequested();
  // 2. Patch the live assistant to cancelled. Keep streamed text.
  //    Only the server-issued execution identity can identify the exact
  //    assistant message. A message id is not an execution owner.
  const stopClears = cancelSent ? [{ until_command_rejected: commandId }] : [];
  if (direct) {
    const s = direct.status;
    if (s !== "done" && s !== "completed" && s !== "cancelled" && s !== "error") {
      store.applyLocalChange(targetSessionId, stopOverlay(executionId, stopClears));
    }
    store.setRunningTaskFor(targetSessionId, null, "always");
    return;
  }
  if (optimisticMessage) {
    store.applyLocalChange(targetSessionId, stopOverlay(optimisticMessage.id, stopClears));
  }
  // 3. Drop the running task so the send queue drains immediately.
  //    Leaving a cancelling flag on the task was the composer lock.
  store.setRunningTaskFor(targetSessionId, null, "always");
}
