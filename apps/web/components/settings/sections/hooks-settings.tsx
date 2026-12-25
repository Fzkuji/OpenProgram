"use client";

/**
 * Settings → Hooks: what runs at an event of a conversation (the setting
 * `hooks` in config.json), each with a switch, an editor and a delete. Hooks
 * brought over from Claude Code, Codex and Cursor stand here too. The hooks of
 * a plugin belong to the plugin and are not listed.
 */
import { useState } from "react";

import { Button } from "@/components/ui/button";
import { confirmAction } from "@/components/ui/confirm-dialog";
import { DelayedLoading } from "@/components/ui/delayed-skeleton";
import { Switch } from "@/components/ui/switch";
import { showToast } from "@/lib/format-utils/toast";
import { useTranslation } from "@/lib/i18n";
import { pushPath } from "@/lib/nav/shallow-nav";
import { jsonFetch } from "@/lib/net/fetch-client";
import { cachedFetch, invalidate, setCachedSettings, useSettingsData } from "@/lib/prefs/settings-cache";
import { asHooks, changedHooks, HOOK_EVENTS, hookEvent, hookText } from "@/lib/settings/hooks";
import { SETTINGS_URL } from "@/lib/settings/settings-urls";
import type { SettingRow } from "@/lib/settings/system-page-queries";
import { cn } from "@/lib/utils";
import { SettingsPage, SettingsSection } from "../settings-ui";
import { HookDialog, type HookPlace } from "./hook-dialog";

type Reply = { settings?: SettingRow[] };
const hooksOf = (reply: Reply | undefined) => asHooks(reply?.settings?.find((row) => row.key === "hooks")?.value);

export function HooksSettings() {
  const { t, text } = useTranslation();
  const reply = useSettingsData<Reply>(SETTINGS_URL);
  /** The hook in the dialog; `null` a new one, `undefined` no dialog. */
  const [open, setOpen] = useState<HookPlace | null | undefined>(undefined);
  const [busy, setBusy] = useState(false);

  /** Puts `after` in the place of `before`; why it could not, "" when it is saved. */
  async function change(before: HookPlace | null, after: HookPlace | null): Promise<string> {
    setBusy(true);
    try {
      // Another window, an import or the terminal may have changed the list.
      invalidate(SETTINGS_URL);
      const next = changedHooks(hooksOf(await cachedFetch<Reply>(SETTINGS_URL)), before, after);
      if (!next) return text("This hook was changed or removed elsewhere.", "这个 hook 已在别处被更改或删除。");
      const saved = await jsonFetch<{ value?: unknown; error?: string }>("/api/settings", {
        method: "POST", body: JSON.stringify({ key: "hooks", value: next }),
      });
      if (saved.error) return saved.error;
      setCachedSettings<Reply>(SETTINGS_URL, (now) => now && {
        ...now, settings: (now.settings ?? []).map((row) => (row.key === "hooks" ? { ...row, value: saved.value ?? next } : row)),
      });
      return "";
    } catch (error) {
      return error instanceof Error && error.message ? error.message : text("Not saved. Try again.", "未保存，请重试。");
    } finally {
      setBusy(false);
    }
  }

  async function apply(before: HookPlace, after: HookPlace | null) {
    const why = await change(before, after);
    if (why) showToast(why, { tone: "error" });
  }

  async function remove(hook: HookPlace) {
    const sure = await confirmAction({
      title: text("Delete this hook?", "删除这个 hook？"),
      description: hookText(hook.entry).slice(0, 300),
      confirmLabel: text("Delete", "删除"), destructive: true,
    });
    if (sure) await apply(hook, null);
  }

  const hooks = hooksOf(reply);
  const order = [...HOOK_EVENTS.map(({ id }) => id), ...Object.keys(hooks).filter((id) => !HOOK_EVENTS.some((e) => e.id === id))];
  const groups = order.filter((id) => hooks[id]?.length);
  return (
    <SettingsPage
      title={t("settings.tab.hooks")}
      description={text(
        "Commands that run by themselves at an event, in every conversation OpenProgram answers. They can check or refuse what the agent does, or tell it something. A change applies within seconds.",
        "在事件发生时自动运行的命令，用于 OpenProgram 回答的每个对话。它们可以检查或拒绝 Agent 的操作，也可以向它提供信息。更改在几秒内生效。",
      )}
    >
      <SettingsSection
        action={(
          <>
            <Button variant="elevated" onClick={() => pushPath("/settings/import")}>
              {text("Import from other apps", "从其他应用导入")}
            </Button>
            <Button onClick={() => setOpen(null)}>{text("Add hook", "添加 hook")}</Button>
          </>
        )}
      >
        {!reply ? <DelayedLoading delayMs={180} rows={3} /> : groups.length ? null : (
          <p className="py-4 text-fs-base text-text-muted">{text("No hook is set.", "尚未设置 hook。")}</p>
        )}
      </SettingsSection>
      {groups.map((id) => {
        const event = hookEvent(id);
        return (
          <SettingsSection key={id} title={text(event.en, event.zh)} description={event.claude || undefined}>
            {hooks[id].map((entry, at) => {
              const place = { event: id, entry };
              const on = entry.enabled !== false;
              const what = hookText(entry);
              const narrowed = [entry.cursor_event ? `Cursor: ${entry.cursor_event}` : "", entry.matcher, entry.if]
                .filter(Boolean).join(" · ");
              return (
                <div key={`${at}:${what}`} className="flex min-w-0 flex-wrap items-center gap-3 py-3">
                  <div className="flex min-w-48 flex-1 flex-col gap-0.5">
                    <span className={cn("break-all font-mono text-fs-base", on ? "text-text-primary" : "text-text-muted")}>{what}</span>
                    {narrowed ? <span className="text-fs-xs text-text-muted [overflow-wrap:anywhere]">{narrowed}</span> : null}
                  </div>
                  <div className="flex shrink-0 items-center gap-2">
                    <Button variant="ghost" size="sm" disabled={busy} aria-label={text(`Edit ${what}`, `编辑 ${what}`)} onClick={() => setOpen(place)}>
                      {text("Edit", "编辑")}
                    </Button>
                    <Button variant="ghost" size="sm" disabled={busy} aria-label={text(`Delete ${what}`, `删除 ${what}`)} onClick={() => void remove(place)}>
                      {text("Delete", "删除")}
                    </Button>
                    <Switch
                      aria-label={text(`Run ${what}`, `运行 ${what}`)}
                      checked={on}
                      disabled={busy}
                      onCheckedChange={(next) => {
                        const { enabled: _before, ...plain } = entry;
                        void apply(place, { event: id, entry: next ? plain : { ...plain, enabled: false } });
                      }}
                    />
                  </div>
                </div>
              );
            })}
          </SettingsSection>
        );
      })}
      <SettingsSection
        title={text("Tasks that start on events", "由事件启动的任务")}
        description={text(
          "New mail, a chat message, a calendar entry, a new file, a changed web page or something new in a repository can start a task by itself. Such tasks and their mailboxes, calendars and tokens are in Tasks.",
          "新邮件、聊天消息、日程、新文件、网页变化或仓库的新动态都可以自动启动任务。这些任务及其邮箱、日历和令牌位于“任务”页面。",
        )}
        action={<Button variant="elevated" onClick={() => pushPath("/tasks?tab=scheduled")}>{text("Open scheduled tasks", "打开定时任务")}</Button>}
      >{null}</SettingsSection>
      {open !== undefined ? <HookDialog hook={open} onSave={(hook) => change(open, hook)} onClose={() => setOpen(undefined)} /> : null}
    </SettingsPage>
  );
}
