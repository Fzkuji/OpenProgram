/** What each sub-agent's Job is doing, from the frames its turn sends anyway.
 *
 *  A sub-agent's transcript is read only once its row is opened, so a place
 *  that names every running one has no reply to look at. Its frames carry
 *  `job_id`: the latest of them says whether it writes, thinks or calls a
 *  tool, and on what. */
import { create } from "zustand";
import type { AssistantBlock } from "./model/rows.ts";

export type JobDoing =
  | { kind: "writing" | "thinking" }
  | { kind: "call"; call: AssistantBlock };

export const useJobDoing = create<Record<string, JobDoing>>(() => ({}));

interface JobFrameEvent {
  type?: string;
  phase?: string;
  text?: string;
  tool?: string | null;
  tool_call_id?: string | null;
  input?: string | null;
}

function doingOfEvent(event: JobFrameEvent): JobDoing | undefined {
  if (event.type === "thinking") return { kind: "thinking" };
  if (event.type === "text") return event.text?.trim() ? { kind: "writing" } : undefined;
  if (event.type !== "tool_preparing" || event.phase === "clear" || !event.tool) return undefined;
  return { kind: "call", call: {
    type: "tool", tool: event.tool, state: "running",
    tool_call_id: event.tool_call_id ?? undefined, input: event.input ?? undefined,
  } };
}

const same = (a: JobDoing | undefined, b: JobDoing): boolean => a?.kind === b.kind
  && (a.kind !== "call" || b.kind !== "call"
    || (a.call.tool_call_id === b.call.tool_call_id && a.call.tool === b.call.tool && a.call.input === b.call.input));

export function noteJobEvent(jobId: string, event: JobFrameEvent): void {
  const doing = doingOfEvent(event);
  if (doing && !same(useJobDoing.getState()[jobId], doing)) useJobDoing.setState({ [jobId]: doing });
}

/** The Job's turn is over. */
export function forgetJobDoing(jobId: string): void {
  const { [jobId]: ended, ...rest } = useJobDoing.getState();
  if (ended) useJobDoing.setState(rest, true);
}
