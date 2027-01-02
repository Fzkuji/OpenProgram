"use client";

/**
 * Storage — what the disk space goes to, by kind and by conversation, and
 * clearing what may go (/api/storage, openprogram/operations/storage). The
 * sizes are measured by a process of their own; the page shows the last ones
 * at once and has older ones measured again when it opens.
 */
import { useEffect, useRef, useState } from "react";
import Link from "next/link";
import { usePathname } from "next/navigation";
import { useInfiniteQuery } from "@tanstack/react-query";
import { Trash2 } from "lucide-react";

import { Badge } from "@/components/ui/badge";
import { Button } from "@/components/ui/button";
import { ConfirmDialog } from "@/components/ui/confirm-dialog";
import { DelayedLoading } from "@/components/ui/delayed-skeleton";
import { Progress } from "@/components/ui/progress";
import { Spinner } from "@/components/ui/spinner";
import { showToast } from "@/lib/format-utils/toast";
import { useTranslation } from "@/lib/i18n";
import { dateText } from "@/lib/i18n/format";
import { HttpError, jsonFetch } from "@/lib/net/fetch-client";
import { refreshSettings, useSettingsData, useSettingsFailure } from "@/lib/prefs/settings-cache";
import { STORAGE_URL } from "@/lib/settings/settings-urls";
import {
  clearedText, conversationsUrl, deleteUpdateCopyUrl, diskWarning, measureFailureText, measuringText, sizeText, storageFailureText,
  type ConversationsReply, type MeasuredConversation, type StorageCategory, type StorageReply, type UpdateCopy,
} from "@/lib/settings/storage";
import { SavedRecordingsSection } from "../../chat/recording/saved-recordings";
import { ReadFailed } from "../read-failed";
import { SettingsPage, SettingsRow, SettingsSection } from "../settings-ui";
import { SchemaSettings } from "./schema-settings";

const FOLLOW_MS = 1000;

const saidBy = (error: unknown) => (error instanceof Error ? error.message : String(error));
const codeOf = (error: unknown) => (error instanceof HttpError ? error.code : undefined);

export function StorageSettings() {
  const { t, text } = useTranslation();
  const page = useSettingsData<StorageReply>(STORAGE_URL);
  const failure = useSettingsFailure(STORAGE_URL);
  const [question, setQuestion] = useState<StorageCategory | null>(null);
  const [clearing, setClearing] = useState<string | null>(null);
  const asked = useRef(false);
  const measuring = page?.running ?? null;
  const busy = clearing ?? page?.clearing ?? null;

  async function measure() {
    asked.current = true;
    try {
      await jsonFetch(`${STORAGE_URL}/measure`, { method: "POST", body: "{}" });
    } catch (error) {
      showToast(`${text("The sizes were not measured: ", "未能统计大小：")}${saidBy(error)}`, { tone: "error", duration: 8000 });
    }
    await refreshSettings(STORAGE_URL);
  }

  const due = Boolean(page?.old && !measuring && !page.failed);
  useEffect(() => {
    if (due && !asked.current) void measure();
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [due]);
  const following = measuring !== null || busy !== null;
  useEffect(() => {
    if (!following) return;
    const poll = () => {
      if (typeof document !== "undefined" && document.hidden) return;
      void refreshSettings(STORAGE_URL);
    };
    const timer = window.setInterval(poll, FOLLOW_MS);
    const onVisibility = () => {
      if (typeof document !== "undefined" && !document.hidden) void refreshSettings(STORAGE_URL);
    };
    document.addEventListener("visibilitychange", onVisibility);
    return () => {
      window.clearInterval(timer);
      document.removeEventListener("visibilitychange", onVisibility);
    };
  }, [following]);

  async function stop() {
    try {
      await jsonFetch(`${STORAGE_URL}/measure/cancel`, { method: "POST", body: "{}" });
    } catch (error) {
      showToast(saidBy(error), { tone: "error" });
    }
    await refreshSettings(STORAGE_URL);
  }

  async function clear(category: StorageCategory) {
    const name = text(category.label, category.label_zh);
    setClearing(category.id);
    try {
      const done = await jsonFetch<{ freed: number; left: number }>(
        `${STORAGE_URL}/${encodeURIComponent(category.id)}/clear`, { method: "POST", body: "{}" });
      showToast(`${name}${text(": ", "：")}${clearedText(done, text)}`, { tone: done.left ? "warn" : "info", duration: 6000 });
    } catch (error) {
      showToast(`${text(`${name} was not cleared: `, `未能清除${name}：`)}${storageFailureText(codeOf(error), saidBy(error), text)}`,
        { tone: "error", duration: 8000 });
    }
    setClearing(null);
    await refreshSettings(STORAGE_URL);
  }

  const disk = page?.disk ?? null;
  const warning = diskWarning(disk, text);
  const measuredAt = page?.measured_at ?? null;
  const failed = page?.failed ?? null;
  return (
    <SettingsPage
      title={t("settings.tab.storage")}
      description={text(
        "What OpenProgram keeps on this computer, and what can be cleared.",
        "OpenProgram 在这台电脑上保存的内容，以及可以清除的部分。",
      )}
    >
      {!page ? (failure ? (
        <ReadFailed url={STORAGE_URL} reason={failure}>{text("Couldn't read what uses the disk.", "无法读取磁盘占用情况。")}</ReadFailed>
      ) : <DelayedLoading loading rows={4} />) : (
        <>
          <SettingsSection>
            {disk ? (
              <SettingsRow
                stacked
                label={text(`${sizeText(disk.free)} free of ${sizeText(disk.total)}`, `可用 ${sizeText(disk.free)}，共 ${sizeText(disk.total)}`)}
                description={warning
                  ? <span role="alert" className="text-destructive">{warning}</span>
                  : text("The disk that holds the data of OpenProgram.", "存放 OpenProgram 数据的磁盘。")}
              >
                <Progress value={disk.total ? 100 * (disk.total - disk.free) / disk.total : 0} aria-label={text("Disk space in use", "磁盘已用空间")} />
              </SettingsRow>
            ) : null}
            <SettingsRow
              label={measuredAt === null ? text("OpenProgram", "OpenProgram")
                : text(`OpenProgram uses ${sizeText(page.total)}`, `OpenProgram 占用 ${sizeText(page.total)}`)}
              description={(
                <>
                  <span className="[overflow-wrap:anywhere]">{page.directory}</span>
                  <br />
                  {measuring ? <span role="status">{measuringText(measuring, text)}</span>
                    : failed ? <span role="alert" className="text-destructive">{measureFailureText(failed, text)}</span>
                      : measuredAt !== null ? text(`Measured ${dateText(text, measuredAt, "full")}`, `统计于 ${dateText(text, measuredAt, "full")}`)
                        : text("Not measured yet.", "尚未统计。")}
                  {page.unreadable ? <><br />{text(`${page.unreadable} folders could not be read and are not counted.`, `有 ${page.unreadable} 个文件夹无法读取，未计入。`)}</> : null}
                </>
              )}
            >
              {measuring
                ? <Button variant="elevated" onClick={() => void stop()}>{text("Cancel", "取消")}</Button>
                : <Button variant="elevated" onClick={() => void measure()}>{measuredAt === null ? text("Measure", "统计") : text("Measure again", "重新统计")}</Button>}
            </SettingsRow>
          </SettingsSection>

          {page.categories.length ? (
            <SettingsSection title={text("By kind", "按类别")}>
              {page.categories.filter((category) => category.bytes > 0).map((category) => (
                <SettingsRow
                  key={category.id}
                  label={(
                    <span className="flex flex-wrap items-baseline gap-2">
                      {text(category.label, category.label_zh)}
                      <span className="font-normal text-text-muted">{sizeText(category.bytes)}</span>
                    </span>
                  )}
                  description={text(category.about, category.about_zh)}
                >
                  {category.clearable || category.page ? (
                    <div className="flex flex-wrap items-center gap-2">
                      {category.page ? (
                        <Button asChild variant="elevated"><Link href={category.page}>{text("Manage", "管理")}</Link></Button>
                      ) : null}
                      {category.clearable ? (
                        <Button variant="elevated" disabled={busy !== null} onClick={() => setQuestion(category)}>
                          {busy === category.id ? <Spinner /> : null}
                          {busy === category.id ? text("Clearing…", "正在清除…")
                            : text(`Clear ${sizeText(category.clearable)}`, `清除 ${sizeText(category.clearable)}`)}
                        </Button>
                      ) : null}
                    </div>
                  ) : null}
                </SettingsRow>
              ))}
            </SettingsSection>
          ) : null}

          {page.update_copies?.length ? <UpdateCopies copies={page.update_copies} /> : null}
          {measuredAt !== null ? <ConversationsBySize measuredAt={measuredAt} /> : null}
          <SavedRecordingsSection onChanged={() => void refreshSettings(STORAGE_URL)} />
          <SchemaSettings group="Storage" title={text("Limits", "限制")} />
        </>
      )}

      {question ? (
        <ConfirmDialog
          title={text(`Clear ${question.label.toLowerCase()}?`, `清除${question.label_zh}？`)}
          description={text(`This frees ${sizeText(question.clearable)}. ${question.loses}`, `将释放 ${sizeText(question.clearable)}。${question.loses_zh}`)}
          confirmLabel={text("Clear", "清除")}
          destructive={!question.lossless}
          onCancel={() => setQuestion(null)}
          onConfirm={() => { const category = question; setQuestion(null); void clear(category); }}
        />
      ) : null}
    </SettingsPage>
  );
}

function UpdateCopies({ copies }: { copies: UpdateCopy[] }) {
  const { text } = useTranslation();
  const [question, setQuestion] = useState<UpdateCopy | null>(null);
  const [working, setWorking] = useState<string | null>(null);
  const when = (copy: UpdateCopy) => dateText(text, copy.created_at, "full");

  async function remove(copy: UpdateCopy) {
    setWorking(copy.name);
    try {
      const done = await jsonFetch<{ freed: number; left: number }>(deleteUpdateCopyUrl(copy.name), { method: "POST", body: "{}" });
      showToast(clearedText(done, text), { tone: done.left ? "warn" : "info", duration: 6000 });
    } catch (error) {
      showToast(`${text("The copy was not deleted: ", "未能删除副本：")}${saidBy(error)}`, { tone: "error", duration: 8000 });
    }
    await refreshSettings(STORAGE_URL);
    setWorking(null);
  }

  return (
    <SettingsSection
      title={text("Copies made before an update", "更新前的数据副本")}
      description={text(
        "An update that rewrites your data copies it first. The newest copy stays; older ones are deleted once the new version has run for two days. "
          + "`openprogram versions restore-data NAME` restores one.",
        "更新需要改写数据时会先复制一份。最新的一份会保留，新版本运行满两天后自动删除更早的副本。用 `openprogram versions restore-data 名称` 恢复。",
      )}
    >
      {copies.map((copy) => (
        <SettingsRow
          key={copy.name}
          label={(
            <span className="flex flex-wrap items-center gap-2">
              {when(copy)}
              {copy.kind === "restore" ? <Badge variant="secondary">{text("Before a restore", "恢复之前")}</Badge> : null}
            </span>
          )}
          description={(
            <span className="[overflow-wrap:anywhere]">
              {[copy.bytes === null ? null : sizeText(copy.bytes), copy.name].filter(Boolean).join(" · ")}
            </span>
          )}
        >
          <Button
            variant="ghost" size="icon-sm" disabled={working !== null}
            aria-label={text(`Delete the copy of ${when(copy)}`, `删除 ${when(copy)} 的副本`)}
            data-tip={text("Delete", "删除")}
            onClick={() => setQuestion(copy)}
          >
            {working === copy.name ? <Spinner /> : <Trash2 aria-hidden="true" />}
          </Button>
        </SettingsRow>
      ))}
      {question ? (
        <ConfirmDialog
          title={text("Delete this copy?", "删除这份副本？")}
          description={text(
            `Your data stays. It can no longer be put back to how it was on ${when(question)}.`,
            `现在的数据不受影响，但无法再恢复到 ${when(question)} 的状态。`,
          )}
          confirmLabel={text("Delete", "删除")}
          destructive
          onCancel={() => setQuestion(null)}
          onConfirm={() => { const copy = question; setQuestion(null); void remove(copy); }}
        />
      ) : null}
    </SettingsSection>
  );
}

function ConversationsBySize({ measuredAt }: { measuredAt: number }) {
  const { text } = useTranslation();
  const onSettings = usePathname()?.startsWith("/settings/storage") ?? true;
  const [question, setQuestion] = useState<MeasuredConversation | null>(null);
  const [working, setWorking] = useState<string | null>(null);
  const list = useInfiniteQuery({
    queryKey: ["storage-conversations", measuredAt],
    queryFn: ({ pageParam }) => jsonFetch<ConversationsReply>(conversationsUrl(pageParam)),
    initialPageParam: 0,
    getNextPageParam: (last) => last.next,
    placeholderData: (previous) => previous,
    enabled: onSettings,
  });
  const nameOf = (one: MeasuredConversation) => one.title || text("Untitled", "未命名");

  async function change(one: MeasuredConversation, action: "archive" | "unarchive" | "delete") {
    setWorking(one.id);
    try {
      await jsonFetch(`/api/sessions/${action}`, { method: "POST", body: JSON.stringify({ session_id: one.id }) });
      if (action === "delete") showToast(text(`Deleted "${nameOf(one)}".`, `已删除“${nameOf(one)}”。`), { tone: "info" });
    } catch (error) {
      showToast(`${action === "delete" ? text("The conversation was not deleted: ", "未能删除对话：")
        : text("The conversation was not changed: ", "未能更改对话：")}${saidBy(error)}`, { tone: "error", duration: 8000 });
    }
    await list.refetch();
    if (action === "delete") void refreshSettings(STORAGE_URL);
    setWorking(null);
  }

  const rows = list.data?.pages.flatMap((page) => page.rows) ?? [];
  const total = list.data?.pages.at(-1)?.total ?? 0;
  return (
    <SettingsSection
      title={text("Conversations by size", "按大小排列的对话")}
      description={text("Archiving hides a conversation and frees no space.", "归档只会隐藏对话，不会释放空间。")}
    >
      {list.isError && !list.data ? (
        <div className="flex flex-wrap items-center justify-between gap-3 py-4">
          <p role="alert" className="text-fs-base text-text-primary">{text("Couldn't read the conversations: ", "无法读取对话：")}{saidBy(list.error)}</p>
          <Button variant="elevated" onClick={() => void list.refetch()}>{text("Try again", "重试")}</Button>
        </div>
      ) : !list.data ? <DelayedLoading loading rows={3} />
        : rows.length === 0 ? <p className="py-3 text-fs-base text-text-muted">{text("No conversations yet.", "还没有对话。")}</p>
          : rows.map((one) => (
            <SettingsRow
              key={one.id}
              label={(
                <span className="flex min-w-0 flex-wrap items-center gap-2">
                  <Link href={`/s/${encodeURIComponent(one.id)}`} className="min-w-0 truncate hover:underline">{nameOf(one)}</Link>
                  {one.archived ? <Badge variant="secondary">{text("Archived", "已归档")}</Badge> : null}
                </span>
              )}
              description={[
                sizeText(one.bytes),
                one.attachments ? text(`${sizeText(one.attachments)} in files`, `其中文件 ${sizeText(one.attachments)}`) : null,
                dateText(text, one.updated_at, "full"),
              ].filter(Boolean).join(" · ")}
            >
              <div className="flex items-center gap-1">
                <Button variant="elevated" size="sm" disabled={working !== null} onClick={() => void change(one, one.archived ? "unarchive" : "archive")}>
                  {one.archived ? text("Unarchive", "取消归档") : text("Archive", "归档")}
                </Button>
                <Button
                  variant="ghost" size="icon-sm" disabled={working !== null}
                  aria-label={text(`Delete ${nameOf(one)}`, `删除 ${nameOf(one)}`)}
                  data-tip={text("Delete", "删除")}
                  onClick={() => setQuestion(one)}
                >
                  {working === one.id ? <Spinner /> : <Trash2 aria-hidden="true" />}
                </Button>
              </div>
            </SettingsRow>
          ))}
      {list.hasNextPage ? (
        <div className="py-3">
          <Button variant="ghost" disabled={list.isFetching} onClick={() => void list.fetchNextPage()}>
            {list.isFetchNextPageError ? text("Could not read more. Try again", "未能读取更多，请重试")
              : text(`Show more (${rows.length} of ${total})`, `显示更多（${rows.length} / ${total}）`)}
          </Button>
        </div>
      ) : null}
      {question ? (
        <ConfirmDialog
          title={text("Delete this conversation?", "删除这个对话？")}
          description={text(
            `"${nameOf(question)}" with its messages and files, ${sizeText(question.bytes)}. What runs in it is stopped. It cannot be brought back.`,
            `“${nameOf(question)}”及其消息和文件，${sizeText(question.bytes)}。正在其中运行的任务会被停止。删除后无法找回。`,
          )}
          confirmLabel={text("Delete", "删除")}
          destructive
          onCancel={() => setQuestion(null)}
          onConfirm={() => { const one = question; setQuestion(null); void change(one, "delete"); }}
        />
      ) : null}
    </SettingsSection>
  );
}
