"use client";

import { useEffect, useRef, useState } from "react";
import { createPortal } from "react-dom";
import { QuoteIcon } from "@/components/animated-icons";
import { useActionIconAnimation } from "../bubbles/use-action-icon-animation";
import { useSessionStore } from "@/lib/session-store";
import { useTranslation } from "@/lib/i18n";
import { Button } from "@/components/ui/button";
import { SolarIcon } from "@/components/solar-icons";
import { showToast } from "@/lib/format-utils/toast";
import { canHide, changeRedaction, redactionError } from "@/lib/settings/request-redaction";
import styles from "./message-editor.module.css";

export function quoteToChat(sessionId: string, content: string) {
  const selected = content.trim();
  if (!selected) return;
  appendToComposer(sessionId, selected.split("\n").map(line => `> ${line}`).join("\n"));
}

/** Add a block to the end of the session's composer draft. Review line
 *  comments pass focus=false so a run of comments stays in the diff. */
export function appendToComposer(sessionId: string, block: string, focus = true) {
  const store = useSessionStore.getState();
  const draft = store.composerDrafts[sessionId] || "";
  store.setComposerInputFor(sessionId, `${draft}${draft ? "\n\n" : ""}${block}\n\n`);
  if (!focus) return;
  requestAnimationFrame(() => {
    const host = Array.from(document.querySelectorAll<HTMLElement>("[data-composer-session]"))
      .find(node => node.dataset.composerSession === sessionId);
    // The composer field is a markdown editor exposing a textarea-like
    // handle on its content element (composer/input/markdown-editor.tsx).
    const input = host?.querySelector<HTMLElement & { composerInput?: HTMLTextAreaElement }>(
      "[data-composer-input]",
    )?.composerInput;
    input?.focus();
    input?.setSelectionRange(input.value.length, input.value.length);
  });
}

/** Send providers a placeholder for `selected` from the next request on, as
 *  an entry of the user's own in Settings; the notice takes it back. */
export async function hideFromProviders(selected: string, text: (en: string, zh: string) => string) {
  try {
    const { added, enabled } = await changeRedaction("own", { kind: "value", text: selected, name: text("Selected in a chat", "在会话中选取") });
    const link = { label: text("Settings", "设置"), href: "/settings/providers?show=behavior#request-redaction" };
    showToast(enabled
      ? text("Providers get a placeholder for this text from the next request on.", "从下一个请求起，服务商收到的是这段文字的占位符。")
      : text("Saved, but Redact secrets in requests is off: nothing is hidden.", "已保存，但“隐去请求里的密钥”已关闭，不会隐去任何内容。"), {
      tone: enabled ? "info" : "warn",
      duration: 8000,
      ...(added ? { action: { label: text("Undo", "撤销"), run: () => {
        void changeRedaction(`own/${added}`, undefined, "DELETE").catch((error) => showToast(redactionError(error, text), { tone: "error" }));
      } } } : { link }),
      ...(enabled ? {} : { link }),
    });
  } catch (error) {
    showToast(redactionError(error, text), { tone: "error" });
  }
}

/** Branch points of the retired in-conversation branch, once kept per
 *  viewer under this key: dropped the first time a transcript mounts. */
const RETIRED_BRANCH_POINTS_KEY = "openprogram.branch-points.v1";
let retiredKeyDropped = false;
function dropRetiredBranchPoints() {
  if (retiredKeyDropped) return;
  retiredKeyDropped = true;
  try {
    localStorage.removeItem(RETIRED_BRANCH_POINTS_KEY);
  } catch {
    /* storage unavailable: nothing was kept */
  }
}

/** One selection listener per transcript, not per message. */
/** The newest SelectionQuote in each host (the chat list, a split pane). */
const latestQuote = new WeakMap<Element, number>();
let quoteSeq = 0;

export function SelectionQuote({ sessionId }: { sessionId: string | null }) {
  const { text } = useTranslation();
  const anchor = useRef<HTMLSpanElement>(null);
  const popup = useRef<HTMLDivElement>(null);
  const [selection, setSelection] = useState<{ content: string; left: number; top: number } | null>(null);
  const quoteIcon = useActionIconAnimation(!selection);
  useEffect(dropRetiredBranchPoints, []);
  useEffect(() => {
    const root = anchor.current?.parentElement;
    if (!root || !sessionId) return;
    // React 19 does not always run this effect's cleanup when the
    // conversation changes (the key below): the old instance stays in the
    // page, out of React's reach, with its listeners. One more set stayed
    // per switch, and every pointer event set state on those lost rows,
    // each a commit of its own. Only the newest instance in a host listens;
    // an older one's listener takes its set away at its next event.
    const token = ++quoteSeq;
    latestQuote.set(root, token);
    const alive = () => {
      if (latestQuote.get(root) === token) return true;
      dispose();
      return false;
    };
    const hide = () => { if (alive()) setSelection(null); };
    const update = () => {
      if (!alive()) return;
      const selected = window.getSelection();
      if (!selected || selected.isCollapsed || !selected.rangeCount) return hide();
      const element = (node: Node | null) => node instanceof Element ? node : node?.parentElement;
      const start = element(selected.anchorNode)?.closest(".message-content, .bot-bubble");
      const end = element(selected.focusNode)?.closest(".message-content, .bot-bubble");
      const sameScope = start && end && (
        start === end
        || (start.classList.contains("bot-bubble") && end.classList.contains("bot-bubble")
          && start.closest(".bot-row") === end.closest(".bot-row"))
      );
      if (!sameScope || !root.contains(start) || start.closest(".is-editing")) return hide();
      const content = selected.toString().trim();
      if (!content) return hide();
      const rect = selected.getRangeAt(0).getBoundingClientRect();
      setSelection({ content, left: Math.max(12, Math.min(rect.left, window.innerWidth - 320)),
        top: rect.top > 48 ? rect.top - 42 : rect.bottom + 6 });
    };
    let pointerDown = false;
    const inPopup = (event: Event) => event.target instanceof Node && popup.current?.contains(event.target);
    const beginSelection = (event: PointerEvent) => {
      if (!alive() || inPopup(event)) return;
      pointerDown = true;
      hide();
    };
    const endSelection = (event: PointerEvent) => {
      if (!alive() || inPopup(event)) return;
      pointerDown = false;
      update();
    };
    const cancelSelection = () => { pointerDown = false; hide(); };
    const selectionChanged = () => {
      // Selection changes repeatedly while dragging. Only release/key-up opens the toolbar.
      if (!alive()) return;
      if (pointerDown || window.getSelection()?.isCollapsed) hide();
    };
    const keyboardSelection = () => { if (!pointerDown) update(); };
    document.addEventListener("pointerdown", beginSelection, true);
    document.addEventListener("pointerup", endSelection, true);
    document.addEventListener("pointercancel", cancelSelection, true);
    root.addEventListener("keyup", keyboardSelection);
    document.addEventListener("selectionchange", selectionChanged);
    document.addEventListener("scroll", hide, true);
    window.addEventListener("resize", hide);
    window.addEventListener("blur", cancelSelection);
    const dispose = () => {
      document.removeEventListener("pointerdown", beginSelection, true);
      document.removeEventListener("pointerup", endSelection, true);
      document.removeEventListener("pointercancel", cancelSelection, true);
      root.removeEventListener("keyup", keyboardSelection);
      document.removeEventListener("selectionchange", selectionChanged);
      document.removeEventListener("scroll", hide, true);
      window.removeEventListener("resize", hide);
      window.removeEventListener("blur", cancelSelection);
    };
    return dispose;
  }, [sessionId]);
  return <><span ref={anchor} hidden />{selection && sessionId && createPortal(
    <div ref={popup} className={styles.quotePopup} role="group" aria-label={text("Quote selection", "引用选中文字")}
      style={{ left: selection.left, top: selection.top }} onPointerDown={e => e.preventDefault()}>
      <Button type="button" variant="ghost" size="sm" {...quoteIcon.handlers} onClick={() => {
        quoteToChat(sessionId, selection.content); window.getSelection()?.removeAllRanges(); setSelection(null);
      }}><QuoteIcon ref={quoteIcon.ref} size={16} />{text("Add to chat", "加入当前聊天")}</Button>
      {canHide(selection.content) ? <Button type="button" variant="ghost" size="sm" onClick={() => {
        void hideFromProviders(selection.content, text); window.getSelection()?.removeAllRanges(); setSelection(null);
      }}><SolarIcon name="eye-closed" size={16} fit="fill" aria-hidden="true" />{text("Hide from providers", "对服务商隐去")}</Button> : null}
    </div>, document.body,
  )}</>;
}
