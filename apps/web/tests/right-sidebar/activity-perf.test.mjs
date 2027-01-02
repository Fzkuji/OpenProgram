/**
 * WP-R3 regression suite: Right Sidebar Activity Tab 120Hz+/240Hz+ drag,
 * idle pause, and GPU-composited motion.
 *
 * Covers:
 * 1. CSS & PostCSS AST contracts (container queries, containment, zero
 *    box-shadow/width transitions, MotionDrawer instead of Framer Motion).
 * 2. Idle pause when `active === false` (RunningPanel unmounts subscribers
 *    while preserving `#104` collapse fade during `viewportMoving()`;
 *    WorkChart runs zero 1s timers and zero streaming `doings` scans).
 * 3. WorkChart CSS `--chart-cols` threshold-only updates (1↔2↔3), zero
 *    per-pixel `--chart-col` writes or `clientWidth` reads during drag,
 *    `data-scrollbar="none"`, and `viewportMoving()` observer gating.
 * 4. ActivityPageFrame pure-CSS container math (0 CSS var writes per drag
 *    frame, `data-both` flip only at V >= 528px, `data-scrollbar="none"`),
 *    ActivityKeyValue observer gating, and narrowed `useActivityPageKeys`
 *    MutationObserver (`{ childList, subtree }` + `op:activity-rows-revealed`).
 * 5. ProgressBar GPU `transform: scaleX(...)` determinate bar.
 */
import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import { afterEach, describe, test } from "node:test";
import { join } from "node:path";
import { fileURLToPath } from "node:url";
import postcss from "postcss";

import { installLoader, STUBS, webRoot } from "../_support/load.mjs";
import { installDom, render, resizeObservers, setRect } from "../_support/dom.mjs";

const rootDir = fileURLToPath(webRoot);
const readSource = (rel) => readFileSync(join(rootDir, rel), "utf8");

globalThis.__activityHookCalls = {
  debugger: 0,
  processes: 0,
  work: 0,
  inbox: 0,
  roster: 0,
  workRuns: 0,
  branches: 0,
  worktrees: 0,
};

installLoader({
  stubs: {
    "@/lib/i18n": STUBS.i18n,
    "@/components/ui/tooltip": [
      "import { createElement as h, Fragment } from 'react';",
      "export const HoverTip = ({ children }) => h(Fragment, null, children);",
      "export const TipBody = ({ title }) => title;",
    ].join("\n"),
    "@/components/agents/agent-avatar": [
      "export const AgentAvatarById = () => null;",
      "export const useConversationAgentShape = () => 'cloud';",
    ].join("\n"),
    "@/lib/execution/use-execution-debugger": [
      "export const useExecutionDebugger = () => {",
      "  globalThis.__activityHookCalls.debugger += 1;",
      "  return { executions: [], total: 0, fetchedAt: 0, connection: { state: 'connected' }, showEarlier() {}, execution: () => null };",
      "};",
    ].join("\n"),
    "@/lib/execution/use-managed-processes": [
      "export const useManagedProcesses = () => {",
      "  globalThis.__activityHookCalls.processes += 1;",
      "  return { items: [], calls: [], detail: null };",
      "};",
    ].join("\n"),
    "@/lib/chat/conversation-work": [
      "export const isAgentTask = () => false;",
      "export const useConversationWork = () => {",
      "  globalThis.__activityHookCalls.work += 1;",
      "  return { work: { open: [], routines: [], always_on: { enabled: false } }, refresh() {} };",
      "};",
      "export const addReportPreference = async () => {};",
      "export const dontReportText = () => '';",
      "export const removeReportPreference = async () => {};",
      "export const wakeConversation = async () => {};",
    ].join("\n"),
    "@/lib/agents/pending-inbox": [
      "export const usePendingInbox = () => {",
      "  globalThis.__activityHookCalls.inbox += 1;",
      "  return { items: [], loaded: true };",
      "};",
      "export const pendingInOrder = (items) => items;",
      "export const openPendingItem = () => {};",
    ].join("\n"),
    "@/lib/worktrees/session-worktrees": [
      "const empty = { rows: [] };",
      "export const useSessionWorktrees = () => {",
      "  globalThis.__activityHookCalls.worktrees += 1;",
      "  return empty;",
      "};",
    ].join("\n"),
    "@/lib/format-utils/toast": "export const showToast = () => {};",
  },
  replace: {
    "/components/right-sidebar/running/use-agent-roster.ts": [
      "const emptyRoster = { agents: {}, costs: new Map(), outgoing: [] };",
      "export const useAgentRoster = () => {",
      "  globalThis.__activityHookCalls.roster += 1;",
      "  return emptyRoster;",
      "};",
    ].join("\n"),
    "/components/right-sidebar/running/runs/use-work-runs.ts": [
      "export const useWorkRuns = () => {",
      "  globalThis.__activityHookCalls.workRuns += 1;",
      "  return globalThis.__mockWorkRuns ?? { runsByHead: [], loaded: true };",
      "};",
    ].join("\n"),
    "/components/right-sidebar/use-conversation-branches.ts": [
      "export const useConversationBranches = () => {",
      "  globalThis.__activityHookCalls.branches += 1;",
      "  return [];",
      "};",
    ].join("\n"),
    "/components/right-sidebar/running/pages/always-on-row.tsx":
      "export const AlwaysOnRow = () => null; export const ReportInside = () => null; export const reportForRun = () => false; export const reportNameForRun = () => null;",
    "/components/right-sidebar/running/pages/program-page.tsx": "export const ProgramPage = () => null;",
    "/components/right-sidebar/running/pages/command-page.tsx": "export const CommandPage = () => null;",
    "/components/right-sidebar/running/pages/scheduled-task-page.tsx": "export const ScheduledTaskPage = () => null;",
    "/components/right-sidebar/running/pages/open-work-page.tsx": "export const OpenWorkPage = () => null;",
    "/components/right-sidebar/running/pages/task-runs-page.tsx": "export const TaskRunsPage = () => null;",
  },
});

const window = installDom({ pathname: "/s/chat-perf" });

const mutationObserveCalls = [];
class TrackingMutationObserver {
  constructor(callback) {
    this.callback = callback;
    this.records = [];
  }
  observe(target, options) {
    this.target = target;
    this.options = options ?? {};
    mutationObserveCalls.push({ observer: this, target, options: this.options });
  }
  disconnect() {
    this.target = null;
  }
}
globalThis.MutationObserver = TrackingMutationObserver;
window.MutationObserver = TrackingMutationObserver;
globalThis.CSS ??= { escape: (value) => String(value) };

// Let Element.prototype.animate succeed smoothly in linkedom when WorkChart glides.
window.HTMLElement.prototype.animate ??= function animate() {
  return {
    cancel() {},
    finish() {},
    finished: Promise.resolve(),
  };
};

const { act, createElement: h, useRef } = await import("react");
const { RunningPanel } = await import("../../components/right-sidebar/running/running-panel.tsx");
const { WorkChart } = await import("../../components/right-sidebar/running/agent-chart/agent-chart.tsx");
const { ActivityPageFrame } = await import("../../components/right-sidebar/running/pages/activity-page.tsx");
const { ActivityKeyValue, ActivityPanelReact, ActivityRowStoreReact, createActivityRowStore } =
  await import("../../components/right-sidebar/running/pages/activity-page-row.tsx");
const { ACTIVITY_ROWS_REVEALED_EVENT, useActivityPageKeys } =
  await import("../../components/right-sidebar/running/pages/use-activity-page-keys.ts");
const { ProgressBar } = await import("../../components/right-sidebar/running/program-progress.tsx");
const { setRailSizing, setRailTransitioning, viewportMoving } =
  await import("../../lib/tabs/canvas/rail-motion.ts");
const { useSessionStore } = await import("../../lib/session-store/index.ts");
const { useTaskStore } = await import("../../lib/chat/transcript/task-blocks.ts");

const views = [];
const mount = async (element) => {
  const view = await render(element);
  views.push(view);
  return view;
};

const resetHookCalls = () => {
  for (const key of Object.keys(globalThis.__activityHookCalls)) {
    globalThis.__activityHookCalls[key] = 0;
  }
};

const totalHookCalls = () =>
  Object.values(globalThis.__activityHookCalls).reduce((sum, n) => sum + n, 0);

const flushPaint = async () => {
  await act(async () => {
    await new Promise((resolve) => setTimeout(resolve, 20));
    await new Promise((resolve) => setTimeout(resolve, 20));
  });
};

const basePanelContext = (active = true) => ({
  active,
  sessionId: "chat-perf",
  text: (en) => en,
  now: 1020,
  connected: true,
  close() {},
  pull: undefined,
  actionError: null,
  controller: { execution: () => null },
  processes: { items: [], calls: [], detail: null },
  waitingFor: () => null,
  answerInChat() {},
  openPage() {},
  showMore: undefined,
  inspectRun() {},
  stopSubAgent() {},
  decisions: [],
  sessionRuns: [],
  openDecision() {},
  jumpToTurn() {},
});

const defaultScopes = [{ key: "main", head: null, name: "Main", color: null, current: true }];
const defaultMarks = () => ({ tip: "Main", waiting: 0 });

const makeRunsByHead = ({ live = false } = {}) => [[
  {
    id: "run-1",
    execution_id: "exec-1",
    execution_status: live ? "running" : "completed",
    asked_by: "you",
    asked_preview: "Inspect right sidebar Activity drag",
    reply: live ? "" : "Completed audit",
    started_at: 1000,
    ended_at: live ? null : 1020,
    topic_id: "topic-1",
    topic_title: "Performance Audit",
    topic_order: 0,
    steps: [
      { kind: "step", node_id: "s1", name: "read_file", at: 1001, failed: false, input: "agent-chart.tsx", result: "ok" },
      { kind: "step", node_id: "s2", name: "read_file", at: 1003, failed: false, input: "activity-page.tsx", result: "ok" },
    ],
  },
  {
    id: "run-2",
    execution_id: "exec-2",
    execution_status: "completed",
    asked_by: "you",
    asked_preview: "Verify GPU hover opacity",
    reply: "All clear",
    started_at: 900,
    ended_at: 920,
    topic_id: "topic-2",
    topic_title: "GPU Compositor",
    topic_order: 1,
    steps: [
      { kind: "step", node_id: "s3", name: "read_file", at: 905, failed: false, input: "running-panel.tsx", result: "ok" },
    ],
  },
]];

function WorkChartHarness({ runsByHead, context }) {
  const box = useRef(null);
  const memory = useRef(null);
  return h(WorkChart, {
    scopes: defaultScopes,
    runsByHead,
    tasks: new Map(),
    context,
    box,
    reportName: () => null,
    memory,
    marks: defaultMarks,
    stoppable: [],
    nextWake: null,
    onOpenNextWake() {},
  });
}

afterEach(async () => {
  while (views.length) {
    const view = views.pop();
    await view.unmount();
  }
  mutationObserveCalls.length = 0;
  globalThis.__mockWorkRuns = null;
  resetHookCalls();
});

describe("WP-R3 CSS & PostCSS compositor and container-query contracts", () => {
  const parseDecls = (rel) => {
    const root = postcss.parse(readSource(rel));
    const rules = [];
    root.walkRules((rule) => {
      const decls = new Map();
      rule.walkDecls((decl) => decls.set(decl.prop, decl.value));
      rules.push({ selector: rule.selector, decls });
    });
    return rules;
  };

  test("agent-chart.module.css uses container-type inline-size, containment, 100cqi column width, and zero box-shadow transitions", () => {
    const rules = parseDecls("components/right-sidebar/running/agent-chart/agent-chart.module.css");
    const cols = rules.find((r) => r.selector === ".cols");
    assert.equal(cols?.decls.get("container-type"), "inline-size");
    assert.equal(cols?.decls.get("contain"), "layout style");

    const inner = rules.find((r) => r.selector === ".inner");
    assert.equal(inner?.decls.get("--chart-col"), "calc(100cqi / var(--chart-cols, 1))");

    const scrollingCell = rules.find((r) => r.selector === '.cell[data-scrolls="1"]');
    assert.equal(scrollingCell?.decls.get("contain"), "layout style");

    const blockRule = rules.find((r) => r.selector === ".block");
    assert.equal(blockRule?.decls.get("contain"), "style");
    const smallBlock = rules.find((r) => r.selector === '.block[data-small="1"]');
    assert.equal(smallBlock?.decls.get("content-visibility"), "auto");
    assert.equal(smallBlock?.decls.get("contain-intrinsic-size"), "auto 44px");
    const smallHover = rules.find((r) => r.selector.includes('.block[data-small="1"][role="button"]:hover'));
    assert.equal(smallHover?.decls.get("content-visibility"), "visible");

    for (const rule of rules) {
      const tr = rule.decls.get("transition") ?? "";
      assert.doesNotMatch(tr, /\bbox-shadow\b/, `${rule.selector} must not transition box-shadow`);
    }
    const cardAfter = rules.find((r) => r.selector === ".card::after");
    assert.equal(cardAfter?.decls.get("box-shadow"), "var(--composer-shadow-focus)");
    assert.match(cardAfter?.decls.get("transition") ?? "", /\bopacity\b/);
  });

  test("activity-page.module.css drives track geometry purely from 100cqi and eliminates box-shadow transitions", () => {
    const rules = parseDecls("components/right-sidebar/running/pages/activity-page.module.css");
    const sc = rules.find((r) => r.selector === ".sc");
    assert.equal(sc?.decls.get("container-type"), "inline-size");
    assert.equal(sc?.decls.get("contain"), "layout style");

    const track = rules.find((r) => r.selector === ".track");
    assert.equal(track?.decls.get("--V"), "100cqi");
    assert.equal(track?.decls.get("--L"), "100cqi");
    assert.equal(track?.decls.get("--track"), "calc(200cqi + 16px)");

    const bothTrack = rules.find((r) => r.selector === '.root[data-timeline="1"][data-both="1"] .track');
    assert.equal(bothTrack?.decls.get("--L"), "256px");
    assert.match(bothTrack?.decls.get("--R") ?? "", /min\(416px,\s*calc\(100cqi - 272px\)\)/);

    for (const rule of rules) {
      const tr = rule.decls.get("transition") ?? "";
      assert.doesNotMatch(tr, /\bbox-shadow\b/, `${rule.selector} must not transition box-shadow`);
    }
    assert.ok(rules.some((r) => r.selector.includes(".lc::after") && /\bopacity\b/.test(r.decls.get("transition") ?? "")));
  });

  test("running-panel uses MotionDrawer (zero framer-motion), Scroll containment, and GPU hover opacity", () => {
    const tsx = readSource("components/right-sidebar/running/running-panel.tsx");
    assert.doesNotMatch(tsx, /from\s+["']framer-motion["']/);
    assert.match(tsx, /\bMotionDrawer\b/);
    assert.match(tsx, /export const RunningPanel = memo\(/);
    assert.match(tsx, /\busePrefersReducedMotion\b/);

    const rules = parseDecls("components/right-sidebar/running/running-panel.module.css");
    const scroll = rules.find((r) => r.selector === ".scroll");
    assert.equal(scroll?.decls.get("contain"), "layout style");
    for (const rule of rules) {
      const tr = rule.decls.get("transition") ?? "";
      assert.doesNotMatch(tr, /\bbox-shadow\b/, `${rule.selector} must not transition box-shadow`);
    }
    assert.ok(rules.some((r) => r.selector.includes(".row::after") && /\bopacity\b/.test(r.decls.get("transition") ?? "")));
    assert.ok(rules.some((r) => r.selector.includes(".agentRow::after") && /\bopacity\b/.test(r.decls.get("transition") ?? "")));
    const focusVisible = rules.find((r) => r.selector === ".row:focus-visible");
    assert.equal(focusVisible?.decls.get("outline"), "1.5px solid var(--focus-ring)");
    assert.equal(focusVisible?.decls.get("outline-offset"), "-1.5px");
  });

  test("program-progress.module.css transitions GPU transform (scaleX) instead of layout width", () => {
    const rules = parseDecls("components/right-sidebar/running/program-progress.module.css");
    const fill = rules.find((r) => r.selector === ".fill");
    assert.equal(fill?.decls.get("width"), "100%");
    assert.equal(fill?.decls.get("transform-origin"), "left center");
    assert.match(fill?.decls.get("transition") ?? "", /\btransform\b/);
    for (const rule of rules) {
      const tr = rule.decls.get("transition") ?? "";
      assert.doesNotMatch(tr, /\bwidth\b/, `${rule.selector} must not transition layout width`);
    }
  });
});

describe("WP-R3 idle pause when Activity tab is inactive", () => {
  test("RunningPanel mounts zero store/data hooks when active=false and ignores store churn", async () => {
    resetHookCalls();
    const view = await mount(h(RunningPanel, { active: false, sessionId: "chat-perf" }));
    assert.equal(view.container.innerHTML, "");
    assert.equal(totalHookCalls(), 0, "inactive RunningPanel must not invoke data/store hooks");

    await act(async () => {
      useSessionStore.setState((s) => ({
        conversations: {
          ...s.conversations,
          "chat-perf": { id: "chat-perf", title: "Updated Title", updated_at: Date.now() },
        },
        pendingDecisions: [{ id: "d1", session_id: "chat-perf", kind: "approval" }],
      }));
      useTaskStore.setState((s) => ({
        segmentsBySession: {
          ...s.segmentsBySession,
          "chat-perf": [{ taskId: "t1", title: "Work", updatedAt: 1, steps: [] }],
        },
      }));
    });
    assert.equal(totalHookCalls(), 0, "store churn while inactive must cause 0 re-renders");

    await view.rerender(h(RunningPanel, { active: true, sessionId: "chat-perf" }));
    assert.ok(totalHookCalls() > 0, "activating RunningPanel mounts the live panel");
    assert.ok(view.container.querySelector(".panel"));
  });

  test("RunningPanel keeps chart DOM mounted across active toggles (0 remounts) while unmounting live store subscriptions when inactive", async () => {
    const collapseToken = Symbol("rail-collapse");
    try {
      globalThis.__mockWorkRuns = { runsByHead: makeRunsByHead({ live: false }), loaded: true };
      const view = await mount(h(RunningPanel, { active: true, sessionId: "chat-perf" }));
      const panelBefore = view.container.querySelector(".panel");
      const chartBefore = view.container.querySelector(".cols");
      assert.ok(panelBefore && chartBefore, "initial active mount renders panel and WorkChart");

      // Simulate Frame-0 right-sidebar collapse: active flips false while rail transition runs.
      setRailTransitioning(collapseToken, true);
      assert.equal(viewportMoving(), true);
      await view.rerender(h(RunningPanel, { active: false, sessionId: "chat-perf" }));
      assert.ok(
        view.container.querySelector(".panel") === panelBefore,
        "panel DOM must stay mounted during rail collapse so its fade-out stays pixel-identical (#104)",
      );

      // Even after collapse settles (or on warm tab switch), DOM stays mounted
      // under .right-view content-visibility:hidden (0 teardown/remount churn),
      // while ActivityMetaBridge unmounts and store subscriptions detach.
      setRailTransitioning(collapseToken, false);
      await flushPaint();
      assert.ok(view.container.querySelector(".panel") === panelBefore, "panel stays mounted after settle");
      assert.ok(view.container.querySelector(".cols") === chartBefore, "WorkChart stays mounted after settle");

      resetHookCalls();
      await act(async () => {
        useSessionStore.setState((s) => ({
          conversations: {
            ...s.conversations,
            "chat-perf": { id: "chat-perf", title: "After Collapse", updated_at: Date.now() },
          },
          pendingDecisions: [{ id: "d2", session_id: "chat-perf", kind: "approval" }],
        }));
        useTaskStore.setState((s) => ({
          segmentsBySession: {
            ...s.segmentsBySession,
            "chat-perf": [{ taskId: "t2", title: "More Work", updatedAt: 2, steps: [] }],
          },
        }));
      });
      // Switching conversations while Activity is hidden also causes 0 re-renders or hook calls.
      await view.rerender(h(RunningPanel, { active: false, sessionId: "other-chat" }));
      await view.rerender(h(RunningPanel, { active: false, sessionId: "chat-perf" }));
      assert.equal(totalHookCalls(), 0, "store churn and hidden session switches while inactive must invoke 0 hooks");

      // Warm re-open keeps exact same panel and WorkChart DOM nodes (0 remounts).
      await view.rerender(h(RunningPanel, { active: true, sessionId: "chat-perf" }));
      assert.ok(totalHookCalls() > 0, "re-activating remounts ActivityMetaBridge and refreshes active view");
      assert.ok(view.container.querySelector(".panel") === panelBefore, "warm re-open keeps exact same panel DOM node");
      assert.ok(view.container.querySelector(".cols") === chartBefore, "warm re-open keeps exact same WorkChart DOM node");
    } finally {
      setRailTransitioning(collapseToken, false);
    }
  });

  test("WorkChart creates 0 setInterval timers and performs 0 streaming doings scans when active=false", async () => {
    const origSetInterval = globalThis.setInterval;
    const origClearInterval = globalThis.clearInterval;
    const activeIntervals = new Set();
    let intervalsCreated = 0;
    let nextId = 9000;
    globalThis.setInterval = window.setInterval = () => {
      intervalsCreated += 1;
      const id = nextId++;
      activeIntervals.add(id);
      return id;
    };
    globalThis.clearInterval = window.clearInterval = (id) => {
      activeIntervals.delete(id);
    };

    try {
      const runs = makeRunsByHead({ live: true });
      const view = await mount(h(WorkChartHarness, {
        runsByHead: runs,
        context: basePanelContext(false),
      }));
      assert.equal(intervalsCreated, 0, "inactive WorkChart must not start 1s elapsed timer");

      // Stream tool blocks into session store while inactive: selector must stay short-circuited.
      let streamingBlocksReads = 0;
      const baseState = useSessionStore.getState();
      const origBlocks = baseState.streamingBlocks;
      Object.defineProperty(useSessionStore.getState(), "streamingBlocks", {
        configurable: true,
        get() {
          streamingBlocksReads += 1;
          return origBlocks;
        },
      });
      await act(async () => {
        useSessionStore.setState({ wsStatus: "open" });
      });
      assert.equal(streamingBlocksReads, 0, "inactive WorkChart must not scan streamingBlocks");

      // Activating with a live run starts the 1s timer; deactivating clears it.
      await view.rerender(h(WorkChartHarness, {
        runsByHead: runs,
        context: basePanelContext(true),
      }));
      assert.equal(intervalsCreated, 1, "active live WorkChart starts its 1s timer");
      assert.equal(activeIntervals.size, 1);

      await view.rerender(h(WorkChartHarness, {
        runsByHead: runs,
        context: basePanelContext(false),
      }));
      assert.equal(activeIntervals.size, 0, "deactivating WorkChart clears its 1s timer");
    } finally {
      globalThis.setInterval = window.setInterval = origSetInterval;
      globalThis.clearInterval = window.clearInterval = origClearInterval;
      delete useSessionStore.getState().streamingBlocks;
      useSessionStore.setState({ streamingBlocks: {} });
    }
  });
});

describe("WP-R3 WorkChart 120Hz+ drag and observer gating", () => {
  test("WorkChart cold mount performs 0 synchronous clientWidth/clientHeight/scrollTop reads and hides off-screen columns before first layout", async () => {
    const origInnerHeight = window.innerHeight;
    const origClientWidth = Object.getOwnPropertyDescriptor(window.HTMLElement.prototype, "clientWidth");
    const origClientHeight = Object.getOwnPropertyDescriptor(window.HTMLElement.prototype, "clientHeight");
    const origScrollTop = Object.getOwnPropertyDescriptor(window.HTMLElement.prototype, "scrollTop");
    let layoutReads = 0;
    let scrollTopBacking = 0;
    Object.defineProperty(window, "innerHeight", { configurable: true, value: 1000 });
    Object.defineProperty(window.HTMLElement.prototype, "clientWidth", {
      configurable: true,
      get() { layoutReads += 1; return 300; },
    });
    Object.defineProperty(window.HTMLElement.prototype, "clientHeight", {
      configurable: true,
      get() { layoutReads += 1; return 600; },
    });
    Object.defineProperty(window.HTMLElement.prototype, "scrollTop", {
      configurable: true,
      get() { layoutReads += 1; return scrollTopBacking; },
      set(v) { scrollTopBacking = v; },
    });
    try {
      const view = await mount(h(WorkChartHarness, {
        runsByHead: makeRunsByHead({ live: false }),
        context: basePanelContext(true),
      }));
      assert.equal(layoutReads, 0, "WorkChart cold mount must perform 0 synchronous layout reads in useLayoutEffect");

      // Off-screen columns (Steps / Inside a step) are hidden with display:none BEFORE first layout pass.
      const col2Blocks = [...view.container.querySelectorAll('[data-chart-column="2"] [data-chart-id]')];
      assert.ok(col2Blocks.length > 0, "expected blocks in column 2");
      assert.ok(
        col2Blocks.every((el) => el.style.display === "none"),
        "off-screen column blocks must be display:none immediately after useLayoutEffect",
      );

      // Post-layout ResizeObserver sets --chart-cols cleanly with 0 clientWidth reads.
      const scroller = view.container.querySelector(".cols");
      const inner = view.container.querySelector(".inner");
      setRect(scroller, { width: 560, height: 700 });
      await act(async () => { resizeObservers.trigger(scroller); });
      assert.equal(layoutReads, 0, "ResizeObserver sizing must use entry.contentRect, never clientWidth/clientHeight");
      assert.equal(inner.style.getPropertyValue("--chart-cols"), "2");
    } finally {
      Object.defineProperty(window, "innerHeight", { configurable: true, value: origInnerHeight });
      if (origClientWidth) Object.defineProperty(window.HTMLElement.prototype, "clientWidth", origClientWidth);
      else delete window.HTMLElement.prototype.clientWidth;
      if (origClientHeight) Object.defineProperty(window.HTMLElement.prototype, "clientHeight", origClientHeight);
      else delete window.HTMLElement.prototype.clientHeight;
      if (origScrollTop) Object.defineProperty(window.HTMLElement.prototype, "scrollTop", origScrollTop);
      else delete window.HTMLElement.prototype.scrollTop;
    }
  });

  test("WorkChart updates --chart-cols only at 1↔2↔3 crossings, writes 0 --chart-col vars, and skips clientWidth during drag", async () => {
    const dragToken = Symbol("chart-drag");
    try {
      const view = await mount(h(WorkChartHarness, {
        runsByHead: makeRunsByHead({ live: false }),
        context: basePanelContext(true),
      }));

      const scroller = view.container.querySelector(".cols");
      const inner = view.container.querySelector(".inner");
      const cell = view.container.querySelector(".cell");
      assert.ok(scroller && inner && cell);
      assert.equal(scroller.getAttribute("data-scrollbar"), "none");
      assert.equal(cell.getAttribute("data-scrollbar"), "none");

      // Initial width 300px (1 column).
      setRect(scroller, { width: 300, height: 600 });
      await act(async () => { resizeObservers.trigger(scroller); });
      assert.equal(inner.style.getPropertyValue("--chart-cols"), "1");
      assert.equal(inner.style.getPropertyValue("--chart-col"), "");

      // Spy on CSS variable writes via style prototype (linkedom allocates style proxies on read)
      // and on scroller.clientWidth reads during drag.
      const setPropCalls = [];
      const styleProto = Object.getPrototypeOf(inner.style);
      const origProtoSetProperty = styleProto.setProperty;
      styleProto.setProperty = function spiedSetProperty(name, value, priority) {
        if (name.startsWith("--chart-")) setPropCalls.push([name, String(value)]);
        return origProtoSetProperty.call(this, name, value, priority);
      };
      let clientWidthReads = 0;
      Object.defineProperty(scroller, "clientWidth", {
        configurable: true,
        get() {
          clientWidthReads += 1;
          return scroller.getBoundingClientRect().width;
        },
      });

      try {
        setRailSizing(dragToken, true);
        // Drag within 1-column band (300 -> 360 -> 440 -> 500): 0 CSS var writes, 0 clientWidth reads.
        for (const width of [360, 440, 500]) {
          setRect(scroller, { width, height: 600 });
          await act(async () => { resizeObservers.trigger(scroller); });
        }
        assert.deepEqual(setPropCalls, [], "same-column drag must write 0 CSS variables");
        assert.equal(clientWidthReads, 0, "ResizeObserver must read entry.contentRect.width, not clientWidth");
        assert.equal(inner.style.getPropertyValue("--chart-cols"), "1");

        // Cross 512px threshold -> 2 columns: exactly 1 --chart-cols write, 0 --chart-col writes.
        setRect(scroller, { width: 560, height: 600 });
        await act(async () => { resizeObservers.trigger(scroller); });
        assert.deepEqual(setPropCalls, [["--chart-cols", "2"]]);
        assert.equal(inner.style.getPropertyValue("--chart-cols"), "2");
        assert.equal(inner.style.getPropertyValue("--chart-col"), "");

        // Drag within 2-column band (560 -> 640 -> 720): 0 additional writes.
        setPropCalls.length = 0;
        for (const width of [640, 720]) {
          setRect(scroller, { width, height: 600 });
          await act(async () => { resizeObservers.trigger(scroller); });
        }
        assert.deepEqual(setPropCalls, [], "2-column intra-band drag must write 0 CSS variables");

        // Cross 768px threshold -> 3 columns: exactly 1 --chart-cols write.
        setRect(scroller, { width: 800, height: 600 });
        await act(async () => { resizeObservers.trigger(scroller); });
        assert.deepEqual(setPropCalls, [["--chart-cols", "3"]]);
        assert.equal(inner.style.getPropertyValue("--chart-cols"), "3");
        assert.equal(clientWidthReads, 0);

        setRailSizing(dragToken, false);
        await flushPaint();
      } finally {
        styleProto.setProperty = origProtoSetProperty;
      }
    } finally {
      setRailSizing(dragToken, false);
    }
  });

  test("BlockInsides defers ResizeObserver offsetHeight measurement while viewportMoving() and flushes on settle", async () => {
    const dragToken = Symbol("insides-drag");
    try {
      const view = await mount(h(WorkChartHarness, {
        runsByHead: makeRunsByHead({ live: false }),
        context: basePanelContext(true),
      }));
      const scroller = view.container.querySelector(".cols");
      setRect(scroller, { width: 800, height: 600 });
      await act(async () => { resizeObservers.trigger(scroller); });

      // Open an expandable leaf block (s3 has no children, so it opens in place with BlockInsides).
      const expandable = [...view.container.querySelectorAll('[data-row-id][aria-expanded="false"]')][0];
      assert.ok(expandable, "expected an expandable leaf block in WorkChart");
      await act(async () => { expandable.click(); });

      const insides = view.container.querySelector(".insides");
      assert.ok(insides, "clicking leaf block mounts BlockInsides");

      let offsetHeightReads = 0;
      Object.defineProperty(insides, "offsetHeight", {
        configurable: true,
        get() { offsetHeightReads += 1; return 140; },
      });

      // While dragging the rail, ResizeObserver on BlockInsides defers offsetHeight read.
      offsetHeightReads = 0;
      setRailSizing(dragToken, true);
      await act(async () => { resizeObservers.trigger(insides); });
      assert.equal(offsetHeightReads, 0, "BlockInsides must defer offsetHeight read during drag");

      // On settle, deferred measurement flushes cleanly once.
      setRailSizing(dragToken, false);
      await flushPaint();
      assert.ok(offsetHeightReads >= 1, "BlockInsides flushes deferred measurement on settle");
    } finally {
      setRailSizing(dragToken, false);
    }
  });
});

describe("WP-R3 ActivityPageFrame, ActivityKeyValue, and useActivityPageKeys", () => {
  test("ActivityPageFrame writes 0 CSS vars during drag, flips data-both only at V >= 528px, and hides scrollbar", async () => {
    const dragToken = Symbol("page-drag");
    try {
      const view = await mount(
        h(ActivityPanelReact.Provider, { value: basePanelContext(true) },
          h(ActivityPageFrame, {
            title: "Run detail",
            axis: { start: 1000, end: 1100, divisions: 4, labels: ["0s", "25s", "50s", "75s"] },
            children: h("div", { "data-row-id": "r1", tabIndex: -1 }, "Row 1"),
          }),
        ),
      );
      const root = view.container.querySelector(".root");
      const scroller = view.container.querySelector(".sc");
      assert.ok(root && scroller);
      assert.equal(scroller.getAttribute("data-scrollbar"), "none");

      const setPropCalls = [];
      const styleProto = Object.getPrototypeOf(root.style);
      const origProtoSetProperty = styleProto.setProperty;
      styleProto.setProperty = function spiedSetProperty(name, value, priority) {
        if (name.startsWith("--")) setPropCalls.push([name, String(value)]);
        return origProtoSetProperty.call(this, name, value, priority);
      };

      try {
        setRailSizing(dragToken, true);
        // Below V = 528px (card width = V + 16 = 544px): data-both stays "0".
        for (const cardWidth of [320, 420, 520, 540]) {
          setRect(root, { width: cardWidth, height: 500 });
          await act(async () => { resizeObservers.trigger(root); });
          assert.equal(root.dataset.both, "0");
        }
        // Cross V >= 528px (cardWidth = 544px -> V = 528px): data-both flips to "1".
        for (const cardWidth of [544, 620, 740]) {
          setRect(root, { width: cardWidth, height: 500 });
          await act(async () => { resizeObservers.trigger(root); });
          assert.equal(root.dataset.both, "1");
        }
        // Cross back below threshold: data-both flips back to "0".
        setRect(root, { width: 480, height: 500 });
        await act(async () => { resizeObservers.trigger(root); });
        assert.equal(root.dataset.both, "0");

        // Real Chromium border-box check: .root has 0 8px padding so at the 544px
        // snap width borderBoxSize[0].inlineSize is 544 while contentRect.width is 528.
        // ActivityPageFrame must read borderBoxSize so 16px is never double-subtracted.
        const rootObserver = [...resizeObservers.instances].find((obs) => obs.targets.has(root));
        assert.ok(rootObserver, "expected ResizeObserver attached to ActivityPageFrame root");
        await act(async () => {
          rootObserver.callback(
            [{ target: root, borderBoxSize: [{ inlineSize: 544, blockSize: 500 }], contentRect: { width: 528, height: 500 } }],
            rootObserver,
          );
        });
        assert.equal(root.dataset.both, "1", "544px borderBoxSize (528px contentRect) must engage data-both=1");
        await act(async () => {
          rootObserver.callback(
            [{ target: root, borderBoxSize: [{ inlineSize: 543, blockSize: 500 }], contentRect: { width: 527, height: 500 } }],
            rootObserver,
          );
        });
        assert.equal(root.dataset.both, "0", "543px borderBoxSize (527px contentRect) must stay data-both=0");

        assert.deepEqual(
          setPropCalls,
          [],
          "ActivityPageFrame must not write --V/--L/--R/--track/--P/--pw CSS vars during drag",
        );

        setRailSizing(dragToken, false);
        await flushPaint();
      } finally {
        styleProto.setProperty = origProtoSetProperty;
      }
    } finally {
      setRailSizing(dragToken, false);
    }
  });

  test("ActivityKeyValue defers ResizeObserver scrollHeight measurement while viewportMoving() and flushes on settle", async () => {
    const dragToken = Symbol("kv-drag");
    const store = createActivityRowStore();
    try {
      const view = await mount(
        h(ActivityPanelReact.Provider, { value: basePanelContext(true) },
          h(ActivityRowStoreReact.Provider, { value: store },
            h(ActivityKeyValue, { label: "Path", value: "/very/long/path/that/overflows/the/cell" }),
          ),
        ),
      );
      const val = view.container.querySelector(".v");
      assert.ok(val);

      let scrollHeightReads = 0;
      let overflows = false;
      Object.defineProperty(val, "scrollHeight", {
        configurable: true,
        get() { scrollHeightReads += 1; return overflows ? 400 : 120; },
      });
      Object.defineProperty(val, "clientHeight", {
        configurable: true,
        get() { return 120; },
      });

      // Trigger during active rail drag: measurement must be deferred (0 scrollHeight reads).
      scrollHeightReads = 0;
      overflows = true;
      setRailSizing(dragToken, true);
      await act(async () => { resizeObservers.trigger(val); });
      assert.equal(scrollHeightReads, 0, "ActivityKeyValue must defer scrollHeight read during drag");
      assert.equal(view.container.querySelector("button"), null);

      // Once drag settles, deferred measurement runs once and reveals the Show all toggle.
      setRailSizing(dragToken, false);
      await flushPaint();
      assert.ok(scrollHeightReads >= 1, "ActivityKeyValue flushes deferred measurement on settle");
      assert.ok(view.container.querySelector("button"), "overflow toggle appears after settle");
    } finally {
      setRailSizing(dragToken, false);
    }
  });

  test("useActivityPageKeys watches childList+subtree only (no style attributeFilter) and responds to op:activity-rows-revealed", async () => {
    function Harness() {
      const rootRef = useRef(null);
      const scrollerRef = useRef(null);
      useActivityPageKeys(rootRef, scrollerRef, () => false);
      return h("div", { ref: rootRef },
        h("div", { ref: scrollerRef },
          h("div", { "data-row-id": "row-1", tabIndex: -1 }, "One"),
          h("div", { "data-row-id": "row-2", tabIndex: -1 }, "Two"),
        ),
      );
    }

    const view = await mount(h(Harness));
    assert.equal(mutationObserveCalls.length, 1);
    const { options } = mutationObserveCalls[0];
    assert.deepEqual(options, { childList: true, subtree: true });
    assert.equal("attributes" in options, false, "must not observe inline style mutations");
    assert.equal("attributeFilter" in options, false, "must not register style attributeFilter");

    const scroller = view.container.firstChild.firstChild;
    const row1 = view.container.querySelector('[data-row-id="row-1"]');
    const row2 = view.container.querySelector('[data-row-id="row-2"]');
    assert.equal(row1.getAttribute("tabindex"), "0");
    assert.equal(row2.getAttribute("tabindex"), "-1");

    // Hiding row-1 (like chart reveal() does) updates the roving Tab stop when
    // ACTIVITY_ROWS_REVEALED_EVENT is dispatched.
    row1.style.display = "none";
    scroller.dispatchEvent(new Event(ACTIVITY_ROWS_REVEALED_EVENT));
    assert.equal(row1.getAttribute("tabindex"), "-1");
    assert.equal(row2.getAttribute("tabindex"), "0");
  });
});

describe("WP-R3 GPU-composited ProgressBar", () => {
  test("determinate ProgressBar uses transform: scaleX(...) with zero inline width, and indeterminate omits transform", async () => {
    const view = await mount(h(ProgressBar, { fraction: 0.45, tone: "run" }));
    const bar = view.container.querySelector(".bar");
    const fill = view.container.querySelector(".fill");
    assert.ok(bar && fill);
    assert.equal(bar.getAttribute("data-indeterminate"), null);
    assert.equal(fill.style.transform, "scaleX(0.45)");
    assert.equal(fill.style.width, "", "determinate fill must not animate inline width");

    await view.rerender(h(ProgressBar, { fraction: 1.8, tone: "ok" }));
    assert.equal(view.container.querySelector(".fill").style.transform, "scaleX(1)");

    await view.rerender(h(ProgressBar, { fraction: -0.3, tone: "err" }));
    assert.equal(view.container.querySelector(".fill").style.transform, "scaleX(0)");

    await view.rerender(h(ProgressBar, { fraction: null, tone: "run" }));
    const indetBar = view.container.querySelector(".bar");
    const indetFill = view.container.querySelector(".fill");
    assert.equal(indetBar.getAttribute("data-indeterminate"), "1");
    assert.equal(indetFill.style.transform, "");
    assert.equal(indetFill.style.width, "");
  });
});
