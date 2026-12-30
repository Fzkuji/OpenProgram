/**
 * Tiny zero-allocation predicate for `ComposerCards` so idle sessions add
 * ~0 bytes to `page_code_shell` and 0 React commits during streaming/typing.
 */
import type { ChatMsg } from "../../../lib/chat/transcript/model/rows.ts";
import { isAgentLive } from "../../../lib/chat/transcript/model/row-status.ts";

export function isLiveSubAgentCard(card: ChatMsg | undefined): card is ChatMsg & {
  attach: NonNullable<ChatMsg["attach"]> & { status: NonNullable<NonNullable<ChatMsg["attach"]>["status"]> };
} {
  if (!card?.attach) return false;
  if (card.attach.manual || card.rowKind === "external_reference") return false;
  return isAgentLive(card.attach.status);
}

/** Whether the session has at least one actively running or cancelling sub-agent. */
export function hasActiveSubAgents(
  order: readonly string[] | undefined,
  rows: Readonly<Record<string, ChatMsg>> | undefined,
): boolean {
  if (!order?.length || !rows) return false;
  for (let i = order.length - 1; i >= 0; i -= 1) {
    const row = rows[order[i]];
    if (!row) continue;
    if (isLiveSubAgentCard(row)) return true;
    const cards = row.attachCards;
    if (cards?.length) {
      for (let j = cards.length - 1; j >= 0; j -= 1) {
        if (isLiveSubAgentCard(cards[j])) return true;
      }
    }
  }
  return false;
}
