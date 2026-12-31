"use client";

/**
 * 工作台 (Workbench): an open board on which anything can be laid out,
 * moved and resized. It draws a JSON Canvas document and knows nothing
 * about where that document or its files come from: the host passes the
 * document, takes every change back through ``onChange``, and draws what
 * each file or link card holds through ``renderContent``. That is what
 * lets the same board sit in a file tab, inside an app, or anywhere else.
 *
 * A card is just its content until it is selected: then its title bar,
 * handles and actions show. Its content is inert until "Use here" (or a
 * double-click); then it takes the pointer (scroll a PDF, play a video)
 * and its own controls show, and the card moves by its title bar.
 */

import { useEffect, useLayoutEffect, useMemo, useRef, useState, type ReactNode } from "react";
import type { PointerEvent as ReactPointerEvent } from "react";
import {
  addEdge, addNodes, alignNodes, boundsOf, bringToFront, computeSnapGuides, distributeNodes,
  dragSet, drawableNodes, duplicateNodes, edgeControlPoints, edgeMidpoint, extractSubgraph,
  facingSide, GRID_SIZE, insertClipboard, intersects, isFileNode, isFolderPath, isGroupNode,
  isLinkNode, isTextNode, moveNodes, nodesInRect, nodeTitle, normalizeRect, parseClipboard,
  PRESET_COLORS, rectOf, removeEdges, removeNodes, resizedRect, reverseEdge, sidePoint,
  snapValue, updateEdge, updateNode,
  type AlignMode, type AlignmentGuide, type CanvasDoc, type CanvasEdge, type CanvasNode,
  type CanvasSide, type Corner, type DistributeAxis, type NewNode, type Point, type Rect,
} from "@/lib/workbench/json-canvas";
import { downloadCanvasPng, downloadCanvasSvg } from "@/lib/workbench/workbench-export";
import {
  AlignCenterHorizontal, AlignCenterVertical, AlignEndHorizontal, AlignEndVertical,
  AlignHorizontalDistributeCenter, AlignStartHorizontal, AlignStartVertical,
  AlignVerticalDistributeCenter, BoxSelect, BringToFront, Check, CopyPlus, Download,
  FileCode2, Grid3x3, Hand, Image as ImageIcon, Link2, Map as MapIcon, MousePointer2,
  MousePointerClick, PenLine, Redo2, Scan, Search, SquareArrowOutUpRight, StickyNote,
  Trash2, Undo2, X, ZoomIn, ZoomOut,
} from "lucide-react";
import { Button } from "@/components/ui/button";
import { Input } from "@/components/ui/input";
import { itemCls } from "@/components/ui/menu/menu-styles";
import { Popover, PopoverContent, PopoverTrigger } from "@/components/ui/popover";
import { WorkbenchEdgeBar } from "./workbench-edge-bar";
import { WorkbenchMinimap } from "./workbench-minimap";
import { WorkbenchSearch } from "./workbench-search";
import styles from "./workbench.module.css";

const CANVAS_CLIP_MIME = "application/x-openprogram-canvas";

/** Clamp the floating selection action bar within the canvas horizontal bounds
 *  so nodes selected near the right edge never get clipped by `.root { overflow: hidden }`. */
export function clampSelectionBarLeft(
  rawLeft: number,
  containerWidth: number,
  barWidth: number,
  pad = 8,
): number {
  if (containerWidth <= 0) return Math.max(pad, rawLeft);
  const maxLeft = Math.max(pad, containerWidth - barWidth - pad);
  return Math.min(Math.max(pad, rawLeft), maxLeft);
}

export type WorkbenchText = (en: string, zh: string) => string;

export interface WorkbenchApi {
  /** Adds nodes around the middle of the view and selects them. */
  add(nodes: NewNode[], at?: Point): void;
  viewCenter(): Point;
}

export interface WorkbenchProps {
  doc: CanvasDoc;
  /** Omitted: the board can be looked at, not changed. */
  onChange?: (doc: CanvasDoc) => void;
  /** What a file or link card (or a node type the board does not know) shows. */
  renderContent: (node: CanvasNode, state: { live: boolean }) => ReactNode;
  /** How a text card's Markdown is drawn; plain text when omitted. */
  renderText?: (source: string) => ReactNode;
  /** Double-click on a file or link card, or its Open button. */
  onOpenNode?: (node: CanvasNode) => void;
  /** The host's own buttons, drawn after the built-in ones. */
  tools?: (api: WorkbenchApi) => ReactNode;
  /** Resizing keeps this card's shape unless Shift is held (pictures);
   *  any other card keeps its shape only while Shift is held. */
  keepsRatio?: (node: CanvasNode) => boolean;
  /** Whether a card can enter live interactive mode (double-click / "Use here").
   *  Defaults to file nodes so existing hosts remain backward compatible. */
  supportsLive?: (node: CanvasNode) => boolean;
  /** Optional custom kind badge label shown in a card's header (e.g. "SESSION", "TERMINAL"). */
  nodeKindLabel?: (node: CanvasNode) => string | undefined;
  /** Something dropped that the board did not take: files from the desktop, rows from a file tree. */
  onDropData?: (data: DataTransfer, at: Point, api: WorkbenchApi) => void;
  /** The view to start from (a remembered one); fits the board when omitted. */
  initialView?: WorkbenchView | null;
  /** Every pan and zoom, for a host that remembers the view. */
  onViewChange?: (view: WorkbenchView) => void;
  text?: WorkbenchText;
  /** The host's own zoom icons, so the board's zoom rail matches the host's other canvases. */
  icons?: { zoomIn?: ReactNode; zoomOut?: ReactNode };
}

/** Screen = world × zoom + (x, y). */
export interface WorkbenchView { x: number; y: number; zoom: number }
type View = WorkbenchView;
type ToolMode = "pan" | "select";
type Gesture =
  | { kind: "pan"; pointer: number; sx: number; sy: number; view: View; moved: boolean }
  | { kind: "marquee"; pointer: number; sx: number; sy: number; startWorld: Point; baseSelection: Set<string>; additive: boolean; moved: boolean }
  | { kind: "move"; pointer: number; sx: number; sy: number; ids: string[]; base: CanvasDoc; baseSelectionBounds: Rect | null; siblings: Rect[]; moved: boolean; clicked: string; additive: boolean; latest?: CanvasDoc }
  | { kind: "resize"; pointer: number; sx: number; sy: number; id: string; corner: Corner; rect: Rect; base: CanvasDoc; keepsRatio: boolean; latest?: CanvasDoc }
  | { kind: "edge"; pointer: number; from: string; side: CanvasSide };

const MIN_ZOOM = 0.1;
const MAX_ZOOM = 4;
/** A card title bar is 30 units, but never under ~22 screen pixels nor over 60 units. */
const headerHeight = (zoom: number) => Math.min(60, Math.max(30, 22 / zoom));
const HISTORY = 100;
const clampZoom = (zoom: number) => Math.min(MAX_ZOOM, Math.max(MIN_ZOOM, zoom));
const english: WorkbenchText = (en) => en;

export function colorValue(color: unknown): string | undefined {
  if (typeof color !== "string" || !color) return undefined;
  return (PRESET_COLORS as readonly string[]).includes(color) ? `var(--wb-color-${color})` : color;
}

function edgePath(a: Point, sa: CanvasSide, b: Point, sb: CanvasSide): string {
  const { c1, c2 } = edgeControlPoints(a, sa, b, sb);
  return `M ${a.x} ${a.y} C ${c1.x} ${c1.y}, ${c2.x} ${c2.y}, ${b.x} ${b.y}`;
}

export function Workbench({
  doc, onChange, renderContent, renderText, onOpenNode, tools, keepsRatio,
  supportsLive, nodeKindLabel, onDropData, initialView, onViewChange, text = english, icons,
}: WorkbenchProps) {
  const editable = Boolean(onChange);
  const canLive = supportsLive ?? isFileNode;
  const rootRef = useRef<HTMLDivElement>(null);
  const panAnimRef = useRef<number | null>(null);
  const [size, setSize] = useState({ width: 0, height: 0 });
  const [view, setView] = useState<View | null>(() => initialView && [initialView.x, initialView.y, initialView.zoom].every(Number.isFinite)
    ? { ...initialView, zoom: clampZoom(initialView.zoom) } : null);
  const [picked, setSelected] = useState<Set<string>>(() => new Set());
  const [selectedEdge, setSelectedEdge] = useState<string | null>(null);
  const [edgeLabelAutoEditToken, setEdgeLabelAutoEditToken] = useState(0);
  const [draft, setDraft] = useState<CanvasDoc | null>(null);
  const [editing, setEditing] = useState<string | null>(null);
  /** The card whose content takes the pointer (double-click to enter, Esc to leave). */
  const [liveId, setLiveId] = useState<string | null>(null);
  const [edgeDraft, setEdgeDraft] = useState<{ from: Point; to: Point } | null>(null);
  const [marqueeBox, setMarqueeBox] = useState<Rect | null>(null);
  const [guides, setGuides] = useState<AlignmentGuide[]>([]);
  const [toolMode, setToolMode] = useState<ToolMode>("pan");
  const [spacePanning, setSpacePanning] = useState(false);
  const [snapToGrid, setSnapToGrid] = useState(false);
  const [searchOpen, setSearchOpen] = useState(false);
  const [minimapOpen, setMinimapOpen] = useState(false);
  const [busy, setBusy] = useState(false);
  const gesture = useRef<Gesture | null>(null);
  const [history, setHistory] = useState<{ past: CanvasDoc[]; future: CanvasDoc[] }>({ past: [], future: [] });

  const shown = draft ?? doc;
  const nodes = useMemo(() => drawableNodes(shown), [shown]);
  const byId = useMemo(() => new Map(nodes.map((n) => [n.id, n])), [nodes]);
  // A node or edge another editor removed is no longer selected.
  const selected = useMemo(() => new Set([...picked].filter((id) => byId.has(id))), [picked, byId]);
  const activeEdge = useMemo(
    () => (selectedEdge ? shown.edges.find((e) => e.id === selectedEdge) ?? null : null),
    [selectedEdge, shown.edges],
  );
  // Until the view is first moved, it fits what is on the board.
  const v = view ?? fitView(nodes, size) ?? { x: size.width / 2, y: size.height / 2, zoom: 1 };

  useLayoutEffect(() => {
    const root = rootRef.current;
    if (!root) return;
    const observer = new ResizeObserver(([{ contentRect: { width, height } }]) => {
      // A hidden tab measures 0 × 0: the board keeps its last size, so its cards stay drawn.
      if (width && height) setSize({ width, height });
    });
    observer.observe(root);
    return () => observer.disconnect();
  }, []);

  useEffect(() => { if (view) onViewChange?.(view); }, [view, onViewChange]);
  const shownView = useRef(v);
  useEffect(() => { shownView.current = v; });

  useEffect(() => {
    const releaseSpace = (event: KeyboardEvent) => {
      if (event.code === "Space") setSpacePanning(false);
    };
    const clearSpace = () => setSpacePanning(false);
    window.addEventListener("keyup", releaseSpace);
    window.addEventListener("blur", clearSpace);
    return () => {
      window.removeEventListener("keyup", releaseSpace);
      window.removeEventListener("blur", clearSpace);
      if (panAnimRef.current !== null) cancelAnimationFrame(panAnimRef.current);
    };
  }, []);

  const stopPanAnimation = () => {
    if (panAnimRef.current !== null) {
      cancelAnimationFrame(panAnimRef.current);
      panAnimRef.current = null;
    }
  };

  const animateViewTo = (target: View) => {
    stopPanAnimation();
    const reduceMotion = typeof window.matchMedia === "function"
      && window.matchMedia("(prefers-reduced-motion: reduce)").matches;
    if (reduceMotion) {
      setView(target);
      return;
    }
    const start = shownView.current;
    const startTime = performance.now();
    const duration = 220;
    const tick = (now: number) => {
      const t = Math.min(1, (now - startTime) / duration);
      const ease = 1 - Math.pow(1 - t, 3);
      setView({
        x: start.x + (target.x - start.x) * ease,
        y: start.y + (target.y - start.y) * ease,
        zoom: start.zoom + (target.zoom - start.zoom) * ease,
      });
      if (t < 1) panAnimRef.current = requestAnimationFrame(tick);
      else panAnimRef.current = null;
    };
    panAnimRef.current = requestAnimationFrame(tick);
  };

  const toWorld = (clientX: number, clientY: number): Point => {
    const box = rootRef.current?.getBoundingClientRect();
    return { x: (clientX - (box?.left ?? 0) - v.x) / v.zoom, y: (clientY - (box?.top ?? 0) - v.y) / v.zoom };
  };
  const viewCenter = (): Point => ({ x: (size.width / 2 - v.x) / v.zoom, y: (size.height / 2 - v.y) / v.zoom });

  function commit(next: CanvasDoc) {
    if (!onChange || next === doc) return;
    // The fitted first view stops following the content once the board changes.
    if (!view) setView(v);
    setHistory(({ past }) => ({ past: [...past.slice(-(HISTORY - 1)), doc], future: [] }));
    onChange(next);
  }
  /** A note is saved as it is typed; the whole edit is one step to undo. */
  const typing = useRef<string | null>(null);
  function writeNote(id: string, value: string) {
    const next = updateNode(doc, id, { text: value });
    if (typing.current === id) onChange?.(next);
    else { typing.current = id; commit(next); }
  }
  function undo() {
    const previous = history.past.at(-1);
    if (!previous || !onChange) return;
    setHistory(({ past, future }) => ({ past: past.slice(0, -1), future: [...future, doc] }));
    onChange(previous);
  }
  function redo() {
    const next = history.future.at(-1);
    if (!next || !onChange) return;
    setHistory(({ past, future }) => ({ past: [...past, doc], future: future.slice(0, -1) }));
    onChange(next);
  }
  function duplicateSelection() {
    if (!editable || !selected.size) return;
    const result = duplicateNodes(doc, selected, { x: 32, y: 32 });
    if (!result.ids.length) return;
    commit(result.doc);
    setSelected(new Set(result.ids));
    setSelectedEdge(null);
  }
  function jumpToNode(node: CanvasNode) {
    setSelected(new Set([node.id]));
    setSelectedEdge(null);
    const zoom = clampZoom(Math.max(v.zoom, 0.6));
    const cx = node.x + node.width / 2;
    const cy = node.y + node.height / 2;
    animateViewTo({ zoom, x: size.width / 2 - cx * zoom, y: size.height / 2 - cy * zoom });
  }
  function panToWorldPoint(worldPoint: Point) {
    stopPanAnimation();
    setView({
      ...v,
      x: size.width / 2 - worldPoint.x * v.zoom,
      y: size.height / 2 - worldPoint.y * v.zoom,
    });
  }

  const api: WorkbenchApi = {
    add(added, at) {
      if (!editable || !added.length) return;
      const result = addNodes(doc, added, at ?? viewCenter());
      commit(result.doc);
      setSelected(new Set(result.ids));
      setSelectedEdge(null);
    },
    viewCenter,
  };

  // Wheel: pan, or zoom about the pointer with ⌘/Ctrl (a trackpad pinch).
  // A live card's own content keeps its scrolling.
  useEffect(() => {
    const root = rootRef.current;
    if (!root) return;
    const onWheel = (event: WheelEvent) => {
      const target = event.target as Element | null;
      const zooming = event.ctrlKey || event.metaKey;
      if (!zooming && target?.closest("[data-part=body]")) return;
      if (target?.closest("[data-chrome]")) return;
      event.preventDefault();
      if (panAnimRef.current !== null) {
        cancelAnimationFrame(panAnimRef.current);
        panAnimRef.current = null;
      }
      const box = root.getBoundingClientRect();
      setView((current) => {
        const base = current ?? shownView.current;
        if (!zooming) return { ...base, x: base.x - event.deltaX, y: base.y - event.deltaY };
        const zoom = clampZoom(base.zoom * Math.exp(-event.deltaY * 0.01));
        const px = event.clientX - box.left;
        const py = event.clientY - box.top;
        return { zoom, x: px - (px - base.x) * (zoom / base.zoom), y: py - (py - base.y) * (zoom / base.zoom) };
      });
    };
    root.addEventListener("wheel", onWheel, { passive: false });
    return () => root.removeEventListener("wheel", onWheel);
  }, []);

  function zoomBy(factor: number) {
    stopPanAnimation();
    const nextZoom = clampZoom(v.zoom * factor);
    setView({
      zoom: nextZoom,
      x: size.width / 2 - (size.width / 2 - v.x) * (nextZoom / v.zoom),
      y: size.height / 2 - (size.height / 2 - v.y) * (nextZoom / v.zoom),
    });
  }
  function fit() {
    const target = selected.size ? nodes.filter((n) => selected.has(n.id)) : nodes;
    const next = fitView(target, size);
    if (next) animateViewTo(next);
  }

  function begin(event: ReactPointerEvent<HTMLDivElement>, next: Gesture) {
    stopPanAnimation();
    if (!view) setView(v);
    gesture.current = next;
    setBusy(true);
    event.currentTarget.setPointerCapture(event.pointerId);
  }

  function onPointerDown(event: ReactPointerEvent<HTMLDivElement>) {
    if (event.button !== 0 && event.button !== 1) return;
    const target = event.target as Element;
    if (target.closest("[data-chrome]")) return;
    const partEl = target.closest<HTMLElement>("[data-part]");
    const part = partEl?.dataset.part;
    if (part === "body") return;
    rootRef.current?.focus({ preventScroll: true });
    // Pressing anywhere but the live card leaves it.
    if (liveId && partEl?.closest<HTMLElement>("[data-node-id]")?.dataset.nodeId !== liveId) setLiveId(null);
    if (!part || event.button === 1) {
      const startMarquee = event.button === 0 && !spacePanning && (event.shiftKey || toolMode === "select");
      if (startMarquee) {
        const additive = event.shiftKey || event.metaKey || event.ctrlKey;
        begin(event, {
          kind: "marquee",
          pointer: event.pointerId,
          sx: event.clientX,
          sy: event.clientY,
          startWorld: toWorld(event.clientX, event.clientY),
          baseSelection: new Set(selected),
          additive,
          moved: false,
        });
      } else {
        begin(event, { kind: "pan", pointer: event.pointerId, sx: event.clientX, sy: event.clientY, view: v, moved: false });
      }
      return;
    }
    if (part === "edge") {
      setSelected(new Set());
      setSelectedEdge(partEl!.dataset.edgeId ?? null);
      return;
    }
    const id = partEl!.closest<HTMLElement>("[data-node-id]")?.dataset.nodeId;
    const node = id ? byId.get(id) : undefined;
    if (!node) return;
    setSelectedEdge(null);
    event.preventDefault();
    if (part === "handle" && editable) {
      begin(event, {
        kind: "resize",
        pointer: event.pointerId,
        sx: event.clientX,
        sy: event.clientY,
        id: node.id,
        corner: partEl!.dataset.corner as Corner,
        rect: rectOf(node),
        base: doc,
        keepsRatio: Boolean(keepsRatio?.(node)),
      });
      return;
    }
    if (part === "connector" && editable) {
      begin(event, { kind: "edge", pointer: event.pointerId, from: node.id, side: partEl!.dataset.side as CanvasSide });
      return;
    }
    const additive = event.shiftKey || event.metaKey || event.ctrlKey;
    let selection = selected;
    if (additive) {
      selection = new Set(selected);
      if (selection.has(node.id)) selection.delete(node.id); else selection.add(node.id);
    } else if (!selected.has(node.id)) selection = new Set([node.id]);
    setSelected(selection);
    if (!editable || !selection.has(node.id)) return;
    const moveIds = dragSet(doc, selection);
    const movingSet = new Set(moveIds);
    const baseNodes = drawableNodes(doc);
    const baseSelectionBounds = boundsOf(baseNodes.filter((n) => movingSet.has(n.id)));
    const siblings = baseNodes.filter((n) => !movingSet.has(n.id) && !isGroupNode(n)).map(rectOf);
    begin(event, {
      kind: "move",
      pointer: event.pointerId,
      sx: event.clientX,
      sy: event.clientY,
      ids: moveIds,
      base: doc,
      baseSelectionBounds,
      siblings,
      moved: false,
      clicked: node.id,
      additive,
    });
  }

  function onPointerMove(event: ReactPointerEvent<HTMLDivElement>) {
    const g = gesture.current;
    if (!g || g.pointer !== event.pointerId) return;
    if (g.kind === "edge") {
      const from = byId.get(g.from);
      if (from) setEdgeDraft({ from: sidePoint(from, g.side), to: toWorld(event.clientX, event.clientY) });
      return;
    }
    const dx = event.clientX - g.sx;
    const dy = event.clientY - g.sy;
    if (g.kind === "pan") {
      if (Math.abs(dx) + Math.abs(dy) > 3) g.moved = true;
      setView({ ...g.view, x: g.view.x + dx, y: g.view.y + dy });
    } else if (g.kind === "marquee") {
      if (!g.moved && Math.abs(dx) + Math.abs(dy) <= 3) return;
      g.moved = true;
      const box = rootRef.current?.getBoundingClientRect();
      const left = box?.left ?? 0;
      const top = box?.top ?? 0;
      setMarqueeBox(normalizeRect({ x: g.sx - left, y: g.sy - top }, { x: event.clientX - left, y: event.clientY - top }));
      const worldRect = normalizeRect(g.startWorld, toWorld(event.clientX, event.clientY));
      const hitIds = nodesInRect(doc, worldRect);
      setSelected(g.additive ? new Set([...g.baseSelection, ...hitIds]) : new Set(hitIds));
      setSelectedEdge(null);
    } else if (g.kind === "move") {
      if (!g.moved && Math.abs(dx) + Math.abs(dy) <= 3) return;
      g.moved = true;
      let moveDx = dx / v.zoom;
      let moveDy = dy / v.zoom;
      if (!event.altKey && g.baseSelectionBounds) {
        const candidate: Rect = {
          x: g.baseSelectionBounds.x + moveDx,
          y: g.baseSelectionBounds.y + moveDy,
          width: g.baseSelectionBounds.width,
          height: g.baseSelectionBounds.height,
        };
        const snapped = computeSnapGuides(candidate, g.siblings, Math.max(4, 6 / v.zoom));
        let snappedX = false;
        let snappedY = false;
        if (snapped.guides.some((guide) => guide.axis === "x")) {
          moveDx += snapped.dx;
          snappedX = true;
        }
        if (snapped.guides.some((guide) => guide.axis === "y")) {
          moveDy += snapped.dy;
          snappedY = true;
        }
        if (snapToGrid) {
          if (!snappedX) moveDx = snapValue(g.baseSelectionBounds.x + moveDx, GRID_SIZE) - g.baseSelectionBounds.x;
          if (!snappedY) moveDy = snapValue(g.baseSelectionBounds.y + moveDy, GRID_SIZE) - g.baseSelectionBounds.y;
        }
        setGuides(snapped.guides);
      } else {
        setGuides([]);
      }
      g.latest = moveNodes(g.base, g.ids, moveDx, moveDy);
      setDraft(g.latest);
    } else if (g.kind === "resize") {
      let nextDx = dx / v.zoom;
      let nextDy = dy / v.zoom;
      if (snapToGrid && !event.altKey) {
        const east = g.corner === "ne" || g.corner === "se";
        const south = g.corner === "sw" || g.corner === "se";
        const targetX = east ? g.rect.x + g.rect.width + nextDx : g.rect.x + nextDx;
        const targetY = south ? g.rect.y + g.rect.height + nextDy : g.rect.y + nextDy;
        nextDx = snapValue(targetX, GRID_SIZE) - (east ? g.rect.x + g.rect.width : g.rect.x);
        nextDy = snapValue(targetY, GRID_SIZE) - (south ? g.rect.y + g.rect.height : g.rect.y);
      }
      g.latest = updateNode(g.base, g.id, resizedRect(g.rect, g.corner, nextDx, nextDy, g.keepsRatio !== event.shiftKey));
      setDraft(g.latest);
    }
  }

  function end(event: ReactPointerEvent<HTMLDivElement>) {
    const g = gesture.current;
    if (!g || g.pointer !== event.pointerId) return;
    gesture.current = null;
    setBusy(false);
    setGuides([]);
    setMarqueeBox(null);
    if (g.kind === "pan") {
      if (!g.moved) { setSelected(new Set()); setSelectedEdge(null); setEditing(null); }
    } else if (g.kind === "marquee") {
      if (!g.moved) { setSelected(new Set()); setSelectedEdge(null); setEditing(null); }
    } else if (g.kind === "move") {
      if (g.moved && g.latest) commit(g.latest);
      else if (!g.moved && !g.additive && selected.size > 1) setSelected(new Set([g.clicked]));
    } else if (g.kind === "resize") {
      if (g.latest) commit(g.latest);
    } else if (g.kind === "edge") {
      setEdgeDraft(null);
      const at = toWorld(event.clientX, event.clientY);
      const from = byId.get(g.from);
      const hit = [...nodes].reverse().find((n) => n.id !== g.from && !isGroupNode(n) && pointIn(n, at))
        ?? [...nodes].reverse().find((n) => n.id !== g.from && pointIn(n, at));
      if (from && hit) {
        const fromCenter = { x: from.x + from.width / 2, y: from.y + from.height / 2 };
        commit(addEdge(doc, { fromNode: from.id, fromSide: g.side, toNode: hit.id, toSide: facingSide(hit, fromCenter), toEnd: "arrow" }));
      }
    }
    setDraft(null);
  }

  function onDoubleClick(event: React.MouseEvent<HTMLDivElement>) {
    // A press captures the pointer on the board, which makes the board the
    // click's target; what was double-clicked is what lies under the pointer.
    const target = document.elementFromPoint(event.clientX, event.clientY) ?? (event.target as Element);
    if (!rootRef.current?.contains(target)) return;
    if (target.closest("[data-chrome]")) return;
    const partEl = target.closest<HTMLElement>("[data-part]");
    const part = partEl?.dataset.part;
    if (part === "body" || part === "handle" || part === "connector") return;
    if (part === "edge") {
      const edgeId = partEl?.dataset.edgeId ?? null;
      if (edgeId) {
        setSelected(new Set());
        setSelectedEdge(edgeId);
        if (editable) setEdgeLabelAutoEditToken((t) => t + 1);
      }
      return;
    }
    if (!part) {
      if (!editable) return;
      const at = toWorld(event.clientX, event.clientY);
      const result = addNodes(doc, [{ type: "text", text: "", width: 260, height: 140 }], at);
      commit(result.doc);
      setSelected(new Set(result.ids));
      setEditing(result.ids[0]);
      return;
    }
    const id = partEl!.closest<HTMLElement>("[data-node-id]")?.dataset.nodeId;
    const node = id ? byId.get(id) : undefined;
    if (!node) return;
    if (isTextNode(node) && editable) setEditing(node.id);
    else if (isGroupNode(node) && editable) setEditing(node.id);
    else if (canLive(node)) { setSelected(new Set([node.id])); setLiveId(node.id); }
    else if (!isGroupNode(node)) onOpenNode?.(node);
  }

  function onKeyDown(event: React.KeyboardEvent<HTMLDivElement>) {
    const target = event.target as HTMLElement;
    if (event.key === "Escape" && liveId) { setLiveId(null); rootRef.current?.focus({ preventScroll: true }); return; }
    if (target.closest("input, textarea, [contenteditable=true], [data-part=body]")) return;
    const mod = event.metaKey || event.ctrlKey;
    const lower = event.key.toLowerCase();
    if (event.code === "Space" && !mod && !event.altKey) {
      event.preventDefault();
      if (!event.repeat) setSpacePanning(true);
      return;
    }
    if (mod && lower === "f") {
      event.preventDefault();
      setSearchOpen((prev) => !prev);
    } else if (mod && lower === "z") {
      event.preventDefault();
      if (event.shiftKey) redo(); else undo();
    } else if (mod && lower === "y") {
      event.preventDefault(); redo();
    } else if (mod && lower === "d" && editable) {
      if (selected.size) {
        event.preventDefault();
        duplicateSelection();
      }
    } else if (mod && lower === "a") {
      event.preventDefault(); setSelected(new Set(nodes.map((n) => n.id)));
    } else if ((event.key === "Delete" || event.key === "Backspace") && editable) {
      if (selected.size) { event.preventDefault(); commit(removeNodes(doc, selected)); setSelected(new Set()); }
      else if (activeEdge) { event.preventDefault(); commit(removeEdges(doc, [activeEdge.id])); setSelectedEdge(null); }
    } else if (event.key === "Escape") {
      if (searchOpen) setSearchOpen(false);
      else { setSelected(new Set()); setSelectedEdge(null); }
    } else if (event.key === "Enter" && selected.size === 1) {
      const node = byId.get([...selected][0]);
      if (node && isTextNode(node) && editable) { event.preventDefault(); setEditing(node.id); }
      else if (node && !isGroupNode(node)) onOpenNode?.(node);
    }
  }

  function onCopy(event: React.ClipboardEvent<HTMLDivElement>) {
    if (!selected.size || (event.target as HTMLElement).closest("input, textarea, [contenteditable=true], [data-part=body]")) return;
    const clip = extractSubgraph(doc, selected);
    if (!clip.nodes.length) return;
    event.preventDefault();
    event.clipboardData.setData(CANVAS_CLIP_MIME, JSON.stringify(clip));
    event.clipboardData.setData("text/plain", "");
  }

  function onPaste(event: React.ClipboardEvent<HTMLDivElement>) {
    if (!editable || (event.target as HTMLElement).closest("input, textarea, [contenteditable=true], [data-part=body]")) return;
    const rawClip = event.clipboardData.getData(CANVAS_CLIP_MIME);
    const clip = rawClip ? parseClipboard(rawClip) : null;
    if (clip) {
      event.preventDefault();
      const viewport: Rect = { x: -v.x / v.zoom, y: -v.y / v.zoom, width: size.width / v.zoom, height: size.height / v.zoom };
      const clipBounds = boundsOf(clip.nodes);
      const insideView = clipBounds ? intersects(clipBounds, viewport) : true;
      const result = insertClipboard(doc, clip, insideView ? { offset: { x: 32, y: 32 } } : { at: viewCenter() });
      commit(result.doc);
      setSelected(new Set(result.ids));
      setSelectedEdge(null);
      return;
    }
    const pasted = event.clipboardData.getData("text/plain").trim();
    if (!pasted) return;
    event.preventDefault();
    api.add([/^https?:\/\/\S+$/i.test(pasted)
      ? { type: "link", url: pasted, width: 400, height: 120 }
      : { type: "text", text: pasted, width: 320, height: Math.min(480, 80 + 20 * pasted.split("\n").length) }]);
  }

  function onDrop(event: React.DragEvent<HTMLDivElement>) {
    if (!editable) return;
    event.preventDefault();
    const at = toWorld(event.clientX, event.clientY);
    const uri = event.dataTransfer.getData("text/uri-list").split("\n").find((line) => line && !line.startsWith("#"))
      ?? event.dataTransfer.getData("text/plain").trim();
    if (!event.dataTransfer.files.length && /^https?:\/\/\S+$/i.test(uri)) {
      api.add([{ type: "link", url: uri, width: 400, height: 120 }], at);
      return;
    }
    onDropData?.(event.dataTransfer, at, api);
  }

  // Cards outside the view (with a view's margin) keep their frame but not their content.
  const visible: Rect = {
    x: (-v.x - size.width) / v.zoom, y: (-v.y - size.height) / v.zoom,
    width: (size.width * 3) / v.zoom, height: (size.height * 3) / v.zoom,
  };
  const single = selected.size === 1 ? byId.get([...selected][0]) : undefined;
  const selectedNodes = useMemo(() => nodes.filter((n) => selected.has(n.id)), [nodes, selected]);
  const sharedColor = useMemo(() => {
    if (!selectedNodes.length) return undefined;
    const first = selectedNodes[0].color ?? null;
    return selectedNodes.every((n) => (n.color ?? null) === first) ? first : undefined;
  }, [selectedNodes]);
  const live = single && !busy && single.id === liveId ? single.id : null;
  const header = headerHeight(v.zoom);
  const selection = boundsOf(selectedNodes);
  const handle = 10 / v.zoom;
  const activeEdgeMidpoint = useMemo(() => {
    if (!activeEdge) return null;
    const from = byId.get(activeEdge.fromNode);
    const to = byId.get(activeEdge.toNode);
    if (!from || !to) return null;
    const fromSide = activeEdge.fromSide ?? facingSide(from, { x: to.x + to.width / 2, y: to.y + to.height / 2 });
    const toSide = activeEdge.toSide ?? facingSide(to, { x: from.x + from.width / 2, y: from.y + from.height / 2 });
    return edgeMidpoint(sidePoint(from, fromSide), fromSide, sidePoint(to, toSide), toSide);
  }, [activeEdge, byId]);

  return (
    <div
      ref={rootRef}
      className={styles.root}
      style={{ ["--wb-unzoom" as string]: 1 / Math.max(v.zoom, 0.35) }}
      tabIndex={0}
      data-busy={busy || undefined}
      data-tool={toolMode}
      data-space-pan={spacePanning || undefined}
      onPointerDown={onPointerDown}
      onPointerMove={onPointerMove}
      onPointerUp={end}
      onPointerCancel={end}
      onDoubleClick={onDoubleClick}
      // Focusing something inside must never scroll the board itself.
      onScroll={(event) => { event.currentTarget.scrollTop = 0; event.currentTarget.scrollLeft = 0; }}
      onKeyDown={onKeyDown}
      onCopy={onCopy}
      onPaste={onPaste}
      onDragOver={(event) => {
        if (!editable) return;
        event.preventDefault();
        // A drag that only allows a move (a file tree row) is still taken:
        // the board places it and leaves the file where it is.
        const allowed = event.dataTransfer.effectAllowed;
        event.dataTransfer.dropEffect = allowed === "move" ? "move" : allowed === "link" ? "link" : "copy";
      }}
      onDrop={onDrop}
    >
      <div className={styles.grid} style={{
        backgroundSize: `${GRID_SIZE * v.zoom}px ${GRID_SIZE * v.zoom}px`,
        backgroundPosition: `${v.x}px ${v.y}px`,
      }} />
      <div className={styles.world} style={{ transform: `translate(${v.x}px, ${v.y}px) scale(${v.zoom})` }}>
        <svg className={styles.edges} aria-hidden>
          <defs>
            <marker id="wb-arrow" viewBox="0 0 10 10" refX="9" refY="5" markerWidth="7" markerHeight="7" orient="auto-start-reverse">
              <path d="M 0 0 L 10 5 L 0 10 z" fill="context-stroke" />
            </marker>
          </defs>
          {shown.edges.map((edge) => <Edge key={edge.id} edge={edge} byId={byId} selected={edge.id === activeEdge?.id} />)}
          {edgeDraft && <path className={styles.edgeDraft} d={`M ${edgeDraft.from.x} ${edgeDraft.from.y} L ${edgeDraft.to.x} ${edgeDraft.to.y}`} markerEnd="url(#wb-arrow)" />}
          {guides.map((guide, index) => (
            <line
              key={`${guide.axis}-${index}`}
              className={styles.guideLine}
              x1={guide.axis === "x" ? guide.value : guide.from}
              y1={guide.axis === "x" ? guide.from : guide.value}
              x2={guide.axis === "x" ? guide.value : guide.to}
              y2={guide.axis === "x" ? guide.to : guide.value}
              strokeWidth={1 / v.zoom}
            />
          ))}
        </svg>
        {nodes.map((node) => {
          const isSelected = selected.has(node.id);
          const color = colorValue(node.color);
          const style = { left: node.x, top: node.y, width: node.width, height: node.height, ["--wb-node-color" as string]: color };
          const onScreen = intersects(node, visible);
          if (isGroupNode(node)) {
            return (
              <div key={node.id} data-node-id={node.id} className={styles.group} data-selected={isSelected || undefined} data-colored={color ? true : undefined} style={style}>
                <div className={styles.groupLabel} data-part="header">
                  {editing === node.id ? (
                    <input
                      className={styles.groupInput}
                      data-chrome
                      aria-label={text("Group name", "分组名称")}
                      defaultValue={typeof node.label === "string" ? node.label : ""}
                      ref={(element) => element?.focus({ preventScroll: true })}
                      onKeyDown={(event) => {
                        if (event.key === "Enter") event.currentTarget.blur();
                        if (event.key === "Escape") { event.currentTarget.dataset.cancel = "1"; event.currentTarget.blur(); }
                      }}
                      onBlur={(event) => {
                        const label = event.currentTarget.value;
                        if (!event.currentTarget.dataset.cancel && label !== (node.label ?? "")) commit(updateNode(doc, node.id, { label }));
                        setEditing(null);
                      }}
                    />
                  ) : nodeTitle(node) || text("Group", "分组")}
                </div>
              </div>
            );
          }
          if (isTextNode(node)) {
            return (
              <div key={node.id} data-node-id={node.id} className={styles.note} data-selected={isSelected || undefined} data-colored={color ? true : undefined} style={style}>
                {editing === node.id ? (
                  <textarea
                    className={styles.noteEditor}
                    data-part="body"
                    ref={(element) => element?.focus({ preventScroll: true })}
                    defaultValue={node.text}
                    onChange={(event) => writeNote(node.id, event.currentTarget.value)}
                    onBlur={() => { setEditing(null); typing.current = null; }}
                    onKeyDown={(event) => { if (event.key === "Escape") event.currentTarget.blur(); }}
                  />
                ) : (
                  <>
                    <div className={styles.noteText}>
                      {node.text ? (renderText ? renderText(node.text) : <span className={styles.plain}>{node.text}</span>) : <span className={styles.placeholder}>{text("Double-click to write", "双击输入")}</span>}
                    </div>
                    <div className={styles.shield} data-part="shield" />
                  </>
                )}
                {isSelected && editable && editing !== node.id && <Handles node={node} size={handle} connectors={selected.size === 1} />}
              </div>
            );
          }
          const kindBadge = nodeKindLabel?.(node)
            ?? (isFileNode(node) ? (isFolderPath(node.file) ? text("FOLDER", "文件夹") : /\.[^./]+$/.test(node.file) ? node.file.split(".").pop()!.toUpperCase() : "") : isLinkNode(node) ? "LINK" : node.type.toUpperCase());
          return (
            <div key={node.id} data-node-id={node.id} className={styles.card} data-selected={isSelected || undefined} data-live={live === node.id || undefined} data-colored={color ? true : undefined} style={style}>
              <div className={styles.cardHeader} data-part="header" style={{ height: header, marginBottom: header * 0.15 }}>
                <span className={styles.cardKind}>{kindBadge}</span>
                <span className={styles.cardTitle} data-tip={isFileNode(node) ? node.file : isLinkNode(node) ? node.url : undefined}>{nodeTitle(node)}</span>
              </div>
              <div className={styles.cardBody} data-part={live === node.id ? "body" : undefined}>
                {onScreen ? renderContent(node, { live: live === node.id }) : null}
              </div>
              {live !== node.id && <div className={styles.shield} data-part="shield" />}
              {isSelected && editable && <Handles node={node} size={handle} connectors={selected.size === 1} />}
            </div>
          );
        })}
      </div>

      {marqueeBox && marqueeBox.width > 0 && marqueeBox.height > 0 && (
        <svg className="dag-select-band" aria-hidden="true">
          <rect x={marqueeBox.x} y={marqueeBox.y} width={marqueeBox.width} height={marqueeBox.height} rx={2} />
        </svg>
      )}

      {nodes.length === 0 && (
        <div className={styles.emptyHint}>
          {editable
            ? text("Double-click to add a note, paste a link, or use the buttons to add files.", "双击空白处加便签，粘贴链接，或用左上角按钮放文件。")
            : text("Nothing here yet.", "这里还什么都没有。")}
        </div>
      )}

      {searchOpen && (
        <WorkbenchSearch
          doc={shown}
          text={text}
          nodeKindLabel={nodeKindLabel}
          onJump={(node) => jumpToNode(node)}
          onClose={() => { setSearchOpen(false); rootRef.current?.focus({ preventScroll: true }); }}
        />
      )}

      {/* Left tool rail: interaction mode, creation tools, grid snap, search, undo/redo. */}
      <div className="dag-tool-rail" style={{ left: 16, top: 16 }} role="toolbar" aria-orientation="vertical"
        aria-label={text("Board tools", "工作台工具")} data-chrome data-quiet={nodes.length || searchOpen ? true : undefined}>
        <button type="button" className="dag-tool-btn" aria-label={text("Pan mode", "平移模式")} aria-pressed={toolMode === "pan"}
          data-tip={text("Pan board\nShift-drag to box-select", "拖动画布\nShift 拖拽可框选")} data-tip-side="right"
          onClick={() => setToolMode("pan")}>
          <Hand size={16} strokeWidth={2} aria-hidden="true" />
        </button>
        <button type="button" className="dag-tool-btn" aria-label={text("Select mode", "框选模式")} aria-pressed={toolMode === "select"}
          data-tip={text("Box select\nHold Space to pan", "框选多选\n按住空格可平移")} data-tip-side="right"
          onClick={() => setToolMode("select")}>
          <MousePointer2 size={16} strokeWidth={2} aria-hidden="true" />
        </button>
        <span className="dag-tool-sep" aria-hidden="true" />
        {editable && <>
          <button type="button" className="dag-tool-btn" aria-label={text("Note", "便签")}
            data-tip={text("Note\nOr double-click the board", "便签\n也可以双击空白处")} data-tip-side="right"
            onClick={() => api.add([{ type: "text", text: "", width: 260, height: 140 }])}>
            <StickyNote size={16} strokeWidth={2} aria-hidden="true" />
          </button>
          <LinkButton text={text} onAdd={(url) => api.add([{ type: "link", url, width: 400, height: 120 }])} />
          {tools?.(api)}
          <span className="dag-tool-sep" aria-hidden="true" />
          <button type="button" className="dag-tool-btn" aria-label={selected.size ? text("Group selection", "框起所选") : text("Group", "分组")}
            data-tip={selected.size ? text("Group the selection", "框起所选") : text("Group", "分组")} data-tip-side="right"
            onClick={() => {
              const around = boundsOf(nodes.filter((n) => selected.has(n.id) && !isGroupNode(n)));
              const pad = 40;
              api.add([around
                ? { type: "group", label: "", x: around.x - pad, y: around.y - pad - 24, width: around.width + pad * 2, height: around.height + pad * 2 + 24 }
                : { type: "group", label: "", width: 480, height: 320 }]);
            }}>
            <BoxSelect size={16} strokeWidth={2} aria-hidden="true" />
          </button>
          <button type="button" className="dag-tool-btn" aria-label={text("Snap to grid", "对齐网格")} aria-pressed={snapToGrid}
            data-tip={text("Snap to 24px grid\nHold Alt while dragging to bypass", "对齐 24px 网格\n拖动时按住 Alt 可临时忽略")} data-tip-side="right"
            onClick={() => setSnapToGrid((prev) => !prev)}>
            <Grid3x3 size={16} strokeWidth={2} aria-hidden="true" />
          </button>
          <span className="dag-tool-sep" aria-hidden="true" />
        </>}
        <button type="button" className="dag-tool-btn" aria-label={text("Find on board", "搜索画布")} aria-pressed={searchOpen}
          data-tip={text("Find card", "搜索卡片")} data-tip-side="right"
          onClick={() => setSearchOpen((prev) => !prev)}>
          <Search size={16} strokeWidth={2} aria-hidden="true" />
        </button>
        {editable && <>
          <span className="dag-tool-sep" aria-hidden="true" />
          <button type="button" className="dag-tool-btn" aria-label={text("Undo", "撤销")} disabled={!history.past.length}
            data-tip={text("Undo", "撤销")} data-tip-side="right" onClick={undo}>
            <Undo2 size={16} strokeWidth={2} aria-hidden="true" />
          </button>
          <button type="button" className="dag-tool-btn" aria-label={text("Redo", "重做")} disabled={!history.future.length}
            data-tip={text("Redo", "重做")} data-tip-side="right" onClick={redo}>
            <Redo2 size={16} strokeWidth={2} aria-hidden="true" />
          </button>
        </>}
      </div>

      {selection && !busy && editing === null && (
        <SelectionActionBar
          rawLeft={v.x + selection.x * v.zoom}
          top={Math.max(8, v.y + selection.y * v.zoom - 44 - (single && !isGroupNode(single) && !isTextNode(single) ? header * 1.15 * v.zoom : 0))}
          containerWidth={size.width}
          ariaLabel={text("Selection", "所选")}
        >
          <span className="dag-select-count">{text(`${selected.size} selected`, `已选 ${selected.size}`)}</span>
          <span className="dag-select-sep" aria-hidden="true" />
          {single && !isGroupNode(single) && !isTextNode(single) && onOpenNode && (
            <button type="button" className="dag-select-act" data-tip={text("Open in its own tab", "在标签页里打开")} onClick={() => onOpenNode(single)}>
              <SquareArrowOutUpRight size={14} strokeWidth={2} aria-hidden="true" /><span>{text("Open", "打开")}</span>
            </button>
          )}
          {single && canLive(single) && (
            <button type="button" className="dag-select-act" aria-pressed={Boolean(live)}
              data-tip={live ? text("Back to moving the card", "回到移动卡片") : text("Scroll, select and click inside the card", "在卡片里滚动、选择和点击")}
              onClick={() => setLiveId(live ? null : single.id)}>
              {live ? <Check size={14} strokeWidth={2} aria-hidden="true" /> : <MousePointerClick size={14} strokeWidth={2} aria-hidden="true" />}
              <span>{live ? text("Done", "完成") : text("Use here", "在这里操作")}</span>
            </button>
          )}
          {single && isTextNode(single) && editable && (
            <button type="button" className="dag-select-act" onClick={() => setEditing(single.id)}>
              <PenLine size={14} strokeWidth={2} aria-hidden="true" /><span>{text("Edit", "编辑")}</span>
            </button>
          )}
          {editable && selected.size >= 2 && (
            <AlignPopover
              count={selected.size}
              text={text}
              onAlign={(mode) => commit(alignNodes(doc, selected, mode))}
              onDistribute={(axis) => commit(distributeNodes(doc, selected, axis))}
            />
          )}
          {editable && (
            <button type="button" className="dag-select-act dag-select-icon" aria-label={text("Duplicate", "创建副本")}
              data-tip={text("Duplicate selection", "创建副本")} onClick={duplicateSelection}>
              <CopyPlus size={14} strokeWidth={2} aria-hidden="true" />
            </button>
          )}
          {editable && (
            <button type="button" className="dag-select-act dag-select-icon" aria-label={text("Bring to front", "置顶")}
              data-tip={text("Bring to front", "置顶")} onClick={() => commit(bringToFront(doc, selected))}>
              <BringToFront size={14} strokeWidth={2} aria-hidden="true" />
            </button>
          )}
          <button type="button" className="dag-select-act dag-select-icon" aria-label={text("Fit the selection", "缩放到所选")}
            data-tip={text("Fit the selection", "缩放到所选")} onClick={fit}>
            <Scan size={14} strokeWidth={2} aria-hidden="true" />
          </button>
          {editable && <>
            <span className="dag-select-sep" aria-hidden="true" />
            <span className="inline-flex items-center gap-0.5 px-1" role="group" aria-label={text("Colour", "颜色")}>
              {PRESET_COLORS.map((c) => (
                <button
                  key={c}
                  type="button"
                  className={styles.swatch}
                  aria-label={text(`Colour ${c}`, `颜色 ${c}`)}
                  aria-pressed={sharedColor === c}
                  onClick={() => { let next = doc; for (const id of selected) next = updateNode(next, id, { color: c }); commit(next); }}
                >
                  <span className={styles.swatchDot} style={{ background: `var(--wb-color-${c})` }} aria-hidden="true" />
                </button>
              ))}
              <button
                type="button"
                className={styles.swatch}
                aria-label={text("No colour", "无颜色")}
                aria-pressed={sharedColor === null}
                data-tip={text("No colour", "无颜色")}
                onClick={() => { let next = doc; for (const id of selected) next = updateNode(next, id, { color: undefined }); commit(next); }}
              >
                <span className={styles.swatchDot} aria-hidden="true" />
              </button>
            </span>
            <span className="dag-select-sep" aria-hidden="true" />
            <button type="button" className="dag-select-act dag-select-danger" data-tip={text("Take off the board\nThe files stay", "从工作台拿掉\n文件本身不删")}
              onClick={() => { commit(removeNodes(doc, selected)); setSelected(new Set()); }}>
              <Trash2 size={14} strokeWidth={2} aria-hidden="true" /><span>{text("Remove", "移除")}</span>
            </button>
          </>}
          <button type="button" className="dag-select-act dag-select-icon" aria-label={text("Clear selection", "取消选择")}
            data-tip={text("Clear selection", "取消选择")} data-tip-keys="Esc" onClick={() => setSelected(new Set())}>
            <X size={14} strokeWidth={2} aria-hidden="true" />
          </button>
        </SelectionActionBar>
      )}

      {activeEdge && activeEdgeMidpoint && !busy && editing === null && (
        <WorkbenchEdgeBar
          edge={activeEdge}
          screenX={v.x + activeEdgeMidpoint.x * v.zoom}
          screenY={v.y + activeEdgeMidpoint.y * v.zoom}
          containerWidth={size.width}
          containerHeight={size.height}
          editable={editable}
          autoEditLabelToken={edgeLabelAutoEditToken}
          text={text}
          onUpdate={(patch) => commit(updateEdge(doc, activeEdge.id, patch))}
          onReverse={() => commit(reverseEdge(doc, activeEdge.id))}
          onDelete={() => { commit(removeEdges(doc, [activeEdge.id])); setSelectedEdge(null); }}
          onClose={() => setSelectedEdge(null)}
        />
      )}

      <div className="dag-tool-rail" style={{ right: 16, top: 16 }} role="toolbar" aria-orientation="vertical"
        aria-label={text("Zoom", "缩放")} data-chrome data-quiet>
        <button type="button" className="dag-tool-btn" aria-label={text("Zoom in", "放大")} data-tip={text("Zoom in", "放大")} data-tip-side="left"
          onClick={() => zoomBy(1.25)}>
          {icons?.zoomIn ?? <ZoomIn size={16} strokeWidth={2} aria-hidden="true" />}
        </button>
        <button type="button" className="dag-tool-btn dag-zoom-readout" data-tip={text("Back to 100%", "回到 100%")} data-tip-side="left"
          onClick={() => animateViewTo({ zoom: 1, x: size.width / 2 - (size.width / 2 - v.x) / v.zoom, y: size.height / 2 - (size.height / 2 - v.y) / v.zoom })}>
          {Math.round(v.zoom * 100)}%
        </button>
        <button type="button" className="dag-tool-btn" aria-label={text("Zoom out", "缩小")} data-tip={text("Zoom out", "缩小")} data-tip-side="left"
          onClick={() => zoomBy(1 / 1.25)}>
          {icons?.zoomOut ?? <ZoomOut size={16} strokeWidth={2} aria-hidden="true" />}
        </button>
        <span className="dag-tool-sep" aria-hidden="true" />
        <button type="button" className="dag-tool-btn" aria-label={selected.size ? text("Fit the selection", "缩放到所选") : text("Fit everything", "看全部")}
          data-tip={selected.size ? text("Fit the selection", "缩放到所选") : text("Fit everything", "看全部")} data-tip-side="left" onClick={fit}>
          <Scan size={16} strokeWidth={2} aria-hidden="true" />
        </button>
        <button type="button" className="dag-tool-btn" aria-label={text("Minimap", "小地图")} aria-pressed={minimapOpen}
          data-tip={minimapOpen ? text("Hide minimap", "隐藏小地图") : text("Show minimap", "显示小地图")} data-tip-side="left"
          onClick={() => setMinimapOpen((prev) => !prev)}>
          <MapIcon size={16} strokeWidth={2} aria-hidden="true" />
        </button>
        <ExportButton doc={shown} text={text} nodeKindLabel={nodeKindLabel} />
      </div>

      {minimapOpen && (
        <WorkbenchMinimap
          nodes={nodes}
          selected={selected}
          view={v}
          size={size}
          ariaLabel={text("Board minimap", "工作台小地图")}
          onPanToWorld={panToWorldPoint}
        />
      )}
    </div>
  );
}

function pointIn(rect: Rect, p: Point): boolean {
  return p.x >= rect.x && p.x <= rect.x + rect.width && p.y >= rect.y && p.y <= rect.y + rect.height;
}

function fitView(nodes: Rect[], size: { width: number; height: number }): View | null {
  const box = boundsOf(nodes);
  if (!box || !size.width || !size.height) return null;
  const pad = 80;
  const zoom = clampZoom(Math.min(1, size.width / (box.width + pad * 2), size.height / (box.height + pad * 2)));
  return { zoom, x: size.width / 2 - (box.x + box.width / 2) * zoom, y: size.height / 2 - (box.y + box.height / 2) * zoom };
}

function Handles({ node, size, connectors }: { node: Rect; size: number; connectors: boolean }) {
  const corners: Corner[] = ["nw", "ne", "sw", "se"];
  const sides: CanvasSide[] = ["top", "right", "bottom", "left"];
  return (
    <>
      {corners.map((corner) => (
        <div key={corner} className={styles.handle} data-part="handle" data-corner={corner} style={{
          width: size, height: size,
          left: corner.endsWith("w") ? -size / 2 : undefined, right: corner.endsWith("e") ? -size / 2 : undefined,
          top: corner.startsWith("n") ? -size / 2 : undefined, bottom: corner.startsWith("s") ? -size / 2 : undefined,
          cursor: corner === "nw" || corner === "se" ? "nwse-resize" : "nesw-resize",
        }} />
      ))}
      {connectors && sides.map((side) => {
        const p = sidePoint({ x: 0, y: 0, width: node.width, height: node.height }, side);
        const offset = size * 1.6;
        return (
          <div key={side} className={styles.connector} data-part="connector" data-side={side} style={{
            width: size, height: size,
            left: p.x - size / 2 + (side === "right" ? offset : side === "left" ? -offset : 0),
            top: p.y - size / 2 + (side === "bottom" ? offset : side === "top" ? -offset : 0),
          }} />
        );
      })}
    </>
  );
}

function Edge({ edge, byId, selected }: { edge: CanvasEdge; byId: Map<string, CanvasNode>; selected: boolean }) {
  const from = byId.get(edge.fromNode);
  const to = byId.get(edge.toNode);
  if (!from || !to) return null;
  const fromSide = edge.fromSide ?? facingSide(from, { x: to.x + to.width / 2, y: to.y + to.height / 2 });
  const toSide = edge.toSide ?? facingSide(to, { x: from.x + from.width / 2, y: from.y + from.height / 2 });
  const a = sidePoint(from, fromSide);
  const b = sidePoint(to, toSide);
  const d = edgePath(a, fromSide, b, toSide);
  const mid = edgeMidpoint(a, fromSide, b, toSide);
  const color = colorValue(edge.color);
  return (
    <g style={color ? { ["--wb-edge-color" as string]: color } : undefined}>
      <path className={styles.edgeHit} d={d} data-part="edge" data-edge-id={edge.id} />
      <path className={styles.edge} data-selected={selected || undefined} d={d}
        markerEnd={edge.toEnd === "none" ? undefined : "url(#wb-arrow)"}
        markerStart={edge.fromEnd === "arrow" ? "url(#wb-arrow)" : undefined} />
      {typeof edge.label === "string" && edge.label && (
        <text className={styles.edgeLabel} x={mid.x} y={mid.y}>{edge.label}</text>
      )}
    </g>
  );
}

function SelectionActionBar({
  rawLeft,
  top,
  containerWidth,
  ariaLabel,
  children,
}: {
  rawLeft: number;
  top: number;
  containerWidth: number;
  ariaLabel: string;
  children: ReactNode;
}) {
  const barRef = useRef<HTMLDivElement>(null);
  const [barWidth, setBarWidth] = useState(0);

  useEffect(() => {
    const el = barRef.current;
    if (!el) return;
    const measure = () => setBarWidth(el.getBoundingClientRect().width);
    const raf = typeof window.requestAnimationFrame === "function"
      ? window.requestAnimationFrame(measure)
      : null;
    if (typeof ResizeObserver === "undefined") {
      return () => { if (raf !== null) window.cancelAnimationFrame?.(raf); };
    }
    const ro = new ResizeObserver(measure);
    ro.observe(el);
    return () => {
      if (raf !== null) window.cancelAnimationFrame?.(raf);
      ro.disconnect();
    };
  }, [children]);

  const left = clampSelectionBarLeft(rawLeft, containerWidth, barWidth);
  return (
    <div
      ref={barRef}
      className="dag-select-bar"
      role="toolbar"
      aria-label={ariaLabel}
      data-chrome
      style={{ left, top }}
    >
      {children}
    </div>
  );
}

function AlignPopover({
  count,
  text,
  onAlign,
  onDistribute,
}: {
  count: number;
  text: WorkbenchText;
  onAlign: (mode: AlignMode) => void;
  onDistribute: (axis: DistributeAxis) => void;
}) {
  const [open, setOpen] = useState(false);
  const alignActions: { mode: AlignMode; label: string; icon: ReactNode }[] = [
    { mode: "left", label: text("Align left", "左对齐"), icon: <AlignStartVertical size={14} strokeWidth={2} aria-hidden="true" /> },
    { mode: "centerH", label: text("Align center horizontally", "水平居中"), icon: <AlignCenterVertical size={14} strokeWidth={2} aria-hidden="true" /> },
    { mode: "right", label: text("Align right", "右对齐"), icon: <AlignEndVertical size={14} strokeWidth={2} aria-hidden="true" /> },
    { mode: "top", label: text("Align top", "顶对齐"), icon: <AlignStartHorizontal size={14} strokeWidth={2} aria-hidden="true" /> },
    { mode: "centerV", label: text("Align middle vertically", "垂直居中"), icon: <AlignCenterHorizontal size={14} strokeWidth={2} aria-hidden="true" /> },
    { mode: "bottom", label: text("Align bottom", "底对齐"), icon: <AlignEndHorizontal size={14} strokeWidth={2} aria-hidden="true" /> },
  ];

  return (
    <Popover open={open} onOpenChange={setOpen}>
      <PopoverTrigger asChild>
        <button
          type="button"
          className="dag-select-act dag-select-icon"
          aria-label={text("Align and distribute", "对齐与分布")}
          aria-expanded={open}
          data-tip={open ? undefined : text("Align & distribute", "对齐与分布")}
        >
          <AlignStartVertical size={14} strokeWidth={2} aria-hidden="true" />
        </button>
      </PopoverTrigger>
      <PopoverContent side="top" align="start" sideOffset={8} className="flex w-auto flex-col gap-1 rounded-xl p-1" data-chrome>
        <div className="flex items-center gap-0.5" role="group" aria-label={text("Align", "对齐")}>
          {alignActions.map((action) => (
            <Button
              key={action.mode}
              type="button"
              variant="ghost"
              size="icon-sm"
              aria-label={action.label}
              title={action.label}
              onClick={() => { onAlign(action.mode); setOpen(false); }}
            >
              {action.icon}
            </Button>
          ))}
        </div>
        {count >= 3 && (
          <div className="flex items-center gap-0.5 border-t border-border-light pt-1" role="group" aria-label={text("Distribute", "等距分布")}>
            <Button
              type="button"
              variant="ghost"
              size="sm"
              className="flex-1 justify-start"
              onClick={() => { onDistribute("horizontal"); setOpen(false); }}
            >
              <AlignHorizontalDistributeCenter size={14} strokeWidth={2} aria-hidden="true" />
              <span>{text("Space H", "水平等距")}</span>
            </Button>
            <Button
              type="button"
              variant="ghost"
              size="sm"
              className="flex-1 justify-start"
              onClick={() => { onDistribute("vertical"); setOpen(false); }}
            >
              <AlignVerticalDistributeCenter size={14} strokeWidth={2} aria-hidden="true" />
              <span>{text("Space V", "垂直等距")}</span>
            </Button>
          </div>
        )}
      </PopoverContent>
    </Popover>
  );
}

function ExportButton({
  doc,
  text,
  nodeKindLabel,
}: {
  doc: CanvasDoc;
  text: WorkbenchText;
  nodeKindLabel?: (node: CanvasNode) => string | undefined;
}) {
  const [open, setOpen] = useState(false);
  const [busy, setBusy] = useState(false);

  const exportPng = async (theme: "dark" | "light") => {
    setBusy(true);
    try {
      await downloadCanvasPng(doc, theme, `workbench-${theme}.png`, nodeKindLabel);
      setOpen(false);
    } catch (failure) {
      console.warn("workbench png export failed", failure);
    } finally {
      setBusy(false);
    }
  };

  return (
    <Popover open={open} onOpenChange={setOpen}>
      <PopoverTrigger asChild>
        <button
          type="button"
          className="dag-tool-btn"
          aria-label={text("Export", "导出")}
          aria-expanded={open}
          data-tip={open ? undefined : text("Export SVG or PNG", "导出 SVG 或 PNG")}
          data-tip-side="left"
        >
          <Download size={16} strokeWidth={2} aria-hidden="true" />
        </button>
      </PopoverTrigger>
      <PopoverContent side="left" align="end" sideOffset={12} className="flex w-44 flex-col gap-0.5 rounded-xl p-1" data-chrome>
        <button
          type="button"
          className={itemCls(false)}
          onClick={() => { downloadCanvasSvg(doc, "dark", "workbench-dark.svg", nodeKindLabel); setOpen(false); }}
        >
          <FileCode2 size={14} strokeWidth={2} aria-hidden="true" />
          <span>{text("SVG (Dark)", "SVG（深色）")}</span>
        </button>
        <button
          type="button"
          className={itemCls(false)}
          onClick={() => { downloadCanvasSvg(doc, "light", "workbench-light.svg", nodeKindLabel); setOpen(false); }}
        >
          <FileCode2 size={14} strokeWidth={2} aria-hidden="true" />
          <span>{text("SVG (Light)", "SVG（浅色）")}</span>
        </button>
        <button
          type="button"
          className={itemCls(false)}
          disabled={busy}
          onClick={() => void exportPng("dark")}
        >
          <ImageIcon size={14} strokeWidth={2} aria-hidden="true" />
          <span>{text("PNG (Dark)", "PNG（深色）")}</span>
        </button>
        <button
          type="button"
          className={itemCls(false)}
          disabled={busy}
          onClick={() => void exportPng("light")}
        >
          <ImageIcon size={14} strokeWidth={2} aria-hidden="true" />
          <span>{text("PNG (Light)", "PNG（浅色）")}</span>
        </button>
      </PopoverContent>
    </Popover>
  );
}

/** A link card's address, typed in place (Electron has no window.prompt). */
function LinkButton({ text, onAdd }: { text: WorkbenchText; onAdd: (url: string) => void }) {
  const [open, setOpen] = useState(false);
  const [value, setValue] = useState("https://");
  const url = value.trim();
  const valid = /^https?:\/\/\S+\.\S+$/i.test(url) || /^https?:\/\/(localhost|127\.0\.0\.1)(:\d+)?(\/\S*)?$/i.test(url);
  const submit = () => { if (!valid) return; onAdd(url); setOpen(false); setValue("https://"); };
  return (
    <Popover open={open} onOpenChange={setOpen}>
      <PopoverTrigger asChild>
        <button
          type="button"
          className="dag-tool-btn"
          aria-expanded={open}
          aria-pressed={open}
          aria-label={text("Link", "链接")}
          data-tip={open ? undefined : text("Web link\nOr paste one on the board", "网页链接\n也可以直接粘贴到工作台")}
          data-tip-side="right"
        >
          <Link2 size={16} strokeWidth={2} aria-hidden="true" />
        </button>
      </PopoverTrigger>
      {/* Concentric radii: rounded-xl (12px) = p-1 (4px) + rounded-md (8px) Input/Button. */}
      <PopoverContent
        side="right"
        align="start"
        sideOffset={12}
        className="flex w-[min(360px,calc(100vw-24px))] flex-row items-center gap-1.5 rounded-xl p-1"
        data-chrome
      >
        <Input
          autoFocus
          value={value}
          aria-label={text("Link address", "链接地址")}
          className="h-(--ui-button-h-sm) min-w-0 flex-1 bg-bg-input text-fs-sm"
          onChange={(event) => setValue(event.target.value)}
          onKeyDown={(event) => {
            if (event.key === "Enter") submit();
          }}
        />
        <Button type="button" variant="default" size="sm" disabled={!valid} onClick={submit}>
          {text("Add", "放入")}
        </Button>
      </PopoverContent>
    </Popover>
  );
}
