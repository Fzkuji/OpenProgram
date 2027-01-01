/** Whether a sidebar or panel is moving: a rail's shell (`.rail-shell`,
 *  components/layout/use-resizable-rail.ts) changes its width on a CSS
 *  transition or under an active drag/glide, and the centre column, its panes
 *  and everything in them resize with it on every frame of the move. Read from
 *  the transition's own events and the rail hook's drag/glide signal, so asking
 *  costs no style or layout read.
 *  Unlike canvas-motion.ts this changes nothing about how panes draw
 *  while it moves (native pages keep following); it is for work that can
 *  wait for the move to end, such as an editor measuring its text, keeping
 *  off-screen transcript rows skipped, or deferring tuck-band placement. */

const RAIL_SHELL = "rail-shell";
/** Width transitions running, per rail shell. A reversal cancels one and
 *  starts another, so the count, not a flag, says whether one runs. */
const running = new Map<Element, number>();
/** Frame-0 open/close transitions registered synchronously by useResizableRail
 *  before the browser dispatches `transitionrun`. */
const transitioning = new Set<unknown>();
/** Active pointer-drag / glide sizing tokens registered by useResizableRail. */
const sizing = new Set<unknown>();
const listeners = new Set<() => void>();
const sizingListeners = new Set<() => void>();
let installed = false;

function railOf(event: Event): Element | null {
  const target = event.target as Element | null;
  if ((event as TransitionEvent).propertyName !== "width") return null;
  return target?.classList?.contains(RAIL_SHELL) ? target : null;
}

/** A shell taken out of the document gets no end for its transition. */
function prune() {
  for (const shell of running.keys()) if (!shell.isConnected) running.delete(shell);
}

/** True while any rail is actively being pointer-dragged or gliding to rest. */
export function railsSizing(): boolean {
  return sizing.size > 0;
}

export function railsMoving(): boolean {
  install();
  prune();
  return running.size > 0 || sizing.size > 0 || transitioning.size > 0;
}

/** Register or release a Frame-0 rail open/close width transition so
 *  downstream observers (chat viewport settling, scrollbars, tab strip,
 *  composer controls) pause from the click's own frame rather than one frame
 *  late after `transitionrun`. */
export function setRailTransitioning(token: unknown, active: boolean): void {
  const beforeMoving = railsMoving();
  if (active) transitioning.add(token);
  else transitioning.delete(token);
  if (railsMoving() !== beforeMoving) listeners.forEach((listener) => listener());
}

/** Register or release an active rail pointer-drag / glide sizing session. */
export function setRailSizing(token: unknown, active: boolean): void {
  const beforeMoving = railsMoving();
  const beforeSizing = sizing.size > 0;
  if (active) sizing.add(token);
  else sizing.delete(token);
  const afterSizing = sizing.size > 0;
  if (afterSizing !== beforeSizing) sizingListeners.forEach((listener) => listener());
  if (railsMoving() !== beforeMoving) listeners.forEach((listener) => listener());
}

function update(shell: Element, delta: 1 | -1) {
  const before = railsMoving();
  const next = (running.get(shell) ?? 0) + delta;
  if (next > 0) running.set(shell, next);
  else running.delete(shell);
  if (railsMoving() !== before) listeners.forEach((listener) => listener());
}

const onRun = (event: Event) => { const shell = railOf(event); if (shell) update(shell, 1); };
const onStop = (event: Event) => { const shell = railOf(event); if (shell) update(shell, -1); };

function install() {
  if (installed || typeof document === "undefined" || typeof document.addEventListener !== "function") return;
  installed = true;
  document.addEventListener("transitionrun", onRun, true);
  document.addEventListener("transitionend", onStop, true);
  document.addEventListener("transitioncancel", onStop, true);
}

/** Called when a rail starts moving or the last moving one stops. */
export function onRailMotionChange(listener: () => void): () => void {
  install();
  listeners.add(listener);
  return () => { listeners.delete(listener); };
}

/** Called when pointer-drag / glide rail sizing starts or the last one stops. */
export function onRailSizingChange(listener: () => void): () => void {
  sizingListeners.add(listener);
  return () => { sizingListeners.delete(listener); };
}
