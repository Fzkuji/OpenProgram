// A routine's schedule as a person sets it (every weekday at 9:00) and as the
// Scheduler keeps it: a five-field cron expression in local time. Plain
// TypeScript, so tests load it.

export type Repeat = "day" | "weekday" | "week" | "month" | "cron";

export interface ScheduleRule {
  repeat: Repeat;
  /** `HH:MM`. */
  time: string;
  /** 0 is Sunday. */
  weekday: number;
  day: number;
  /** The expression of `repeat: "cron"`. */
  cron: string;
}

export const FIRST_RULE: ScheduleRule = { repeat: "week", time: "09:00", weekday: 1, day: 1, cron: "0 9 * * 1" };

export function cronOf(rule: ScheduleRule): string {
  if (rule.repeat === "cron") return rule.cron.trim().split(/\s+/).join(" ");
  const [hour, minute] = rule.time.split(":").map(Number);
  const at = `${minute || 0} ${hour || 0}`;
  if (rule.repeat === "day") return `${at} * * *`;
  if (rule.repeat === "weekday") return `${at} * * 1-5`;
  if (rule.repeat === "week") return `${at} * * ${rule.weekday}`;
  return `${at} ${rule.day} * *`;
}

/** The rule a cron expression stands for; one with no simpler form is kept as an expression. */
export function ruleOf(cron: string): ScheduleRule {
  const rule = { ...FIRST_RULE, cron };
  const match = /^(\d{1,2}) (\d{1,2}) (\*|\d{1,2}) \* (\*|1-5|[0-7])$/.exec(cron.trim().split(/\s+/).join(" "));
  if (!match || Number(match[1]) > 59 || Number(match[2]) > 23) return { ...rule, repeat: "cron" };
  const [, minute, hour, day, weekday] = match;
  rule.time = `${hour.padStart(2, "0")}:${minute.padStart(2, "0")}`;
  if (day !== "*") return weekday === "*" ? { ...rule, repeat: "month", day: Number(day) } : { ...rule, repeat: "cron" };
  if (weekday === "*") return { ...rule, repeat: "day" };
  if (weekday === "1-5") return { ...rule, repeat: "weekday" };
  return { ...rule, repeat: "week", weekday: Number(weekday) % 7 };
}

const DAYS_ZH = ["日", "一", "二", "三", "四", "五", "六"];
export const WEEKDAYS: [string, string][] = [
  "Sunday", "Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday",
].map((name, index) => [name, `星期${DAYS_ZH[index]}`]);

/** "Every Monday at 09:00", for a row and a dialog. */
export function ruleText(cron: string, text: (en: string, zh: string) => string): string {
  const rule = ruleOf(cron);
  const { time } = rule;
  if (rule.repeat === "day") return text(`Every day at ${time}`, `每天 ${time}`);
  if (rule.repeat === "weekday") return text(`Every weekday at ${time}`, `每个工作日 ${time}`);
  if (rule.repeat === "week") {
    const [en, zh] = WEEKDAYS[rule.weekday];
    return text(`Every ${en} at ${time}`, `每${zh} ${time}`);
  }
  if (rule.repeat === "month") return text(`Day ${rule.day} of every month at ${time}`, `每月 ${rule.day} 日 ${time}`);
  return cron;
}
