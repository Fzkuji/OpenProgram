"use client";

import { showToast } from "@/lib/format-utils/toast";

import { useCallback, useEffect, useLayoutEffect, useMemo, useRef, useState } from "react";
import {
  buildExecutionCommand,
  newCommandId,
  type CommandResult,
  type EventCursor,
  type ExecutionCommand,
  type ExecutionSnapshot,
  type RevisionChange,
  type RevisionDraft,
  selectDebuggerInspection,
} from "@/lib/execution/execution-debugger";
import {
  ExecutionApiError,
  type PersistedExecutionEvent,
  type UnresolvedEffect,
  createRevisionDraft,
  getExecutionDebuggerState,
  getExecutionEvents,
  getExecutionSnapshot,
  getSessionExecutions,
  inspectionFromDebuggerState,
  postExecutionCommand,
  postExecutionWait,
  postRevisionDraftCommand,
} from "@/lib/net/execution/execution-client";
import "@/lib/net/ws/ws-events";
import { useSessionStore } from "@/lib/session-store";
import { NO_BRANCHES, branchKeys, branchParam, branchesAsked, type ExecutionBranch } from "./execution-branches";
import { activityReadIsFresh, activityReadKey, lastActivityRead, activityReadStart, onRunMoves, openExecutionsKey, rememberActivityRead, type RunStep } from "./activity-reads";
import { translateText } from "@/lib/i18n";
import { sayStopRequested } from "@/lib/chat/run/stop-notices";

export type ExecutionDebuggerController = {
  /** The listed executions, newest first: the ones still open and, in the
   *  inspector, the newest others. */
  executions: ExecutionSnapshot[];
  /** One of the listed executions. */
  execution: (executionId: string | null | undefined) => ExecutionSnapshot | null;
  /** How many executions the conversation has, listed or not. */
  total: number;
  /** List more of the older ones. */
  showEarlier: () => void;
  events: PersistedExecutionEvent[];
  unresolvedEffects: UnresolvedEffect[];
  fetchedAt: number | null;
  selectedExecutionId: string | null;
  checkpoints: import("@/components/right-sidebar/debugger/debugger-panel").CheckpointInspector[];
  waits: import("@/lib/execution/execution-debugger").DurableWait[];
  drafts: RevisionDraft[];
  connection: DebuggerConnection;
  selectExecution: (executionId: string) => void;
  refresh: () => Promise<boolean>;
  command: (command: ExecutionCommand) => Promise<CommandResult>;
  respondWait: (input: {
    wait_id: string;
    execution_id: string;
    claim_generation: number;
    outcome: "answer" | "decline";
    value?: unknown;
  }) => Promise<void>;
  createDraft: (input: {
    execution_id: string;
    source_checkpoint_id: string;
    preparation?: { instructions: string; rationale?: string };
    changes?: RevisionChange[];
    frontier_mapping?: Array<Record<string, unknown>>;
  }) => Promise<RevisionDraft>;
  updateDraft: (draft: RevisionDraft, changes: RevisionChange[] | { instructions: string; rationale?: string }) => Promise<void>;
  draftAction: (draft: RevisionDraft, action: "validate" | "approve" | "publish" | "fork") => Promise<void>;
};

type DebuggerConnection = {
  errorSessionId?: string | null;
  state: "connected" | "reconnecting" | "stale" | "gap" | "conflict";
  cursor?: EventCursor | null;
  expected_sequence?: number | null;
  received_sequence?: number | null;
  message?: string | null;
};

/** What a reader of the conversation's executions wants of them. */
export interface ExecutionReads {
  /** The inspector: the newest executions and the record of one of them.
   *  Otherwise only the executions still open are read. */
  inspect?: boolean;
  /** The execution the inspector shows first, wherever it is in the list. */
  requestedExecutionId?: string | null;
  /** The branches each execution is told to be on or not. */
  branches?: readonly ExecutionBranch[];
}

/** The newest executions the inspector lists, and how many more a click adds. */
const INSPECTED = 50;
const NOTHING_ASKED: ExecutionReads = {};

/** One read of a conversation's executions: what the list draws. */
type ExecutionList = {
  sessionId: string;
  snapshots: Record<string, ExecutionSnapshot>;
  total: number;
  /** The branches the read asked about. */
  asked: string;
  cursors: Record<string, EventCursor>;
  fetchedAt: number;
};

/** The list is read on entry and when an execution or a Job moves (their
 *  frames), on reconnect, focus and showing again: never on a timer while
 *  reads work. Event-driven reads follow each other at least `READ_GAP_MS`
 *  apart. */
const READ_GAP_MS = 1000;
/** A failed read is tried again after 2, 4, 8 … seconds, up to `RETRY_MAX_MS`. */
const RETRY_MAX_MS = 30000;
const retryDelay = (failures: number) => Math.min(RETRY_MAX_MS, 1000 * 2 ** failures);

function errorMessage(error: unknown): string {
  return error instanceof ExecutionApiError || error instanceof Error
    ? error.message
    : translateText("Execution request failed.", "执行请求失败。");
}

/** The record of one execution as the inspector last read it; an open run in
 *  Activity keeps the same shape (use-run-inspection.ts), so either draws it. */
type InspectionRead = {
  events: PersistedExecutionEvent[];
  cursor: EventCursor | null;
  checkpoints: import("@/components/right-sidebar/debugger/debugger-panel").CheckpointInspector[];
  waits: import("@/lib/execution/execution-debugger").DurableWait[];
  drafts: RevisionDraft[];
  unresolvedEffects: UnresolvedEffect[];
};

const newestOf = (snapshots: Record<string, ExecutionSnapshot>) =>
  Object.values(snapshots).sort((a, b) => b.updated_at - a.updated_at)[0]?.execution_id;

/** The inspector and Activity list different executions, so each keeps its own read. */
const listKeyOf = (sessionId: string | null, inspect: boolean) => sessionId && (inspect ? activityReadKey(sessionId, "newest") : openExecutionsKey(sessionId));

/** The execution the inspector would show from the conversation's last read, and its last record. */
function keptInspection(sessionId: string | null, requestedExecutionId: string | null | undefined, inspect: boolean) {
  if (!inspect || !sessionId) return null;
  const list = lastActivityRead<ExecutionList>("executions", listKeyOf(sessionId, true));
  if (!list) return null;
  const id = requestedExecutionId && list.snapshots[requestedExecutionId] ? requestedExecutionId : newestOf(list.snapshots);
  const read = id ? lastActivityRead<InspectionRead>("inspection", activityReadKey(sessionId, id)) : null;
  return id && read ? { id, read } : null;
}

export function useExecutionDebugger(active: boolean, sessionId: string | null, reads: ExecutionReads = NOTHING_ASKED): ExecutionDebuggerController {
  const { inspect = true, requestedExecutionId, branches = NO_BRANCHES } = reads;
  const listKey = listKeyOf(sessionId, inspect);
  const asked = branchesAsked(branches);
  const askedBranches = useRef(branches);
  useLayoutEffect(() => { askedBranches.current = branches; });
  const [inspected, setInspected] = useState(INSPECTED);
  // The conversation's last read draws at once, from this page's earlier
  // visit when there was one; a new read replaces it in place. So does the
  // record of the execution the inspector shows first.
  const [read, setRead] = useState<ExecutionList | null>(() => lastActivityRead<ExecutionList>("executions", listKey));
  const [kept] = useState(() => keptInspection(sessionId, requestedExecutionId, inspect));
  const list = read?.sessionId === sessionId ? read : lastActivityRead<ExecutionList>("executions", listKey);
  const snapshots = useMemo(() => list?.snapshots ?? {}, [list]);
  const cursors = useMemo(() => list?.cursors ?? {}, [list]);
  const fetchedAt = list?.fetchedAt ?? null;
  const setSnapshots = useCallback((update: (current: Record<string, ExecutionSnapshot>) => Record<string, ExecutionSnapshot>) => {
    setRead((current) => {
      const base = current?.sessionId === sessionId ? current : lastActivityRead<ExecutionList>("executions", listKey);
      return base ? { ...base, snapshots: update(base.snapshots) } : current;
    });
  }, [sessionId, listKey]);
  const [events, setEvents] = useState<PersistedExecutionEvent[]>(() => kept?.read.events ?? []);
  const [debuggerData, setDebuggerData] = useState<Record<string, {
    checkpoints: import("@/components/right-sidebar/debugger/debugger-panel").CheckpointInspector[];
    waits: import("@/lib/execution/execution-debugger").DurableWait[];
    drafts: RevisionDraft[];
    unresolvedEffects?: UnresolvedEffect[];
  }>>(() => kept ? { [kept.id]: { checkpoints: kept.read.checkpoints, waits: kept.read.waits, drafts: kept.read.drafts, unresolvedEffects: kept.read.unresolvedEffects } } : {});
  const [selectedExecutionId, setSelectedExecutionId] = useState<string | null>(null);
  const [connection, setConnection] = useState<DebuggerConnection>({ state: "reconnecting" });
  const refreshToken = useRef(0);
  const mounted = useRef(true);
  const refreshController = useRef<AbortController | null>(null);
  const refreshPromise = useRef<Promise<boolean> | null>(null);
  useEffect(() => {
    mounted.current = true;
    const refreshes = refreshToken;
    return () => { mounted.current = false; refreshes.current++; refreshController.current?.abort(); };
  }, []);

  // Another conversation starts from nothing of this one's; the first one
  // keeps what was drawn from its last read.
  const shownSession = useRef(sessionId);
  useEffect(() => {
    if (shownSession.current === sessionId) return;
    shownSession.current = sessionId;
    setEvents([]);
    setDebuggerData({}); setSelectedExecutionId(null); setInspected(INSPECTED);
    setConnection({ state: "reconnecting" });
  }, [sessionId]);

  const loadDebuggerData = useCallback(async (executionId: string, signal?: AbortSignal) => {
    const state = await getExecutionDebuggerState(executionId, signal, sessionId);
    if (!mounted.current || signal?.aborted) return state;
    setDebuggerData((current) => ({ ...current, [executionId]: inspectionFromDebuggerState(state) }));
    return state;
  }, [sessionId]);

  const refresh = useCallback((): Promise<boolean> => {
    if (!sessionId || !active) return Promise.resolve(false);
    if (refreshPromise.current) return refreshPromise.current;
    const request = (async () => {
      const token = ++refreshToken.current;
      const startedAt = activityReadStart(sessionId);
      const controller = new AbortController();
      refreshController.current = controller;
      const signal = AbortSignal.any([controller.signal, AbortSignal.timeout(15000)]);
      // A response can already be queued when the view closes. Check its
      // owner after every await, before starting more work or sharing a read.
      const retired = () => !mounted.current || token !== refreshToken.current || signal.aborted;
      // The inspector's execution, when it is already known, has its record
      // asked for together with the list instead of after it.
      const knownId = inspect ? [selectedExecutionId, requestedExecutionId].find(Boolean) || null : null;
      const early = knownId ? loadDebuggerData(knownId, signal) : null;
      early?.catch(() => undefined);
      try {
        const branches = askedBranches.current;
        const list = await getSessionExecutions(sessionId, {
          limit: inspect ? inspected : 0,
          executionIds: [selectedExecutionId, requestedExecutionId].filter((id): id is string => Boolean(id)),
          heads: branches.map(branchParam),
        }, signal);
        if (retired()) return false;
        const next: Record<string, ExecutionSnapshot> = {};
        const nextCursors: Record<string, EventCursor> = {};
        for (const item of list.items || []) {
          if (!item.snapshot?.execution_id) continue;
          next[item.snapshot.execution_id] = { ...item.snapshot, started_at: item.started_at, task_label: item.task_label, scheduled_task_id: item.scheduled_task_id ?? null, view_parent_execution_id: item.parent_execution_id, number: item.number,
            sub_agents: item.sub_agents ?? [], branches: branchKeys(branches, item.heads ?? []) };
          if (item.event_cursor) nextCursors[item.snapshot.execution_id] = item.event_cursor;
        }
        const inspectionId = inspect ? ([selectedExecutionId, requestedExecutionId].find((id) => id && next[id])
          || newestOf(next)) : undefined;
        let history: PersistedExecutionEvent[] = [];
        if (inspectionId) {
          const [replay, state] = await Promise.all([
            getExecutionEvents(inspectionId, Math.max(0, next[inspectionId].event_sequence - 50), signal, sessionId),
            inspectionId === knownId && early ? early : loadDebuggerData(inspectionId, signal),
          ]);
          if (retired()) return false;
          if (replay.snapshot?.execution_id !== inspectionId || replay.snapshot.session_id !== next[inspectionId].session_id) throw new Error("Execution does not belong to this conversation.");
          next[inspectionId] = { ...next[inspectionId], ...replay.snapshot };
          if (replay.event_cursor) nextCursors[inspectionId] = replay.event_cursor;
          history = replay.events || [];
          rememberActivityRead<InspectionRead>("inspection", activityReadKey(sessionId, inspectionId), {
            events: history, cursor: nextCursors[inspectionId] || null, ...inspectionFromDebuggerState(state),
          }, startedAt);
        }
        const read: ExecutionList = {
          sessionId, snapshots: next, total: list.total ?? Object.keys(next).length, asked: branchesAsked(branches), cursors: nextCursors, fetchedAt: Date.now(),
        };
        rememberActivityRead("executions", listKeyOf(sessionId, inspect)!, read, startedAt);
        setRead(read);
        setEvents(history);
        setConnection({ state: "connected", cursor: inspectionId ? nextCursors[inspectionId] || null : null });
        return true;
      } catch (error) {
        if (!mounted.current || token !== refreshToken.current || controller.signal.aborted) return false;
        // What was read stays on screen; the read is tried again behind it.
        console.warn("Activity: could not read executions", error);
        setConnection({ state: "stale", message: errorMessage(error), errorSessionId: sessionId });
        return false;
      } finally {
        if (refreshController.current === controller) refreshController.current = null;
      }
    })();
    refreshPromise.current = request;
    void request.then(() => { if (refreshPromise.current === request) refreshPromise.current = null; });
    return request;
  }, [active, sessionId, selectedExecutionId, requestedExecutionId, loadDebuggerData, inspect, inspected]);

  useEffect(() => {
    if (!active || !sessionId) return;
    let cancelled = false;
    let timer: ReturnType<typeof setTimeout>;
    let reading = false;
    let dirty = false;
    let failures = 0;
    const visible = () => document.visibilityState !== "hidden";
    const pause = (ms: number) => new Promise<void>((resolve) => { timer = setTimeout(resolve, ms); });
    const update = async () => {
      if (cancelled || !visible()) return;
      dirty = true;
      if (reading) return;
      reading = true;
      clearTimeout(timer);
      let read = false;
      try {
        do {
          dirty = false;
          const started = Date.now();
          read = await refresh();
          failures = read ? 0 : failures + 1;
          // Moves that arrived during the read are taken in one more read,
          // a gap after this one began: a busy turn is not a read per step.
          if (dirty && !cancelled) await pause(Math.max(0, READ_GAP_MS - (Date.now() - started)));
        } while (dirty && !cancelled && visible());
      } finally {
        reading = false;
        // Only a failed read comes back on its own, later each time.
        if (!cancelled && !read) timer = setTimeout(update, retryDelay(failures));
      }
    };
    // Events invalidate the authorized list, including newly created child sessions.
    // Never merge their possibly out-of-scope payloads into the current view.
    const onUpdate = () => { void update(); };
    // A step of a listed run changes nothing but where it stands: that is in
    // the frame. The inspector shows its events too, so it reads them.
    const onMove = (step: RunStep | null) => {
      if (!step || inspect || reading || failures) { onUpdate(); return; }
      const { execution_id, status_version, updated_at, checkpoint_head_id, safe_point } = step.execution;
      setSnapshots((current) => {
        const shown = current[execution_id];
        if (!shown || shown.status_version >= status_version) return current;
        return { ...current, [execution_id]: { ...shown, status_version, updated_at, checkpoint_head_id, safe_point,
          event_sequence: step.eventSequence ?? step.execution.event_sequence ?? shown.event_sequence } };
      });
    };
    const unsubscribe = useSessionStore.subscribe((state, previous) => {
      if (state.wsStatus === "open" && previous.wsStatus !== "open") onUpdate();
    });
    const stopMoves = onRunMoves(sessionId, onMove);
    window.addEventListener("online", onUpdate);
    window.addEventListener("focus", onUpdate);
    document.addEventListener("visibilitychange", onUpdate);
    // Coming back to a read nothing has changed since needs no new one; the
    // next change reads. The inspector reads events no earlier visit kept,
    // so it always reads. A read that asked about other branches, or about
    // one that has had a reply since, does not say what this one wants.
    const key = listKeyOf(sessionId, inspect)!;
    if (inspect || !activityReadIsFresh("executions", key) || lastActivityRead<ExecutionList>("executions", key)?.asked !== asked) void update();
    const refreshes = refreshToken;
    return () => {
      cancelled = true;
      clearTimeout(timer);
      refreshes.current++;
      refreshController.current?.abort();
      refreshController.current = null;
      refreshPromise.current = null;
      unsubscribe();
      stopMoves();
      window.removeEventListener("online", onUpdate);
      window.removeEventListener("focus", onUpdate);
      document.removeEventListener("visibilitychange", onUpdate);
    };
  }, [active, sessionId, refresh, inspect, asked, setSnapshots]);

  const executions = useMemo(() => Object.values(snapshots).sort((a, b) => (b.started_at ?? b.updated_at) - (a.started_at ?? a.updated_at)), [snapshots]);
  const execution = useCallback((executionId: string | null | undefined) => (executionId ? snapshots[executionId] : null) ?? null, [snapshots]);
  const showEarlier = useCallback(() => setInspected((count) => count + INSPECTED), []);
  const selectedKey = [selectedExecutionId, requestedExecutionId].find((id) => id && snapshots[id]) || executions[0]?.execution_id || null;
  const selectExecution = useCallback((executionId: string) => {
    if (!snapshots[executionId]) return;
    setSelectedExecutionId(executionId);
    setEvents([]);
    setConnection({ state: "reconnecting", cursor: cursors[executionId] || null });
  }, [snapshots, cursors]);

  const command = useCallback(async (commandValue: ExecutionCommand): Promise<CommandResult> => {
    if (commandValue.action === "execution.pause") showToast(translateText("Pause requested. Waiting for the current operation to finish; use Stop to interrupt it.",
      "已请求暂停，正在等待当前操作完成；要立即中断请使用“停止”。"));
    if (commandValue.action === "execution.cancel") sayStopRequested();
    try {
      const result = await postExecutionCommand(commandValue);
      const resultExecution = result.execution;
      if (resultExecution?.execution_id) {
        setSnapshots((current) => ({ ...current, [resultExecution.execution_id]: { ...current[resultExecution.execution_id], ...resultExecution } }));
        void loadDebuggerData(resultExecution.execution_id).catch((error) => {
          setConnection({ state: "stale", message: errorMessage(error), errorSessionId: sessionId });
        });
      }
      const childId = result.result_json?.child_execution_id;
      if (childId) {
        const child = await getExecutionSnapshot(childId, undefined, sessionId);
        const scope = await getSessionExecutions(sessionId!, { limit: 0, executionIds: [childId] });
        if (mounted.current && scope.items.some(item => item.snapshot?.execution_id === childId)) {
          setSnapshots((current) => ({ ...current, [childId]: child }));
          setSelectedExecutionId(childId);
          setEvents([]);
          setConnection({ state: "reconnecting" });
        }
      }
      return result;
    } catch (error) {
      setConnection({ state: "conflict", message: errorMessage(error), errorSessionId: sessionId });
      throw error;
    } finally {
      // Commands can be rejected without publishing an execution event.
      void refresh();
    }
  }, [loadDebuggerData, sessionId, refresh, setSnapshots]);

  const respondWait = useCallback(async (input: Parameters<ExecutionDebuggerController["respondWait"]>[0]) => {
    await postExecutionWait({ ...input, generation: input.claim_generation, expected_version: snapshots[input.execution_id]?.status_version ?? 0 });
    await refresh();
  }, [refresh, snapshots]);

  const createDraft = useCallback(async (input: Parameters<ExecutionDebuggerController["createDraft"]>[0]) => {
    const draft = await createRevisionDraft({
      execution_id: input.execution_id,
      source_checkpoint_id: input.source_checkpoint_id,
      preparation: input.preparation,
      changes: input.changes || [],
      frontier_mapping: input.frontier_mapping || [],
    });
    setDebuggerData((current) => ({
      ...current,
      [input.execution_id]: {
        ...(current[input.execution_id] || { checkpoints: [], waits: [], drafts: [] }),
        drafts: [...(current[input.execution_id]?.drafts || []).filter((item) => item.draft_id !== draft.draft_id), draft],
      },
    }));
    return draft;
  }, []);

  const updateDraft = useCallback(async (draft: RevisionDraft, changes: RevisionChange[] | { instructions: string; rationale?: string }) => {
    const updated = await postRevisionDraftCommand({
      execution_id: draft.source_execution_id,
      draft_id: draft.draft_id,
      action: "revision.draft.replace",
      expected_draft_version: draft.draft_version,
      payload: Array.isArray(changes)
        ? { changes, frontier_mapping: draft.frontier_mapping || [] }
        : { preparation: changes },
    });
    setDebuggerData((current) => ({
      ...current,
      [draft.source_execution_id]: {
        ...(current[draft.source_execution_id] || { checkpoints: [], waits: [], drafts: [] }),
        drafts: (current[draft.source_execution_id]?.drafts || []).map((item) => item.draft_id === updated.draft_id ? updated : item),
      },
    }));
  }, []);

  const draftAction = useCallback(async (draft: RevisionDraft, action: "validate" | "approve" | "publish" | "fork") => {
    if (action === "fork") {
      if (!draft.manifest?.manifest_id || !draft.manifest.proof_hash || !draft.manifest.compatible_checkpoint_id) throw new ExecutionApiError(409, "manifest_required", "A published revision manifest is required before fork.");
      const snapshot = snapshots[draft.source_execution_id];
      if (!snapshot) throw new ExecutionApiError(404, "execution_not_loaded", "The source execution snapshot is not loaded.");
      const forkCommand = buildExecutionCommand(snapshot, "fork", newCommandId(), {
        manifest_id: draft.manifest.manifest_id,
        checkpoint_id: draft.manifest.compatible_checkpoint_id,
        proof_hash: draft.manifest.proof_hash,
      });
      await command(forkCommand);
      return;
    }
    const validationId = draft.validation?.validation_id;
    const approvalId = draft.approval?.approval_id;
    if (action === "approve" && !validationId) {
      throw new ExecutionApiError(409, "validation_required", "A validation report is required before approval.");
    }
    if (action === "publish" && (!validationId || !approvalId)) {
      throw new ExecutionApiError(409, "approval_required", "A validation report and approval are required before publication.");
    }
    const updated = await postRevisionDraftCommand({
      execution_id: draft.source_execution_id,
      draft_id: draft.draft_id,
      action: `revision.${action}` as "revision.validate" | "revision.approve" | "revision.publish",
      expected_draft_version: draft.draft_version,
      payload: action === "validate"
        ? {}
        : action === "approve"
          ? { validation_id: validationId }
          : { validation_id: validationId, approval_id: approvalId },
    });
    setDebuggerData((current) => ({
      ...current,
      [draft.source_execution_id]: {
        ...(current[draft.source_execution_id] || { checkpoints: [], waits: [], drafts: [] }),
        drafts: (current[draft.source_execution_id]?.drafts || []).map((item) => item.draft_id === updated.draft_id ? updated : item),
      },
    }));
  }, [command, snapshots]);
  const selectedData = selectedKey && debuggerData[selectedKey]
    ? selectDebuggerInspection(debuggerData[selectedKey], selectedKey)
    : undefined;
  return {
    executions,
    execution,
    total: list?.total ?? executions.length,
    showEarlier,
    events,
    unresolvedEffects: selectedKey ? debuggerData[selectedKey]?.unresolvedEffects || [] : [],
    fetchedAt,
    selectedExecutionId: selectedKey,
    checkpoints: (selectedData?.checkpoints || []) as import("@/components/right-sidebar/debugger/debugger-panel").CheckpointInspector[],
    waits: selectedData?.waits || [],
    drafts: selectedData?.drafts || [],
    connection,
    selectExecution,
    refresh,
    command,
    respondWait,
    createDraft,
    updateDraft,
    draftAction,
  };
}
