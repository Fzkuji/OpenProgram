"use client";

/** One item of the setup import: its tick, what to know of it, and a preview of what it brings. */
import { useId, useState } from "react";

import { UnifiedDiff } from "@/components/chat/messages/turn-files/unified-diff";
import { Badge } from "@/components/ui/badge";
import { Button } from "@/components/ui/button";
import { Checkbox } from "@/components/ui/checkbox";
import { DelayedLoading } from "@/components/ui/delayed-skeleton";
import { MorphLabel, MotionDrawer } from "@/components/ui/disclosure-motion";
import { useTranslation } from "@/lib/i18n";
import { jsonFetch } from "@/lib/net/fetch-client";
import { offersSecrets, renamedOf, type ImportItem, type ImportPreview } from "@/lib/settings/app-import";
import { APP_IMPORT_PREVIEW_URL } from "@/lib/settings/settings-urls";
import { cn } from "@/lib/utils";
import { itemDetail, itemTitle, noteText, renamedText } from "./import-words";

export function ItemRow({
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
  const [open, setOpen] = useState(false);
  const [preview, setPreview] = useState<ImportPreview | "failed" | null>(null);
  const drawer = useId();
  const present = item.state === "present";
  const names = item.secrets.join(", ");
  // A plugin's parts have no note each, and what is here already has none.
  const renamed = present || item.kind === "plugin" ? renamedOf(item).map((name) => renamedText(name, text)) : [];
  const lines = present ? renamed : [
    ...item.notes.map((note) => noteText(note, text)),
    ...renamed,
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

  function toggle() {
    setOpen(!open);
    if (open || (preview && preview !== "failed")) return;
    setPreview(null);
    jsonFetch<ImportPreview>(APP_IMPORT_PREVIEW_URL, { method: "POST", body: JSON.stringify({ id: item.id }) })
      .then(setPreview, () => setPreview("failed"));
  }

  return (
    <div className="flex flex-col gap-1">
      <div className="flex items-start gap-3">
        <label className="flex min-w-0 flex-1 items-start gap-3">
          <Checkbox
            className="mt-0.5"
            checked={chosen}
            disabled={busy || present}
            onCheckedChange={(on) => onPick(on === true)}
          />
          <span className="flex min-w-0 flex-1 flex-col gap-0.5" data-tip={item.source}>
            <span className={cn("truncate text-fs-base", present ? "text-text-muted" : "text-text-primary")}>
              {itemTitle(item, text)}
            </span>
            {itemDetail(item, text) ? (
              <span className="truncate text-fs-xs text-text-muted">{itemDetail(item, text)}</span>
            ) : null}
            {lines.map((line) => <span key={line} className="text-fs-xs text-text-muted">{line}</span>)}
          </span>
        </label>
        {present ? <span className="shrink-0 text-fs-xs text-text-muted">{text("Already here", "已在这里")}</span> : null}
        {item.state === "update" ? <Badge variant="outline" className="shrink-0">{text("Update", "更新")}</Badge> : null}
        <Button
          variant="ghost" size="xs" className="shrink-0"
          aria-expanded={open} aria-controls={drawer}
          aria-label={open
            ? text(`Hide the preview of ${itemTitle(item, text)}`, `收起 ${itemTitle(item, text)} 的预览`)
            : text(`Preview ${itemTitle(item, text)}`, `预览 ${itemTitle(item, text)}`)}
          onClick={toggle}
        >
          <MorphLabel text={open ? text("Hide", "收起") : text("Preview", "预览")} />
        </Button>
      </div>
      <MotionDrawer open={open} id={drawer}>
        <div className="py-2 pl-7">
          {preview === "failed" ? (
            <p role="alert" className="text-fs-xs text-text-muted">
              {text("Couldn't read it. It may have changed in the other app.", "无法读取，它可能在另一个应用中有了改动。")}
            </p>
          ) : preview ? <Parts preview={preview} /> : <DelayedLoading delayMs={180} rows={2} />}
        </div>
      </MotionDrawer>
      {offersSecrets(item) && chosen ? (
        <label className="flex items-start gap-3 pl-7 text-fs-xs text-text-muted">
          <Checkbox checked={withSecrets} disabled={busy} onCheckedChange={(on) => onSecrets(on === true)} />
          {item.kind === "mcp"
            ? text(
              `Also copy the secret: ${names}. Without it the server is added switched off.`,
              `同时复制密钥：${names}。不复制时，服务器以停用状态添加。`,
            )
            : item.kind === "hook"
              ? text(
                `Also copy the secret: ${names}. Without it the hook cannot run and is not imported.`,
                `同时复制密钥：${names}。不复制时，hook 无法运行，不会导入。`,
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

function Parts({ preview }: { preview: ImportPreview }) {
  const { text } = useTranslation();
  return (
    <div className="flex min-w-0 flex-col gap-3">
      {preview.parts.map((part) => (
        <section key={part.name} className="flex min-w-0 flex-col gap-1">
          <h5 className="truncate font-mono text-fs-xs text-text-muted" data-tip={part.name}>{part.name}</h5>
          {part.bytes !== undefined ? (
            <p className="text-fs-xs text-text-muted">{text(`${part.bytes} bytes, not text`, `${part.bytes} 字节，不是文本`)}</p>
          ) : (
            <div className="max-h-80 overflow-auto rounded-md border border-border bg-bg-secondary">
              {part.diff ? <UnifiedDiff diff={part.diff} /> : (
                <pre className="whitespace-pre-wrap p-3 font-mono text-fs-xs text-text-primary [overflow-wrap:anywhere]">{part.text}</pre>
              )}
            </div>
          )}
          {part.cut ? <p className="text-fs-xs text-text-muted">{text("Only the beginning is shown.", "只显示开头部分。")}</p> : null}
        </section>
      ))}
      {preview.more ? (
        <p className="text-fs-xs text-text-muted">{text(`${preview.more} more files.`, `还有 ${preview.more} 个文件。`)}</p>
      ) : null}
    </div>
  );
}
