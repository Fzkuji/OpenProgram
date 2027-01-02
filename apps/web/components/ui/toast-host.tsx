"use client";

/**
 * ToastHost — renders transient toasts fired via `showToast()` (lib/toast).
 *
 * Mounted once (in the app shell) and portalled to <body>, so the bubbles
 * sit under the tab strip. Horizontally they centre over the centre area
 * the user is working in (toast-anchor.ts): read once when a toast shows,
 * then followed with a ResizeObserver only while a toast is visible.
 * Each toast auto-dismisses after its `duration`; the host is
 * `pointer-events:none` so it never blocks clicks underneath.
 */

import { useCallback, useEffect, useRef, useState } from "react";
import { createPortal } from "react-dom";
import { AlertCircle, AlertTriangle, X } from "lucide-react";

import { TOAST_DISMISS_EVENT, TOAST_EVENT, type ToastAction, type ToastDetail, type ToastLink, type ToastTone } from "@/lib/format-utils/toast";
import { useTranslation } from "@/lib/i18n";
import { onViewportMotionSettle, viewportMoving } from "@/lib/tabs/canvas/rail-motion";
import { useCenterTabs } from "@/lib/tabs/center-tabs-store";
import { Button } from "./button";
import { toastAnchor, toastCentreX } from "./toast-anchor";
import styles from "./toast-host.module.css";

interface Item {
  id: number;
  message: string;
  tone: ToastTone;
  link?: ToastLink;
  action?: ToastAction;
  sessionId?: string;
  uniformWidth?: boolean;
  key?: string;
}

interface TimerEntry {
  timer: ReturnType<typeof setTimeout> | null;
  remaining: number;
  startedAt: number;
  duration: number;
  hovered: boolean;
  focused: boolean;
}

const DEFAULT_TOAST_DURATION_MS = 3500;
const RESUME_MIN_MS = 400;

let _seq = 0;

export function ToastHost() {
  const { text } = useTranslation();
  const [items, setItems] = useState<Item[]>([]);
  const [mounted, setMounted] = useState(false);
  const timers = useRef<Record<number, TimerEntry>>({});
  const hostRef = useRef<HTMLDivElement>(null);
  const newest = items.length > 0 ? items[items.length - 1] : null;
  const newestId = newest?.id ?? 0;
  const newestSession = newest?.sessionId;

  useEffect(() => setMounted(true), []);

  const clearTimer = useCallback((id: number) => {
    const entry = timers.current[id];
    if (!entry) return;
    if (entry.timer !== null) clearTimeout(entry.timer);
    delete timers.current[id];
  }, []);

  const dismiss = useCallback((id: number) => {
    clearTimer(id);
    setItems((cur) => cur.filter((x) => x.id !== id));
  }, [clearTimer]);

  const scheduleDismiss = useCallback((id: number, delayMs: number) => {
    const entry = timers.current[id];
    if (!entry) return;
    if (entry.timer !== null) clearTimeout(entry.timer);
    entry.startedAt = Date.now();
    entry.timer = setTimeout(() => {
      delete timers.current[id];
      setItems((cur) => cur.filter((x) => x.id !== id));
    }, Math.max(0, delayMs));
  }, []);

  const setInteraction = useCallback((id: number, kind: "hovered" | "focused", active: boolean) => {
    const entry = timers.current[id];
    if (!entry) return;
    entry[kind] = active;
    if (entry.hovered || entry.focused) {
      if (entry.timer !== null) {
        clearTimeout(entry.timer);
        entry.timer = null;
        entry.remaining = Math.max(0, entry.remaining - (Date.now() - entry.startedAt));
      }
      return;
    }
    if (entry.timer === null) {
      const resumeDelay = Math.max(entry.remaining, Math.min(entry.duration, RESUME_MIN_MS));
      scheduleDismiss(id, resumeDelay);
    }
  }, [scheduleDismiss]);

  useEffect(() => {
    function onToast(e: Event) {
      const d = (e as CustomEvent<ToastDetail>).detail;
      if (!d || !d.message) return;
      const id = ++_seq;
      const duration = d.duration ?? DEFAULT_TOAST_DURATION_MS;
      setItems((cur) => [
        ...cur,
        { id, message: d.message, tone: d.tone ?? "info", link: d.link, action: d.action, sessionId: d.sessionId, uniformWidth: d.uniformWidth, key: d.key },
      ]);
      timers.current[id] = {
        timer: null,
        remaining: duration,
        startedAt: Date.now(),
        duration,
        hovered: false,
        focused: false,
      };
      scheduleDismiss(id, duration);
    }
    function onDismiss(e: Event) {
      const key = (e as CustomEvent<string>).detail;
      setItems((cur) => {
        for (const item of cur) {
          if (item.key === key) clearTimer(item.id);
        }
        return cur.filter((x) => x.key !== key);
      });
    }
    window.addEventListener(TOAST_EVENT, onToast);
    window.addEventListener(TOAST_DISMISS_EVENT, onDismiss);
    const snapshot = timers.current;
    return () => {
      window.removeEventListener(TOAST_EVENT, onToast);
      window.removeEventListener(TOAST_DISMISS_EVENT, onDismiss);
      Object.values(snapshot).forEach((entry) => {
        if (entry.timer !== null) clearTimeout(entry.timer);
      });
    };
  }, [clearTimer, scheduleDismiss]);

  // Centre over the working area: pick the anchor when a toast shows (or
  // a newer one arrives), then follow its size and the host's own while
  // any toast is visible. Runs post-paint in useEffect and defers mid-motion
  // resize reads until viewport motion settles. Nothing runs while no toast shows.
  useEffect(() => {
    const host = hostRef.current;
    if (!host || !newestId) return;
    const anchor = toastAnchor(document, useCenterTabs.getState(), newestSession);
    let lastX: number | null = null;
    let dirty = false;
    const position = () => {
      dirty = false;
      const box = anchor?.isConnected ? anchor.getBoundingClientRect() : null;
      const x = toastCentreX(box, document.documentElement.clientWidth, host.offsetWidth);
      if (x === lastX) return;
      lastX = x;
      host.style.left = `${x}px`;
    };
    const place = () => {
      if (viewportMoving()) {
        dirty = true;
        return;
      }
      position();
    };
    position();
    const observer = new ResizeObserver(place);
    if (anchor) observer.observe(anchor);
    else observer.observe(document.documentElement);
    observer.observe(host);
    const offSettle = onViewportMotionSettle(() => {
      if (dirty) position();
    });
    return () => {
      offSettle();
      observer.disconnect();
    };
  }, [mounted, newestId, newestSession]);

  if (!mounted || items.length === 0) return null;

  return createPortal(
    <div ref={hostRef} className={styles.host} data-toast-host="">
      {items.map((it) => {
        const isError = it.tone === "error";
        return (
          <div
            key={it.id}
            role={isError ? "alert" : "status"}
            aria-live={isError ? "assertive" : "polite"}
            aria-atomic="true"
            data-toast-tone={it.tone}
            data-has-dismiss={isError ? "true" : undefined}
            onMouseEnter={() => setInteraction(it.id, "hovered", true)}
            onMouseLeave={() => setInteraction(it.id, "hovered", false)}
            onFocus={() => setInteraction(it.id, "focused", true)}
            onBlur={(e) => {
              if (!e.currentTarget.contains(e.relatedTarget as Node | null)) {
                setInteraction(it.id, "focused", false);
              }
            }}
            className={
              styles.toast +
              (it.tone === "warn" ? " " + styles.warn : "") +
              (isError ? " " + styles.error : "") +
              (it.uniformWidth ? " w-[520px] justify-between" : "")
            }
          >
            {isError ? (
              <AlertCircle size={14} className={`shrink-0 ${styles.toneIcon}`} aria-hidden="true" />
            ) : it.tone === "warn" ? (
              <AlertTriangle size={14} className={`shrink-0 ${styles.toneIcon}`} aria-hidden="true" />
            ) : null}
            <span className={styles.message}>{it.message}</span>
            {it.link ? (
              // A plain anchor — full nav to the settings route matches the rest of the app.
              <a
                href={it.link.href}
                className={styles.link}
                onClick={() => dismiss(it.id)}
              >
                {it.link.label}
              </a>
            ) : null}
            {it.action ? (
              <button
                type="button"
                className={styles.link}
                onClick={() => { dismiss(it.id); it.action?.run(); }}
              >
                {it.action.label}
              </button>
            ) : null}
            {isError ? (
              <Button
                type="button"
                variant="ghost"
                size="icon-xs"
                className="shrink-0"
                aria-label={text("Dismiss", "关闭")}
                onClick={() => dismiss(it.id)}
              >
                <X size={12} aria-hidden="true" />
              </Button>
            ) : null}
          </div>
        );
      })}
    </div>,
    document.body,
  );
}
