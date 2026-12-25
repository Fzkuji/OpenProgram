import { dateText, dayDate, daysSince, type At, type Text } from "../../i18n/format.ts";

/**
 * The time shown under a chat message; nothing when it is not known.
 *
 * A message from today shows its clock time. An older one also shows its
 * date (and its year when that differs), so a conversation that spans days
 * never reads as "09:39 PM" sitting above "04:20 PM".
 */
export function formatMessageTime(text: Text, at: At, now: Date = new Date()): string {
  const time = dateText(text, at, "time");
  return time && daysSince(at, now) !== 0 ? `${dayDate(text, at, now)} ${time}` : time;
}
