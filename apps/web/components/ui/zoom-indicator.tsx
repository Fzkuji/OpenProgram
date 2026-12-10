"use client";

import { useCallback, useEffect, useRef, useState } from "react";
import { createPortal } from "react-dom";
import { Search, ZoomIn, ZoomOut } from "lucide-react";

import { desktopBridge, type DesktopZoomState } from "@/lib/desktop/bridge/bridge-api";
import { useTranslation } from "@/lib/i18n";

const EXIT_MS = 160;
const HOVER_RESUME_MS = 900;
const CORNER_OFFSET_PX = 16;

interface ZoomHudState {
  factor: number;
  percent: number;
  hiding: boolean;
}

/**
 * Transient bottom-right HUD showing the desktop window's current zoom
 * percentage whenever the user zooms in, out, or resets. Counter-scaled by
 * `1 / factor` so the pill stays a constant physical screen size and offset.
 */
export function ZoomIndicator({ hideDelayMs = 1800 }: { hideDelayMs?: number }) {
  const { text } = useTranslation();
  const [hud, setHud] = useState<ZoomHudState | null>(null);
  const hideTimer = useRef<ReturnType<typeof setTimeout> | null>(null);
  const unmountTimer = useRef<ReturnType<typeof setTimeout> | null>(null);
  const hoveredRef = useRef(false);

  const clearTimers = useCallback(() => {
    if (hideTimer.current !== null) {
      clearTimeout(hideTimer.current);
      hideTimer.current = null;
    }
    if (unmountTimer.current !== null) {
      clearTimeout(unmountTimer.current);
      unmountTimer.current = null;
    }
  }, []);

  const scheduleHide = useCallback(
    (delay: number) => {
      clearTimers();
      hideTimer.current = setTimeout(() => {
        hideTimer.current = null;
        setHud((prev) => (prev ? { ...prev, hiding: true } : null));
        unmountTimer.current = setTimeout(() => {
          unmountTimer.current = null;
          setHud(null);
        }, EXIT_MS);
      }, delay);
    },
    [clearTimers],
  );

  useEffect(() => () => clearTimers(), [clearTimers]);

  useEffect(() => {
    const zoom = desktopBridge()?.zoom;
    if (!zoom) return;
    return zoom.onChanged((next: DesktopZoomState) => {
      if (!next || !Number.isFinite(next.percent)) return;
      const safeFactor =
        Number.isFinite(next.factor) && next.factor > 0
          ? next.factor
          : Math.max(0.25, Math.min(4, next.percent / 100));
      clearTimers();
      setHud({ factor: safeFactor, percent: Math.round(next.percent), hiding: false });
      if (!hoveredRef.current) {
        scheduleHide(hideDelayMs);
      }
    });
  }, [clearTimers, hideDelayMs, scheduleHide]);

  if (!hud || typeof document === "undefined") return null;

  const { factor, percent, hiding } = hud;
  const inv = 1 / factor;
  const Icon = percent > 100 ? ZoomIn : percent < 100 ? ZoomOut : Search;

  return createPortal(
    <div
      data-zoom-indicator-anchor=""
      className="pointer-events-none fixed z-(--z-toast)"
      style={{
        right: `${CORNER_OFFSET_PX / factor}px`,
        bottom: `${CORNER_OFFSET_PX / factor}px`,
      }}
    >
      <div
        role="status"
        aria-live="polite"
        aria-atomic="true"
        data-zoom-indicator=""
        style={{ zoom: inv }}
        onMouseEnter={() => {
          hoveredRef.current = true;
          clearTimers();
          setHud((prev) => (prev ? { ...prev, hiding: false } : null));
        }}
        onMouseLeave={() => {
          hoveredRef.current = false;
          scheduleHide(Math.min(hideDelayMs, HOVER_RESUME_MS));
        }}
        className={
          "flex items-center gap-[8px]" +
          " rounded-lg bg-popover px-[10px] py-[6px] ring-1 ring-(--popover-ring)" +
          " shadow-(--popover-shadow) select-none" +
          " transition-[opacity,transform] duration-150 ease-out motion-reduce:transition-none" +
          (hiding
            ? " pointer-events-none opacity-0 translate-y-[4px]"
            : " pointer-events-auto opacity-100 translate-y-0")
        }
      >
        <Icon size={14} className="shrink-0 text-text-muted" aria-hidden="true" />
        <span className="min-w-[38px] text-center text-fs-sm font-medium text-text-bright">
          {percent}%
        </span>
        <span className="h-[12px] w-px shrink-0 bg-border" aria-hidden="true" />
        <button
          type="button"
          disabled={percent === 100}
          onClick={() => {
            void desktopBridge()?.zoom?.step("reset");
          }}
          className="inline-flex h-(--ui-control-inline) shrink-0 items-center justify-center rounded-xs px-[6px] text-fs-xs font-medium text-text-secondary transition-colors duration-150 hover:bg-bg-hover hover:text-text-bright disabled:opacity-45 disabled:hover:bg-transparent disabled:hover:text-text-secondary"
        >
          {text("Reset", "重置")}
        </button>
      </div>
    </div>,
    document.body,
  );
}
