"use client";

/**
 * Settings → Import, first section: the setup of the other agents on this
 * computer (/api/app-import) and what the folders of projects hold for them,
 * with the conversations not imported yet, brought over in one step. What is
 * new or changed is ticked; secrets are named and copied only where the
 * person ticks them. Each item has a preview (import-item-row.tsx), and an
 * import is reported and can be undone (import-history.tsx).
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
import { refreshSettings, revalidateSettings, useSettingsData, useSettingsFailure } from "@/lib/prefs/settings-cache";
import {
  byApp, IMPORT_KINDS, isChosen, offersSecrets, unrecordedConversations, type ImportGroup, type ImportOutcome, type ImportScan,
} from "@/lib/settings/app-import";
import { APP_IMPORT_HISTORY_URL, APP_IMPORT_URL, SETTINGS_URL } from "@/lib/settings/settings-urls";
import { cn } from "@/lib/utils";
import { ReadFailed } from "../read-failed";
import { SettingsSection } from "../settings-ui";
import { ImportHistory, ImportReport, useImportUndo } from "./import-history";
import { ItemRow } from "./import-item-row";
import { failureText, leftOutText } from "./import-words";

export interface PendingConversations {
  app: string;
  label: string;
  paths: string[];
}

export function ImportSetupSection({
  conversations,
  importConversations,
  refreshConversations = () => {},
}: {
  /** The conversations not imported yet, by app. */
  conversations: PendingConversations[];
  /** Imports them and answers with the sessions it made. */
  importConversations: (paths: string[]) => Promise<string[]>;
  /** Looks for conversations again, after an undo. */
  refreshConversations?: () => Promise<void> | void;
}) {
  const { text } = useTranslation();
  const scan = useSettingsData<ImportScan>(APP_IMPORT_URL);
  const failure = useSettingsFailure(APP_IMPORT_URL);
  const [picks, setPicks] = useState<Record<string, boolean>>({});
  const [secrets, setSecrets] = useState<Record<string, boolean>>({});
  const [chats, setChats] = useState<Record<string, boolean>>({});
  const [failed, setFailed] = useState<Record<string, string>>({});
  const [busy, setBusy] = useState(false);
  const [outcome, setOutcome] = useState<{ answer: ImportOutcome; conversations: number } | null>(null);
  /** Brought before, but in no import yet (`unrecordedConversations`). */
  const [unrecorded, setUnrecorded] = useState(unrecordedConversations.read);
  const { undo, undoing } = useImportUndo(refreshConversations);

  // The other apps change their files on their own: look again on every visit.
  useEffect(() => { void revalidateSettings(APP_IMPORT_URL); void revalidateSettings(APP_IMPORT_HISTORY_URL); }, []);

  if (!scan) {
    return (
      <SettingsSection title={text("Setup of other apps", "其他应用的配置")}>
        {failure ? (
          <ReadFailed url={APP_IMPORT_URL} reason={failure}>
            {text("Couldn't look for the setup of other apps.", "无法查找其他应用的配置。")}
          </ReadFailed>
        ) : <DelayedLoading delayMs={180} rows={3} />}
      </SettingsSection>
    );
  }

  const groups = byApp(scan.items);
  for (const { app, label, paths } of conversations) {
    if (paths.length && !groups.some((g) => g.key === app)) groups.push({ key: app, app, label, folder: "", items: [] });
  }
  const chosen = scan.items.filter((item) => isChosen(item, picks));
  const chosenChats = conversations.filter(({ app, paths }) => chats[app] && paths.length);
  const chatPaths = chosenChats.flatMap(({ paths }) => paths);
  const count = chosen.length + chosenChats.length;

  /** Imports what is ticked, or only lists the conversations that are in no import yet. */
  async function bringOver(ticked = true) {
    const items = ticked ? chosen : [];
    setBusy(true);
    setFailed({});
    const remember = (ids: string[]) => {
      unrecordedConversations.keep(ids);
      setUnrecorded(ids);
    };
    let sessions = unrecorded;
    try {
      // First: they register the projects whose memories follow.
      if (ticked && chatPaths.length) sessions = [...new Set([...sessions, ...await importConversations(chatPaths)])];
      // Until the answer says that the import lists them.
      if (sessions.length) remember(sessions);
      if (items.length || sessions.length) {
        const answer = await jsonFetch<ImportOutcome>(APP_IMPORT_URL, {
          method: "POST",
          body: JSON.stringify({
            items: items.map((item) => item.id),
            with_secrets: items.filter((item) => offersSecrets(item) && secrets[item.id]).map((item) => item.id),
            conversations: sessions,
          }),
        });
        remember([]);
        const { results } = answer;
        setOutcome({ answer, conversations: sessions.length });
        const added = results.filter((r) => r.status === "added" || r.status === "updated").length;
        const errors = results.filter((r) => r.status === "failed");
        setFailed(Object.fromEntries(errors.map((r) => [r.id, failureText(r, text)])));
        if (results.length) showToast(errors.length
          ? text(`Imported ${added}. ${errors.length} failed.`, `已导入 ${added} 项，${errors.length} 项失败。`)
          : text(`Imported ${added}`, `已导入 ${added} 项`), errors.length ? { tone: "warn" } : {});
      }
      if (ticked) {
        setChats({});
        setPicks({});
        setSecrets({});
      }
    } catch {
      showToast(sessions.length && items.length
        ? text("The conversations were imported, the rest was not. Try again.", "对话已导入，其余内容未导入，请重试。")
        : text("Couldn't import. Try again.", "导入失败，请重试。"), { tone: "error" });
    } finally {
      await Promise.all([APP_IMPORT_URL, APP_IMPORT_HISTORY_URL, SETTINGS_URL].map(refreshSettings));
      setBusy(false);
    }
  }

  return (
    <>
    {outcome ? <ImportReport outcome={outcome.answer} conversations={outcome.conversations} undo={undo} undoing={undoing} onClose={() => setOutcome(null)} /> : null}
    <SettingsSection
      title={text("Setup of other apps", "其他应用的配置")}
      description={text(
        "MCP servers, skills, commands, plugins, hooks, instructions, memories and settings from Claude Code, Claude Desktop, Codex, Cursor, Antigravity and Hermes, and what the folders of your projects hold for them. They are copied; the other apps' files are not changed.",
        "Claude Code、Claude Desktop、Codex、Cursor、Antigravity 和 Hermes 的 MCP 服务器、技能、命令、插件、hook、指令、记忆和设置，以及你的项目文件夹里供它们使用的内容。只复制，不改动其他应用的文件。",
      )}
      action={count || busy ? (
        <Button disabled={busy} onClick={() => void bringOver()}>
          {busy ? text("Importing…", "正在导入…") : text(`Import selected (${count})`, `导入所选（${count}）`)}
        </Button>
      ) : null}
    >
      {unrecorded.length && !busy ? (
        <div role="alert" className="flex flex-wrap items-center justify-between gap-3 py-3">
          <span className="min-w-0 flex-1 text-fs-base text-destructive">
            {text(
              `${unrecorded.length} imported ${unrecorded.length === 1 ? "conversation is" : "conversations are"} not in the list of imports yet, because OpenProgram did not answer. Until then this import cannot be undone.`,
              `OpenProgram 没有响应，已导入的 ${unrecorded.length} 个对话还没有写入导入记录。写入之前无法撤销这次导入。`,
            )}
          </span>
          <Button variant="elevated" onClick={() => void bringOver(false)}>{text("Add to the list", "写入导入记录")}</Button>
        </div>
      ) : null}
      {groups.map((group) => {
        const pending = conversations.find(({ app }) => app === group.key)?.paths ?? [];
        return (
          <AppGroup
            key={group.key}
            group={group}
            conversations={pending.length}
            chats={Boolean(chats[group.key])}
            onChats={(on) => setChats((c) => ({ ...c, [group.key]: on }))}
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
      {scan.unreadable.map(({ app, app_label, path }) => (
        <p key={app + path} className="py-3 text-fs-base text-text-muted">
          {path
            ? text(`Couldn't read ${path}.`, `无法读取 ${path}。`)
            : text(`Couldn't read all of ${app_label}.`, `无法完整读取 ${app_label}。`)}
        </p>
      ))}
      {scan.left_out.map((row) => (
        <p key={row.app + row.reason} className="py-3 text-fs-base text-text-muted">
          {leftOutText(row, row.app_label, text)}
        </p>
      ))}
    </SettingsSection>
    <ImportHistory undo={undo} undoing={undoing} />
    </>
  );
}

function AppGroup({
  group: { label, items, folder }, conversations, chats, onChats, picks, onPick, secrets, onSecrets, failed, busy,
}: {
  group: ImportGroup;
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
            <span className="shrink-0 text-text-primary" data-tip={folder || undefined}>
              {folder ? text(`Project ${label}`, `项目 ${label}`) : label}
            </span>
            <span className="truncate text-fs-xs text-text-muted">{counts}</span>
          </span>
          <ChevronRight className={cn("op-disclosure-chev", open && "rotate-90")} aria-hidden="true" />
        </Button>
      </div>
      <MotionDrawer open={open} id={drawer}>
        <div className="flex flex-col gap-4 py-3 pl-7">
          {folder ? (
            <p className="text-fs-xs text-text-muted [overflow-wrap:anywhere]">
              {text(`Used only in the conversations of ${folder}.`, `仅用于 ${folder} 的对话。`)}
            </p>
          ) : null}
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
