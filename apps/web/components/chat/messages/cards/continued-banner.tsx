"use client";

/**
 * "Went on on <computer>" at the top of a conversation that was moved to
 * another computer: open it there, bring it back, or use this copy after
 * all. A conversation that came from another computer says from which one.
 */
import { useState } from "react";

import { useConversationDetails, setConversationDetails, conversationDetails } from "@/lib/chat/conversation-details";
import { showToast } from "@/lib/format-utils/toast";
import { useTranslation } from "@/lib/i18n";
import { askToContinue, failureWords, stayHere, useOwnComputers } from "@/lib/own-computers/own-computers";
import { useSessionStore } from "@/lib/session-store";
import { openSession } from "@/lib/tabs/navigation/open-session";

export function ContinuedBanner({ sessionId: given }: { sessionId?: string | null } = {}) {
  const { text } = useTranslation();
  const current = useSessionStore((s) => s.currentSessionId);
  const sessionId = given === undefined ? current : given;
  const continued = useConversationDetails((s) => (sessionId ? s.details[sessionId]?.continued : undefined));
  // Moved while it was open: its details were read before that.
  const moved = useOwnComputers((s) => s.state?.moves.find((move) =>
    move.session_id === sessionId && move.way === "there" && move.state === "done" && move.archived));
  const [busy, setBusy] = useState(false);
  if (!sessionId) return null;
  const on = continued?.on ?? (moved?.new_session_id
    ? { computer: moved.name, machine_id: moved.machine_id, session_id: moved.new_session_id } : null);

  async function stay(id: string) {
    setBusy(true);
    try {
      await stayHere(id);
      setConversationDetails(id, { continued: { ...conversationDetails(id).continued, on: null } });
    } catch (error) {
      showToast(failureWords(error, on?.computer ?? "", text), { tone: "error" });
    } finally {
      setBusy(false);
    }
  }

  if (on) {
    const computer = on.computer || text("another computer", "另一台电脑");
    return (
      <div className="agent-branch-banner">
        <span className="agent-branch-banner-label">{text(`Continued on ${computer}`, `已在 ${computer} 上继续`)}</span>
        {on.machine_id ? (
          <>
            <button type="button" className="agent-branch-banner-back" onClick={() => openSession(on.session_id)}>{text("Open it there", "打开那一份")}</button>
            <button type="button" className="agent-branch-banner-back" onClick={() => askToContinue(on.session_id, on.machine_id)}>{text("Bring back", "移回这台电脑")}</button>
          </>
        ) : null}
        <button type="button" className="agent-branch-banner-back" disabled={busy} onClick={() => void stay(sessionId)}>{text("Use this copy", "使用这一份")}</button>
      </div>
    );
  }
  return continued?.from ? (
    <div className="agent-branch-banner">
      <span className="agent-branch-banner-label">
        {text(`Continued from ${continued.from.computer || "another computer"}`, `从 ${continued.from.computer || "另一台电脑"} 继续`)}
      </span>
    </div>
  ) : null;
}
