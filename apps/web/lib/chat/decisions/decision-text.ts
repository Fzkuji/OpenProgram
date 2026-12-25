import type { PendingDecision } from "@/lib/session-store/types";

/** A request in the reader's language. The Worker words an approval in English
 *  and Chinese (permissions/approvals/card_text.py); a question is in the
 *  words of whoever asks it. */
export function inReadersLanguage(q: PendingDecision, text: (en: string, zh: string) => string): PendingDecision {
  return {
    ...q,
    prompt: text(q.prompt, q.promptZh ?? q.prompt),
    reason: q.reason && text(q.reason, q.reasonZh ?? q.reason),
    options: q.options.map((option, index) => text(option, q.optionsZh?.[index] ?? option)),
  };
}
