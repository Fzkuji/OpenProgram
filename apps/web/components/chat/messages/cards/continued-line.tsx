"use client";

/**
 * "Went on on <computer>" at the top of a conversation that was moved to
 * another computer: open it there, bring it back, or use this copy after
 * all. A conversation that came from another computer says from which one.
 */
import { useState } from "react";

import { setConversationDetails, conversationDetails, type Continued } from "@/lib/chat/conversation-details";
import { showToast } from "@/lib/format-utils/toast";
import { useTranslation } from "@/lib/i18n";
import { askToContinue, failureWords, stayHere } from "@/lib/own-computers/own-computers";
import { openSession } from "@/lib/tabs/navigation/open-session";

export function ContinuedLine({ sessionId, on, from }: {
  sessionId: string;
  on: Continued["on"];
  from: Continued["from"];
}) {
  const { text } = useTranslation();
  const [busy, setBusy] = useState(false);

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
  return from ? (
    <div className="agent-branch-banner">
      <span className="agent-branch-banner-label">
        {text(`Continued from ${from.computer || "another computer"}`, `从 ${from.computer || "另一台电脑"} 继续`)}
      </span>
    </div>
  ) : null;
}
