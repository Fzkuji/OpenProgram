import { isUnsentUserRow } from "../../chat/transcript/model/row-status.ts";
import type { ChatMsg } from "../types";
import { validMessageTimestamp } from "./message-timestamp.ts";

/** How far a loaded user turn's time may trail its optimistic row's
 *  (client and server clocks differ). */
const SAME_TURN_SKEW_MS = 15_000;

/**
 * The optimistic row of the send in flight, against a freshly loaded
 * transcript. When the load holds that message (a user turn with its text,
 * sent no earlier than it), the loaded turn stands in for it. Any other
 * optimistic row belongs to a send that has ended: it goes too.
 */
export function settlePendingSends(rows: ChatMsg[], inFlightId: string | undefined): ChatMsg[] {
  if (!rows.some(isUnsentUserRow)) return rows;
  const accepted = rows.filter((row) => row.role === "user" && !isUnsentUserRow(row));
  const lastAccepted = accepted[accepted.length - 1];
  return rows.filter((row) => {
    if (!isUnsentUserRow(row)) return true;
    if (row.id !== inFlightId) return false;
    const text = row.content.trim();
    return !accepted.some((candidate) => {
      if (candidate.content.trim() !== text) return false;
      if (validMessageTimestamp(row.timestamp) && validMessageTimestamp(candidate.timestamp)) {
        return candidate.timestamp >= row.timestamp - SAME_TURN_SKEW_MS;
      }
      return candidate === lastAccepted;
    });
  });
}
