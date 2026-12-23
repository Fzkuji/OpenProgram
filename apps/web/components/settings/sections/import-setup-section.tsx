"use client";

/**
 * Settings → Import, first section: MCP servers, skills, commands,
 * instructions, memories and settings of the other agents on this computer
 * (/api/app-import), with the conversations not imported yet, brought over
 * in one step. What is new is ticked; secrets are named and copied only
 * where the person ticks them.
 */
import { ChevronRight } from "lucide-react";
import { useEffect, useId, useState } from "react";

import { Button } from "@/components/ui/button";
import { Checkbox } from "@/components/ui/checkbox";
import { DelayedLoading } from "@/components/ui/delayed-skeleton";
import { MotionDrawer } from "@/components/ui/disclosure-motion";
import { showToast } from "@/lib/format-utils/toast";
import { useTranslation } from "@/lib/i18n";
import { jsonFetch } from "@/lib/net/fetch-client";
import { refreshSettings, revalidateSettings, useSettingsData } from "@/lib/prefs/settings-cache";
import {
  byApp, IMPORT_KINDS, isChosen, offersSecrets,
  type ImportItem, type ImportNote, type ImportOutcome, type ImportScan,
} from "@/lib/settings/app-import";
import { APP_IMPORT_URL, SETTINGS_URL } from "@/lib/settings/settings-urls";
import { cn } from "@/lib/utils";
import { SettingsSection } from "../settings-ui";

type Text = (en: string, zh: string) => string;

function title(item: ImportItem, text: Text): string {
  if (item.kind !== "setting") return item.name;
  switch (item.detail) {
    case "output_style": return text(`Output style: ${item.name}`, `输出风格：${item.name}`);
    case "active_output_style": return text(`Use the output style ${item.name}`, `使用输出风格 ${item.name}`);
    case "vim_mode": return text("Vim mode in the message box", "消息输入框的 Vim 模式");
    case "permission_deny": return text("Commands and tools never allowed", "始终禁止的命令和工具");
    case "permission_ask": return text("Commands and tools to ask about", "需要询问的命令和工具");
    case "permission_allow": return text("Commands and tools allowed without asking", "无需询问即可运行的命令和工具");
    default: return item.name;
  }
}

function detail(item: ImportItem, text: Text): string {
  if (item.kind === "setting") return "";
  if (item.kind === "memory") return text(`${item.detail} memories`, `${item.detail} 条记忆`);
  return item.detail;
}

function noteText(note: ImportNote, text: Text): string {
  switch (note.code) {
    case "renamed": return text(`Another one has this name here. Added as ${note.name}.`, `这里已有同名的另一项，将以 ${note.name} 添加。`);
    case "changed": return text("Changed since the last import. Replaces that copy in AGENTS.md.", "上次导入后有改动，将替换 AGENTS.md 中的那份副本。");
    case "replaces": return text(`Replaces the present value: ${note.value}.`, `将替换当前的值：${note.value}。`);
    case "one_folder": return text(`Was only for ${note.folder}. Here it is for every project.`, `原来只用于 ${note.folder}，在这里用于所有项目。`);
    case "cwd": return text(`Was started in ${note.folder}. Here it starts in OpenProgram's own folder.`, `原来在 ${note.folder} 中启动，在这里从 OpenProgram 自己的文件夹启动。`);
    case "off": return text("Switched off there, and here.", "在原应用中已停用，在这里也停用。");
    case "sign_in": return text("If it needs a sign-in, set its authentication to OAuth on the MCP page.", "如果需要登录，请在 MCP 页面把身份验证设为 OAuth。");
    case "size": return text(`AGENTS.md grows to ${note.kilobytes} KB. ${note.limit} KB of all instructions reach the model.`, `AGENTS.md 将增至 ${note.kilobytes} KB，所有指令合计只有 ${note.limit} KB 会发给模型。`);
    case "rules": {
      const rules = note.rules.join(", ");
      return note.left_out
        ? text(`${rules}. Not copied: ${note.left_out} for other tools.`, `${rules}。未复制：${note.left_out} 条针对其他工具的规则。`)
        : rules;
    }
  }
}

export interface PendingConversations {
  app: string;
  label: string;
  paths: string[];
}

export function ImportSetupSection({
  conversations,
  importConversations,
}: {
  /** The conversations not imported yet, by app. */
  conversations: PendingConversations[];
  importConversations: (paths: string[]) => Promise<void>;
}) {
  const { text } = useTranslation();
  const scan = useSettingsData<ImportScan>(APP_IMPORT_URL);
  const [picks, setPicks] = useState<Record<string, boolean>>({});
  const [secrets, setSecrets] = useState<Record<string, boolean>>({});
  const [chats, setChats] = useState<Record<string, boolean>>({});
  const [failed, setFailed] = useState<Record<string, string>>({});
  const [busy, setBusy] = useState(false);

  // The other apps change their files on their own: look again on every visit.
  useEffect(() => { void revalidateSettings(APP_IMPORT_URL); }, []);

  if (!scan) {
    return (
      <SettingsSection title={text("Setup of other apps", "其他应用的配置")}>
        <DelayedLoading delayMs={180} rows={3} />
      </SettingsSection>
    );
  }

  const groups = byApp(scan.items);
  for (const { app, label, paths } of conversations) {
    if (paths.length && !groups.some((g) => g.app === app)) groups.push({ app, label, items: [] });
  }
  const chosen = scan.items.filter((item) => isChosen(item, picks));
  const chosenChats = conversations.filter(({ app, paths }) => chats[app] && paths.length);
  const chatPaths = chosenChats.flatMap(({ paths }) => paths);
  const count = chosen.length + chosenChats.length;

  async function bringOver() {
    setBusy(true);
    setFailed({});
    try {
      // First: they register the projects whose memories follow.
      if (chatPaths.length) await importConversations(chatPaths);
      if (chosen.length) {
        const { results } = await jsonFetch<ImportOutcome>(APP_IMPORT_URL, {
          method: "POST",
          body: JSON.stringify({
            items: chosen.map((item) => item.id),
            with_secrets: chosen.filter((item) => offersSecrets(item) && secrets[item.id]).map((item) => item.id),
          }),
        });
        const added = results.filter((r) => r.status === "added").length;
        const errors = results.filter((r) => r.status === "failed");
        setFailed(Object.fromEntries(errors.map((r) => [r.id, r.error ?? ""])));
        showToast(errors.length
          ? text(`Imported ${added}. ${errors.length} failed.`, `已导入 ${added} 项，${errors.length} 项失败。`)
          : text(`Imported ${added}`, `已导入 ${added} 项`), errors.length ? { tone: "warn" } : {});
      }
      setChats({});
      setPicks({});
      setSecrets({});
    } catch {
      showToast(text("Couldn't import. Try again.", "导入失败，请重试。"), { tone: "error" });
    } finally {
      await Promise.all([refreshSettings(APP_IMPORT_URL), refreshSettings(SETTINGS_URL)]);
      setBusy(false);
    }
  }

  return (
    <SettingsSection
      title={text("Setup of other apps", "其他应用的配置")}
      description={text(
        "MCP servers, skills, commands, instructions, memories and settings from Claude Code, Codex, Cursor, Antigravity and Hermes. They are copied; the other apps' files are not changed.",
        "Claude Code、Codex、Cursor、Antigravity 和 Hermes 的 MCP 服务器、技能、命令、指令、记忆和设置。只复制，不改动其他应用的文件。",
      )}
      action={count || busy ? (
        <Button disabled={busy} onClick={() => void bringOver()}>
          {busy ? text("Importing…", "正在导入…") : text(`Import selected (${count})`, `导入所选（${count}）`)}
        </Button>
      ) : null}
    >
      {groups.map((group) => {
        const pending = conversations.find(({ app }) => app === group.app)?.paths ?? [];
        return (
          <AppGroup
            key={group.app}
            label={group.label}
            items={group.items}
            conversations={pending.length}
            chats={Boolean(chats[group.app])}
            onChats={(on) => setChats((c) => ({ ...c, [group.app]: on }))}
            picks={picks}
            onPick={(ids, on) => setPicks((p) => ({ ...p, ...Object.fromEntries(ids.map((id) => [id, on])) }))}
            secrets={secrets}
            onSecrets={(id, on) => setSecrets((s) => ({ ...s, [id]: on }))}
            failed={failed}
            busy={busy}
          />
        );
      })}
      {groups.length ? null : (
        <p className="py-4 text-fs-base text-text-muted">
          {text("Nothing to bring over was found on this computer.", "这台电脑上没有找到可以导入的配置。")}
        </p>
      )}
      {scan.unreadable.map(({ app, path }) => (
        <p key={app + path} className="py-3 text-fs-base text-text-muted">
          {path
            ? text(`Couldn't read ${path}.`, `无法读取 ${path}。`)
            : text(`Couldn't read all of ${app}.`, `无法完整读取 ${app}。`)}
        </p>
      ))}
    </SettingsSection>
  );
}

function AppGroup({
  label, items, conversations, chats, onChats, picks, onPick, secrets, onSecrets, failed, busy,
}: {
  label: string;
  items: ImportItem[];
  conversations: number;
  chats: boolean;
  onChats: (on: boolean) => void;
  picks: Record<string, boolean>;
  onPick: (ids: string[], on: boolean) => void;
  secrets: Record<string, boolean>;
  onSecrets: (id: string, on: boolean) => void;
  failed: Record<string, string>;
  busy: boolean;
}) {
  const { text } = useTranslation();
  const [open, setOpen] = useState(false);
  const drawer = useId();
  const offeredItems = items.filter((item) => item.state !== "present");
  const ticked = offeredItems.filter((item) => isChosen(item, picks)).length + (chats ? 1 : 0);
  const offered = offeredItems.length + (conversations ? 1 : 0);
  const counts = [
    offered ? text(`${ticked} of ${offered} selected`, `已选 ${ticked}/${offered}`) : text("Nothing new", "没有新内容"),
    ...(items.length > offeredItems.length
      ? [text(`${items.length - offeredItems.length} already here`, `${items.length - offeredItems.length} 项已在这里`)]
      : []),
  ].join(" · ");
  return (
    <div className="py-2">
      <div className="flex items-center gap-3">
        <Checkbox
          aria-label={text(`Select everything from ${label}`, `选择 ${label} 的全部内容`)}
          checked={offered > 0 && ticked === offered}
          disabled={busy || !offered}
          onCheckedChange={(on) => {
            onPick(offeredItems.map((item) => item.id), on === true);
            if (conversations) onChats(on === true);
          }}
        />
        <Button
          variant="ghost"
          className="min-w-0 flex-1 justify-between"
          aria-expanded={open}
          aria-controls={drawer}
          onClick={() => setOpen(!open)}
        >
          <span className="flex min-w-0 items-baseline gap-2">
            <span className="text-text-primary">{label}</span>
            <span className="truncate text-fs-xs text-text-muted">{counts}</span>
          </span>
          <ChevronRight className={cn("op-disclosure-chev", open && "rotate-90")} aria-hidden="true" />
        </Button>
      </div>
      <MotionDrawer open={open} id={drawer}>
        <div className="flex flex-col gap-4 py-3 pl-7">
          {conversations ? (
            <label className="flex items-center gap-3 text-fs-base text-text-primary">
              <Checkbox checked={chats} disabled={busy} onCheckedChange={(on) => onChats(on === true)} />
              {text(`Conversations (${conversations} new)`, `对话（${conversations} 个新的）`)}
            </label>
          ) : null}
          {IMPORT_KINDS.map(({ id, en, zh }) => {
            const rows = items.filter((item) => item.kind === id);
            return rows.length ? (
              <div key={id} className="flex flex-col gap-3">
                <h4 className="text-fs-xs font-medium text-text-muted">{text(en, zh)}</h4>
                {rows.map((item) => (
                  <ItemRow
                    key={item.id}
                    item={item}
                    chosen={isChosen(item, picks)}
                    onPick={(on) => onPick([item.id], on)}
                    withSecrets={Boolean(secrets[item.id])}
                    onSecrets={(on) => onSecrets(item.id, on)}
                    error={failed[item.id]}
                    busy={busy}
                  />
                ))}
              </div>
            ) : null;
          })}
        </div>
      </MotionDrawer>
    </div>
  );
}

function ItemRow({
  item, chosen, onPick, withSecrets, onSecrets, error, busy,
}: {
  item: ImportItem;
  chosen: boolean;
  onPick: (on: boolean) => void;
  withSecrets: boolean;
  onSecrets: (on: boolean) => void;
  error?: string;
  busy: boolean;
}) {
  const { text } = useTranslation();
  const present = item.state === "present";
  const names = item.secrets.join(", ");
  const lines = present ? [] : [
    ...item.notes.map((note) => noteText(note, text)),
    ...(item.same_as ? [text(`The same as in ${item.same_as}.`, `与 ${item.same_as} 中的相同。`)] : []),
    ...(item.missing.length
      ? [text(
        `Added switched off: ${item.missing.join(", ")} has no value on this computer.`,
        `将以停用状态添加：${item.missing.join("、")} 在这台电脑上没有值。`,
      )]
      : []),
    ...(names && item.kind === "memory"
      ? [text(`Left out as a secret: ${names}.`, `作为密钥不复制：${names}。`)]
      : []),
  ];
  return (
    <div className="flex flex-col gap-1">
      <label className="flex items-start gap-3">
        <Checkbox
          className="mt-0.5"
          checked={chosen}
          disabled={busy || present}
          onCheckedChange={(on) => onPick(on === true)}
        />
        <span className="flex min-w-0 flex-1 flex-col gap-0.5" title={item.source}>
          <span className={cn("truncate text-fs-base", present ? "text-text-muted" : "text-text-primary")}>
            {title(item, text)}
          </span>
          {detail(item, text) ? (
            <span className="truncate text-fs-xs text-text-muted">{detail(item, text)}</span>
          ) : null}
          {lines.map((line) => <span key={line} className="text-fs-xs text-text-muted">{line}</span>)}
        </span>
        {present ? <span className="shrink-0 text-fs-xs text-text-muted">{text("Already here", "已在这里")}</span> : null}
      </label>
      {offersSecrets(item) && chosen ? (
        <label className="flex items-start gap-3 pl-7 text-fs-xs text-text-muted">
          <Checkbox checked={withSecrets} disabled={busy} onCheckedChange={(on) => onSecrets(on === true)} />
          {item.kind === "mcp"
            ? text(
              `Also copy the secret: ${names}. Without it the server is added switched off.`,
              `同时复制密钥：${names}。不复制时，服务器以停用状态添加。`,
            )
            : text(
              `Also copy the secret in: ${names}. Without it the place is marked [secret removed].`,
              `同时复制其中的密钥：${names}。不复制时，该处标为 [secret removed]。`,
            )}
        </label>
      ) : null}
      {error !== undefined ? (
        <p role="alert" className="pl-7 text-fs-xs text-destructive">
          {text(`Not imported: ${error}`, `未导入：${error}`)}
        </p>
      ) : null}
    </div>
  );
}
