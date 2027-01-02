"use client";

import { memo, useEffect, useRef } from "react";

import { toggleCompare } from "@/lib/chat/compare/compare-state";
import { toggleSideQuestions } from "@/lib/chat/side-question-state";
import { tabIsFree } from "@/lib/keybindings/tab-key";
import { useShortcut } from "@/lib/keybindings/use-keybindings";
import { useSessionStore } from "@/lib/session-store";
import { useOptionalScopedSessionId } from "@/lib/session-store/session-scope";
import { toggleActiveTurnTools } from "../messages/execution/step-expansion";
import { handleDoubleEscapeKeydown, type DoubleEscapeState } from "../rewind/double-escape-rewind";
import { usePermissionMode, type PermissionMode } from "./controls/toggles/use-permission-mode";
import { toggleVoiceConversation } from "./voice/toggle-voice";

const DIALOG_LAYER = "[role='dialog'], [role='alertdialog']";
const CLOSED_OR_HIDDEN = "[hidden], [aria-hidden='true'], [inert], [data-state='closed'], [data-rail-hidden], [data-hidden], [data-file-pane-hidden]";

/** Next permission tier in `options` after `current` (wrapping around), or
 *  `null` when fewer than two options exist. */
export function nextPermissionMode(
  current: PermissionMode,
  options: readonly { value: PermissionMode }[],
): PermissionMode | null {
  if (options.length < 2) return null;
  const idx = options.findIndex((o) => o.value === current);
  return options[(idx + 1) % options.length].value;
}

/** Whether `app.permissionCycle` may claim `event`. When bound to `Shift+Tab`,
 *  leave reverse focus navigation untouched inside dialogs, menus, listboxes,
 *  forms, approval cards, and non-composer inputs. */
export function permissionCycleKeyFree(
  event: Pick<KeyboardEvent, "key" | "code">,
  page: Document = document,
): boolean {
  if (event.key !== "Tab" && event.code !== "Tab") return true;
  if (!tabIsFree(page)) return false;
  const at = page.activeElement;
  if (
    at
    && at !== page.body
    && !at.closest("[data-composer-input]")
    && at.closest("form, [data-question-card], [data-decision]")
  ) {
    return false;
  }
  return true;
}

/** Whether `app.toolsExpand` (`Ctrl+O`) may run: yields while a modal dialog is open. */
export function toolsExpandKeyFree(page: Document = document): boolean {
  for (const layer of page.querySelectorAll(DIALOG_LAYER)) {
    if (layer.closest(CLOSED_OR_HIDDEN)) continue;
    const style = (layer as HTMLElement).style;
    if (style?.display === "none" || style?.contentVisibility === "hidden") continue;
    if (layer.getClientRects().length > 0) return false;
  }
  return true;
}

function BoundPermissionCycleShortcut({ active }: { active: boolean }) {
  const { mode, options, pending, set } = usePermissionMode();
  useShortcut("app.permissionCycle", (event) => {
    if (!active || event.repeat || pending) return false;
    if (!permissionCycleKeyFree(event)) return false;
    const next = nextPermissionMode(mode, options);
    if (!next) return false;
    set(next);
    return true;
  }, active);
  return null;
}

/** The shortcuts of a chat's composer that belong to the chat in front: a
 *  question on the side, comparing models, voice conversation, permission
 *  cycling (`Shift+Tab`), active-turn tool output toggle (`Ctrl+O`), and
 *  double-Escape (`Esc Esc`) to open RewindPicker. A component of its own, so
 *  that a typed letter does not register them again. `bound` is a pane's
 *  composer; `talks` is false under a function's form. */
export const ChatShortcuts = memo(function ChatShortcuts({ sessionId, chat, bound, talks, onCyclePermission, onOpenRewind }: {
  sessionId: string | null;
  chat: string | null;
  bound: boolean;
  talks: boolean;
  onCyclePermission?: () => void;
  onOpenRewind?: (sessionId: string) => void;
}) {
  const sessionInFront = useSessionStore((s) => !bound || s.currentSessionId === sessionId);
  const chatInFront = useSessionStore((s) => !bound || (s.activeChatKey ?? s.currentSessionId) === chat);
  const scopedSid = useOptionalScopedSessionId();
  const escState = useRef<DoubleEscapeState>({ lastAt: 0 });
  const active = sessionInFront && chatInFront;

  useEffect(() => {
    const st = escState.current;
    st.lastAt = 0;
    if (!sessionId || !talks || !active) return;
    const onKeyDown = (event: KeyboardEvent) => {
      handleDoubleEscapeKeydown(st, event, { sessionId, chat, active, talks, onOpenRewind });
    };
    window.addEventListener("keydown", onKeyDown);
    return () => window.removeEventListener("keydown", onKeyDown);
  }, [sessionId, chat, active, talks, onOpenRewind]);

  useShortcut("chat.sideQuestion", () => {
    if (!sessionId || !sessionInFront) return false;
    toggleSideQuestions(sessionId);
    return true;
  }, Boolean(sessionId));
  useShortcut("chat.compareModels", () => {
    if (!chat || !chatInFront) return false;
    toggleCompare(chat);
    return true;
  }, Boolean(chat));
  useShortcut("chat.voiceConversation", () => {
    if (!chat || !chatInFront) return false;
    toggleVoiceConversation(chat);
    return true;
  }, Boolean(chat) && talks);
  useShortcut("app.permissionCycle", (event) => {
    if (!onCyclePermission || !chat || !chatInFront || event.repeat) return false;
    if (!permissionCycleKeyFree(event)) return false;
    onCyclePermission();
    return true;
  }, Boolean(onCyclePermission && chat));
  useShortcut("app.toolsExpand", (event) => {
    if (!sessionId || !sessionInFront || event.repeat) return false;
    if (!toolsExpandKeyFree()) return false;
    return toggleActiveTurnTools(sessionId);
  }, Boolean(sessionId));
  return !onCyclePermission && scopedSid !== null && Boolean(chat)
    ? <BoundPermissionCycleShortcut active={chatInFront} />
    : null;
});
