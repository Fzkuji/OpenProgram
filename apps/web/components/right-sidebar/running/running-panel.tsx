"use client";

/**
 * Activity: what the conversation runs and keeps doing. Its agents are on
 * the chart (agent-chart/): the main agent, one per branch the reader made
 * (branches the runtime or a schedule opened are none), and the sub-agents
 * they started, each with its glyph on one block. The glyph carries what
 * the panel knows of the agent: its name and what its sub-agents cost when
 * pointed at, a red count for what waits on the reader, a click to its page
 * (a sub-agent's: its conversation in the chat), and a way to stop the
 * sub-agents still going. Before the conversation has a run the main agent
 * is one row in the chart's place. Above the chart, each only when it has
 * something: the reports from every always-on conversation still waiting
 * for the reader (the pending inbox), each opening its conversation; the
 * messages sent to other conversations that are still unanswered; Programs
 * and commands, the background programs running now (one that ended leaves
 * the list, and a command the agent waits on is read in the chat);
 * then what the conversation does on its own: its open work and its
 * scheduled tasks, a task that runs a prompt as one row with its runs in
 * short (task-row.tsx). Always-on is a setting of the conversation's Agent,
 * not an agent of its own: the chart's first row says when it wakes next.
 * Every other row opens one page (activity-page.tsx). Each overview section
 * folds to its header, like the sidebar's, and stays folded in this browser.
 */
import { lazy, memo, Suspense, useCallback, useEffect, useLayoutEffect, useMemo, useRef, useState, useSyncExternalStore, type ReactNode } from "react";
import { MotionDrawer } from "@/components/ui/disclosure-motion";
import { usePrefersReducedMotion } from "@/lib/reduced-motion";
import { inReadersLanguage } from "@/lib/chat/decisions/decision-text";
import { useTranslation } from "@/lib/i18n";
import { useSessionStore } from "@/lib/session-store";
import { useExecutionDebugger } from "@/lib/execution/use-execution-debugger";
import { useManagedProcesses } from "@/lib/execution/use-managed-processes";
import { type ManagedProcess } from "@/lib/net/execution/process-client";
import { type ExecutionSnapshot } from "@/lib/execution/execution-debugger";
import { NO_BRANCHES, type ExecutionBranch } from "@/lib/execution/execution-branches";
import { openAgents } from "@/lib/execution/activity-model";
import { toggleActivitySection, useActivityView } from "@/lib/prefs/activity-view";
import { rosterCost, rosterNeedsReader, rosterStatus } from "@/lib/execution/agent-roster";
import { newCommandId, buildExecutionCommand } from "@/lib/execution/execution-debugger";
import { postExecutionCommand } from "@/lib/net/execution/execution-client";
import type { OutgoingSend, RosterFacts } from "@/lib/net/execution/activity-roster-client";
import { navigate } from "@/lib/nav/navigate";
import { showToast } from "@/lib/format-utils/toast";
import { fmtUsd } from "@/components/settings/providers/status/model";
import { costOf } from "@/lib/chat/transcript/agent-card";
import { waitWords } from "@/lib/chat/transcript/model/call-state";
import { loadSubAgentTranscript } from "@/lib/chat/transcript/sub-agent-transcripts";
import { switchBranch } from "@/lib/runtime-bridge/session/checkout";
import { SectionHeader } from "@/components/sidebar/sessions/section-header";
import { Button } from "@/components/ui/button";
import { SidebarNotice } from "../sidebar-notice";
import { useConversationBranches } from "../use-conversation-branches";
import { useSessionWorktrees } from "@/lib/worktrees/session-worktrees";
import { branchWorktree, changedFiles, isOpen } from "@/lib/worktrees/worktree-model";
import { isAgentTask, useConversationWork, type OpenWorkItem, type Routine } from "@/lib/chat/conversation-work";
import { AgentAvatarById, useConversationAgentShape } from "@/components/agents/agent-avatar";
import { goalStatusLabel, outcomeLabel, reportKindTag } from "@/components/agents/always-on-labels";
import { copyText } from "@/lib/clipboard";
import { openPendingItem, pendingInOrder, usePendingInbox, type PendingItem } from "@/lib/agents/pending-inbox";
import { formatElapsed } from "@/lib/format-utils/elapsed";
import { ProgressBar, progressLook } from "./program-progress";
import styles from "./running-panel.module.css";
import { ActivityPage } from "./pages/activity-page";
import { usePageSlide } from "./use-page-slide";
import type { ActivityPageTarget, ActivityPanelContext, ActivityScope } from "./pages/activity-page-types";
import { Glyph, AgentGlyph, Row, type Tone } from "./running-rows";
import { RosterRow, rosterBadgeWords, usageTip } from "./agent-roster";
import { useAgentRoster } from "./use-agent-roster";
import { prefetchActivityRuns } from "./runs/use-activity-runs";
import { TaskRow } from "./task-row";
import { WorkChart, type AgentMarks, type WorkChartMemory, type WorkChartScope } from "./agent-chart/agent-chart";
import { useWorkRuns } from "./runs/use-work-runs";
import type { WorkTask } from "./agent-chart/agent-chart-model";
import { reportNameForRun } from "./pages/always-on-row";
import { useTaskStore, type TaskSegment } from "@/lib/chat/transcript/task-blocks";
import { nextWakeOf, duration, when, programTone, programLive, programTitle, commandLine, programStatus, programBarTone, routineSchedule, routineRunLabel } from "./running-format";

type View = { kind: "main" | "call" | "program" | "work" | "routine" | "task"; id: string };

const PAGE = 20;
const RoomsSection = lazy(() => import("./rooms-section"));

/** What a level-1 row opens. */
function pageFor(view: View): ActivityPageTarget {
  switch (view.kind) {
    case "main": return { kind: "agent", scopeKey: view.id };
    case "program": return { kind: "program", processId: view.id };
    case "call": return { kind: "command", callId: view.id };
    case "routine": return { kind: "routine", taskId: view.id };
    case "task": return { kind: "task", taskId: view.id };
    case "work": return { kind: "work", workId: view.id };
  }
}

/** The branches the conversation's chart reads at most: each is a read of its runs. */
const CHART_BRANCHES = 6;
/** The branches the runtime opened that count as part of the checked-out one,
 *  at most, newest first: each is a line the Worker reads. */
const RUNTIME_BRANCHES = 24;
const MAIN_HEAD: readonly (string | null)[] = [null];
const NO_SEGMENTS: TaskSegment[] = [];
const DRAWER_MS = 240;
const DRAWER_FADE_MS = 160;

type LevelOneReturn = { scrollTop: number; opener: number; focus: boolean };
type OpenedPage = { sessionId: string | null; target: ActivityPageTarget } | null;

/** Keeps recently-exited program rows mounted long enough for MotionDrawer to
 *  glide them closed cleanly, without Framer Motion layout height loops. */
function ProgramDrawerRows({ items, reducedMotion, renderRow }: {
  items: readonly ManagedProcess[];
  reducedMotion: boolean;
  renderRow: (item: ManagedProcess) => ReactNode;
}) {
  const [prevItems, setPrevItems] = useState(items);
  const [tracked, setTracked] = useState<Array<{ item: ManagedProcess; open: boolean }>>(() =>
    items.map(item => ({ item, open: true })),
  );
  if (prevItems !== items) {
    setPrevItems(items);
    const seen = new Set(items.map(entry => entry.id));
    const next: Array<{ item: ManagedProcess; open: boolean }> = items.map(entry => ({ item: entry, open: true }));
    if (!reducedMotion) {
      for (const existing of tracked) {
        if (!seen.has(existing.item.id)) next.push({ item: existing.item, open: false });
      }
    }
    setTracked(next);
  }
  const hasClosing = tracked.some(entry => !entry.open);
  useEffect(() => {
    if (!hasClosing) return;
    const timer = window.setTimeout(() => {
      setTracked(prev => (prev.some(entry => !entry.open) ? prev.filter(entry => entry.open) : prev));
    }, DRAWER_MS + 40);
    return () => window.clearTimeout(timer);
  }, [hasClosing]);

  const liveById = useMemo(() => new Map(items.map(item => [item.id, item])), [items]);
  const ms = reducedMotion ? 0 : DRAWER_MS;
  const fadeMs = reducedMotion ? 0 : DRAWER_FADE_MS;
  return <>
    {tracked.map(({ item, open }) => (
      <MotionDrawer key={item.id} open={open} slidePx={0} scaleFrom={1} openMs={ms} closeMs={ms} fadeOutMs={fadeMs}>
        {renderRow(liveById.get(item.id) ?? item)}
      </MotionDrawer>
    ))}
  </>;
}

const NOOP_SUBSCRIBE = () => () => {};

type SubscribableStore<S> = {
  getState: () => S;
  subscribe: (listener: () => void) => () => void;
};

/** Subscribes to a Zustand store only while `active === true`. When inactive,
 *  registers zero listeners so background store churn triggers 0 re-renders
 *  while keeping the DOM mounted under `content-visibility: hidden`. */
function useGatedStore<S, T>(active: boolean, store: SubscribableStore<S>, select: (state: S) => T): T {
  const subscribe = active ? store.subscribe : NOOP_SUBSCRIBE;
  const getSnapshot = () => select(store.getState());
  return useSyncExternalStore(subscribe, getSnapshot, getSnapshot);
}

interface ActivityMetaSnapshot {
  conversationBranches: ReturnType<typeof useConversationBranches>;
  pendingInbox: ReturnType<typeof usePendingInbox>;
  mainShape: string;
  listView: ReturnType<typeof useActivityView>;
  worktrees: ReturnType<typeof useSessionWorktrees>;
}

interface MetaBus {
  get: () => ActivityMetaSnapshot | null;
  set: (next: ActivityMetaSnapshot) => void;
  subscribe: (listener: () => void) => () => void;
}

function sameMeta(a: ActivityMetaSnapshot | null, b: ActivityMetaSnapshot): boolean {
  if (!a) return false;
  return (
    a.conversationBranches === b.conversationBranches
    && a.pendingInbox === b.pendingInbox
    && a.mainShape === b.mainShape
    && a.listView === b.listView
    && a.worktrees === b.worktrees
  );
}

function createMetaBus(): MetaBus {
  let current: ActivityMetaSnapshot | null = null;
  const listeners = new Set<() => void>();
  return {
    get: () => current,
    set: (next) => {
      if (sameMeta(current, next)) return;
      current = next;
      listeners.forEach(listener => listener());
    },
    subscribe: (listener) => {
      listeners.add(listener);
      return () => { listeners.delete(listener); };
    },
  };
}

/** Active-only bridge for low-frequency hooks that do not take an `active`
 *  flag (branches, pending inbox, avatar shape, collapsed sections, worktrees).
 *  Unmounts cleanly when `!active` while keeping the Activity DOM mounted and
 *  avoiding extra commits during high-frequency execution/run updates. */
const ActivityMetaBridge = memo(function ActivityMetaBridge({
  sessionId,
  bus,
}: {
  sessionId: string | null;
  bus: MetaBus;
}) {
  const conversationBranches = useConversationBranches(sessionId);
  const pendingInbox = usePendingInbox();
  const mainShape = useConversationAgentShape(sessionId);
  const listView = useActivityView();
  const worktrees = useSessionWorktrees(sessionId);
  const snapshot = useMemo<ActivityMetaSnapshot>(
    () => ({ conversationBranches, pendingInbox, mainShape, listView, worktrees }),
    [conversationBranches, pendingInbox, mainShape, listView, worktrees],
  );
  useLayoutEffect(() => {
    bus.set(snapshot);
  }, [bus, snapshot]);
  return null;
});

/** Lazy-mount, never-unmount shell: before first visit returns null (zero DOM
 *  or subscriptions). After first visit keeps the Activity DOM mounted under
 *  `.right-view`'s `content-visibility: hidden` (preserving collapse fades and
 *  eliminating warm remount stalls) while unmounting `ActivityMetaBridge` and
 *  detaching store subscriptions when `!active`. */
export const RunningPanel = memo(function RunningPanel({ active, sessionId, resetSignal }: { active: boolean; sessionId: string | null; resetSignal?: number }) {
  const [everOpened, setEverOpened] = useState(active);
  if (active && !everOpened) setEverOpened(true);
  if (!everOpened) return null;
  return <RunningPanelShell active={active} sessionId={sessionId} resetSignal={resetSignal} />;
});

function RunningPanelShell({ active, sessionId, resetSignal }: { active: boolean; sessionId: string | null; resetSignal?: number }) {
  // Freeze sessionId while hidden so switching conversations on another tab
  // causes zero re-renders or WorkChart remounts until Activity becomes active.
  const [shownSessionId, setShownSessionId] = useState(sessionId);
  if (active && shownSessionId !== sessionId) setShownSessionId(sessionId);
  const [metaBus] = useState(createMetaBus);
  return <>
    {active ? <ActivityMetaBridge sessionId={sessionId} bus={metaBus} /> : null}
    <RunningPanelReady active={active} sessionId={shownSessionId} resetSignal={resetSignal} metaBus={metaBus} />
  </>;
}

const RunningPanelReady = memo(function RunningPanelReady({
  active,
  sessionId,
  resetSignal,
  metaBus,
}: {
  active: boolean;
  sessionId: string | null;
  resetSignal?: number;
  metaBus: MetaBus;
}) {
  const meta = useSyncExternalStore(metaBus.subscribe, metaBus.get, metaBus.get);
  if (!meta) return null;
  return <RunningPanelView active={active} sessionId={sessionId} resetSignal={resetSignal} meta={meta} />;
});

const RunningPanelView = memo(function RunningPanelView({
  active,
  sessionId,
  resetSignal,
  meta,
}: {
  active: boolean;
  sessionId: string | null;
  resetSignal?: number;
  meta: ActivityMetaSnapshot;
}) {
  const { text } = useTranslation();
  const { conversationBranches, pendingInbox, mainShape, listView, worktrees } = meta;
  const [opened, setOpened] = useState<OpenedPage>(null);
  // One page at a time, opened from level 1 and tied to its conversation.
  const page = opened && opened.sessionId === sessionId ? opened.target : null;
  // The chart reads the branches worth a row: the checked-out one, then the
  // newest. With one branch the main agent is the whole conversation and
  // none is named; with more, each branch the reader made is a main agent of
  // its own, holding the runs on that branch. One the runtime opened is not
  // the reader's: it gets no row, and its runs count as the checked-out one's.
  const chartBranches = useMemo(() => {
    const reader = conversationBranches.filter(branch => !branch.runtimeStarted);
    if (reader.length < 2) return null;
    return [...reader].sort((a, b) => Number(b.active) - Number(a.active) || (b.updatedAt ?? 0) - (a.updatedAt ?? 0)).slice(0, CHART_BRANCHES);
  }, [conversationBranches]);
  const askedBranches = useMemo<readonly ExecutionBranch[]>(() => {
    if (!chartBranches) return NO_BRANCHES;
    const runtime = conversationBranches.filter(branch => branch.runtimeStarted)
      .sort((a, b) => (b.updatedAt ?? 0) - (a.updatedAt ?? 0)).slice(0, RUNTIME_BRANCHES).map(branch => branch.head);
    return chartBranches.map(branch => ({ key: branch.branchId || branch.head, heads: branch.active ? [branch.head, ...runtime] : [branch.head] }));
  }, [chartBranches, conversationBranches]);
  // Only what is still open is read here: what ended is told by the chart's
  // runs, and an open run reads its own record.
  const state = useExecutionDebugger(active, sessionId, { inspect: false, branches: askedBranches });
  const processes = useManagedProcesses(active, sessionId, page?.kind === "program" ? page.processId : null);
  const { work: ongoing, refresh: refreshOngoing } = useConversationWork(active, sessionId);
  const [copied, setCopied] = useState<string | null>(null);
  const conversationTitle = useGatedStore(active, useSessionStore, s => (sessionId ? s.conversations[sessionId]?.title : undefined) || "");
  // A conversation whose turns left no execution record still has its main
  // agent: resting, its row reads the conversation's last activity.
  const conversationUpdatedAt = useGatedStore(active, useSessionStore, s => (sessionId ? s.conversations[sessionId]?.updated_at : undefined) ?? null);
  // Questions and approvals are answered in the chat's input box, which
  // shows each one with its choices; Activity says what is asked and goes there.
  const allDecisions = useGatedStore(active, useSessionStore, s => s.pendingDecisions);
  const selectedBranchId = useGatedStore(active, useSessionStore, s => (sessionId ? s.composerSettingsBySession[sessionId]?.active_branch_id ?? null : null));
  const selectedProjectId = useGatedStore(active, useSessionStore, s => (sessionId ? s.conversations[sessionId]?.project_id ?? null : null));
  const [programsShown, setProgramsShown] = useState(PAGE);
  const reducedMotion = usePrefersReducedMotion();
  const drawerMs = reducedMotion ? 0 : DRAWER_MS;
  const drawerFadeMs = reducedMotion ? 0 : DRAWER_FADE_MS;
  // What only the server knows of the helpers: stalled, queued, what they cost.
  const roster = useAgentRoster(active, sessionId, askedBranches);
  // The conversation's tasks as their newest replies left them: the chart's rows.
  const taskSegments = useGatedStore(active, useTaskStore, s => (sessionId ? s.segmentsBySession[sessionId] : undefined) ?? NO_SEGMENTS);
  const chartTasks = useMemo(() => {
    const newest = new Map<string, TaskSegment>();
    for (const segment of taskSegments) if (!segment.legacy && (newest.get(segment.taskId)?.updatedAt ?? -1) <= segment.updatedAt) newest.set(segment.taskId, segment);
    return new Map<string, WorkTask>([...newest].map(([id, segment]) => {
      const steps = segment.steps.filter(step => step.status !== "dropped");
      return [id, { title: segment.title, done: steps.filter(step => step.status === "completed").length, total: steps.length }];
    }));
  }, [taskSegments]);
  const chartBox = useRef<HTMLDivElement>(null);
  const chartMemory = useRef<WorkChartMemory | null>(null);
  const levelOneReturn = useRef<LevelOneReturn>({ scrollTop: 0, opener: -1, focus: false });
  const [stopping, setStopping] = useState(false);
  const [pending, setPending] = useState<string | null>(null);
  const [actionError, setActionError] = useState<string | null>(null);
  // Level 1 leaves the document while a page rests over it; its scroll and
  // opener come back with it. A page slides in over it and off again.
  const levelOneScroll = useRef<HTMLDivElement>(null);
  const slide = usePageSlide(() => setOpened(null));
  const { cut: cutSlide, leave: leaveSlide } = slide;
  const overviewShown = !page || slide.beneath;
  // Read here, not in the chart: the runs stay while a page rests over the overview.
  const { runsByHead: chartRuns, loaded: chartRead } = useWorkRuns(sessionId ?? "", chartBranches ? chartBranches.map(branch => branch.head) : MAIN_HEAD, active && overviewShown);

  const [prevSessionId, setPrevSessionId] = useState<string | null>(sessionId);
  if (prevSessionId !== sessionId) {
    setPrevSessionId(sessionId);
    setProgramsShown(PAGE);
  }
  const lastEffectSession = useRef<string | null>(null);
  useEffect(() => {
    if (lastEffectSession.current !== null && lastEffectSession.current !== sessionId) {
      cutSlide();
      chartMemory.current = null;
      levelOneReturn.current = { scrollTop: 0, opener: -1, focus: false };
    }
    lastEffectSession.current = sessionId;
  }, [sessionId, cutSlide]);
  useLayoutEffect(() => {
    const element = levelOneScroll.current;
    // Only restore a non-zero saved scroll offset while the Activity view is
    // actually active. Unconditionally writing `scrollTop = 0` on mount or
    // hidden session switches forces a synchronous layout pass on every tab open.
    const savedScrollTop = levelOneReturn.current.scrollTop;
    if (active && overviewShown && element && savedScrollTop > 0) {
      element.scrollTop = savedScrollTop;
    }
  }, [active, overviewShown]);
  useLayoutEffect(() => {
    const element = levelOneScroll.current;
    const saved = levelOneReturn.current;
    if (page || !element || !saved.focus) return;
    saved.focus = false;
    const buttons = element.querySelectorAll<HTMLElement>("button");
    (buttons[saved.opener] ?? buttons[0])?.focus({ preventScroll: true });
  }, [page]);
  // Clicking Activity in the rail while already on it returns to level 1.
  useEffect(() => {
    if (!resetSignal) return;
    levelOneReturn.current.focus = false;
    leaveSlide();
  }, [resetSignal, leaveSlide]);
  useEffect(() => { setActionError(null); }, [page]);
  const toggleRoomsCollapse = useCallback(() => toggleActivitySection("rooms"), []);
  const handleOpenRoomMember = useCallback(
    (destSessionId: string, branchHead?: string | null, split?: boolean) => {
      void (async () => {
        const { openSessionAtBranch } = await import("@/lib/runtime-bridge/session/conversations");
        await openSessionAtBranch(destSessionId, branchHead, {
          currentSessionId: sessionId,
          split,
        });
      })();
    },
    [sessionId],
  );
  // What was read draws, and a new read replaces it in place without a word;
  // a read that fails leaves it there and is tried again behind it.

  if (!sessionId) return <SidebarNotice>{text("Select or start a conversation to view what it runs.", "选择或开始一个对话，查看它运行的内容。")}</SidebarNotice>;

  const agents = openAgents({
    executions: state.executions, programs: processes.items.filter(programLive), calls: processes.calls ?? [], facts: roster.agents,
    approvals: new Set(allDecisions.flatMap(entry => entry.sessionId === sessionId && entry.kind === "approval" && entry.executionId ? [entry.executionId] : [])),
  });
  const now = Date.now() / 1000;
  const open = (next: View) => {
    const target = pageFor(next);
    const element = levelOneScroll.current;
    if (element) levelOneReturn.current = { scrollTop: element.scrollTop, opener: [...element.querySelectorAll("button")].indexOf(document.activeElement as HTMLButtonElement), focus: false };
    slide.enter();
    setOpened({ sessionId, target });
  };
  const mainName = text("Main agent", "主 Agent");
  // ---- the main agent, one per branch -------------------------------------
  const readerBranches = conversationBranches.filter(branch => !branch.runtimeStarted);
  const scopes: ActivityScope[] = readerBranches.length > 1
    ? readerBranches.map(branch => ({ key: branch.branchId || branch.head, branchId: branch.branchId, head: branch.head, active: branch.active, color: branch.color, updatedAt: branch.updatedAt,
      name: branch.name || text("Unnamed branch", "未命名分支") }))
    : [{ key: "main", head: null, name: mainName, active: true, color: null, updatedAt: conversationUpdatedAt }];
  const chartScopes: WorkChartScope[] = chartBranches
    ? chartBranches.map(branch => ({ key: branch.branchId || branch.head, head: branch.head, name: branch.name || text("Unnamed branch", "未命名分支"), color: branch.color, current: branch.active }))
    : [{ key: "main", head: null, name: mainName, color: null, current: true }];
  // Before the conversation has a run there is nothing to chart: the main agent is one row in its place.
  const hasChart = chartRuns.some(runs => runs.length > 0);
  const scopeOf = (key: string) => scopes.find(scope => scope.key === key) ?? scopes.find(scope => scope.active) ?? scopes[0];
  /** The open question or approval an execution is waiting on, if the chat has it. */
  function decisionFor(executionId: string) {
    return allDecisions.find(entry => entry.sessionId === sessionId && entry.executionId === executionId);
  }
  /** Bring the chat's card for this decision into view, with its first choice focused. */
  function answerInChat(decisionId: string) {
    const card = [...document.querySelectorAll<HTMLElement>("[data-decision-output]")]
      .find(node => node.getAttribute("data-decision-output") === decisionId);
    if (!card) { useSessionStore.getState().focusComposer(); return; }
    card.scrollIntoView({ block: "nearest", behavior: "smooth" });
    card.querySelector<HTMLElement>("button:not([disabled]), input:not([disabled]), textarea:not([disabled])")?.focus({ preventScroll: true });
  }

  /** Check out a branch, the same as clicking it in the Branches panel. */
  function switchTo(head: string, branchId?: string) {
    if (sessionId) void switchBranch(sessionId, head, branchId);
  }

  async function openConversationHead(
    destSessionId: string,
    targetHead?: string | null,
    split?: boolean,
  ) {
    const { openSessionAtBranch } = await import("@/lib/runtime-bridge/session/conversations");
    await openSessionAtBranch(destSessionId, targetHead, {
      currentSessionId: sessionId,
      split,
    });
  }

  /** Show a sub-agent's conversation in the chat, as its card's Switch/Open does. */
  function openAgentConversation(
    jobId: string,
    knownHead?: string | null,
    targetSessionId?: string | null,
  ) {
    const destSessionId = targetSessionId || sessionId!;
    const same = destSessionId === sessionId;
    const headId =
      (same ? state.execution(jobId)?.display?.assistant_message_id : undefined) ??
      knownHead ??
      state.execution(jobId)?.display?.assistant_message_id ??
      undefined;
    void (async () => {
      const target =
        (await loadSubAgentTranscript(destSessionId, jobId, { jobId, headId })) || headId;
      if (!target && same) return;
      await openConversationHead(destSessionId, target);
    })();
  }

  /** Stop every helper that is still going. */
  async function stopAll(items: ExecutionSnapshot[]) {
    if (!items.length || stopping) return;
    setStopping(true);
    showToast(text("Stop requested. Cancelling the current operation…", "已请求停止，正在取消当前操作…"));
    try {
      await Promise.allSettled(items.map(item => postExecutionCommand(buildExecutionCommand(item, "cancel", newCommandId()))));
    } finally { setStopping(false); }
  }

  // ---- rows ----------------------------------------------------------------
  function programRow(item: ManagedProcess): ReactNode {
    const look = progressLook(item.progress, text);
    const active = programLive(item);
    // A running program always shows a bar (sweeping when the amount is
    // unknown); a finished one keeps its bar only if it reported progress.
    const bar = active || look?.fraction != null
      ? <span className="block m-[5px_0_2px]"><ProgressBar fraction={look?.fraction ?? null} tone={programBarTone(item, look)}
        note={active ? look?.eta && text(`${look.eta} left`, `剩 ${look.eta}`) : item.ended_at != null ? formatElapsed(item.ended_at - item.started_at, text) : null} /></span>
      : null;
    return <Row key={`program:${item.id}`} glyph={<Glyph name="code-square" tone="shell" large />} title={programTitle(item, text)}
      sub={commandLine(item)} status={programStatus(item, look, now, text)} tone={programTone(item)} extra={bar}
      onOpen={() => open({ kind: "program", id: item.id })} />;
  }
  // ---- what the conversation does on its own ---------------------------------
  const alwaysOn = ongoing?.always_on.enabled ? ongoing.always_on : null;
  const openItems = (ongoing?.open_work ?? []).filter(item => item.status === "open");
  const routines = ongoing?.routines ?? [];
  /** The always-on row: what it is doing, else when it wakes next. */
  function alwaysStatus(): { label: string; tone: Tone } {
    if (!alwaysOn) return { label: "", tone: "muted" };
    if (alwaysOn.running) return { label: text("Working now", "正在工作"), tone: "run" };
    const next = alwaysOn.next_wake_at
      ? alwaysOn.quiet_now
        ? text(`Quiet hours · next wake ${when(alwaysOn.next_wake_at, text)}`, `安静时段 · 下次唤醒 ${when(alwaysOn.next_wake_at, text)}`)
        : text(`Next wake ${when(alwaysOn.next_wake_at, text)}`, `下次唤醒 ${when(alwaysOn.next_wake_at, text)}`)
      : text("Joins on its next use", "下次使用后加入");
    const goal = alwaysOn.goal ? goalStatusLabel(alwaysOn.goal.status, text) : "";
    // A paused budget or an interrupted check-in is what the reader needs to see first.
    const held = alwaysOn.last_wake?.outcome === "budget" || alwaysOn.last_wake?.outcome === "interrupted"
      ? outcomeLabel(alwaysOn.last_wake.outcome, text) : "";
    return { label: [held || goal, next].filter(Boolean).join(" · "), tone: alwaysOn.last_wake?.outcome === "interrupted" ? "warn" : "muted" };
  }
  function pendingRow(item: PendingItem): ReactNode {
    return <Row key={`pending:${item.session_id}:${item.report_id}`}
      // A scheduled task's result wears the task's calendar, as on the Tasks page's Inbox.
      glyph={item.task_id
        ? <Glyph name="calendar" tone="plan" large />
        : <span className="grid size-[22px] flex-none place-items-center"><AgentAvatarById agentId={item.agent_id} size={20} /></span>}
      title={item.title} status={[reportKindTag(item.kind, text), item.task_id ? text("Scheduled task", "定时任务") : item.agent_name, when(item.at, text)].join(" · ")}
      tone={item.kind === "approval" ? "warn" : "muted"} onOpen={() => openPendingItem(item)} />;
  }
  function openWorkRow(item: OpenWorkItem): ReactNode {
    return <Row key={`work:${item.id}`} glyph={<Glyph name="checklist" tone="plan" large />} title={item.text}
      status={[item.status === "done" ? text("Done", "已完成") : text("Open", "未完成"), when(item.updated_at, text)].join(" · ")}
      tone={item.status === "done" ? "ok" : "muted"} onOpen={() => open({ kind: "work", id: item.id })} />;
  }
  /** A scheduled task: one that runs a prompt is one row with its runs in short. */
  function routineRow(task: Routine): ReactNode {
    if (isAgentTask(task)) return <TaskRow key={`task:${task.id}`} task={task} text={text} onOpen={() => open({ kind: "task", id: task.id })} />;
    return <Row key={`routine:${task.id}`} glyph={<Glyph name={task.type === "webhook" ? "link" : "calendar"} tone="plan" large />}
      title={task.title} sub={task.watch} tone={task.runs?.[0]?.status === "failed" ? "warn" : "muted"}
      status={[routineSchedule(task, text), task.runs?.[0] && routineRunLabel(task.runs[0], text)].filter(Boolean).join(" · ")}
      onOpen={() => open({ kind: "routine", id: task.id })} />;
  }
  async function act(run: () => Promise<unknown>, failed: string, key?: string) {
    setPending(key ?? "act"); setActionError(null);
    try { await run(); refreshOngoing(); return true; }
    catch (cause) { setActionError(`${failed} ${cause instanceof Error ? cause.message : ""}`.trim()); return false; }
    finally { setPending(null); }
  }
  async function copy(key: string, value: string) {
    if (await copyText(value)) { setCopied(key); setTimeout(() => setCopied(current => current === key ? null : current), 1500); }
  }

  // ---- second-level pages -------------------------------------------------------
  const scopeTitle: ActivityPanelContext["scopeTitle"] = scope => scope.head ? scope.name : conversationTitle || mainName;
  const waitingFor: ActivityPanelContext["waitingFor"] = item => {
    const asked = item.status === "paused" ? decisionFor(item.execution_id) : undefined;
    if (asked) {
      const decision = inReadersLanguage(asked, text);
      const approval = decision.kind === "approval";
      return {
        answerLabel: approval ? text("Review in chat", "去聊天里授权") : text("Answer in chat", "去聊天里回答"),
        question: decision.prompt || decision.questions?.[0]?.prompt || "",
        choices: decision.options?.length ? decision.options : decision.questions?.[0]?.options ?? [],
        waitLabel: waitWords(approval ? "approval" : "answer", text),
        approval,
      };
    }
    if (item.status === "paused" && item.reason_code === "wait_open") return { answerLabel: "", question: "", choices: [], waitLabel: waitWords("answer", text) };
    return null;
  };
  const context: ActivityPanelContext = {
    sessionId, text, now, active,
    connected: state.connection.state === "connected",
    controller: state, processes, work: ongoing, refreshWork: refreshOngoing,
    scopes, scopeOf, scopeTitle, waitingFor,
    answerInChat: item => {
      const decision = decisionFor(item.execution_id);
      if (decision) answerInChat(decision.id); else useSessionStore.getState().focusComposer();
    },
    switchTo: scope => { if (scope.head) switchTo(scope.head, scope.branchId); },
    openAgentConversation,
    alwaysStatus, act, pendingKey: pending, actionError, copy: (key, value) => void copy(key, value), copiedKey: copied,
    close: () => { levelOneReturn.current.focus = true; slide.leave(); },
    pull: slide.pull,
  };
  const pageLayer: ReactNode = page ? <div ref={slide.layer} className={styles.page}><ActivityPage key={JSON.stringify(page)} target={page} context={context} /></div> : null;

  // ---- overview ----------------------------------------------------------------
  // Messages live in the chat, and the agents are on the chart.
  // Programs and commands lists what they run in a shell.
  // The background programs going now, newest first. One that ended leaves
  // at once, failed or not, as in Claude Code and Codex: the agent has its
  // result, and the chat keeps every command. A command the agent waits on
  // is read in the chat and on the chart's message, not here.
  const work = processes.items.filter(programLive).sort((a, b) => b.started_at - a.started_at);
  /** One overview group: its header folds the rows under it. Until its
   *  data is read it stays folded and does not open. */
  const section = (key: string, name: ReactNode, rows: ReactNode, ready = true, actions?: ReactNode) => {
    const collapsed = !ready || listView.collapsed.includes(key);
    return <div className="group/sec">
      <SectionHeader name={name} className={styles.sectionHeader} collapsible collapsed={collapsed} actions={actions}
        onToggle={() => { if (ready) toggleActivitySection(key); }} />
      {!collapsed && rows}
    </div>;
  };
  // Every group, header included, appears only when it has something in it.
  const programsReady = Boolean(state.fetchedAt) && processes.loaded;
  const scheduledReady = ongoing != null;
  // ---- the agents on the chart ----------------------------------------------
  // The branches asked about begin with the checked-out one.
  const currentScope = scopes.find(scope => scope.key === askedBranches[0]?.key) ?? scopes[0];
  // What each main agent holds, worked out once for every glyph that asks.
  const holds = new Map((scopes.length > 1 ? askedBranches.map(branch => branch.key) : [currentScope.key])
    .map(key => [key, agents.mainAgent(scopes.length > 1 ? key : null)]));
  const connected = state.connection.state === "connected";
  /** What a glyph on the chart says and does: a main agent's by its branch, a sub-agent's by its job. */
  const chartMarks: AgentMarks = agent => {
    if (agent.sub) {
      // One still going is in the roster; the chart's runs tell of one that ended.
      const ended = agent.event?.agent_status ? agent.event : null;
      const facts: RosterFacts | null = (agent.key ? roster.agents[agent.key] : null)
        ?? (ended ? { agent_status: ended.agent_status!, queued: ended.queued ?? false, usage: ended.usage ?? null } : null);
      const cost = rosterCost(facts);
      const status = agent.key ? agents.statusOf(agent.key, facts, agent.event?.failed ? "err" : "rest") : "idle";
      return {
        tip: [
          agent.name, status !== "idle" ? rosterBadgeWords(status, text) : "",
          cost !== null ? fmtUsd(cost, text) : "", usageTip(facts, text),
        ].filter(Boolean).join(" · "),
        waiting: agent.key ? Math.max(agents.waitsUnder(agent.key), rosterNeedsReader(status) ? 1 : 0) : 0,
        onOpen: agent.key
          ? () =>
              openAgentConversation(
                agent.key!,
                agent.event?.conversation?.head_id,
                agent.event?.conversation?.session_id,
              )
          : undefined,
      };
    }
    const scope = scopes.find(entry => entry.key === agent.key);
    const held = scope && holds.get(scope.key);
    if (!scope || !held) return { tip: agent.name, waiting: 0 };
    const { waiting, stoppable } = held;
    const cost = costOf(roster.costs.get(scope.head ? scope.key : ""));
    const tree = branchWorktree(worktrees.rows, scope.branchId ?? (scope.active ? selectedBranchId : null));
    const files = tree && isOpen(tree) ? changedFiles(tree) : null;
    return {
      tip: [
        scope.name, scope.head && scope.active ? text("Current", "当前") : "",
        waiting > 0 ? text(`${waiting} waiting for you`, `${waiting} 项需要你处理`) : "",
        cost !== null ? text(`sub-agents ${fmtUsd(cost, text)}`, `子 Agent ${fmtUsd(cost, text)}`) : "",
        files !== null ? text(`${files} ${files === 1 ? "file" : "files"} in worktree`, `worktree 中 ${files} 个文件`) : "",
      ].filter(Boolean).join(" · "),
      waiting,
      onOpen: () => open({ kind: "main", id: scope.key }),
      stop: stoppable.length ? { busy: stopping || !connected, run: () => void stopAll(stoppable) } : undefined,
    };
  };
  const stoppableScopes = [...holds].filter(([, held]) => held.stoppable.length > 0).map(([key]) => key);
  // Before its first run the main agent is one row where the chart will be:
  // its page is there from the start. Nothing is said while the runs are read.
  const mainRow = (): ReactNode => {
    const { waiting, since, call } = holds.get(currentScope.key)!;
    const began = since ?? call?.started_at;
    const doing = !call ? text("Running", "正在运行")
      : call.name === "agent" ? text("Waiting for a sub-agent", "等待子 Agent")
        : `${text("Running", "正在运行")} ${call.description || call.name}`;
    const always = alwaysOn ? alwaysStatus() : null;
    // Resting, it says when it wakes next, else when the conversation was last used.
    const look: { label: string; tone: Tone } = began != null ? { label: `${doing} · ${duration(now - began, text)}`, tone: "run" }
      : always ? { label: `${text("Always-on", "常驻")} · ${always.label.charAt(0).toLowerCase()}${always.label.slice(1)}`, tone: always.tone }
        : { label: currentScope.updatedAt ? when(currentScope.updatedAt, text) : text("No runs yet", "还没有运行记录"), tone: "muted" };
    return <Row glyph={<AgentGlyph shape={mainShape} color={currentScope.color} />} title={currentScope.name} count={waiting}
      status={look.label} tone={look.tone}
      onOpen={() => open({ kind: "main", id: currentScope.key })}
      onIntent={() => prefetchActivityRuns(sessionId, { kind: "branch", head: currentScope.head }, true)} />;
  };
  // Messages are sent from the branch the reader is on.
  const outgoing: OutgoingSend[] = roster.outgoing;
  return <>{overviewShown ? <section ref={slide.under} className={styles.panel} aria-label={text("Conversation activity", "对话运行记录")} inert={Boolean(page)}>
    <div ref={levelOneScroll} className={`${styles.scroll} ${hasChart ? "max-h-[50%] flex-none" : "flex-1"} min-h-0 overflow-y-auto p-[0_8px_8px]`}>
      {pendingInbox.items.length > 0 && section("pending",
        text(`Waiting for you · ${pendingInbox.items.length}`, `需要你处理 · ${pendingInbox.items.length}`),
        pendingInOrder(pendingInbox.items).map(pendingRow))}
      {!hasChart && chartRead ? mainRow() : null}
      {outgoing.length > 0 && section("sent", text("Sent messages", "发出的消息"), outgoing.map(send => <RosterRow key={`out:${send.job_id}`} outgoing name={send.to} indent={0} text={text}
        status={send.status === "waiting" ? "waiting" : send.status === "relaying" ? "relaying" : rosterStatus("run", { agent_status: send.status, queued: false, usage: null })}
        onOpen={(e) => void openConversationHead(send.to_session, send.to_head, Boolean(e?.metaKey || e?.ctrlKey))} />))}
      {active && overviewShown ? (
        <Suspense fallback={null}>
          <RoomsSection
            active={active && overviewShown}
            sessionId={sessionId}
            projectId={selectedProjectId}
            collapsed={listView.collapsed.includes("rooms")}
            onToggleCollapse={toggleRoomsCollapse}
            onOpenMember={handleOpenRoomMember}
            sectionHeaderClassName={styles.sectionHeader}
          />
        </Suspense>
      ) : null}
      <MotionDrawer open={work.length > 0} slidePx={0} scaleFrom={1} openMs={drawerMs} closeMs={drawerMs} fadeOutMs={drawerFadeMs}>
        {section("programs", text("Programs and commands", "程序和命令"), <>
          <ProgramDrawerRows items={work.slice(0, programsShown)} reducedMotion={reducedMotion} renderRow={programRow} />
          {work.length > programsShown && <Button type="button" variant="link" size="xs" onClick={() => setProgramsShown(value => value + 50)}>
            {text(`Show ${Math.min(50, work.length - programsShown)} earlier`, `显示更早的 ${Math.min(50, work.length - programsShown)} 个`)}
          </Button>}
        </>, programsReady)}
      </MotionDrawer>
      {openItems.length > 0 && section("open-work", text("Open work", "未完成事项"), openItems.map(openWorkRow))}
      {routines.length > 0 && section("scheduled", text("Scheduled tasks", "定时任务"), routines.map(routineRow), scheduledReady)}
    </div>
    {hasChart ? <div className="flex min-h-0 flex-1 flex-col px-2">
      <WorkChart key={sessionId} scopes={chartScopes} runsByHead={chartRuns} tasks={chartTasks} context={context} box={chartBox} memory={chartMemory} mainShape={mainShape} reportName={run => reportNameForRun(run, context)}
        marks={chartMarks} stoppable={stoppableScopes} nextWake={nextWakeOf(ongoing, currentScope.active, text)} onOpenNextWake={() => open({ kind: "main", id: currentScope.key })} />
    </div> : null}
  </section> : null}{pageLayer}</>;
});
