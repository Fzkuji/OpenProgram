/** What a document's window says about the state of its file: one notice at most, chosen here and drawn by
 *  components/files/surfaces/document-notice.tsx. What came of an action is a toast. */
import { isPermanent } from "@/lib/abilities/kept-read";
import type { DocumentControllerState } from "./document-controller";
import { NOT_IN_ENCODING, UNKNOWN_ENCODING } from "./document-types";

/** The order is the precedence. */
export type DocumentNotice =
  | { kind: "changed"; draft: boolean }
  | { kind: "encoding"; message: string }
  | { kind: "failed"; message: string; draft: boolean }
  | { kind: "unknown-encoding"; fits: string[]; readAs?: string }
  | { kind: "read-change" };

/**
 * What a failed first read of a document means. The controller puts the
 * HTTP status on its error as `status`: 404/410 is a file that is gone;
 * another 4xx is the server's final answer; a 5xx, 408/425/429 or a
 * network failure (fetch's TypeError) is asked again.
 * Anything else (an unreadable local draft, a missing revision) is a fact.
 */
export function documentReadOutcome(failure: unknown): "retry" | "gone" | "final" {
  if (failure instanceof TypeError) return "retry";
  const status = failure instanceof Error ? (failure as { status?: unknown }).status : undefined;
  if (typeof status !== "number") return "final";
  if (status === 404 || status === 410) return "gone";
  return isPermanent({ status }) ? "final" : "retry";
}

/** `request` is the change asked for from the window: `reading` while the window reads it from disk, `changed` once it
 *  shows it. */
export function documentNotice(state: DocumentControllerState, request: { reading: boolean; changed: boolean }): DocumentNotice | null {
  const draft = Boolean(state.draft);
  if (state.externalChanged) return request.reading ? null : { kind: "changed", draft };
  if (state.error?.code === NOT_IN_ENCODING) return { kind: "encoding", message: state.error.message };
  // A first read that is asked again is no news.
  if (state.error && (state.snapshot || documentReadOutcome(state.error) !== "retry")) return { kind: "failed", message: state.error.message, draft };
  if (state.identity.kind === "project" && state.snapshot?.encoding === UNKNOWN_ENCODING)
    return { kind: "unknown-encoding", fits: state.snapshot.fits ?? [], readAs: state.snapshot.readAs };
  return request.changed ? { kind: "read-change" } : null;
}

/** Whether the notice says this failure of an action, so that no toast does. */
export function noticeTells(state: DocumentControllerState, failure: unknown): boolean {
  return state.error !== null && failure === state.error && (!state.externalChanged || state.error.code === "CONFLICT");
}
