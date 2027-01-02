/** Animated canvas changes, the way macOS moves windows: a pane that stays
 *  slides and resizes from where it was, a pane that leaves fades under the
 *  panes that take its place, and a pane that arrives fades in.
 *
 *  A pane closed out of a split folds away toward the side it stood on
 *  while the panes beside it grow into its room, the edge between them
 *  moving as one. The layout itself changes in the click's frame, so the
 *  animation never holds the close.
 *
 *  A caller captures the canvas just before it changes the layout; the app
 *  shell plays the capture in the layout effect of the commit that changed
 *  it, before that frame paints. Panes are matched by tab id, so a tab that
 *  moves between the split's peer pane and the lone chat shell still
 *  animates. Geometry runs through the Web Animations API, which never
 *  touches the panes' inline calc() geometry: when an animation ends the
 *  pane is simply back on its own style. */
import { prefersReducedMotion } from "../../reduced-motion";
import { setCanvasAnimating } from "./canvas-motion";

/** The side of the canvas a pane docked by a drop comes in from. */
export type CanvasEnter = "left" | "right" | "top" | "bottom";

const MOVE_MS = 300;
const EASE = "cubic-bezier(.2, .8, .2, 1)";
/** A capture the layout never followed is dropped rather than played on
 *  some later change. */
const STALE_MS = 1500;

type Ghost = { tabId: string; node: HTMLElement; rect: DOMRect; radius: string; scroll: [number, number, number][] };
/** A zoom already under way elsewhere (the overview's card growing over
 *  the canvas) that the canvas takes over: the same curve out of `from`,
 *  on the same clock. `startTime` is the card animation's own (on the
 *  document timeline; the compositor that plays it sets it, so it holds
 *  even when the main thread saw the card late), null if not started. */
export type CanvasZoom = { from: DOMRect; startTime: number | null; duration: number; easing: string };
type Capture = { at: number; root: HTMLElement; rects: Map<string, DOMRect>; radii: Map<string, string>; ghosts: Ghost[]; enters: Record<string, CanvasEnter>; zoom?: CanvasZoom; fold?: boolean; wasSplit?: boolean };
/** Where a pane stands in the canvas, in the canvas's own frame. */
export type CanvasFrame = { left: number; top: number; width: number; height: number };

let pending: Capture | null = null;
let settleTimer: ReturnType<typeof setTimeout> | undefined;
let activeCleanup: (() => void) | null = null;

function reducedMotion(): boolean {
  return prefersReducedMotion();
}

function canvasRoot(): HTMLElement | null {
  return document.querySelector<HTMLElement>("[data-canvas-root]");
}

function paneRadius(el: HTMLElement, style: CSSStyleDeclaration): string {
  const raw = style.borderRadius || el.style?.borderRadius || "";
  return raw && raw !== "0px" ? raw : "";
}

/** The panes on screen, by tab id: the chat shell, peer and page panes,
 *  and file panes, along with their measured viewport rects in one pass. */
function paneElements(root: HTMLElement): Map<string, { el: HTMLElement; rect: DOMRect; radius: string }> {
  const out = new Map<string, { el: HTMLElement; rect: DOMRect; radius: string }>();
  // A file pane sits one level down, in its document's display:contents wrapper.
  for (const el of root.querySelectorAll<HTMLElement>(":scope > [data-center-tab-id], :scope > [data-file-pane-id], :scope > * > [data-file-pane-id]")) {
    const id = el.dataset.centerTabId || el.dataset.filePaneId;
    if (!id || out.has(id)) continue;
    const style = getComputedStyle(el);
    if (style.display === "none") continue;
    const rect = el.getBoundingClientRect();
    if (rect.width > 0 && rect.height > 0) out.set(id, { el, rect, radius: paneRadius(el, style) });
  }
  return out;
}

const SCROLL_SEL = "div,main,section,aside,pre,ul,ol,textarea";
const STRIP_SEL = "[id],[data-center-tab-id],[data-file-pane-id],[data-canvas-pane]";

function isFlowChild(child: HTMLElement): boolean {
  if (!(child.offsetHeight > 0)) return false;
  if (child.classList?.contains("msg-rail-anchor")) return false;
  if (child.classList?.contains("msg-slot") || child.classList?.contains("message")) return true;
  const pos = getComputedStyle(child).position;
  return pos !== "sticky" && pos !== "absolute" && pos !== "fixed";
}

function clonePane(el: HTMLElement): { node: HTMLElement; pruned: boolean } {
  const msg = el.querySelector<HTMLElement>(".chat-messages"), area = msg?.closest<HTMLElement>(".chat-area");
  if (!msg || !area) return { node: el.cloneNode(true) as HTMLElement, pruned: false };
  // Main chat portals message rows into `#messages-mount` (`display: contents`)
  // inside `#chatMessages`; peer panes mount rows directly under `.chat-messages`.
  // Filter out zero-height markers and sticky overlays (e.g. `.msg-rail-anchor`,
  // whose sticky `offsetTop` tracks live `scrollTop` and would otherwise corrupt
  // `baseTop` / `h0` with a huge blank spacer).
  const mount = msg.querySelector<HTMLElement>(":scope > #messages-mount");
  const list = mount && mount.children.length > msg.children.length ? mount : msg;
  const kids = (Array.from(list.children) as HTMLElement[]).filter(isFlowChild);
  if (kids.length <= 16) return { node: el.cloneNode(true) as HTMLElement, pruned: false };
  const top = area.scrollTop - 200, bot = top + (area.clientHeight || 800) + 400;
  let a = -1, b = -1;
  for (let i = 0; i < kids.length; i++) if (kids[i].offsetTop + kids[i].offsetHeight >= top && kids[i].offsetTop <= bot) { if (a < 0) a = i; b = i; }
  if (a < 0 || (!a && b === kids.length - 1)) return { node: el.cloneNode(true) as HTMLElement, pruned: false };
  const path = new Set<Node>([el]);
  for (let n: Node | null = list; n && n !== el; n = n.parentNode) path.add(n);
  const pad = (h: number) => { const d = document.createElement("div"); d.style.cssText = `height:${h}px;flex:none`; return d; };
  const copy = (n: Node): Node => {
    if (n === list) {
      const box = n.cloneNode(false) as HTMLElement;
      const baseTop = kids[0].offsetTop;
      const lastEnd = kids[kids.length - 1].offsetTop + kids[kids.length - 1].offsetHeight;
      const h0 = Math.max(0, kids[a].offsetTop - baseTop);
      const h1 = Math.max(0, lastEnd - (kids[b].offsetTop + kids[b].offsetHeight));
      if (h0 > 0) box.append(pad(h0));
      for (let i = a; i <= b; i++) box.append(kids[i].cloneNode(true));
      if (h1 > 0) box.append(pad(h1));
      return box;
    }
    if (!path.has(n)) return n.cloneNode(true);
    const out = n.cloneNode(false);
    n.childNodes.forEach(c => out.appendChild(copy(c)));
    return out;
  };
  return { node: copy(el) as HTMLElement, pruned: true };
}

/** A still copy of a pane: no ids or pane markers (nothing may find it as
 *  the real thing), inert, and scrolled where the pane was. */
function ghostOf(el: HTMLElement): { node: HTMLElement; scroll: [number, number, number][] } {
  const { node, pruned } = clonePane(el), scroll: [number, number, number][] = [];
  if (el.hasAttribute("data-canvas-pane")) {
    // Strip the hovered traffic-light handle from empty-pane card ghosts so
    // window buttons never linger frozen while the empty card folds away.
    const handle = node.querySelector('[role="group"]')?.parentElement;
    if (handle && handle !== node) handle.remove();
  }
  const fs = el.querySelectorAll<HTMLElement>(SCROLL_SEL), ts = node.querySelectorAll<HTMLElement>(SCROLL_SEL);
  if (!pruned && fs.length === ts.length) fs.forEach((s, i) => { if (s.scrollTop || s.scrollLeft) scroll.push([i, s.scrollTop, s.scrollLeft]); });
  else {
    const src = el.querySelector<HTMLElement>(".chat-area"), idx = src && (src.scrollTop || src.scrollLeft) ? Array.from(ts).findIndex(c => c.classList?.contains("chat-area")) : -1;
    if (idx >= 0 && src) scroll.push([idx, src.scrollTop, src.scrollLeft]);
  }
  const fc = el.querySelectorAll<HTMLCanvasElement>("canvas"), tc = node.querySelectorAll<HTMLCanvasElement>("canvas");
  if (fc.length && fc.length === tc.length) fc.forEach((s, i) => { if (s.width && s.height) try { tc[i].getContext("2d")?.drawImage(s, 0, 0); } catch { /* tainted */ } });
  for (const item of [node, ...node.querySelectorAll<HTMLElement>(STRIP_SEL)]) {
    item.removeAttribute("id"); item.removeAttribute("data-center-tab-id"); item.removeAttribute("data-file-pane-id"); item.removeAttribute("data-canvas-pane");
  }
  node.setAttribute("data-canvas-ghost", ""); node.setAttribute("aria-hidden", "true"); node.inert = true;
  return { node, scroll };
}

function restoreScroll(node: HTMLElement, scroll: readonly [number, number, number][]): void {
  if (!scroll.length) return;
  const all = node.querySelectorAll<HTMLElement>(SCROLL_SEL);
  for (const [index, top, left] of scroll) {
    const item = all[index];
    if (item) { item.scrollTop = top; item.scrollLeft = left; }
  }
}

function escapeAttr(value: string): string {
  return typeof CSS !== "undefined" && typeof CSS.escape === "function"
    ? CSS.escape(value)
    : value.replace(/["\\]/g, "\\$&");
}

function roundedClip(clip: string, radius: string): string {
  return radius ? clip.replace(/\)$/, ` round ${radius})`) : clip;
}

/** Record the canvas before a layout change. `enters` names tabs that
 *  arrive from a side of the canvas; a tab that leaves fades under the
 *  panes that take its place. `closing` names the tabs whose panes are
 *  closing: they fold away as the others grow into their room, and only
 *  they are copied, so closing beside a long chat costs nothing. `staying`
 *  names tabs known to remain on screen (never copied), and `noGhosts` skips
 *  ghost cloning altogether (also inferred when docking `enters` with no
 *  `closing` panes). A closing document pane that stays mounted (`held`)
 *  folds itself and needs no copy. */
export function captureCanvasTransition(
  enters: Record<string, CanvasEnter> = {},
  options: { closing?: readonly string[]; held?: readonly string[]; staying?: readonly string[]; noGhosts?: boolean } = {},
): void {
  if (typeof document === "undefined" || reducedMotion()) return;
  const root = canvasRoot();
  if (!root) return;
  const rects = new Map<string, DOMRect>();
  const radii = new Map<string, string>();
  const ghosts: Ghost[] = [];
  const skipAllGhosts = Boolean(options.noGhosts) || (Object.keys(enters).length > 0 && !options.closing);
  const staying = options.staying?.length ? new Set(options.staying) : null;
  const measured = paneElements(root);
  for (const [id, { el, rect, radius }] of measured) {
    rects.set(id, rect);
    if (radius) radii.set(id, radius);
    if (skipAllGhosts) continue;
    if (options.closing && !options.closing.includes(id)) continue;
    if (staying?.has(id)) continue;
    const { node, scroll } = options.held?.includes(id) ? { node: document.createElement("div"), scroll: [] } : ghostOf(el);
    ghosts.push({ tabId: id, node, rect, radius, scroll });
  }
  // Empty split panes have no tab content (`data-canvas-content` is absent),
  // so ghost their `.pane` card directly when `closing` names their pane id.
  if (!skipAllGhosts && options.closing?.length) {
    for (const id of options.closing) {
      if (measured.has(id)) continue;
      const emptyPane = root.querySelector<HTMLElement>(`:scope > [data-canvas-pane="${escapeAttr(id)}"]:not([data-canvas-content])`);
      if (!emptyPane) continue;
      const style = getComputedStyle(emptyPane);
      if (style.display === "none") continue;
      const rect = emptyPane.getBoundingClientRect();
      if (rect.width <= 0 || rect.height <= 0) continue;
      const radius = paneRadius(emptyPane, style);
      const { node, scroll } = ghostOf(emptyPane);
      ghosts.push({ tabId: id, node, rect, radius, scroll });
    }
  }
  if (!rects.size && !ghosts.length) return;
  const wasSplit = Boolean(root.closest(".center-col")?.hasAttribute("data-split"));
  begin(root, rects, radii, ghosts, enters, undefined, Boolean(options.closing), wasSplit);
}

/** Where the pane of `tabId` stands now, or null when it is not on screen
 *  or nothing would animate. */
export function canvasPaneFrame(tabId: string): CanvasFrame | null {
  if (typeof document === "undefined" || reducedMotion()) return null;
  const root = canvasRoot();
  const hit = root && paneElements(root).get(tabId);
  if (!root || !hit) return null;
  const { rect } = hit, origin = root.getBoundingClientRect();
  return { left: rect.left - origin.left, top: rect.top - origin.top, width: rect.width, height: rect.height };
}

/** Record a layout change seen from somewhere other than the live canvas:
 *  `rects` says where each staying pane starts, in the canvas's own
 *  unscaled frame, and the panes named in `enters` slide in from that
 *  side as the others make room, the edge between them moving as one.
 *  With `zoom`, the whole canvas meanwhile grows out of the overview card
 *  it replaces. Nothing leaves: whatever the canvas showed before is
 *  covered. */
export function captureCanvasLanding(rects: Map<string, DOMRect>, enters: Record<string, CanvasEnter>, zoom?: CanvasZoom): void {
  if (typeof document === "undefined" || reducedMotion()) return;
  const root = canvasRoot();
  if (root && rects.size) begin(root, rects, new Map(), [], enters, zoom);
}

function begin(root: HTMLElement, rects: Map<string, DOMRect>, radii: Map<string, string>, ghosts: Ghost[], enters: Record<string, CanvasEnter>, zoom?: CanvasZoom, fold?: boolean, wasSplit?: boolean): void {
  pending = { at: performance.now(), root, rects, radii, ghosts, enters, zoom, fold, wasSplit };
  // Web panes start freezing to a snapshot now, so the native views are
  // still by the time the panes move.
  setCanvasAnimating(true);
  clearTimeout(settleTimer);
  settleTimer = setTimeout(() => {
    if (pending && performance.now() - pending.at >= STALE_MS) pending = null;
    if (!pending) setCanvasAnimating(false);
  }, STALE_MS);
}

function moved(a: DOMRect, b: DOMRect): boolean {
  return Math.abs(a.left - b.left) > 0.5 || Math.abs(a.top - b.top) > 0.5
    || Math.abs(a.width - b.width) > 0.5 || Math.abs(a.height - b.height) > 0.5;
}

function overlap(a: DOMRect, b: DOMRect): number {
  return Math.max(0, Math.min(a.right, b.right) - Math.max(a.left, b.left))
    * Math.max(0, Math.min(a.bottom, b.bottom) - Math.max(a.top, b.top));
}

/** What is left of a closing pane at the end of its fold: it folds toward
 *  the side away from the pane that grows into its room, so the edge the
 *  two share moves as one. Null when no pane takes its room. */
export function foldClip(rect: DOMRect, moves: readonly { from: DOMRect; to: DOMRect }[]): string | null {
  let taker: { from: DOMRect; to: DOMRect } | null = null, gain = 0;
  for (const move of moves) {
    const won = overlap(move.to, rect) - overlap(move.from, rect);
    if (won > gain) { gain = won; taker = move; }
  }
  if (!taker) return null;
  const { from, to } = taker;
  if (to.width - from.width >= to.height - from.height)
    return from.left + from.width / 2 <= rect.left + rect.width / 2 ? "inset(0 0 0 100%)" : "inset(0 100% 0 0)";
  return from.top + from.height / 2 <= rect.top + rect.height / 2 ? "inset(100% 0 0 0)" : "inset(0 0 100% 0)";
}

function place(node: HTMLElement, rect: DOMRect, origin: DOMRect): void {
  Object.assign(node.style, {
    position: "absolute",
    left: `${rect.left - origin.left}px`,
    top: `${rect.top - origin.top}px`,
    width: `${rect.width}px`,
    height: `${rect.height}px`,
    margin: "0",
    zIndex: "0",
    pointerEvents: "none",
    transformOrigin: "0 0",
  });
}

/** Play the capture if this commit carried out its layout change. Called
 *  from the app shell's layout effect, so the first frame already shows
 *  the panes at their old places. */
export function playCanvasTransition(): void {
  const capture = pending;
  if (!capture) return;
  if (performance.now() - capture.at > STALE_MS || document.documentElement.hasAttribute("data-canvas-dragging")) {
    pending = null;
    return;
  }
  const root = capture.root.isConnected ? capture.root : canvasRoot();
  if (!root) { pending = null; return; }
  // Clear any interrupted transition's stale attributes, z-index overrides,
  // and transient ghosts before measuring the new layout.
  activeCleanup?.();
  const now = paneElements(root);
  const moves: { id: string; el: HTMLElement; from: DOMRect; to: DOMRect }[] = [];
  const arrivals: HTMLElement[] = [];
  const entries: { el: HTMLElement; side: CanvasEnter; rect: DOMRect }[] = [];
  let changed = false;
  for (const [id, { el, rect: to }] of now) {
    const from = capture.rects.get(id);
    const side = capture.enters[id];
    if (!from && side) { entries.push({ el, side, rect: to }); changed = true; continue; }
    if (!from) { arrivals.push(el); changed = true; continue; }
    if (moved(from, to)) { moves.push({ id, el, from, to }); changed = true; }
  }
  const leaving = capture.ghosts.filter(ghost => !now.has(ghost.tabId));
  if (!changed && !leaving.length) return;
  pending = null;

  const origin = root.getBoundingClientRect();
  const card = root.closest<HTMLElement>(".center-col");
  const leavingSplit = Boolean(capture.wasSplit && card && !card.hasAttribute("data-split"));
  const targetCardRadius = leavingSplit && card ? paneRadius(card, getComputedStyle(card)) : "";
  root.setAttribute("data-canvas-animating", "");
  if (leavingSplit && card) card.setAttribute("data-canvas-leaving-split", "");

  // Prepare ALL leaving ghosts/held panes and survivor z-ordering BEFORE
  // creating any WAAPI animations so `moves` and `leaving` start on the exact
  // same frame with zero DOM-insert lag between them.
  const preparedLeaving: { ghost: Ghost; held: HTMLElement | null; clip: string | null }[] = [];
  const mountedGhosts: HTMLElement[] = [];
  const restoredZ: [HTMLElement, string][] = [];
  for (const ghost of leaving) {
    const clip = capture.fold ? foldClip(ghost.rect, moves) : null;
    // A document's pane stays mounted while its editor saves, placed where
    // it stood: the pane itself folds, not a copy of it. Re-place against the
    // post-commit `origin` so 2->1 split dissolution never shifts it +8px/+8px
    // and keep `zIndex: 0` below expanding panes.
    const held = root.querySelector<HTMLElement>(`[data-file-pane-leaving="${escapeAttr(ghost.tabId)}"]`);
    if (held) {
      const prevHeldZ = held.style.zIndex;
      Object.assign(held.style, {
        left: `${ghost.rect.left - origin.left}px`,
        top: `${ghost.rect.top - origin.top}px`,
        width: `${ghost.rect.width}px`,
        height: `${ghost.rect.height}px`,
        zIndex: "0",
        pointerEvents: "none",
      });
      restoredZ.push([held, prevHeldZ]);
    } else {
      place(ghost.node, ghost.rect, origin);
      root.prepend(ghost.node);
      restoreScroll(ghost.node, ghost.scroll);
      mountedGhosts.push(ghost.node);
    }
    preparedLeaving.push({ ghost, held, clip });
  }
  if (leaving.length || leavingSplit) {
    const elevate = (el: HTMLElement) => {
      const prevZ = el.style.zIndex;
      const numZ = Number(prevZ);
      if (!prevZ || !Number.isFinite(numZ) || numZ < 1) {
        el.style.zIndex = "1";
        restoredZ.push([el, prevZ]);
      }
    };
    for (const { el } of moves) elevate(el);
    for (const { el } of entries) elevate(el);
    for (const el of arrivals) elevate(el);
  }

  const animations: Animation[] = [];
  for (const { id, el, from, to } of moves) {
    // Geometry, not a scaled snapshot: text re-wraps as the pane grows, and
    // chats re-wrap only the rows in view while the width is moving.
    const fromFrame: Keyframe = {
      left: `${from.left - origin.left}px`,
      top: `${from.top - origin.top}px`,
      width: `${from.width}px`,
      height: `${from.height}px`,
    };
    const toFrame: Keyframe = {
      left: `${to.left - origin.left}px`,
      top: `${to.top - origin.top}px`,
      width: `${to.width}px`,
      height: `${to.height}px`,
    };
    if (leavingSplit) {
      const fromRadius = capture.radii.get(id);
      if (fromRadius && targetCardRadius) {
        fromFrame.borderRadius = fromRadius;
        toFrame.borderRadius = targetCardRadius;
      }
    }
    animations.push(el.animate([fromFrame, toFrame], { duration: MOVE_MS, easing: EASE }));
  }
  for (const { el, side, rect } of entries) {
    // Laid out at its final size from the start, so nothing in it re-wraps:
    // it slides in from the canvas edge, clipped there, while the panes
    // beside it give up the room. Same timing as theirs, so the edge
    // between them stays one edge.
    const { width, height } = rect;
    const [shift, clip] = side === "right" ? [`translateX(${width}px)`, `inset(0 ${width}px 0 0)`]
      : side === "left" ? [`translateX(${-width}px)`, `inset(0 0 0 ${width}px)`]
      : side === "bottom" ? [`translateY(${height}px)`, `inset(0 0 ${height}px 0)`]
      : [`translateY(${-height}px)`, `inset(${height}px 0 0 0)`];
    animations.push(el.animate([
      { transform: shift, clipPath: clip },
      { transform: "none", clipPath: "inset(0 0 0 0)" },
    ], { duration: MOVE_MS, easing: EASE }));
  }
  for (const el of arrivals) {
    animations.push(el.animate([
      { opacity: 0, transform: "scale(.97)" },
      { opacity: 1, transform: "none" },
    ], { duration: MOVE_MS, easing: EASE }));
  }
  for (const { ghost, held, clip } of preparedLeaving) {
    const { node } = ghost;
    if (clip) {
      const target = held ?? node;
      const animation = target.animate([
        { clipPath: roundedClip("inset(0 0 0 0)", ghost.radius), opacity: 1 },
        { clipPath: roundedClip(clip, ghost.radius), opacity: 0.4 },
      ], { duration: MOVE_MS, easing: EASE, fill: "forwards" });
      animations.push(animation);
      void animation.finished.catch(() => undefined).then(() => {
        if (held) {
          // Out of sight first, then off the fold: the pane never shows whole again.
          window.dispatchEvent(new CustomEvent("op-file-pane-folded", { detail: { tabId: ghost.tabId } }));
          requestAnimationFrame(() => requestAnimationFrame(() => animation.cancel()));
        } else node.remove();
      });
      continue;
    }
    // A pane hidden behind a growing one (green, Fill, an arrangement with
    // fewer panes) stays under the panes that take its place as it fades.
    const animation = (held ?? node).animate([{ opacity: 1 }, { opacity: 0 }], { duration: MOVE_MS, easing: "ease-out", fill: "forwards" });
    animations.push(animation);
    void animation.finished.catch(() => undefined).then(() => { if (!held) node.remove(); });
  }
  // Last, once everything is measured unscaled: the canvas takes over the
  // card's zoom where it has got to.
  let zoomLeft = 0;
  if (capture.zoom) {
    const { from, startTime, duration, easing } = capture.zoom;
    const now = Number(document.timeline.currentTime ?? performance.now());
    zoomLeft = Math.max(0, duration - (startTime === null ? 0 : now - startTime));
    if (zoomLeft > 0 && origin.width > 0) {
      // On the card around the canvas, which it repaints (styles/base/layout.css).
      const host = card ?? root;
      host.setAttribute("data-canvas-landing", "");
      const zoom = root.animate([
        { transformOrigin: "0 0", transform: `translate(${from.left - origin.left}px, ${from.top - origin.top}px) scale(${from.width / origin.width})` },
        { transformOrigin: "0 0", transform: "none" },
      ], { duration, easing });
      if (startTime !== null) zoom.startTime = startTime;
      animations.push(zoom);
      void zoom.finished.catch(() => undefined).then(() => host.removeAttribute("data-canvas-landing"));
    }
  }
  let finished = false;
  const finish = (interrupted: boolean) => {
    if (finished) return;
    finished = true;
    if (activeCleanup === cleanup) activeCleanup = null;
    clearTimeout(settleTimer);
    root.removeAttribute("data-canvas-animating");
    if (leavingSplit && card) card.removeAttribute("data-canvas-leaving-split");
    for (const [el, prevZ] of restoredZ) {
      if (!el.isConnected) continue;
      // Only restore if we still own the override (avoid clobbering React's
      // HIDDEN_FILE_PANE `zIndex: -1` after a held file pane hides).
      if (el.style.zIndex === "1" || (el.style.zIndex === "0" && el.hasAttribute("data-file-pane-leaving"))) {
        el.style.zIndex = prevZ;
      }
    }
    if (interrupted) {
      for (const anim of animations) {
        try { anim.cancel(); } catch { /* noop */ }
      }
      for (const node of mountedGhosts) {
        if (node.isConnected) node.remove();
      }
      return;
    }
    if (typeof requestAnimationFrame === "function") {
      requestAnimationFrame(() => { if (!pending) setCanvasAnimating(false); });
    } else {
      setCanvasAnimating(false);
    }
  };
  const cleanup = () => finish(true);
  activeCleanup = cleanup;
  const fallbackMs = animations.length > 0 ? Math.max(MOVE_MS, zoomLeft) + 1500 : Math.max(MOVE_MS, zoomLeft) + 20;
  clearTimeout(settleTimer);
  settleTimer = setTimeout(() => finish(false), fallbackMs);
  if (animations.length > 0) {
    void Promise.all(animations.map(a => a.finished.catch(() => undefined))).then(() => finish(false));
  }
}
