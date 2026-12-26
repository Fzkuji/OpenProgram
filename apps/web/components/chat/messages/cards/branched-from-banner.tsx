"use client";

/**
 * "Copied from <conversation>" / "Branched from <conversation>" banner.
 *
 * Shown at the top of the transcript of a conversation made with "Copy
 * conversation" in the ⋯ menu or "Fork from here" on a message: the
 * server copied the source's history into this session and recorded
 * `branched_from` on it, which `session_loaded` carries. A whole copy
 * reads "Copied from …" and opens the source like a sidebar row does. A
 * fork (the lineage has a `msg_id`) also quotes the start of the prompt
 * it branched at (`msg_preview`) and goes back to that prompt in the
 * source, flashing it (`at_msg_id`); once the prompt is gone it only
 * opens the source.
 * Styling is the sub-agent banner's (agent-branch-banner.css).
 */

import { useConversationDetails } from "@/lib/chat/conversation-details";
import { displayTitle } from "@/components/sidebar/sessions/helpers";
import { useSessionStore } from "@/lib/session-store";
import { useTranslation } from "@/lib/i18n";
import { openSession } from "@/lib/tabs/navigation/open-session";
import { openSessionAtMessage } from "@/lib/chat/history/reveal-message";

export function BranchedFromBanner({ sessionId: explicitSessionId }: { sessionId?: string | null } = {}) {
  const { text } = useTranslation();
  const currentSessionId = useSessionStore((s) => s.currentSessionId);
  const sessionId = explicitSessionId === undefined ? currentSessionId : explicitSessionId;
  const from = useConversationDetails((s) => (sessionId ? s.details[sessionId]?.branched_from : undefined));
  const lineage = typeof from?.session_id === "string" && from.session_id ? from : null;
  // The live session list wins, so a rename of the source shows here.
  const source = useSessionStore((s) =>
    lineage ? s.conversations[lineage.session_id] : undefined);
  if (!lineage || !sessionId) return null;
  const gone = lineage.exists === false && !source;
  const name = (source && displayTitle(source))
    || (lineage.title || "").trim()
    || text("another conversation", "另一个对话");
  if (!lineage.msg_id) {
    return (
      <div className="agent-branch-banner">
        <span className="agent-branch-banner-label">
          {text(`Copied from ${name}`, `复制自 ${name}`)}
        </span>
        {gone ? null : (
          <button type="button" className="agent-branch-banner-back"
            onClick={() => openSession(lineage.session_id)}>
            {text("Open original", "打开原对话")}
          </button>
        )}
      </div>
    );
  }
  const preview = (lineage.msg_preview || "").trim();
  return (
    <div className="agent-branch-banner">
      <span className="agent-branch-banner-label">
        {text("Branched from ", "分支自 ")}
        <strong>{name}</strong>
        {preview ? text(` · at “${preview}”`, ` · 在“${preview}”处`) : null}
      </span>
      {gone ? null : (
        <button type="button" className="agent-branch-banner-back"
          onClick={() => openSessionAtMessage(lineage.session_id, lineage.at_msg_id)}>
          {text("Back to original", "回到原对话")}
        </button>
      )}
    </div>
  );
}
