"use client";
import type { DocumentController } from "@/lib/files/document/document-controller";
import type { RichDocumentEditor } from "@/lib/files/document/document-types";

export interface SvgFidelityReport {
  warnings: string[];
  width: number;
  height: number;
  minX: number;
  minY: number;
  viewBox: string | null;
}

export interface SvgSelectionInfo {
  type: string;
  fill: string;
  stroke: string;
  strokeWidth: number;
  opacity: number;
  textSize?: number;
}

export interface SvgEditorInstance extends RichDocumentEditor {
  setTool(tool: "select" | "draw"): void;
  setDrawStyle(style: { color?: string; width?: number }): void;
  addText(text?: string): Promise<void>;
  addShape(type: "rect" | "circle" | "line" | "arrow"): Promise<void>;
  updateSelected(patch: {
    fill?: string;
    stroke?: string;
    strokeWidth?: number;
    opacity?: number;
    textSize?: number;
  }): void;
  bringForward(): void;
  sendBackward(): void;
  duplicateSelected(): Promise<void>;
  deleteSelected(): void;
  setZoom(factor: number): void;
  resetView(): void;
  undo(): Promise<boolean>;
  redo(): Promise<boolean>;
}

export const DEFAULT_SVG_DRAW_COLOR = "#3b82f6";

const LOSSY_TAGS = [
  "script",
  "animate",
  "animateTransform",
  "animateMotion",
  "foreignObject",
  "filter",
  "mask",
  "style",
];

function parseLength(raw: string | null | undefined): number | null {
  if (!raw) return null;
  const match = /^\s*([+-]?(?:\d+\.?\d*|\.\d+))\s*(?:px)?\s*$/i.exec(raw);
  if (!match) return null;
  const value = Number(match[1]);
  return Number.isFinite(value) && value > 0 ? value : null;
}

function parseViewBox(raw: string | null | undefined): [number, number, number, number] | null {
  if (!raw) return null;
  const parts = raw.trim().split(/[\s,]+/).map(Number);
  if (parts.length !== 4 || parts.some((n) => !Number.isFinite(n))) return null;
  if (parts[2] <= 0 || parts[3] <= 0) return null;
  return [parts[0], parts[1], parts[2], parts[3]];
}

/** Inspect SVG markup for dimensions and elements that visual vector editing cannot preserve verbatim. */
export function inspectSvgFidelity(svgText: string): SvgFidelityReport {
  const warnings = new Set<string>();
  let viewBoxAttr: string | null = null;
  let widthAttr: string | null = null;
  let heightAttr: string | null = null;

  if (typeof DOMParser === "function") {
    try {
      const doc = new DOMParser().parseFromString(svgText, "image/svg+xml");
      const root = doc.documentElement;
      if (root && root.tagName.toLowerCase() === "svg") {
        viewBoxAttr = root.getAttribute("viewBox");
        widthAttr = root.getAttribute("width");
        heightAttr = root.getAttribute("height");
        for (const tag of LOSSY_TAGS) {
          if (doc.getElementsByTagName(tag).length > 0) warnings.add(tag);
        }
      }
    } catch {
      // Fall back to regex inspection below.
    }
  }

  if (viewBoxAttr === null && widthAttr === null && heightAttr === null) {
    const rootMatch = /<svg\b([^>]*)>/i.exec(svgText);
    const attrs = rootMatch?.[1] ?? "";
    viewBoxAttr = /\bviewBox\s*=\s*["']([^"']+)["']/i.exec(attrs)?.[1] ?? null;
    widthAttr = /\bwidth\s*=\s*["']([^"']+)["']/i.exec(attrs)?.[1] ?? null;
    heightAttr = /\bheight\s*=\s*["']([^"']+)["']/i.exec(attrs)?.[1] ?? null;
    for (const tag of LOSSY_TAGS) {
      if (new RegExp(`<${tag}\\b`, "i").test(svgText)) warnings.add(tag);
    }
  }

  const vb = parseViewBox(viewBoxAttr);
  const minX = vb ? vb[0] : 0;
  const minY = vb ? vb[1] : 0;
  const width = Math.max(16, Math.min(4096, Math.round(parseLength(widthAttr) ?? vb?.[2] ?? 640)));
  const height = Math.max(16, Math.min(4096, Math.round(parseLength(heightAttr) ?? vb?.[3] ?? 400)));

  return {
    warnings: [...warnings],
    width,
    height,
    minX,
    minY,
    viewBox: viewBoxAttr,
  };
}

function normalizeColor(value: unknown, fallback: string): string {
  if (typeof value !== "string" || !value || value === "none" || value === "transparent") return fallback;
  if (/^#[0-9a-f]{6}$/i.test(value)) return value;
  if (/^#[0-9a-f]{3}$/i.test(value)) {
    return `#${value[1]}${value[1]}${value[2]}${value[2]}${value[3]}${value[3]}`;
  }
  return fallback;
}

const nextFrame = () => new Promise<void>((resolve) => {
  if (typeof requestAnimationFrame === "function") requestAnimationFrame(() => resolve());
  else setTimeout(resolve, 0);
});

export async function createBoundSvgEditor(options: {
  container: HTMLElement;
  controller: DocumentController;
  bytes: Blob;
  fileName: string;
  readonly?: boolean;
  generation?: number;
  signal?: AbortSignal;
  onSelectionChange?: (selection: SvgSelectionInfo | null) => void;
  onFidelityWarnings?: (warnings: string[]) => void;
  onZoomChange?: (zoom: number) => void;
}): Promise<SvgEditorInstance> {
  const generation = options.generation ?? options.controller.getState().editorRevision;
  options.signal?.throwIfAborted();
  const svgText = await options.bytes.text();
  options.signal?.throwIfAborted();

  const report = inspectSvgFidelity(svgText);
  options.onFidelityWarnings?.(report.warnings);

  const fabric = await import("fabric");
  options.signal?.throwIfAborted();

  const surface = document.createElement("div");
  surface.style.cssText = "width:100%;height:100%;display:flex;overflow:auto;padding:16px;box-sizing:border-box;";
  const frame = document.createElement("div");
  frame.style.cssText = "position:relative;flex:none;margin:auto;background:#ffffff;box-shadow:0 1px 6px rgba(0,0,0,0.12);";
  const canvasEl = document.createElement("canvas");
  canvasEl.setAttribute("role", "img");
  canvasEl.setAttribute("aria-label", "SVG vector editor canvas");
  frame.append(canvasEl);
  surface.append(frame);
  options.container.replaceChildren(surface);

  const canvas = new fabric.Canvas(canvasEl, {
    width: report.width,
    height: report.height,
    selection: true,
    preserveObjectStacking: true,
    enableRetinaScaling: false,
    svgViewportTransformation: false,
  });

  if (report.minX !== 0 || report.minY !== 0) {
    canvas.setViewportTransform([1, 0, 0, 1, -report.minX, -report.minY]);
  }

  let readonly = Boolean(options.readonly);
  let enabled = true;
  let destroyed = false;
  let dirty = false;
  let restoring = false;
  let revision = 0;
  let zoom = 1;
  let drawColor = "#3366e0";
  let drawWidth = 3;
  let saves: Promise<unknown> = Promise.resolve();
  let detach: (() => void) | undefined;

  const undoStack: string[] = [];
  const redoStack: string[] = [];

  const snapshotJson = () => JSON.stringify(canvas.toJSON());

  const pushUndoSnapshot = (beforeJson: string) => {
    undoStack.push(beforeJson);
    while (undoStack.length > 50) undoStack.shift();
    redoStack.length = 0;
  };

  let lastCommittedJson = snapshotJson();

  const markDirty = () => {
    if (destroyed || restoring) return;
    revision++;
    dirty = true;
    options.controller.markRichEditorDirty(true, instance);
  };

  const recordMutation = () => {
    if (destroyed || restoring) return;
    const nowJson = snapshotJson();
    if (nowJson === lastCommittedJson) return;
    pushUndoSnapshot(lastCommittedJson);
    lastCommittedJson = nowJson;
    markDirty();
  };

  const emitSelection = () => {
    const active = canvas.getActiveObject();
    if (!active) {
      options.onSelectionChange?.(null);
      return;
    }
    const textObj = active as { fontSize?: number };
    options.onSelectionChange?.({
      type: String(active.type ?? "object"),
      fill: normalizeColor(active.fill, "#3366e0"),
      stroke: normalizeColor(active.stroke, "#111111"),
      strokeWidth: Number(active.strokeWidth ?? 0),
      opacity: Number(active.opacity ?? 1),
      textSize: typeof textObj.fontSize === "number" ? textObj.fontSize : undefined,
    });
  };

  // Load parsed SVG elements directly onto the canvas; convert top-level FabricText
  // into IText so users can double-click text labels to edit them inline.
  try {
    const parsed = await fabric.loadSVGFromString(svgText);
    if (options.signal?.aborted) {
      await canvas.dispose();
      throw new DOMException("Aborted", "AbortError");
    }
    for (const obj of parsed.objects) {
      if (!obj) continue;
      if (obj instanceof fabric.FabricText && !(obj instanceof fabric.IText)) {
        const itext = new fabric.IText(obj.text ?? "", {
          left: obj.left,
          top: obj.top,
          originX: obj.originX,
          originY: obj.originY,
          angle: obj.angle,
          scaleX: obj.scaleX,
          scaleY: obj.scaleY,
          skewX: obj.skewX,
          skewY: obj.skewY,
          fill: obj.fill,
          stroke: obj.stroke,
          strokeWidth: obj.strokeWidth,
          fontFamily: obj.fontFamily,
          fontSize: obj.fontSize,
          fontWeight: obj.fontWeight,
          fontStyle: obj.fontStyle,
          textAlign: obj.textAlign,
          opacity: obj.opacity,
        });
        canvas.add(itext);
      } else {
        canvas.add(obj);
      }
    }
    canvas.requestRenderAll();
    lastCommittedJson = snapshotJson();
  } catch (error) {
    if ((error as { name?: string })?.name === "AbortError") throw error;
    // If an empty or malformed SVG is opened in visual edit mode, start with a clean canvas.
  }

  const brush = new fabric.PencilBrush(canvas);
  brush.color = drawColor;
  brush.width = drawWidth;
  canvas.freeDrawingBrush = brush;

  const syncInput = () => {
    const interactive = !readonly && enabled && !destroyed && !restoring;
    canvas.selection = interactive;
    for (const obj of canvas.getObjects()) {
      obj.selectable = interactive;
      obj.evented = interactive;
    }
    if (!interactive) canvas.isDrawingMode = false;
    canvas.upperCanvasEl.style.pointerEvents = interactive ? "auto" : "none";
    canvas.requestRenderAll();
  };

  const onObjectModified = () => recordMutation();
  const onPathCreated = () => recordMutation();
  const onTextChanged = () => recordMutation();
  const onSelection = () => emitSelection();

  canvas.on("object:modified", onObjectModified);
  canvas.on("path:created", onPathCreated);
  canvas.on("text:changed", onTextChanged);
  canvas.on("selection:created", onSelection);
  canvas.on("selection:updated", onSelection);
  canvas.on("selection:cleared", onSelection);

  const exportFile = async () => {
    await nextFrame();
    if (destroyed) throw new Error("The SVG editor was closed.");
    const captured = revision;
    const output = canvas.toSVG({
      suppressPreamble: true,
      width: String(report.width),
      height: String(report.height),
      viewBox: {
        x: report.minX,
        y: report.minY,
        width: report.width,
        height: report.height,
      },
    });
    const withXmlns = /\bxmlns\s*=/i.test(output)
      ? output
      : output.replace(/<svg\b/i, '<svg xmlns="http://www.w3.org/2000/svg"');
    const file = new File([withXmlns], options.fileName, { type: "image/svg+xml" });
    if (destroyed) throw new Error("The SVG editor was closed.");
    if (!options.readonly) await options.controller.stageRichExport(file, generation);
    dirty = revision !== captured;
    return file;
  };

  const setZoomInternal = (factor: number) => {
    zoom = Math.max(0.25, Math.min(4, Math.round(factor * 100) / 100));
    canvas.setDimensions({
      width: Math.max(16, Math.round(report.width * zoom)),
      height: Math.max(16, Math.round(report.height * zoom)),
    });
    canvas.setViewportTransform([zoom, 0, 0, zoom, -report.minX * zoom, -report.minY * zoom]);
    canvas.requestRenderAll();
    options.onZoomChange?.(zoom);
  };

  const restoreJson = async (json: string) => {
    restoring = true;
    syncInput();
    try {
      await canvas.loadFromJSON(json);
      lastCommittedJson = json;
      canvas.requestRenderAll();
      emitSelection();
      revision++;
      dirty = true;
      options.controller.markRichEditorDirty(true, instance);
    } finally {
      restoring = false;
      syncInput();
    }
  };

  const centerX = report.minX + report.width / 2;
  const centerY = report.minY + report.height / 2;

  const instance: SvgEditorInstance = {
    save() {
      const task = saves.then(exportFile);
      saves = task.catch(() => undefined);
      return task;
    },
    async flushPendingSaves() {
      let last: Promise<unknown>;
      do { last = saves; await last; } while (last !== saves);
    },
    setReadonly(value) { readonly = value; syncInput(); },
    setInputEnabled(value) { enabled = value; syncInput(); },
    async destroy() {
      if (destroyed) return;
      destroyed = true;
      canvas.off("object:modified", onObjectModified);
      canvas.off("path:created", onPathCreated);
      canvas.off("text:changed", onTextChanged);
      canvas.off("selection:created", onSelection);
      canvas.off("selection:updated", onSelection);
      canvas.off("selection:cleared", onSelection);
      await canvas.dispose();
      surface.remove();
      detach?.();
      detach = undefined;
    },
    getState() { return { dirty, readonly, destroyed, status: destroyed ? "destroyed" : "ready" }; },
    setTool(tool) {
      if (readonly || !enabled || destroyed) return;
      canvas.isDrawingMode = tool === "draw";
      if (tool === "draw") {
        canvas.discardActiveObject();
        emitSelection();
      }
      canvas.requestRenderAll();
    },
    setDrawStyle(style) {
      if (style.color) {
        drawColor = style.color;
        brush.color = style.color;
      }
      if (typeof style.width === "number" && Number.isFinite(style.width)) {
        drawWidth = Math.max(1, style.width);
        brush.width = drawWidth;
      }
    },
    async addText(textValue = "Text") {
      if (readonly || !enabled || destroyed) return;
      canvas.isDrawingMode = false;
      const item = new fabric.IText(textValue, {
        left: centerX,
        top: centerY,
        originX: "center",
        originY: "center",
        fontSize: Math.max(16, Math.round(report.width / 28)),
        fill: "#111111",
      });
      canvas.add(item);
      canvas.setActiveObject(item);
      canvas.requestRenderAll();
      emitSelection();
      recordMutation();
    },
    async addShape(type) {
      if (readonly || !enabled || destroyed) return;
      canvas.isDrawingMode = false;
      const sizeW = Math.max(40, Math.round(report.width / 6));
      const sizeH = Math.max(32, Math.round(report.height / 6));
      let obj;
      if (type === "rect") {
        obj = new fabric.Rect({
          left: centerX,
          top: centerY,
          originX: "center",
          originY: "center",
          width: sizeW,
          height: sizeH,
          rx: 6,
          ry: 6,
          fill: "#eaf0fd",
          stroke: drawColor,
          strokeWidth: 2,
        });
      } else if (type === "circle") {
        obj = new fabric.Circle({
          left: centerX,
          top: centerY,
          originX: "center",
          originY: "center",
          radius: Math.max(20, Math.round(Math.min(sizeW, sizeH) / 2)),
          fill: "#eaf0fd",
          stroke: drawColor,
          strokeWidth: 2,
        });
      } else if (type === "line") {
        obj = new fabric.Line([-sizeW / 2, 0, sizeW / 2, 0], {
          left: centerX,
          top: centerY,
          originX: "center",
          originY: "center",
          stroke: drawColor,
          strokeWidth: 3,
        });
      } else {
        const shaft = new fabric.Line([-sizeW / 2, 0, sizeW / 2 - 10, 0], {
          stroke: drawColor,
          strokeWidth: 3,
          originX: "center",
          originY: "center",
        });
        const head = new fabric.Triangle({
          left: sizeW / 2 - 4,
          top: 0,
          width: 12,
          height: 12,
          angle: 90,
          fill: drawColor,
          originX: "center",
          originY: "center",
        });
        obj = new fabric.Group([shaft, head], {
          left: centerX,
          top: centerY,
          originX: "center",
          originY: "center",
        });
      }
      canvas.add(obj);
      canvas.setActiveObject(obj);
      canvas.requestRenderAll();
      emitSelection();
      recordMutation();
    },
    updateSelected(patch) {
      if (readonly || !enabled || destroyed) return;
      const active = canvas.getActiveObject();
      if (!active) return;
      if (patch.fill !== undefined) active.set("fill", patch.fill);
      if (patch.stroke !== undefined) active.set("stroke", patch.stroke);
      if (patch.strokeWidth !== undefined) active.set("strokeWidth", Math.max(0, patch.strokeWidth));
      if (patch.opacity !== undefined) active.set("opacity", Math.max(0.05, Math.min(1, patch.opacity)));
      if (patch.textSize !== undefined && active instanceof fabric.FabricText) {
        active.set("fontSize", Math.max(6, Math.min(240, patch.textSize)));
      }
      active.setCoords();
      canvas.requestRenderAll();
      emitSelection();
      recordMutation();
    },
    bringForward() {
      const active = canvas.getActiveObject();
      if (!active || readonly) return;
      canvas.bringObjectForward(active);
      canvas.requestRenderAll();
      recordMutation();
    },
    sendBackward() {
      const active = canvas.getActiveObject();
      if (!active || readonly) return;
      canvas.sendObjectBackwards(active);
      canvas.requestRenderAll();
      recordMutation();
    },
    async duplicateSelected() {
      const active = canvas.getActiveObject();
      if (!active || readonly) return;
      const cloned = await active.clone();
      cloned.set({
        left: (active.left ?? 0) + 16,
        top: (active.top ?? 0) + 16,
      });
      canvas.add(cloned);
      canvas.setActiveObject(cloned);
      canvas.requestRenderAll();
      emitSelection();
      recordMutation();
    },
    deleteSelected() {
      if (readonly || !enabled || destroyed) return;
      const selected = canvas.getActiveObjects();
      if (!selected.length) return;
      for (const obj of selected) canvas.remove(obj);
      canvas.discardActiveObject();
      canvas.requestRenderAll();
      emitSelection();
      recordMutation();
    },
    setZoom(factor) { setZoomInternal(factor); },
    resetView() { setZoomInternal(1); },
    async undo() {
      const prev = undoStack.pop();
      if (!prev) return false;
      redoStack.push(lastCommittedJson);
      await restoreJson(prev);
      return true;
    },
    async redo() {
      const next = redoStack.pop();
      if (!next) return false;
      undoStack.push(lastCommittedJson);
      await restoreJson(next);
      return true;
    },
  };

  if (!options.readonly) detach = options.controller.attachRichEditor(instance, generation);
  syncInput();
  return instance;
}
