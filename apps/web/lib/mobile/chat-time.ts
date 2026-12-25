import { dateText, dayDate, daysSince, type Text } from "@/lib/i18n/format";

/** A chat's time in the phone list: today the time, this week the weekday,
 *  earlier this year the month and day, and before this year the full date.
 *  Weeks start on Monday. */
export function chatTime(text: Text, ts: number | undefined, now: Date = new Date()): string {
  const days = daysSince(ts, now);
  if (days <= 0) return dateText(text, ts, "time");
  if (days <= (now.getDay() + 6) % 7) return dateText(text, ts, "weekday");
  return dayDate(text, ts, now);
}
