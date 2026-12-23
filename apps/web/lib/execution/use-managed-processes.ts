"use client";

import { useCallback, useEffect, useRef, useState } from "react";
import { useSessionStore } from "@/lib/session-store";
import "@/lib/net/ws/ws-events";
import { getProcess, getSessionProcesses, type ManagedProcess, type ActiveToolCall } from "../net/execution/process-client";
import { HttpError } from "../net/fetch-client";
import { activityReadKey, lastActivityRead, activityReadStart, onRunMoves, rememberActivityRead, type RunStep } from "./activity-reads";
import { mergeOutput, type ProgramOutputText } from "./program-output";
import { useChanged } from "../net/ws/changes";

/** One read of a conversation's programs and calls. */
type ProcessList = { sessionId: string; items: ManagedProcess[]; calls: ActiveToolCall[] };
const NONE: ProcessList = { sessionId: "", items: [], calls: [] };

/** The least time between the starts of two reads a run's notices ask for. */
const READ_SPACING_MS = 500;

/** One read of an open program: its record and the output it kept. */
type ProgramDetail = { process: ManagedProcess; output: ProgramOutputText };

/** Reads persisted records; selection never consumes the process tool's log
 *  cursor. The conversation's last read, and an open program's last output,
 *  draw at once (activity-reads.ts). An open program is read alongside the
 *  list, not after it, and stays after it has ended and left the list; each
 *  read asks for the output after what is held (program-output.ts). The
 *  records are read again when the Worker says they changed (`processes`,
 *  written by each command's supervisor: host/processes/record_changes.py) or
 *  a run moved; nothing reads them on a timer. A read that fails keeps what is
 *  shown and is tried again a little later. */
export function useManagedProcesses(active: boolean, sessionId: string | null, selectedId: string | null) {
  const [read, setRead] = useState<ProcessList | null>(() => lastActivityRead<ProcessList>("processes", sessionId));
  const list = (read?.sessionId === sessionId ? read : lastActivityRead<ProcessList>("processes", sessionId)) ?? NONE;
  const { items, calls } = list;
  const loaded = list !== NONE;
  const programKey = sessionId && selectedId ? activityReadKey(sessionId, selectedId) : null;
  const [detailRead, setDetail] = useState<{ key: string; detail: ProgramDetail | null } | null>(null);
  const detail = programKey ? (detailRead?.key === programKey ? detailRead.detail : lastActivityRead<ProgramDetail>("program", programKey)) : null;
  const [failedSessionId, setFailedSessionId] = useState<string | null>(null);
  const stale = failedSessionId !== null && failedSessionId === sessionId;
  const refreshRef = useRef<() => Promise<boolean>>(() => Promise.resolve(false));
  const refresh = useCallback(() => refreshRef.current(), []);
  useEffect(() => { setFailedSessionId(null); }, [sessionId]);
  // A supervisor wrote a program's output, progress or exit.
  useChanged("processes", () => refreshRef.current());
  useEffect(() => {
    if (!active || !sessionId) return;
    let disposed = false;
    let timer: ReturnType<typeof setTimeout>;
    let controller: AbortController;
    let pending: Promise<boolean> | null = null;
    let dirty = false;
    let failures = 0;
    let startedReadAt = -Infinity;
    let spaced: ReturnType<typeof setTimeout> | undefined;
    // A run tells of every step it takes, many a second, and each read costs
    // the Worker a pass over the conversation's runs: the reads those notices
    // ask for start at least READ_SPACING_MS apart, the last one always made.
    const pollSpaced = () => {
      if (disposed || spaced !== undefined) return;
      const wait = startedReadAt + READ_SPACING_MS - performance.now();
      if (wait <= 0) { void poll(); return; }
      spaced = setTimeout(() => { spaced = undefined; void poll(); }, wait);
    };
    const poll = (): Promise<boolean> => {
      if (disposed || document.visibilityState === "hidden") return Promise.resolve(false);
      if (pending) { dirty = true; return pending; }
      dirty = false;
      clearTimeout(timer);
      clearTimeout(spaced);
      spaced = undefined;
      startedReadAt = performance.now();
      pending = (async () => {
        controller = new AbortController();
        const startedAt = activityReadStart(sessionId);
        const timeout = setTimeout(() => controller.abort(), 15000);
        try {
          // The open program is asked for together with the list: one round trip, not two.
          // One the conversation does not have is null; its page says so.
          const held = selectedId ? lastActivityRead<ProgramDetail>("program", activityReadKey(sessionId, selectedId))?.output ?? null : null;
          const program = selectedId ? getProcess(selectedId, held?.next ?? 0, controller.signal, sessionId)
            .then(({ process, ...answer }): ProgramDetail => ({ process, output: mergeOutput(held, answer) }))
            .catch(error => { if (error instanceof HttpError && error.status === 404) return null; throw error; }) : null;
          program?.catch(() => undefined);
          const data = await getSessionProcesses(sessionId, controller.signal);
          const selected = await program;
          if (disposed) return false;
          const read: ProcessList = { sessionId, items: data.items || [], calls: data.calls || [] };
          rememberActivityRead("processes", sessionId, read, startedAt);
          setRead(read);
          if (selectedId) {
            const key = activityReadKey(sessionId, selectedId);
            rememberActivityRead<ProgramDetail | null>("program", key, selected, startedAt);
            setDetail({ key, detail: selected });
          }
          if (disposed) return false;
          failures = 0;
          setFailedSessionId(null);
          return true;
        } catch (error) {
          if (disposed) return false;
          console.warn("Activity: could not read programs", error);
          failures += 1;
          setFailedSessionId(sessionId);
          return false;
        }
        finally {
          clearTimeout(timeout);
          pending = null;
          // A change that came during the read is read at once; only a read
          // that failed comes back on its own, a little later each time.
          if (!disposed && dirty) queueMicrotask(pollSpaced);
          else if (!disposed && failures) timer = setTimeout(poll, Math.min(30000, 1000 * 2 ** failures));
        }
      })();
      return pending;
    };
    refreshRef.current = poll;
    const onUpdate = () => { void poll(); };
    // A step tells which of the run's calls are still open: the ones that
    // returned leave the list, and only one it does not hold is read.
    const onMove = (step: RunStep | null) => {
      const held = lastActivityRead<ProcessList>("processes", sessionId);
      const open = step?.openCalls;
      if (!open || !held || pending || failures) { pollSpaced(); return; }
      const known = new Set(held.calls.map(call => call.id));
      if (open.some(id => !known.has(id))) { pollSpaced(); return; }
      const calls = held.calls.filter(call => call.execution_id !== step.execution.execution_id || open.includes(call.id));
      if (calls.length === held.calls.length) return;
      const next = { ...held, calls };
      rememberActivityRead("processes", sessionId, next, activityReadStart(sessionId));
      setRead(next);
    };
    const unsubscribe = useSessionStore.subscribe((state, previous) => {
      if (state.wsStatus === "open" && previous.wsStatus !== "open") onUpdate();
    });
    const stopMoves = onRunMoves(sessionId, onMove);
    window.addEventListener("online", onUpdate);
    window.addEventListener("focus", onUpdate);
    document.addEventListener("visibilitychange", onUpdate);
    void poll();
    return () => {
      disposed = true;
      refreshRef.current = () => Promise.resolve(false);
      controller?.abort();
      clearTimeout(timer);
      clearTimeout(spaced);
      unsubscribe();
      stopMoves();
      window.removeEventListener("online", onUpdate);
      window.removeEventListener("focus", onUpdate);
      document.removeEventListener("visibilitychange", onUpdate);
    };
  }, [active, sessionId, selectedId]);
  return { items, calls, detail, loaded, stale, refresh };
}
