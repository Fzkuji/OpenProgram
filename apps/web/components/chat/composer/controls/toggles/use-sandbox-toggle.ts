"use client";

import { useCallback, useEffect, useRef, useState } from "react";
import { branchTarget } from "@/lib/agents/branch-target";
import { wsRequest } from "@/lib/net/ws/ws-request";
import { useSessionScope } from "@/lib/session-store/session-scope";
import { useSessionStore } from "@/lib/session-store";
import {
  clearSeededSandboxState,
  readSeededSandboxState,
  readSessionUiSnapshot,
  seedSandboxState,
  subscribeSeededSandboxState,
  writeSessionUiSnapshot,
} from "@/lib/session-store/session-ui-snapshot";
import { showsBranch } from "./shown-branch.ts";
import { translateText } from "@/lib/i18n";

export { clearSeededSandboxState, seedSandboxState };

interface SandboxState {
  session_id?: string | null;
  sandbox?: boolean;
  sandbox_available?: boolean;
  sandbox_unavailable_reason?: string | null;
  sandbox_limits_writing_only?: boolean;
  error?: string;
}

export function useSandboxToggle(sessionId: string | null, persisted = true) {
  const branchId = useSessionScope((s) => s.settings.active_branch_id ?? null);
  const rawSandbox = useSessionScope((s) => s.settings.sandbox);
  // Until the branch switched to is read, its sandbox choice is unknown.
  const switching = useSessionScope((s) => s.settings.branchSettingsPending === true);
  const snapshotSandbox = sessionId ? readSessionUiSnapshot(sessionId)?.sandbox : undefined;
  const sandbox = typeof rawSandbox === "boolean"
    ? rawSandbox
    : typeof snapshotSandbox === "boolean" && !switching
      ? snapshotSandbox
      : true;
  const patchSettings = useSessionScope((s) => s.patchSettings);
  const seeded = readSeededSandboxState(sessionId, branchId);
  const [available, setAvailable] = useState(() => seeded?.available ?? true);
  const [reason, setReason] = useState<string | null>(() => seeded?.reason ?? null);
  const [writesOnly, setWritesOnly] = useState(() => seeded?.writesOnly === true);
  const operation = useRef<AbortController | null>(null);
  const busy = useRef(false);
  const rawSandboxRef = useRef(rawSandbox);
  useEffect(() => {
    rawSandboxRef.current = rawSandbox;
  }, [rawSandbox]);

  useEffect(() => subscribeSeededSandboxState(sessionId, branchId, (state) => {
    setAvailable(state.available);
    setReason(state.reason);
    setWritesOnly(state.writesOnly === true);
  }), [sessionId, branchId]);

  const apply = useCallback((d: SandboxState | null) => {
    if (!d || d.error || typeof d.sandbox !== "boolean") return false;
    if (sessionId && !showsBranch(sessionId, branchId)) return true;
    setAvailable(d.sandbox_available !== false);
    setReason(d.sandbox_unavailable_reason ?? null);
    setWritesOnly(d.sandbox_limits_writing_only === true);
    patchSettings({ sandbox: d.sandbox });
    if (sessionId) {
      seedSandboxState(sessionId, branchId, d);
    } else {
      writeSessionUiSnapshot(sessionId, { sandbox: d.sandbox });
    }
    return true;
  }, [sessionId, branchId, patchSettings]);

  useEffect(() => {
    const controller = new AbortController();
    operation.current = controller;
    busy.current = false;
    const hit = readSeededSandboxState(sessionId, branchId);
    setAvailable(hit?.available ?? true);
    setReason(hit?.reason ?? null);
    setWritesOnly(hit?.writesOnly === true);
    // Provisional drafts already own a local choice; a seeded saved session already
    // received its authoritative sandbox flag and availability inside session_loaded.
    const maybeRequest = () => {
      if (!sessionId || !persisted || controller.signal.aborted) return;
      // A load can select a branch before React replaces the old listener.
      if (!showsBranch(sessionId, branchId)) return;
      const settings = useSessionStore.getState?.().composerSettingsBySession?.[sessionId];
      const seededHit = readSeededSandboxState(sessionId, branchId);
      const hasSandbox = typeof rawSandboxRef.current === "boolean" || typeof settings?.sandbox === "boolean";
      if (seededHit && hasSandbox) return;
      void wsRequest<SandboxState>("set_sandbox", { session_id: sessionId, ...branchTarget(branchId) },
        "sandbox_changed", { requestId: true, signal: controller.signal },
      ).then((d) => { if (!controller.signal.aborted) apply(d); });
    };
    let unsubscribe: (() => void) | undefined;
    if (sessionId && persisted && !switching && !(hit && typeof rawSandboxRef.current === "boolean")) {
      if (useSessionStore.getState?.().transcriptReadStatus?.[sessionId] === "loading" && typeof useSessionStore.subscribe === "function") {
        unsubscribe = useSessionStore.subscribe((s) => {
          if (s.transcriptReadStatus?.[sessionId] === "loading") return;
          unsubscribe?.();
          unsubscribe = undefined;
          maybeRequest();
        });
      } else {
        maybeRequest();
      }
    }
    return () => { unsubscribe?.(); controller.abort(); operation.current?.abort(); };
  }, [sessionId, branchId, switching, persisted, apply]);

  const toggleSandbox = useCallback(() => {
    if (!available || busy.current || (sessionId && !showsBranch(sessionId, branchId))) return;
    operation.current?.abort();
    const controller = new AbortController();
    operation.current = controller;
    busy.current = true;
    void wsRequest<SandboxState>("set_sandbox",
      { session_id: sessionId, ...branchTarget(branchId), sandbox_enabled: !sandbox }, "sandbox_changed",
      { requestId: true, signal: controller.signal },
    ).then((d) => {
      if (controller.signal.aborted) return;
      busy.current = false;
      if (!apply(d)) setReason(translateText("Could not update Sandbox. Reconnect and retry.", "无法更新 Sandbox，请重新连接后重试。"));
    });
  }, [available, sandbox, sessionId, branchId, apply]);

  return { sandbox, sandboxAvailable: available, sandboxReason: reason, sandboxWritesOnly: writesOnly, toggleSandbox };
}
