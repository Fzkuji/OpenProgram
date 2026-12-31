/** What a task that starts when something happens waits for, in a line. */
import { channelName } from "../../lib/chat/transcript/channel-speaker.ts";
import type { EventKind, TaskEvent } from "./event-task-model";

export { channelName };

type Text = (en: string, zh: string) => string;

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
