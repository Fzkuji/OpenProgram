"use client";

import { useEffect, useState } from "react";
import { RefreshCw } from "lucide-react";

import { useTranslation } from "@/lib/i18n";

const OFFLINE_GRACE_MS = 2500;

/**
 * Calm status pill surfaced after the Worker WebSocket stays disconnected past
 * a brief grace window. Initial mount stays hidden (zero extra commits on
 * healthy startup) and allows immediate manual reconnection via
 * `op:ws-reconnect-now`.
 */
export function ConnectionBanner() {
  const { text } = useTranslation();
  const [offline, setOffline] = useState(false);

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
        }, OFFLINE_GRACE_MS);
      }
    };
    window.addEventListener("op:browser-connection", onConnection);
    return () => {
      window.removeEventListener("op:browser-connection", onConnection);
      if (timer) clearTimeout(timer);
    };
  }, []);

  if (!offline) return null;

  return (
    <div
      role="status"
      aria-live="polite"
      style={{
        position: "fixed",
        top: 10,
        left: "50%",
        transform: "translateX(-50%)",
        zIndex: 1200,
        display: "inline-flex",
        alignItems: "center",
        gap: 8,
        padding: "6px 12px",
        borderRadius: "var(--radius-full)",
        background: "var(--bg-surface, var(--surface))",
        border: "1px solid var(--border)",
        color: "var(--text-primary)",
        boxShadow: "var(--shadow-popover)",
        fontSize: "var(--fs-xs)",
        lineHeight: 1.2,
        whiteSpace: "nowrap",
      }}
    >
      <span
        aria-hidden="true"
        style={{
          width: 7,
          height: 7,
          borderRadius: "var(--radius-full)",
          background: "var(--accent-yellow)",
          flex: "0 0 auto",
        }}
      />
      <span>
        {text(
          "Disconnected from Worker — reconnecting…",
          "与后端服务断开连接，正在重连…",
        )}
      </span>
      <button
        type="button"
        onClick={() => window.dispatchEvent(new CustomEvent("op:ws-reconnect-now"))}
        style={{
          display: "inline-flex",
          alignItems: "center",
          gap: 4,
          padding: "2px 8px",
          borderRadius: "var(--radius-full)",
          border: "1px solid var(--border)",
          background: "transparent",
          color: "var(--text-primary)",
          fontSize: "inherit",
          cursor: "pointer",
        }}
      >
        <RefreshCw size={12} aria-hidden="true" />
        <span>{text("Retry", "立即重连")}</span>
      </button>
    </div>
  );
}
