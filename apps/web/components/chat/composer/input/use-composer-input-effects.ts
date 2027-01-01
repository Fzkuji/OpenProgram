"use client";

import { useEffect, useRef, type RefObject } from "react";
import { COMPOSER_RESERVE_SHRINK_EVENT, COMPOSER_TUCK_SHIFT_EVENT, composerSliding, visibleComposerHeight } from "@/lib/chat/history/chat-scroll";
import { canvasPanesMoving, onCanvasMotionChange } from "@/lib/tabs/canvas/canvas-motion";
import { onRailMotionChange, railsMoving } from "@/lib/tabs/canvas/rail-motion";

interface Options {
  bound: string | null;
  input: string;
  focusTick: number;
  textareaRef: RefObject<HTMLTextAreaElement | null>;
}

export function useComposerInputEffects({
  bound,
  input,
  focusTick,
  textareaRef,
}: Options) {
  const inputAreaRef = useRef<HTMLDivElement | null>(null);

  useEffect(() => {
    if (bound !== null) return;
    const element = inputAreaRef.current;
    if (!element || typeof ResizeObserver === "undefined") return;
    // The covered height: a tucked row's empty strip above the box is
    // left to the transcript (use-tuck-backdrop.ts). It is written on the
    // chat view, which holds the transcript and the Jump to latest chip
    // that read it, not on the page root: the tuck slide writes it in
    // every frame, and a property changed on the root restyles the whole
    // page, about 35 ms a frame (traced), where the chat view takes 1.5.
    const host = element.closest<HTMLElement>("#chatView") ?? document.documentElement;
    let published = "";
    let dirtyWhileMoving = false;
    const moving = () => railsMoving() || canvasPanesMoving();
    // While the composer slides (COMPOSER_SLIDING_ATTR) the transcript rides
    // the change as a transform; the reserve lands when the slide ends.
    // ResizeObserver passes borderBoxSize directly so width-only rail/pane
    // resizes never force a synchronous layout via `element.offsetHeight`.
    const publishHeight = (observedHeight?: number) => {
      if (composerSliding(element)) return;
      const hasObserved = typeof observedHeight === "number";
      if (!hasObserved && moving()) {
        dirtyWhileMoving = true;
        return;
      }
      if (hasObserved) dirtyWhileMoving = false;
      const rawHeight = hasObserved ? observedHeight : element.offsetHeight;
      if (rawHeight > 0) {
        const covered = hasObserved
          ? visibleComposerHeight(element, rawHeight)
          : visibleComposerHeight(element);
        const value = `${Math.round(covered)}px`;
        if (value === published) return;
        if (published && parseFloat(value) < parseFloat(published)) {
          host.dispatchEvent(new Event(COMPOSER_RESERVE_SHRINK_EVENT, { bubbles: true }));
        }
        published = value;
        host.style.setProperty("--main-composer-height", value);
      }
    };
    const onResize = (entries: ResizeObserverEntry[]) => {
      const box = entries[entries.length - 1]?.borderBoxSize?.[0];
      publishHeight(typeof box?.blockSize === "number" ? box.blockSize : undefined);
    };
    const onTuckShift = () => { publishHeight(); };
    const onMotionEnd = () => {
      if (moving() || !dirtyWhileMoving) return;
      dirtyWhileMoving = false;
      publishHeight();
    };
    publishHeight();
    const observer = new ResizeObserver(onResize);
    observer.observe(element, { box: "border-box" });
    element.addEventListener(COMPOSER_TUCK_SHIFT_EVENT, onTuckShift);
    const offRail = onRailMotionChange(onMotionEnd);
    const offCanvas = onCanvasMotionChange(onMotionEnd);
    return () => {
      offRail();
      offCanvas();
      observer.disconnect();
      element.removeEventListener(COMPOSER_TUCK_SHIFT_EVENT, onTuckShift);
      host.style.removeProperty("--main-composer-height");
    };
  }, [bound]);

  useEffect(() => {
    const textarea = textareaRef.current;
    if (!textarea || (typeof HTMLElement !== "undefined" && !(textarea instanceof HTMLElement))) return;
    if (!input) {
      if (textarea.style.height) textarea.style.height = "";
      if (textarea.style.overflowY !== "hidden") textarea.style.overflowY = "hidden";
      return;
    }
    textarea.style.height = "auto";
    const sh = textarea.scrollHeight;
    textarea.style.height = `${Math.min(sh, 200)}px`;
    textarea.style.overflowY = sh > 200 ? "auto" : "hidden";
  }, [input, textareaRef]);

  useEffect(() => {
    if (focusTick > 0) textareaRef.current?.focus();
  }, [focusTick, textareaRef]);

  return inputAreaRef;
}
