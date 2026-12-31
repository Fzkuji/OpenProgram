import type { RunningTask } from "@/lib/session-store/types";

interface StoppedReply {
  messageId?: string;
  previousMessageStatus?: string;
}

/** Stops sent for an execution, by command id, until the execution's own
 *  frame ends them. Only the command's frame can tell a stale rejection from
 *  the terminal execution update that follows it. */
export const executionStops: Record<string, StoppedReply & {
  sessionId: string;
  task: RunningTask;
}> = {};

/** Stops of a turn that still has only its local placeholder, by
 *  conversation. The stop went out naming the send when its request id was
 *  known (`commandId`); otherwise `chat_ack` sends it naming the execution.
 *  The ack of a send always leaves the server before the stop frame is read,
 *  so only the page can keep a stopped turn from showing as running again
 *  when the ack arrives. */
export const sendStops: Record<string, StoppedReply & {
  clientRequestId?: string;
  targetMessageId?: string;
  commandId?: string;
}> = {};

/** Whether a turn of the conversation is being stopped: it still has its
 *  branch, though the composer shows it as free. */
export function stopUnderway(sid: string): boolean {
  return Boolean(sendStops[sid]) || Object.values(executionStops).some((stop) => stop.sessionId === sid);
}
