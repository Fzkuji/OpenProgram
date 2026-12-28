"use client";

import { useEffect, useRef, useState } from "react";
import { ArrowLeftRight, ArrowRight, Minus, Repeat2, Tag, Trash2, X } from "lucide-react";
import { Button } from "@/components/ui/button";
import { Input } from "@/components/ui/input";
import { Popover, PopoverContent, PopoverTrigger } from "@/components/ui/popover";
import { PRESET_COLORS, type CanvasEdge } from "@/lib/workbench/json-canvas";
import styles from "./workbench.module.css";

export type EdgeTextFn = (en: string, zh: string) => string;

export interface EdgeBarProps {
  edge: CanvasEdge;
  screenX: number;
  screenY: number;
  containerWidth: number;
  containerHeight: number;
  editable: boolean;
  autoEditLabelToken: number;
  text: EdgeTextFn;
  onUpdate: (patch: Partial<Omit<CanvasEdge, "id">>) => void;
  onReverse: () => void;
  onDelete: () => void;
  onClose: () => void;
}

type ArrowMode = "forward" | "both" | "none";

function edgeArrowMode(edge: CanvasEdge): ArrowMode {
  const startArrow = edge.fromEnd === "arrow";
  const endArrow = edge.toEnd !== "none";
  if (startArrow && endArrow) return "both";
  if (!startArrow && !endArrow) return "none";
  return "forward";
}

function clampCoord(raw: number, containerSize: number, itemSize: number, pad = 8): number {
  if (containerSize <= 0) return Math.max(pad, raw);
  const maxPos = Math.max(pad, containerSize - itemSize - pad);
  return Math.min(Math.max(pad, raw), maxPos);
}

export function WorkbenchEdgeBar({
  edge,
  screenX,
  screenY,
  containerWidth,
  containerHeight,
  editable,
  autoEditLabelToken,
  text,
  onUpdate,
  onReverse,
  onDelete,
  onClose,
}: EdgeBarProps) {
  const barRef = useRef<HTMLDivElement>(null);
  const [barSize, setBarSize] = useState({ width: 0, height: 40 });
  const [labelOpen, setLabelOpen] = useState(false);
  const [draftLabel, setDraftLabel] = useState(typeof edge.label === "string" ? edge.label : "");
  const handledToken = useRef(0);

  useEffect(() => {
    const el = barRef.current;
    if (!el) return;
    const measure = () => {
      const rect = el.getBoundingClientRect();
      setBarSize({ width: rect.width, height: rect.height });
    };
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
  }, [edge.id, edge.label]);

  // Open the inline label popover automatically when the user double-clicks an edge.
  useEffect(() => {
    if (!editable || autoEditLabelToken === 0 || handledToken.current === autoEditLabelToken) return;
    handledToken.current = autoEditLabelToken;
    const raf = typeof window.requestAnimationFrame === "function"
      ? window.requestAnimationFrame(() => {
        setDraftLabel(typeof edge.label === "string" ? edge.label : "");
        setLabelOpen(true);
      })
      : null;
    return () => { if (raf !== null) window.cancelAnimationFrame?.(raf); };
  }, [autoEditLabelToken, editable, edge.label]);

  const left = clampCoord(screenX - barSize.width / 2, containerWidth, barSize.width);
  const top = clampCoord(screenY - barSize.height - 14, containerHeight, barSize.height);
  const arrowMode = edgeArrowMode(edge);
  const edgeColor = typeof edge.color === "string" && edge.color ? edge.color : null;

  const commitLabel = () => {
    const trimmed = draftLabel.trim();
    onUpdate({ label: trimmed || undefined });
    setLabelOpen(false);
  };

  return (
    <div
      ref={barRef}
      className="dag-select-bar"
      role="toolbar"
      aria-label={text("Edge actions", "连线操作")}
      data-chrome
      style={{ left, top }}
    >
      {editable && (
        <>
          <Popover
            open={labelOpen}
            onOpenChange={(open) => {
              if (open) setDraftLabel(typeof edge.label === "string" ? edge.label : "");
              setLabelOpen(open);
            }}
          >
            <PopoverTrigger asChild>
              <button
                type="button"
                className="dag-select-act"
                aria-expanded={labelOpen}
                data-tip={text("Edit edge label", "编辑连线文字")}
              >
                <Tag size={14} strokeWidth={2} aria-hidden="true" />
                <span className="max-w-28 truncate">
                  {typeof edge.label === "string" && edge.label ? edge.label : text("Label", "文字")}
                </span>
              </button>
            </PopoverTrigger>
            <PopoverContent
              side="top"
              align="start"
              sideOffset={8}
              className="flex w-[min(280px,calc(100vw-24px))] flex-row items-center gap-1.5 rounded-xl p-1"
              data-chrome
            >
              <Input
                autoFocus
                value={draftLabel}
                aria-label={text("Edge label", "连线文字")}
                placeholder={text("Edge label…", "输入连线文字…")}
                className="h-(--ui-button-h-sm) min-w-0 flex-1 bg-bg-input text-fs-sm"
                onChange={(event) => setDraftLabel(event.currentTarget.value)}
                onKeyDown={(event) => {
                  if (event.key === "Enter") {
                    event.preventDefault();
                    commitLabel();
                  } else if (event.key === "Escape") {
                    event.stopPropagation();
                    setLabelOpen(false);
                  }
                }}
              />
              <Button type="button" variant="default" size="sm" onClick={commitLabel}>
                {text("Save", "保存")}
              </Button>
            </PopoverContent>
          </Popover>

          <span className="dag-select-sep" aria-hidden="true" />

          <span className="inline-flex items-center gap-0.5 px-1" role="group" aria-label={text("Arrow style", "箭头样式")}>
            <button
              type="button"
              className="dag-select-act dag-select-icon"
              aria-label={text("Forward arrow", "单向箭头")}
              aria-pressed={arrowMode === "forward"}
              data-tip={text("Forward arrow", "单向箭头")}
              onClick={() => onUpdate({ fromEnd: "none", toEnd: "arrow" })}
            >
              <ArrowRight size={14} strokeWidth={2} aria-hidden="true" />
            </button>
            <button
              type="button"
              className="dag-select-act dag-select-icon"
              aria-label={text("Both arrows", "双向箭头")}
              aria-pressed={arrowMode === "both"}
              data-tip={text("Both arrows", "双向箭头")}
              onClick={() => onUpdate({ fromEnd: "arrow", toEnd: "arrow" })}
            >
              <ArrowLeftRight size={14} strokeWidth={2} aria-hidden="true" />
            </button>
            <button
              type="button"
              className="dag-select-act dag-select-icon"
              aria-label={text("No arrows", "无箭头")}
              aria-pressed={arrowMode === "none"}
              data-tip={text("No arrows", "无箭头")}
              onClick={() => onUpdate({ fromEnd: "none", toEnd: "none" })}
            >
              <Minus size={14} strokeWidth={2} aria-hidden="true" />
            </button>
            <button
              type="button"
              className="dag-select-act dag-select-icon"
              aria-label={text("Reverse direction", "反转方向")}
              data-tip={text("Reverse direction", "反转方向")}
              onClick={onReverse}
            >
              <Repeat2 size={14} strokeWidth={2} aria-hidden="true" />
            </button>
          </span>

          <span className="dag-select-sep" aria-hidden="true" />

          <span className="inline-flex items-center gap-0.5 px-1" role="group" aria-label={text("Colour", "颜色")}>
            {PRESET_COLORS.map((c) => (
              <button
                key={c}
                type="button"
                className={styles.swatch}
                aria-label={text(`Colour ${c}`, `颜色 ${c}`)}
                aria-pressed={edgeColor === c}
                onClick={() => onUpdate({ color: c })}
              >
                <span className={styles.swatchDot} style={{ background: `var(--wb-color-${c})` }} aria-hidden="true" />
              </button>
            ))}
            <button
              type="button"
              className={styles.swatch}
              aria-label={text("No colour", "无颜色")}
              aria-pressed={edgeColor === null}
              data-tip={text("No colour", "无颜色")}
              onClick={() => onUpdate({ color: undefined })}
            >
              <span className={styles.swatchDot} aria-hidden="true" />
            </button>
          </span>

          <span className="dag-select-sep" aria-hidden="true" />

          <button
            type="button"
            className="dag-select-act dag-select-icon dag-select-danger"
            aria-label={text("Delete edge", "删除连线")}
            data-tip={text("Delete edge", "删除连线")}
            onClick={onDelete}
          >
            <Trash2 size={14} strokeWidth={2} aria-hidden="true" />
          </button>
        </>
      )}

      {!editable && (
        <span className="dag-select-count">
          {typeof edge.label === "string" && edge.label ? edge.label : text("Edge", "连线")}
        </span>
      )}

      <button
        type="button"
        className="dag-select-act dag-select-icon"
        aria-label={text("Close", "关闭")}
        data-tip={text("Close", "关闭")}
        data-tip-keys="Esc"
        onClick={onClose}
      >
        <X size={14} strokeWidth={2} aria-hidden="true" />
      </button>
    </div>
  );
}
