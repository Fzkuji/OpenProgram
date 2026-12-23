import { createHistoryFragmentDecoder } from "../../chat/transcript/model/history-fragments.ts";

export type WsFrame = {
  type?: unknown;
  data?: Record<string, unknown>;
  // Authorization runs before the action. Its error envelope is flat.
  error?: unknown;
  action?: unknown;
  request_id?: unknown;
  session_id?: unknown;
};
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
