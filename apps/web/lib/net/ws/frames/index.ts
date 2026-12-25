/**
 * What the Worker's frames mean: one file per subject, each a table from the
 * frame's type to what it changes. `use-ws.ts` owns the connection and hands
 * every frame to `receiveFrame`.
 */
import { consumeCommandErrorFrame } from "@/lib/net/action-error";
import { receiveInterface } from "@/lib/framework/connection";
import { recordExecutionCursor } from "@/lib/net/execution/execution-cursor";
import { noteWorkerCapabilities, noteWorkerReplied } from "@/lib/net/ws/worker-capabilities";
import { failSessionLoad } from "@/lib/runtime-bridge/session/session-load";
import { translateText } from "@/lib/i18n";
import { branchFrames } from "./branches";
import { catalogFrames } from "./catalogs";
import { chatFrames, settleSendAnswer } from "./chat";
import { executionFrames } from "./executions";
import type { Frame, FrameConnection, FrameHandlers } from "./frame";
import { goalFrames } from "./goals";
import { noticeFrames } from "./notices";
import { providerFrames } from "./providers";
import { questionFrames } from "./questions";
import { researchFrames } from "./research";
import { runFrames } from "./runs";
import { sessionListFrames } from "./session-list";
import { sessionSettingFrames } from "./session-settings";
import { transcriptFrames } from "./transcripts";

const ignore = () => {};

const handlers = new Map(Object.entries<FrameHandlers[string]>({
  ...chatFrames,
  ...transcriptFrames,
  ...branchFrames,
  ...goalFrames,
  ...researchFrames,
  ...executionFrames,
  ...runFrames,
  ...questionFrames,
  ...sessionListFrames,
  ...sessionSettingFrames,
  ...providerFrames,
  ...catalogFrames,
  ...noticeFrames,
  "framework.interface": ({ data }, connection) => {
    if (data) void receiveInterface(connection.socket, data);
  },
  worker_capabilities: (frame) => noteWorkerCapabilities((frame as { server?: unknown }).server),
  pong: ignore,
  status: ignore,
  event: ignore,
  provider_info: ignore,
  provider_changed: ignore,
  // Answers the request that waits for it (lib/chat/send/steer-message.ts).
  steer_ack: ignore,
}));

export function receiveFrame(frame: Frame, connection: FrameConnection): void {
  if (frame.type !== "execution.replay" && awaitsReplay(frame, connection)) return;
  if ((frame.type === "operation_error" || frame.type === "action_error" || frame.type === "error")
    && receiveRefusal(frame, connection)) return;
  // Sent only in answer to a command of this socket; a broadcast run
  // state can arrive before the Worker's announcement.
  if (frame.type === "session_loaded"
    || (frame.type === "run_state" && !(frame as { broadcast?: unknown }).broadcast)) noteWorkerReplied();
  const handler = handlers.get(frame.type ?? "");
  if (handler) handler(frame, connection);
  // A component can listen for a kind that changes nothing here.
  else window.dispatchEvent(new CustomEvent("op:ws-message", { detail: { type: frame.type, data: frame.data } }));
}

/** An execution's events are numbered. After a gap the execution is read
 *  back, and that answer replaces this frame. */
function awaitsReplay(message: Frame, connection: FrameConnection): boolean {
  type Execution = { event_cursor?: unknown; status?: unknown; session_id?: unknown };
  const frame = message as { type?: string; execution?: Execution; event_cursor?: unknown; data?: Execution };
  const cursor = frame.event_cursor ?? frame.execution?.event_cursor ?? frame.data?.event_cursor;
  if (cursor === undefined) return false;
  const observed = recordExecutionCursor(cursor,
    frame.execution ?? (frame.type === "execution.updated" ? frame.data : undefined));
  if (observed.replayAfter === undefined) return false;
  if (observed.cursor) connection.recovery.request(observed.cursor.execution_id, observed.replayAfter);
  return true;
}

/** True when the refusal was said where its command was given. */
function receiveRefusal(frame: Frame, connection: FrameConnection): boolean {
  if (settleSendAnswer(frame)) return true;
  // The refusal of access has its fields at the top.
  const failed = frame.data ?? (frame as Record<string, unknown>);
  // An answer to a read this page gave up (it shows another branch now)
  // says nothing about what it shows.
  if (failed.action === "load_session"
    && (failSessionLoad(connection.socket, failed) || failed.request_id === undefined)) {
    connection.conversationAnswered();
    // An id the server does not know (a stale link, a chat deleted
    // elsewhere): no sidebar row, and its tabs move on as on delete.
    const missing = failed.session_id;
    if (failed.code === "session_not_found" && typeof missing === "string" && missing) {
      void import("@/lib/tabs/navigation/open-session").then(({ forgetMissingSession }) => {
        if (connection.current()) forgetMissingSession(missing);
      });
    }
  }
  return consumeCommandErrorFrame(frame, translateText);
}
