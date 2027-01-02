"use client";

/**
 * Backup — the whole of what this profile holds in one file: made now or by
 * schedule, saved elsewhere, and put back (/api/backups,
 * openprogram/operations/backup_requests.py). A process of its own makes the
 * file; the page shows how far it is, also when the schedule or another window
 * asked for it, and how the last one ended. A restore restarts the
 * background service, which replaces the files before it opens any of them;
 * the page waits for its outcome and then loads again.
 */
import { useEffect, useRef, useState } from "react";
import { Download, Trash2, Upload } from "lucide-react";

import { Badge } from "@/components/ui/badge";
import { Button } from "@/components/ui/button";
import { ConfirmDialog } from "@/components/ui/confirm-dialog";
import { DelayedLoading } from "@/components/ui/delayed-skeleton";
import { Progress } from "@/components/ui/progress";
import { Spinner } from "@/components/ui/spinner";
import { Switch } from "@/components/ui/switch";
import { useHasLocalOpenProgramWork } from "@/lib/chat/run/local-running";
import { formatBytes } from "@/lib/files/archive";
import { showToast } from "@/lib/format-utils/toast";
import { useTranslation } from "@/lib/i18n";
import { dateText } from "@/lib/i18n/format";
import { errorDetailText } from "@/lib/net/error-text";
import { HttpError, jsonFetch } from "@/lib/net/fetch-client";
import { refreshSettings, useSettingsData, useSettingsFailure } from "@/lib/prefs/settings-cache";
import {
  backupDownloadUrl, backupFailureText, backupPercent, isBackupProblem, restoreOutcome, runningBackupText, waitForRestore,
  type Backup, type BackupsReply,
} from "@/lib/settings/backups";
import { BACKUPS_URL } from "@/lib/settings/settings-urls";
import { SettingsDropdown, type DropdownOption } from "./general-section";
import { ProjectSnapshotsSection } from "./project-snapshots-section";
import { ReadFailed } from "../read-failed";
import { SettingsPage, SettingsRow, SettingsSection } from "../settings-ui";

/** How often the page asks while a backup is made, and otherwise: the schedule or another window can begin one. */
const FOLLOW_MS = 1000;
const LOOK_MS = 15_000;

type Schedule = "off" | "daily" | "weekly";
type Question = { kind: "restore" | "delete"; backup: Backup };

export function BackupSettings() {
  const { t, text } = useTranslation();
  const page = useSettingsData<BackupsReply>(BACKUPS_URL);
  const failure = useSettingsFailure(BACKUPS_URL);
  const running = useHasLocalOpenProgramWork();
  const [withKeys, setWithKeys] = useState(false);
  const [busy, setBusy] = useState<"create" | "upload" | "restore" | null>(null);
  /** A restore ended, and the restarted Worker does not know this browser. */
  const [signedOut, setSignedOut] = useState(false);
  const [question, setQuestion] = useState<Question | null>(null);
  const filePicker = useRef<HTMLInputElement>(null);
  const mounted = useRef(true);
  useEffect(() => {
    mounted.current = true;
    return () => { mounted.current = false; };
  }, []);
  const making = page?.running ?? null;
  const following = making !== null || busy === "create";
  useEffect(() => {
    if (busy === "restore") return;
    const poll = () => {
      if (typeof document !== "undefined" && document.hidden) return;
      void refreshSettings(BACKUPS_URL);
    };
    const timer = window.setInterval(poll, following ? FOLLOW_MS : LOOK_MS);
    const onVisibility = () => {
      if (typeof document !== "undefined" && !document.hidden) void refreshSettings(BACKUPS_URL);
    };
    document.addEventListener("visibilitychange", onVisibility);
    return () => {
      window.clearInterval(timer);
      document.removeEventListener("visibilitychange", onVisibility);
    };
  }, [following, busy]);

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
      const code = error instanceof HttpError ? error.code : undefined;
      if (code !== "cancelled") {
        const said = error instanceof Error ? error.message : String(error);
        fail(text("Could not create the backup", "未能创建备份"), backupFailureText(code, said, page?.directory ?? "", text));
      }
    }
    await refreshSettings(BACKUPS_URL);
    if (mounted.current) setBusy(null);
  }

  async function cancel() {
    try {
      await jsonFetch(`${BACKUPS_URL}/cancel`, { method: "POST", body: "{}" });
    } catch (error) {
      fail(text("Could not cancel the backup", "未能取消备份"), error);
    }
    await refreshSettings(BACKUPS_URL);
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
      if (result === "signed-out") {
        if (mounted.current) {
          setSignedOut(true);
          setBusy(null);
        }
        return;
      }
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
  const last = page?.last_backup ?? null;
  const restored = page?.last_restore ?? null;
  const when = (backup: Backup) => dateText(text, backup.created_at, "full");

  return (
    <SettingsPage
      title={t("settings.tab.backup")}
      description={text(
        "One file with your conversations, memory, settings, projects, programs and skills. Restore it here or on another computer.",
        "用一个文件保存对话、记忆、设置、项目、程序和 技能，可以在这台或另一台电脑上恢复。",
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
        {making ? (
          <SettingsRow
            stacked
            label={text("Back up now", "立即备份")}
            description={<span role="status">{runningBackupText(making, text)}</span>}
            action={<Button variant="elevated" onClick={() => void cancel()}>{text("Cancel", "取消")}</Button>}
          >
            <Progress value={backupPercent(making) ?? 0} aria-label={text("Backup progress", "备份进度")} />
          </SettingsRow>
        ) : (
          <SettingsRow label={text("Back up now", "立即备份")} description={page
            ? <>{text("Kept in ", "保存在 ")}<span className="[overflow-wrap:anywhere]">{page.directory}</span></> : undefined}>
            <Button disabled={busy !== null} onClick={() => void create()}>
              {busy === "create" ? <Spinner /> : null}
              {busy === "create" ? text("Creating…", "正在创建…") : text("Create backup", "创建备份")}
            </Button>
          </SettingsRow>
        )}
        {last && !following ? (
          <SettingsRow
            label={last.ok ? text("Last backup", "上次备份") : text("The last backup was not made", "上次备份未完成")}
            description={(
              <span role={isBackupProblem(last) ? "alert" : undefined} className={isBackupProblem(last) ? "text-destructive" : undefined}>
                {[kinds[last.kind], dateText(text, last.finished_at ?? last.started_at, "full"), last.ok ? formatBytes(last.size ?? 0) : null]
                  .filter(Boolean).join(" · ")}
                {last.ok ? null : <><br />{backupFailureText(last.code, last.error ?? "", page?.directory ?? "", text)}</>}
              </span>
            )}
          />
        ) : null}
        <SettingsRow
          label={text("Automatic backup", "自动备份")}
          description={text(
            `Made when no task is running, without keys. The newest ${page?.automatic_kept ?? 2} are kept. One that fails is tried again after six hours.`,
            `在没有任务运行时自动创建，不含密钥，只保留最新的 ${page?.automatic_kept ?? 2} 份。失败后六小时再试。`,
          )}
        >
          {page ? (
            <SettingsDropdown
              label={text("Automatic backup", "自动备份")}
              value={page.automatic}
              options={schedules}
              onChange={(value) => void schedule(value)}
            />
          ) : null}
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
        {restored && busy !== "restore" ? (
          <SettingsRow
            label={restored.ok ? text("Last restore", "上次恢复") : text("The last restore failed", "上次恢复失败")}
            description={(
              <span className={restored.ok ? undefined : "text-destructive"}>
                {[dateText(text, restored.finished_at, "full"), restored.archive].filter(Boolean).join(" · ")}
                {restored.ok ? null : <><br />{restoreOutcome(restored, text)}</>}
              </span>
            )}
          />
        ) : null}
        {!page ? (failure ? (
          <ReadFailed url={BACKUPS_URL} reason={failure}>
            {text("Couldn't read the backups and their schedule.", "无法读取备份及其自动备份设置。")}
          </ReadFailed>
        ) : <DelayedLoading loading rows={3} />) : page.folder_error ? (
          <p role="alert" className="py-3 text-fs-base text-destructive">
            {text(page.folder_error, `备份目录不存在或无法访问：${page.directory}`)}
          </p>
        ) : page.backups.length === 0 ? (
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
              <Button variant="elevated" size="sm" disabled={busy !== null || making !== null} onClick={() => setQuestion({ kind: "restore", backup })}>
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

      <ProjectSnapshotsSection />

      {signedOut ? (
        <p role="alert" className="text-fs-base text-text-primary">
          {text(
            "The restore has ended and OpenProgram has restarted. This browser has to sign in again: run `openprogram web` in a terminal. This page then says how the restore ended.",
            "恢复已经结束，OpenProgram 已重启。这个浏览器需要重新登录：在终端运行 `openprogram web`。登录后，本页会显示恢复的结果。",
          )}
        </p>
      ) : null}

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
            "OpenProgram 会重启。备份里的内容会替换现在的内容，之后新建的对话会保留。恢复前会先把当前状态另存为一份备份。",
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
