"use client";

import { noteOpened } from "@/lib/runtime-bridge/session/opened-conversation";
import { useCallback } from "react";

import { desktopBridge, surfaceOriginForChat } from "@/lib/desktop/desktop-bridge";
import { showToast } from "@/lib/format-utils/toast";
import { useTranslation } from "@/lib/i18n";
import {
  draftChannelChoiceFor,
  draftChannelChoiceHost,
  dropDraftChannelChoice,
} from "@/lib/runtime-bridge/actions/draft-channel-choice";
import { setWelcomeVisible } from "@/lib/runtime-bridge/helpers";
import { isPrivateChat } from "@/lib/chat/private-chats";
import { setRunning } from "@/lib/chat/run/run-slot";
import type { AgenticFunction } from "@/lib/session-store";
import { useSessionStore } from "@/lib/session-store";
import { sessionAckIsActive, useCenterTabs } from "@/lib/tabs/center-tabs-store";

import { resolveFnFormSessionId, shouldClearLegacyRunning } from "./session-target";
import { errorDetailText } from "@/lib/net/error-text";

/** What POST /api/function/<name> answers with. */
interface FunctionDispatchReply { session_id?: unknown; error?: unknown; detail?: unknown }

export interface FunctionDispatchOptions {
  forkOf?: string | null;
}

export type FunctionDispatcher = (
  fn: AgenticFunction,
  kwargs: Record<string, unknown>,
  options?: FunctionDispatchOptions,
) => boolean;

interface UseFunctionDispatchOptions {
  currentSessionId: string | null;
  activeChatKey: string | null;
  background: boolean;
  isRunning: boolean;
  noEnabledModels: boolean;
  promptNeedModel(): void;
  send(payload: unknown): boolean;
  setCurrentConv(sid: string): void;
}

/** The single client entry for a user-started Agent method run. */
export function useFunctionDispatch({
  currentSessionId,
  activeChatKey,
  background,
  isRunning,
  noEnabledModels,
  promptNeedModel,
  send,
  setCurrentConv,
}: UseFunctionDispatchOptions): FunctionDispatcher {
  const { text } = useTranslation();

  return useCallback((fn, kwargs, options = {}) => {
    if (isRunning) {
      showToast(text(
        "A run is already active. Wait for it to finish or stop it first.",
        "当前已有任务在运行，请等待完成或先停止。",
      ), { tone: "error" });
      return false;
    }
    if (noEnabledModels) {
      promptNeedModel();
      return false;
    }

    const dispatchSessionId = resolveFnFormSessionId(
      currentSessionId,
      activeChatKey,
    );
    const dispatchStore = useSessionStore.getState();
    const pendingProjectKey = dispatchSessionId ?? activeChatKey;
    const pendingProjectId = pendingProjectKey
      ? dispatchStore.pendingProjectsByChat[pendingProjectKey]
      : undefined;
    const body: Record<string, unknown> = { kwargs };
    const windowId = desktopBridge()?.windowId;
    if (windowId) body.window_id = windowId;
    const surface = surfaceOriginForChat(dispatchSessionId);
    if (surface) body.surface_ref = surface;
    if (pendingProjectId) body.project_id = pendingProjectId;
    if (dispatchSessionId) body.session_id = dispatchSessionId;
    if (isPrivateChat(dispatchSessionId)) body.private = true;
    if (options.forkOf) body.fork_of_node = options.forkOf;
    const requestId = crypto.randomUUID();
    body.client_request_id = requestId;

    const dispatchChannelChoice = draftChannelChoiceFor(
      draftChannelChoiceHost,
      dispatchSessionId,
    );
    if (!background) {
      setWelcomeVisible(false, true);
      setRunning(true);
    }

    let placeholderId: string | null = null;
    if (dispatchSessionId) {
      const store = useSessionStore.getState();
      const startedAt = Date.now();
      placeholderId = `__optimistic_fn__:${fn.name}:${startedAt}`;
      store.applyLocalChange(dispatchSessionId, {
        kind: "local_append",
        row: {
          id: placeholderId,
          role: "assistant",
          rowKind: "function_run",
          clientRequestId: requestId,
          content: "",
          display: "runtime",
          function: fn.name,
          status: "running",
          timestamp: startedAt,
        },
      });
      store.setRunningTaskFor(dispatchSessionId, {
        session_id: dispatchSessionId,
        msg_id: placeholderId,
        func_name: fn.name,
        started_at: startedAt / 1000,
        client_request_id: requestId,
      });
    }

    void fetch(`/api/function/${encodeURIComponent(fn.name)}`, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(body),
    })
      .then(async (response) => {
        const payload = await response.json().catch(() => null) as FunctionDispatchReply | null;
        if (!response.ok) {
          throw new Error(errorDetailText(payload?.error ?? payload?.detail, `HTTP ${response.status}`));
        }
        const sid = payload && payload.session_id;
        if (typeof sid !== "string" || !sid) {
          throw new Error("Function response did not include a session_id");
        }

        if (
          dispatchSessionId
          && dispatchChannelChoice?.channel
          && send({
            action: "set_conversation_channel",
            session_id: sid,
            channel: dispatchChannelChoice.channel,
            account_id: dispatchChannelChoice.account_id || "",
          })
        ) {
          dropDraftChannelChoice(
            draftChannelChoiceHost,
            dispatchSessionId,
          );
        }

        const store = useSessionStore.getState();
        const confirmedProjectKey = pendingProjectKey
          && store.pendingProjectsByChat[pendingProjectKey]
          ? pendingProjectKey
          : sid;
        const confirmedProjectId = store.pendingProjectsByChat[
          confirmedProjectKey
        ];
        if (
          confirmedProjectId
          && send({
            action: "set_session_project",
            session_id: sid,
            project_id: confirmedProjectId,
          })
        ) {
          store.takePendingProject(confirmedProjectKey);
          window.dispatchEvent(new Event("project-changed"));
        }

        const shouldActivate = !background && sessionAckIsActive(sid);
        // A shown run's read replaces the placeholder by request id; no read comes for any other.
        if (placeholderId && dispatchSessionId && !shouldActivate) {
          useSessionStore.getState().applyLocalChange(dispatchSessionId, { kind: "local_remove", rowId: placeholderId });
        }
        useCenterTabs.getState().markSessionReady(sid);
        if (shouldActivate) {
          noteOpened(sid);
          send({ action: "load_session", session_id: sid });
          if (sid !== currentSessionId) {
            setCurrentConv(sid);
            // The draft became this session: its /chat entry takes the
            // session's URL, as the first chat ack does, so Back never lands
            // on an empty /chat. A page shown from the tab keeps its URL.
            const path = window.location.pathname;
            const target = `/s/${encodeURIComponent(sid)}`;
            if (path !== target && (path === "/chat" || path.startsWith("/s/"))) {
              history.replaceState(null, "", target);
            }
          }
        }
      })
      .catch((error) => {
        console.error("function call failed:", error);
        const store = useSessionStore.getState();
        if (placeholderId && dispatchSessionId) {
          store.applyLocalChange(dispatchSessionId, { kind: "local_remove", rowId: placeholderId });
          store.setRunningTaskFor(dispatchSessionId, null);
        }
        if (!background && shouldClearLegacyRunning(
          dispatchSessionId,
          store.activeChatKey,
          store.currentSessionId,
        )) {
          setRunning(false);
        }
        const message = error instanceof Error ? error.message : String(error);
        showToast(text(
          `Function call failed: ${message}`,
          `函数调用失败：${message}`,
        ), { tone: "error" });
      });
    return true;
  }, [
    activeChatKey,
    background,
    currentSessionId,
    isRunning,
    noEnabledModels,
    promptNeedModel,
    send,
    setCurrentConv,
    text,
  ]);
}
