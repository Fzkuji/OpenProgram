"use client";

import { useCallback, useEffect, useRef, useState } from "react";
import { createPortal } from "react-dom";
import { Search, ZoomIn, ZoomOut } from "lucide-react";

import { desktopBridge, type DesktopZoomState } from "@/lib/desktop/bridge/bridge-api";
import { useTranslation } from "@/lib/i18n";
import { isMacPlatform } from "@/lib/shortcut-keys";
import { cn } from "@/lib/utils";
import { Button } from "./button";
import { Kbd } from "./kbd";
import { POPOVER_SURFACE } from "./menu/menu-styles";
import { HoverTip } from "./tooltip";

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
  const focusedRef = useRef(false);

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
      if (!hoveredRef.current && !focusedRef.current) {
        scheduleHide(hideDelayMs);
      }
    });
  }, [clearTimers, hideDelayMs, scheduleHide]);

  if (!hud || typeof document === "undefined") return null;

  const { factor, percent, hiding } = hud;
  const inv = 1 / factor;
  const Icon = percent > 100 ? ZoomIn : percent < 100 ? ZoomOut : Search;
  const resetShortcut = isMacPlatform() ? "⌘0" : "Ctrl+0";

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
          if (!focusedRef.current) {
            scheduleHide(Math.min(hideDelayMs, HOVER_RESUME_MS));
          }
        }}
        onFocus={() => {
          focusedRef.current = true;
          clearTimers();
          setHud((prev) => (prev ? { ...prev, hiding: false } : null));
        }}
        onBlur={(event) => {
          if (!event.currentTarget.contains(event.relatedTarget as Node | null)) {
            focusedRef.current = false;
            if (!hoveredRef.current) {
              scheduleHide(Math.min(hideDelayMs, HOVER_RESUME_MS));
            }
          }
        }}
        className={cn(
          // Concentric: 4px inset (p-1) around the 24px rounded-md (8px) Reset button -> 12px (rounded-xl).
          "flex items-center gap-2 rounded-xl p-1 pl-2.5 select-none",
          POPOVER_SURFACE,
          "transition-[opacity,transform] duration-(--motion-medium) ease-out motion-reduce:transition-none",
          hiding
            ? "pointer-events-none translate-y-1 opacity-0"
            : "pointer-events-auto translate-y-0 opacity-100",
        )}
      >
        <Icon size={14} className="shrink-0 text-text-muted" aria-hidden="true" />
        <span className="min-w-10 text-center text-fs-sm font-medium text-text-bright">
          {percent}%
        </span>
        <span className="h-3 w-px shrink-0 bg-border" aria-hidden="true" />
        <HoverTip
          disabled={percent === 100}
          label={(
            <span className="inline-flex items-center gap-1.5">
              <span>{text("Reset zoom", "重置缩放")}</span>
              <Kbd className="bg-[color-mix(in_srgb,var(--text-on-tooltip)_20%,transparent)] text-[var(--text-on-tooltip)]">
                {resetShortcut}
              </Kbd>
            </span>
          )}
        >
          <Button
            type="button"
            variant="ghost"
            size="xs"
            disabled={percent === 100}
            onClick={() => {
              void desktopBridge()?.zoom?.step("reset");
            }}
          >
            {text("Reset", "重置")}
          </Button>
        </HoverTip>
      </div>
    </div>,
    document.body,
  );
}
