/**
 * What a voice conversation needs to know of a request that waits
 * (lib/voice/spoken-request.ts): for an approval its heading and what would
 * run, worded as the card words them.
 */
import type { PendingDecision } from "@/lib/session-store/types";
import type { RequestInfo, Text } from "@/lib/voice/spoken-request";
import { approvalDisplayText, COMMAND_TOOLS, readSandboxEscalation } from "../modes/question/approvals/approval-display-text";

/** Arguments that name what a call works on. */
const NAMING = ["path", "file_path", "file", "url", "query", "pattern", "name", "prompt"] as const;
/** An argument longer than this is content, which the card shows. */
const NAME_CHARS = 200;

function subjectOf(q: PendingDecision, tool: string, text: Text): string {
  const args = q.args ?? {};
  if (COMMAND_TOOLS.includes(tool)) return typeof args.command === "string" ? args.command : "";
  if (tool === "write_stdin") return typeof args.chars === "string" ? args.chars : "";
  const named = NAMING.flatMap((key) => {
    const value = args[key];
    return typeof value === "string" && value.trim() && value.length <= NAME_CHARS ? [value.trim()] : [];
  });
  if (!named.length) return "";
  const known = new Set<string>(NAMING);
  const more = Object.entries(args).some(([key, value]) =>
    !(known.has(key) && typeof value === "string" && value.length <= NAME_CHARS) && value !== null && value !== "" && value !== false);
  return [...named, more ? text("The details are on the screen.", "细节请看屏幕。") : ""].filter(Boolean).join("\n");
}

export function requestInfo(q: PendingDecision, unconfirmed: boolean, text: Text): RequestInfo {
  if (q.kind !== "approval") return { decision: q, unconfirmed };
  const tool = (q.tool ?? "").replace(/:sandbox-escalation$/, "");
  const { prompt } = approvalDisplayText(q.prompt, q.detail, readSandboxEscalation(q.args), text, tool);
  const subject = subjectOf(q, tool, text);
  return {
    decision: q,
    unconfirmed,
    title: q.askedBy ? text(`${q.askedBy} asks: ${prompt}`, `${q.askedBy} 请求：${prompt}`) : prompt,
    subject: subject && q.reason ? `${subject}\n${q.reason}` : subject,
  };
}
