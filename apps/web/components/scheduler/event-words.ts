/** What a task that starts when something happens waits for, in a line. */
import type { EventKind, TaskEvent } from "./event-task-model";

type Text = (en: string, zh: string) => string;

const CHANNEL_NAMES: Record<string, [string, string]> = {
  telegram: ["Telegram", "Telegram"], wechat: ["WeChat", "微信"], discord: ["Discord", "Discord"], slack: ["Slack", "Slack"],
};
export const channelName = (channel: string, text: Text) => text(...(CHANNEL_NAMES[channel] ?? [channel, channel]));

/** What a task waits for, in a line: the schedule column of the list. */
export function eventWords(event: TaskEvent | undefined, text: Text): string {
  if (!event) return text("When something happens", "事件发生时");
  const minutes = event.minutes_before ?? 10;
  const said = ({
    mail: text("On new mail", "收到新邮件时"),
    calendar: minutes ? text(`${minutes} min before a calendar entry`, `日程开始前 ${minutes} 分钟`) : text("When a calendar entry begins", "日程开始时"),
    chat: text(`On a ${channelName(event.channel ?? "", text) || "chat"} message`, `收到${channelName(event.channel ?? "", text)}消息时`),
    folder: text(`New file in ${event.path ?? ""}`, `${event.path ?? ""} 中出现新文件时`),
    page: text(`When ${event.url ?? ""} changes`, `${event.url ?? ""} 发生变化时`),
    repository: text(`New in ${event.repository ?? ""}`, `${event.repository ?? ""} 有新动态时`),
    service: text(`New in ${event.service?.server ?? ""}`, `${event.service?.server ?? ""} 有新内容时`),
  } as Record<EventKind, string>)[event.kind];
  const filters = [event.from, event.subject, event.contains, event.pattern].filter(Boolean);
  return filters.length ? `${said} · ${filters.join(" · ")}` : said;
}
