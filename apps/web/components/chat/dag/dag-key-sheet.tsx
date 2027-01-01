"use client";

/**
 * The canvas's key sheet (dag/rendering.md §13): every key and mouse
 * gesture the graph answers to, in one panel left of the zoom column, the way a game lists
 * its controls. It is a guide, like the legend beside its button, and
 * behaves like it: ``?`` or the column's controls button opens it, and
 * only those close it — clicks on the canvas, Esc and the legend leave
 * it be; it sits under the legend in the side column. The key tags are the app's
 * menu parts; the frame is the minimap's (dag/panels/tools.css).
 */

import { useEffect, useSyncExternalStore } from "react";
import { AnimatePresence, motion } from "framer-motion";

import { useTranslation } from "@/lib/i18n";
import { GROUP_LABEL, MENU_PANEL, MENU_TRAILING } from "@/components/ui/menu/menu-styles";
import { MenuKey, type MenuKeys } from "@/components/ui/menu/menu-parts";
import { keySheetOpen, setKeySheet, subscribeKeySheet } from "@/lib/runtime-bridge/dag/interaction/selection/key-sheet";
import { formatSequence } from "@/lib/keybindings/core";
import { useKeybindings } from "@/lib/keybindings/use-keybindings";

/** A gesture written in words, or the id of a shortcut-table action whose keys show. */
type Row = [en: string, zh: string, keys: MenuKeys[] | string];

const GROUPS: [en: string, zh: string, rows: Row[]][] = [
  ["Mouse and trackpad", "鼠标与触控板", [
    ["Select", "选中", [{ key: "Click" }]],
    ["Select with a box", "框选", [{ key: "Drag" }]],
    ["Add to the selection", "加选 / 取消", [{ key: "Click", shift: true }]],
    ["Pan", "平移", [{ key: "Right-drag" }, { key: "Two-finger scroll" }]],
    ["Zoom", "缩放", [{ key: "Wheel" }, { key: "Pinch" }]],
  ]],
  ["Camera", "镜头", [
    ["Find the working Agent", "定位运行中的 Agent", "graph.focusAgent"],
    ["Show the whole graph", "显示整张图", "graph.fit"],
    ["Back to 100%", "回到 100%", "graph.resetZoom"],
    ["Zoom in", "放大", "graph.zoomIn"],
    ["Zoom out", "缩小", "graph.zoomOut"],
    ["Hide / show the minimap", "隐藏 / 显示小地图", "graph.minimap"],
    ["Leave full screen", "退出全屏", [{ key: "Esc" }]],
  ]],
  ["Selection", "选择", [
    ["Fit the selection", "缩放到所选", "graph.frameSelection"],
    ["Delete", "删除", "graph.delete"],
    ["Clear", "取消选择", "graph.clearSelection"],
    ["Undo the delete", "撤销删除", "graph.undoDelete"],
  ]],
];

/** Mouse gestures written in words, in the reader's language. */
const GESTURE: Record<string, string> = { Drag: "拖动", "Right-drag": "右键拖动", Wheel: "滚轮", Click: "单击",
  "Two-finger scroll": "双指滑动", Pinch: "捏合" };

/** How the canvas's panels (this sheet, the legend) come and go: the
 *  app's popovers' motion — fade, 95% scale, a 2-step slide in from the
 *  side they open from (the zoom column, to their right) — over the
 *  same 100ms, both ways. The minimap's CSS (dag/panels/tools.css)
 *  matches it. */
export const PANEL_MOTION = {
  // Whole transform strings hand the spring/ease straight to the GPU compositor
  // instead of stepping separate x/scale motion values on the main thread.
  initial: { opacity: 0, transform: "translate3d(8px, 0, 0) scale(0.95)" },
  animate: { opacity: 1, transform: "translate3d(0, 0, 0) scale(1)" },
  exit: { opacity: 0, transform: "translate3d(8px, 0, 0) scale(0.95)" },
  transition: { duration: 0.1, ease: "easeOut" },
  style: { transformOrigin: "top right" },
} as const;

export function useKeySheetOpen(): boolean {
  return useSyncExternalStore(subscribeKeySheet, keySheetOpen, () => false);
}

export function DagKeySheet() {
  const { text } = useTranslation();
  const open = useKeySheetOpen();
  const bindings = useKeybindings().resolved;
  useEffect(() => () => setKeySheet(false), []);
  return (
    <AnimatePresence>
    {open && (
    <motion.div key="sheet" {...PANEL_MOTION} className={`dag-side-panel dag-key-sheet ${MENU_PANEL}`} role="dialog"
      aria-label={text("Keyboard shortcuts", "快捷键")}>
      {GROUPS.map(([gEn, gZh, rows]) => (
        <div key={gEn} className="flex flex-col">
          <div className={GROUP_LABEL}>{text(gEn, gZh)}</div>
          {rows.map(([en, zh, keys]) => (
            <div key={en} className="flex min-h-(--ui-button-h-sm) items-center gap-1.5 px-1.5 py-1 text-fs-xs">
              <span className="flex-1 whitespace-nowrap">{text(en, zh)}</span>
              <span className={MENU_TRAILING}>
                {typeof keys === "string" ? (bindings.byAction[keys] ?? []).map((sequence) => {
                  const label = formatSequence(sequence, bindings.platform);
                  return <MenuKey key={label} label={label} />;
                }) : keys.map((k) => (
                  <MenuKey key={k.key} keys={{ ...k, key: GESTURE[k.key] ? text(k.key, GESTURE[k.key]) : k.key }} />
                ))}
              </span>
            </div>
          ))}
        </div>
      ))}
    </motion.div>
    )}
    </AnimatePresence>
  );
}
