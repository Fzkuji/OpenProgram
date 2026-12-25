"use client";

import { useState } from "react";
import { ChevronLeft } from "lucide-react";

import { SettingsRow, SettingsSection } from "@/components/settings/settings-ui";
import { Button } from "@/components/ui/button";
import { Progress } from "@/components/ui/progress";
import { Spinner } from "@/components/ui/spinner";
import { showToast } from "@/lib/format-utils/toast";
import { useTranslation } from "@/lib/i18n";
import {
  cancelUpdate, documentCount, progressText, refusalText, removeCollection, restoreCollection, updateCollection, type Collection,
} from "@/lib/knowledge/collections";
import { CollectionDialog } from "./collection-dialog";
import { DocumentsSection } from "./documents-section";
import { SourcesSection } from "./sources-section";
import { CollectionBadge } from "./state-badge";
import { UsesSection } from "./uses-section";

const CHECKED = {
  en: new Intl.DateTimeFormat("en", { dateStyle: "medium", timeStyle: "short" }),
  zh: new Intl.DateTimeFormat("zh-CN", { dateStyle: "medium", timeStyle: "short" }),
};

/** One collection: its state and update, its sources, what was read, and who uses it. */
export function CollectionView({ collection, keptDays, onChanged, onBack }: {
  collection: Collection;
  keptDays: number;
  /** An action's answer; the list is read again behind it. */
  onChanged: (next?: Collection) => void;
  onBack: () => void;
}) {
  const { text, locale } = useTranslation();
  const [editing, setEditing] = useState(false);
  const now = collection.running;

  async function act(change: () => Promise<Collection | unknown>) {
    try { await change(); onChanged(); } catch (error) { showToast(refusalText(error, text), { tone: "error" }); }
  }
  async function remove() {
    try {
      await removeCollection(collection.id);
      onBack();
      onChanged();
      showToast(text(`Removed "${collection.name}". It can be restored for ${keptDays} days.`, `已移除“${collection.name}”，${keptDays} 天内可以恢复。`), {
        action: { label: text("Undo", "撤销"), run: () => { void act(() => restoreCollection(collection.id)); } },
      });
    } catch (error) { showToast(refusalText(error, text), { tone: "error" }); }
  }

  const checked = collection.checked_at
    ? CHECKED[locale === "zh" ? "zh" : "en"].format(collection.checked_at * 1000) : "";
  const reading = now && (now.phase === "reading" || now.phase === "fetching") && now.total > 0;
  return (
    <div className="mx-auto flex w-full max-w-4xl flex-col gap-8">
      <header className="flex flex-col gap-3">
        <div className="flex flex-wrap items-center gap-2">
          <Button type="button" variant="ghost" size="icon" aria-label={text("All collections", "全部知识库")} data-tip={text("All collections", "全部知识库")} onClick={onBack}>
            <ChevronLeft size={16} aria-hidden />
          </Button>
          <h2 className="min-w-0 truncate text-fs-lg font-semibold">{collection.name}</h2>
          <CollectionBadge status={collection.status} stopped={collection.stopped} />
          <div className="ml-auto flex flex-wrap items-center gap-2">
            <Button type="button" variant="elevated" onClick={() => setEditing(true)}>{text("Edit", "编辑")}</Button>
            {now ? <Button type="button" variant="elevated" onClick={() => void act(() => cancelUpdate(collection.id))}>{text("Stop", "停止")}</Button>
              : <Button type="button" variant="elevated" disabled={!collection.sources.length} onClick={() => void act(() => updateCollection(collection.id))}
                data-tip={text("Read what is new or changed, fetch web pages again and retry what could not be read", "读取新增或改动的内容，重新抓取网页，并重试未能读取的内容")}>{text("Update", "更新")}</Button>}
          </div>
        </div>
        {collection.description ? <p className="text-fs-sm text-text-muted">{collection.description}</p> : null}
        {now ? (
          <div role="status" className="flex flex-col gap-1.5 text-fs-xs text-text-muted">
            <span className="flex items-center gap-2">{reading ? null : <Spinner className="size-3.5" />}{progressText(now, text)}
              {now.file ? <span className="min-w-0 truncate" data-tip={now.file}>{now.file}</span> : null}</span>
            {reading ? <Progress value={(now.done / now.total) * 100} aria-label={text("Update progress", "更新进度")} /> : null}
          </div>
        ) : collection.error ? (
          <p role="alert" className="text-fs-xs text-destructive">{collection.error.code === "disk_full"
            ? text("The disk is full. Free some space and update again.", "磁盘已满，请清理空间后重新更新。")
            : text(`The update ended before everything was read: ${collection.error.message}`, `更新未读完全部内容就结束了：${collection.error.message_zh}`)}</p>
        ) : collection.status === "interrupted" ? (
          <p role="status" className="text-fs-xs text-text-muted">{collection.stopped ? text(
            "The last update was stopped. What was read can be searched; Update reads the rest.",
            "上次更新已被停止。已读取的内容可以搜索，点击“更新”读取其余内容。",
          ) : text(
            "The last update did not reach its end. What was read can be searched; the next search or Update reads the rest.",
            "上次更新未能完成。已读取的内容可以搜索，下次搜索或点击“更新”时会读取其余内容。",
          )}</p>
        ) : (
          <p className="text-fs-xs text-text-muted">{[documentCount(collection.documents, text), checked && text(`checked ${checked}`, `检查于 ${checked}`)].filter(Boolean).join(" · ")}</p>
        )}
      </header>
      <SourcesSection collection={collection} onChanged={onChanged} />
      {collection.documents || collection.not_read ? <DocumentsSection collection={collection} /> : null}
      <UsesSection collection={collection} onChanged={onChanged} />
      <SettingsSection>
        <SettingsRow label={text("Remove this collection", "移除此知识库")} description={text(
          `Conversations stop using it. It can be restored for ${keptDays} days; your files are not touched.`,
          `会话不再使用它。${keptDays} 天内可以恢复，您的文件不受影响。`,
        )}>
          <Button type="button" variant="destructive" onClick={() => void remove()}>{text("Remove", "移除")}</Button>
        </SettingsRow>
      </SettingsSection>
      {editing ? <CollectionDialog collection={collection} onSaved={onChanged} onClose={() => setEditing(false)} /> : null}
    </div>
  );
}
