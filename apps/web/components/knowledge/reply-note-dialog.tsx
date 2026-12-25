"use client";

import { showToast } from "@/lib/format-utils/toast";
import { useTranslation } from "@/lib/i18n";
import { closeReplyNote, useReplyNote } from "@/lib/knowledge/note-from-reply";
import { NoteDialog } from "./note-dialog";

/** The dialog a reply's "Add to a collection" opens, and an unsaved note whose page closed; mounted by the App shell while there is a text to add. */
export function ReplyNoteDialog() {
  const { text } = useTranslation();
  const reply = useReplyNote((s) => s.text);
  const title = useReplyNote((s) => s.title);
  return reply === null ? null : (
    <NoteDialog initial={reply} unsavedTitle={title} onClose={closeReplyNote}
      onSaved={(saved) => showToast(text(`Added to "${saved.name}".`, `已添加到“${saved.name}”。`), { link: { label: text("Open Knowledge", "打开知识库"), href: `/knowledge?collection=${saved.id}` } })} />
  );
}
