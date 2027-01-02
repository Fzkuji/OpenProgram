"use client";

import { useEffect, useRef, useState } from "react";
import { createPortal } from "react-dom";
import { RefreshCw } from "lucide-react";

import { useTranslation } from "@/lib/i18n";
import { onViewportMotionSettle, viewportMoving } from "@/lib/tabs/canvas/rail-motion";
import { Button } from "./button";
import { toastCentreX } from "./toast-anchor";
import styles from "./connection-banner.module.css";

const OFFLINE_GRACE_MS = 2500;
const BANNER_TOAST_GAP_PX = 8;
const CONNECTION_BANNER_OFFSET_VAR = "--connection-banner-offset";

function visibleCenterColumn(doc: Document): HTMLElement | null {
  if (doc.documentElement.hasAttribute("data-canvas-fullscreen")) return null;
  for (const el of doc.querySelectorAll<HTMLElement>(".center-col")) {
    const box = el.getBoundingClientRect();
    if (box.width > 0 && box.height > 0) return el;
  }
  return null;
}

/**
 * Calm status pill surfaced after the Worker WebSocket stays disconnected past
 * a brief grace window. Initial mount stays hidden (zero extra commits on
 * healthy startup) and allows immediate manual reconnection via
 * `op:ws-reconnect-now`.
 */
export function ConnectionBanner({ graceMs = OFFLINE_GRACE_MS }: { graceMs?: number } = {}) {
  const { text } = useTranslation();
  const [offline, setOffline] = useState(false);
  const hostRef = useRef<HTMLDivElement>(null);

  useEffect(() => {
    let timer: ReturnType<typeof setTimeout> | null = null;
    const onConnection = (event: Event) => {
      const connected = (event as CustomEvent<{ connected?: boolean }>).detail?.connected;
      if (connected === true) {
        if (timer) {
          clearTimeout(timer);
          timer = null;
        }
        setOffline(false);
        return;
      }
      if (connected === false && !timer) {
        timer = setTimeout(() => {
          timer = null;
          setOffline(true);
        }, graceMs);
      }
    };
    window.addEventListener("op:browser-connection", onConnection);
    return () => {
      window.removeEventListener("op:browser-connection", onConnection);
      if (timer) clearTimeout(timer);
    };
  }, [graceMs]);

  useEffect(() => {
    if (!offline) {
      document.documentElement.style.removeProperty(CONNECTION_BANNER_OFFSET_VAR);
      return;
    }
    const host = hostRef.current;
    if (!host) return;
    const anchor = visibleCenterColumn(document);
    let lastLeft: number | null = null;
    let lastOffset = "";
    let dirty = false;
    const position = () => {
      dirty = false;
      const viewportWidth = document.documentElement.clientWidth || window.innerWidth;
      const currentAnchor = viewportWidth
        ? (anchor?.isConnected ? anchor : visibleCenterColumn(document))
        : null;
      const box = currentAnchor?.isConnected ? currentAnchor.getBoundingClientRect() : null;
      // Batch all reads before writing host.style.left or :root CSS variables
      // so ResizeObserver callbacks never trigger a write-then-read forced layout.
      const hostRect = host.getBoundingClientRect();
      const bubbleWidth = hostRect.width || host.offsetWidth || 0;
      const height = Math.ceil(hostRect.height || host.offsetHeight || 0);
      if (viewportWidth) {
        const x = toastCentreX(box, viewportWidth, bubbleWidth);
        if (x !== lastLeft) {
          lastLeft = x;
          host.style.left = `${x}px`;
        }
      }
      const nextOffset = height > 0 ? `${height + BANNER_TOAST_GAP_PX}px` : "";
      if (nextOffset !== lastOffset) {
        lastOffset = nextOffset;
        if (nextOffset) {
          document.documentElement.style.setProperty(CONNECTION_BANNER_OFFSET_VAR, nextOffset);
        } else {
          document.documentElement.style.removeProperty(CONNECTION_BANNER_OFFSET_VAR);
        }
      }
    };
    const place = () => {
      if (viewportMoving()) {
        dirty = true;
        return;
      }
      position();
    };
    position();
    const offSettle = onViewportMotionSettle(() => {
      if (dirty) position();
    });
    const observer = typeof ResizeObserver !== "undefined" ? new ResizeObserver(place) : null;
    if (observer) {
      if (anchor) observer.observe(anchor);
      else observer.observe(document.documentElement);
      observer.observe(host);
    }
    window.addEventListener("resize", place, { passive: true });
    return () => {
      offSettle();
      observer?.disconnect();
      window.removeEventListener("resize", place);
      document.documentElement.style.removeProperty(CONNECTION_BANNER_OFFSET_VAR);
    };
  }, [offline]);

  if (!offline || typeof document === "undefined") return null;

  return createPortal(
    <div ref={hostRef} className={styles.host}>
      <div
        role="status"
        aria-live="polite"
        data-connection-banner=""
        className={styles.banner}
      >
        <span aria-hidden="true" className={styles.dot} />
        <span className={styles.label}>
          {text(
            "Disconnected from Worker — reconnecting…",
            "与后端服务断开连接，正在重连…",
          )}
        </span>
        <Button
          type="button"
          variant="elevated"
          size="xs"
          onClick={() => window.dispatchEvent(new CustomEvent("op:ws-reconnect-now"))}
        >
          <RefreshCw size={12} aria-hidden="true" />
          <span>{text("Retry", "立即重连")}</span>
        </Button>
      </div>
    </div>,
    document.body,
  );
}
