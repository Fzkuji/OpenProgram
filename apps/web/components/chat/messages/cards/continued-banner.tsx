"use client";

import { shellPart } from "@/components/shell-part";
import { useConversationDetails } from "@/lib/chat/conversation-details";
import { useOwnComputers } from "@/lib/own-computers/own-computers-state";
import { useSessionStore } from "@/lib/session-store";

const ContinuedLine = shellPart(() => import("./continued-line").then((m) => m.ContinuedLine));

/** Above a conversation that went on on another computer, or came from one; most did neither. */
export function ContinuedBanner({ sessionId: given }: { sessionId?: string | null } = {}) {
  const current = useSessionStore((s) => s.currentSessionId);
  const sessionId = given === undefined ? current : given;
  const continued = useConversationDetails((s) => (sessionId ? s.details[sessionId]?.continued : undefined));
  // Moved while it was open: its details were read before that.
  const moved = useOwnComputers((s) => s.state?.moves.find((move) =>
    move.session_id === sessionId && move.way === "there" && move.state === "done" && move.archived));
  const on = continued?.on ?? (moved?.new_session_id
    ? { computer: moved.name, machine_id: moved.machine_id, session_id: moved.new_session_id } : null);
  return sessionId && (on || continued?.from) ? <ContinuedLine sessionId={sessionId} on={on} from={continued?.from} /> : null;
}
