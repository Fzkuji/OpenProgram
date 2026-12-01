/** A chat's time in the phone list: today the time, this week the weekday,
 *  earlier this month the day, earlier this year the month and day, and
 *  before this year the full date. Weeks start on Monday. */
export function chatTime(ts: number | undefined, locale: string, now: Date = new Date()): string {
  if (!ts) return "";
  const date = new Date(ts < 1e12 ? ts * 1000 : ts);
  const lang = locale === "zh" ? "zh-CN" : undefined;
  const today = new Date(now.getFullYear(), now.getMonth(), now.getDate());
  const weekStart = new Date(today);
  weekStart.setDate(today.getDate() - ((today.getDay() + 6) % 7));
  if (date >= today) return date.toLocaleTimeString(lang, { hour: "numeric", minute: "2-digit" });
  if (date >= weekStart) return date.toLocaleDateString(lang, { weekday: "short" });
  if (date.getFullYear() !== now.getFullYear()) return date.toLocaleDateString(lang, { year: "numeric", month: "short", day: "numeric" });
  if (date.getMonth() !== now.getMonth()) return date.toLocaleDateString(lang, { month: "short", day: "numeric" });
  return date.toLocaleDateString(lang, { day: "numeric" });
}
