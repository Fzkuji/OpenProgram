/** How a date, a number and "ago" read, for the web page and the terminal
 *  interface. Every function takes `text`, which knows the reader's language.
 *  Both load this file, so it imports nothing. */

/** One text in the reader's language. */
export type Text = (en: string, zh: string) => string;

/** A time in seconds or milliseconds, or as ISO text. "2026-12-25" and
 *  "2026-12" are that day and that month in every time zone. */
export type At = number | string | Date | null | undefined;

/** English is the computer's own; on a computer in another language the one
 *  with 24 hours and the day before the month. */
const OWN = Intl.DateTimeFormat().resolvedOptions().locale;
const ENGLISH = /^en\b/i.test(OWN) ? OWN : "en-GB";
const localeOf = (text: Text) => text(ENGLISH, "zh-CN");

const CLOCK = { hour: "2-digit", minute: "2-digit" } as const;
const DAY = { month: "short", day: "numeric" } as const;
const SHAPES = {
  /** 14:30 */
  time: CLOCK,
  /** Dec 25 */
  day: DAY,
  /** Dec 25, 2026 */
  date: { year: "numeric", ...DAY },
  /** Fri */
  weekday: { weekday: "short" },
  /** Friday */
  weekdayName: { weekday: "long" },
  /** December */
  month: { month: "long" },
  /** Friday, December 25, 2026 */
  long: { weekday: "long", year: "numeric", month: "long", day: "numeric" },
  /** Dec 25, 14:30 */
  dayTime: { ...DAY, ...CLOCK },
  /** Dec 25, 2026, 14:30 */
  full: { dateStyle: "medium", timeStyle: "short" },
  /** Dec 25, 2026, 14:30:05 */
  exact: { dateStyle: "medium", timeStyle: "medium" },
  /** 12/25 and 12/25/26, for a column with no room for a month's name. */
  narrow: { month: "numeric", day: "numeric" },
  narrowYear: { year: "2-digit", month: "numeric", day: "numeric" },
} satisfies Record<string, Intl.DateTimeFormatOptions>;
export type Shape = keyof typeof SHAPES;

const AMOUNTS = {
  /** 1,234.5: the cents only where there are some. */
  number: { maximumFractionDigits: 2 },
  /** 1,235 */
  whole: { maximumFractionDigits: 0 },
  /** 1,234.50 */
  money: { minimumFractionDigits: 2, maximumFractionDigits: 2 },
  /** 1.2K */
  compact: { notation: "compact", maximumFractionDigits: 1 },
} satisfies Record<string, Intl.NumberFormatOptions>;

/** Making a formatter costs far more than using one: each is made once. */
const dates = new Map<string, Intl.DateTimeFormat>();
const numbers = new Map<string, Intl.NumberFormat>();

/** The time `at` names; null when it names none, as the number 0. */
export function timeOf(at: At): Date | null {
  if (!at || (typeof at === "number" && at < 0)) return null;
  if (typeof at === "number") at = new Date(at < 1e12 ? at * 1000 : at);
  // With a clock and no zone, the text is read as local time.
  else if (typeof at === "string") at = new Date(/^\d{4}-\d\d(-\d\d)?$/.test(at) ? `${at.padEnd(10, "-01")}T00:00` : at);
  return Number.isNaN(at.getTime()) ? null : at;
}

/** `at` in one shape; nothing for a time that is not known. */
export function dateText(text: Text, at: At, shape: Shape): string {
  const time = timeOf(at);
  if (!time) return "";
  const key = `${localeOf(text)} ${shape}`;
  let format = dates.get(key);
  if (!format) dates.set(key, format = new Intl.DateTimeFormat(localeOf(text), SHAPES[shape]));
  return format.format(time);
}

/** The calendar days from `at` to `now`: 1 is yesterday, a negative number a
 *  day to come, NaN a time that is not known. */
export function daysSince(at: At, now: At = Date.now()): number {
  const midnight = (time: Date | null) => time ? new Date(time.getFullYear(), time.getMonth(), time.getDate()).getTime() : NaN;
  return Math.round((midnight(timeOf(now)) - midnight(timeOf(at))) / 86_400_000);
}

/** The day, with its year when that is another one. */
export function dayDate(text: Text, at: At, now: At = Date.now()): string {
  return dateText(text, at, timeOf(at)?.getFullYear() === timeOf(now)?.getFullYear() ? "day" : "date");
}

/** Today, Yesterday, else the day; `other` words such a day in another shape. */
export function dayText(text: Text, at: At, now: At = Date.now(), other?: Shape): string {
  const days = daysSince(at, now);
  if (days === 0) return text("Today", "今天");
  if (days === 1) return text("Yesterday", "昨天");
  return other ? dateText(text, at, other) : dayDate(text, at, now);
}

/** When something ends: 14:30 today, Mon 14:30 within a week, Dec 1 later.
 *  `short` leaves out the clock of another day, where there is no room. */
export function untilText(text: Text, at: At, now: At = Date.now(), short = false): string {
  const days = -daysSince(at, now);
  const clock = dateText(text, at, "time");
  if (days === 0) return clock;
  if (!(days > 0 && days < 7)) return dayDate(text, at, now);
  const weekday = dateText(text, at, "weekday");
  return short ? weekday : `${weekday} ${clock}`;
}

/** How long ago, in whole units: it changes when `AGO` (lib/clock/use-now.ts) says. */
export function agoText(text: Text, at: At, now: At = Date.now()): string {
  const time = timeOf(at), current = timeOf(now);
  if (!time || !current) return "";
  const minutes = Math.floor((current.getTime() - time.getTime()) / 60_000);
  if (minutes < 1) return text("just now", "刚刚");
  if (minutes < 60) return text(`${minutes} min ago`, `${minutes} 分钟前`);
  const hours = Math.floor(minutes / 60);
  if (hours < 24) return text(`${hours} h ago`, `${hours} 小时前`);
  const days = Math.floor(hours / 24);
  if (days < 30) return text(`${days} d ago`, `${days} 天前`);
  if (days < 365) return text(`${Math.floor(days / 30)} mo ago`, `${Math.floor(days / 30)} 个月前`);
  return text(`${Math.floor(days / 365)} y ago`, `${Math.floor(days / 365)} 年前`);
}

/** The name of the days up to today. */
export const lastDays = (text: Text, days: number): string => text(`Last ${days} days`, `最近 ${days} 天`);

/** A number with its thousands apart. */
export function countText(text: Text, value: number, shape: keyof typeof AMOUNTS = "number"): string {
  const key = `${localeOf(text)} ${shape}`;
  let format = numbers.get(key);
  if (!format) numbers.set(key, format = new Intl.NumberFormat(localeOf(text), AMOUNTS[shape]));
  return format.format(value);
}
