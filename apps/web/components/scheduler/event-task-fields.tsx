"use client";

/** What an event task waits for, in the form of a scheduled task: the kind of event,
 *  where to look, the filter, and a test that shows what is there now. */
import { useEffect, useRef, useState } from "react";
import { FlaskConical, FolderOpen } from "lucide-react";

import { cronWords } from "@/components/right-sidebar/running/running-format";
import { Button } from "@/components/ui/button";
import { Checkbox } from "@/components/ui/checkbox";
import { MotionDrawer } from "@/components/ui/disclosure-motion";
import { useFolderPicker } from "@/components/ui/folder-picker";
import { Input } from "@/components/ui/input";
import { SimpleSelect } from "@/components/ui/select";
import { Textarea } from "@/components/ui/textarea";
import { useTranslation } from "@/lib/i18n";
import { navigate } from "@/lib/nav/navigate";
import { EventAccountsDialog } from "./event-accounts-dialog";
import { readFolders, tryEvent } from "./event-task-api";
import {
  channelName, EVENT_KINDS, eventKindLabel, eventMissing, eventPayload, newEvent, REPOSITORY_EVENT_WORDS,
  type EventKind, type EventSources, type EventTrial, type TaskEvent,
} from "./event-task-model";
import styles from "./scheduler-page.module.css";

const ADD = "+";

/** Where mail or a calendar is read: an account, or a tool of a connected service. */
const sourceValue = (event: TaskEvent) =>
  event.account ? `account:${event.account}` : event.service ? `service:${event.service.server}` : "";

export function EventTaskFields({ event, cron, sources, failed, onEvent, onCron, onSourcesChanged }: {
  event: TaskEvent;
  cron: string;
  sources: EventSources | null;
  /** The sources could not be read. */
  failed: boolean;
  onEvent: (event: TaskEvent) => void;
  onCron: (cron: string) => void;
  onSourcesChanged: () => void;
}) {
  const { text, locale } = useTranslation();
  const zh = locale === "zh";
  const { pickFolder, folderPickerDialog } = useFolderPicker();
  const [adding, setAdding] = useState(false);
  const [more, setMore] = useState(false);
  const [trial, setTrial] = useState<EventTrial | null>(null);
  const [trying, setTrying] = useState(false);
  const [folders, setFolders] = useState<string[]>([]);
  const request = useRef<AbortController | null>(null);

  const change = (patch: Partial<TaskEvent>) => onEvent({ ...event, ...patch });
  // A result is of the event it was asked for.
  const asked = JSON.stringify(eventPayload(event));
  const [drawnAsked, setDrawnAsked] = useState(asked);
  if (drawnAsked !== asked) {
    setDrawnAsked(asked);
    setTrial(null);
    setTrying(false);
  }
  useEffect(() => () => request.current?.abort(), [asked]);
  // The mailbox's own folders, to choose from; without them the name can still be typed.
  const mailbox = event.kind === "mail" && more ? event.account : undefined;
  const [drawnMailbox, setDrawnMailbox] = useState(mailbox);
  if (drawnMailbox !== mailbox) {
    setDrawnMailbox(mailbox);
    setFolders([]);
  }
  useEffect(() => {
    if (!mailbox) return;
    const controller = new AbortController();
    readFolders(mailbox, zh, controller.signal).then(setFolders).catch(() => {});
    return () => controller.abort();
  }, [mailbox, zh]);

  async function attempt() {
    const controller = new AbortController();
    request.current = controller;
    setTrying(true);
    setTrial(null);
    try {
      const found = await tryEvent(eventPayload(event), zh, controller.signal);
      if (!controller.signal.aborted) setTrial(found);
    } catch (reason) {
      if (controller.signal.aborted) return;
      const said = reason instanceof Error ? reason.message : String(reason);
      setTrial({ items: [], passed_over: [], note: ["", ""], error: [said, said] });
    } finally {
      if (!controller.signal.aborted) setTrying(false);
    }
  }

  const missing = eventMissing(event, text);
  const accountKind = event.kind === "repository" ? "repository" : event.kind === "calendar" ? "calendar" : "mail";
  const accounts = (sources?.accounts ?? []).filter((row) => row.kind === accountKind);
  const services = sources?.services[event.kind === "mail" || event.kind === "calendar" ? event.kind : "service"] ?? [];
  const service = event.service && services.find((row) => row.name === event.service?.server);
  const usualCron = sources?.default_cron[event.kind];

  function choose(value: string) {
    if (value === ADD) { setAdding(true); return; }
    const [kind, ...name] = value.split(":");
    if (kind === "account") { change({ account: name.join(":"), service: undefined }); return; }
    const chosen = services.find((row) => row.name === name.join(":"));
    const tool = chosen?.tools[0];
    if (chosen && tool) change({ account: undefined, service: { server: chosen.name, tool: tool.name, arguments: tool.arguments } });
  }

  return <>
    <label>{text("What happens", "发生什么")}<SimpleSelect<EventKind> label={text("What happens", "发生什么")} className="w-full max-w-none" value={event.kind}
      onValueChange={(kind) => { onEvent(newEvent(kind, sources)); onCron(""); setMore(false); }}
      options={EVENT_KINDS.map((kind) => ({ value: kind, label: eventKindLabel(kind, text) }))} /></label>
    {failed && <p className={styles.error} role="alert">{text("The accounts and services could not be read. Open this form again.", "无法读取账号和服务，请重新打开此表单。")}</p>}

    {(event.kind === "mail" || event.kind === "calendar") && (
      accounts.length === 0 && services.length === 0 ? (
        <div className="flex flex-col items-start gap-[6px]">
          <p className={styles.calendarNote}>{event.kind === "mail"
            ? text("Read a mailbox with an app password. Gmail and Outlook can also be connected on the MCP page.", "使用应用专用密码（授权码）读取邮箱。Gmail 和 Outlook 也可以在 MCP 页面连接。")
            : text("Read a calendar from its iCalendar address. Google Calendar can also be connected on the MCP page.", "通过 iCalendar 地址读取日历。Google 日历也可以在 MCP 页面连接。")}</p>
          <Button type="button" variant="elevated" size="sm" disabled={!sources} onClick={() => setAdding(true)}>
            {event.kind === "mail" ? text("Add mailbox…", "添加邮箱…") : text("Add calendar…", "添加日历…")}
          </Button>
        </div>
      ) : (
        <label>{event.kind === "mail" ? text("Mailbox", "邮箱") : text("Calendar", "日历")}
          <SimpleSelect label={event.kind === "mail" ? text("Mailbox", "邮箱") : text("Calendar", "日历")} className="w-full max-w-none"
            value={sourceValue(event)} placeholder={text("Choose…", "请选择…")} onValueChange={choose} options={[
              ...accounts.map((row) => ({ value: `account:${row.id}`, label: row.name })),
              ...services.map((row) => ({ value: `service:${row.name}`, label: text(`${row.title} (connected service)`, `${row.title}（已连接的服务）`) })),
              { value: ADD, label: event.kind === "mail" ? text("Add mailbox…", "添加邮箱…") : text("Add calendar…", "添加日历…") },
            ]} /></label>
      )
    )}

    {event.kind === "service" && (services.length === 0 ? (
      <div className="flex flex-col items-start gap-[6px]">
        <p className={styles.calendarNote}>{text("No connected service has a tool that lists things.", "没有已连接的服务提供可列出内容的工具。")}</p>
        <Button type="button" variant="elevated" size="sm" onClick={() => navigate("/mcp")}>{text("Open the MCP page", "打开 MCP 页面")}</Button>
      </div>
    ) : (
      <label>{text("Service", "服务")}<SimpleSelect label={text("Service", "服务")} className="w-full max-w-none" value={sourceValue(event)}
        onValueChange={choose} options={services.map((row) => ({ value: `service:${row.name}`, label: row.title }))} /></label>
    ))}
    {event.service && service && <>
      <label>{text("Tool that lists the entries", "列出条目的工具")}<SimpleSelect label={text("Tool", "工具")} className="w-full max-w-none"
        contentClassName="max-w-[min(520px,90vw)]" value={event.service.tool}
        onValueChange={(name) => change({ service: { server: service.name, tool: name, arguments: service.tools.find((row) => row.name === name)?.arguments ?? {} } })}
        options={service.tools.map((tool) => ({ value: tool.name, label: tool.about ? `${tool.title} · ${tool.about}` : tool.title }))} /></label>
      <ArgumentsField key={`${service.name}/${event.service.tool}`} value={event.service.arguments}
        onChange={(value) => change({ service: { ...event.service!, arguments: value } })} />
    </>}

    {event.kind === "chat" && ((sources?.channels ?? []).length === 0 && sources ? (
      <div className="flex flex-col items-start gap-[6px]">
        <p className={styles.calendarNote}>{text("Telegram, WeChat, Discord, Slack, Feishu and DingTalk are connected in the settings.", "可在设置中连接 Telegram、微信、Discord、Slack、飞书和钉钉。")}</p>
        <Button type="button" variant="elevated" size="sm" onClick={() => navigate("/settings/channels")}>{text("Open channel settings", "打开渠道设置")}</Button>
      </div>
    ) : (
      <label>{text("Channel", "渠道")}<SimpleSelect label={text("Channel", "渠道")} className="w-full max-w-none" value={event.channel ?? ""}
        onValueChange={(channel) => change({ channel })}
        options={[...new Set((sources?.channels ?? []).map((row) => row.channel))].map((channel) => ({ value: channel, label: channelName(channel, text) }))} /></label>
    ))}

    {event.kind === "folder" && <>
      <label>{text("Folder", "文件夹")}
        <span className="flex gap-[6px]">
          <Input value={event.path ?? ""} onChange={(e) => change({ path: e.target.value })} />
          <Button type="button" variant="elevated" aria-label={text("Choose folder", "选择文件夹")} onClick={() => void pickFolder(event.path || undefined).then((path) => { if (path) change({ path }); })}>
            <FolderOpen aria-hidden />{text("Choose…", "选择…")}
          </Button>
        </span>
      </label>
      {/* one language: an example to type */}
      <label>{text("File names (optional)", "文件名（可选）")}<Input value={event.pattern ?? ""} placeholder="*.pdf, *.docx" onChange={(e) => change({ pattern: e.target.value })} /></label>
      <Check checked={!!event.subfolders} onChange={(subfolders) => change({ subfolders })} label={text("Include subfolders", "包含子文件夹")} />
      <Check checked={!!event.task_files} onChange={(task_files) => change({ task_files })} label={text("Also files that recurring, one-time and webhook tasks save", "也包括周期任务、单次任务和 webhook 任务保存的文件")} />
      <p className={styles.calendarNote}>{text("Files that this task and other tasks waiting for events save here start nothing. A command can write a file without a trace of who did it: have results saved in another folder, or name the files it waits for.",
        "此任务以及其他等待事件的任务保存在这里的文件不会启动运行。命令写入的文件可能无法判断来源：请将结果保存到其他文件夹，或限定文件名。")}</p>
    </>}

    {event.kind === "page" && <label>{text("Address", "网址")}<Input type="url" inputMode="url" value={event.url ?? ""} placeholder="https://example.com/news" onChange={(e) => change({ url: e.target.value })} /></label>}

    {event.kind === "repository" && <>
      <label>{text("Repository", "仓库")}<Input value={event.repository ?? ""} placeholder={text("owner/name, or a GitLab address", "owner/name，或 GitLab 项目地址")} onChange={(e) => change({ repository: e.target.value })} /></label>
      <div role="group" aria-label={text("Kinds of event", "事件种类")} className="grid grid-cols-2 gap-[8px]">
        {(sources?.repository_events ?? Object.keys(REPOSITORY_EVENT_WORDS)).map((name) => (
          <Check key={name} checked={event.events?.includes(name) ?? false} label={text(...(REPOSITORY_EVENT_WORDS[name] ?? [name, name]))}
            onChange={(on) => change({ events: on ? [...(event.events ?? []), name] : (event.events ?? []).filter((row) => row !== name) })} />
        ))}
      </div>
    </>}

    {event.kind === "calendar" && <>
      <label>{text("Minutes before it begins", "提前分钟数")}<Input type="number" min={0} max={1440} value={String(event.minutes_before ?? 10)}
        onChange={(e) => change({ minutes_before: Math.max(0, Math.min(1440, Math.round(Number(e.target.value) || 0))) })} /></label>
      <Check checked={!!event.all_day} onChange={(all_day) => change({ all_day })} label={text("Include all-day entries", "包含全天日程")} />
    </>}

    {(event.kind === "mail" || event.kind === "chat") && (
      <label>{text("From (optional)", "发送者（可选）")}<Input value={event.from ?? ""} placeholder={event.kind === "mail"
        ? text("boss@corp.com, @corp.com, or part of a name", "boss@corp.com、@corp.com 或姓名的一部分")
        : text("Part of a name or address", "姓名或地址的一部分")} onChange={(e) => change({ from: e.target.value })} /></label>
    )}
    {event.kind === "mail" && !!event.from && <p className={styles.calendarNote}>{text(
      "A sender can be forged. In Bypass mode the run sends and uploads without asking.",
      "发件人可以伪造。在 Bypass 模式下，运行发送和上传内容时不会询问。")}</p>}
    {event.kind === "mail" && <label>{text("Subject has (optional)", "主题包含（可选）")}<Input value={event.subject ?? ""} onChange={(e) => change({ subject: e.target.value })} /></label>}
    {event.kind !== "folder" && (
      <label>{text("Text has (optional)", "内容包含（可选）")}<Input value={event.contains ?? ""} placeholder={text("Any of these words, separated by commas", "其中任一词语，用逗号分隔")} onChange={(e) => change({ contains: e.target.value })} /></label>
    )}

    <div className="flex flex-wrap items-center gap-[8px]">
      <Button type="button" variant="elevated" size="sm" disabled={!!missing || trying} onClick={() => void attempt()}>
        <FlaskConical aria-hidden />{trying ? text("Looking…", "检查中…") : text("Test", "测试")}
      </Button>
      <Button type="button" variant="ghost" size="sm" aria-expanded={more} onClick={() => setMore(!more)}>{text("More options", "更多选项")}</Button>
      <span className={styles.calendarNote}>{missing || text("Shows what fits now; nothing is started.", "显示目前符合条件的内容，不会启动任务。")}</span>
    </div>
    {trial && <Trial trial={trial} text={text} zh={zh} />}

    <MotionDrawer open={more}>
      <div className="flex flex-col gap-[13px] pb-[2px]">
        {event.kind === "mail" && event.account && (folders.length > 0 ? (
          <label>{text("Mail folder", "邮件文件夹")}<SimpleSelect label={text("Mail folder", "邮件文件夹")} className="w-full max-w-none" value={event.mail_folder ?? "INBOX"}
            onValueChange={(mail_folder) => change({ mail_folder })} options={[...new Set([...folders, event.mail_folder ?? "INBOX"])].map((name) => ({ value: name, label: name === "INBOX" ? text("Inbox", "收件箱") : name }))} /></label>
        ) : (
          <label>{text("Mail folder", "邮件文件夹")}<Input value={event.mail_folder ?? ""} placeholder="INBOX" onChange={(e) => change({ mail_folder: e.target.value })} /></label>
        ))}
        {event.kind === "chat" && <label>{text("Only this chat (its ID)", "仅此对话（对话 ID）")}<Input value={event.chat ?? ""} onChange={(e) => change({ chat: e.target.value })} /></label>}
        {event.kind === "repository" && <>
          <label>{text("Branch, for commits and runs", "分支（用于提交和运行）")}<Input value={event.branch ?? ""} onChange={(e) => change({ branch: e.target.value })} /></label>
          <label>{text("Access token", "访问令牌")}<SimpleSelect label={text("Access token", "访问令牌")} className="w-full max-w-none" value={event.account ?? ""}
            onValueChange={(value) => { if (value === ADD) setAdding(true); else change({ account: value }); }} options={[
              { value: "", label: text("GitHub CLI sign-in, or the token of this server", "GitHub CLI 登录，或该服务器的令牌") },
              ...accounts.map((row) => ({ value: row.id, label: `${row.name} · ${row.host ?? ""}` })),
              { value: ADD, label: text("Add token…", "添加令牌…") },
            ]} /></label>
        </>}
        {usualCron && <label>{text("How often it looks (cron)", "检查频率（Cron）")}<Input value={cron} placeholder={usualCron} onChange={(e) => onCron(e.target.value)} />
          <span>{cronWords(cron.trim() || usualCron, text)}</span></label>}
        <label>{text("Most runs in an hour", "每小时最多运行次数")}<Input type="number" min={1} max={60} value={event.most_runs ? String(event.most_runs) : ""} placeholder={String(sources?.most_runs ?? 12)}
          onChange={(e) => change({ most_runs: e.target.value ? Math.max(1, Math.min(60, Math.round(Number(e.target.value) || 1))) : undefined })} />
          <span>{text("Events above the limit wait and share the next run.", "超过上限的事件会等待，并合并到下一次运行。")}</span></label>
      </div>
    </MotionDrawer>
    {folderPickerDialog}
    <EventAccountsDialog open={adding} onOpenChange={setAdding} sources={sources} addKind={accountKind}
      onChanged={(added) => { onSourcesChanged(); if (added) change({ account: added.id, service: undefined }); }} />
  </>;
}

function Check({ checked, onChange, label }: { checked: boolean; onChange: (checked: boolean) => void; label: string }) {
  return (
    <span className="flex items-center gap-[8px] text-fs-sm text-text-primary">
      <Checkbox checked={checked} aria-label={label} onCheckedChange={(value) => onChange(value === true)} />
      <span aria-hidden="true">{label}</span>
    </span>
  );
}

/** The tool's arguments as JSON; the event keeps the last valid ones. */
function ArgumentsField({ value, onChange }: { value: Record<string, unknown>; onChange: (value: Record<string, unknown>) => void }) {
  const { text } = useTranslation();
  const [written, setWritten] = useState(() => JSON.stringify(value, null, 1));
  const [wrong, setWrong] = useState(false);
  return (
    <label>{text("Arguments", "参数")}
      <Textarea className="resize-y font-mono" rows={3} value={written} aria-invalid={wrong} onChange={(e) => {
        setWritten(e.target.value);
        try {
          const parsed = JSON.parse(e.target.value || "{}") as unknown;
          if (!parsed || typeof parsed !== "object" || Array.isArray(parsed)) throw new SyntaxError();
          setWrong(false);
          onChange(parsed as Record<string, unknown>);
        } catch {
          setWrong(true);
        }
      }} />
      <span>{wrong ? text("Must be a JSON object; the last valid one is used.", "必须是 JSON 对象；目前使用上一个有效值。")
        : text("{now}, {now+24h} and {today} become the time of the check.", "{now}、{now+24h} 和 {today} 会替换为检查时的时间。")}</span>
    </label>
  );
}

function Trial({ trial, text, zh }: { trial: EventTrial; text: (en: string, zh: string) => string; zh: boolean }) {
  if (trial.error) return <p className={styles.error} role="alert">{trial.error[zh ? 1 : 0]}</p>;
  const note = trial.note[zh ? 1 : 0];
  return (
    <div role="status" className="flex flex-col gap-[4px] rounded-md bg-bg-secondary p-[10px] text-fs-sm">
      {note && <p className={styles.calendarNote}>{note}</p>}
      {trial.items.map((item, index) => (
        <p key={index} className="m-0 text-text-primary [overflow-wrap:anywhere]"><strong>{text("Fits", "符合")}</strong> {item.title}</p>
      ))}
      {trial.passed_over.map((row, index) => (
        <p key={`p${index}`} className="m-0 text-text-secondary [overflow-wrap:anywhere]">{text("Does not fit", "不符合")} {row.title} — {zh ? row.zh : row.en}</p>
      ))}
      {!note && trial.items.length === 0 && trial.passed_over.length === 0 && <p className={styles.calendarNote}>{text("Nothing is there now.", "目前没有内容。")}</p>}
    </div>
  );
}
