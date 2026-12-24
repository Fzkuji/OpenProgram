/** The `/research` command as the composer writes and sends it. */

/** `draft` as the question of a research: the command stands before it once. */
export function asResearch(draft: string): string {
  const typed = draft.trimStart();
  return /^\/(?:deep-)?research(?:\s|$)/.test(typed) ? draft : `/research ${typed}`;
}

/** Whether a `/research` command begins a reply: a question, or the start of a stage. The others are answered at
 *  once, beside a reply that is being written (`begins_question` of the Worker's command). */
export function beginsReply(command: string): boolean {
  const rest = /^\/(?:deep-)?research\s+([\s\S]+)$/.exec(command.trim())?.[1].trim();
  if (!rest) return false;
  if (/^(?:start|continue)$/i.test(rest)) return true;
  return !(/^(?:status|help|finish|write|cancel|end|clear)$/i.test(rest)
    || /^limits?(?:\s+\S*=\S*)*$/i.test(rest) || /^plan\s+(?:add|remove|title|\d+)\b/i.test(rest)
    || /^report(?:\s+(?:md|html|pdf|docx)(?:\s[\s\S]*)?)?$/i.test(rest) || /^report\s[\s\S]*\.(?:md|html|pdf|docx)["']?$/i.test(rest));
}
