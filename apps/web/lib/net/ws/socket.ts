/** The page's one socket, for the modules that send over it. `use-ws.ts`
 *  opens and replaces it. */
import { useSessionStore } from "@/lib/session-store";

let socket: WebSocket | null = null;

/** Undefined while no connection is held. */
export function getSocket(): WebSocket | undefined {
  return socket ?? undefined;
}

export function setSocket(next: WebSocket | null): void {
  socket = next;
}

/** Say in the store what state the socket is in: controls that need the
 *  Worker follow it. */
export function showConnection(): void {
  useSessionStore.getState().setWsStatus(socket?.readyState === WebSocket.OPEN ? "open"
    : socket?.readyState === WebSocket.CONNECTING ? "connecting" : "closed");
}
