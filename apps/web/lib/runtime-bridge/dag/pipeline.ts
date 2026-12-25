/**
 * DAG renderer — main render() pipeline.
 *
 * Reads a flat ``GNode[]`` + a HEAD id, runs the pass stack to
 * normalise the graph (collapse runtime pairs, merge tool/run-node
 * pairs, demote decoration cards), computes a depth + lane layout,
 * applies the user/auto collapse, and emits the SVG into
 * ``#historyPanel .history-body``.
 *
 * Pipeline order (mirrors ``passes/`` + ``layout/``):
 *
 *   mergeRuns
 *     → collapseRuntimePairs
 *     → demoteDecorationCards
 *     → (stable leafOfNode snapshot from pre-collapse tree)
 *     → applyCollapse
 *     → buildTree + assignDepth + assignLanes
 *     → emit SVG (edges, attach refs, spawn refs, nodes, branch tags)
 *
 * Module-level state (HEAD, collapsed set, last signature, etc.) lives
 * in ``./store/globals`` so other modules (interaction handlers,
 * visibility loop) can read/write the same singletons without
 * circular imports.
 *
 * Behaviour is identical to the pre-split ``history-graph.ts``; this
 * file is the verbatim ``render()`` function with imports rewired.
 */

/* eslint-disable @typescript-eslint/no-explicit-any */

import { useSessionStore } from "@/lib/session-store";
import { type GNode } from "./types";
import { branchRows } from "@/lib/chat/branch-lists";
import { setLaneColors } from "./store/lane-colors";
import { computeGeometry } from "./layout/geometry";
import { _branchColor, _svg } from "./render/shapes";
import { attachCanvas, detachCanvas } from "./interaction/view/canvas";
import { paintSelection } from "./interaction/selection/selection";
import "./interaction/selection/keys";
import {
  hideTooltip as _hideTooltip,
  resetTooltip as _resetTooltip,
  showTooltip as _showTooltip,
} from "./interaction/node/tooltip";
import { _collapseRuntimePairs } from "./passes/collapse-runtime-pairs";
import { _mergeRuns } from "./passes/merge-runs";
import { _demoteDecorationCards } from "./passes/demote-decoration-cards";
import { _foldSummaries } from "./passes/fold-summaries";
import { buildThreadModel } from "./passes/thread";
import { projectTopPrograms } from "./passes/project-programs";
import { _buildTree } from "./layout/build-tree";
import { _assignDepth } from "./layout/depth";
import { _assignLanes, _headAncestors, _stampPathLanes } from "./layout/assign-lanes";
import {
  _recomputeVisibility,
} from "./render/visibility";
import { drawNodes, patchHistoryStatus } from "./render/nodes";
import { drawBadges } from "./render/labels/badges";
import { drawEdges } from "./render/edges";
import { paintAgents } from "./render/agents";
import { drawCaptions } from "./render/labels/captions";
import {
  type DagSignatureInput,
  branchTagsSignature,
  dagInputSignature,
  geometryInputSignature,
  hasAuthoritativeLayout,
  readHistoryEmitGate,
  shouldEmitHistorySvg,
} from "./paint-gate";
import {
  _contextSet,
  _coverageSet,
  _lastGraph,
  _lastHeadId,
  _lastSignature,
  _summaryExpanded,
  _threadOpen,
  _threadSession,
  setCurrentHead,
  setHeadAncestorSet,
  setLastGraph,
  setLastThreadModel,
  setLastSignature,
  setLeafOfNode,
  setSummaryExpanded,
  setThreadOpen,
  setThreadSession,
  setVisibleIds,
} from "./store/globals";
import { mainAgentShape } from "./render/agent-look";
import { translateText } from "@/lib/i18n";

// Which session the panel currently shows (undefined = never rendered).
// First render after a session switch gets the ``dag-enter`` fade-in;
// subsequent re-renders of the same session swap in place, no flash.
let _lastRenderedSession: string | null | undefined;
let _lastGeomSignature: string | null = null;
let _svgEmitPending = false;
let _skeletonPending = false;

function historySvgEmitAllowed(): boolean {
  if (typeof document === "undefined") return false;
  const gate = readHistoryEmitGate(document);
  return shouldEmitHistorySvg(gate.panelDisplay, gate.centerView);
}

/** Paint `_lastGraph` (or the owed skeleton) once the panel is visible. */
export function flushPendingHistoryEmit(): void {
  if (!_svgEmitPending) return;
  _svgEmitPending = false;
  if (_skeletonPending || !_lastGraph) {
    showHistorySkeleton();
    return;
  }
  setLastSignature(null);
  render(_lastGraph, _lastHeadId);
}

/** Session switch, no capture yet: replace the DAG with pulsing
 *  placeholder bars so the previous session's graph doesn't linger.
 *  Must bust the signature dedup — otherwise the next render() of an
 *  identical graph early-returns and the skeleton never goes away. */
export function showHistorySkeleton(): void {
  const panel = document.getElementById("historyPanel");
  const body = panel && (panel.querySelector(".history-body") as HTMLElement | null);
  setLastSignature(null);
  _lastGeomSignature = null;
  _lastRenderedSession = "__loading__";
  _skeletonPending = true;
  if (!body || !historySvgEmitAllowed()) {
    _svgEmitPending = true;
    return;
  }
  detachCanvas();
  const el = document.createElement("div");
  el.className = "history-skeleton";
  for (const w of [70, 52, 61]) {
    const bar = document.createElement("div");
    bar.className = "history-skeleton-bar";
    bar.style.width = w + "%";
    el.appendChild(bar);
  }
  body.replaceChildren(el);
}

function _signatureInput(graph: GNode[], headId: string | null): DagSignatureInput {
  const sid = useSessionStore.getState().currentSessionId;
  return {
    graph,
    headId,
    threadOpen: _threadOpen,
    summaryExpanded: _summaryExpanded,
    locale: typeof document !== "undefined"
      ? (document.documentElement.getAttribute("lang") || "")
      : "",
    contextSet: _contextSet,
    coverageSet: _coverageSet,
    sessionId: sid,
    agentLook: mainAgentShape(),
    branchTags: branchTagsSignature(
      sid
        ? branchRows(sid)
        : null,
    ),
  };
}

function _inputSignature(graph: GNode[], headId: string | null): string {
  return dagInputSignature(_signatureInput(graph, headId));
}

function _geomSignature(graph: GNode[], headId: string | null): string {
  return geometryInputSignature(_signatureInput(graph, headId));
}

function tryStatusPatch(
  graphIn: GNode[],
  sig: string,
  geomSig: string,
): boolean {
  if (!_lastGeomSignature || geomSig !== _lastGeomSignature) return false;
  if (!hasAuthoritativeLayout(graphIn)) return false;
  const panel = document.getElementById("historyPanel");
  const body = panel && (panel.querySelector(".history-body") as HTMLElement | null);
  if (!body || !patchHistoryStatus(body, graphIn)) return false;
  setLastSignature(sig);
  return true;
}

export function render(graphIn: GNode[], headIdIn: string | null): void {
  const sig = _inputSignature(graphIn, headIdIn);
  if (sig === _lastSignature) {
    setLastGraph(graphIn, headIdIn);
    return;
  }
  setLastGraph(graphIn, headIdIn);
  _skeletonPending = false;
  if (!historySvgEmitAllowed()) {
    _svgEmitPending = true;
    return;
  }
  const geomSig = _geomSignature(graphIn, headIdIn);
  if (tryStatusPatch(graphIn, sig, geomSig)) return;

  let graph = graphIn;
  let headId = headIdIn;

  const merged = _mergeRuns(graph, headId);
  graph = merged.graph;
  headId = merged.headId;

  const collapsedR = _collapseRuntimePairs(graph, headId);
  graph = collapsedR.graph;
  headId = collapsedR.headId;

  _demoteDecorationCards(graph);
  graph = projectTopPrograms(graph);

  // Stable leafOfNode from PRE-collapse graph for colouring. Collapsing
  // removes a leaf, which would otherwise make the spawn node itself
  // become a leaf — and ``_branchColor`` would hash a different id,
  // producing a different colour. Snapshotting here keeps collapsed
  // and expanded states colour-consistent.
  const preCollapseTree = _buildTree(graph);
  const preCollapseLanes = _assignLanes(preCollapseTree.byId, headId);
  const stableLeafOfNode = preCollapseLanes.leafOfNode;

  // Compaction capsules fold the range they cover — on the branch that
  // carries them (dag/rendering.md §9).
  const sfold = _foldSummaries(graph, headId);
  graph = sfold.visible;

  // The call-thread model (dag/rendering.md §12): followup replies and
  // agent-internal turns merge into their anchors, execution nodes and
  // spawn heads become each anchor's time-ordered thread, and only the
  // open threads' items stay in the visible graph. View state resets
  // with the session, same as every other fold.
  {
    const sid = useSessionStore.getState().currentSessionId;
    if (sid !== _threadSession) {
      setThreadOpen(Object.create(null));
      setSummaryExpanded(Object.create(null));
      setThreadSession(sid);
    }
  }
  const threadModel = buildThreadModel(graph, headId);
  setLastThreadModel(threadModel);
  graph = threadModel.visible;

  // HEAD may point at a reply that merged into its anchor (a followup,
  // or a turn inside an agent). The solid glyph then lands on the
  // anchor — the node that stands for it on the canvas.
  if (headId && !graph.some((m) => m.id === headId)) {
    const a = threadModel.anchorOf(headId);
    if (graph.some((m) => m.id === a)) headId = a;
  }

  // attach 指针节点不画（rendering.md 场景 8/10）：它是"head 在哪"
  // 的数据锚点，留在对话链尾，viewport 里只画回流虚线，不占格。只过滤
  // 链尾指针（无对话后继）；head 指着它时把 head 退回它的前驱。
  {
    const hasConvChild: Record<string, boolean> = Object.create(null);
    graph.forEach((m) => {
      if (m.predecessor) hasConvChild[m.predecessor] = true;
    });
    const attachTail = (m: GNode): boolean =>
      m.function === "attach" && !hasConvChild[m.id];
    const dropped = graph.filter(attachTail);
    if (dropped.length) {
      graph = graph.filter((m) => !attachTail(m));
      const droppedHead = dropped.find((m) => m.id === headId);
      if (droppedHead) headId = droppedHead.predecessor || headId;
    }
  }

  setLastSignature(sig);
  setCurrentHead(headId);

  const panel = document.getElementById("historyPanel");
  if (!panel) return;
  const body = panel.querySelector(".history-body") as HTMLElement | null;
  if (!body) return;

  if (!graph || !graph.length) {
    const empty = document.createElement("div");
    empty.className = "history-empty";
    empty.textContent = translateText("No messages yet.", "还没有消息。");
    detachCanvas();
    body.replaceChildren(empty);
    _resetTooltip();
    setLeafOfNode(Object.create(null));
    _lastRenderedSession = useSessionStore.getState().currentSessionId;
    _lastGeomSignature = geomSig;
    return;
  }

  const tree = _buildTree(graph);
  // Stamps ``_depth`` on every node; the layout reads it to pick each
  // branch's earliest node. The max it returns sized the old fixed
  // canvas and has no reader now.
  _assignDepth(graph, tree.byId);
  const lanes = _assignLanes(tree.byId, headId);
  setLeafOfNode(lanes.leafOfNode);
  _stampPathLanes(tree.byId, headId);

  const _colorMap: Record<string, string> = Object.create(null);
  Object.keys(tree.byId).forEach((id) => {
    const node = tree.byId[id];
    if (node._lane !== undefined) {
      _colorMap[id] = _branchColor(node, stableLeafOfNode);
    }
  });
  setLaneColors(_colorMap);

  const headAncestors: Record<string, boolean> = Object.create(null);
  _headAncestors(tree.byId, headId).forEach((id) => {
    headAncestors[id] = true;
  });
  setHeadAncestorSet(headAncestors);

  const internalSet: Record<string, boolean> = Object.create(null);
  const internalOwner: Record<string, string> = Object.create(null);
  Object.keys(tree.byId).forEach((rootId) => {
    const rootNode = tree.byId[rootId];
    const isRunNode = !!rootNode._runNode;
    if (rootNode.role !== "tool" && !isRunNode) return;
    const owner = isRunNode ? rootId : (rootNode.predecessor || null);
    const stack: string[] = [];
    if (isRunNode) {
      (rootNode.children || []).forEach((c) => {
        if (c._internal) stack.push(c.id);
      });
    } else {
      stack.push(rootId);
    }
    while (stack.length) {
      const cur = stack.pop()!;
      internalSet[cur] = true;
      if (owner) internalOwner[cur] = owner;
      const kids = tree.byId[cur].children || [];
      for (let ki = 0; ki < kids.length; ki++) {
        if (isRunNode && !kids[ki]._internal) continue;
        stack.push(kids[ki].id);
      }
    }
  });
  Object.keys(tree.byId).forEach((nid) => {
    const n = tree.byId[nid];
    // spawn 分支根和 send_message 送回的消息都是对话层节点：caller 只是
    // 记录谁发出了它，不代表它是那一轮的执行内部节点（否则点击变成
    // "滚到 owner"而不是 checkout）。
    if ((n as Record<string, unknown>).source === "agent_spawn" && n.role === "user") {
      return;
    }
    const c = (n as { caller?: string }).caller;
    if (c && c !== "ROOT") {
      const parent = tree.byId[c];
      if (parent && parent.display === "root") {
        // ROOT's direct children are trunk nodes, not internal
      } else if (parent) {
        internalSet[nid] = true;
        if (!internalOwner[nid]) internalOwner[nid] = c;
      }
    }
  });

  const fullById: Record<string, GNode> = Object.create(null);
  graphIn.forEach((m) => { fullById[m.id] = m; });

  const geom = computeGeometry(tree.byId, threadModel);

  // The SVG fills the pane; everything is drawn inside ``world``, which
  // carries the user's pan and zoom (``./interaction/view/canvas.ts``). Nothing here is
  // sized to the content — an infinite canvas has no content size, and
  // the graph is reached by moving the camera, not by scrolling a box.
  const svg = _svg("svg", { class: "history-svg" });
  const world = _svg("g", { class: "history-world" }) as SVGGElement;
  svg.appendChild(world);

  const edgeG = _svg("g", { class: "history-edges" });
  const nodeG = _svg("g", { class: "history-nodes" });
  world.appendChild(edgeG);
  world.appendChild(nodeG);

  // ``pos`` is a thin lookup so the edge / node / badge drawers share
  // one source of truth.
  function pos(n: GNode): { x: number; y: number } {
    return geom.pos[n.id] || { x: 0, y: 0 };
  }

  drawEdges(edgeG, tree, graphIn, pos, stableLeafOfNode, geom);

  drawNodes(nodeG, tree, pos, headId, headAncestors, stableLeafOfNode,
    internalSet, internalOwner, _contextSet, _coverageSet,
    sfold.coversOf, threadModel);

  drawBadges(world, tree, pos, stableLeafOfNode, useSessionStore.getState().currentSessionId,
    fullById, threadModel);
  drawCaptions(world, nodeG);
  paintAgents(nodeG, graphIn);

  // 会话切换后的首次绘制淡入（配合 transcript 的 session-enter），
  // 同会话的增量重绘原地替换，不闪。
  const sess = useSessionStore.getState().currentSessionId;
  if (_lastRenderedSession !== sess) svg.classList.add("dag-enter");
  _lastRenderedSession = sess;

  attachCanvas(body, svg, world, sess);
  paintSelection();
  _lastGeomSignature = geomSig;
  _resetTooltip();
  setVisibleIds(Object.create(null));

  _recomputeVisibility();

  const bodyAny = body as any;
  if (!bodyAny._historyHoverWired) {
    bodyAny._historyHoverWired = true;
    let _activeNode: any = null;
    body.addEventListener("mouseover", (e: MouseEvent) => {
      const tgt = e.target as HTMLElement;
      const g = tgt.closest && (tgt.closest(".history-node") as any);
      if (!g || !g._nodeData) return;
      if (g === _activeNode) return;
      _activeNode = g;
      _showTooltip(body, g._nodeData, g.getBoundingClientRect(), g);
    });
    body.addEventListener("mouseout", (e: MouseEvent) => {
      const tgt = e.target as HTMLElement;
      const g = tgt.closest && (tgt.closest(".history-node") as any);
      if (!g) return;
      const rel = e.relatedTarget as HTMLElement | null;
      if (rel && rel.closest && rel.closest(".history-node") === g) return;
      if (_activeNode === g) {
        _activeNode = null;
        _hideTooltip();
      }
    });
    body.addEventListener("mouseleave", () => {
      _activeNode = null;
      _hideTooltip();
    });
  }
}
