"use client";

import { QueryClientProvider } from "@tanstack/react-query";
import { useEffect, useState, type ReactNode } from "react";
import { createAppQueryClient, followQueryTopics, setQueryClient } from "@/lib/query-client";
import { waitForOwnerAuthBootstrap } from "@/lib/net/auth/owner-auth-bootstrap";
import { OwnerAuthBoundary } from "@/lib/net/auth/owner-auth-boundary";
import { ConfirmDialogHost } from "@/components/ui/confirm-dialog";
import { registerServiceWorker } from "@/lib/push/web-push";
import { startFrameWatch } from "@/lib/performance/frame-watch";
import { startKeybindings } from "@/lib/keybindings/store";

function FrameWatchHost() {
  // Long frames go to the Worker's local performance log once signed in;
  // nothing is shown (lib/performance/frame-watch.ts).
  useEffect(() => {
    let stop: (() => void) | null = null;
    let active = true;
    void waitForOwnerAuthBootstrap().then(() => {
      if (active) stop = startFrameWatch();
    }, () => {});
    return () => {
      active = false;
      stop?.();
    };
  }, []);
  return null;
}

export function Providers({ children }: { children: ReactNode }) {
  const [client] = useState(() => {
    const c = createAppQueryClient();
    // Publish for non-React callers (use-ws invalidates query caches on
    // server pushes, e.g. agent_settings_changed -> models-enabled).
    setQueryClient(c);
    return c;
  });
  // Cached answers stay fresh until the Worker says what they read changed.
  useEffect(() => followQueryTopics(client), [client]);
  // The person's keyboard shortcuts (keybindings.json), followed as it changes.
  useEffect(() => startKeybindings(), []);
  // Web Push: a tapped notice opens its conversation in this window.
  useEffect(() => registerServiceWorker((path) => {
    const id = path.startsWith("/s/") ? path.slice(3) : "";
    if (id) void import("@/lib/tabs/navigation/open-session").then(({ openSession }) => openSession(id));
  }), []);
  return (
    <OwnerAuthBoundary>
      <FrameWatchHost />
      <QueryClientProvider client={client}>
        {children}
        <ConfirmDialogHost />
      </QueryClientProvider>
    </OwnerAuthBoundary>
  );
}
