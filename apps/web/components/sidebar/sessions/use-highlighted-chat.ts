"use client";

import { useState, useSyncExternalStore } from "react";
import { useSessionStore } from "@/lib/session-store";

/** The row a click lights before its chat opens. Earlier picks may still
 *  arrive, but only an unrelated navigation can supersede the latest pick.
 *  The store confirming that pick retires it without changing the snapshot. */
function createHighlight() {
  const earlier = new Set<string | null>();
  let picked: string | null = null;
  let notify: (() => void) | undefined;
  const read = () => picked ?? useSessionStore.getState().currentSessionId;
  const follow = (id: string | null) => {
    if (earlier.has(id)) return;
    earlier.clear();
    picked = null;
  };
  const subscribe = (listener: () => void) => {
    notify = listener;
    follow(useSessionStore.getState().currentSessionId);
    const stop = useSessionStore.subscribe((state, before) => {
      if (state.currentSessionId === before.currentSessionId) return;
      follow(state.currentSessionId);
      listener();
    });
    return () => { stop(); notify = undefined; };
  };
  const pick = (id: string) => {
    const current = read();
    if (current === id) return;
    earlier.add(current);
    earlier.delete(id);
    picked = id;
    follow(useSessionStore.getState().currentSessionId);
    notify?.();
  };
  return { read, subscribe, pick };
}

export function useHighlightedChat() {
  const [highlight] = useState(createHighlight);
  const currentId = useSyncExternalStore(highlight.subscribe, highlight.read, () => null);
  const anchorId = useSessionStore((s) => currentId ?? s.lastSessionId);
  return { currentId, anchorId, pick: highlight.pick };
}
