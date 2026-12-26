/** What the floating bar shows of the conversation with Live Control: the lines said, and the latest step. */
import type { LiveControlTalkEntry } from "./live-control-application";
import { liveControlStepText } from "./live-control-text";

export interface LiveControlLine {
  id: number | string;
  role: "user" | "assistant";
  text: string;
}

export interface LiveControlTalk {
  lines: LiveControlLine[];
  /** The latest step in plain words, or "". */
  step: string;
  /** Nothing was said since that step. */
  stepIsLast: boolean;
}

export function liveControlTalk(entries: readonly LiveControlTalkEntry[] = []): LiveControlTalk {
  const talk: LiveControlTalk = { lines: [], step: "", stepIsLast: false };
  for (const { id, role, text, ok, count, label } of entries) {
    if (role === "step") {
      const step = liveControlStepText({ command: text, ok, count, label });
      if (step) Object.assign(talk, { step, stepIsLast: true });
    } else if (text.trim()) {
      talk.lines.push({ id, role, text: text.trim() });
      talk.stepIsLast = false;
    }
  }
  return talk;
}

/** Which line the user said last. */
export function lastAsked(entries: readonly LiveControlTalkEntry[] = []): LiveControlTalkEntry["id"] | undefined {
  return entries.findLast((entry) => entry.role === "user")?.id;
}
