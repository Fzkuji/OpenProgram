import type { createExecutionRecovery } from "@/lib/net/execution/execution-recovery";

/** One message of the Worker. A few kinds carry fields beside `data`. */
export interface Frame {
  type?: string;
  data?: Record<string, unknown>;
}

/** What the subjects may ask of the connection a frame came over. */
export interface FrameConnection {
  socket: WebSocket;
  /** False once the page let go of this connection: a late step stops. */
  current(): boolean;
  /** Sends nothing once the page let go of this connection. */
  send(request: Record<string, unknown>): void;
  /** Ends the reads this connection started. */
  signal: AbortSignal;
  recovery: ReturnType<typeof createExecutionRecovery>;
  /** The conversation the page opened with is here, or was refused. */
  conversationAnswered(): void;
}

export type FrameHandler = (frame: Frame, connection: FrameConnection) => void;
export type FrameHandlers = Record<string, FrameHandler>;

/** One handler for several kinds of frame. */
export function sameFor(types: string[], handler: FrameHandler): FrameHandlers {
  return Object.fromEntries(types.map((type) => [type, handler]));
}
