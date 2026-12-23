"use client";

/**
 * Messages typed during a run that are on their way into it. They show at
 * the end of the running reply straight away, as pending user bubbles, where
 * the turn will add them at its next safe point; the queue card above the
 * input box keeps only messages that wait for the next turn or failed. When
 * the turn writes the message, its real steering block takes this place.
 */

import { queuedMessagePayload } from "@/lib/chat/send/queued-attachments";
import { ownsSendBranch, sendBranch, steeringIntoTurn, useSendQueue, type QueuedMessage } from "@/lib/chat/send/send-queue";
import { useSessionStore, type ChatMsg } from "@/lib/session-store";
import { UserBubble } from "./user-bubble";

const EMPTY: QueuedMessage[] = [];

export function PendingSteers({ sessionId, replyId, bot = false }: { sessionId: string; replyId: string; bot?: boolean }) {
  const rows = useSendQueue(s => s.queues[sessionId] ?? EMPTY);
  // The running task names its turn's reply row as the server does.
  const ownsTurn = useSessionStore(s => {
    const task = s.runningTasks[sessionId];
    return Boolean(task?.msg_id) && (task?.reply_id === replyId || task?.msg_id === replyId);
  });
  const branch = useSessionStore(s => rows.length ? sendBranch(s.composerSettingsBySession?.[sessionId]) : undefined);
  if (!ownsTurn) return null;
  return <>
    {rows.filter(row => steeringIntoTurn(row) && ownsSendBranch(row, branch)).map(row => {
      const payload = queuedMessagePayload(row);
      const previews = row.images?.length
        ? new Map(
            row.images.flatMap((image, idx) => {
              if (!image.previewUrl) return [];
              const ext = (image.attachment.media_type.split("/")[1] || "png").replace("jpeg", "jpg");
              const name = image.attachment.filename || `image-${idx + 1}.${ext}`;
              return [[name, image.previewUrl] as const];
            }),
          )
        : undefined;
      const message: ChatMsg = {
        id: `queued:${row.id}`, role: "user", rowKind: "user", content: payload.text, steering: true, status: "pending",
        pastedElements: row.textElements,
      };
      return <div key={row.id} className={"steering-input" + (bot ? " bot-said" : "")} data-pending-steer={row.id}>
        <UserBubble msg={message} sessionIdOverride={sessionId} pendingPreviews={previews} />
      </div>;
    })}
  </>;
}
