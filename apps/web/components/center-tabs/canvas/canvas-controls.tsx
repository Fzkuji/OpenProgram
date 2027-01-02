"use client";
import { registerShortcut } from "@/lib/keybindings/registry";
import { useEffect, useLayoutEffect, useMemo, useRef, useState } from "react";
import { FileText, Globe, Maximize2, MessageSquare, Minus, SquareDashed, X } from "lucide-react";
import { useCenterTabs, type CenterTab } from "@/lib/tabs/center-tabs-store";
import { captureCanvasTransition } from "@/lib/tabs/canvas/canvas-transition";
import { findCenterTabGroup } from "@/lib/tabs/center-tab-groups";
import { canvasCssGeometry, canvasGeometry, canvasViewport, leaves, presetLayout, insertPane, removePane, resizeSplit, snapResize, tilePane, mapNode, type CanvasLayout, type CanvasPreset, type CanvasTile, type LayoutNode } from "@/lib/tabs/canvas/canvas-layout";
import { smallCanvasPanes, useCenterBodySize } from "@/lib/tabs/canvas/center-body-size";
import { rememberCanvas, takePreviousCanvas } from "@/lib/tabs/canvas/canvas-history";
import { setCanvasDragging, startPaneDrag } from "@/lib/tabs/canvas/canvas-drag";
import { acquireDragShield } from "@/lib/ui/drag-shield";
import { useTranslation } from "@/lib/i18n";
import { shellPart } from "@/components/shell-part";
import { PaneDragLabel } from "../strip/tab-items";
import { labelOf } from "../strip/tab-label";
import styles from "./canvas-controls.module.css";

const CanvasTilingDrawer = shellPart(() => import("./canvas-tiling-drawer").then((m) => m.CanvasTilingDrawer));
const SNAP_LABEL = (point: number) => point < .4 ? "1/3" : point < .6 ? "1/2" : "2/3";

function TabIcon({ tab }: { tab: CenterTab | undefined }) {
  if (tab?.kind === "web") return <Globe aria-hidden />;
  if (tab?.kind === "file") return <FileText aria-hidden />;
  if (tab?.kind === "session") return <MessageSquare aria-hidden />;
  return <SquareDashed aria-hidden />;
}

/** How long a closed menu takes to fold back into its grip (the CSS --motion-slow tier). */
const FOLD_MS = 240;

/** Panes carry no title bar: content fills the pane, and a "•••" grip at the
 *  top centre moves the pane (drag). Under the pointer its dots become the
 *  macOS window buttons: red closes the tab, yellow folds the pane back into
 *  the tab strip, green opens the tab on its own, and resting on green
 *  unfolds the tiling menu from the grip itself. A lone pane shows no chrome. */
export function CanvasControls({ layout, targetId }: { layout: CanvasLayout; targetId: string }) {
  const { t, text } = useTranslation();
  const tabs = useCenterTabs(s => s.tabs), groups = useCenterTabs(s => s.groups);
  const [menu, setMenu] = useState<{ paneId: string; hover: boolean } | null>(null);
  const [quarters, setQuarters] = useState(false);
  const [activeDivider, setActiveDivider] = useState<{ key: string; snap: number | null } | null>(null);
  const hoverTimer = useRef<number | undefined>(undefined);
  /** The pane whose menu is folding back into its grip after it closed. */
  const [folding, setFolding] = useState<string | null>(null);
  const foldTimer = useRef<number | undefined>(undefined);
  /** The current press on a grip, and whether it has moved like a drag. */
  const press = useRef<{ x: number; y: number; moved: boolean } | null>(null);
  const dragReleaseFrame = useRef(0);
  const activeDragEndRef = useRef<(() => void) | null>(null);
  const dragShieldReleaseRef = useRef<(() => void) | null>(null);
  useEffect(() => () => {
    window.clearTimeout(hoverTimer.current);
    window.clearTimeout(foldTimer.current);
    activeDragEndRef.current?.();
    activeDragEndRef.current = null;
    dragShieldReleaseRef.current?.();
    dragShieldReleaseRef.current = null;
    if (dragReleaseFrame.current) {
      cancelAnimationFrame(dragReleaseFrame.current);
      dragReleaseFrame.current = 0;
      setCanvasDragging(false);
    }
  }, []);
  /** Close the menu: it stays drawn for a moment to fold away, not vanish. */
  const fold = (paneId: string) => {
    window.clearTimeout(foldTimer.current);
    setFolding(paneId);
    foldTimer.current = window.setTimeout(() => setFolding(null), FOLD_MS);
  };
  useEffect(() => {
    if (!menu) return;
    const dismiss = () => { fold(menu.paneId); setMenu(null); setQuarters(false); };
    // Option shows the quarters in place of the halves, as on macOS.
    const key = (e: KeyboardEvent) => { if (e.key === "Escape") dismiss(); else if (e.key === "Alt") setQuarters(e.type === "keydown"); };
    const listeners = [["pointerdown", dismiss], ["keydown", key], ["keyup", key], ["resize", dismiss]] as const;
    for (const [ev, fn] of listeners) window.addEventListener(ev, fn as EventListener);
    return () => { for (const [ev, fn] of listeners) window.removeEventListener(ev, fn as EventListener); };
  }, [menu]);
  // Pixel geometry is read when an event needs it; rendering depends only on
  // which panes are too small to show, so a sliding rail does not render
  // these controls on every frame.
  const measure = () => { const size = useCenterBodySize.getState(); return canvasGeometry(layout.root, canvasViewport(size.width, size.height)); };
  const smallPanes = new Set(useCenterBodySize(size => smallCanvasPanes(layout.root, size.width, size.height)).split(" "));
  const all = leaves(layout.root), dividers = useMemo(() => canvasGeometry(layout.root, canvasViewport(0, 0)).dividers, [layout.root]);
  /** A divider's span along its split, in pixels, at this moment. */
  const spanOf = (d: { splitId: string; index: number }) => measure().dividers.find(x => x.splitId === d.splitId && x.index === d.index)?.span ?? 0;
  // Placed as shares of the canvas, like the panes' content (app-shell), so
  // the frames move with the canvas in the same layout pass.
  const cssGeometry = useMemo(() => canvasCssGeometry(layout.root), [layout.root]);
  const group = findCenterTabGroup(groups, targetId);
  const historyKeys = [targetId, ...(group ? [group.id, ...group.memberIds] : [])];
  const update = (canvas: CanvasLayout) => useCenterTabs.getState().setCanvas(targetId, canvas);
  const remember = () => rememberCanvas(historyKeys, layout);
  const focus = (paneId: string) => update({ ...layout, focusedPaneId: paneId });
  const zoom = (paneId: string) => {
    const unzooming = layout.zoomedPaneId === paneId;
    const content = all.find(pane => pane.id === paneId)?.content;
    captureCanvasTransition({}, unzooming ? { noGhosts: true } : { staying: content ? [content] : [] });
    update({ ...layout, focusedPaneId: paneId, zoomedPaneId: unzooming ? undefined : paneId });
  };
  /** Take a pane off the canvas; its tab goes back to the strip. The
   *  layout changes in the click's frame; the pane folds away while the
   *  panes beside it grow into its room. */
  const close = (paneId: string) => {
    const content = all.find(pane => pane.id === paneId)?.content;
    captureCanvasTransition({}, { closing: [content ?? paneId] }); remember(); update({ ...layout, zoomedPaneId: undefined, root: removePane(layout.root, paneId) });
  };
  const split = (side: "right" | "bottom") => { remember(); const next = insertPane(layout.root, layout.focusedPaneId, side, null); update({ root: next.root, focusedPaneId: next.paneId }); };
  const tile = (paneId: string, to: CanvasTile | "fill") => {
    if (to === "fill") { zoom(paneId); return; }
    const next = tilePane(layout.root, paneId, to);
    if (next.root === layout.root) return;
    captureCanvasTransition({}, { noGhosts: true }); remember(); update({ root: next.root, focusedPaneId: next.paneId });
  };
  /** Lay the canvas out as a preset with `paneId`'s tab first (second when reversed). */
  const arrange = (preset: CanvasPreset, paneId = layout.focusedPaneId, reversed = false) => {
    const lead = all.find(p => p.id === paneId)?.content ?? null;
    const others = all.flatMap(p => p.content && p.content !== lead ? [p.content] : []);
    const contents = lead ? (reversed ? [others[0], lead, ...others.slice(1)].filter((c): c is string => !!c) : [lead, ...others]) : others;
    const next = presetLayout(preset, contents);
    if (reversed && lead && contents.length === 1) next.root = mapNode(next.root, next.root.id, n => n.kind === "split" ? { ...n, children: [...n.children].reverse() } : n);
    captureCanvasTransition({}, { staying: contents }); remember(); update({ ...next, focusedPaneId: leaves(next.root).find(p => p.content === lead)?.id ?? next.focusedPaneId });
  };
  /** macOS "Return to Previous Size": leave Fill first, then step back through layouts. */
  const restore = () => {
    if (layout.zoomedPaneId) { captureCanvasTransition({}, { noGhosts: true }); update({ ...layout, zoomedPaneId: undefined }); return true; }
    const previous = takePreviousCanvas(historyKeys);
    if (previous) {
      const staying = leaves(previous.root).flatMap(p => p.content ? [p.content] : []);
      captureCanvasTransition({}, { staying });
      update(previous);
    }
    return !!previous;
  };
  const closeMenu = () => { window.clearTimeout(hoverTimer.current); if (menu) fold(menu.paneId); setMenu(null); setQuarters(false); };
  const openMenu = (paneId: string, hover = false) => {
    window.clearTimeout(hoverTimer.current);
    window.clearTimeout(foldTimer.current); setFolding(null);
    if (!hover) focus(paneId);
    setQuarters(false);
    setMenu({ paneId, hover });
  };
  /** A menu unfolded by resting on green folds away when the pointer leaves the grip. */
  const leaveHoverMenu = () => { window.clearTimeout(hoverTimer.current); if (menu?.hover) hoverTimer.current = window.setTimeout(closeMenu, 240); };
  const pin = () => { window.clearTimeout(hoverTimer.current); if (menu?.hover) setMenu({ ...menu, hover: false }); };
  /** Run a window button only for a real click: not the tail of a drag. */
  const onLightClick = (e: React.MouseEvent, run: () => void) => { const current = press.current; press.current = null; if (e.detail > 0 && current?.moved) return; run(); };
  /** Red: close the tab itself, through the strip's own close. */
  const closeTab = (paneId: string, tabId: string | null) => {
    closeMenu();
    if (!tabId) { close(paneId); return; }
    window.dispatchEvent(new CustomEvent("op-close-center-tabs", { detail: { tabIds: [tabId] } }));
  };
  /** Green: leave the split and open the tab on its own, like the top-edge drop. */
  const openAlone = (paneId: string, tabId: string | null) => {
    closeMenu();
    if (!tabId) { zoom(paneId); return; }
    captureCanvasTransition({}, { staying: [tabId] }); remember();
    const s = useCenterTabs.getState();
    s.ungroupTab(tabId); s.setActive(tabId);
  };
  // Split-view keys (split.* in the shortcut table), registered once on mount.
  const actionsRef = useRef<Record<string, (e: KeyboardEvent) => boolean | void>>({});
  useLayoutEffect(() => {
    const focusToward = (dir: "left" | "right" | "top" | "bottom") => {
      const geometry = measure(), current = geometry.panes.get(layout.focusedPaneId); if (!current) return false;
      const axis = dir === "left" || dir === "right" ? "x" : "y", sign = dir === "left" || dir === "top" ? -1 : 1;
      const hit = all.filter(p => p.id !== layout.focusedPaneId).map(p => {
        const r = geometry.panes.get(p.id)!; const dx = r.left+r.width/2-current.left-current.width/2, dy = r.top+r.height/2-current.top-current.height/2;
        return { id:p.id, along: (axis === "x" ? dx : dy)*sign, score: Math.hypot(dx,dy)+Math.abs(axis === "x" ? dy : dx)*2 };
      }).filter(p => p.along > 1).sort((a,b) => a.score-b.score)[0];
      if (!hit) return false;
      focus(hit.id);
    };
    const next: Record<string, (e: KeyboardEvent) => boolean | void> = {
      "split.right": () => { split("right"); },
      "split.down": () => { split("bottom"); },
      "split.zoom": () => { zoom(layout.focusedPaneId); },
      "split.close": (e) => { if (all.length <= 1) return false; e.stopImmediatePropagation(); close(layout.focusedPaneId); },
      "split.fill": () => { if (all.length <= 1) return false; zoom(layout.focusedPaneId); },
      "split.restore": () => { restore(); },
    };
    for (const [name, dir] of [["Left", "left"], ["Right", "right"], ["Up", "top"], ["Down", "bottom"]] as const) {
      next[`split.focus${name}`] = () => focusToward(dir);
      next[`split.tile${name}`] = () => { tile(layout.focusedPaneId, dir); };
      next[`split.arrange${name}`] = () => { arrange(dir === "left" || dir === "right" ? "1x2" : "2x1", layout.focusedPaneId, dir === "right" || dir === "bottom"); };
    }
    actionsRef.current = next;
  });
  useEffect(() => {
    const ids = [
      "split.right", "split.down", "split.zoom", "split.close", "split.fill", "split.restore",
      ...["Left", "Right", "Up", "Down"].flatMap(n => [`split.focus${n}`, `split.tile${n}`, `split.arrange${n}`]),
    ];
    const offs = ids.map(id => registerShortcut(id, (e) => actionsRef.current[id]?.(e), { capture: true }));
    return () => { for (const off of offs) off(); };
  }, []);
  const tabsById = useMemo(() => new Map(tabs.map((tab) => [tab.id, tab])), [tabs]);
  const dockable = useMemo(() => tabs.filter(t => !t.canvasAnchor && !findCenterTabGroup(groups, t.id)), [tabs, groups]);
  const single = all.length === 1 && !!all[0].content;
  // Same names as the tab strip: built-in pages such as Review carry no title of their own.
  const titleOf = (tab: CenterTab | undefined) => tab ? labelOf(tab, t, text) || text("Untitled","未命名") : text("Empty pane","空格");
  const menuPane = menu ? all.find(p => p.id === menu.paneId) : undefined;
  const menuZoomed = !!menuPane && layout.zoomedPaneId === menuPane.id;
  return <>
    {all.map(p => {
      const visible = !layout.zoomedPaneId || layout.zoomedPaneId === p.id;
      const zoomed = layout.zoomedPaneId === p.id;
      const css = zoomed ? cssGeometry.viewport : cssGeometry.panes.get(p.id)!;
      const tab = p.content ? tabsById.get(p.content) : undefined, tiny = smallPanes.has(zoomed ? "viewport" : p.id);
      const title = titleOf(tab);
      return <div key={p.id} className={styles.pane} data-canvas-pane={p.id} data-canvas-target={targetId} data-canvas-content={p.content ?? undefined} data-single={single || undefined} data-focused={(!single && layout.focusedPaneId === p.id) || undefined} data-menu-open={menu?.paneId === p.id || folding === p.id || undefined} style={{ ...css, display: visible ? undefined : "none" }}>
        {!p.content
          ? <div className={styles.empty}>
              <div className={styles.emptyCard}>
                <div className={styles.emptyHint}>{dockable.length ? text("Choose a tab, or drag one here", "选一个标签页，或直接拖进来") : text("Drag a tab here", "把标签页拖到这里")}</div>
                {dockable.map(d => <button key={d.id} type="button" className={styles.emptyItem} onClick={() => useCenterTabs.getState().dockCanvas(d.id,targetId,p.id,"center")}><TabIcon tab={d} /><span>{titleOf(d)}</span></button>)}
              </div>
            </div>
          : tiny ? <button type="button" className={styles.tiny} aria-label={text(`Zoom ${title}`, `放大 ${title}`)} onClick={() => zoom(p.id)}><span><TabIcon tab={tab} /><Maximize2 aria-hidden /></span></button> : null}
        {!single && <div className={styles.handle} data-open={menu?.paneId === p.id || undefined} data-folding={(folding === p.id && menu?.paneId !== p.id) || undefined}
          onPointerEnter={() => { if (menu?.hover && menu.paneId === p.id) window.clearTimeout(hoverTimer.current); }}
          onPointerLeave={() => { if (menu?.hover && menu.paneId === p.id) leaveHoverMenu(); else if (!menu) window.clearTimeout(hoverTimer.current); }}>
          <span className={styles.sheet} aria-hidden="true" />
          <div role="group" className={styles.grip} aria-label={text(`Pane: ${title}`, `格子：${title}`)}
            onPointerDown={e => {
              if (e.button !== 0) return; e.stopPropagation(); if (menu?.hover) closeMenu();
              // A press that moved, even if the drag was then cancelled and the
              // pointer came back, must not click the window button under it.
              const current = { x: e.clientX, y: e.clientY, moved: false };
              press.current = current;
              const track = (ev: PointerEvent) => { if (Math.hypot(ev.clientX - current.x, ev.clientY - current.y) > 6) current.moved = true; };
              const offTrack = () => window.removeEventListener("pointermove", track, true);
              window.addEventListener("pointermove", track, true);
              window.addEventListener("pointerup", offTrack, { capture: true, once: true });
              window.addEventListener("pointercancel", offTrack, { capture: true, once: true });
              if (p.content) startPaneDrag(e, p.content, e.currentTarget.querySelector<HTMLElement>("[data-pane-drag-label]"));
            }}
            onContextMenu={e => { e.preventDefault(); e.stopPropagation(); openMenu(p.id); }}>
            {/* At rest the three window buttons are the grip's grey dots; under the
                pointer they grow into the macOS buttons. A press that turns into a
                drag never clicks them. */}
            <span className={styles.lights}>
              <button type="button" className={styles.light} data-pane-light="close" aria-label={p.content ? text(`Close ${title}`, `关闭 ${title}`) : text("Close pane", "关闭格子")}
                onClick={(e) => onLightClick(e, () => closeTab(p.id, p.content))}><X aria-hidden /></button>
              <button type="button" className={styles.light} data-pane-light="minimize" aria-label={text(`Move ${title} to the tab strip`, `把 ${title} 收回标签栏`)}
                onClick={(e) => onLightClick(e, () => { closeMenu(); close(p.id); })}><Minus aria-hidden /></button>
              <button type="button" className={styles.light} data-pane-light="zoom" aria-haspopup="menu" aria-expanded={menu?.paneId === p.id}
                aria-label={text(`Open ${title} on its own`, `单独打开 ${title}`)}
                onPointerEnter={e => { if (e.buttons || (menu && !menu.hover)) return; window.clearTimeout(hoverTimer.current); hoverTimer.current = window.setTimeout(() => openMenu(p.id, true), 250); }}
                onPointerLeave={() => { if (!menu) window.clearTimeout(hoverTimer.current); }}
                onKeyDown={e => { if (e.key === "ArrowDown") { e.preventDefault(); openMenu(p.id); } }}
                onClick={(e) => onLightClick(e, () => openAlone(p.id, p.content))}><Maximize2 aria-hidden /></button>
            </span>
            {tab && <PaneDragLabel tab={tab} />}
          </div>
          {(menu?.paneId === p.id || folding === p.id) && (
            <CanvasTilingDrawer
              paneId={p.id}
              closing={menu?.paneId !== p.id}
              paneCount={all.length}
              menuZoomed={menuZoomed}
              quarters={quarters}
              layout={layout}
              pin={pin}
              tile={tile}
              arrange={arrange}
              restore={restore}
              remember={remember}
              update={update}
              closeMenu={closeMenu}
            />
          )}
        </div>}
      </div>;
    })}
    {!layout.zoomedPaneId && dividers.map((d, dividerIndex) => { const key = `${d.splitId}:${d.index}`; const live = activeDivider?.key === key ? activeDivider : null; return <div key={key} className={styles.divider} data-canvas-divider={key} data-active={!!live || undefined} role="separator" aria-orientation={d.dir === "row" ? "vertical" : "horizontal"} aria-valuenow={Math.round(d.sizes[d.index]*100)} tabIndex={0}
      style={cssGeometry.dividers[dividerIndex]}
      onDoubleClick={() => { captureCanvasTransition({}, { noGhosts: true }); remember(); update({ ...layout,root:mapNode(layout.root,d.splitId,n => n.kind === "split" ? { ...n,sizes:n.sizes.map((s,i) => i===d.index || i===d.index+1 ? (n.sizes[d.index]+n.sizes[d.index+1])/2 : s) } : n) }); }}
      onKeyDown={e => { if (!["ArrowLeft","ArrowRight","ArrowUp","ArrowDown"].includes(e.key)) return; e.preventDefault(); update({ ...layout,root:resizeSplit(layout.root,d.splitId,d.index,e.key==="ArrowLeft"||e.key==="ArrowUp"?-.02:.02,spanOf(d)) }); }}
      onPointerDown={e => {
        if(e.button!==0) return; e.preventDefault(); const start=d.dir==="row"?e.clientX:e.clientY, span=spanOf(d);
        const dividerEl = e.currentTarget;
        const pointerId = e.pointerId;
        // Capture pointer on the divider so stationary double-clicks still hit
        // the divider while the full-screen drag shield covers adjacent iframes.
        try { dividerEl.setPointerCapture?.(pointerId); } catch { /* synthetic or unsupported */ }
        activeDragEndRef.current?.();
        const releaseShield = acquireDragShield(d.dir === "row" ? "col-resize" : "row-resize");
        dragShieldReleaseRef.current?.();
        dragShieldReleaseRef.current = releaseShield;
        const canvasRootEl = dividerEl.closest<HTMLElement>("[data-canvas-root]");
        // Snapshot DOM handles once at drag start so every drag frame updates
        // pane/divider CSS calc() lengths directly on the DOM with zero Zustand
        // mutations and zero AppShell/CanvasControls/CenterTabStrip re-renders.
        const paneOverlays = new Map<string, HTMLElement>();
        // Multiple elements can share one `data-center-tab-id` (e.g. a split
        // peer tab in DAG view renders both `.center-pane-chat` and the
        // underlying `PeerSessionPane` wrapper), so track every matching node.
        const contentPanes = new Map<string, HTMLElement[]>();
        const dividerNodes: HTMLElement[] = [];
        if (canvasRootEl) {
          for (const el of canvasRootEl.querySelectorAll<HTMLElement>("[data-canvas-pane]")) {
            const paneId = el.dataset.canvasPane;
            if (paneId) paneOverlays.set(paneId, el);
          }
          for (const el of canvasRootEl.querySelectorAll<HTMLElement>(":scope > [data-center-tab-id], :scope > [data-file-pane-id], :scope > * > [data-file-pane-id]")) {
            const tabId = el.dataset.centerTabId || el.dataset.filePaneId;
            if (!tabId) continue;
            const list = contentPanes.get(tabId);
            if (list) list.push(el);
            else contentPanes.set(tabId, [el]);
          }
          dividerNodes.push(...canvasRootEl.querySelectorAll<HTMLElement>("[data-canvas-divider]"));
        }
        const initialBody = useCenterBodySize.getState();
        let lastSmallPanes = smallCanvasPanes(layout.root, initialBody.width, initialBody.height);
        const applyBox = (el: HTMLElement | undefined, rect: { left: string; top: string; width: string; height: string } | undefined) => {
          if (el && rect) Object.assign(el.style, rect);
        };
        const syncDividerAria = (nextRoot: LayoutNode) => {
          const findSplit = (n: LayoutNode): Extract<LayoutNode, { kind: "split" }> | null =>
            n.kind === "pane" ? null : n.id === d.splitId ? n : n.children.reduce<Extract<LayoutNode, { kind: "split" }> | null>((f, c) => f ?? findSplit(c), null);
          const splitNode = findSplit(nextRoot);
          if (splitNode) dividerEl.setAttribute("aria-valuenow", String(Math.round(splitNode.sizes[d.index] * 100)));
        };
        const paintLiveGeometry = (nextRoot: LayoutNode) => {
          if (!canvasRootEl || !paneOverlays.size) {
            useCenterTabs.getState().previewCanvas(targetId, nextRoot);
            return;
          }
          const body = useCenterBodySize.getState();
          const nextSmall = smallCanvasPanes(nextRoot, body.width, body.height);
          if (nextSmall !== lastSmallPanes) {
            lastSmallPanes = nextSmall;
            useCenterTabs.getState().previewCanvas(targetId, nextRoot);
            return;
          }
          const nextLeaves = leaves(nextRoot);
          const inset = nextLeaves.length > 1 ? 1 : 0;
          const overlayGeom = canvasCssGeometry(nextRoot, 0);
          const contentGeom = inset ? canvasCssGeometry(nextRoot, inset) : overlayGeom;
          for (const leaf of nextLeaves) {
            applyBox(paneOverlays.get(leaf.id), overlayGeom.panes.get(leaf.id));
            if (leaf.content) {
              const targetBox = contentGeom.panes.get(leaf.id);
              for (const node of contentPanes.get(leaf.content) ?? []) applyBox(node, targetBox);
            }
          }
          for (let i = 0; i < overlayGeom.dividers.length; i++) {
            applyBox(dividerNodes[i], overlayGeom.dividers[i]);
          }
        };
        // Sizes paint once per frame directly onto pane/divider inline styles;
        // release commits once to Zustand while drag-gating is still active,
        // then releases motion observers on the next animation frame so
        // pointerup never triggers a synchronous forced-layout settle cliff.
        let moved = false, frame = 0, latest: LayoutNode | null = null, snap: number | null = null, done = false;
        setActiveDivider({ key, snap: null });
        const cancelDrag = () => {
          if (dragReleaseFrame.current) {
            cancelAnimationFrame(dragReleaseFrame.current);
            dragReleaseFrame.current = 0;
          }
          end();
        };
        const move=(event:PointerEvent) => {
          if (event.buttons === 0) { end(); return; }
          if (!moved) {
            moved = true;
            if (dragReleaseFrame.current) {
              cancelAnimationFrame(dragReleaseFrame.current);
              dragReleaseFrame.current = 0;
            }
            remember();
            setCanvasDragging(true, { cancel: cancelDrag, release: end });
          }
          const snapped = snapResize(d.sizes, d.index, ((d.dir==="row"?event.clientX:event.clientY)-start)/Math.max(1,span), span);
          latest = resizeSplit(layout.root,d.splitId,d.index,snapped.delta,span);
          if (snapped.snap !== snap) { snap = snapped.snap; setActiveDivider({ key, snap }); }
          if (!frame) frame = requestAnimationFrame(() => { frame = 0; if (latest && !done) paintLiveGeometry(latest); });
        };
        const end=() => {
          if (done) return; done = true;
          for (const [ev, fn] of dragEvents) window.removeEventListener(ev, fn as EventListener);
          dividerEl.removeEventListener("lostpointercapture", end);
          try { if (dividerEl.hasPointerCapture?.(pointerId)) dividerEl.releasePointerCapture?.(pointerId); } catch { /* noop */ }
          releaseShield();
          if (dragShieldReleaseRef.current === releaseShield) dragShieldReleaseRef.current = null;
          if (activeDragEndRef.current === end) activeDragEndRef.current = null;
          cancelAnimationFrame(frame);
          if (latest) {
            paintLiveGeometry(latest);
            syncDividerAria(latest);
          }
          setActiveDivider(null);
          if (latest) update({ ...layout, root: latest });
          if (moved) {
            if (typeof requestAnimationFrame === "function") {
              dragReleaseFrame.current = requestAnimationFrame(() => {
                dragReleaseFrame.current = 0;
                setCanvasDragging(false);
              });
            } else {
              setCanvasDragging(false);
            }
          }
        };
        const dragEvents = [["pointermove", move], ["pointerup", end], ["pointercancel", end], ["blur", end]] as const;
        activeDragEndRef.current = end;
        for (const [ev, fn] of dragEvents) window.addEventListener(ev, fn as EventListener);
        dividerEl.addEventListener("lostpointercapture", end);
      }}>{live?.snap != null && <span className={styles.snap}>{SNAP_LABEL(live.snap)}</span>}</div>; })}
  </>;
}
