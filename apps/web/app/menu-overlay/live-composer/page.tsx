"use client";

import { Suspense, useEffect, useRef, useState } from "react";
import { useSearchParams } from "next/navigation";

import { Composer } from "@/components/chat/composer";
import { desktopBridge } from "@/lib/desktop/bridge/bridge-api";
import { beginFloatingReturn, useLiveControlStore } from "@/lib/live-control/live-control-store";
import { waitForOwnerAuthBootstrap } from "@/lib/net/auth/owner-auth-bootstrap";
import { refreshApplications } from "@/lib/net/application-list";
import { loadAgentSettings, loadSessionAgentSettings } from "@/lib/runtime-bridge/providers";
import { useSessionStore } from "@/lib/session-store";
import { SessionScopeProvider } from "@/lib/session-store/session-scope";
import {
  clampLiveComposerBoxWidth,
  computeLiveComposerTargetHeight,
  MIN_COMPOSER_HEIGHT,
} from "../_lib/live-composer-layout";

import styles from "./live-composer.module.css";

const SHRINK_DEBOUNCE_MS = 220;
const STRIP_REVEAL_SETTLE_MS = 360;
const HYDRATE_READY_TIMEOUT_MS = 1200;
// Match ONLY interactive menus/popovers/effort cards — NEVER HoverTip tooltips
// ([data-slot="tooltip-content"] / [role="tooltip"]), which would otherwise
// trigger ±300px Electron window resizes on every button hover.
const INTERACTIVE_POPUP_SELECTOR =
  '[role="menu"], [role="listbox"], [role="dialog"], [data-radix-menu-content], [data-radix-popover-content], .effort-card';

function inspectInteractivePopups(): { open: boolean; maxHeight: number } {
  const nodes = document.querySelectorAll<HTMLElement>(INTERACTIVE_POPUP_SELECTOR);
  let open = false;
  let maxHeight = 0;
  for (const node of nodes) {
    const state = node.getAttribute("data-state");
    if (state === "closed") continue;
    const rect = node.getBoundingClientRect();
    if (rect.width > 0 && rect.height > 0) {
      open = true;
      maxHeight = Math.max(maxHeight, rect.height);
    }
  }
  return { open, maxHeight };
}

function FloatingLiveComposer() {
  const params = useSearchParams();
  const sessionId = (params.get("sessionId") || "").trim();
  const draftKeyParam = (params.get("draftKey") || "").trim();
  const sid = draftKeyParam || sessionId || "__new__";
  const rawWidth = Number(params.get("width"));
  const exactBoxWidth = Number.isFinite(rawWidth) && rawWidth > 0 ? Math.round(rawWidth) : null;
  const [targetWidth, setTargetWidth] = useState<number>();
  const revealed = useLiveControlStore((s) => s.floatingRevealed);
  const [viewportWidth, setViewportWidth] = useState(0);
  const contentRef = useRef<HTMLDivElement | null>(null);
  const handoffMinHeightRef = useRef<number>(MIN_COMPOSER_HEIGHT);
  const revealFloorActiveRef = useRef<boolean>(true);
  const lastSentHeightRef = useRef<number>(MIN_COMPOSER_HEIGHT);

  useEffect(() => {
    const syncViewport = () => setViewportWidth(window.innerWidth);
    syncViewport();
    window.addEventListener("resize", syncViewport);
    return () => window.removeEventListener("resize", syncViewport);
  }, []);

  // Transparent page backdrop so ONLY the native raised Composer pills & box
  // float over the user's desktop with zero outer frame.
  useEffect(() => {
    const prevHtmlBg = document.documentElement.style.background;
    const prevBodyBg = document.body.style.background;
    document.documentElement.style.background = "transparent";
    document.body.style.background = "transparent";
    return () => {
      document.documentElement.style.background = prevHtmlBg;
      document.body.style.background = prevBodyBg;
    };
  }, []);

  // The desktop sends reveal and collapse only once the editor reaches
  // its destination. Keep the editor at its current size during travel.
  // Outside Electron (browser / Playwright preview), reveal immediately.
  useEffect(() => {
    const lc = desktopBridge()?.liveControl;
    if (!lc?.onFloatingRevealed) {
      revealFloorActiveRef.current = false;
      useLiveControlStore.getState().setFloatingRevealed(true);
      return;
    }
    let settleTimer: ReturnType<typeof setTimeout> | undefined;
    // Update the layout variable without re-rendering the editor for
    // each width sample after arrival.
    const offWidth = lc.onComposerWidth?.((width) => {
      contentRef.current?.style.setProperty("--live-composer-width", `${width}px`);
    });
    const offRevealed = lc.onFloatingRevealed(() => {
      useLiveControlStore.getState().setFloatingRevealed(true);
      if (settleTimer) clearTimeout(settleTimer);
      settleTimer = setTimeout(() => {
        settleTimer = undefined;
        revealFloorActiveRef.current = false;
      }, STRIP_REVEAL_SETTLE_MS);
    });
    const offReturning = lc.onFloatingReturning?.(beginFloatingReturn);
    const offExiting = lc.onFloatingExiting?.(() => {
      if (settleTimer) {
        clearTimeout(settleTimer);
        settleTimer = undefined;
      }
      revealFloorActiveRef.current = true;
      useLiveControlStore.getState().setFloatingRevealed(false);
    });
    return () => {
      if (settleTimer) clearTimeout(settleTimer);
      offWidth?.();
      offRevealed();
      offReturning?.();
      offExiting?.();
    };
  }, []);

  // Keep the main process continuously synced with any draft text edits so even
  // an OS-initiated close (Cmd+W) returns the latest draft to the main window.
  useEffect(() => {
    const syncDraft = desktopBridge()?.liveControl?.syncDraft;
    if (!syncDraft) return;
    let lastDraft = useSessionStore.getState().composerDrafts[sid] ?? "";
    return useSessionStore.subscribe((state) => {
      const next = state.composerDrafts[sid] ?? "";
      if (next !== lastDraft) {
        lastDraft = next;
        syncDraft({ draftKey: sid, draftText: next });
      }
    });
  }, [sid]);

  // Seed handoff state (draft text, pending project, composer settings, minHeight),
  // hydrate auth + session settings + applications + live-control session, wait
  // 2x rAF for Chromium to composite the fully-hydrated Composer, and ONLY THEN
  // signal `live-control:floating-ready` so main can perform a 0-blink handoff.
  useEffect(() => {
    let cancelled = false;
    let paintFrame = 0;
    const lc = desktopBridge()?.liveControl;
    let latestDraft: string | undefined;

    // The initial frames can be drawn while the native window is hidden.
    // Recheck after show so a cold renderer never replaces the original
    // with an empty frame. Both checks include edits made during startup.
    const confirmEditor = (paintId?: number) => {
      if (paintFrame) cancelAnimationFrame(paintFrame);
      let previousBox: HTMLElement | undefined;
      let previousDraft: string | undefined;
      const check = () => {
        if (cancelled) return;
        const box = contentRef.current?.querySelector<HTMLElement>("[data-composer-box]");
        // layout-read: confirm that the editor is painted before the native window covers the main one.
        const rect = box?.getBoundingClientRect();
        const visible = (paintId === undefined || document.visibilityState !== "hidden")
          && box && rect && rect.width > 0 && rect.height > 0
          && box.checkVisibility({ checkOpacity: true, checkVisibilityCSS: true });
        if (visible && previousBox === box && previousDraft === latestDraft) {
          paintFrame = 0;
          if (paintId === undefined) lc?.floatingReady?.();
          else lc?.composerPainted?.(paintId);
          return;
        }
        previousBox = visible ? box : undefined;
        previousDraft = latestDraft;
        paintFrame = requestAnimationFrame(check);
      };
      paintFrame = requestAnimationFrame(check);
    };
    const offShown = lc?.onFloatingShown?.(confirmEditor);
    const offDraft = lc?.onHandoffDraft?.(({ draftKey, draftText }) => {
      if (draftKey !== sid) return;
      latestDraft = draftText;
      useSessionStore.getState().setComposerInputFor(sid, draftText);
    });

    void (async () => {
      const handoff = await lc?.getHandoff?.().catch(() => null);
      if (cancelled) return;

      setTargetWidth(handoff?.targetWidth);
      if (handoff?.minHeight && Number.isFinite(handoff.minHeight)) {
        const floor = Math.max(MIN_COMPOSER_HEIGHT, Math.round(handoff.minHeight));
        handoffMinHeightRef.current = floor;
        lastSentHeightRef.current = floor;
      }

      useSessionStore.setState((prev) => ({
        currentSessionId: sessionId || null,
        activeChatKey: sid,
        ...(handoff?.pendingProjectId
          ? {
              pendingProjectsByChat: {
                ...prev.pendingProjectsByChat,
                [sid]: handoff.pendingProjectId,
              },
            }
          : {}),
      }));
      if (handoff?.composerSettings && typeof handoff.composerSettings === "object") {
        useSessionStore.getState().setComposerSettings(
          handoff.composerSettings as Parameters<ReturnType<typeof useSessionStore.getState>["setComposerSettings"]>[0],
          sid,
        );
      }
      if (latestDraft === undefined && typeof handoff?.draftText === "string") {
        useSessionStore.getState().setComposerInputFor(sid, handoff.draftText);
      }

      // It waits for the sign-in itself. Until then what is typed is already for Live Control, not a message to the chat.
      // The bar comes up without waiting for it: a session takes a second or two, and the strip shows that it connects.
      void useLiveControlStore.getState().start(sessionId || undefined, { inFloatingSurface: true });
      await waitForOwnerAuthBootstrap();
      if (cancelled) return;

      const hydrateAll = Promise.allSettled([
        refreshApplications(),
        sessionId ? loadSessionAgentSettings(sessionId) : Promise.resolve(),
        loadAgentSettings(),
      ]);
      await Promise.race([
        hydrateAll,
        new Promise<void>((resolve) => setTimeout(resolve, HYDRATE_READY_TIMEOUT_MS)),
      ]);
      if (cancelled) return;

      if (!lc?.floatingReady) return;
      confirmEditor();
    })();

    return () => {
      cancelled = true;
      offDraft?.();
      offShown?.();
      if (paintFrame) cancelAnimationFrame(paintFrame);
    };
  }, [sessionId, sid]);

  // Dynamically size the transparent Electron window to fit the Composer plus
  // any open dropdown menu/popover above it (anchored at bottom).
  // Coalesces all measurements into rAF, ignores tooltips, deduplicates IPCs,
  // floors at the pre-allocated handoff headroom (0 resizes during strip glide),
  // and debounces shrinks so Radix close animations never flash or clip.
  useEffect(() => {
    const el = contentRef.current;
    const resizeBar = desktopBridge()?.liveControl?.resizeBar;
    if (!el || !resizeBar) return;

    let rafId = 0;
    let shrinkTimer: ReturnType<typeof setTimeout> | undefined;

    const commitHeight = (nextHeight: number) => {
      if (Math.abs(nextHeight - lastSentHeightRef.current) < 2) return;
      lastSentHeightRef.current = nextHeight;
      resizeBar(nextHeight);
    };

    const currentFloor = () =>
      revealFloorActiveRef.current ? handoffMinHeightRef.current : MIN_COMPOSER_HEIGHT;

    const measure = () => {
      rafId = 0;
      const floor = currentFloor();
      const popup = inspectInteractivePopups();
      const targetHeight = computeLiveComposerTargetHeight({
        floor,
        measuredContentHeight: el.getBoundingClientRect().height,
        popupOpen: popup.open,
        measuredPopupHeight: popup.maxHeight,
      });

      if (targetHeight >= lastSentHeightRef.current) {
        if (shrinkTimer) {
          clearTimeout(shrinkTimer);
          shrinkTimer = undefined;
        }
        commitHeight(targetHeight);
        return;
      }

      // Defer shrinking so closing menus finish animating and switching
      // directly from one menu to another causes zero window height thrash.
      if (shrinkTimer) clearTimeout(shrinkTimer);
      shrinkTimer = setTimeout(() => {
        shrinkTimer = undefined;
        const settledFloor = currentFloor();
        const settledPopup = inspectInteractivePopups();
        commitHeight(computeLiveComposerTargetHeight({
          floor: settledFloor,
          measuredContentHeight: el.getBoundingClientRect().height,
          popupOpen: settledPopup.open,
          measuredPopupHeight: settledPopup.maxHeight,
        }));
      }, SHRINK_DEBOUNCE_MS);
    };

    const scheduleMeasure = () => {
      if (!rafId) rafId = requestAnimationFrame(measure);
    };

    scheduleMeasure();
    const ro = new ResizeObserver(scheduleMeasure);
    ro.observe(el);
    // Radix Portals mount directly under document.body — observe ONLY direct
    // children (subtree: false) so typing, icon hovers, and SSE updates cost 0.
    const bodyMo = new MutationObserver(scheduleMeasure);
    bodyMo.observe(document.body, { childList: true, subtree: false });
    // Also catch inline effort-card expand/collapse inside the composer.
    const effortMo = new MutationObserver(scheduleMeasure);
    effortMo.observe(el, { attributes: true, subtree: true, attributeFilter: ["data-effort-expanded"] });

    return () => {
      if (rafId) cancelAnimationFrame(rafId);
      if (shrinkTimer) clearTimeout(shrinkTimer);
      ro.disconnect();
      bodyMo.disconnect();
      effortMo.disconnect();
    };
  }, []);

  const clampedWidth = clampLiveComposerBoxWidth(revealed && targetWidth ? targetWidth : exactBoxWidth, viewportWidth);

  return (
    <div className={styles.stage} data-floating-live-composer="">
      <div
        ref={contentRef}
        className="max-w-full"
        style={{ width: `var(--live-composer-width, ${clampedWidth ? clampedWidth + "px" : "100%"})` }}
      >
        <SessionScopeProvider sid={sid}>
          <Composer sessionId={sessionId || undefined} />
        </SessionScopeProvider>
      </div>
    </div>
  );
}

export default function FloatingLiveComposerPage() {
  return (
    <Suspense fallback={null}>
      <FloatingLiveComposer />
    </Suspense>
  );
}
