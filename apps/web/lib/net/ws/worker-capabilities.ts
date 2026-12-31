/**
 * What the Worker on the current socket announced (`worker_capabilities`,
 * openprogram/interfaces/server/handshake.py).
 *
 * The Worker announces before it reads the socket's first command. Until
 * either the announcement or a reply to a command arrived nothing is known;
 * a reply without an announcement comes from a Worker that makes none.
 */

/** A send repeated with its `client_request_id` never starts a second turn. */
export const REPEAT_SEND = "repeat_send";
/** The Worker keeps and starts the messages that wait for a turn. */
export const WAITING_MESSAGES = "waiting_messages";

let announced: ReadonlySet<string> | null = null;
let onKnown: (() => void) | undefined;

/** Called each time a socket's Worker has said what it supports. */
export function whenWorkerKnown(listener: () => void): void {
  onKnown = listener;
}

/** A new socket may reach another Worker. */
export function forgetWorkerCapabilities(): void {
  announced = null;
}

export function noteWorkerCapabilities(server: unknown): void {
  const names = (server as { capabilities?: unknown } | null | undefined)?.capabilities;
  announced = new Set(Array.isArray(names) ? names.filter((name): name is string => typeof name === "string") : []);
  onKnown?.();
}

/** The Worker answered a command of this socket. */
export function noteWorkerReplied(): void {
  if (announced) return;
  announced = new Set();
  onKnown?.();
}

/** Undefined until the Worker said, or showed that it does not say. */
export function workerSupports(capability: string): boolean | undefined {
  return announced?.has(capability);
}
