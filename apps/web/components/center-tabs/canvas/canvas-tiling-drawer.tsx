"use client";

import { useState } from "react";
import { ChevronRight, Equal, LayoutGrid, Save, Undo2 } from "lucide-react";
import { isMacPlatform } from "@/lib/shortcut-keys";
import { formatSequence } from "@/lib/keybindings/core";
import { useKeybindings } from "@/lib/keybindings/use-keybindings";
import { equalize, type CanvasLayout, type CanvasPreset, type CanvasTile } from "@/lib/tabs/canvas/canvas-layout";
import { captureCanvasTransition } from "@/lib/tabs/canvas/canvas-transition";
import { writeLocal } from "@/lib/storage/local-storage";
import { useTranslation } from "@/lib/i18n";
import { Button } from "@/components/ui/button";
import { MotionDrawer } from "@/components/ui/disclosure-motion";
import { Input } from "@/components/ui/input";
import { GROUP_LABEL, MENU_SEPARATOR, SHORTCUT, itemCls } from "@/components/ui/menu/menu-styles";
import { cn } from "@/lib/utils";
import styles from "./canvas-controls.module.css";

type Cells = ReadonlyArray<readonly [number, number, number, number]>;
const HALF_L: Cells = [[0, 0, .5, 1]], HALF_R: Cells = [[.5, 0, .5, 1]];
type MoveItem = { id: CanvasTile | "fill"; en: string; zh: string; keys?: string; cells: Cells };
const MOVE: ReadonlyArray<MoveItem> = [
  { id: "left", en: "Left half", zh: "左半边", keys: "split.tileLeft", cells: HALF_L },
  { id: "right", en: "Right half", zh: "右半边", keys: "split.tileRight", cells: HALF_R },
  { id: "top", en: "Top half", zh: "上半边", keys: "split.tileUp", cells: [[0, 0, 1, .5]] },
  { id: "bottom", en: "Bottom half", zh: "下半边", keys: "split.tileDown", cells: [[0, .5, 1, .5]] },
];
const QUARTERS: ReadonlyArray<MoveItem> = [
  { id: "top-left", en: "Top-left quarter", zh: "左上四分之一", cells: [[0, 0, .5, .5]] },
  { id: "top-right", en: "Top-right quarter", zh: "右上四分之一", cells: [[.5, 0, .5, .5]] },
  { id: "bottom-left", en: "Bottom-left quarter", zh: "左下四分之一", cells: [[0, .5, .5, .5]] },
  { id: "bottom-right", en: "Bottom-right quarter", zh: "右下四分之一", cells: [[.5, .5, .5, .5]] },
];
const FILL: MoveItem = { id: "fill", en: "Fill", zh: "填满", keys: "split.fill", cells: [[0, 0, 1, 1]] };
const ARRANGE: ReadonlyArray<{ id: CanvasPreset; en: string; zh: string; keys?: string; cells: Cells }> = [
  { id: "1x2", en: "Left and right", zh: "左右", keys: "split.arrangeLeft", cells: [...HALF_L, ...HALF_R] },
  { id: "main+2", en: "Left and stacked right", zh: "左 + 右侧上下", cells: [[0, 0, .58, 1], [.58, 0, .42, .5], [.58, .5, .42, .5]] },
  { id: "2x2", en: "Quarters", zh: "四宫格", cells: [[0, 0, .5, .5], [.5, 0, .5, .5], [0, .5, .5, .5], [.5, .5, .5, .5]] },
];
const grid = (n: number): Cells => Array.from({ length: n * n }, (_, i) => [(i % n) / n, Math.floor(i / n) / n, 1 / n, 1 / n] as const);
const MORE: ReadonlyArray<{ id: CanvasPreset; en: string; zh: string; cells: Cells }> = [
  { id: "2x1", en: "Top and bottom", zh: "上下", cells: [[0, 0, 1, .5], [0, .5, 1, .5]] },
  { id: "1x1", en: "Single", zh: "单屏", cells: [[0, 0, 1, 1]] },
  { id: "3x3", en: "9", zh: "九宫格", cells: grid(3) },
  { id: "4x4", en: "16", zh: "十六宫格", cells: grid(4) },
];

const MENU_ITEM = cn(itemCls(false), "w-full text-left whitespace-nowrap outline-none focus-visible:bg-accent focus-visible:text-text-bright");

function Glyph({ cells }: { cells: Cells }) {
  return <span className={styles.glyph} aria-hidden>
    {cells.map(([l, t, w, h], i) => <i key={i} style={{ left: `${l * 100}%`, top: `${t * 100}%`, width: `${w * 100}%`, height: `${h * 100}%` }} />)}
  </span>;
}

export interface CanvasTilingDrawerProps {
  paneId: string;
  closing: boolean;
  paneCount: number;
  menuZoomed: boolean;
  quarters: boolean;
  layout: CanvasLayout;
  pin: () => void;
  tile: (paneId: string, to: CanvasTile | "fill") => void;
  arrange: (preset: CanvasPreset, paneId?: string) => void;
  restore: () => boolean;
  remember: () => void;
  update: (canvas: CanvasLayout) => void;
  closeMenu: () => void;
}

/** The tiling menu unfolded from a split pane's green window button. */
export function CanvasTilingDrawer({
  paneId,
  closing,
  paneCount,
  menuZoomed,
  quarters,
  layout,
  pin,
  tile,
  arrange,
  restore,
  remember,
  update,
  closeMenu,
}: CanvasTilingDrawerProps) {
  const { text } = useTranslation();
  const bindings = useKeybindings().resolved;
  const [saved, setSaved] = useState<Array<{ name: string; layout: CanvasLayout }>>(() => {
    try {
      const v = typeof localStorage !== "undefined" ? JSON.parse(localStorage.getItem("centerCanvasPresets") || "[]") : [];
      return Array.isArray(v) ? v : [];
    } catch {
      return [];
    }
  });
  const [more, setMore] = useState(false);
  const [hint, setHint] = useState("");
  const [saveName, setSaveName] = useState<string | null>(null);
  const mac = isMacPlatform();
  const keysOf = (id?: string) => {
    const sequence = id ? bindings.byAction[id]?.[0] : undefined;
    return sequence ? formatSequence(sequence, bindings.platform) : "";
  };
  const describe = (en: string, zh: string, action?: string) => ({
    "aria-label": text(en, zh),
    onPointerEnter: () => setHint(keysOf(action) ? `${text(en, zh)}  ${keysOf(action)}` : text(en, zh)),
    onFocus: () => setHint(keysOf(action) ? `${text(en, zh)}  ${keysOf(action)}` : text(en, zh)),
  });
  return (
    <div className={styles.drawerWrap} data-folding={closing || undefined} aria-hidden={closing || undefined}>
      <div role="menu" className={styles.drawer} data-native-view-occluder="true" onPointerDown={e => { e.stopPropagation(); pin(); }}>
        {paneCount > 1 && <>
          <div className={GROUP_LABEL}>{text("Move and resize", "移动与调整大小")}</div>
          <div className="grid grid-cols-[repeat(4,_1fr)] gap-[2px] p-[0_4px_2px]">
            {(quarters ? QUARTERS : MOVE).map(m => <button key={m.id} type="button" role="menuitem" className={styles.tile} {...describe(m.en, m.zh, m.keys)}
              onClick={() => { tile(paneId, m.id); closeMenu(); }}><Glyph cells={m.cells} /></button>)}
          </div>
        </>}
        <div className={GROUP_LABEL}>{text("Fill and arrange", "填满与排列")}</div>
        <div className="grid grid-cols-[repeat(4,_1fr)] gap-[2px] p-[0_4px_2px]">
          {paneCount > 1 && <button type="button" role="menuitemcheckbox" className={styles.tile} aria-checked={menuZoomed}
            {...describe(menuZoomed ? "Exit fill" : FILL.en, menuZoomed ? "退出填满" : FILL.zh, FILL.keys)}
            onClick={() => { tile(paneId, "fill"); closeMenu(); }}><Glyph cells={FILL.cells} /></button>}
          {ARRANGE.map(a => <button key={a.id} type="button" role="menuitem" className={styles.tile} {...describe(a.en, a.zh, a.keys)}
            onClick={() => { arrange(a.id, paneId); closeMenu(); }}><Glyph cells={a.cells} /></button>)}
        </div>
        <div className={styles.hint} aria-live="polite">{hint || (paneCount > 1 ? text(`Hold ${mac ? "Option" : "Alt"} for quarters`, `按住 ${mac ? "Option" : "Alt"} 显示四分之一`) : "")}</div>
        <div className={cn(MENU_SEPARATOR, "-mx-[5px]")} />
        <button type="button" role="menuitem" className={MENU_ITEM} onClick={() => { if (!restore()) setHint(text("No earlier layout", "没有更早的布局")); else closeMenu(); }}><Undo2 aria-hidden />{text("Return to previous layout", "还原上次布局")}{keysOf("split.restore") ? <span className={cn(SHORTCUT, "ms-auto ps-3")}>{keysOf("split.restore")}</span> : null}</button>
        <button type="button" role="menuitem" className={MENU_ITEM} onClick={() => { captureCanvasTransition(); remember(); update({ ...layout, root: equalize(layout.root) }); closeMenu(); }}><Equal aria-hidden />{text("Equalize sizes", "均分大小")}</button>
        <button type="button" role="menuitem" className={MENU_ITEM} aria-expanded={more} onClick={() => setMore(!more)}>
          <LayoutGrid aria-hidden />
          {text("More layouts", "更多布局")}
          <span className={cn(SHORTCUT, "ms-auto inline-flex items-center ps-3 [&>svg]:size-[14px]")}>
            <ChevronRight className={cn("op-disclosure-chev", more && "rotate-90")} aria-hidden="true" />
          </span>
        </button>
        <MotionDrawer open={more}>
          <div className="p-[2px_0_2px_8px]">
            <div className="grid grid-cols-2 gap-[2px] p-[2px_2px_4px]">
              {MORE.map(p => <button key={p.id} type="button" role="menuitem" className={styles.preset} onClick={() => { arrange(p.id, paneId); closeMenu(); }}>
                <Glyph cells={p.cells} />{text(p.en, p.zh)}
              </button>)}
            </div>
            {saved.length > 0 && <>
              <div className={GROUP_LABEL}>{text("Saved layouts", "已保存布局")}</div>
              {saved.map((s, i) => <button key={i} type="button" role="menuitem" className={MENU_ITEM} onClick={() => { captureCanvasTransition(); remember(); update(s.layout); closeMenu(); }}><LayoutGrid aria-hidden />{s.name}</button>)}
            </>}
            {saveName === null
              ? <button type="button" role="menuitem" className={MENU_ITEM} onClick={() => setSaveName("")}><Save aria-hidden />{text("Save layout…", "保存布局…")}</button>
              : <form className="flex items-center gap-[4px] p-[4px]" onSubmit={e => { e.preventDefault(); if (!saveName.trim()) return; const next = [...saved.filter(s => s.name !== saveName.trim()), { name: saveName.trim(), layout }]; setSaved(next); writeLocal("centerCanvasPresets", JSON.stringify(next)); closeMenu(); }}>
                <Input autoFocus className="h-(--ui-button-h-xs) min-w-0 flex-1 text-fs-xs" value={saveName} placeholder={text("Layout name", "布局名称")} aria-label={text("Layout name", "布局名称")} onChange={e => setSaveName(e.target.value)} />
                <Button type="submit" size="xs">{text("Save", "保存")}</Button>
              </form>}
          </div>
        </MotionDrawer>
      </div>
    </div>
  );
}
