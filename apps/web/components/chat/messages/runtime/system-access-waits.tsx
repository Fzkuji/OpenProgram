"use client";

import { useEffect, useRef, useState } from "react";
import { SystemAccessRecovery } from "./system-access-recovery";
import {
  forgetSystemAccessWait,
  systemAccessWaitHandled,
  markSystemAccessWaitHandled,
  rememberedSystemAccessWaits,
  rememberSystemAccessWait,
  takeLiveSystemAccessWaits,
  type SystemAccessWait,
} from "@/lib/access/system-access-wait-state";
import { isLocalConversation } from "@/lib/chat/run/local-running";
import { useChanged } from "@/lib/net/ws/changes";
import { answerIsCurrent, getQueryClient } from "@/lib/query-client";
import { useSessionStore } from "@/lib/session-store";

/** The Worker's topic for a conversation's open system-access waits: a wait
 *  opens and closes with its run's pause and resume (event_effects.py). */
const SYSTEM_ACCESS_WAITS = "system_access.waits";

type AccessWait = SystemAccessWait;

function sameCapabilities(a: readonly string[], b: readonly string[]): boolean {
  if (a.length !== b.length) return false;
  for (let i = 0; i < a.length; i += 1) {
    if (a[i] !== b[i]) return false;
  }
  return true;
}

function sameWaits(a: readonly AccessWait[], b: readonly AccessWait[]): boolean {
  if (a === b) return true;
  if (a.length !== b.length) return false;
  if (a.length === 0) return true;
  for (let i = 0; i < a.length; i += 1) {
    const left = a[i];
    const right = b[i];
    if (
      left.wait_id !== right.wait_id
      || left.session_id !== right.session_id
      || left.execution_id !== right.execution_id
      || left.target_app !== right.target_app
      || !sameCapabilities(left.required_capabilities, right.required_capabilities)
    ) {
      return false;
    }
  }
  return true;
}

/** This is a projection of worker-owned waits. It never dispatches a task. */
export function SystemAccessWaits({ sessionId }: { sessionId: string | null }) {
  const [waits, setWaits] = useState<AccessWait[]>([]);
  const live = useRef(new Set<string>());
  const verified = useRef(new Set<string>());
  const reloadWaits = useRef<() => void>(() => {});
  // A run of this conversation (or one below it) paused or went on, or the
  // socket came back after frames may have been missed: read the waits again.
  useChanged(SYSTEM_ACCESS_WAITS, () => reloadWaits.current(), sessionId ? [sessionId] : []);
  useEffect(() => {
    const restored = sessionId ? rememberedSystemAccessWaits(sessionId) : [];
    const liveRestored = sessionId ? takeLiveSystemAccessWaits(sessionId) : [];
    setWaits((prev) => (sameWaits(prev, restored) ? prev : restored));
    live.current.clear();
    verified.current.clear();
    for (const wait of liveRestored) live.current.add(wait.wait_id);
    if (!sessionId) return;
    const sid = sessionId;
    // Held while nothing changed: the remembered waits are the Worker's.
    const waitsRead = ["system-access-waits", sid];
    const controller = new AbortController();
    let version = 0;
    async function refresh() {
      const current = ++version;
      try {
        const response = await fetch(`/api/system/access/waits?session_id=${encodeURIComponent(sid)}`, {
          cache: "no-store", signal: controller.signal,
        });
        if (!response.ok) return;
        const data = await response.json() as { waits?: unknown[] };
        if (!controller.signal.aborted && current === version && Array.isArray(data.waits)) {
          const rows: AccessWait[] = data.waits
            .map((wait: unknown) => rememberSystemAccessWait(wait))
            .filter((wait): wait is AccessWait => wait !== null);
          // A successful, structurally valid response is authoritative for
          // this session. Cached live frames bridge a mount race only until
          // this response arrives; they must not survive an empty projection.
          const owned = rows.filter(wait => wait.session_id === sid);
          const activeIds = new Set(owned.map(wait => wait.wait_id));
          for (const waitId of live.current) {
            if (activeIds.has(waitId)) verified.current.add(waitId);
            else verified.current.delete(waitId);
          }
          for (const previous of rememberedSystemAccessWaits(sid)) {
            if (!activeIds.has(previous.wait_id)) {
              forgetSystemAccessWait(previous);
              live.current.delete(previous.wait_id);
              verified.current.delete(previous.wait_id);
            }
          }
          setWaits((prev) => (sameWaits(prev, owned) ? prev : owned));
          getQueryClient().setQueryData(waitsRead, true);
        }
      } catch { /* Keep the last known wait; a failed read is not resolution. */ }
    }
    function update(event: Event) {
      const { type, data } = (event as CustomEvent).detail || {};
      if (data?.session_id !== sid) return;
      ++version;
      if (type === "system_access.waiting") {
        const wait = rememberSystemAccessWait(data, data.live === true);
        if (!wait) return;
        if (data.live === true && !systemAccessWaitHandled(wait)) {
          live.current.add(wait.wait_id);
          verified.current.delete(wait.wait_id);
        }
        setWaits(previous => [
          ...previous.filter(previousWait => previousWait.wait_id !== wait.wait_id),
          wait,
        ]);
      } else {
        forgetSystemAccessWait(data);
        live.current.delete(data.wait_id);
        verified.current.delete(data.wait_id);
        setWaits((previous) => {
          const next = previous.filter((wait) => wait.wait_id !== data.wait_id);
          return next.length === previous.length ? previous : next;
        });
      }
      void refresh();
    }
    const reload = () => { void refresh(); };
    reloadWaits.current = reload;
    window.addEventListener("op:system-access", update);
    window.addEventListener("focus", reload);
    // The changes of one on another computer may not be told here.
    if (!answerIsCurrent(waitsRead) || !isLocalConversation(sid, useSessionStore.getState().conversations)) void refresh();
    return () => {
      controller.abort();
      reloadWaits.current = () => {};
      window.removeEventListener("op:system-access", update);
      window.removeEventListener("focus", reload);
    };
  }, [sessionId]);
  if (!waits.length) return null;
  const required = [...new Set(waits.flatMap(wait => wait.required_capabilities))];
  return <div className="message system">
    <div className="message-content">
      <SystemAccessRecovery
        requiredCapabilities={required}
        targetApp={waits.map(wait => wait.target_app).find((app): app is string => typeof app === "string" && !!app) ?? null}
        autoOpen={waits.some(wait => !systemAccessWaitHandled(wait) && live.current.has(wait.wait_id)
          && verified.current.has(wait.wait_id))}
        onAutoOpen={() => {
          for (const wait of waits) {
            markSystemAccessWaitHandled(wait);
          }
        }}
      />
    </div>
  </div>;
}
