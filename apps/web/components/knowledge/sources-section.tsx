"use client";

import { useRef, useState, type FormEvent } from "react";
import { FileText, FileUp, Folder, FolderPlus, Globe, NotebookPen, Pencil, Trash2 } from "lucide-react";

import { SettingsSection } from "@/components/settings/settings-ui";
import { Badge } from "@/components/ui/badge";
import { Button } from "@/components/ui/button";
import { confirmAction } from "@/components/ui/confirm-dialog";
import { useFolderPicker } from "@/components/ui/folder-picker";
import { Input } from "@/components/ui/input";
import { ManageIconButton, ManageRow } from "@/components/ui/manage-page";
import { localSourcePath } from "@/lib/chat/send/attachment-marker";
import { desktopBridge } from "@/lib/desktop/bridge/bridge-api";
import { showToast } from "@/lib/format-utils/toast";
import { useTranslation } from "@/lib/i18n";
import {
  addFile, addSources, documentCount, reasonText, refusalText, removeSource, type Collection, type KnowledgeSource,
} from "@/lib/knowledge/collections";
import { NoteDialog } from "./note-dialog";

const ICONS = { file: FileText, folder: Folder, page: Globe, note: NotebookPen };

/** The files, folders, web pages and notes of a collection, and the controls that add them. */
export function SourcesSection({ collection, onChanged }: { collection: Collection; onChanged: (next: Collection) => void }) {
  const { text } = useTranslation();
  const { pickFolder, folderPickerDialog } = useFolderPicker();
  const chooser = useRef<HTMLInputElement>(null);
  const [target, setTarget] = useState("");
  const [failure, setFailure] = useState<string | null>(null);
  const [busy, setBusy] = useState(false);
  const [over, setOver] = useState(false);
  const [note, setNote] = useState<{ source?: string } | null>(null);

  async function add(targets: string[]): Promise<boolean> {
    if (!targets.length) return false;
    setBusy(true);
    setFailure(null);
    try { onChanged(await addSources(collection.id, targets)); return true; } catch (error) {
      setFailure(refusalText(error, text));
      return false;
    } finally { setBusy(false); }
  }

  /** A file the App knows the path of is read where it is; one a browser sends is copied into the collection. */
  async function addFiles(files: File[]) {
    const paths: string[] = [], sent: File[] = [];
    for (const file of files) {
      const path = localSourcePath(file, desktopBridge());
      if (path) paths.push(path); else sent.push(file);
    }
    if (paths.length && !(await add(paths))) return;
    const refused: string[] = [];
    setBusy(true);
    for (const file of sent) {
      const kept = collection.sources.some((source) => source.kept && source.kind === "file" && source.title === file.name);
      if (kept && !(await confirmAction({
        title: text(`Replace "${file.name}"?`, `替换“${file.name}”？`),
        description: text("The collection holds a copy with this name. It is replaced by the new file. To keep both, rename the new one first.",
          "知识库中已有同名的副本，它会被新文件替换。如需两者都保留，请先重命名新文件。"),
        confirmLabel: text("Replace", "替换"),
      }))) continue;
      // One that is refused does not keep the others out.
      try { onChanged(await addFile(collection.id, file)); } catch (error) { refused.push(`${file.name}: ${refusalText(error, text)}`); }
    }
    setBusy(false);
    if (refused.length) setFailure(refused.join("\n"));
  }

  async function remove(source: KnowledgeSource) {
    if (source.kept && !(await confirmAction({
      title: text(`Delete "${source.title}"?`, `删除“${source.title}”？`),
      description: text("The collection holds the only copy. It cannot be brought back.", "知识库中的副本是唯一的一份，删除后无法恢复。"),
      confirmLabel: text("Delete", "删除"),
      destructive: true,
    }))) return;
    try {
      onChanged(await removeSource(collection.id, source.id));
      if (!source.kept) showToast(text(`Removed "${source.title}". The files stay.`, `已移除“${source.title}”，文件本身不受影响。`), {
        action: { label: text("Undo", "撤销"), run: () => { void add([source.target]); } },
      });
    } catch (error) { showToast(refusalText(error, text), { tone: "error" }); }
  }

  const submit = async (event: FormEvent) => {
    event.preventDefault();
    if (!busy && target.trim() && await add([target.trim()])) setTarget("");
  };
  const describe = (source: KnowledgeSource) => [
    source.kind === "note" ? text("Note", "笔记") : source.kept ? text("Copy in this collection", "保存在此知识库中的副本") : source.target,
    source.state === "missing" || source.state === "failed" || source.reason ? reasonText(source.reason, text) : "",
    source.left_out ? text(`${source.left_out} files of other kinds are not read`, `${source.left_out} 个其他类型的文件不读取`) : "",
  ].filter(Boolean).join(" · ");
  const badge = (source: KnowledgeSource) => source.state === "missing" ? <Badge variant="warning">{text("Not found", "未找到")}</Badge>
    : source.state === "failed" ? <Badge variant="destructive">{text("Not read", "未读取")}</Badge>
      : source.state === "waiting" ? <Badge variant="muted">{text("Waiting", "等待读取")}</Badge>
        : source.not_read ? <Badge variant="warning">{text(`${source.not_read} not read`, `${source.not_read} 个未读取`)}</Badge> : null;

  return (
    <SettingsSection
      title={text("Sources", "来源")}
      description={text("Files and folders are read where they are and never changed. Drop files here to add them.", "文件和文件夹在原位置读取，不会被改动。也可以把文件拖放到这里。")}
      action={<div className="flex flex-wrap justify-end gap-2">
        <input ref={chooser} type="file" multiple hidden onChange={(event) => {
          const files = [...event.target.files ?? []];
          event.target.value = "";
          void addFiles(files);
        }} />
        <Button type="button" variant="elevated" disabled={busy} onClick={() => chooser.current?.click()}><FileUp size={16} aria-hidden />{text("Files", "文件")}</Button>
        <Button type="button" variant="elevated" disabled={busy} onClick={() => void pickFolder().then((path) => { if (path) void add([path]); })}>
          <FolderPlus size={16} aria-hidden />{text("Folder", "文件夹")}
        </Button>
        <Button type="button" variant="elevated" disabled={busy} onClick={() => setNote({})}><NotebookPen size={16} aria-hidden />{text("Note", "笔记")}</Button>
      </div>}
    >
      <div
        className="flex flex-col gap-3 rounded-lg pt-4 data-over:bg-muted"
        data-over={over ? "" : undefined}
        onDragOver={(event) => { if (event.dataTransfer.types.includes("Files")) { event.preventDefault(); setOver(true); } }}
        onDragLeave={(event) => { if (!event.currentTarget.contains(event.relatedTarget as Node | null)) setOver(false); }}
        onDrop={(event) => {
          setOver(false);
          if (!event.dataTransfer.files.length) return;
          event.preventDefault();
          event.stopPropagation();
          // A folder has no bytes to send: only its path can be added.
          const folder = [...event.dataTransfer.items].some((item) => item.webkitGetAsEntry?.()?.isDirectory);
          const files = [...event.dataTransfer.files];
          if (folder && files.some((file) => !localSourcePath(file, desktopBridge()))) {
            setFailure(text("A browser does not give the path of a folder. Use the Folder button.", "浏览器不提供文件夹的路径，请使用“文件夹”按钮。"));
          } else void addFiles(files);
        }}
      >
        <form className="flex items-center gap-2" onSubmit={(event) => void submit(event)}>
          <Input value={target} onChange={(event) => { setTarget(event.target.value); setFailure(null); }} className="min-w-0 flex-1"
            aria-label={text("Web address or path", "网址或路径")} placeholder={text("https://… or a path on this computer", "https://… 或此电脑上的路径")} />
          <Button type="submit" variant="elevated" disabled={busy || !target.trim()}>{text("Add", "添加")}</Button>
        </form>
        {failure ? <div role="alert" className="text-fs-xs whitespace-pre-wrap text-destructive">{failure}</div> : null}
        <div>
          {collection.sources.map((source) => {
            const Icon = ICONS[source.kind];
            return (
              <ManageRow
                key={source.id}
                icon={<Icon size={16} />}
                name={source.title}
                meta={badge(source)}
                description={<span data-tip={source.target || undefined}>{describe(source)}</span>}
                count={source.kind === "folder" ? documentCount(source.documents, text) : undefined}
                onClick={source.kind === "note" ? () => setNote({ source: source.id }) : undefined}
                actions={<>
                  {source.kind === "note" ? <ManageIconButton label={text(`Edit ${source.title}`, `编辑 ${source.title}`)} tooltip={text("Edit", "编辑")}
                    onClick={() => setNote({ source: source.id })}><Pencil size={16} aria-hidden /></ManageIconButton> : null}
                  <ManageIconButton label={text(`Remove ${source.title}`, `移除 ${source.title}`)} tooltip={text("Remove", "移除")} danger
                    onClick={() => void remove(source)}><Trash2 size={16} aria-hidden /></ManageIconButton>
                </>}
              />
            );
          })}
        </div>
      </div>
      {folderPickerDialog}
      {note ? <NoteDialog key={note.source ?? "new"} collection={collection.id} source={note.source} revision={collection.updated_at} onSaved={onChanged} onClose={() => setNote(null)} /> : null}
    </SettingsSection>
  );
}
