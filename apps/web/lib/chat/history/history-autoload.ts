import type { HistoryDirection } from '@/lib/chat/transcript/model/history-window';
import type { HistoryState } from './session-history';
import { afterNextPaint } from '../../nav/after-paint.ts';
import { isHiddenBox } from '../../runtime-bridge/dom/scrollbar.ts';
import { onViewportMotionSettle, viewportMoving } from '../../tabs/canvas/rail-motion.ts';

/** Prefetch only around the visible transcript's edges. */
export function startHistoryAutoload(
  area: HTMLElement,
  source: {
    read: () => HistoryState | undefined;
    subscribe: (changed: () => void) => () => void;
    load: (direction: HistoryDirection) => Promise<unknown>;
  },
): () => void {
  let stopped = false;
  let busy = false;
  let cancelCheck: (() => void) | null = null;
  let timer: ReturnType<typeof setTimeout> | undefined;
  let failures = 0;
  let generation: number | undefined;
  const init = source.read();
  const hasEdge = !!(init?.before || init?.after);
  let lastTop: number | null = hasEdge && !isHiddenBox(area) ? area.scrollTop : null;
  let lastHeight: number | null = hasEdge && !isHiddenBox(area) ? area.scrollHeight : null;
  let lastTime = performance.now();
  let velocity = 0;
  let latency = 750;
  let dirtyWhileMoving = false;

  const resetRetry = () => { failures = 0; clearTimeout(timer); timer = undefined; };
  const clearPendingCheck = () => {
    if (cancelCheck) {
      cancelCheck();
      cancelCheck = null;
    }
  };
  const schedule = () => {
    if (stopped) return;
    if (viewportMoving()) { dirtyWhileMoving = true; return; }
    // Run post-paint (afterNextPaint) so layout reads never collide with
    // pre-paint style mutations (e.g. `data-width-settling` clearing after
    // rail/canvas motion or virtualized row mounts).
    if (!cancelCheck) cancelCheck = afterNextPaint(check);
  };
  const check = () => {
    cancelCheck = null;
    if (stopped) return;
    if (viewportMoving()) { dirtyWhileMoving = true; return; }
    const page = source.read();
    if (page?.generation !== generation) { generation = page?.generation; resetRetry(); }
    if (!page || page.loading || (!page.before && !page.after)) return;
    if (isHiddenBox(area) || document.visibilityState === 'hidden') return;
    const clientH = area.clientHeight;
    if (clientH <= 0) return;
    const top = area.scrollTop, height = area.scrollHeight, now = performance.now();
    if (lastTop === null || lastHeight === null || height !== lastHeight) velocity = 0;
    else velocity = top !== lastTop ? (top - lastTop) / Math.max(16, now - lastTime) : velocity * 0.5;
    lastTop = top; lastHeight = height; lastTime = now;
    const reach = (v: number) => Math.min(12_000, Math.max(1600, clientH * 2, Math.max(0, v) * latency * 1.5));
    const bottom = height - clientH - top;
    const older = !!page.before && top <= reach(-velocity);
    const newer = !!page.after && bottom <= reach(velocity);
    const direction: HistoryDirection | null = older && (!newer || velocity < 0 || top <= bottom) ? 'older' : newer ? 'newer' : null;
    if (busy || timer !== undefined || !direction) return;
    busy = true;
    const started = performance.now();
    void source.load(direction).catch(() => {}).finally(() => {
      busy = false;
      lastTop = isHiddenBox(area) ? null : area.scrollTop;
      lastTime = performance.now(); velocity = 0;
      latency = Math.min(5000, Math.max(250, (latency + lastTime - started) / 2));
      if (stopped) return;
      const next = source.read();
      if (next?.loading) { schedule(); return; }
      if (next?.generation === page.generation
          && (next.error || (direction === 'older' ? next.before === page.before : next.after === page.after))) {
        timer = setTimeout(() => { timer = undefined; schedule(); }, Math.min(30_000, 1000 * 2 ** Math.min(failures++, 5)));
      } else { failures = 0; schedule(); }
    });
  };
  const unsubscribe = source.subscribe(schedule);
  const resize = new ResizeObserver((entries) => {
    if (stopped) return;
    clearPendingCheck();
    const rect = entries?.[entries.length - 1]?.contentRect;
    if (typeof rect?.height === 'number' && rect.height <= 0) return;
    if (viewportMoving()) { dirtyWhileMoving = true; return; }
    check();
  });
  const onMotionEnd = () => {
    if (stopped || viewportMoving() || !dirtyWhileMoving) return;
    dirtyWhileMoving = false;
    clearPendingCheck();
    // onViewportMotionSettle fires via afterNextPaint once layout is clean,
    // avoiding pre-paint forced layout right after `data-width-settling` clears.
    check();
  };
  const offSettle = onViewportMotionSettle(onMotionEnd);
  resize.observe(area);
  area.addEventListener('scroll', schedule, { passive: true });
  document.addEventListener('visibilitychange', schedule);
  const recover = () => { if (document.visibilityState !== 'hidden') { resetRetry(); schedule(); } };
  const netEvents = ['online', 'op:browser-connection'] as const;
  for (const ev of netEvents) window.addEventListener(ev, recover);
  if (hasEdge) schedule();
  return () => {
    stopped = true; offSettle(); unsubscribe(); resize.disconnect();
    area.removeEventListener('scroll', schedule);
    document.removeEventListener('visibilitychange', schedule);
    for (const ev of netEvents) window.removeEventListener(ev, recover);
    clearPendingCheck();
    clearTimeout(timer);
  };
}
