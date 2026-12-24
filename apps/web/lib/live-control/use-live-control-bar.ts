import { useCallback, useEffect, useState } from "react";

import { useDesktopBridge } from "@/lib/desktop/use-desktop-bridge";
import { useApplicationList } from "@/lib/net/application-list";
import { jsonFetch } from "@/lib/net/fetch-client";
import { onStartupReady } from "@/lib/net/startup-ready";
import { useSessionStore } from "@/lib/session-store";
import { liveControlEnabled } from "./live-control-application";
import { useLiveControlStore } from "./live-control-store";

let cachedServerSupport: boolean | null = null;
let supportPromise: Promise<boolean> | null = null;

function probeServerSupport(): Promise<boolean> {
  if (cachedServerSupport !== null) return Promise.resolve(cachedServerSupport);
  if (!supportPromise) {
    supportPromise = jsonFetch<{ supported?: boolean }>("/api/live-control/supported", {
      cache: "no-store",
    })
      .then((res) => {
        // A macOS permission that still has to be granted does not matter here.
        const ok = res?.supported === true;
        cachedServerSupport = ok;
        return ok;
      })
      .catch(() => {
        cachedServerSupport = false;
        return false;
      })
      .finally(() => {
        supportPromise = null;
      });
  }
  return supportPromise;
}

/**
 * Live Control runs directly inside the chat window (no floating HUD window).
 * Available whenever the built-in `live_control` application is enabled on a
 * supported host (the desktop App on macOS or Windows, or a browser on the
 * computer a Worker on one of them runs on).
 */
export function useLiveControlAvailable(): boolean {
  const bridge = useDesktopBridge();
  const { builtin } = useApplicationList();
  const enabled = liveControlEnabled(builtin);
  const desktopSupported = Boolean(bridge?.platform === "darwin" || bridge?.liveControl);
  const [serverSupported, setServerSupported] = useState<boolean>(() => cachedServerSupport === true);
  // It decides a menu's row, which the first screen does not show.
  useEffect(() => {
    if (!enabled || desktopSupported) return;
    let alive = true;
    const cancel = onStartupReady(() => {
      void probeServerSupport().then((ok) => {
        if (alive) setServerSupported(ok);
      });
    });
    return () => {
      alive = false;
      cancel();
    };
  }, [enabled, desktopSupported]);

  return enabled && (desktopSupported || serverSupported);
}

/**
 * Live Control menu toggle bound to the in-chat store.
 * Passes the currently active persisted conversation `sessionId` (ignoring
 * provisional `local_*` drafts) so the backend associates the live session
 * with the active chat.
 */
export function useLiveControlBar(_shown: boolean): { available: boolean; open: boolean; toggle(): void } {
  const available = useLiveControlAvailable();
  const active = useLiveControlStore((s) => s.active);
  const toggle = useCallback(() => {
    const store = useSessionStore.getState();
    const rawId = (store.currentSessionId ?? "").trim();
    const sessionId = rawId && !rawId.startsWith("local_") ? rawId : undefined;
    void useLiveControlStore.getState().toggle(sessionId);
  }, []);
  return { available, open: active, toggle };
}
