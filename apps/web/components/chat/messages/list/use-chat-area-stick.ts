"use client";
import { useCallback, useEffect, useLayoutEffect, useRef, useState, type RefObject } from "react";
import {
  animateJumpToLatest,
  followAfterGrowth,
  followAfterScroll,
  isProvisionalSessionBind,
  jumpVisible,
  lastSettledTakeLatest,
  latestScrollTop,
  noteTakeLatest,
  peekTakeLatest,
  relocateTakeLatest,
  remainingScroll,
  retainTakeLatestViewport,
  settleTakeLatest,
  snapToLatest,
  subscribeTakeLatest,
  SEND_SCROLL_MS,
  TURN_STAGE_TOP_MARGIN_PX,
  scrolledAwayFromLatest,
  CHAT_READER_SEEK_EVENT,
  COMPOSER_HOLD_VAR,
  COMPOSER_RESERVE_SHRINK_EVENT,
} from "@/lib/chat/history/chat-scroll";
import { typesetMath } from "@/lib/runtime-bridge/dom/markdown-render";
import { useSessionHistory } from "@/lib/chat/history/session-history";
import { loadSessionHistoryWindow } from "@/lib/runtime-bridge/session/session-history-loader";
import { useSessionStore } from "@/lib/session-store";
import { setFollowLock } from "@/lib/chat/history/history-viewport";
import { onViewportMotionSettle, viewportMoving } from "../../../../lib/tabs/canvas/rail-motion";

/** How long after the reader's own input growth is left unpinned. */
const READER_INPUT_MS = 600;
const SCROLL_KEYS = new Set([
  "ArrowUp", "ArrowDown", "PageUp", "PageDown", "Home", "End", " ", "Spacebar",
]);
const SCROLL_UP_KEYS = new Set(["ArrowUp", "PageUp", "Home"]);

type FollowKind = "send" | "jump";

const pendingPins = new Set<() => void>();
const pinSentinels = new Set<HTMLElement>();
let pinUsers = 0;
let pinObs: ResizeObserver | null = null;
let pinCh: MessageChannel | null = null;
let pinChPosted = false;
let pinTimer: ReturnType<typeof setTimeout> | null = null;

function stopPinWait(): void {
  if (pinObs) for (const el of pinSentinels) pinObs.unobserve(el);
  pinSentinels.clear();
  if (pinTimer !== null) { clearTimeout(pinTimer); pinTimer = null; }
}
function flushPinBatch(): void {
  stopPinWait();
  if (!pendingPins.size) return;
  const batch = [...pendingPins];
  pendingPins.clear();
  for (const run of batch) run();
}
function releasePinBatch(): void {
  if (--pinUsers > 0) return;
  pinUsers = 0;
  pendingPins.clear();
  stopPinWait();
  pinChPosted = false;
  pinObs?.disconnect();
  pinObs = null;
  if (pinCh) {
    pinCh.port1.onmessage = null;
    pinCh.port1.close();
    pinCh.port2.close();
    pinCh = null;
  }
}
/** Pre-paint shared live-pin batcher: observes a deeper child (`[data-turn-stage]`)
 *  on ONE persistent ResizeObserver so Blink flushes all panes in iteration 2
 *  before Paint (0 FrcS/FrcL, 0 lag); MessageChannel fallback covers empty/mock DOMs. */
function queueLivePin(flush: () => void, sentinel: HTMLElement | null): void {
  pendingPins.add(flush);
  if (sentinel && typeof ResizeObserver === "function") {
    pinObs ??= new ResizeObserver(flushPinBatch);
    if (!pinSentinels.has(sentinel)) { pinSentinels.add(sentinel); pinObs.observe(sentinel); }
  }
  if (typeof MessageChannel === "function") {
    if (!pinChPosted) {
      pinChPosted = true;
      if (!pinCh) {
        pinCh = new MessageChannel();
        pinCh.port1.onmessage = () => { pinChPosted = false; flushPinBatch(); };
      }
      pinCh.port2.postMessage(null);
    }
  } else if (pinTimer === null) {
    pinTimer = setTimeout(flushPinBatch, 0);
  }
}
function cancelQueuedLivePin(flush: () => void): void {
  pendingPins.delete(flush);
  if (!pendingPins.size) stopPinWait();
}

interface FollowOp {
  sessionId: string;
  scrollerKey: string;
  generation: number;
  epoch: number;
  kind: FollowKind;
  nextResizeArmed: boolean;
  welcomeArmed: boolean;
  awaitingLatest: boolean;
}

export function useChatAreaStick(
  chatKey: string | null,
  newTurnSeed: string | null,
  paintRows: boolean,
  options?: {
    sessionId: string | null;
    areaRef: RefObject<HTMLElement | null>;
    columnRef: RefObject<HTMLElement | null>;
  },
) {
  const focusedId = useSessionStore((s) => s.currentSessionId);
  const sessionId = (options ? options.sessionId : focusedId) ?? chatKey;
  const areaRef = options?.areaRef;
  const columnRef = options?.columnRef;
  const hasNewer = useSessionHistory((s) => !!(sessionId && s.pages[sessionId]?.after));
  const historyLoading = useSessionHistory((s) => !!(sessionId && s.pages[sessionId]?.loading));
  const welcomeVisible = useSessionStore((s) => s.welcomeVisible);
  const interactionRef = useRef(0);
  const pendingJumpRef = useRef(false);
  const activeKeyRef = useRef<string | null>(chatKey);
  const previousKeyRef = useRef<string | null>(null);
  const previousSidRef = useRef<string | null>(null);
  const previousPaintRef = useRef(paintRows);
  const stuckRef = useRef(true);
  const jumpingRef = useRef(false);
  const cancelJumpRef = useRef<(() => void) | null>(null);
  const lastPointerRef = useRef(-Infinity);
  const scrollTopRef = useRef(0);
  const programmaticRef = useRef(false);
  const pointerArmedRef = useRef(false);
  const lastAppliedByKeyRef = useRef<Record<string, number>>({});
  const effectGenRef = useRef(0);
  const opRef = useRef<FollowOp | null>(null);
  // The column keeps room the composer gave back (COMPOSER_HOLD_VAR).
  const heldRef = useRef(false);
  // Active ChatGPT/Claude-style top-anchored turn stage after a user send.
  const turnStageActiveRef = useRef(false);
  const selfNoteRef = useRef(false);
  const pendingArrivalSnapRef = useRef(false);
  const pendingArrivalThroughMotionRef = useRef(false);
  const pendingSnapRafRef = useRef(0);
  const [noteTick, setNoteTick] = useState(0);
  const [detached, setDetached] = useState(false);
  const [showJump, setShowJump] = useState(false);


  /** The reader's own input is recent or still held: growth is theirs. */
  const readerActive = useCallback(() =>
    pointerArmedRef.current
    || performance.now() - lastPointerRef.current <= READER_INPUT_MS, []);

  const appliedOf = useCallback((key: string | null) =>
    (key && lastAppliedByKeyRef.current[key]) || 0, []);

  const setApplied = useCallback((key: string | null, generation: number) => {
    if (!key) return;
    lastAppliedByKeyRef.current[key] = Math.max(appliedOf(key), generation);
  }, [appliedOf]);

  const opCurrent = useCallback((op: FollowOp | null) =>
    !!op
    && op.epoch === interactionRef.current
    && op.scrollerKey === activeKeyRef.current
    && (sessionId == null || op.sessionId === sessionId), [sessionId]);

  // The window holds the newest page and no send or Jump is waiting for a
  // verified one. A page loading at either end does not change that: older
  // rows arriving above a reader at the latest are not the reader leaving.
  const atLatestWindow = useCallback(() => {
    if (pendingJumpRef.current) return false;
    const op = opRef.current;
    if (op?.awaitingLatest && opCurrent(op)) return false;
    if (!sessionId) return true;
    return !useSessionHistory.getState().pages[sessionId]?.after;
  }, [sessionId, opCurrent]);

  const markProgrammatic = useCallback(() => {
    programmaticRef.current = true;
    queueMicrotask(() => {
      programmaticRef.current = false;
    });
  }, []);

  const columnOf = useCallback(() =>
    (columnRef ? columnRef.current : document.getElementById("chatMessages")), [columnRef]);

  /** Reset the trailing turn-stage spacer height to 0 (session switch / unmount). */
  const clearTurnStage = useCallback((column?: HTMLElement | null) => {
    turnStageActiveRef.current = false;
    const col = column ?? columnOf();
    const stage = col?.querySelector<HTMLElement>("[data-turn-stage]");
    if (stage && stage.style.height !== "0px") stage.style.height = "0px";
  }, [columnOf]);

  /** Size the trailing `[data-turn-stage]` spacer so the just-sent user bubble
   *  sits cleanly near the top of `area` (`TURN_STAGE_TOP_MARGIN_PX`) while
   *  leaving room below for the incoming assistant reply. Because the spacer
   *  makes `latestScrollTop(area)` equal the top-anchored scrollTop, the area
   *  stays at `remaining === 0` throughout streaming and hands off smoothly to
   *  standard bottom-follow once the reply exceeds one viewport. */
  const syncTurnStage = useCallback((area: HTMLElement, column?: HTMLElement | null) => {
    if (!turnStageActiveRef.current) return;
    const col = column ?? columnOf();
    const stage = col?.querySelector<HTMLElement>("[data-turn-stage]");
    if (!col || !stage || area.clientHeight <= 0) return;
    const userRows = col.querySelectorAll<HTMLElement>(".message.user");
    const userRow = userRows.length ? userRows[userRows.length - 1] : null;
    if (!userRow) return;
    const areaRect = area.getBoundingClientRect();
    const userTop = userRow.getBoundingClientRect().top - areaRect.top + area.scrollTop;
    // Brand-new short conversation already near the top needs no artificial stage room.
    if (userTop <= TURN_STAGE_TOP_MARGIN_PX + 24) {
      if (stage.style.height !== "0px") stage.style.height = "0px";
      turnStageActiveRef.current = false;
      return;
    }
    const stageTop = stage.getBoundingClientRect().top - areaRect.top + area.scrollTop;
    const turnHeight = Math.max(0, stageTop - userTop);
    const padBottom = parseFloat(getComputedStyle(col).paddingBottom) || 0;
    const usable = Math.max(0, area.clientHeight - padBottom - TURN_STAGE_TOP_MARGIN_PX);
    const needed = Math.max(0, Math.ceil(usable - turnHeight));
    const next = `${needed}px`;
    if (stage.style.height !== next) stage.style.height = next;
    if (needed === 0) turnStageActiveRef.current = false;
  }, [columnOf]);

  /** Give back room the column kept for a shorter composer. Only before
   *  the view moves anyway: a snap to the latest, a Jump. */
  const releaseHold = useCallback(() => {
    if (!heldRef.current) return;
    heldRef.current = false;
    columnOf()?.style.removeProperty(COMPOSER_HOLD_VAR);
  }, [columnOf]);

  const cancelPendingSnap = useCallback(() => {
    pendingArrivalSnapRef.current = false;
    pendingArrivalThroughMotionRef.current = false;
    if (pendingSnapRafRef.current) {
      cancelAnimationFrame(pendingSnapRafRef.current);
      pendingSnapRafRef.current = 0;
    }
  }, []);

  const applySnap = useCallback((area: HTMLElement) => {
    cancelPendingSnap();
    releaseHold();
    markProgrammatic();
    scrollTopRef.current = snapToLatest(area);
  }, [cancelPendingSnap, markProgrammatic, releaseHold]);

  const syncOverflowAnchor = useCallback((area: HTMLElement | null) => {
    if (!area?.style) return;
    // Bottom-pinned scrollers keep `overflow-anchor: none` so live bottom-pin
    // never fights Chromium's top-line anchor during width narrowing; scrolled-up
    // scrollers enable native `overflow-anchor: auto` so the reader's exact line
    // stays locked in C++ across every resize pixel with zero JS rect loops.
    const next = stuckRef.current ? "none" : "auto";
    if (area.style.overflowAnchor !== next) area.style.overflowAnchor = next;
  }, []);

  /** Publish the follow state and the button from it. */
  const publish = useCallback((area: HTMLElement, knownRemaining?: number) => {
    if (jumpingRef.current) {
      // The button stays until the ride finishes.
      stuckRef.current = true;
      syncOverflowAnchor(area);
      return;
    }
    const op = opRef.current;
    if (op?.awaitingLatest && opCurrent(op)) {
      // Waiting for the newest page: not following yet, button as it was.
      stuckRef.current = false;
      syncOverflowAnchor(area);
      setDetached(true);
      return;
    }
    const following = stuckRef.current;
    syncOverflowAnchor(area);
    const hasNewer = !atLatestWindow();
    const remaining = knownRemaining ?? remainingScroll(area);
    setDetached(!following);
    setShowJump((was) => jumpVisible(was, { following, hasNewer, remaining }));
  }, [atLatestWindow, opCurrent, syncOverflowAnchor]);

  const scheduleArrivalSnap = useCallback((area: HTMLElement, snapThroughMotion = false) => {
    if (typeof requestAnimationFrame !== "function") return applySnap(area);
    cancelPendingSnap();
    pendingArrivalSnapRef.current = true;
    pendingArrivalThroughMotionRef.current = snapThroughMotion;
    const epoch = interactionRef.current, key = activeKeyRef.current;
    pendingSnapRafRef.current = requestAnimationFrame(() => {
      pendingSnapRafRef.current = 0;
      if (!pendingArrivalSnapRef.current) return;
      const allowMoving = pendingArrivalThroughMotionRef.current;
      pendingArrivalSnapRef.current = false;
      pendingArrivalThroughMotionRef.current = false;
      if (epoch === interactionRef.current && activeKeyRef.current === key && (!viewportMoving() || allowMoving) && area.isConnected && area.clientHeight > 0 && stuckRef.current && !readerActive() && atLatestWindow()) {
        applySnap(area);
        publish(area, 0);
      }
    });
  }, [applySnap, atLatestWindow, cancelPendingSnap, publish, readerActive]);

  /** Smoothly glide the view onto a newly sent message while dynamically
   *  updating the turn stage each frame so incoming bubbles / composer shrink
   *  are absorbed with zero final jump. */
  const startSendGlide = useCallback((area: HTMLElement, epoch: number) => {
    releaseHold();
    turnStageActiveRef.current = true;
    const col = columnOf();
    syncTurnStage(area, col);
    cancelJumpRef.current?.();
    cancelJumpRef.current = null;
    jumpingRef.current = true;
    stuckRef.current = true;
    syncOverflowAnchor(area);
    const cancel = animateJumpToLatest(
      area,
      () => {
        if (epoch !== interactionRef.current) return;
        cancelJumpRef.current = null;
        jumpingRef.current = false;
        stuckRef.current = true;
        syncOverflowAnchor(area);
        scrollTopRef.current = area.scrollTop;
        publish(area);
      },
      {
        durationMs: SEND_SCROLL_MS,
        getTarget: () => {
          syncTurnStage(area, col);
          return latestScrollTop(area);
        },
      },
    );
    if (jumpingRef.current) cancelJumpRef.current = cancel;
  }, [columnOf, publish, releaseHold, syncOverflowAnchor, syncTurnStage]);

  const stopJump = useCallback(() => {
    const cancel = cancelJumpRef.current;
    cancelJumpRef.current = null;
    jumpingRef.current = false;
    cancel?.();
  }, []);

  useEffect(() => {
    if (!chatKey) return;
    const sid = sessionId ?? chatKey;
    const releaseViewport = retainTakeLatestViewport(sid, chatKey);
    const unsubscribe = subscribeTakeLatest((note) => {
      if (!selfNoteRef.current && note.scrollerKey === chatKey && note.sessionId === sid && note.generation > appliedOf(chatKey)) {
        setNoteTick((n) => n + 1);
      }
    });
    return () => {
      unsubscribe();
      releaseViewport();
    };
  }, [chatKey, sessionId, appliedOf]);

  useEffect(() => {
    if (!paintRows) return;
    const area = areaRef ? areaRef.current : document.getElementById("chatArea");
    const msgs = columnRef ? columnRef.current : document.getElementById("chatMessages");
    if (!area || !msgs) return;
    syncOverflowAnchor(area);

    // The composer floats over the transcript and its height never moves
    // the text. A taller composer grows the column's reserve (its bottom
    // padding) and the view stays: the last rows sit under the composer
    // until the reader scrolls. A shorter one shrinks the reserve, which
    // would clamp a view at the bottom and pull the text down, so the
    // column keeps the room it had (COMPOSER_HOLD_VAR) until the view
    // moves for another reason: the reader scrolling up, a reply growing,
    // a send, a Jump.
    const keepPlace = () => {
      const before = scrollTopRef.current;
      if (area.scrollTop < before - 0.5) {
        const pad = parseFloat(getComputedStyle(msgs).paddingBottom) || 0;
        const base = area.scrollHeight - pad;
        msgs.style.setProperty(COMPOSER_HOLD_VAR, `${Math.ceil(before + area.clientHeight - base)}px`);
        heldRef.current = true;
        markProgrammatic();
        area.scrollTop = before;
      }
      publish(area);
    };
    // The composer is about to give room back: keep what the column has,
    // so the browser does not clamp a view at the bottom. keepPlace is the
    // fallback for a change that came without this notice.
    const onReserveShrink = (event: Event) => {
      const host = event.target as Element | null;
      if (!host?.contains?.(area) || area.clientHeight <= 0) return;
      // Clearing a multi-line draft right after Send shrinks the composer;
      // never lock the transcript in place during a send glide or active stage.
      if (jumpingRef.current || turnStageActiveRef.current) return;
      const pad = parseFloat(getComputedStyle(msgs).paddingBottom) || 0;
      msgs.style.setProperty(COMPOSER_HOLD_VAR, `${Math.ceil(pad)}px`);
      heldRef.current = true;
    };
    /** The reader scrolled while room is held: keep only what the view
     *  still stands on, and none once the composer's own reserve covers it. */
    const trimHold = () => {
      const base = area.scrollHeight - (parseFloat(getComputedStyle(msgs).paddingBottom) || 0);
      const need = area.scrollTop + area.clientHeight - base;
      msgs.style.removeProperty(COMPOSER_HOLD_VAR);
      const own = parseFloat(getComputedStyle(msgs).paddingBottom) || 0;
      if (need > own + 0.5) msgs.style.setProperty(COMPOSER_HOLD_VAR, `${Math.ceil(need)}px`);
      else heldRef.current = false;
    };
    pinUsers += 1;
    let disposed = false;
    let pendingLivePin: { target: number; scrollHeight: number } | null = null;
    const flushLivePin = () => {
      const pin = pendingLivePin;
      pendingLivePin = null;
      if (
        disposed
        || !pin
        || !area.isConnected
        || !stuckRef.current
        || readerActive()
        || !atLatestWindow()
        || heldRef.current
        || jumpingRef.current
        || turnStageActiveRef.current
      ) return;
      if (pin.target !== scrollTopRef.current) {
        markProgrammatic();
        area.scrollTop = pin.scrollHeight;
        scrollTopRef.current = pin.target;
      }
    };
    const cancelLivePin = () => {
      pendingLivePin = null;
      cancelQueuedLivePin(flushLivePin);
    };
    const cancelPending = () => {
      cancelLivePin();
      cancelPendingSnap();
      const op = opRef.current;
      interactionRef.current += 1;
      pendingJumpRef.current = false;
      // Keep the current spacer height so manual scroll-up never jolts the page,
      // but stop adjusting it so the user fully owns the scroll position.
      turnStageActiveRef.current = false;
      if (jumpingRef.current) {
        stopJump();
        stuckRef.current = false;
        syncOverflowAnchor(area);
      }
      if (op && op.generation > 0) {
        settleTakeLatest(op.sessionId, op.scrollerKey, op.generation);
        setApplied(op.scrollerKey, op.generation);
      }
      const key = op?.scrollerKey ?? activeKeyRef.current;
      if (key) setFollowLock(key, false);
      opRef.current = null;
    };

    let dirtyWhileMoving = false;
    let lastScrollClientWidth = 0;

    const onScroll = () => {
      // Width changes during a sidebar drag, canvas transition, or window
      // resize re-wrap text and fire synthetic scroll events before layout is
      // clean; reading scrollHeight/getComputedStyle(paddingBottom) here forced
      // 14-32ms of synchronous layouts mid-motion (traced). Defer to one clean
      // post-paint settle pass unless the reader is scrolling.
      if ((viewportMoving() || pendingArrivalSnapRef.current) && !pointerArmedRef.current && !readerActive()) {
        if (viewportMoving()) dirtyWhileMoving = true;
        return;
      }
      if (area.clientHeight <= 0) return;
      const widthNow = area.clientWidth;
      // Width-induced reflow (e.g. widening a pane clamps scrollTop downward)
      // must never be misclassified as the reader scrolling upward.
      const widthChanged = lastScrollClientWidth > 0 && widthNow > 0 && widthNow !== lastScrollClientWidth;
      if (widthNow > 0) lastScrollClientWidth = widthNow;
      const programmatic = programmaticRef.current;
      if (pointerArmedRef.current && !programmatic) {
        cancelPending();
      }
      const movedUp = !programmatic
        && !(widthChanged && !readerActive())
        && scrolledAwayFromLatest(scrollTopRef.current, area.scrollTop);
      // A view taken up to a message (rail, search hit, parent return) is
      // not pulled back by the late snap of an earlier placement.
      if (movedUp && opRef.current) opRef.current.nextResizeArmed = false;
      if (heldRef.current && !programmatic) trimHold();
      let knownRem: number | undefined;
      if (!jumpingRef.current) {
        const rem = remainingScroll(area);
        knownRem = rem;
        stuckRef.current = followAfterScroll({
          following: stuckRef.current,
          latestWindow: atLatestWindow(),
          remaining: rem,
          movedUp,
        });
        if (stuckRef.current && !movedUp && !readerActive() && !heldRef.current) {
          applySnap(area);
          knownRem = 0;
        }
      }
      publish(area, knownRem);
      scrollTopRef.current = area.scrollTop;
    };

    const follow = () => {
      typesetMath(msgs);
      if (area.clientHeight <= 0) return;
      const settledWidth = area.clientWidth;
      if (settledWidth > 0) lastScrollClientWidth = settledWidth;
      const op = opRef.current;
      if (jumpingRef.current) {
        publish(area);
        return;
      }
      if (op && opCurrent(op) && op.nextResizeArmed && atLatestWindow()) {
        if (turnStageActiveRef.current) syncTurnStage(area, msgs);
        applySnap(area);
        op.nextResizeArmed = false;
        if (op.kind === "send") {
          settleTakeLatest(op.sessionId, op.scrollerKey, op.generation);
          setApplied(op.scrollerKey, op.generation);
          stuckRef.current = true;
          opRef.current = { ...op, nextResizeArmed: false, welcomeArmed: op.welcomeArmed };
        }
        publish(area, 0);
        return;
      }
      const active = readerActive();
      const latestWindow = atLatestWindow();
      if (turnStageActiveRef.current && stuckRef.current && !active && latestWindow) {
        syncTurnStage(area, msgs);
      }
      if (stuckRef.current && !active && latestWindow) {
        applySnap(area);
        publish(area, 0);
        return;
      }
      const rem = remainingScroll(area);
      stuckRef.current = followAfterGrowth({
        following: stuckRef.current,
        latestWindow,
        remaining: rem,
        readerActive: active,
      });
      if (stuckRef.current && !active) {
        applySnap(area);
        publish(area, 0);
      } else {
        publish(area, rem);
      }
    };

    const onPointerDown = () => {
      pointerArmedRef.current = true;
      lastPointerRef.current = performance.now();
      if (jumpingRef.current || pendingJumpRef.current) {
        cancelPending();
        stuckRef.current = false;
        publish(area);
      }
    };
    const onPointerUp = () => {
      pointerArmedRef.current = false;
    };
    // Only input that moves the view up is the reader leaving the latest.
    // A finger resting on the trackpad, or inertia after reaching the end,
    // sends wheel events that are neither.
    const onWheel = (event: Event) => {
      const delta = (event as WheelEvent).deltaY;
      if (!delta) return;
      if (delta < 0) lastPointerRef.current = performance.now();
      cancelPending();
    };
    const onSeek = () => {
      lastPointerRef.current = performance.now();
      cancelPending();
    };
    const onKey = (event: KeyboardEvent) => {
      if (!SCROLL_KEYS.has(event.key)) return;
      if (SCROLL_UP_KEYS.has(event.key)) lastPointerRef.current = performance.now();
      cancelPending();
    };

    area.addEventListener("scroll", onScroll, { passive: true });
    area.addEventListener("pointerdown", onPointerDown, { passive: true });
    area.addEventListener("pointerup", onPointerUp, { passive: true });
    area.addEventListener("pointercancel", onPointerUp, { passive: true });
    area.addEventListener("wheel", onWheel, { passive: true });
    // A seek started outside the area is the reader moving, like a wheel up.
    area.addEventListener(CHAT_READER_SEEK_EVENT, onSeek);
    area.addEventListener("keydown", onKey);
    document.addEventListener(COMPOSER_RESERVE_SHRINK_EVENT, onReserveShrink);
    // The border box: a taller composer grows only the column's bottom
    // padding (its reserve), which leaves the content box as it was. A
    // change of the reserve alone keeps the view (keepPlace); a change of
    // the content or of the area follows the latest as before. A send
    // waiting for its first resize snaps either way.
    let contentSize = "";
    let areaSize = "";
    let lastAreaHeight = 0;
    let lastMsgsHeight = 0;
    const scheduleLivePin = (target: number, scrollHeight: number) => {
      pendingLivePin = { target, scrollHeight };
      const lastChild = msgs.lastElementChild;
      const sentinel = lastChild && lastChild !== msgs && "style" in lastChild
        ? (lastChild as HTMLElement)
        : null;
      queueLivePin(flushLivePin, sentinel);
    };
    const ro = new ResizeObserver((entries) => {
      if (viewportMoving()) {
        let hasSize = false;
        let areaHeightChanged = false;
        let msgsHeightChanged = false;
        for (const entry of entries ?? []) {
          if (entry.target === area) {
            const box = entry.borderBoxSize?.[0];
            const w = typeof box?.inlineSize === "number" ? Math.round(box.inlineSize) : entry.contentRect.width;
            const h = typeof box?.blockSize === "number" ? Math.round(box.blockSize) : entry.contentRect.height;
            if (h > 0) {
              hasSize = true;
              if (h !== lastAreaHeight) {
                areaHeightChanged = true;
                lastAreaHeight = h;
              }
            }
            if (w > 0 && lastScrollClientWidth === 0) lastScrollClientWidth = w;
            areaSize = `${w}x${h}`;
          } else if (entry.target === msgs) {
            const box = entry.borderBoxSize?.[0];
            const h = typeof box?.blockSize === "number" ? Math.round(box.blockSize) : entry.contentRect.height;
            if (h > 0) {
              hasSize = true;
              if (h !== lastMsgsHeight) {
                msgsHeightChanged = true;
                lastMsgsHeight = h;
              }
            }
            contentSize = `${entry.contentRect.width}x${h}`;
          }
        }
        // When a newly arriving conversation mounts/swaps into `#chatArea`
        // during an already-active canvas transition (e.g. closing the left
        // split pane so the right peer chat moves into the lone chat shell),
        // snap to latest once on the pre-paint ResizeObserver so Frame 0
        // shows the bottom of the surviving chat rather than `scrollTop = 0`.
        if (pendingArrivalThroughMotionRef.current && hasSize) {
          cancelLivePin();
          cancelPendingSnap();
          if (area.clientHeight > 0 && stuckRef.current && !readerActive() && atLatestWindow()) {
            applySnap(area);
            publish(area, 0);
          }
        } else if (
          (msgsHeightChanged || areaHeightChanged)
          && stuckRef.current
          && !readerActive()
          && atLatestWindow()
          && !heldRef.current
          && !jumpingRef.current
          && !turnStageActiveRef.current
          && lastAreaHeight > 0
          && lastMsgsHeight > lastAreaHeight
        ) {
          // Live bottom-pin during width narrowing / viewport motion without
          // reading `scrollHeight`/`clientHeight`/`getComputedStyle` or writing
          // `scrollTop` synchronously inside the ResizeObserver turn.
          const nextTarget = Math.max(0, Math.ceil(lastMsgsHeight - lastAreaHeight));
          if (nextTarget !== scrollTopRef.current) {
            scheduleLivePin(nextTarget, Math.ceil(lastMsgsHeight));
          }
        }
        // Keep `dirtyWhileMoving = true` so `onViewportMotionSettle -> follow()`
        // performs one clean post-settle verification once `data-width-settling`
        // clears and off-screen rows finish re-wrapping.
        dirtyWhileMoving = true;
        return;
      }
      cancelLivePin();
      let reserveOnly = true;
      let column = false;
      for (const entry of entries ?? []) {
        if (entry.target === area) {
          const box = entry.borderBoxSize?.[0];
          const w = typeof box?.inlineSize === "number" ? Math.round(box.inlineSize) : area.clientWidth;
          const h = typeof box?.blockSize === "number" ? Math.round(box.blockSize) : area.clientHeight;
          if (h <= 0) return;
          lastAreaHeight = h;
          if (w > 0 && lastScrollClientWidth === 0) lastScrollClientWidth = w;
          const size = `${w}x${h}`;
          if (size !== areaSize) { areaSize = size; reserveOnly = false; }
        } else if (entry.target === msgs) {
          column = true;
          const box = entry.borderBoxSize?.[0];
          const h = typeof box?.blockSize === "number" ? Math.round(box.blockSize) : entry.contentRect.height;
          if (h > 0) lastMsgsHeight = h;
          const size = `${entry.contentRect.width}x${h}`;
          if (size !== contentSize) { contentSize = size; reserveOnly = false; }
        }
      }
      const hadPendingSnap = pendingArrivalSnapRef.current;
      if (hadPendingSnap) cancelPendingSnap();
      const op = opRef.current;
      const sendWaiting = hadPendingSnap || (!!op && opCurrent(op) && op.nextResizeArmed);
      if (column && reserveOnly && !sendWaiting && !jumpingRef.current && !turnStageActiveRef.current && area.clientHeight > 0) keepPlace();
      else follow();
    });
    const offSettle = onViewportMotionSettle(() => {
      cancelLivePin();
      if (!dirtyWhileMoving) return;
      dirtyWhileMoving = false;
      follow();
    });
    ro.observe(msgs, { box: "border-box" });
    // The area too: a window made only shorter changes its clientHeight
    // but neither the column's box nor scrollTop, so nothing else would
    // follow the latest and it would slide under the composer.
    ro.observe(area, { box: "border-box" });
    return () => {
      disposed = true;
      cancelLivePin();
      releasePinBatch();
      offSettle();
      // A new key's layout effect may already own a follow operation. Old
      // listener cleanup must not cancel that incoming viewport operation.
      if (activeKeyRef.current === chatKey) {
        cancelPendingSnap();
        effectGenRef.current += 1;
        pendingJumpRef.current = false;
        interactionRef.current += 1;
        if (chatKey) setFollowLock(chatKey, false);
        stopJump();
      }
      area.removeEventListener("scroll", onScroll);
      area.removeEventListener("pointerdown", onPointerDown);
      area.removeEventListener("pointerup", onPointerUp);
      area.removeEventListener("pointercancel", onPointerUp);
      area.removeEventListener("wheel", onWheel);
      area.removeEventListener(CHAT_READER_SEEK_EVENT, onSeek);
      area.removeEventListener("keydown", onKey);
      document.removeEventListener(COMPOSER_RESERVE_SHRINK_EVENT, onReserveShrink);
      ro.disconnect();
      heldRef.current = false;
      clearTurnStage(msgs);
      msgs.style.removeProperty(COMPOSER_HOLD_VAR);
      area.style.removeProperty("overflow-anchor");
    };
  }, [paintRows, chatKey, sessionId, areaRef, columnRef, applySnap, atLatestWindow, cancelPendingSnap, clearTurnStage, markProgrammatic, opCurrent, publish, readerActive, setApplied, stopJump, syncOverflowAnchor, syncTurnStage]);

  useLayoutEffect(() => {
    const area = areaRef ? areaRef.current : document.getElementById("chatArea");
    if (!area) return;
    if (!paintRows) {
      cancelPendingSnap();
      previousPaintRef.current = false;
      return;
    }
    const becameVisible = previousPaintRef.current === false;
    previousPaintRef.current = true;
    const keyChanged = previousKeyRef.current !== chatKey;
    const sid = sessionId;
    const history = sid ? useSessionHistory.getState().pages[sid] : undefined;

    if (previousKeyRef.current && keyChanged) {
      const outgoingKey = previousKeyRef.current;
      const outgoingSid = previousSidRef.current;
      if (
        outgoingSid
        && outgoingKey
        && sid
        && chatKey
        && isProvisionalSessionBind(outgoingKey, outgoingSid, chatKey, sid)
      ) {
        const moved = relocateTakeLatest(outgoingSid, outgoingKey, sid, chatKey);
        setFollowLock(outgoingKey, false);
        if (moved && lastSettledTakeLatest(sid, chatKey) < moved.generation) {
          setFollowLock(chatKey, true);
        }
      } else if (outgoingSid && outgoingKey) {
        const outgoing = peekTakeLatest(outgoingSid, outgoingKey);
        if (outgoing) settleTakeLatest(outgoingSid, outgoingKey, outgoing.generation);
        setFollowLock(outgoingKey, false);
        pendingJumpRef.current = false;
        interactionRef.current += 1;
        opRef.current = null;
        stopJump();
      }
    }
    activeKeyRef.current = chatKey;
    previousKeyRef.current = chatKey;
    previousSidRef.current = sid ?? null;

    // Opening, switching to or showing a conversation again lands on the
    // latest and follows it through delayed layout. A reader taken to one
    // message (link, search hit, rail, parent return) moves up from there,
    // which stops the following like any other move up.
    const arriving = keyChanged || becameVisible;
    let note = sid && chatKey ? peekTakeLatest(sid, chatKey) : null;
    if (arriving && sid && chatKey) {
      selfNoteRef.current = true;
      try {
        note = noteTakeLatest({ sessionId: sid, scrollerKey: chatKey, turnSeed: newTurnSeed ?? "" });
      } finally {
        selfNoteRef.current = false;
      }
      lastPointerRef.current = -Infinity;
      pointerArmedRef.current = false;
    }
    if (arriving) {
      clearTurnStage();
      stuckRef.current = true;
      syncOverflowAnchor(area);
      setDetached(false);
      setShowJump(false);
    }
    const settled = sid && chatKey ? lastSettledTakeLatest(sid, chatKey) : 0;
    if (chatKey) setApplied(chatKey, settled);
    const takeLatest = !!(
      note
      && chatKey
      && note.scrollerKey === chatKey
      && note.generation > appliedOf(chatKey)
    );

    if (jumpingRef.current && history?.after) {
      pendingJumpRef.current = false;
      interactionRef.current += 1;
      stopJump();
      if (chatKey) setFollowLock(chatKey, false);
      stuckRef.current = false;
      publish(area);
    }

    if (takeLatest && note && sid && chatKey) {
      const isUserSend = note.reason === "send";
      if (isUserSend) {
        // Explicit user send always overrides any recent reader scroll/pointer timer.
        lastPointerRef.current = -Infinity;
        pointerArmedRef.current = false;
      }
      const jumpInFlight = pendingJumpRef.current || jumpingRef.current;
      const jumpOwnsThisNote = !!(
        jumpInFlight
        && opRef.current
        && opRef.current.scrollerKey === chatKey
        && opRef.current.generation === note.generation
      );
      if (jumpInFlight && !jumpOwnsThisNote) {
        pendingJumpRef.current = false;
        interactionRef.current += 1;
        stopJump();
      }
      const epoch = interactionRef.current;
      // Background 'older' prefetch prepends history above the current window
      // while we are already on the latest page (`!history?.after`); it must
      // never block an explicit send from gliding to the new message.
      const needsLatest = !!(
        history?.after
        || (history?.loading && history.loadingDirection !== "older")
      );
      const alreadyAwaiting = !!(
        opRef.current?.awaitingLatest
        && opCurrent(opRef.current)
        && opRef.current.generation === note.generation
        && opRef.current.scrollerKey === chatKey
      );
      if (needsLatest) setFollowLock(chatKey, true);
      if (alreadyAwaiting || (jumpOwnsThisNote && !jumpingRef.current)) {
        stuckRef.current = false;
        syncOverflowAnchor(area);
        setDetached(true);
      } else if (jumpOwnsThisNote) {
        // Jump animation owns this note; hide only after verified settle.
      } else if (needsLatest) {
        const effectGen = ++effectGenRef.current;
        stuckRef.current = false;
        syncOverflowAnchor(area);
        setDetached(true);
        opRef.current = {
          sessionId: sid,
          scrollerKey: chatKey,
          generation: note.generation,
          epoch,
          kind: "send",
          nextResizeArmed: false,
          welcomeArmed: !areaRef,
          awaitingLatest: true,
        };
        void (async () => {
          const isCurrent = () =>
            effectGen === effectGenRef.current
            && epoch === interactionRef.current
            && activeKeyRef.current === chatKey
            && peekTakeLatest(sid, chatKey)?.generation === note.generation
            && lastSettledTakeLatest(sid, chatKey) < note.generation;
          const loaded = await loadSessionHistoryWindow(sid, "latest", undefined, { isCurrent });
          if (!isCurrent()) {
            const jumpOwns = pendingJumpRef.current || jumpingRef.current;
            if (!jumpOwns) setFollowLock(chatKey, false);
            const live = opRef.current;
            if (live && live.epoch === epoch && live.awaitingLatest) {
              opRef.current = { ...live, awaitingLatest: false };
            }
            return;
          }
          if (!loaded) {
            settleTakeLatest(sid, chatKey, note.generation);
            setApplied(chatKey, note.generation);
            setFollowLock(chatKey, false);
            opRef.current = null;
            stuckRef.current = false;
            const shown = areaRef ? areaRef.current : document.getElementById("chatArea");
            if (shown) publish(shown);
            else setDetached(true);
            return;
          }
          const live = areaRef ? areaRef.current : document.getElementById("chatArea");
          if (!live || !isCurrent()) {
            if (!(pendingJumpRef.current || jumpingRef.current)) {
              setFollowLock(chatKey, false);
            }
            return;
          }
          stuckRef.current = true;
          syncOverflowAnchor(live);
          if (isUserSend) startSendGlide(live, epoch);
          else applySnap(live);
          setApplied(chatKey, note.generation);
          settleTakeLatest(sid, chatKey, note.generation);
          setFollowLock(chatKey, false);
          opRef.current = {
            sessionId: sid,
            scrollerKey: chatKey,
            generation: note.generation,
            epoch,
            kind: "send",
            nextResizeArmed: true,
            welcomeArmed: !areaRef,
            awaitingLatest: false,
          };
          setDetached(false);
          setShowJump(false);
        })();
      } else {
        stuckRef.current = true;
        syncOverflowAnchor(area);
        if (isUserSend) startSendGlide(area, epoch);
        else scheduleArrivalSnap(area, arriving && viewportMoving());
        setApplied(chatKey, note.generation);
        settleTakeLatest(sid, chatKey, note.generation);
        setFollowLock(chatKey, false);
        opRef.current = {
          sessionId: sid,
          scrollerKey: chatKey,
          generation: note.generation,
          epoch,
          kind: "send",
          nextResizeArmed: true,
          welcomeArmed: !areaRef,
          awaitingLatest: false,
        };
        setDetached(false);
        setShowJump(false);
      }
    } else if (!jumpingRef.current && !keyChanged) {
      // Rows commit before ResizeObserver runs: a new row, or a page of
      // older ones above. That is growth, never the reader leaving.
      if (pendingArrivalSnapRef.current) return;
      const active = readerActive();
      const latestWindow = !hasNewer && atLatestWindow();
      if (turnStageActiveRef.current && stuckRef.current && !active && latestWindow) {
        syncTurnStage(area);
      }
      if (
        typeof requestAnimationFrame === "function"
        && stuckRef.current
        && !active
        && latestWindow
        && !turnStageActiveRef.current
      ) {
        scheduleArrivalSnap(area);
        return;
      }
      const rem = remainingScroll(area);
      stuckRef.current = followAfterGrowth({
        following: stuckRef.current,
        latestWindow,
        remaining: rem,
        readerActive: active,
      });
      if (stuckRef.current && !active) {
        applySnap(area);
        publish(area, 0);
      } else {
        publish(area, rem);
      }
    }
  }, [chatKey, newTurnSeed, paintRows, hasNewer, historyLoading, sessionId, areaRef, noteTick, applySnap, appliedOf, atLatestWindow, cancelPendingSnap, clearTurnStage, opCurrent, publish, readerActive, scheduleArrivalSnap, setApplied, startSendGlide, stopJump, syncOverflowAnchor, syncTurnStage]);

  useEffect(() => {
    if (areaRef) return;
    const tryWelcome = () => {
      const op = opRef.current;
      if (!op || !op.welcomeArmed || !opCurrent(op) || op.kind !== "send") return;
      if (welcomeVisible) return;
      const area = document.getElementById("chatArea");
      if (!area) return;
      const mount = document.getElementById("welcome-mount");
      if (mount && mount.childElementCount > 0) return;
      if (!atLatestWindow()) return;
      op.welcomeArmed = false;
      applySnap(area);
      stuckRef.current = true;
      syncOverflowAnchor(area);
      setDetached(false);
      setShowJump(false);
    };
    tryWelcome();
    const mount = document.getElementById("welcome-mount");
    if (!mount || typeof MutationObserver !== "function") return;
    const observer = new MutationObserver(tryWelcome);
    observer.observe(mount, { childList: true });
    return () => observer.disconnect();
  }, [welcomeVisible, areaRef, applySnap, atLatestWindow, opCurrent, syncOverflowAnchor]);

  const jumpToLatest = useCallback(async () => {
    if (pendingJumpRef.current) return;
    const sid = sessionId;
    const key = activeKeyRef.current;
    interactionRef.current += 1;
    const epoch = interactionRef.current;
    const isCurrent = () => epoch === interactionRef.current && activeKeyRef.current === key;
    pendingJumpRef.current = true;
    const history = sid ? useSessionHistory.getState().pages[sid] : undefined;
    const needsLatest = !!(
      history?.after
      || (history?.loading && history.loadingDirection !== "older")
    );
    if (key && needsLatest) setFollowLock(key, true);
    try {
      if (sid) {
        if (needsLatest) {
          const loaded = await loadSessionHistoryWindow(sid, "latest", undefined, { isCurrent });
          if (!loaded) {
            if (isCurrent() && key) {
              setFollowLock(key, false);
              if (sid) {
                const note = peekTakeLatest(sid, key);
                if (note) {
                  settleTakeLatest(sid, key, note.generation);
                  setApplied(key, note.generation);
                }
              }
              opRef.current = null;
            }
            return;
          }
        }
        if (!isCurrent()) return;
      }
      const area = areaRef ? areaRef.current : document.getElementById("chatArea");
      if (!area || !isCurrent()) return;
      cancelJumpRef.current?.();
      jumpingRef.current = true;
      stuckRef.current = true;
      syncOverflowAnchor(area);
      const generation = sid && key ? (peekTakeLatest(sid, key)?.generation ?? 0) : 0;
      opRef.current = key && sid
        ? {
            sessionId: sid,
            scrollerKey: key,
            generation,
            epoch,
            kind: "jump",
            nextResizeArmed: false,
            welcomeArmed: false,
            awaitingLatest: false,
          }
        : null;
      releaseHold();
      cancelJumpRef.current = animateJumpToLatest(
        area,
        () => {
          if (!isCurrent()) return;
          cancelJumpRef.current = null;
          jumpingRef.current = false;
          stuckRef.current = true;
          syncOverflowAnchor(area);
          setDetached(false);
          setShowJump(false);
          if (sid && key) {
            setApplied(key, generation);
            const note = peekTakeLatest(sid, key);
            if (note && lastSettledTakeLatest(sid, key) < note.generation) {
              settleTakeLatest(sid, key, note.generation);
            }
            setFollowLock(key, false);
          }
          opRef.current = null;
        },
        { getTarget: () => latestScrollTop(area) },
      );
    } finally {
      if (isCurrent()) pendingJumpRef.current = false;
    }
  }, [sessionId, areaRef, setApplied, releaseHold, syncOverflowAnchor]);

  // `detached`: the view no longer follows the latest. `showJump`: the
  // reader is far enough above it for the button.
  return { detached, showJump, jumpToLatest };
}
