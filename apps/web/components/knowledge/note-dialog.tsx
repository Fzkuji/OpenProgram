"use client";

import { useEffect, useState } from "react";

import { Button } from "@/components/ui/button";
import { confirmAction } from "@/components/ui/confirm-dialog";
import { DelayedLoading } from "@/components/ui/delayed-skeleton";
import { Dialog, DialogContent, DialogDescription, DialogFooter, DialogHeader, DialogTitle } from "@/components/ui/dialog";
import { Input } from "@/components/ui/input";
import { Label } from "@/components/ui/label";
import { SimpleSelect } from "@/components/ui/select";
import { Textarea } from "@/components/ui/textarea";
import { useTranslation } from "@/lib/i18n";
import { addNote, changeNote, createCollection, readKnowledge, readNote, refusalText, type Collection } from "@/lib/knowledge/collections";

const NEW = "@new";

/** A note of a collection: a new one, one that exists (`source`), or a reply to add (`initial`), where the
 *  person also chooses the collection. Mounted while it is open. */
export function NoteDialog({ collection, source, initial = "", onSaved, onClose }: {
  /** Without one, the dialog offers all of them and a new one. */
  collection?: string;
  source?: string;
  initial?: string;
  onSaved: (saved: Collection) => void;
  onClose: () => void;
}) {
  const { t, text } = useTranslation();
  const [title, setTitle] = useState("");
  const [body, setBody] = useState(initial);
  const [ready, setReady] = useState(!source && !!collection);
  const [choices, setChoices] = useState<Collection[]>([]);
  const [chosen, setChosen] = useState(collection ?? NEW);
  const [name, setName] = useState("");
  const [busy, setBusy] = useState(false);
  const [changed, setChanged] = useState(false);
  const [failure, setFailure] = useState<string | null>(null);
  /** The note could not be read: there is nothing to edit, and saving would replace a text nobody saw. */
  const [unread, setUnread] = useState(false);

  useEffect(() => {
    let live = true;
    const fail = (error: unknown) => { if (live) { setFailure(refusalText(error, text)); setUnread(!!source); setReady(true); } };
    if (source && collection) {
      readNote(collection, source).then((note) => { if (live) { setTitle(note.title); setBody(note.text); setReady(true); } }, fail);
    } else if (!collection) {
      readKnowledge().then((list) => {
        if (!live) return;
        setChoices(list.collections);
        setChosen(list.collections[0]?.id ?? NEW);
        setReady(true);
      }, fail);
    }
    return () => { live = false; };
    // Read once, as it opens.
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, []);

  async function submit() {
    if (busy) return;
    setBusy(true);
    setFailure(null);
    try {
      let into = collection ?? chosen;
      if (into === NEW) {
        into = (await createCollection({ name })).id;
        // A note that then fails goes to this collection on the next try.
        setChosen(into);
        setChoices((await readKnowledge()).collections);
      }
      onSaved(source ? await changeNote(into, source, body, title) : await addNote(into, body, title));
      onClose();
    } catch (error) {
      setFailure(refusalText(error, text));
      setBusy(false);
    }
  }

  async function leave() {
    if (changed && !(await confirmAction({
      title: text("Discard this note?", "丢弃这条笔记？"),
      confirmLabel: text("Discard", "丢弃"),
      destructive: true,
    }))) return;
    onClose();
  }

  return (
    <Dialog open onOpenChange={(open) => { if (!open) void leave(); }}>
      <DialogContent className="flex max-h-[86vh] flex-col overflow-hidden sm:max-w-[640px]">
        <DialogHeader>
          <DialogTitle>{source ? text("Edit note", "编辑笔记") : collection ? text("New note", "新建笔记") : text("Add to a collection", "添加到知识库")}</DialogTitle>
          <DialogDescription>
            {collection ? text("Conversations that use the collection find the note as they find its documents.", "使用此知识库的会话会像搜索文档一样搜索笔记。")
              : text("The reply is kept as a note. You can change it first.", "回复会保存为笔记，保存前可以修改。")}
          </DialogDescription>
        </DialogHeader>
        {unread ? <p role="alert" className="text-fs-xs text-destructive">{failure}</p> : !ready ? <DelayedLoading label={text("Loading", "正在加载")} /> : (
          <form className="flex min-h-0 flex-1 flex-col gap-4" onSubmit={(event) => { event.preventDefault(); void submit(); }}>
            <div className="flex min-h-0 flex-1 flex-col gap-3 overflow-y-auto px-0.5">
              {collection ? null : (
                <div className="flex flex-col gap-1.5">
                  <Label>{text("Collection", "知识库")}</Label>
                  <SimpleSelect value={chosen} onValueChange={setChosen} aria-label={text("Collection", "知识库")}
                    options={[...choices.map((item) => ({ value: item.id, label: item.name })), { value: NEW, label: text("New collection…", "新建知识库…") }]} />
                  {chosen === NEW ? (
                    <Input value={name} maxLength={80} autoFocus onChange={(event) => { setName(event.target.value); setFailure(null); }}
                      aria-label={text("Name of the new collection", "新知识库的名称")} placeholder={text("Name of the new collection", "新知识库的名称")} />
                  ) : null}
                </div>
              )}
              <div className="flex flex-col gap-1.5">
                <Label htmlFor="note-title">{text("Title (optional)", "标题（可选）")}</Label>
                <Input id="note-title" value={title} onChange={(event) => { setTitle(event.target.value); setChanged(true); }}
                  placeholder={text("The first line, when left empty", "留空时使用第一行")} />
              </div>
              <div className="flex flex-col gap-1.5">
                <Label htmlFor="note-text">{text("Text (Markdown)", "正文（Markdown）")}</Label>
                <Textarea id="note-text" rows={12} className="min-h-[180px]" value={body} autoFocus={!!collection}
                  onChange={(event) => { setBody(event.target.value); setChanged(true); setFailure(null); }} />
              </div>
            </div>
            {failure ? <div role="alert" className="text-fs-xs text-destructive">{failure}</div> : null}
            <DialogFooter>
              <Button type="button" variant="elevated" onClick={() => void leave()}>{t("sidebar.cancel")}</Button>
              <Button type="submit" disabled={busy || !body.trim() || (chosen === NEW && !name.trim())}>{source ? text("Save", "保存") : text("Add", "添加")}</Button>
            </DialogFooter>
          </form>
        )}
      </DialogContent>
    </Dialog>
  );
}
