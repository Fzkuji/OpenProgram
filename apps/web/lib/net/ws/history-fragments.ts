/** Preserve logical response order across fragments and live notifications.
 *  `onWhole` hears each reply as soon as its last fragment is in, also when
 *  an earlier transfer still holds it back from the ordered result. */
export function createHistoryFragmentDecoder(onWhole?: (wire: string) => void) {
  type Slot = { wire?: string; size: number };
  const order: Slot[] = [];
  const pending = new Map<string, { index: number; parts: string[]; slot: Slot }>();
  let total = 0;
  const clear = () => { pending.clear(); order.length = 0; total = 0; };
  const reserve = (size: number) => {
    if (total + size > 64 * 1024 * 1024 || order.length >= 1024) {
      throw new Error('History response exceeds the connection transfer budget');
    }
    total += size;
  };
  const drain = (): string[] => {
    const ready: string[] = [];
    while (order[0]?.wire !== undefined) {
      const slot = order.shift()!;
      total -= slot.size;
      ready.push(slot.wire!);
    }
    return ready;
  };
  return {
    clear,
    /** `parsed` is `wire` already parsed by the caller, so it is not parsed twice. */
    receive(wire: string, parsed?: unknown): string[] {
      try {
        const message = (parsed === undefined ? JSON.parse(wire) : parsed) as ReturnType<typeof JSON.parse>;
        if (message?.type !== 'history_fragment') {
          if (!order.length) return [wire];
          reserve(wire.length);
          order.push({ wire, size: wire.length });
          return drain();
        }
        const data = message.data;
        if (!data || typeof data.id !== 'string' || typeof data.text !== 'string'
            || !Number.isSafeInteger(data.index) || typeof data.final !== 'boolean') {
          throw new Error('Invalid history fragment');
        }
        let entry = pending.get(data.id);
        if (!entry) {
          if (data.index !== 0 || pending.size >= 8) throw new Error('Invalid history fragment order');
          const slot: Slot = { size: 0 };
          entry = { index: 0, parts: [], slot };
          pending.set(data.id, entry);
          order.push(slot);
        }
        if (entry.index !== data.index) throw new Error('Invalid history fragment order');
        reserve(data.text.length);
        entry.parts.push(data.text); entry.index++; entry.slot.size += data.text.length;
        if (data.final) {
          entry.slot.wire = entry.parts.join('');
          pending.delete(data.id);
          onWhole?.(entry.slot.wire);
        }
        return drain();
      } catch (error) {
        clear();
        throw error;
      }
    },
  };
}

export type WsFrame = { type?: unknown; data?: Record<string, unknown> };
type FrameListener = (frame: WsFrame) => void;

const readers = new WeakMap<WebSocket, Set<FrameListener>>();

/**
 * The one decoder of a socket, created with it so that no transfer is joined
 * halfway. Each frame is parsed once and goes to two kinds of consumer:
 * `inOrder` gets the frames in logical order, held back while a transfer is
 * incomplete; the `onSocketFrame` listeners get each whole frame on arrival.
 */
export function createSocketFrameReader(ws: WebSocket, inOrder: (frames: WsFrame[]) => void) {
  const listeners = new Set<FrameListener>();
  let whole: { wire: string; frame: WsFrame } | null = null;
  const decoder = createHistoryFragmentDecoder(wire => {
    whole = { wire, frame: JSON.parse(wire) as WsFrame };
  });
  readers.set(ws, listeners);
  return {
    clear: decoder.clear,
    receive(raw: string): void {
      const frame = JSON.parse(raw) as WsFrame | null;
      whole = null;
      let arrived = frame?.type === 'history_fragment' ? null : frame;
      try {
        const ready = decoder.receive(raw, frame);
        const rebuilt = whole as { wire: string; frame: WsFrame } | null;
        arrived ??= rebuilt?.frame ?? null;
        if (ready.length) {
          inOrder(ready.map(wire => wire === raw ? frame as WsFrame
            : wire === rebuilt?.wire ? rebuilt.frame : JSON.parse(wire) as WsFrame));
        }
      } finally {
        whole = null;
        if (arrived && typeof arrived === 'object') {
          for (const listener of [...listeners]) listener(arrived);
        }
      }
    },
  };
}

/** Hear every whole frame of a socket on arrival; returns the unsubscribe. */
export function onSocketFrame(ws: WebSocket, listener: FrameListener): () => void {
  const listeners = readers.get(ws);
  if (listeners) {
    listeners.add(listener);
    return () => { listeners.delete(listener); };
  }
  // A socket the page did not open (no reader) is read directly.
  const onMessage = (event: MessageEvent) => {
    let frame: WsFrame | null;
    try { frame = JSON.parse(String(event.data)); } catch { return; /* ignore non-JSON frames */ }
    if (frame && typeof frame === 'object') listener(frame);
  };
  ws.addEventListener('message', onMessage);
  return () => ws.removeEventListener('message', onMessage);
}
