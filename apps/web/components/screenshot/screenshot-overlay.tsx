"use client";

/**
 * The screenshot overlay: one per display, over everything, showing the
 * display frozen at the moment of the shortcut (apps/desktop/main/windows/
 * screenshot.js captures it). As in Snow Shot:
 *
 * - Pointing at a window outlines it; a click takes it, a drag takes any
 *   region. A magnifier shows the pixels, the position and the colour under
 *   the pointer (C copies the colour).
 * - The selection keeps eight handles and moves when dragged; the tools bar
 *   sits under it, above it when there is no room below, inside it when
 *   there is room on neither side.
 * - Marks are drawn on the selection; copy, save, pin to the screen and
 *   send to the conversation take the selection with its marks; text
 *   recognition reads the selection without them.
 *
 * Every position here is in the overlay's CSS px (the display's points);
 * the picture and the marks are in its pixels, `scale` per CSS px.
 */
import { useCallback, useEffect, useLayoutEffect, useMemo, useRef, useState, useSyncExternalStore } from "react";
import { Check, Copy, X } from "lucide-react";

import { ActionButton, AnnotateToolbar, TOOL_KEYS } from "@/components/annotate/annotate-toolbar";
import { Button } from "@/components/ui/button";
import { Spinner } from "@/components/ui/spinner";
import { HoverTip, TipBody } from "@/components/ui/tooltip";
import {
  commit, drawMarks, emptyHistory, isEmpty, nextNumber, normalized, redo, undo,
  WIDTHS, COLORS, type History, type Mark, type Point, type Tool,
} from "@/lib/annotate/marks";
import { copyText } from "@/lib/clipboard";
import { desktopBridge } from "@/lib/desktop/bridge/bridge-api";
import type { ScreenshotFrame, ScreenshotWindow, ScreenshotAction } from "@/lib/desktop/bridge/bridge-api";
import { useTranslation } from "@/lib/i18n";
import { errorDetailText } from "@/lib/net/error-text";
import {
  clampRect, handleAt, moveRect, placeBeside, placeToolbar, resizeRect, type Handle, type Rect,
} from "@/lib/screenshot/geometry";
import { clampSizePill } from "./screenshot-overlay-helpers";
import styles from "./screenshot-overlay.module.css";

type Drag =
  | { kind: "create"; from: Point }
  | { kind: "move"; from: Point; start: Rect }
  | { kind: "resize"; handle: Handle; start: Rect; from: Point }
  | { kind: "draw" };

type OcrLine = { text: string; box: [number, number, number, number] };

type OcrState =
  | { status: "loading"; rect: Rect }
  | { status: "ready"; lines: OcrLine[]; rect: Rect }
  | { status: "error"; message: string; rect: Rect };

const HANDLES: Handle[] = ["nw", "n", "ne", "e", "se", "s", "sw", "w"];
const MAGNIFIER_PIXELS = 15;
const MAGNIFIER_SIZE = 120;
const DRAG_THRESHOLD = 3;
const DEFAULT_SIZE_PILL = { width: 112, height: 22 };
const subscribeNoop = () => () => {};
const getClientMounted = () => true;
const getServerMounted = () => false;

function toHex(r: number, g: number, b: number) {
  return `#${[r, g, b].map((v) => v.toString(16).padStart(2, "0")).join("").toUpperCase()}`;
}

/** BGRA rows into an RGBA ImageData. */
function imageData(frame: ScreenshotFrame): ImageData {
  const source = frame.pixels;
  const out = new Uint8ClampedArray(frame.width * frame.height * 4);
  const stride = source.length / frame.height;
  for (let y = 0; y < frame.height; y++) {
    let s = y * stride;
    let d = y * frame.width * 4;
    for (let x = 0; x < frame.width; x++, s += 4, d += 4) {
      out[d] = source[s + 2];
      out[d + 1] = source[s + 1];
      out[d + 2] = source[s];
      out[d + 3] = 255;
    }
  }
  return new ImageData(out, frame.width, frame.height);
}

/** The colour of one frame pixel, read from the BGRA rows (no canvas readback). */
function pixelHex(frame: ScreenshotFrame, x: number, y: number) {
  const px = Math.min(frame.width - 1, Math.max(0, x));
  const py = Math.min(frame.height - 1, Math.max(0, y));
  const s = py * (frame.pixels.length / frame.height) + px * 4;
  return toHex(frame.pixels[s + 2], frame.pixels[s + 1], frame.pixels[s]);
}

async function canvasPng(canvas: HTMLCanvasElement): Promise<Uint8Array | null> {
  const blob = await new Promise<Blob | null>((resolve) => canvas.toBlob(resolve, "image/png"));
  return blob ? new Uint8Array(await blob.arrayBuffer()) : null;
}

export function ScreenshotOverlay() {
  const { text } = useTranslation();
  // Defer Electron preload bridge detection until after hydration via
  // useSyncExternalStore server/client snapshots so SSR and initial client
  // hydration both render `null` identically — preventing React #418 from
  // wiping `<html data-theme data-theme-mode>` in Light mode.
  const mounted = useSyncExternalStore(subscribeNoop, getClientMounted, getServerMounted);
  const bridge = mounted ? desktopBridge()?.screenshot : undefined;

  const baseRef = useRef<HTMLCanvasElement>(null);
  const marksRef = useRef<HTMLCanvasElement>(null);
  const magnifierRef = useRef<HTMLCanvasElement>(null);
  const ocrRef = useRef<HTMLDivElement>(null);
  const ocrReqSeqRef = useRef(0);

  const [frame, setFrame] = useState<ScreenshotFrame | null>(null);
  const [view, setView] = useState({ width: 0, height: 0 });
  const [windows, setWindows] = useState<ScreenshotWindow[]>([]);
  const [pointer, setPointer] = useState<Point | null>(null);
  const [selection, setSelection] = useState<Rect | null>(null);
  const [drag, setDrag] = useState<Drag | null>(null);
  const [released, setReleased] = useState(false);
  const [tool, setTool] = useState<Tool | null>(null);
  const [color, setColor] = useState(COLORS[0]);
  const [width, setWidth] = useState(WIDTHS[1]);
  const [history, setHistory] = useState<History>(emptyHistory);
  const [draft, setDraft] = useState<Mark | null>(null);
  const [typing, setTyping] = useState<{ at: Point; css: Point; value: string } | null>(null);
  const [ocr, setOcr] = useState<OcrState | null>(null);
  const [ocrCopied, setOcrCopied] = useState(false);
  const [toolbarSize, setToolbarSize] = useState({ width: 0, height: 0 });
  const [ocrSize, setOcrSize] = useState({ width: 300, height: 120 });
  const [sizePillSize, setSizePillSize] = useState(DEFAULT_SIZE_PILL);
  const [sizePillNode, setSizePillNode] = useState<HTMLSpanElement | null>(null);
  const [ocrNode, setOcrNode] = useState<HTMLDivElement | null>(null);
  const [finishing, setFinishing] = useState(false);

  const scale = frame?.scale ?? 1;
  const mac = frame?.platform === "darwin";
  const screenRect = useMemo<Rect>(() => ({ x: 0, y: 0, width: view.width, height: view.height }), [view]);

  const dismissOcr = useCallback(() => {
    ocrReqSeqRef.current += 1;
    setOcr(null);
    setOcrCopied(false);
  }, []);

  useEffect(() => {
    if (!ocrCopied) return;
    const timer = window.setTimeout(() => setOcrCopied(false), 1500);
    return () => window.clearTimeout(timer);
  }, [ocrCopied]);

  // -- the frame
  const reset = useCallback(() => {
    ocrReqSeqRef.current += 1;
    setSelection(null);
    setDrag(null);
    setReleased(false);
    setTool(null);
    setHistory(emptyHistory);
    setDraft(null);
    setTyping(null);
    setOcr(null);
    setOcrCopied(false);
    setFinishing(false);
    setWindows([]);
  }, []);

  const load = useCallback(async () => {
    if (!bridge) return;
    const next = await bridge.frame();
    if (!next) return;
    reset();
    setFrame(next);
    setPointer(next.cursor);
    void bridge.windows().then(setWindows).catch(() => setWindows([]));
  }, [bridge, reset]);

  useEffect(() => {
    if (!bridge) return;
    void load();
    const offs = [
      bridge.onBegin(() => { void load(); }),
      bridge.onEnd(() => { reset(); setFrame(null); }),
      bridge.onRelease(() => {
        ocrReqSeqRef.current += 1;
        setSelection(null);
        setDrag(null);
        setReleased(true);
        setOcr(null);
        setOcrCopied(false);
        setTyping(null);
      }),
    ];
    return () => offs.forEach((off) => off());
  }, [bridge, load, reset]);

  useLayoutEffect(() => {
    if (!mounted) return;
    const measure = () => setView({ width: window.innerWidth, height: window.innerHeight });
    measure();
    window.addEventListener("resize", measure);
    return () => window.removeEventListener("resize", measure);
  }, [mounted]);

  // Draw the picture, then tell the main process the overlay can be shown.
  useEffect(() => {
    const canvas = baseRef.current;
    if (!canvas || !frame) return;
    canvas.width = frame.width;
    canvas.height = frame.height;
    const marks = marksRef.current;
    if (marks) { marks.width = frame.width; marks.height = frame.height; }
    canvas.getContext("2d")?.putImageData(imageData(frame), 0, 0);
    requestAnimationFrame(() => bridge?.painted(frame.started));
  }, [frame, bridge]);

  const marks = history.present;
  // Finished marks are drawn once into `committed`; a stroke in progress only
  // adds itself on top, so a long pen line doesn't redraw everything per move.
  const committedRef = useRef<HTMLCanvasElement | null>(null);
  useEffect(() => {
    const base = baseRef.current;
    if (!base || !frame) return;
    const canvas = committedRef.current ?? (committedRef.current = document.createElement("canvas"));
    if (canvas.width !== frame.width || canvas.height !== frame.height) {
      canvas.width = frame.width;
      canvas.height = frame.height;
    }
    const ctx = canvas.getContext("2d");
    if (!ctx) return;
    ctx.clearRect(0, 0, canvas.width, canvas.height);
    if (selection && marks.length) drawMarks(ctx, marks, { scale, source: base });
  }, [marks, selection, scale, frame]);

  useEffect(() => {
    const canvas = marksRef.current;
    const base = baseRef.current;
    const ctx = canvas?.getContext("2d");
    if (!canvas || !base || !ctx) return;
    ctx.clearRect(0, 0, canvas.width, canvas.height);
    if (!selection) return;
    ctx.save();
    ctx.beginPath();
    ctx.rect(selection.x * scale, selection.y * scale, selection.width * scale, selection.height * scale);
    ctx.clip();
    if (committedRef.current && marks.length) ctx.drawImage(committedRef.current, 0, 0);
    if (draft) drawMarks(ctx, [draft], { scale, source: base });
    ctx.restore();
  }, [marks, draft, selection, scale, frame]);

  // -- geometry
  const hovered = useMemo<Rect | null>(() => {
    if (!pointer || selection || drag || released) return null;
    const hit = windows.find(({ rect }) => pointer.x >= rect.x && pointer.y >= rect.y
      && pointer.x < rect.x + rect.width && pointer.y < rect.y + rect.height);
    return hit ? clampRect(hit.rect, screenRect) : screenRect;
  }, [pointer, windows, selection, drag, released, screenRect]);

  const toolbarPlace = useMemo(
    () => (selection ? placeToolbar(selection, toolbarSize, screenRect) : null),
    [selection, toolbarSize, screenRect],
  );

  // Measured whenever the bar appears or changes size (the colours row comes and goes).
  const [toolbarNode, setToolbarNode] = useState<HTMLDivElement | null>(null);
  useLayoutEffect(() => {
    if (!toolbarNode) return;
    const measure = () => setToolbarSize({ width: toolbarNode.offsetWidth, height: toolbarNode.offsetHeight });
    measure();
    const observer = new ResizeObserver(measure);
    observer.observe(toolbarNode);
    return () => observer.disconnect();
  }, [toolbarNode]);

  useEffect(() => {
    if (!sizePillNode) return;
    const measure = () => {
      if (sizePillNode.offsetWidth > 0 && sizePillNode.offsetHeight > 0) {
        setSizePillSize({ width: sizePillNode.offsetWidth, height: sizePillNode.offsetHeight });
      }
    };
    measure();
    if (typeof ResizeObserver === "undefined") return;
    const observer = new ResizeObserver(measure);
    observer.observe(sizePillNode);
    return () => observer.disconnect();
  }, [sizePillNode]);

  useEffect(() => {
    if (!ocrNode) return;
    const measure = () => {
      if (ocrNode.offsetWidth > 0 && ocrNode.offsetHeight > 0) {
        setOcrSize({ width: ocrNode.offsetWidth, height: ocrNode.offsetHeight });
      }
    };
    measure();
    if (typeof ResizeObserver === "undefined") return;
    const observer = new ResizeObserver(measure);
    observer.observe(ocrNode);
    return () => observer.disconnect();
  }, [ocrNode, ocr]);

  // -- finishing
  const crop = useCallback((withMarks: boolean) => {
    const base = baseRef.current;
    if (!base || !selection) return null;
    const x = Math.round(selection.x * scale);
    const y = Math.round(selection.y * scale);
    const w = Math.max(1, Math.round(selection.width * scale));
    const h = Math.max(1, Math.round(selection.height * scale));
    const canvas = document.createElement("canvas");
    canvas.width = w;
    canvas.height = h;
    const ctx = canvas.getContext("2d");
    if (!ctx) return null;
    ctx.drawImage(base, x, y, w, h, 0, 0, w, h);
    if (withMarks) {
      const pending: Mark[] = typing?.value.trim()
        ? [{ kind: "text", color, width, at: typing.at, text: typing.value.trim() }] : [];
      drawMarks(ctx, [...marks, ...pending], { scale, source: base, offset: { x, y } });
    }
    return canvas;
  }, [selection, scale, marks, typing, color, width]);

  const finish = useCallback(async (action: ScreenshotAction) => {
    if (!bridge || finishing) return;
    if (action === "cancel" || !selection) {
      setFinishing(true);
      await bridge.finish({ action: "cancel" });
      return;
    }
    const canvas = crop(true);
    if (!canvas) return;
    setFinishing(true);
    const png = await canvasPng(canvas);
    if (!png) { setFinishing(false); return; }
    await bridge.finish({ action, png, rect: selection });
  }, [bridge, finishing, selection, crop]);

  const recognize = useCallback(async (forceRetry = false) => {
    if (ocr?.status === "loading") return;
    if (ocr && !forceRetry) {
      dismissOcr();
      return;
    }
    const canvas = crop(false);
    if (!canvas || !selection) return;
    const targetRect = selection;
    const reqSeq = ++ocrReqSeqRef.current;
    setOcrCopied(false);
    setOcr({ status: "loading", rect: targetRect });
    const png = await canvasPng(canvas);
    if (reqSeq !== ocrReqSeqRef.current) return;
    if (!png) {
      setOcr({
        status: "error",
        message: text("Could not capture the selected region.", "无法截取所选区域。"),
        rect: targetRect,
      });
      return;
    }
    try {
      const response = await fetch("/api/screenshot/ocr", {
        method: "POST", headers: { "Content-Type": "image/png" }, body: png as BodyInit,
      });
      if (reqSeq !== ocrReqSeqRef.current) return;
      const body = await response.json().catch(() => ({})) as { lines?: OcrLine[]; error?: unknown };
      if (!response.ok) {
        setOcr({
          status: "error",
          message: errorDetailText(
            body.error,
            text("Text recognition failed. Try again.", "文字识别失败，请重试。"),
          ),
          rect: targetRect,
        });
        return;
      }
      setOcr({ status: "ready", lines: Array.isArray(body.lines) ? body.lines : [], rect: targetRect });
    } catch {
      if (reqSeq !== ocrReqSeqRef.current) return;
      setOcr({
        status: "error",
        message: text("Could not reach the OCR service.", "无法连接文字识别服务。"),
        rect: targetRect,
      });
    }
  }, [ocr, dismissOcr, crop, selection, text]);

  const ocrLines = useMemo(() => (ocr?.status === "ready" ? ocr.lines : []), [ocr]);
  const ocrText = useMemo(() => ocrLines.map((line) => line.text).join("\n"), [ocrLines]);

  // -- text marks
  const commitText = useCallback(() => {
    setTyping((current) => {
      if (current?.value.trim()) {
        const mark: Mark = { kind: "text", color, width, at: current.at, text: current.value.trim() };
        setHistory((h) => commit(h, [...h.present, mark]));
      }
      return null;
    });
  }, [color, width]);

  // -- pointer
  const at = (event: React.PointerEvent | React.MouseEvent): Point => ({ x: event.clientX, y: event.clientY });
  const toImage = (p: Point): Point => ({ x: p.x * scale, y: p.y * scale });
  const inside = (p: Point, r: Rect | null) => Boolean(r && p.x >= r.x && p.y >= r.y && p.x <= r.x + r.width && p.y <= r.y + r.height);

  function onPointerDown(event: React.PointerEvent<HTMLDivElement>) {
    if (finishing || !frame) return;
    if (event.button === 2) return;
    if ((event.target as HTMLElement).closest("[data-screenshot-ui]")) return;
    const p = at(event);
    event.currentTarget.setPointerCapture(event.pointerId);
    if (typing) commitText();
    if (selection) {
      const handle = handleAt(p, selection, 6);
      if (handle) { setDrag({ kind: "resize", handle, start: selection, from: p }); return; }
      if (tool && inside(p, selection)) {
        const image = toImage(p);
        if (tool === "text") {
          setTyping({ at: image, css: p, value: "" });
          return;
        }
        if (tool === "number") {
          setHistory((h) => commit(h, [...h.present, { kind: "number", color, width, at: image, n: nextNumber(h.present) }]));
          return;
        }
        setDraft(tool === "pen" || tool === "highlighter"
          ? { kind: tool, color, width, points: [image] }
          : { kind: tool, color, width, from: image, to: image });
        setDrag({ kind: "draw" });
        return;
      }
      if (inside(p, selection)) { setDrag({ kind: "move", from: p, start: selection }); return; }
      if (tool) return;
    }
    bridge?.selecting();
    setReleased(false);
    dismissOcr();
    setDrag({ kind: "create", from: p });
  }

  function onPointerMove(event: React.PointerEvent<HTMLDivElement>) {
    const p = at(event);
    setPointer(p);
    if (!drag) return;
    if (drag.kind === "create") {
      if (Math.hypot(p.x - drag.from.x, p.y - drag.from.y) < DRAG_THRESHOLD && !selection) return;
      let to = p;
      if (event.shiftKey) {
        const side = Math.max(Math.abs(p.x - drag.from.x), Math.abs(p.y - drag.from.y));
        to = { x: drag.from.x + Math.sign(p.x - drag.from.x || 1) * side, y: drag.from.y + Math.sign(p.y - drag.from.y || 1) * side };
      }
      setSelection(clampRect(normalized(drag.from, to), screenRect));
    } else if (drag.kind === "move") {
      setSelection(moveRect(drag.start, p.x - drag.from.x, p.y - drag.from.y, screenRect));
      dismissOcr();
    } else if (drag.kind === "resize") {
      setSelection(resizeRect(drag.start, drag.handle, p.x - drag.from.x, p.y - drag.from.y, screenRect));
      dismissOcr();
    } else if (drag.kind === "draw" && draft) {
      const image = toImage(p);
      if ("points" in draft) {
        // The draft owns its points; skip sub-pixel moves and append in place.
        const last = draft.points[draft.points.length - 1];
        if (Math.abs(image.x - last.x) < 1 && Math.abs(image.y - last.y) < 1) return;
        draft.points.push(image);
        setDraft({ ...draft });
      } else if ("from" in draft) {
        let to = image;
        if (event.shiftKey && (draft.kind === "rect" || draft.kind === "ellipse")) {
          const side = Math.max(Math.abs(image.x - draft.from.x), Math.abs(image.y - draft.from.y));
          to = { x: draft.from.x + Math.sign(image.x - draft.from.x || 1) * side, y: draft.from.y + Math.sign(image.y - draft.from.y || 1) * side };
        }
        setDraft({ ...draft, to });
      }
    }
  }

  function onPointerUp(event: React.PointerEvent<HTMLDivElement>) {
    const p = at(event);
    if (drag?.kind === "create") {
      const moved = Math.hypot(p.x - drag.from.x, p.y - drag.from.y) >= DRAG_THRESHOLD;
      if (!moved) {
        // A click takes the window under the pointer, or the whole display.
        const hit = windows.find(({ rect }) => inside(p, rect));
        setSelection(hit ? clampRect(hit.rect, screenRect) : screenRect);
      } else if (selection && (selection.width < 4 || selection.height < 4)) {
        setSelection(null);
      }
    } else if (drag?.kind === "draw" && draft) {
      if (!isEmpty(draft)) setHistory((h) => commit(h, [...h.present, draft]));
      setDraft(null);
    }
    setDrag(null);
  }

  function onContextMenu(event: React.MouseEvent) {
    event.preventDefault();
    // Right click: back to choosing a region, or out when nothing is chosen.
    if (selection) {
      setSelection(null);
      setTool(null);
      dismissOcr();
      setTyping(null);
      setHistory(emptyHistory);
    } else {
      void finish("cancel");
    }
  }

  function onDoubleClick(event: React.MouseEvent) {
    if (selection && !tool && inside(at(event), selection)) void finish("copy");
  }

  // -- keys
  useEffect(() => {
    function onKey(event: KeyboardEvent) {
      if (!frame) return;
      const target = event.target as HTMLElement | null;
      const editing = target?.tagName === "INPUT" || target?.tagName === "TEXTAREA";
      const mod = event.metaKey || event.ctrlKey;
      if (event.key === "Escape") {
        event.preventDefault();
        if (typing) { commitText(); return; }
        if (ocr) { dismissOcr(); return; }
        void finish("cancel");
        return;
      }
      if (editing) return;
      if (mod && event.key.toLowerCase() === "z") {
        event.preventDefault();
        setHistory((h) => (event.shiftKey ? redo(h) : undo(h)));
        return;
      }
      if (mod && event.key.toLowerCase() === "y") { event.preventDefault(); setHistory(redo); return; }
      if (mod && event.key.toLowerCase() === "a") { event.preventDefault(); bridge?.selecting(); setSelection(screenRect); return; }
      if (selection && (event.key === "Enter" || (mod && event.key.toLowerCase() === "c"))) {
        event.preventDefault();
        void finish("copy");
        return;
      }
      if (mod && event.key.toLowerCase() === "s" && selection) { event.preventDefault(); void finish("save"); return; }
      if (!selection && !mod && event.key.toLowerCase() === "c" && pointer) {
        void desktopBridge()?.writeClipboardText?.(pixelHex(frame, Math.floor(pointer.x * scale), Math.floor(pointer.y * scale)));
        void finish("cancel");
        return;
      }
      if (selection && !mod && event.key.startsWith("Arrow")) {
        event.preventDefault();
        const step = event.shiftKey ? 10 : 1;
        const dx = event.key === "ArrowLeft" ? -step : event.key === "ArrowRight" ? step : 0;
        const dy = event.key === "ArrowUp" ? -step : event.key === "ArrowDown" ? step : 0;
        setSelection((s) => (s ? moveRect(s, dx, dy, screenRect) : s));
        return;
      }
      const picked = TOOL_KEYS[event.key.toLowerCase()];
      if (selection && !mod && picked) setTool((current) => (current === picked ? null : picked));
    }
    window.addEventListener("keydown", onKey, true);
    return () => window.removeEventListener("keydown", onKey, true);
  }, [frame, typing, ocr, dismissOcr, commitText, finish, selection, pointer, scale, screenRect, bridge]);

  // -- magnifier
  const showMagnifier = Boolean(pointer && frame && (!selection || drag?.kind === "create" || drag?.kind === "resize"));
  const [hex, setHex] = useState("#000000");
  useEffect(() => {
    const canvas = magnifierRef.current;
    const base = baseRef.current;
    if (!showMagnifier || !canvas || !base || !pointer) return;
    const ctx = canvas.getContext("2d");
    if (!ctx) return;
    const ratio = window.devicePixelRatio || 1;
    const side = MAGNIFIER_SIZE * ratio;
    if (canvas.width !== side) { canvas.width = side; canvas.height = side; }
    const px = Math.floor(pointer.x * scale);
    const py = Math.floor(pointer.y * scale);
    const half = Math.floor(MAGNIFIER_PIXELS / 2);
    ctx.imageSmoothingEnabled = false;
    ctx.fillStyle = "#000";
    ctx.fillRect(0, 0, canvas.width, canvas.height);
    ctx.drawImage(base, px - half, py - half, MAGNIFIER_PIXELS, MAGNIFIER_PIXELS, 0, 0, canvas.width, canvas.height);
    const cell = canvas.width / MAGNIFIER_PIXELS;
    ctx.strokeStyle = "rgba(59,130,246,0.9)";
    ctx.lineWidth = Math.max(1, ratio);
    ctx.strokeRect(half * cell, half * cell, cell, cell);
    if (frame) setHex(pixelHex(frame, px, py));
  }, [showMagnifier, pointer, scale, frame]);

  if (!mounted || !bridge) return null;

  const outline = selection ?? hovered;
  const editing = Boolean(selection && !(drag?.kind === "create"));
  const magnifierAt = pointer ? {
    left: pointer.x + 20 + MAGNIFIER_SIZE + 8 > view.width ? pointer.x - 20 - MAGNIFIER_SIZE : pointer.x + 20,
    top: pointer.y + 20 + MAGNIFIER_SIZE + 48 > view.height ? pointer.y - 20 - MAGNIFIER_SIZE - 44 : pointer.y + 20,
  } : null;
  const cursor = drag?.kind === "move" ? "move"
    : selection && pointer && handleAt(pointer, selection, 6) ? `${handleAt(pointer, selection, 6)}-resize`
      : selection && pointer && inside(pointer, selection) ? (tool === "text" ? "text" : tool ? "crosshair" : "move")
        : "crosshair";
  const ocrPlace = ocr && selection ? placeBeside(selection, ocrSize, screenRect) : null;
  const sizePillPos = outline ? clampSizePill(outline, sizePillSize, screenRect) : null;
  const hoveredAppName = !selection && hovered && hovered !== screenRect
    ? (windows.find((w) => clampRect(w.rect, screenRect).x === hovered.x && clampRect(w.rect, screenRect).y === hovered.y)?.app || "")
    : "";

  const copyOcrText = async () => {
    const area = ocrRef.current?.querySelector("textarea");
    const chosen = area && area.selectionEnd > area.selectionStart
      ? area.value.slice(area.selectionStart, area.selectionEnd)
      : area?.value ?? ocrText;
    if (!chosen) return;
    const ok = await copyText(chosen);
    if (ok) setOcrCopied(true);
  };

  return (
    <div className={styles.root} style={{ cursor }} onPointerDown={onPointerDown} onPointerMove={onPointerMove}
      onPointerUp={onPointerUp} onPointerCancel={onPointerUp} onContextMenu={onContextMenu} onDoubleClick={onDoubleClick}>
      <canvas ref={baseRef} className={styles.layer} />
      <canvas ref={marksRef} className={styles.layer} />
      {outline ? (
        <div className={styles.selection} data-hover={!selection || undefined}
          style={{ left: outline.x, top: outline.y, width: outline.width, height: outline.height }}>
          {editing ? HANDLES.map((h) => <span key={h} className={styles.handle} data-handle={h} />) : null}
        </div>
      ) : (
        <div className={styles.dimAll} />
      )}
      {outline && sizePillPos ? (
        <span
          ref={setSizePillNode}
          data-screenshot-size=""
          data-inside={sizePillPos.inside || undefined}
          className={styles.size}
          style={{ left: sizePillPos.x, top: sizePillPos.y }}
        >
          {Math.round(outline.width * scale)} × {Math.round(outline.height * scale)}
          {hoveredAppName ? ` · ${hoveredAppName}` : ""}
        </span>
      ) : null}
      {ocr?.status === "ready" && selection && ocrLines.length > 0 ? (
        <div
          data-screenshot-ocr-boxes=""
          className="pointer-events-none absolute overflow-hidden"
          style={{ left: selection.x, top: selection.y, width: selection.width, height: selection.height }}
        >
          {ocrLines.map((line, i) => (
            <span
              key={i}
              className={styles.ocrBox}
              style={{
                left: line.box[0] / scale,
                top: line.box[1] / scale,
                width: line.box[2] / scale,
                height: line.box[3] / scale,
              }}
            />
          ))}
        </div>
      ) : null}
      {typing ? (
        <input autoFocus data-screenshot-ui className={styles.textInput}
          style={{ left: typing.css.x, top: typing.css.y, color, fontSize: `${width <= 2 ? 14 : width <= 4 ? 18 : 26}px` }}
          value={typing.value} aria-label={text("Annotation text", "标注文字")}
          onChange={(event) => setTyping({ ...typing, value: event.target.value })}
          onKeyDown={(event) => { if (event.key === "Enter") { event.preventDefault(); commitText(); } }}
          onBlur={commitText} />
      ) : null}
      {selection && toolbarPlace && drag?.kind !== "create" ? (
        <div ref={setToolbarNode} data-screenshot-ui className={styles.toolbar}
          style={{ left: toolbarPlace.x, top: toolbarPlace.y }}
          onPointerDown={(event) => event.stopPropagation()}>
          <AnnotateToolbar
            tool={tool} onToolChange={(next) => { commitText(); setTool(next); }}
            color={color} onColorChange={setColor} width={width} onWidthChange={setWidth}
            canUndo={history.past.length > 0} canRedo={history.future.length > 0}
            onUndo={() => setHistory(undo)} onRedo={() => setHistory(redo)}
            styleAbove={toolbarPlace.side === "above"}
            actions={(
              <>
                <ActionButton
                  label={ocr?.status === "loading" ? text("Recognizing text…", "正在识别文字…") : text("Recognize text", "识字")}
                  active={Boolean(ocr)}
                  disabled={ocr?.status === "loading"}
                  icon="text-selection"
                  onClick={() => { void recognize(); }}
                />
                <ActionButton label={text("Pin to screen", "钉在屏幕上")} icon="pin" onClick={() => { void finish("pin"); }} />
                <ActionButton label={text("Save", "保存")} detail={mac ? "⌘S" : "Ctrl+S"} icon="download-minimalistic"
                  onClick={() => { void finish("save"); }} />
                <ActionButton label={text("Copy", "复制")} detail={text("Enter or double-click", "回车或双击")} icon="copy"
                  onClick={() => { void finish("copy"); }} />
                <span className={styles.actionDivider} aria-hidden="true" />
                <ActionButton label={text("Cancel", "取消")} detail="Esc" icon="close-circle"
                  onClick={() => { void finish("cancel"); }} />
                <HoverTip label={<TipBody title={text("Send to chat", "发送到对话")}
                  detail={text("Adds it to the message box", "加到输入框里")} />}>
                  <Button size="sm" onClick={() => { void finish("send"); }}>{text("Send", "发送")}</Button>
                </HoverTip>
              </>
            )}
          />
        </div>
      ) : null}
      {ocr && ocrPlace ? (
        <div
          ref={(node) => {
            ocrRef.current = node;
            setOcrNode(node);
          }}
          data-screenshot-ui
          data-ocr-status={ocr.status}
          className={styles.ocr}
          style={{ left: ocrPlace.x, top: ocrPlace.y }}
          onPointerDown={(event) => event.stopPropagation()}
        >
          <div className="mb-1.5 flex items-center justify-between gap-2">
            <span className="text-fs-xs font-medium text-text-secondary">
              {text("Recognized text", "文字识别")}
            </span>
            <Button
              type="button"
              variant="ghost"
              size="icon-xs"
              aria-label={text("Close", "关闭")}
              title={text("Close (Esc)", "关闭 (Esc)")}
              onClick={dismissOcr}
            >
              <X size={12} aria-hidden="true" />
            </Button>
          </div>
          {ocr.status === "loading" ? (
            <div className="flex items-center gap-2 py-2 text-fs-sm text-text-secondary" role="status" aria-live="polite">
              <Spinner className="size-3.5" />
              <span>{text("Recognizing text…", "正在识别文字…")}</span>
            </div>
          ) : ocr.status === "error" ? (
            <div className="flex flex-col gap-2 py-1" role="alert">
              <p className="text-fs-sm text-destructive">{ocr.message}</p>
              <div className="flex justify-end">
                <Button type="button" variant="elevated" size="xs" onClick={() => { void recognize(true); }}>
                  {text("Retry", "重试")}
                </Button>
              </div>
            </div>
          ) : ocr.lines.length ? (
            <>
              <textarea
                className={styles.ocrText}
                defaultValue={ocrText}
                spellCheck={false}
                aria-label={text("Recognized text", "识别出的文字")}
                rows={Math.min(14, Math.max(3, ocr.lines.length))}
              />
              <div className="mt-2 flex items-center justify-end gap-1.5">
                <Button
                  type="button"
                  size="xs"
                  data-copied={ocrCopied || undefined}
                  aria-live="polite"
                  onClick={() => { void copyOcrText(); }}
                >
                  {ocrCopied ? <Check size={12} aria-hidden="true" /> : <Copy size={12} aria-hidden="true" />}
                  <span>{ocrCopied ? text("Copied", "已复制") : text("Copy", "复制")}</span>
                </Button>
              </div>
            </>
          ) : (
            <p className={styles.ocrEmpty} role="status">
              {text("No text in the selection.", "选区里没有文字。")}
            </p>
          )}
        </div>
      ) : null}
      {showMagnifier && magnifierAt && pointer ? (
        <div className={styles.magnifier} style={magnifierAt}>
          <canvas ref={magnifierRef} style={{ width: MAGNIFIER_SIZE, height: MAGNIFIER_SIZE }} />
          <div className={`${styles.magnifierRow} flex justify-between px-2 py-[2px]`}>
            <span>{Math.round(pointer.x * scale)}, {Math.round(pointer.y * scale)}</span>
          </div>
          <div className={`${styles.magnifierRow} flex justify-between px-2 py-[2px]`}>
            <span><i className={styles.chip} style={{ background: hex }} />{hex}</span>
            <span className={styles.muted}>C</span>
          </div>
        </div>
      ) : null}
      {!selection && !drag ? (
        <div className={styles.hint}>
          {text("Click a window or drag a region · Esc to cancel", "点击选中窗口，拖动框选区域 · Esc 取消")}
        </div>
      ) : null}
    </div>
  );
}
