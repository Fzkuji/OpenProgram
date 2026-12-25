"use client";

/**
 * A sub-agent's own conversation (its prompts, steps and replies, live
 * while it runs), drawn under its step row in the turn's timeline when the
 * row opens. The turn's transcript keeps only its own reply, and the step
 * row is the one place a spawned agent shows (styles in
 * sub-agent-transcript.css).
 */
import { useEffect, useLayoutEffect, useRef, useState } from "react";

import {
  retainSubAgentView,
  readSubAgentTranscript,
  subAgentChatKey,
} from "@/lib/chat/transcript/sub-agent-transcripts";
import { useTranslation } from "@/lib/i18n";
import { Markdown } from "@/lib/format-utils/markdown";
import { isAgentRunning } from "@/lib/chat/transcript/model/row-status";
import { useSessionStore, type ChatMsg } from "@/lib/session-store";

import { TranscriptRows } from "../list/transcript-rows";
import { PromptTurn } from "./sub-agent-prompt";

/** The store key of a spawn card's agent: its first Job, else its branch head. */
export function subAgentKey(card: ChatMsg): string {
  const attach = card.attach || {};
  return attach.job_id || attach.head_id || card.id;
}

/** How long until a branch is read again whose reply is on its way: the server
 *  has nothing to keep up to date before its first row. */
const AWAITED_MS = 1000;

/** Keep the rows of another branch, `key`, read and up to date while the
 *  caller is mounted. True once the server has answered: its rows, or that
 *  there are none. Until then an empty body says nothing. While a reply is
 *  `awaited` an empty branch is no answer yet. */
export function useBranchRows(
  sessionId: string,
  key: string,
  { jobId, headId, awaited = false }: { jobId?: string; headId?: string; awaited?: boolean },
  onTip?: (tip: string) => void,
): boolean {
  // The server holds this view for the socket it was read on. A socket that
  // came back holds none, so the rows are read again then: without it an
  // agent that finished while the socket was down stays drawn as running.
  const online = useSessionStore((s) => s.wsStatus === "open");
  const [read, setRead] = useState(false);
  const tipRef = useRef(onTip);
  tipRef.current = onTip;
  const awaitedRef = useRef(awaited);
  useEffect(() => { awaitedRef.current = awaited; }, [awaited]);
  useEffect(() => {
    if (!online) return;
    const release = retainSubAgentView(sessionId, key);
    let live = true;
    let timer: ReturnType<typeof setTimeout> | undefined;
    // Rows read before stay on screen from the store; this read refreshes
    // them. A read that failed is asked again, quietly, with backoff; one
    // the server refused ends here and the card shows what it already has.
    const load = (attempt: number) => {
      void readSubAgentTranscript(sessionId, key, { jobId, headId }).then((result) => {
        if (!live) return;
        if (result.tip) tipRef.current?.(result.tip);
        // Read once more after it ended, too: its row may have come with its end.
        else if (result.read && awaitedRef.current) { timer = setTimeout(() => load(0), AWAITED_MS); return; }
        if (result.read || !result.retry) { setRead(true); return; }
        console.warn("sub-agent transcript read failed; retrying", { sessionId, key, attempt });
        timer = setTimeout(() => load(attempt + 1), Math.min(30_000, 1000 * 2 ** attempt));
      });
    };
    load(0);
    return () => {
      live = false;
      if (timer) clearTimeout(timer);
      release();
    };
  }, [sessionId, key, jobId, headId, online]);
  return read;
}

export function SubAgentTranscript({ card, sessionId, onTip }: {
  card: ChatMsg;
  sessionId: string;
  /** The agent's newest reply, once its branch is loaded. */
  onTip?: (tip: string) => void;
}) {
  const { text } = useTranslation();
  const attach = card.attach || {};
  const key = subAgentKey(card);
  const jobId = attach.job_id || undefined;
  const headId = attach.head_id || undefined;
  const status = attach.status || "completed";
  const chatKey = subAgentChatKey(sessionId, key);
  const order = useSessionStore((s) => s.messageOrder[chatKey]);
  const read = useBranchRows(sessionId, key, { jobId, headId }, onTip);
  const bodyRef = useRef<HTMLDivElement>(null);
  // A running agent opens at its newest output; a finished one at its task.
  const followRef = useRef(isAgentRunning(status));

  // Stay at the newest output while it streams, unless the reader scrolled up.
  useLayoutEffect(() => {
    const body = bodyRef.current;
    if (!body || typeof ResizeObserver === "undefined") return;
    const content = body.firstElementChild;
    if (!content) return;
    const observer = new ResizeObserver(() => {
      if (followRef.current) body.scrollTop = body.scrollHeight;
    });
    observer.observe(content);
    return () => observer.disconnect();
  }, [chatKey]);

  const ids = order ?? [];
  return (
    <div
      ref={bodyRef}
      className="sub-agent-body"
      onScroll={(event) => {
        const body = event.currentTarget;
        followRef.current = body.scrollHeight - body.scrollTop - body.clientHeight < 24;
      }}
    >
      <div className="sub-agent-turns">
        {ids.length === 0 && attach.prompt ? (
          <PromptTurn msg={{ id: `${card.id}_prompt`, role: "user", rowKind: "user", content: attach.prompt }} />
        ) : null}
        <TranscriptRows sessionId={sessionId} viewKey={chatKey} ids={ids} embedded />
        {/* No transcript to draw: the agent's reply the card already holds. */}
        {ids.length === 0 && read && !isAgentRunning(status) ? (
          card.content
            ? <Markdown source={card.content} escapeRawHtml />
            : <div className="sub-agent-empty">{text("No output.", "没有输出。")}</div>
        ) : null}
      </div>
    </div>
  );
}
