"use client";

import { useEffect, useRef, useState } from "react";

import { Button } from "@/components/ui/button";
import { confirmAction } from "@/components/ui/confirm-dialog";
import { DelayedLoading } from "@/components/ui/delayed-skeleton";
import { Dialog, DialogContent, DialogDescription, DialogFooter, DialogHeader, DialogTitle } from "@/components/ui/dialog";
import { Input } from "@/components/ui/input";
import { Label } from "@/components/ui/label";
import { SimpleSelect } from "@/components/ui/select";
import { Textarea } from "@/components/ui/textarea";
import { useTranslation } from "@/lib/i18n";
import { addNote, changeNote, createCollection, readKnowledge, readNote, refusalText, type Collection, type Note } from "@/lib/knowledge/collections";
import { keepUnsavedNote } from "@/lib/knowledge/note-from-reply";

const NEW = "@new";

const refusalCode = (error: unknown) => (error as { code?: string } | null)?.code;

/** A note of a collection: a new one, one that exists (`source`), or a reply to add (`initial`), where the
 *  person also chooses the collection. Mounted while it is open.
 *
 *  A note that changes elsewhere while it is edited here (`revision` says that its collection did) is shown
 *  beside this text, and the person chooses: replace it, keep both, or go on with the other text. */
export function NoteDialog({ collection, source, revision = 0, initial = "", unsavedTitle, onSaved, onClose }: {
  /** Without one, the dialog offers all of them and a new one. */
  collection?: string;
  source?: string;
  revision?: number;
  initial?: string;
  /** The title of a note whose page closed before it was saved; `initial` is its text. */
  unsavedTitle?: string;
  onSaved: (saved: Collection) => void;
  onClose: () => void;
}) {
  const { t, text } = useTranslation();
  const unsaved = unsavedTitle !== undefined;
  const [title, setTitle] = useState(unsavedTitle ?? "");
  const [body, setBody] = useState(initial);
  const [ready, setReady] = useState(!source && !!collection);
  const [choices, setChoices] = useState<Collection[]>([]);
  const [chosen, setChosen] = useState(collection ?? NEW);
  const [name, setName] = useState("");
  const [busy, setBusy] = useState(false);
  const [changed, setChanged] = useState(unsaved);
  const [failure, setFailure] = useState<string | null>(null);
  /** The note could not be read: there is nothing to edit, and saving would replace a text nobody saw. */
  const [unread, setUnread] = useState(false);
  /** The note as this text was made from it. */
  const base = useRef<Note | null>(null);
  /** What the note says now, when that is no longer `base`. */
  const [other, setOther] = useState<Note | null>(null);
  /** The note was removed elsewhere: this text can only be saved as a new one. */
  const [removed, setRemoved] = useState(false);
  /** The text left for the other one. */
  const [mine, setMine] = useState<{ title: string; body: string } | null>(null);
  const edited = useRef(false);

  // The collection may be removed, or the page left, while the dialog is open: the App shell then shows the text.
  const latest = useRef({ title, body });
  useEffect(() => { latest.current = { title, body }; }, [title, body]);
  useEffect(() => () => {
    if (collection && edited.current && latest.current.body.trim()) keepUnsavedNote(latest.current.title, latest.current.body);
  }, [collection]);
  function close() {
    edited.current = false;
    onClose();
  }

  function edit(next: { title?: string; body?: string }) {
    if (next.title !== undefined) setTitle(next.title);
    if (next.body !== undefined) setBody(next.body);
    edited.current = true;
    setChanged(true);
    setFailure(null);
  }

  function show(note: Note) {
    base.current = note;
    setTitle(note.title);
    setBody(note.text);
    setOther(null);
  }

  useEffect(() => {
    let live = true;
    const fail = (error: unknown) => { if (live) { setFailure(refusalText(error, text)); setUnread(!!source); setReady(true); } };
    if (source && collection) {
      readNote(collection, source).then((note) => { if (live) { show(note); setReady(true); } }, fail);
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

  const opened = useRef(revision);
  useEffect(() => {
    if (opened.current === revision || !source || !collection) return;
    opened.current = revision;
    let live = true;
    void readNote(collection, source).then((note) => {
      if (!live || !base.current) return;
      if (note.version === base.current.version) setOther(null);
      else if (edited.current) setOther(note);
      else show(note);
    }, (error) => { if (live && base.current && refusalCode(error) === "source_not_found") setRemoved(true); });
    return () => { live = false; };
  }, [revision, source, collection]);

  async function submit(as: "note" | "replace" | "new" = "note") {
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
      const from = as === "replace" ? other : base.current;
      onSaved(source && as !== "new" ? await changeNote(into, source, body, title, from?.version) : await addNote(into, body, title));
      close();
    } catch (error) {
      if (source && collection && refusalCode(error) === "note_changed") {
        try {
          setOther(await readNote(collection, source));
          setBusy(false);
          return;
        } catch (unreadable) { error = unreadable; }
      }
      if (source && refusalCode(error) === "source_not_found") {
        setOther(null);
        setRemoved(true);
        setBusy(false);
        return;
      }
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
    close();
  }

  return (
    <Dialog open onOpenChange={(open) => { if (!open) void leave(); }}>
      <DialogContent className="flex max-h-[86vh] flex-col overflow-hidden sm:max-w-[640px]">
        <DialogHeader>
          <DialogTitle>{source ? text("Edit note", "编辑笔记") : collection ? text("New note", "新建笔记") : text("Add to a collection", "添加到知识库")}</DialogTitle>
          <DialogDescription>
            {collection ? text("Conversations that use the collection find the note as they find its documents.", "使用此知识库的对话会像搜索文档一样搜索笔记。")
              : unsaved ? text("The page of this note closed before it was saved. Choose where to keep it.", "这条笔记尚未保存，所在页面就已关闭。请选择保存位置。")
                : text("The reply is kept as a note. You can change it first.", "回复会保存为笔记，保存前可以修改。")}
          </DialogDescription>
        </DialogHeader>
        {unread ? <p role="alert" className="text-fs-xs text-destructive">{failure}</p> : !ready ? <DelayedLoading label={text("Loading", "正在加载")} /> : (
          <form className="flex min-h-0 flex-1 flex-col gap-4" onSubmit={(event) => { event.preventDefault(); void submit(other || removed ? "new" : "note"); }}>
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
                <Input id="note-title" value={title} onChange={(event) => edit({ title: event.target.value })}
                  placeholder={text("The first line, when left empty", "留空时使用第一行")} />
              </div>
              <div className="flex flex-col gap-1.5">
                <Label htmlFor="note-text">{text("Text (Markdown)", "正文（Markdown）")}</Label>
                <Textarea id="note-text" rows={12} className="min-h-[180px]" value={body} autoFocus={!!collection}
                  onChange={(event) => edit({ body: event.target.value })} />
              </div>
              {mine ? (
                <div className="flex flex-wrap items-center gap-2 text-fs-xs text-(--text-secondary)">
                  <span>{text("This is the text saved elsewhere. Yours is kept until you close the window.", "这是在别处保存的内容。关闭此窗口之前，您的内容仍会保留。")}</span>
                  <Button type="button" variant="elevated" size="sm" onClick={() => { edit(mine); setMine(null); }}>{text("Back to my text", "恢复我的内容")}</Button>
                </div>
              ) : null}
              {removed ? (
                <p role="alert" className="text-fs-xs text-destructive">
                  {text("This note was removed elsewhere while you edited it. Your text can be saved as a new note.", "您编辑期间，这条笔记已在别处被移除。您的内容可以保存为新笔记。")}
                </p>
              ) : other ? (
                <div role="alert" className="flex flex-col gap-1.5">
                  <Label htmlFor="note-other" className="text-destructive">
                    {text("This note was changed elsewhere while you edited it. It says now:", "您编辑期间，这条笔记已在别处被修改。现在的内容：")}
                  </Label>
                  {other.title === title ? null : <span className="text-fs-sm font-medium">{other.title}</span>}
                  <Textarea id="note-other" rows={6} readOnly value={other.text} />
                  <div>
                    <Button type="button" variant="elevated" size="sm" disabled={busy}
                      onClick={() => { setMine({ title, body }); show(other); }}>{text("Go on with this text", "改用此内容继续编辑")}</Button>
                  </div>
                </div>
              ) : null}
            </div>
            {failure ? <div role="alert" className="text-fs-xs text-destructive">{failure}</div> : null}
            <DialogFooter>
              <Button type="button" variant="elevated" onClick={() => void leave()}>{t("sidebar.cancel")}</Button>
              {removed ? null : other ? (
                <Button type="button" variant="elevated" disabled={busy || !body.trim()} onClick={() => void submit("replace")}>{text("Replace it with mine", "用我的内容替换")}</Button>
              ) : null}
              <Button type="submit" disabled={busy || !body.trim() || (chosen === NEW && !name.trim())}>
                {removed ? text("Save as a new note", "保存为新笔记") : other ? text("Keep both", "两者都保留") : source ? text("Save", "保存") : text("Add", "添加")}
              </Button>
            </DialogFooter>
          </form>
        )}
      </DialogContent>
    </Dialog>
  );
}
