"use client";

/**
 * The annotation tools, colours and stroke widths, shared by the screenshot
 * overlay and the composer's image annotator. In the overlay the bar floats
 * by the selection and the colours and widths open in a second bar under it
 * (above it when the bar sits above the selection); in the annotator it is
 * one row along the top.
 *
 * Every control is the App's flat ghost icon button with a 16 px Solar
 * glyph, as in the composer; the chosen tool keeps the hover fill.
 */
import { useRef, type KeyboardEvent, type ReactNode } from "react";

import { SolarIcon } from "@/components/solar-icons";
import type { SolarIconName } from "@/components/solar-icons/bodies";
import { Button } from "@/components/ui/button";
import { HoverTip, TipBody } from "@/components/ui/tooltip";
import { COLORS, WIDTHS, type Tool } from "@/lib/annotate/marks";
import { useTranslation } from "@/lib/i18n";
import { cn } from "@/lib/utils";
import { platformKeys, useIsMacPlatform } from "@/lib/shortcut-keys";
import styles from "./annotate-toolbar.module.css";

/** The key that picks each tool, as Snow Shot's single letters. */
export const TOOL_KEYS: Record<string, Tool> = {
  r: "rect", e: "ellipse", a: "arrow", p: "pen", h: "highlighter", m: "mosaic", t: "text", n: "number",
};

/** A Solar glyph at the composer's 16 px. */
export function Glyph({ name }: { name: SolarIconName }) {
  return <SolarIcon name={name} size={16} />;
}

const ICONS: Record<Tool, SolarIconName> = {
  rect: "stop",
  ellipse: "circle",
  arrow: "arrow-right-up",
  pen: "pen",
  highlighter: "highlighter",
  mosaic: "grid-3x3",
  text: "text",
  number: "hashtag-circle",
};

export function useToolNames() {
  const { text } = useTranslation();
  return {
    rect: text("Rectangle", "矩形"),
    ellipse: text("Ellipse", "椭圆"),
    arrow: text("Arrow", "箭头"),
    pen: text("Pen", "画笔"),
    highlighter: text("Highlighter", "荧光笔"),
    mosaic: text("Mosaic", "马赛克"),
    text: text("Text", "文字"),
    number: text("Step number", "序号"),
  } satisfies Record<Tool, string>;
}

export function ActionButton({ label, detail, onClick, icon, disabled, active }: {
  label: string;
  detail?: string;
  onClick: () => void;
  icon: SolarIconName;
  disabled?: boolean;
  active?: boolean;
}) {
  return (
    <HoverTip label={<TipBody title={label} detail={detail} />}>
      <Button variant="ghost" size="icon-sm" aria-label={label}
        aria-pressed={active === undefined ? undefined : active} disabled={disabled}
        className={cn(styles.button, active && styles.active)} onClick={onClick}>
        <Glyph name={icon} />
      </Button>
    </HoverTip>
  );
}

export function AnnotateToolbar({
  tool, onToolChange, color, onColorChange, width, onWidthChange,
  canUndo, canRedo, onUndo, onRedo, actions, layout = "floating", styleAbove = false, className,
}: {
  tool: Tool | null;
  onToolChange: (tool: Tool | null) => void;
  color: string;
  onColorChange: (color: string) => void;
  width: number;
  onWidthChange: (width: number) => void;
  canUndo: boolean;
  canRedo: boolean;
  onUndo: () => void;
  onRedo: () => void;
  /** Buttons after the drawing tools: copy, save, send. */
  actions?: ReactNode;
  layout?: "floating" | "inline";
  /** Floating: the colours bar goes above the tools bar. */
  styleAbove?: boolean;
  className?: string;
}) {
  const { text } = useTranslation();
  const names = useToolNames();
  const keyOf = (value: Tool) => Object.entries(TOOL_KEYS).find(([, t]) => t === value)?.[0].toUpperCase();
  const mac = useIsMacPlatform();
  const undoKeys = platformKeys("⌘Z", mac);
  const redoKeys = mac ? platformKeys("⇧⌘Z", true) : `${platformKeys("⌘", false)}Shift+Z`;
  const colorRefs = useRef<Array<HTMLButtonElement | null>>([]);
  const widthRefs = useRef<Array<HTMLButtonElement | null>>([]);
  const colorNames = [
    text("Red", "红色"),
    text("Orange", "橙色"),
    text("Yellow", "黄色"),
    text("Green", "绿色"),
    text("Blue", "蓝色"),
    text("White", "白色"),
    text("Black", "黑色"),
  ];
  const widthNames = [text("Thin", "细"), text("Medium", "中"), text("Thick", "粗")];
  const activeColorIndex = Math.max(0, COLORS.indexOf(color));
  const activeWidthIndex = Math.max(0, WIDTHS.indexOf(width));

  function stepRadio<T>(
    items: readonly T[],
    index: number,
    event: KeyboardEvent<HTMLButtonElement>,
    onChange: (value: T) => void,
    refs: React.MutableRefObject<Array<HTMLButtonElement | null>>,
  ) {
    let next = -1;
    if (event.key === "ArrowRight" || event.key === "ArrowDown") next = (index + 1) % items.length;
    else if (event.key === "ArrowLeft" || event.key === "ArrowUp") next = (index - 1 + items.length) % items.length;
    else if (event.key === "Home") next = 0;
    else if (event.key === "End") next = items.length - 1;
    if (next < 0) return;
    event.preventDefault();
    onChange(items[next]);
    refs.current[next]?.focus();
  }

  const tools = (
    <div className="flex items-center gap-[2px]" role="group" aria-label={text("Drawing tool", "绘制工具")}>
      {(Object.keys(ICONS) as Tool[]).map((value) => (
        <ActionButton key={value} label={names[value]} detail={keyOf(value)} icon={ICONS[value]}
          active={tool === value} onClick={() => onToolChange(tool === value ? null : value)} />
      ))}
    </div>
  );

  const history = (
    <>
      <ActionButton label={text("Undo", "撤销")} detail={undoKeys} disabled={!canUndo} onClick={onUndo}
        icon="undo-left-round" />
      <ActionButton label={text("Redo", "重做")} detail={redoKeys} disabled={!canRedo} onClick={onRedo}
        icon="undo-right-round" />
    </>
  );

  const style = (
    <div className="flex items-center gap-2">
      <div className="flex items-center gap-1" role="radiogroup" aria-label={text("Colour", "颜色")}>
        {COLORS.map((swatch, index) => {
          const label = colorNames[index] ?? text(`Color ${index + 1}`, `颜色 ${index + 1}`);
          const selected = color === swatch;
          return (
            <button
              key={swatch}
              ref={(node) => { colorRefs.current[index] = node; }}
              type="button"
              role="radio"
              aria-checked={selected}
              aria-label={label}
              data-tip={label}
              tabIndex={index === activeColorIndex ? 0 : -1}
              className={styles.swatch}
              onClick={() => onColorChange(swatch)}
              onKeyDown={(event) => stepRadio(COLORS, index, event, onColorChange, colorRefs)}
            >
              <span className={styles.swatchDot} style={{ background: swatch }} aria-hidden="true" />
            </button>
          );
        })}
      </div>
      <span className={styles.divider} />
      <div className="flex items-center gap-0.5" role="radiogroup" aria-label={text("Stroke width", "粗细")}>
        {WIDTHS.map((value, index) => {
          const label = widthNames[index] ?? text(`Width ${index + 1}`, `粗细 ${index + 1}`);
          const selected = width === value;
          return (
            <button
              key={value}
              ref={(node) => { widthRefs.current[index] = node; }}
              type="button"
              role="radio"
              aria-checked={selected}
              aria-label={label}
              data-tip={label}
              tabIndex={index === activeWidthIndex ? 0 : -1}
              className={styles.width}
              onClick={() => onWidthChange(value)}
              onKeyDown={(event) => stepRadio(WIDTHS, index, event, onWidthChange, widthRefs)}
            >
              <i style={{ height: Math.max(2, value * 0.75) }} />
            </button>
          );
        })}
      </div>
    </div>
  );

  if (layout === "inline") {
    return (
      <div className={cn(styles.inline, "flex flex-wrap items-center gap-3", className)}>
        {tools}
        {style}
        <div className="flex items-center gap-[2px]">{history}</div>
        {actions}
      </div>
    );
  }

  const bar = (
    <div className={cn(styles.bar, styles.surface, "flex items-center gap-[2px] p-1.5")}>
      {tools}
      <span className={styles.divider} />
      {history}
      {actions ? <span className={styles.divider} /> : null}
      {actions}
    </div>
  );
  const styleBar = tool ? <div className={cn(styles.bar, styles.surface, styles.styleBar, "flex items-center gap-[2px] px-2.5 py-1.5")}>{style}</div> : null;
  return (
    <div className={cn("flex flex-col items-start gap-1.5", className)} data-style-above={styleAbove || undefined}>
      {styleAbove ? styleBar : null}
      {bar}
      {styleAbove ? null : styleBar}
    </div>
  );
}
