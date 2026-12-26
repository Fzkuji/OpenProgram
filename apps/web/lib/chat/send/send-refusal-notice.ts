/** What the page says about a send that ran nothing. The words are fixed:
 *  the Worker's own detail names scopes and other conversations. */
import { SEND_REFUSALS } from "../../net/ws/wire.generated.ts";

/** Undefined for a code that is no refusal of a send. */
export function sendRefusalNotice(code: unknown, text: (...variants: string[]) => string): string | undefined {
  if (typeof code !== "string" || !Object.hasOwn(SEND_REFUSALS, code)) return undefined;
  const { message, message_zh } = SEND_REFUSALS[code as keyof typeof SEND_REFUSALS];
  return text(message, message_zh);
}
