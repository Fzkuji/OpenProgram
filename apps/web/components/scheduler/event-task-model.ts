/** Tasks that start when something happens: their form, their words and what they sent back.
 *  The server's side is `runtime/scheduler/event_sources` (fields) and `event_tasks` (states). */
type Text = (en: string, zh: string) => string;

export type EventKind = "mail" | "calendar" | "chat" | "folder" | "page" | "repository" | "service";

export interface EventService {
  server: string;
  tool: string;
  arguments: Record<string, unknown>;
}

/** What a task waits for, as the server keeps it: absent fields are empty. */
export interface TaskEvent {
  kind: EventKind;
  account?: string;
  service?: EventService;
  mail_folder?: string;
  from?: string;
  subject?: string;
  contains?: string;
  minutes_before?: number;
  all_day?: boolean;
  channel?: string;
  chat?: string;
  path?: string;
  pattern?: string;
  subfolders?: boolean;
  /** Also files that recurring, one-time and webhook tasks save. */
  task_files?: boolean;
  url?: string;
  repository?: string;
  events?: string[];
  branch?: string;
  most_runs?: number;
}

export interface EventAccount {
  id: string;
  kind: "mail" | "calendar" | "repository";
  name: string;
  user?: string;
  host?: string;
  port?: number;
}

export interface ServiceTool {
  name: string;
  title: string;
  about: string;
  fits: boolean;
  arguments: Record<string, unknown>;
}

export interface ConnectedService {
  name: string;
  title: string;
  tools: ServiceTool[];
}

export interface EventSources {
  accounts: EventAccount[];
  mail_providers: Record<string, { host: string; port: number; password: boolean; help: string }>;
  services: Record<"mail" | "calendar" | "service", ConnectedService[]>;
  channels: Array<{ channel: string; account: string }>;
  default_cron: Record<EventKind, string | null>;
  most_runs: number;
  repository_events: string[];
}

export interface EventActivity {
  at: number;
  what: "baseline" | "started" | "passed" | "held" | "dropped" | "refused" | "failed" | "gap";
  en: string;
  zh: string;
  count: number;
  title?: string;
  titles?: string[];
}

export interface EventState {
  checked_at: number | null;
  last_event?: number | null;
  error: [string, string] | null;
  next_check: number | null;
  waiting: number;
  held_until: number | null;
  runs_last_hour: number;
  most_runs: number;
  activity: EventActivity[] | null;
  last_started?: number | null;
  busy?: boolean;
  started_now?: number;
}

export interface EventTrial {
  items: Array<{ title: string; text: string; at: number | null }>;
  passed_over: Array<{ title: string; en: string; zh: string }>;
  note: [string, string];
  error: [string, string] | null;
}

export const EVENT_KINDS: EventKind[] = ["mail", "calendar", "chat", "folder", "page", "repository", "service"];

export function eventKindLabel(kind: EventKind, text: Text): string {
  switch (kind) {
    case "mail": return text("New mail", "新邮件");
    case "calendar": return text("Calendar entry about to begin", "日程即将开始");
    case "chat": return text("Chat message", "聊天消息");
    case "folder": return text("New file in a folder", "文件夹中的新文件");
    case "page": return text("Web page changes", "网页发生变化");
    case "repository": return text("GitHub or GitLab", "GitHub 或 GitLab");
    case "service": return text("Connected service (MCP)", "已连接的服务（MCP）");
  }
}

export const REPOSITORY_EVENT_WORDS: Record<string, [string, string]> = {
  issue: ["Issues", "议题"], pull_request: ["Pull requests", "拉取请求"], comment: ["Comments", "评论"],
  release: ["Releases", "发行版"], push: ["Commits", "提交"], failed_run: ["Failed runs", "失败的运行"],
};

const CHANNEL_NAMES: Record<string, [string, string]> = {
  telegram: ["Telegram", "Telegram"], wechat: ["WeChat", "微信"], discord: ["Discord", "Discord"], slack: ["Slack", "Slack"],
};
export const channelName = (channel: string, text: Text) => text(...(CHANNEL_NAMES[channel] ?? [channel, channel]));

/** The event of a new form: the first account or service there is, so that one click less is needed. */
export function newEvent(kind: EventKind, sources: EventSources | null): TaskEvent {
  if (kind === "mail" || kind === "calendar") {
    const account = sources?.accounts.find((row) => row.kind === kind);
    const service = sources?.services[kind].find((row) => row.tools[0]?.fits);
    const tool = service?.tools[0];
    return {
      kind, ...(kind === "calendar" ? { minutes_before: 10 } : {}),
      ...(account ? { account: account.id } : service && tool
        ? { service: { server: service.name, tool: tool.name, arguments: tool.arguments } } : {}),
    };
  }
  if (kind === "chat") return { kind, channel: sources?.channels[0]?.channel ?? "" };
  if (kind === "repository") return { kind, events: ["issue", "pull_request"] };
  if (kind === "service") {
    const service = sources?.services.service[0];
    const tool = service?.tools[0];
    return { kind, ...(service && tool ? { service: { server: service.name, tool: tool.name, arguments: tool.arguments } } : {}) };
  }
  return { kind };
}

/** What the server is sent: no empty fields. */
export function eventPayload(event: TaskEvent): TaskEvent {
  return Object.fromEntries(Object.entries(event).filter(([, value]) =>
    value !== undefined && value !== "" && value !== false && !(Array.isArray(value) && value.length === 0))) as unknown as TaskEvent;
}

/** What still has to be filled in before the event can be tried or saved, or "" when nothing. */
export function eventMissing(event: TaskEvent, text: Text): string {
  switch (event.kind) {
    case "mail": return event.account || event.service ? "" : text("Add a mailbox first.", "请先添加邮箱。");
    case "calendar": return event.account || event.service ? "" : text("Add a calendar first.", "请先添加日历。");
    case "chat": return event.channel ? "" : text("Connect a chat channel first.", "请先连接聊天渠道。");
    case "folder": return event.path?.trim() ? "" : text("Choose a folder.", "请选择文件夹。");
    case "page": return event.url?.trim() ? "" : text("Enter the page's address.", "请填写网页地址。");
    case "repository":
      return !event.repository?.trim() ? text("Enter the repository.", "请填写仓库。")
        : event.events?.length ? "" : text("Choose at least one kind of event.", "请至少选择一种事件。");
    case "service": return event.service ? "" : text("Connect a service on the MCP page first.", "请先在 MCP 页面连接服务。");
  }
}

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

export function activityWords(row: EventActivity, text: Text): string {
  const count = row.count > 1 ? text(` (${row.count} times)`, `（${row.count} 次）`) : "";
  switch (row.what) {
    case "baseline": return text("Began waiting", "开始等待");
    case "started": return row.count > 1
      ? text(`Started a run for ${row.count} events`, `为 ${row.count} 个事件启动了运行`)
      : row.en ? text("Run started by hand", "手动启动了运行") : text("Started a run", "启动了运行");
    case "passed": return row.title ? text("Started nothing", "未启动运行") : text(`${row.count} more started nothing`, `另有 ${row.count} 个未启动运行`);
    case "held": return text("Waiting to run", "等待运行") + count;
    case "dropped": return text(`Left out ${row.count}`, `略去 ${row.count} 个`);
    case "refused": return text("Run could not start", "无法启动运行") + count;
    case "failed": return text("Check failed", "检查失败") + count;
    case "gap": return text("Was off or asleep", "曾关闭或睡眠");
  }
}

/** The second line of a row: which events, and why. */
export function activityDetail(row: EventActivity, text: Text): string {
  const titles = row.title ?? row.titles?.join("; ") ?? "";
  const why = row.what === "started" ? "" : text(row.en, row.zh);
  return [titles, why].filter(Boolean).join(" — ");
}
