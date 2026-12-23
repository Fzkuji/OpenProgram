"use client";

import { useEffect, useRef, useState } from "react";
import type { DocumentController } from "@/lib/files/document/document-controller";
import { fileName } from "@/lib/files/prose-file-paths";
import {
  createBoundSvgEditor,
  DEFAULT_SVG_DRAW_COLOR,
  type SvgEditorInstance,
  type SvgSelectionInfo,
} from "@/lib/documents/svg-editor";
import { exportSvgToPng } from "@/lib/documents/svg-export";
import { useTranslation } from "@/lib/i18n";
import styles from "./document-window.module.css";
import previewStyles from "../preview/preview.module.css";

/** Interactive Fabric-backed vector editor surface for `.svg` documents. */
export function SvgSurface({
  controller,
  bytes,
  path,
  readOnly,
  mode,
  onSwitchToSource,
}: {
  controller: DocumentController;
  bytes: Blob;
  path: string;
  readOnly: boolean;
  mode: "preview" | "edit" | "source" | "html-preview";
  onSwitchToSource?: () => void;
}) {
  const { text } = useTranslation();
  const host = useRef<HTMLDivElement>(null);
  const editorRef = useRef<SvgEditorInstance | null>(null);
  const currentMode = useRef(mode);
  useEffect(() => {
    currentMode.current = mode;
  }, [mode]);

  const [ready, setReady] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [warnings, setWarnings] = useState<string[]>([]);
  const [selection, setSelection] = useState<SvgSelectionInfo | null>(null);
  const [tool, setTool] = useState<"select" | "draw">("select");
  const [drawColor, setDrawColor] = useState(DEFAULT_SVG_DRAW_COLOR);
  const [drawWidth, setDrawWidth] = useState(3);
  const [exporting, setExporting] = useState(false);
  const [zoom, setZoom] = useState(1);

  useEffect(() => {
    let active = true;
    const container = host.current;
    if (!container) return;
    const abort = new AbortController();
    setReady(false);
    setError(null);
    void createBoundSvgEditor({
      container,
      controller,
      bytes,
      fileName: fileName(path),
      readonly: readOnly,
      signal: abort.signal,
      onSelectionChange: (info) => { if (active) setSelection(info); },
      onFidelityWarnings: (items) => { if (active) setWarnings(items); },
      onZoomChange: (value) => { if (active) setZoom(value); },
    })
      .then((instance) => {
        if (!active) { void instance.destroy(); return; }
        editorRef.current = instance;
        instance.setReadonly(readOnly || currentMode.current !== "edit");
        setReady(true);
      })
      .catch((failure) => {
        if (active) setError(failure instanceof Error ? failure.message : String(failure));
      });
    return () => {
      active = false;
      abort.abort();
      const instance = editorRef.current;
      editorRef.current = null;
      if (instance) void instance.destroy();
    };
    // Controller owns editorRevision; draft bytes must not recreate undo stack.
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [controller, path]);

  useEffect(() => {
    editorRef.current?.setReadonly(readOnly || mode !== "edit");
  }, [mode, readOnly]);

  const run = (action: (editor: SvgEditorInstance) => void | Promise<unknown>) => {
    const editor = editorRef.current;
    if (!editor) return;
    void Promise.resolve(action(editor)).catch((failure) => {
      setError(failure instanceof Error ? failure.message : String(failure));
    });
  };

  return (
    <div
      className="flex h-full min-h-80 flex-col"
      onKeyDown={(event) => {
        const target = event.target as HTMLElement | null;
        if (target && (target.tagName === "INPUT" || target.tagName === "TEXTAREA" || target.isContentEditable)) return;
        if ((event.key === "Delete" || event.key === "Backspace") && selection) {
          event.preventDefault();
          run((ed) => ed.deleteSelected());
        } else if ((event.metaKey || event.ctrlKey) && event.key.toLowerCase() === "z") {
          event.preventDefault();
          run((ed) => (event.shiftKey ? ed.redo() : ed.undo()));
        }
      }}
    >
      <div className={`${previewStyles.controls} flex flex-col`}>
        <div className={previewStyles.subtoolbar} role="toolbar" aria-label={text("SVG vector tools", "SVG 矢量工具")}>
          <div className="inline-flex shrink-0 items-center gap-0.5">
            <button
              type="button"
              className={previewStyles.subtoolbarButton}
              disabled={!ready}
              aria-pressed={tool === "select"}
              onClick={() => { setTool("select"); run((ed) => ed.setTool("select")); }}
            >
              {text("Select", "选择")}
            </button>
            <button
              type="button"
              className={previewStyles.subtoolbarButton}
              disabled={!ready}
              aria-pressed={tool === "draw"}
              onClick={() => { setTool("draw"); run((ed) => ed.setTool("draw")); }}
            >
              {text("Draw", "画笔")}
            </button>
          </div>
          <span className={previewStyles.sep} aria-hidden="true" />
          <div className="inline-flex shrink-0 items-center gap-0.5">
            <button type="button" className={previewStyles.subtoolbarButton} disabled={!ready} onClick={() => { setTool("select"); run((ed) => ed.addText(text("Label", "标签"))); }}>
              {text("Text", "文字")}
            </button>
            <button type="button" className={previewStyles.subtoolbarButton} disabled={!ready} onClick={() => { setTool("select"); run((ed) => ed.addShape("rect")); }}>
              {text("Rect", "矩形")}
            </button>
            <button type="button" className={previewStyles.subtoolbarButton} disabled={!ready} onClick={() => { setTool("select"); run((ed) => ed.addShape("circle")); }}>
              {text("Circle", "圆形")}
            </button>
            <button type="button" className={previewStyles.subtoolbarButton} disabled={!ready} onClick={() => { setTool("select"); run((ed) => ed.addShape("line")); }}>
              {text("Line", "直线")}
            </button>
            <button type="button" className={previewStyles.subtoolbarButton} disabled={!ready} onClick={() => { setTool("select"); run((ed) => ed.addShape("arrow")); }}>
              {text("Arrow", "箭头")}
            </button>
          </div>
          <span className="flex-1" />
          <div className="inline-flex shrink-0 items-center gap-0.5">
            <button type="button" className={previewStyles.subtoolbarButton} disabled={!ready} onClick={() => run((ed) => ed.undo())}>{text("Undo", "撤销")}</button>
            <button type="button" className={previewStyles.subtoolbarButton} disabled={!ready} onClick={() => run((ed) => ed.redo())}>{text("Redo", "重做")}</button>
          </div>
          <span className={previewStyles.sep} aria-hidden="true" />
          <div className="inline-flex shrink-0 items-center gap-0.5">
            <button type="button" className={previewStyles.subtoolbarButton} disabled={!ready} aria-label={text("Zoom out", "缩小")} onClick={() => run((ed) => ed.setZoom(zoom - 0.25))}>−</button>
            <button type="button" className={previewStyles.subtoolbarButton} disabled={!ready} onClick={() => run((ed) => ed.resetView())}>{Math.round(zoom * 100)}%</button>
            <button type="button" className={previewStyles.subtoolbarButton} disabled={!ready} aria-label={text("Zoom in", "放大")} onClick={() => run((ed) => ed.setZoom(zoom + 0.25))}>+</button>
          </div>
          <span className={previewStyles.sep} aria-hidden="true" />
          <button
            type="button"
            className={previewStyles.subtoolbarButton}
            disabled={!ready || exporting}
            onClick={() => {
              const editor = editorRef.current;
              if (!editor) return;
              setExporting(true);
              void editor
                .flushPendingSaves()
                .then(() => {
                  const blob = controller.getState().draft ?? controller.getState().snapshot?.bytes ?? bytes;
                  return blob.text();
                })
                .then((svgText) => exportSvgToPng(svgText, path))
                .catch((failure: unknown) => setError(failure instanceof Error ? failure.message : String(failure)))
                .finally(() => setExporting(false));
            }}
          >
            {text("Export PNG", "导出 PNG")}
          </button>
        </div>
        {tool === "draw" || selection ? (
          <div className={previewStyles.subtoolbar} role="toolbar" aria-label={selection ? text("Selected element", "选中元素属性") : text("Draw brush", "画笔设置")}>
            {tool === "draw" ? (
              <div className="inline-flex shrink-0 items-center gap-2">
                <label className="inline-flex shrink-0 items-center gap-1 text-(--text-secondary)">
                  {text("Brush", "画笔色")}
                  <input
                    type="color"
                    aria-label={text("Brush color", "画笔颜色")}
                    value={drawColor}
                    onChange={(event) => {
                      const next = event.target.value;
                      setDrawColor(next);
                      run((ed) => ed.setDrawStyle({ color: next }));
                    }}
                    className="h-(--ui-button-h-xs) w-(--ui-button-h-sm) min-w-0 cursor-pointer rounded-sm border border-(--border) bg-(--bg-input) p-0.5"
                  />
                </label>
                <label className="inline-flex shrink-0 items-center gap-1 text-(--text-secondary)">
                  {text("Size", "粗细")}
                  <input
                    type="number"
                    min={1}
                    max={32}
                    aria-label={text("Brush width", "画笔粗细")}
                    value={drawWidth}
                    onChange={(event) => {
                      const next = Math.max(1, Math.min(32, Number(event.target.value) || 1));
                      setDrawWidth(next);
                      run((ed) => ed.setDrawStyle({ width: next }));
                    }}
                    className={`${previewStyles.subtoolbarInput} w-14 min-w-0`}
                  />
                </label>
                {selection ? <span className={previewStyles.sep} aria-hidden="true" /> : null}
              </div>
            ) : null}
            {selection ? (
              <>
                <label className="inline-flex shrink-0 items-center gap-1 text-(--text-secondary)">
                  {text("Fill", "填充")}
                  <input
                    type="color"
                    aria-label={text("Fill color", "填充颜色")}
                    value={selection.fill}
                    onChange={(event) => run((ed) => ed.updateSelected({ fill: event.target.value }))}
                    className="h-(--ui-button-h-xs) w-(--ui-button-h-sm) min-w-0 cursor-pointer rounded-sm border border-(--border) bg-(--bg-input) p-0.5"
                  />
                </label>
                <label className="inline-flex shrink-0 items-center gap-1 text-(--text-secondary)">
                  {text("Stroke", "描边")}
                  <input
                    type="color"
                    aria-label={text("Stroke color", "描边颜色")}
                    value={selection.stroke}
                    onChange={(event) => run((ed) => ed.updateSelected({ stroke: event.target.value }))}
                    className="h-(--ui-button-h-xs) w-(--ui-button-h-sm) min-w-0 cursor-pointer rounded-sm border border-(--border) bg-(--bg-input) p-0.5"
                  />
                </label>
                <input
                  type="number"
                  min={0}
                  max={32}
                  aria-label={text("Stroke width", "描边宽度")}
                  value={selection.strokeWidth}
                  onChange={(event) => run((ed) => ed.updateSelected({ strokeWidth: Number(event.target.value) }))}
                  className={`${previewStyles.subtoolbarInput} w-14 min-w-0`}
                />
                <label className="inline-flex shrink-0 items-center gap-1 text-(--text-secondary)">
                  {text("Opacity", "透明度")}
                  <input
                    type="number"
                    min={5}
                    max={100}
                    step={5}
                    aria-label={text("Opacity percentage", "不透明度百分比")}
                    value={Math.round((selection.opacity ?? 1) * 100)}
                    onChange={(event) => {
                      const pct = Math.max(5, Math.min(100, Number(event.target.value) || 100));
                      run((ed) => ed.updateSelected({ opacity: pct / 100 }));
                    }}
                    className={`${previewStyles.subtoolbarInput} w-14 min-w-0`}
                  />
                </label>
                {selection.textSize !== undefined ? (
                  <input
                    type="number"
                    min={6}
                    max={240}
                    aria-label={text("Font size", "字号")}
                    value={Math.round(selection.textSize)}
                    onChange={(event) => run((ed) => ed.updateSelected({ textSize: Number(event.target.value) }))}
                    className={`${previewStyles.subtoolbarInput} w-14 min-w-0`}
                  />
                ) : null}
                <span className={previewStyles.sep} aria-hidden="true" />
                <div className="inline-flex shrink-0 items-center gap-0.5">
                  <button type="button" className={previewStyles.subtoolbarButton} onClick={() => run((ed) => ed.bringForward())}>{text("Up", "上移")}</button>
                  <button type="button" className={previewStyles.subtoolbarButton} onClick={() => run((ed) => ed.sendBackward())}>{text("Down", "下移")}</button>
                  <button type="button" className={previewStyles.subtoolbarButton} onClick={() => run((ed) => ed.duplicateSelected())}>{text("Duplicate", "复制")}</button>
                  <button type="button" className={previewStyles.subtoolbarButton} onClick={() => run((ed) => ed.deleteSelected())}>{text("Delete", "删除")}</button>
                </div>
              </>
            ) : null}
          </div>
        ) : null}
      </div>
      {warnings.length > 0 ? (
        <div className="flex flex-wrap items-center gap-2 border-b border-(--border-light) bg-(--bg-secondary) px-3 py-1.5 text-fs-xs text-(--text-secondary)">
          <span>
            {text(
              `This SVG uses features (${warnings.join(", ")}) that visual editing may simplify on save.`,
              `此 SVG 包含（${warnings.join("、")}），保存矢量编辑时可能会简化这些特性。`,
            )}
          </span>
          {onSwitchToSource ? (
            <button type="button" className="cursor-pointer border-0 bg-transparent p-0 text-text-primary underline" onClick={onSwitchToSource}>
              {text("Edit XML source instead", "改用 XML 源码编辑")}
            </button>
          ) : null}
        </div>
      ) : null}
      {error ? <div role="alert" className={styles.error}>{error}</div> : null}
      <div
        ref={host}
        data-svg-editor="true"
        aria-busy={!ready}
        className="min-h-0 flex-1 overflow-auto bg-(--bg-secondary)"
      />
    </div>
  );
}

export default SvgSurface;
