export type SessionReadStatus = 'loading' | 'ready' | 'error' | 'disconnected';
export type SessionRead = { action: 'load_session'; session_id: string; [key: string]: unknown };

/** One connection owns pending reads. Mutations invalidate reads, never retry commands. */
export function createSessionLoads(options: {
  send: (request: SessionRead) => void;
  status: (id: string, status: SessionReadStatus | null) => void;
  requestId: () => string;
  beforeRead?: (id: string) => Promise<void> | undefined;
}) {
  type Pending = { request: SessionRead; requestId?: string; timer: ReturnType<typeof setTimeout>; next?: SessionRead };
  const pending = new Map<string, Pending>();
  const seen = new Set<string>();
  let disposed = false;
  type Exclusive = { start: (signal: AbortSignal) => void; skip: () => void; newest: boolean };
  const running = new Map<string, { controller: AbortController; current: Exclusive; next?: Exclusive }>();
  function runExclusive(view: string, turn: Exclusive) {
    const controller = new AbortController();
    running.set(view, { controller, current: turn });
    turn.start(controller.signal);
  }
  function finishExclusive(view: string, turn: Exclusive) {
    // A cancelled reader can settle after the same view has been reopened.
    const active = running.get(view);
    if (active?.current !== turn) return;
    running.delete(view);
    if (active.next) runExclusive(view, active.next);
  }
  function stopPageReads(view: string) {
    const active = running.get(view);
    if (!active) return;
    running.delete(view);
    active.controller.abort();
    active.current.skip();
    active.next?.skip();
  }
  function cancelViewReads(view: string) {
    const whole = take(view);
    stopPageReads(view);
    if (whole) options.status(view, null);
  }
  function issue(entry: Pending, completed?: Promise<void>): boolean {
    const id = entry.request.session_id;
    // A settings write may finish after a cancellation or a fresh visit.
    if (disposed || pending.get(id) !== entry) return false;
    const wait = options.beforeRead?.(id);
    if (wait && wait !== completed) {
      void wait.then(() => issue(entry, wait), () => {
        if (pending.get(id) === entry) fail(id, 'error');
      });
      return true;
    }
    entry.requestId = options.requestId();
    try { options.send({ ...entry.request, request_id: entry.requestId }); }
    catch { fail(id, 'disconnected'); return false; }
    return true;
  }
  function request(payload: SessionRead, invalidate = false): boolean {
    if (disposed) return false;
    const id = payload.session_id;
    const active = pending.get(id);
    if (active) {
      if (invalidate) {
        if (active.requestId === undefined) active.request = payload;
        else active.next = payload;
      }
      return true;
    }
    seen.add(id);
    const entry: Pending = {
      request: payload,
      timer: setTimeout(() => fail(id, 'error'), 15_000),
    };
    pending.set(id, entry);
    options.status(id, 'loading');
    return issue(entry);
  }
  function take(id: string) {
    const entry = pending.get(id);
    if (entry) { clearTimeout(entry.timer); pending.delete(id); }
    return entry;
  }
  function fail(id: string, status: SessionReadStatus) {
    const entry = take(id);
    if (!entry) return;
    if (entry.next && status === 'error' && !disposed) { request(entry.next); return; }
    options.status(id, status);
  }
  return {
    request,
    cancelViewReads,
    /** The conversation shows another branch: every read under way was asked
     *  for the one it left. Their answers find no owner, and one read is
     *  written now, whether or not an old one is ever answered. */
    restart(payload: SessionRead): boolean {
      take(payload.session_id);
      stopPageReads(payload.session_id);
      return request(payload);
    },
    /** A repair or page read: one in flight and one pending per view. A newer
     *  read replaces the pending one, which resolves as ``skipped``. ``newest``
     *  is false for a page beside the held ones: it brings no newer text. */
    exclusive<R>(view: string, read: (signal: AbortSignal) => Promise<R>, skipped: R, newest = true): Promise<R> {
      if (disposed) return Promise.resolve(skipped);
      return new Promise<R>((resolve, reject) => {
        const turn: Exclusive = {
          start: async (signal) => {
            try { resolve(await read(signal)); }
            catch (error) { reject(error); }
            finally { finishExclusive(view, turn); }
          },
          skip: () => resolve(skipped),
          newest,
        };
        const active = running.get(view);
        if (!active) { runExclusive(view, turn); return; }
        active.next?.skip();
        active.next = turn;
      });
    },
    /** Whether a read that brings the view's newest rows is under way; a repair
     *  that finds one folds into it, since that read answers from the current
     *  state. It waits for a page of older rows. */
    busy(view: string): boolean {
      const active = running.get(view);
      return pending.has(view) || !!active && (active.current.newest || !!active.next?.newest);
    },
    /** Settings consumers synchronously resume on ready. Apply the accepted
     * reply first. A queued or reentrant read still owns the loading state. */
    accept(data: { id?: unknown; request_id?: unknown }, apply: () => void | false): { next?: SessionRead } | false {
      const id = data.id;
      if (disposed || typeof id !== 'string') return false;
      const entry = pending.get(id);
      if (entry) {
        if (entry.requestId === undefined || data.request_id !== entry.requestId) return false;
        take(id);
      } else if (data.request_id || seen.has(id)) {
        return false;
      }
      try {
        // A correlated reply can still be unusable after a checkout. Let the
        // existing retry path read it again, without announcing readiness.
        if (apply() === false) {
          if (entry?.next && !disposed) request(entry.next);
          else if (!disposed && !pending.has(id)) options.status(id, 'error');
          return false;
        }
      } catch (error) {
        if (!disposed && !pending.has(id)) options.status(id, 'error');
        throw error;
      }
      if (entry && !entry.next && !disposed && !pending.has(id)) options.status(id, 'ready');
      return { next: entry?.next };
    },
    error(data: { request_id?: unknown }) {
      for (const [id, entry] of pending) {
        if (entry.requestId !== undefined && data.request_id === entry.requestId) { fail(id, 'error'); return true; }
      }
      return false;
    },
    dispose() {
      disposed = true;
      for (const id of pending.keys()) fail(id, 'disconnected');
      for (const view of running.keys()) cancelViewReads(view);
      seen.clear();
    },
  };
}
