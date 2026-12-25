"use client";

import { lazy, Suspense, useEffect, useRef, useState, type RefObject } from "react";
import { MessageSquarePlus, Languages } from "lucide-react";
import { useTranslation } from "@/lib/i18n";
import { changeMessage, translateMessage } from "@/lib/documents/document-places";
import { canTranslate } from "@/lib/documents/translation";
import { setAskedChange, useAskedChange } from "@/lib/files/document/asked-change";
import type { DocumentController, DocumentControllerState } from "@/lib/files/document/document-controller";
import { showToast } from "@/lib/format-utils/toast";
import { useEffectEvent } from "@/lib/hooks/use-effect-event";
import type { DocumentRequests } from "../preview/place-request";
import type { FoundPlaces } from "@/lib/documents/editor-selection";
import { useDelayedVisible } from "@/components/ui/delayed-skeleton";
import { useEditorPlace } from "./editor-place";
import type { ReadSelection } from "./office-surface";
import type { MoreItem } from "../preview/toolbar/preview-toolbar";
import styles from "./document-window.module.css";

const TranslateDialog = lazy(() => import("./translate-dialog").then((module) => ({ default: module.TranslateDialog })));

/** What a document's window needs to ask a conversation for changes and a translation, to show what changed, and to
 *  take it back. Office and PDF files only: text files have their own way (line comments and the source editor). */
export function useDocumentRequests({ readSelection, controller, state, projectId, path, sessionId, openedFrom, readOnly, active, savedPath, report }: {
  /** Tells what is selected in the ONLYOFFICE editor; null while none is open. */
  readSelection: RefObject<ReadSelection | null>;
  controller: DocumentController; state: DocumentControllerState;
  projectId: string; path: string; sessionId?: string; readOnly: boolean;
  /** The conversation this file was opened from. */
  openedFrom?: string;
  /** Whether the window shows an Office or PDF file. */
  active: boolean;
  /** The path on the Worker's computer, with the edits of this window saved to it. */
  savedPath: () => Promise<string | null>;
  /** Shows a failure in the window; "" takes it away. */
  report: (problem: string) => void;
}) {
  const { text } = useTranslation();
  const key = `${projectId}\n${path}\n${sessionId ?? ""}`;
  const editing = state.status === "dirty" || state.status === "saving" || Boolean(state.draft);
  const asked = useAskedChange(key, active ? state.snapshot : null, editing);
  const [asking, setAsking] = useState(false);
  // Why the content is shown although a place was selected in the editor, and where it opens.
  const [picking, setPicking] = useState<{ note: string; near?: FoundPlaces["near"] } | null>(null);
  // What is typed in the request stays when the document is read again meanwhile.
  const typed = useRef("");
  const [translating, setTranslating] = useState(false);
  const [undoing, setUndoing] = useState(false);
  const [unread, setUnread] = useState(false);
  const changed = Boolean(asked?.after);

  // What the conversation wrote is read as soon as the Worker says so, unless edits of the user's own wait here.
  const read = useEffectEvent(() => {
    if (controller.hasLocalChanges()) return;
    setUnread(false);
    // When it cannot be read now, the window's own notice offers to read it again.
    void controller.refresh().then(() => { setPicking(null); setAsking(true); report(""); }, (failure: unknown) => { setUnread(true); report(failure instanceof Error ? failure.message : String(failure)); });
  });
  const waiting = active && Boolean(asked) && state.externalChanged === true;
  useEffect(() => { if (waiting) read(); }, [waiting]);

  async function say(message: (saved: string) => string, how: "send" | "add") {
    const saved = await savedPath() ?? path;
    const [{ deliverRequest }, { documentChat }] = await Promise.all([import("@/lib/chat/send/document-request"), import("@/lib/chat/resources/target-chat")]);
    const chat = documentChat(openedFrom);
    const done = deliverRequest(chat?.key ?? null, projectId, message(saved), how);
    if (done === "new") return;
    const title = chat?.title ? `“${chat.title}”` : text("the conversation", "对话");
    showToast(done === "sent" ? text(`Sent to ${title}`, `已发送到${title}`) : text(`Added to the message in ${title}`, `已加入${title}的消息`));
  }
  const requests: DocumentRequests | undefined = active ? {
    openedFrom, typed: { read: () => typed.current, keep: (value) => { typed.current = value; } },
    async ask(place, request, how) {
      // A change that came from elsewhere before the request is none that Undo takes back.
      if (controller.getState().externalChanged && !controller.hasLocalChanges()) await controller.refresh();
      await say((saved) => changeMessage(saved, place, request, text), how);
      const before = controller.getState().snapshot;
      // Several requests before the first change belong together: Undo goes back to before all of them.
      if (before && (!asked || asked.after)) setAskedChange(key, { before });
      return "";
    },
  } : undefined;

  const editorPlace = useEditorPlace({ controller, state, documentKey: key, readOnly, readSelection, requests, report,
    showContent: (note, near) => { setPicking({ note, near }); setAsking(true); } });
  const pointing = editorPlace.looking || editorPlace.open;
  const waitingLong = useDelayedVisible(editorPlace.looking, 400);

  /** Shows a change that was made without a request from here. */
  function showExternal() {
    if (state.snapshot) setAskedChange(key, { before: state.snapshot });
  }
  async function undo() {
    if (!asked?.after || undoing) return;
    setUndoing(true);
    try {
      await controller.checkForUpdates();
      if (controller.getState().externalChanged) return; // It changed again and is read again; the bar stays for a second look.
      setAskedChange(key, null);
      controller.update(asked.before.bytes);
      await controller.flush();
      await controller.refresh();
      report("");
      showToast(text("The change is undone. The changed version is in History.", "修改已撤销。修改后的版本在“历史”中。"));
    } catch (failure) {
      report(failure instanceof Error ? failure.message : String(failure));
    } finally { setUndoing(false); }
  }

  const items: MoreItem[] = active ? [
    { key: "ask-change", label: text("Ask for a change", "请求修改"), icon: MessageSquarePlus, checked: asking || pointing, disabled: !state.snapshot,
      onSelect: () => {
        if (pointing) editorPlace.cancel();
        else if (asking) setAsking(false);
        else void editorPlace.start();
      } },
    ...(canTranslate(path) ? [{ key: "translate", label: text("Translate…", "翻译…"), icon: Languages, disabled: !state.snapshot, onSelect: () => setTranslating(true) }] : []),
  ] : [];

  const bar = !active ? null : changed ? <div className={styles.updateNotice} role="status">
    <span>{text("This document was changed.", "此文档已被修改。")}</span>
    {!asking ? <button type="button" className={styles.toolButton} onClick={() => { setPicking(null); setAsking(true); }}>{text("Show what changed", "显示修改之处")}</button> : null}
    {readOnly ? <span>{text("To undo it, use Undo below the reply that made the change.", "如需撤销，请在作出修改的回复下方点击“撤回”。")}</span>
      : <button type="button" className={styles.toolButton} disabled={undoing} onClick={() => void undo()}>{text("Undo", "撤销")}</button>}
    <button type="button" className={styles.toolButton} onClick={() => { setAskedChange(key, null); setAsking(false); }}>{text("Keep", "保留")}</button>
  </div> : state.externalChanged && !asked && !controller.hasLocalChanges() ? <div className={styles.updateNotice} role="status">
    <span>{text("File changed on disk.", "磁盘上的文件已修改。")}</span>
    <button type="button" className={styles.toolButton} onClick={showExternal}>{text("Show what changed", "显示修改之处")}</button>
  </div> : null;

  const dialog = active && translating ? <Suspense fallback={null}><TranslateDialog path={path} open onClose={() => setTranslating(false)} openedFrom={openedFrom}
    onTranslate={async (language, terms) => {
      await say((saved) => translateMessage(saved, text(language[0], language[1]), terms, text), "send");
      return "";
    }} /></Suspense> : null;

  const note = !active ? null : waitingLong ? <div className={styles.updateNotice} role="status"><span>{text("Looking for the selected place…", "正在查找选中的位置…")}</span></div>
    : asking && !changed && picking?.note ? <div className={styles.updateNotice} role="status"><span>{picking.note}</span></div> : null;

  return {
    requests, bar, dialog, note, items, asking: active && asking,
    /** The editor waits while its selection is looked up and the request is written: an edit would move the place. */
    pointing: active && pointing,
    /** The request for the place selected in the editor, or the places to choose from. */
    pointed: active && !asking ? editorPlace.panel : null,
    /** Where the content opens. */
    near: picking?.near,
    /** The document before the change, whose differences are marked. */
    before: active && changed ? asked!.before.bytes : undefined,
    /** The change on disk is being read here: the window's own notice of it says nothing more. */
    followed: bar !== null && !(unread && waiting) || (waiting && !unread && !controller.hasLocalChanges()),
  };
}
