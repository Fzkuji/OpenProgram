"use client";

/**
 * Backup — the whole of what this profile holds in one file: made now or by
 * schedule, saved elsewhere, and put back (/api/backups,
 * openprogram/operations/backup_requests.py). A restore restarts the
 * background service, which replaces the files before it opens any of them;
 * the page waits for its outcome and then loads again.
 */
import { useEffect, useRef, useState } from "react";
import { Download, Trash2, Upload } from "lucide-react";

import { Badge } from "@/components/ui/badge";
import { Button } from "@/components/ui/button";
import { ConfirmDialog } from "@/components/ui/confirm-dialog";
import { DelayedLoading } from "@/components/ui/delayed-skeleton";
import { Spinner } from "@/components/ui/spinner";
import { Switch } from "@/components/ui/switch";
import { useHasLocalOpenProgramWork } from "@/lib/chat/run/local-running";
import { formatBytes } from "@/lib/files/archive";
import { showToast } from "@/lib/format-utils/toast";
import { useTranslation } from "@/lib/i18n";
import { errorDetailText } from "@/lib/net/error-text";
import { jsonFetch } from "@/lib/net/fetch-client";
import { refreshSettings, useSettingsData } from "@/lib/prefs/settings-cache";
import { backupDownloadUrl, restoreOutcome, waitForRestore, type Backup, type BackupsReply } from "@/lib/settings/backups";
import { BACKUPS_URL } from "@/lib/settings/settings-urls";
import { SettingsDropdown, type DropdownOption } from "./general-section";
import { SettingsPage, SettingsRow, SettingsSection } from "../settings-ui";

const MADE_AT = { dateStyle: "medium", timeStyle: "short" } as const;
const WHEN = { en: new Intl.DateTimeFormat(undefined, MADE_AT), zh: new Intl.DateTimeFormat("zh-CN", MADE_AT) };

type Schedule = "off" | "daily" | "weekly";
type Question = { kind: "restore" | "delete"; backup: Backup };

export function BackupSettings() {
  const { t, text, locale } = useTranslation();
  const page = useSettingsData<BackupsReply>(BACKUPS_URL);
  const running = useHasLocalOpenProgramWork();
  const [withKeys, setWithKeys] = useState(false);
  const [busy, setBusy] = useState<"create" | "upload" | "restore" | null>(null);
  const [question, setQuestion] = useState<Question | null>(null);
  const filePicker = useRef<HTMLInputElement>(null);
  const mounted = useRef(true);
  useEffect(() => {
    mounted.current = true;
    return () => { mounted.current = false; };
  }, []);

  const fail = (what: string, error: unknown) => {
    const reason = error instanceof Error ? error.message : String(error);
    showToast(`${what}${text(": ", "：")}${reason}`, { tone: "error", duration: 8000 });
  };

  async function create() {
    setBusy("create");
    try {
      await jsonFetch(BACKUPS_URL, { method: "POST", body: JSON.stringify({ include_credentials: withKeys }) });
      showToast(text("Backup created", "已创建备份"), { tone: "info" });
    } catch (error) {
      fail(text("Could not create the backup", "未能创建备份"), error);
    }
    await refreshSettings(BACKUPS_URL);
    if (mounted.current) setBusy(null);
  }

  async function upload(file: File) {
    setBusy("upload");
    try {
      // The body is the file itself: jsonFetch would read it into memory.
      const response = await fetch(`${BACKUPS_URL}/upload`, {
        method: "POST", headers: { "Content-Type": "application/gzip" }, body: file,
      });
      if (!response.ok) {
        const reply = await response.json().catch(() => ({})) as { error?: unknown; detail?: unknown };
        throw new Error(errorDetailText(reply.error || reply.detail, `HTTP ${response.status}`));
      }
      const added = await response.json() as Backup;
      await refreshSettings(BACKUPS_URL);
      if (mounted.current) setQuestion({ kind: "restore", backup: added });
    } catch (error) {
      fail(text("Could not add the file", "未能添加文件"), error);
    }
    if (mounted.current) setBusy(null);
  }

  async function remove(backup: Backup) {
    try {
      await jsonFetch(`${BACKUPS_URL}/${encodeURIComponent(backup.name)}`, { method: "DELETE" });
    } catch (error) {
      fail(text("Could not delete the backup", "未能删除备份"), error);
    }
    await refreshSettings(BACKUPS_URL);
  }

  async function restore(backup: Backup) {
    setBusy("restore");
    try {
      const { id } = await jsonFetch<{ id: string }>(
        `${BACKUPS_URL}/${encodeURIComponent(backup.name)}/restore`, { method: "POST", body: "{}" });
      const result = await waitForRestore(id);
      const outcome = restoreOutcome(result, text);
      if (result?.ok) {
        // Everything this window holds describes the state before.
        window.location.reload();
        return;
      }
      showToast(outcome, { tone: "error", duration: 15_000 });
    } catch (error) {
      fail(text("Could not restore the backup", "未能恢复备份"), error);
    }
    await refreshSettings(BACKUPS_URL);
    if (mounted.current) setBusy(null);
  }

  async function schedule(value: Schedule) {
    try {
      const result = await jsonFetch<{ error?: unknown }>("/api/settings", {
        method: "POST", body: JSON.stringify({ key: "backup.automatic", value }),
      });
      if (result.error) throw new Error(errorDetailText(result.error, "backup.automatic"));
    } catch (error) {
      fail(text("Save failed", "保存失败"), error);
    }
    await refreshSettings(BACKUPS_URL);
  }

  const schedules: DropdownOption<Schedule>[] = [
    { value: "off", label: text("Off", "关闭") },
    { value: "daily", label: text("Every day", "每天") },
    { value: "weekly", label: text("Every week", "每周") },
  ];
  const kinds: Record<Backup["kind"], string | null> = {
    manual: null,
    auto: text("Automatic", "自动"),
    "with-keys": text("Includes keys", "含密钥"),
    "pre-restore": text("Before a restore", "恢复之前"),
    uploaded: text("Added file", "添加的文件"),
  };
  const when = (backup: Backup) => WHEN[locale].format(backup.created_at * 1000);

  return (
    <SettingsPage
      title={t("settings.tab.backup")}
      description={text(
        "One file with your conversations, memory, settings, projects, programs and skills. Restore it here or on another computer.",
        "用一个文件保存会话、记忆、设置、项目、程序和 Skills，可以在这台或另一台电脑上恢复。",
      )}
    >
      <SettingsSection title={text("Create", "创建")}>
        <SettingsRow
          label={text("Include keys and sign-ins", "包含密钥和登录信息")}
          htmlFor="backup-include-keys"
          description={text(
            "Off: sign in again after restoring on another computer. On: the file holds them as plain text; keep it as safe as the keys.",
            "关闭时，在另一台电脑恢复后需要重新登录。开启时，文件会以明文保存它们，请像保管密钥一样保管这个文件。",
          )}
        >
          <Switch id="backup-include-keys" checked={withKeys} onCheckedChange={setWithKeys} />
        </SettingsRow>
        <SettingsRow label={text("Back up now", "立即备份")} description={page ? text(`Kept in ${page.directory}`, `保存在 ${page.directory}`) : undefined}>
          <Button disabled={busy !== null} onClick={() => void create()}>
            {busy === "create" ? <Spinner /> : null}
            {busy === "create" ? text("Creating…", "正在创建…") : text("Create backup", "创建备份")}
          </Button>
        </SettingsRow>
        <SettingsRow
          label={text("Automatic backup", "自动备份")}
          description={text(
            `Made while OpenProgram runs, without keys. The newest ${page?.automatic_kept ?? 5} are kept.`,
            `OpenProgram 运行时自动创建，不含密钥，只保留最新的 ${page?.automatic_kept ?? 5} 份。`,
          )}
        >
          <SettingsDropdown
            label={text("Automatic backup", "自动备份")}
            value={page?.automatic ?? "off"}
            options={schedules}
            onChange={(value) => void schedule(value)}
          />
        </SettingsRow>
      </SettingsSection>

      <SettingsSection
        title={text("Backups", "备份文件")}
        action={(
          <>
            <input
              ref={filePicker}
              type="file"
              accept=".gz,application/gzip"
              className="hidden"
              aria-hidden="true"
              tabIndex={-1}
              onChange={(event) => {
                const file = event.target.files?.[0];
                event.target.value = "";
                if (file) void upload(file);
              }}
            />
            <Button variant="elevated" disabled={busy !== null} onClick={() => filePicker.current?.click()}>
              {busy === "upload" ? <Spinner /> : <Upload aria-hidden="true" />}
              {text("Restore from a file…", "从文件恢复…")}
            </Button>
          </>
        )}
      >
        {!page ? <DelayedLoading loading rows={3} /> : page.backups.length === 0 ? (
          <p className="py-3 text-fs-base text-text-muted">{text("No backups yet.", "还没有备份。")}</p>
        ) : page.backups.map((backup) => (
          <SettingsRow
            key={backup.name}
            label={(
              <span className="flex flex-wrap items-center gap-2">
                {when(backup)}
                {kinds[backup.kind] ? <Badge variant={backup.kind === "with-keys" ? "warning" : "secondary"}>{kinds[backup.kind]}</Badge> : null}
              </span>
            )}
            description={formatBytes(backup.size)}
          >
            <div className="flex items-center gap-1">
              <Button variant="elevated" size="sm" disabled={busy !== null} onClick={() => setQuestion({ kind: "restore", backup })}>
                {text("Restore", "恢复")}
              </Button>
              <Button asChild variant="ghost" size="icon-sm">
                <a href={backupDownloadUrl(backup.name)} download={backup.name} aria-label={text("Save a copy", "另存一份")}>
                  <Download aria-hidden="true" />
                </a>
              </Button>
              <Button
                variant="ghost"
                size="icon-sm"
                disabled={busy !== null}
                aria-label={text("Delete the backup", "删除备份")}
                onClick={() => setQuestion({ kind: "delete", backup })}
              >
                <Trash2 aria-hidden="true" />
              </Button>
            </div>
          </SettingsRow>
        ))}
      </SettingsSection>

      {busy === "restore" ? (
        <p role="status" className="flex items-center gap-2 text-fs-base text-text-muted">
          <Spinner />
          {text("Restoring. OpenProgram restarts and this page loads again when it is done.", "正在恢复。OpenProgram 会重启，完成后本页会重新加载。")}
        </p>
      ) : null}

      {question?.kind === "restore" ? (
        <ConfirmDialog
          title={text(`Restore the backup of ${when(question.backup)}?`, `恢复 ${when(question.backup)} 的备份？`)}
          description={(running ? text("Running tasks are stopped. ", "正在运行的任务会被停止。") : "") + text(
            "OpenProgram restarts. What the backup holds replaces what is here now; conversations made since then stay. The present state is saved first as a backup of its own.",
            "OpenProgram 会重启。备份里的内容会替换现在的内容，之后新建的会话会保留。恢复前会先把当前状态另存为一份备份。",
          )}
          confirmLabel={text("Restore", "恢复")}
          destructive
          onCancel={() => setQuestion(null)}
          onConfirm={() => { const { backup } = question; setQuestion(null); void restore(backup); }}
        />
      ) : question ? (
        <ConfirmDialog
          title={text("Delete this backup?", "删除这份备份？")}
          description={text(`${when(question.backup)}, ${formatBytes(question.backup.size)}. The file cannot be brought back.`, `${when(question.backup)}，${formatBytes(question.backup.size)}。删除后无法找回。`)}
          confirmLabel={text("Delete", "删除")}
          destructive
          onCancel={() => setQuestion(null)}
          onConfirm={() => { const { backup } = question; setQuestion(null); void remove(backup); }}
        />
      ) : null}
    </SettingsPage>
  );
}
