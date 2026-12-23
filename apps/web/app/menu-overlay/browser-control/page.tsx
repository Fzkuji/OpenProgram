"use client";

import { Suspense, useCallback, useEffect, useRef, useState } from "react";
import { ChevronDown, CircleHelp, Clock3, Eye, Pause, Play, X } from "lucide-react";

import { CursorClickIcon } from "@/components/animated-icons";
import { Button } from "@/components/ui/button";
import { POPOVER_SURFACE } from "@/components/ui/menu/menu-styles";
import type { DesktopBrowserControlOverlay } from "@/lib/desktop/desktop-bridge-types";
import { useTranslation } from "@/lib/i18n";
import { isThemeId } from "@/lib/prefs/appearance/theme-pref";
import { cn } from "@/lib/utils";
import { themeModeForId } from "../_lib/theme-mode";

type OverlayUpdate = DesktopBrowserControlOverlay & { collapsed?: boolean };

interface OverlayBridge {
  ready(): void;
  event(payload: Record<string, unknown>): void;
  onUpdate(cb: (payload: OverlayUpdate | null) => void): () => void;
}

const THRESH = 6;
const EXPANDED_DEFAULT_WIDTH = 280;
const EXPANDED_DEFAULT_HEIGHT = 40;
const COLLAPSED_SIZE = 36;

function overlayBridge(): OverlayBridge | null {
  const api = (
    window as unknown as {
      openprogramDesktop?: { browserControlOverlay?: OverlayBridge };
    }
  ).openprogramDesktop?.browserControlOverlay;
  return api ?? null;
}

type TextFn = (en: string, zh: string) => string;

function BrowserControlOverlayCore({ text }: { text: TextFn }) {
  const [payload, setPayload] = useState<OverlayUpdate | null>(null);
  const [dismissedNotice, setDismissedNotice] = useState<string | null>(null);
  const rootRef = useRef<HTMLDivElement>(null);
  const lastLayout = useRef<string | null>(null);
  const drag = useRef<{
    id: number;
    startX: number;
    startY: number;
    lastX: number;
    lastY: number;
    moved: boolean;
  } | null>(null);

  useEffect(() => {
    document.documentElement.style.background = "transparent";
    document.body.style.background = "transparent";
    const api = overlayBridge();
    if (!api) return;
    const stop = api.onUpdate((next) => {
      setPayload(next);
      if (!next || !next.notice) {
        setDismissedNotice(null);
      } else {
        setDismissedNotice((prev) => (prev && prev !== next.notice ? null : prev));
      }
    });
    api.ready();
    return stop;
  }, []);

  useEffect(() => {
    const theme = payload?.theme;
    if (isThemeId(theme)) {
      document.documentElement.dataset.theme = theme;
      document.documentElement.dataset.themeMode = themeModeForId(theme);
    }
  }, [payload?.theme]);

  const sendLayout = useCallback((collapsed: boolean, width: number, height: number) => {
    const key = `${collapsed}:${Math.round(width)}:${Math.round(height)}`;
    if (lastLayout.current === key) return;
    lastLayout.current = key;
    overlayBridge()?.event({
      type: "layout",
      collapsed,
      width: Math.max(1, width),
      height: Math.max(1, height),
    });
  }, []);

  const noticeOpen = Boolean(payload?.notice && payload.notice !== dismissedNotice);

  useEffect(() => {
    const node = rootRef.current;
    if (!payload || !node) return;
    const collapsedNow = payload.collapsed !== false;
    const report = () => {
      const box = node.getBoundingClientRect();
      const width = collapsedNow ? box.width : Math.max(box.width, node.scrollWidth || 0);
      sendLayout(collapsedNow, width, box.height);
    };
    report();
    if (typeof ResizeObserver === "undefined") return;
    const observer = new ResizeObserver(report);
    observer.observe(node);
    return () => observer.disconnect();
  }, [payload, noticeOpen, sendLayout]);

  const collapsed = payload ? payload.collapsed !== false : true;
  const resourceId = payload?.resourceId;
  const generation = payload?.generation;

  const fold = useCallback(() => {
    if (!resourceId) return;
    lastLayout.current = null;
    overlayBridge()?.event({
      id: resourceId,
      generation,
      type: "layout",
      collapsed: true,
      width: COLLAPSED_SIZE,
      height: COLLAPSED_SIZE,
    });
  }, [generation, resourceId]);

  useEffect(() => {
    if (!payload || collapsed) return;
    const onKeyDown = (event: KeyboardEvent) => {
      if (event.key === "Escape") {
        event.preventDefault();
        fold();
      }
    };
    window.addEventListener("keydown", onKeyDown);
    return () => window.removeEventListener("keydown", onKeyDown);
  }, [collapsed, fold, payload]);

  if (!payload) return null;

  const send = (extra: Record<string, unknown>) => {
    overlayBridge()?.event({
      id: payload.resourceId,
      generation: payload.generation,
      ...extra,
    });
  };

  const expand = () => {
    lastLayout.current = null;
    send({
      type: "layout",
      collapsed: false,
      width: EXPANDED_DEFAULT_WIDTH,
      height: EXPANDED_DEFAULT_HEIGHT,
    });
  };

  const onPointerDown = (event: React.PointerEvent<HTMLDivElement>) => {
    if (event.button !== 0) return;
    if ((event.target as HTMLElement).closest("button")) return;
    drag.current = {
      id: event.pointerId,
      startX: event.screenX,
      startY: event.screenY,
      lastX: event.screenX,
      lastY: event.screenY,
      moved: false,
    };
    try { event.currentTarget.setPointerCapture(event.pointerId); } catch { /* jsdom */ }
  };

  const onPointerMove = (event: React.PointerEvent<HTMLDivElement>) => {
    const current = drag.current;
    if (!current || current.id !== event.pointerId) return;
    const dx = event.screenX - current.lastX;
    const dy = event.screenY - current.lastY;
    if (!current.moved) {
      if (Math.hypot(event.screenX - current.startX, event.screenY - current.startY) < THRESH) return;
      current.moved = true;
    }
    current.lastX = event.screenX;
    current.lastY = event.screenY;
    send({ type: "move", dx, dy });
  };

  const onPointerUp = (event: React.PointerEvent<HTMLDivElement>) => {
    const current = drag.current;
    if (!current || current.id !== event.pointerId) return;
    drag.current = null;
    try { event.currentTarget.releasePointerCapture(event.pointerId); } catch { /* jsdom */ }
    if (current.moved || event.type === "pointercancel") return;
    // Clicking the collapsed chip expands it. Clicking status/notice text in the
    // expanded bar must never accidentally collapse it; use the Fold button or Escape.
    if (collapsed) expand();
  };

  const expandLabel = payload.expandLabel || text("Show controls", "展开控制栏");
  const dragLabel = payload.dragLabel || text("Drag to move. Click to expand.", "拖动可移动，点击展开。");
  const dismissLabel = payload.dismissLabel || text("Dismiss", "关闭提示");
  const foldLabel = payload.foldLabel || text("Fold", "收起");

  if (collapsed) {
    return (
      <div
        ref={rootRef}
        data-browser-control="float"
        data-collapsed="true"
        role="button"
        tabIndex={0}
        aria-label={expandLabel}
        title={dragLabel}
        className={cn(
          POPOVER_SURFACE,
          "box-border grid cursor-pointer select-none place-items-center rounded-xl text-text-bright ring-1 ring-inset ring-(--border-light) hover:bg-muted/40 focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring",
        )}
        style={{
          width: COLLAPSED_SIZE,
          height: COLLAPSED_SIZE,
          touchAction: "none",
        }}
        onPointerDown={onPointerDown}
        onPointerMove={onPointerMove}
        onPointerUp={onPointerUp}
        onPointerCancel={onPointerUp}
        onKeyDown={(event) => {
          if (event.key === "Enter" || event.key === " ") {
            event.preventDefault();
            expand();
          }
        }}
      >
        <CursorClickIcon size={20} play="hover" />
      </div>
    );
  }

  const takeoverDisabled = payload.controlState === "paused" || payload.controlState === "waiting"
    ? payload.resumeDisabled
    : payload.pauseDisabled;

  return (
    <div
      ref={rootRef}
      data-browser-control="float"
      data-collapsed="false"
      role="group"
      aria-label={expandLabel}
      // Concentric outer/inner corners: rounded-xl (12px) = p-1 (4px) + rounded-md (8px) icon-sm buttons.
      className={cn(
        POPOVER_SURFACE,
        "box-border flex-nowrap items-center gap-1.5 overflow-hidden rounded-xl p-1 pl-2.5 text-fs-xs text-text-primary ring-1 ring-inset ring-(--border-light) select-none cursor-grab active:cursor-grabbing",
      )}
      style={{
        display: "inline-flex",
        width: "max-content",
        maxWidth: "100%",
        touchAction: "none",
      }}
      onPointerDown={onPointerDown}
      onPointerMove={onPointerMove}
      onPointerUp={onPointerUp}
      onPointerCancel={onPointerUp}
    >
      <span
        data-browser-control-status=""
        className="min-w-0 max-w-[140px] truncate font-medium text-text-bright"
        data-tip={payload.status}
      >
        {payload.status}
      </span>
      {noticeOpen && payload.notice ? (
        <>
          <span className="h-3.5 w-px shrink-0 bg-(--border-light)" aria-hidden="true" />
          <span
            role="status"
            data-browser-control-notice=""
            className="flex min-w-0 max-w-[200px] items-center gap-1 text-fs-xs text-text-secondary"
          >
            <span className="min-w-0 truncate" data-tip={payload.notice}>
              {payload.notice}
            </span>
            <Button
              type="button"
              variant="ghost"
              size="icon-sm"
              className="shrink-0 text-text-muted hover:text-text-bright"
              aria-label={dismissLabel}
              title={dismissLabel}
              onClick={() => setDismissedNotice(payload.notice ?? null)}
            >
              <X size={14} aria-hidden="true" />
            </Button>
          </span>
        </>
      ) : null}
      <div className="flex shrink-0 items-center gap-0.5">
        <Button
          type="button"
          variant="ghost"
          size="icon-sm"
          className="shrink-0 text-text-secondary hover:text-text-bright aria-pressed:bg-primary/15 aria-pressed:text-primary"
          aria-pressed={payload.showActions}
          aria-label={payload.showLabel}
          title={payload.showLabel}
          onClick={() => send({ type: "toggle-show" })}
        >
          <Eye size={14} aria-hidden="true" />
        </Button>
        <Button
          type="button"
          variant="ghost"
          size="icon-sm"
          className="shrink-0 text-text-secondary hover:text-text-bright"
          aria-label={payload.historyLabel}
          title={payload.historyLabel}
          onClick={() => send({ type: "history" })}
        >
          <Clock3 size={14} aria-hidden="true" />
        </Button>
        {payload.showTakeover ? (
          <Button
            type="button"
            variant="ghost"
            size="icon-sm"
            className="shrink-0 text-text-secondary hover:text-text-bright"
            disabled={takeoverDisabled}
            aria-label={payload.pauseLabel}
            title={payload.pauseLabel}
            onClick={() => send({
              type: payload.controlState === "waiting"
                ? "reveal"
                : payload.controlState === "paused" ? "resume" : "pause",
            })}
          >
            {payload.controlState === "waiting" ? <CircleHelp size={14} aria-hidden="true" />
              : payload.controlState === "paused" ? <Play size={14} aria-hidden="true" /> : <Pause size={14} aria-hidden="true" />}
          </Button>
        ) : null}
        <Button
          type="button"
          variant="ghost"
          size="icon-sm"
          className="shrink-0 text-text-secondary hover:text-text-bright"
          aria-label={foldLabel}
          title={foldLabel}
          onClick={fold}
        >
          <ChevronDown size={14} aria-hidden="true" />
        </Button>
      </div>
    </div>
  );
}

function LocalizedBrowserControlOverlay() {
  const { text } = useTranslation();
  return <BrowserControlOverlayCore text={text} />;
}

const fallbackText: TextFn = (en) => en;

function BrowserControlOverlayPage() {
  if (typeof localStorage === "undefined") {
    return <BrowserControlOverlayCore text={fallbackText} />;
  }
  return <LocalizedBrowserControlOverlay />;
}

export default function Page() {
  return (
    <Suspense>
      <BrowserControlOverlayPage />
    </Suspense>
  );
}
