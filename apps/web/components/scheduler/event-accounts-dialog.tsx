"use client";

/** The mailboxes, calendar addresses and repository tokens that event tasks read:
 *  the list, and the form that adds or changes one. The server checks an account
 *  before it keeps it, and never gives a secret back. */
import { type FormEvent, useState } from "react";
import { CalendarDays, GitBranch, Mail, Pencil, Trash2 } from "lucide-react";

import { Button } from "@/components/ui/button";
import { confirmAction } from "@/components/ui/confirm-dialog";
import { Dialog, DialogContent, DialogDescription, DialogFooter, DialogHeader, DialogTitle } from "@/components/ui/dialog";
import { Input } from "@/components/ui/input";
import { ManageIconButton, ManageRow } from "@/components/ui/manage-page";
import { SecretInput } from "@/components/ui/secret-input";
import { SimpleSelect } from "@/components/ui/select";
import { useTranslation } from "@/lib/i18n";
import { navigate } from "@/lib/nav/navigate";
import { removeAccount, saveAccount } from "./event-task-api";
import type { EventAccount, EventSources } from "./event-task-model";
import styles from "./scheduler-page.module.css";

type AccountKind = EventAccount["kind"];
const EMPTY = { name: "", user: "", host: "", port: "", secret: "" };
const ICONS = { mail: Mail, calendar: CalendarDays, repository: GitBranch };

function kindLabel(kind: AccountKind, text: (en: string, zh: string) => string) {
  return kind === "mail" ? text("Mailbox", "邮箱") : kind === "calendar" ? text("Calendar", "日历") : text("GitHub or GitLab token", "GitHub 或 GitLab 令牌");
}

export function EventAccountsDialog({ open, onOpenChange, sources, onChanged, addKind = null }: {
  open: boolean;
  onOpenChange: (open: boolean) => void;
  sources: EventSources | null;
  /** The accounts changed; `added` is a new one, which the event form then selects. */
  onChanged: (added?: EventAccount) => void;
  /** Open on the form for a new account of this kind. */
  addKind?: AccountKind | null;
}) {
  const { text, locale } = useTranslation();
  const zh = locale === "zh";
  const [kind, setKind] = useState<AccountKind | null>(null);
  const [editing, setEditing] = useState<EventAccount | null>(null);
  const [fields, setFields] = useState(EMPTY);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState("");

  function begin(next: AccountKind | null, account: EventAccount | null = null) {
    setKind(next);
    setEditing(account);
    setFields(account ? { name: account.name, user: account.user ?? "", host: account.host ?? "", port: String(account.port ?? ""), secret: "" } : EMPTY);
    setError("");
  }
  const [begun, setBegun] = useState<{ addKind: AccountKind | null } | null>(null);
  if (open ? begun?.addKind !== addKind : begun) {
    setBegun(open ? { addKind } : null);
    if (open) begin(addKind);
  }

  const accounts = sources?.accounts ?? [];
  const provider = kind === "mail" ? sources?.mail_providers[fields.user.split("@")[1]?.trim().toLowerCase() ?? ""] : undefined;
  const noPassword = provider?.password === false && !fields.host;
  const askServer = kind === "mail" && !!editing || (kind === "mail" && !provider && /@[^@]+\.[^@.]+$/.test(fields.user));
  // A kept password or token is not sent to a server it was not entered for.
  const otherServer = !!editing && kind !== "calendar" && !!fields.host.trim() && fields.host.trim() !== (editing.host ?? "");
  const kept = otherServer ? text("Enter it for the new server", "请为新服务器填写") : editing ? text("Unchanged", "保持不变") : "";
  const ready = !noPassword && (editing && !otherServer || fields.secret) && (kind !== "mail" || fields.user.trim());

  async function submit(event: FormEvent) {
    event.preventDefault();
    event.stopPropagation(); // the task's form is behind this dialog
    if (!kind || !ready || busy) return;
    setBusy(true);
    setError("");
    try {
      const saved = await saveAccount(editing?.id ?? null, { kind, ...fields, port: fields.port ? Number(fields.port) : undefined }, zh);
      onChanged(editing ? undefined : saved);
      if (addKind) onOpenChange(false);
      else begin(null);
    } catch (reason) {
      setError(reason instanceof Error ? reason.message : String(reason));
    } finally {
      setBusy(false);
    }
  }

  async function remove(account: EventAccount) {
    const sure = await confirmAction({
      title: text("Remove account", "移除账号"),
      description: text(
        `“${account.name}” and its password or token are deleted from this computer. Tasks that read it fail their checks until you choose another account.`,
        `将从本机删除“${account.name}”及其密码或令牌。使用它的任务在另选账号之前将无法完成检查。`),
      confirmLabel: text("Remove", "移除"),
      destructive: true,
    });
    if (!sure) return;
    try {
      await removeAccount(account.id, zh);
      onChanged();
    } catch (reason) {
      setError(reason instanceof Error ? reason.message : String(reason));
    }
  }

  return (
    <Dialog open={open} onOpenChange={(next) => { if (!busy) onOpenChange(next); }}>
      <DialogContent className="flex max-h-[86vh] flex-col overflow-hidden sm:max-w-[460px]">
        <DialogHeader>
          <DialogTitle>{kind
            ? editing ? text("Change account", "更改账号") : text("Add account", "添加账号")
            : text("Accounts for event tasks", "事件任务的账号")}</DialogTitle>
          <DialogDescription>{kind ? kindLabel(kind, text) : text(
            "Tasks that start on events read these. Passwords and tokens stay on this computer, encrypted, and are not given to the agent.",
            "由事件启动的任务会读取这些账号。密码和令牌加密保存在本机，不会提供给 Agent。")}</DialogDescription>
        </DialogHeader>
        {kind ? (
          <form id="event-account-form" onSubmit={submit} className={`${styles.form} flex min-h-0 flex-1 flex-col gap-[13px] overflow-y-auto px-0.5 pr-1`}>
            {kind === "mail" && <>
              <label>{text("Mail address", "邮箱地址")}
                <Input type="email" autoComplete="off" value={fields.user} placeholder="you@example.com" onChange={(e) => setFields({ ...fields, user: e.target.value })} />
              </label>
              {noPassword ? (
                <p className={styles.calendarNote} role="status">
                  {text("Microsoft takes no password from mail programs. Connect the mailbox as a service on the MCP page; the task can then read it from there. ",
                    "Microsoft 不接受邮件程序使用密码登录。请在 MCP 页面把邮箱作为服务连接，之后任务即可从该服务读取。")}
                  <Button type="button" variant="link" size="sm" onClick={() => { onOpenChange(false); navigate("/mcp"); }}>{text("Open the MCP page", "打开 MCP 页面")}</Button>
                </p>
              ) : <>
                <label>{text("App password", "应用专用密码（授权码）")}
                  <SecretInput value={fields.secret} placeholder={kept} onChange={(e) => setFields({ ...fields, secret: e.target.value })} />
                </label>
                <p className={styles.calendarNote}>
                  {text("A separate password that your mail provider creates for one program, not the password you sign in with. IMAP must be turned on in the mailbox's settings. ",
                    "由邮箱提供方为单个程序生成的密码，不是你的登录密码。邮箱设置中需要开启 IMAP。")}
                  {provider?.help && <a className="underline" href={provider.help} target="_blank" rel="noreferrer">{text("How to create one", "如何生成")}</a>}
                </p>
              </>}
              {askServer && (
                <div className="flex gap-[8px]">
                  <label className="min-w-0 flex-1">{text("IMAP server", "IMAP 服务器")}
                    <Input value={fields.host} placeholder="imap.example.com" onChange={(e) => setFields({ ...fields, host: e.target.value })} />
                  </label>
                  <label className="w-[96px]">{text("Port", "端口")}
                    <Input inputMode="numeric" value={fields.port} placeholder="993" onChange={(e) => setFields({ ...fields, port: e.target.value })} />
                  </label>
                </div>
              )}
            </>}
            {kind === "calendar" && <>
              <label>{text("iCalendar address (.ics)", "iCalendar 地址（.ics）")}
                <SecretInput value={fields.secret} placeholder={editing ? text("Unchanged", "保持不变") : "https://…/basic.ics"} onChange={(e) => setFields({ ...fields, secret: e.target.value })} />
              </label>
              <p className={styles.calendarNote}>{text(
                "Google Calendar: Settings → your calendar → Secret address in iCal format. Outlook: Settings → Calendar → Shared calendars → Publish a calendar → ICS. iCloud: share the calendar as a public calendar. Whoever has this address can read the calendar.",
                "Google 日历：设置 → 你的日历 → iCal 格式的秘密地址。Outlook：设置 → 日历 → 共享日历 → 发布日历 → ICS。iCloud：将日历共享为公开日历。拥有该地址的人都可以查看日历。")}</p>
            </>}
            {kind === "repository" && <>
              <label>{text("Server", "服务器")}
                <Input value={fields.host} placeholder="https://github.com" onChange={(e) => setFields({ ...fields, host: e.target.value })} />
              </label>
              <label>{text("Access token", "访问令牌")}
                <SecretInput value={fields.secret} placeholder={kept} onChange={(e) => setFields({ ...fields, secret: e.target.value })} />
              </label>
              <p className={styles.calendarNote}>{text(
                "Reading is enough: on GitHub a fine-grained token with read access to the repository's contents, issues, pull requests and actions; on GitLab the scope read_api. With the GitHub CLI signed in on this computer, or for a public repository, no token is needed.",
                "只需读取权限：GitHub 使用细粒度令牌，授予仓库内容、议题、拉取请求和 Actions 的读取权限；GitLab 使用 read_api 范围。本机已登录 GitHub CLI，或仓库为公开时，不需要令牌。")}</p>
            </>}
            <label>{text("Name (optional)", "名称（可选）")}<Input value={fields.name} onChange={(e) => setFields({ ...fields, name: e.target.value })} /></label>
          </form>
        ) : (
          <div className="flex min-h-0 flex-1 flex-col gap-[2px] overflow-y-auto">
            {accounts.length === 0 && <p className={styles.calendarNote}>{text("No accounts yet.", "还没有账号。")}</p>}
            {accounts.map((account) => {
              const Icon = ICONS[account.kind];
              return <ManageRow key={account.id} icon={<Icon />} name={account.name} description={[kindLabel(account.kind, text), account.host].filter(Boolean).join(" · ")}
                actions={<>
                  <ManageIconButton label={text(`Change ${account.name}`, `更改 ${account.name}`)} tooltip={text("Change", "更改")} onClick={() => begin(account.kind, account)}><Pencil /></ManageIconButton>
                  <ManageIconButton danger label={text(`Remove ${account.name}`, `移除 ${account.name}`)} tooltip={text("Remove", "移除")} onClick={() => void remove(account)}><Trash2 /></ManageIconButton>
                </>} />;
            })}
          </div>
        )}
        {error && <div className={styles.error} role="alert">{error}</div>}
        <DialogFooter>
          {kind ? <>
            <Button variant="elevated" disabled={busy} onClick={() => { if (addKind) onOpenChange(false); else begin(null); }}>{text("Cancel", "取消")}</Button>
            <Button type="submit" form="event-account-form" disabled={busy || !ready}>{busy
              ? text("Checking…", "检查中…") : editing ? text("Save", "保存") : text("Check and add", "检查并添加")}</Button>
          </> : <>
            <SimpleSelect<AccountKind | ""> className="w-auto sm:mr-auto" aria-label={text("Add account", "添加账号")} value="" onValueChange={(value) => { if (value) begin(value); }}
              options={[{ value: "", label: text("Add account…", "添加账号…"), disabled: true },
                ...(["mail", "calendar", "repository"] as const).map((value) => ({ value, label: kindLabel(value, text) }))]} />
            <Button onClick={() => onOpenChange(false)}>{text("Done", "完成")}</Button>
          </>}
        </DialogFooter>
      </DialogContent>
    </Dialog>
  );
}
