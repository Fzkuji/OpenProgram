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
  addEdge, addNodes, boundsOf, bringToFront, dragSet, drawableNodes, facingSide, intersects, isFileNode,
  isFolderPath, isGroupNode, isLinkNode, isTextNode, moveNodes, nodeTitle, PRESET_COLORS, rectOf, removeEdges, removeNodes,
  resizedRect, sidePoint, updateNode,
  type CanvasDoc, type CanvasEdge, type CanvasNode, type CanvasSide, type Corner, type NewNode, type Point, type Rect,
} from "@/lib/workbench/json-canvas";
import { BoxSelect, BringToFront, Check, Link2, ZoomIn, ZoomOut, MousePointerClick, PenLine, Scan, SquareArrowOutUpRight, StickyNote, Trash2, X } from "lucide-react";
import { Button } from "@/components/ui/button";
import { Input } from "@/components/ui/input";
import { Popover, PopoverContent, PopoverTrigger } from "@/components/ui/popover";
import styles from "./workbench.module.css";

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
type Gesture =
  | { kind: "pan"; pointer: number; sx: number; sy: number; view: View; moved: boolean }
  | { kind: "move"; pointer: number; sx: number; sy: number; ids: string[]; base: CanvasDoc; moved: boolean; clicked: string; additive: boolean; latest?: CanvasDoc }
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
  const reach = Math.max(40, Math.hypot(b.x - a.x, b.y - a.y) * 0.4);
  const out = (p: Point, side: CanvasSide) => ({
    x: p.x + (side === "right" ? reach : side === "left" ? -reach : 0),
    y: p.y + (side === "bottom" ? reach : side === "top" ? -reach : 0),
  });
  const c1 = out(a, sa);
  const c2 = out(b, sb);
  return `M ${a.x} ${a.y} C ${c1.x} ${c1.y}, ${c2.x} ${c2.y}, ${b.x} ${b.y}`;
}

export function Workbench({ doc, onChange, renderContent, renderText, onOpenNode, tools, keepsRatio, onDropData, initialView, onViewChange, text = english, icons }: WorkbenchProps) {
  const editable = Boolean(onChange);
  const rootRef = useRef<HTMLDivElement>(null);
  const [size, setSize] = useState({ width: 0, height: 0 });
  const [view, setView] = useState<View | null>(() => initialView && [initialView.x, initialView.y, initialView.zoom].every(Number.isFinite)
    ? { ...initialView, zoom: clampZoom(initialView.zoom) } : null);
  const [picked, setSelected] = useState<Set<string>>(() => new Set());
  const [selectedEdge, setSelectedEdge] = useState<string | null>(null);
  const [draft, setDraft] = useState<CanvasDoc | null>(null);
  const [editing, setEditing] = useState<string | null>(null);
  /** The card whose content takes the pointer (double-click to enter, Esc to leave). */
  const [liveId, setLiveId] = useState<string | null>(null);
  const [edgeDraft, setEdgeDraft] = useState<{ from: Point; to: Point } | null>(null);
  const [busy, setBusy] = useState(false);
  const gesture = useRef<Gesture | null>(null);
  const [history, setHistory] = useState<{ past: CanvasDoc[]; future: CanvasDoc[] }>({ past: [], future: [] });

  const shown = draft ?? doc;
  const nodes = useMemo(() => drawableNodes(shown), [shown]);
  const byId = useMemo(() => new Map(nodes.map((n) => [n.id, n])), [nodes]);
  // A node another editor removed is no longer selected.
  const selected = useMemo(() => new Set([...picked].filter((id) => byId.has(id))), [picked, byId]);
  // Until the view is first moved, it fits what is on the board.
  const v = view ?? fitView(nodes, size) ?? { x: size.width / 2, y: size.height / 2, zoom: 1 };

  useLayoutEffect(() => {
    const root = rootRef.current;
    if (!root) return;
    const observer = new ResizeObserver(([entry]) => setSize({ width: entry.contentRect.width, height: entry.contentRect.height }));
    observer.observe(root);
    return () => observer.disconnect();
  }, []);

  useEffect(() => { if (view) onViewChange?.(view); }, [view, onViewChange]);
  const shownView = useRef(v);
  useEffect(() => { shownView.current = v; });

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
    setView({ ...v, zoom: clampZoom(v.zoom * factor), x: size.width / 2 - (size.width / 2 - v.x) * (clampZoom(v.zoom * factor) / v.zoom), y: size.height / 2 - (size.height / 2 - v.y) * (clampZoom(v.zoom * factor) / v.zoom) });
  }
  function fit() {
    const target = selected.size ? nodes.filter((n) => selected.has(n.id)) : nodes;
    const next = fitView(target, size);
    if (next) setView(next);
  }

  function begin(event: ReactPointerEvent<HTMLDivElement>, next: Gesture) {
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
      begin(event, { kind: "pan", pointer: event.pointerId, sx: event.clientX, sy: event.clientY, view: v, moved: false });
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
      begin(event, { kind: "resize", pointer: event.pointerId, sx: event.clientX, sy: event.clientY, id: node.id,
        corner: partEl!.dataset.corner as Corner, rect: rectOf(node), base: doc, keepsRatio: Boolean(keepsRatio?.(node)) });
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
    begin(event, { kind: "move", pointer: event.pointerId, sx: event.clientX, sy: event.clientY,
      ids: dragSet(doc, selection), base: doc, moved: false, clicked: node.id, additive });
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
    } else if (g.kind === "move") {
      if (!g.moved && Math.abs(dx) + Math.abs(dy) <= 3) return;
      g.moved = true;
      g.latest = moveNodes(g.base, g.ids, dx / v.zoom, dy / v.zoom);
      setDraft(g.latest);
    } else if (g.kind === "resize") {
      g.latest = updateNode(g.base, g.id, resizedRect(g.rect, g.corner, dx / v.zoom, dy / v.zoom, g.keepsRatio !== event.shiftKey));
      setDraft(g.latest);
    }
  }

  function end(event: ReactPointerEvent<HTMLDivElement>) {
    const g = gesture.current;
    if (!g || g.pointer !== event.pointerId) return;
    gesture.current = null;
    setBusy(false);
    if (g.kind === "pan") {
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
    if (part === "body" || part === "handle" || part === "connector" || part === "edge") return;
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
    else if (isFileNode(node)) { setSelected(new Set([node.id])); setLiveId(node.id); }
    else if (!isGroupNode(node)) onOpenNode?.(node);
  }

  function onKeyDown(event: React.KeyboardEvent<HTMLDivElement>) {
    const target = event.target as HTMLElement;
    if (event.key === "Escape" && liveId) { setLiveId(null); rootRef.current?.focus({ preventScroll: true }); return; }
    if (target.closest("input, textarea, [contenteditable=true], [data-part=body]")) return;
    const mod = event.metaKey || event.ctrlKey;
    if (mod && event.key.toLowerCase() === "z") {
      event.preventDefault();
      if (event.shiftKey) redo(); else undo();
    } else if (mod && event.key.toLowerCase() === "y") {
      event.preventDefault(); redo();
    } else if (mod && event.key.toLowerCase() === "a") {
      event.preventDefault(); setSelected(new Set(nodes.map((n) => n.id)));
    } else if ((event.key === "Delete" || event.key === "Backspace") && editable) {
      if (selected.size) { event.preventDefault(); commit(removeNodes(doc, selected)); setSelected(new Set()); }
      else if (selectedEdge) { event.preventDefault(); commit(removeEdges(doc, [selectedEdge])); setSelectedEdge(null); }
    } else if (event.key === "Escape") {
      setSelected(new Set()); setSelectedEdge(null);
    } else if (event.key === "Enter" && selected.size === 1) {
      const node = byId.get([...selected][0]);
      if (node && isTextNode(node) && editable) { event.preventDefault(); setEditing(node.id); }
      else if (node && !isGroupNode(node)) onOpenNode?.(node);
    }
  }

  function onPaste(event: React.ClipboardEvent<HTMLDivElement>) {
    if (!editable || (event.target as HTMLElement).closest("input, textarea, [contenteditable=true], [data-part=body]")) return;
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

  return (
    <div
      ref={rootRef}
      className={styles.root}
      style={{ ["--wb-unzoom" as string]: 1 / Math.max(v.zoom, 0.35) }}
      tabIndex={0}
      data-busy={busy || undefined}
      onPointerDown={onPointerDown}
      onPointerMove={onPointerMove}
      onPointerUp={end}
      onPointerCancel={end}
      onDoubleClick={onDoubleClick}
      // Focusing something inside must never scroll the board itself.
      onScroll={(event) => { event.currentTarget.scrollTop = 0; event.currentTarget.scrollLeft = 0; }}
      onKeyDown={onKeyDown}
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
        backgroundSize: `${24 * v.zoom}px ${24 * v.zoom}px`,
        backgroundPosition: `${v.x}px ${v.y}px`,
      }} />
      <div className={styles.world} style={{ transform: `translate(${v.x}px, ${v.y}px) scale(${v.zoom})` }}>
        <svg className={styles.edges} aria-hidden>
          <defs>
            <marker id="wb-arrow" viewBox="0 0 10 10" refX="9" refY="5" markerWidth="7" markerHeight="7" orient="auto-start-reverse">
              <path d="M 0 0 L 10 5 L 0 10 z" fill="context-stroke" />
            </marker>
          </defs>
          {shown.edges.map((edge) => <Edge key={edge.id} edge={edge} byId={byId} selected={edge.id === selectedEdge} />)}
          {edgeDraft && <path className={styles.edgeDraft} d={`M ${edgeDraft.from.x} ${edgeDraft.from.y} L ${edgeDraft.to.x} ${edgeDraft.to.y}`} markerEnd="url(#wb-arrow)" />}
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
          return (
            <div key={node.id} data-node-id={node.id} className={styles.card} data-selected={isSelected || undefined} data-live={live === node.id || undefined} data-colored={color ? true : undefined} style={style}>
              <div className={styles.cardHeader} data-part="header" style={{ height: header, marginBottom: header * 0.15 }}>
                <span className={styles.cardKind}>{isFileNode(node) ? (isFolderPath(node.file) ? text("FOLDER", "文件夹") : /\.[^./]+$/.test(node.file) ? node.file.split(".").pop()!.toUpperCase() : "") : isLinkNode(node) ? "LINK" : node.type.toUpperCase()}</span>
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

      {nodes.length === 0 && (
        <div className={styles.emptyHint}>
          {editable
            ? text("Double-click to add a note, paste a link, or use the buttons to add files.", "双击空白处加便签，粘贴链接，或用左上角按钮放文件。")
            : text("Nothing here yet.", "这里还什么都没有。")}
        </div>
      )}

      {/* The board's controls are the graph view's own (app/styles/dag/panels/tools.css):
          the add rail at the left, the zoom rail at the right, the selection's action bar. */}
      {editable && (
        <div className="dag-tool-rail" style={{ left: 16, top: 16 }} role="toolbar" aria-orientation="vertical"
          aria-label={text("Add to the board", "放到工作台")} data-chrome data-quiet={nodes.length ? true : undefined}>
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
        </div>
      )}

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
          {single && isFileNode(single) && (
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

      <div className="dag-tool-rail" style={{ right: 16, top: 16 }} role="toolbar" aria-orientation="vertical"
        aria-label={text("Zoom", "缩放")} data-chrome data-quiet>
        <button type="button" className="dag-tool-btn" aria-label={text("Zoom in", "放大")} data-tip={text("Zoom in", "放大")} data-tip-side="left"
          onClick={() => zoomBy(1.25)}>
          {icons?.zoomIn ?? <ZoomIn size={16} strokeWidth={2} aria-hidden="true" />}
        </button>
        <button type="button" className="dag-tool-btn dag-zoom-readout" data-tip={text("Back to 100%", "回到 100%")} data-tip-side="left"
          onClick={() => setView({ ...v, zoom: 1, x: size.width / 2 - (size.width / 2 - v.x) / v.zoom, y: size.height / 2 - (size.height / 2 - v.y) / v.zoom })}>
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
      </div>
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
  const color = colorValue(edge.color);
  return (
    <g style={color ? { ["--wb-edge-color" as string]: color } : undefined}>
      <path className={styles.edgeHit} d={d} data-part="edge" data-edge-id={edge.id} />
      <path className={styles.edge} data-selected={selected || undefined} d={d}
        markerEnd={edge.toEnd === "none" ? undefined : "url(#wb-arrow)"}
        markerStart={edge.fromEnd === "arrow" ? "url(#wb-arrow)" : undefined} />
      {typeof edge.label === "string" && edge.label && (
        <text className={styles.edgeLabel} x={(a.x + b.x) / 2} y={(a.y + b.y) / 2}>{edge.label}</text>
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
