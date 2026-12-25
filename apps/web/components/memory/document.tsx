"use client";
import { useEffect, useRef, useState } from "react";
import { EditorPanel } from "./parts";
import { Button } from "@/components/ui/button";
import { DelayedLoading } from "@/components/ui/delayed-skeleton";
import { memoryDraft, parseMemoryOrigins } from "./data/autosave";
import { UnifiedDiff } from "@/components/chat/messages/turn-files/unified-diff";
import { useTranslation } from "@/lib/i18n";
import { dateText } from "@/lib/i18n/format";
import styles from "./memory-page.module.css";
import { useMemoryUrl } from "./data/api";
import type { TopicOrigins } from "./markdown/origin-marks";
import { errorDetailText } from "@/lib/net/error-text";

interface Revision { revision: string; timestamp: string; message: string }
/** A memory file as the server answers it. */
interface FileReply { content?: string; origin?: TopicOrigins["origin"]; paragraphs?: TopicOrigins["paragraphs"]; error?: unknown }
/** A page of a file's history, one revision's diff, or a failure. */
interface HistoryReply { entries?: Revision[]; has_more?: boolean; diff?: string; error?: unknown }

async function readHistory(response: Response): Promise<HistoryReply> {
  const data = await response.json() as HistoryReply;
  if (!response.ok) throw new Error(errorDetailText(data.error, `HTTP ${response.status}`));
  return data;
}
export function MemoryDocument({ path, url, title, badge, meta, leading, scrollToBlockId, onDelete, onPreviewClick, onSaved, onRemovedChange, onGone }: {
  path: string; url: string; title: string; badge?: React.ReactNode; meta: string[];
  leading?: React.ReactNode;
  scrollToBlockId?: string | null;
  /** ``removed``: a save already removed the file, so nothing is left to delete on the server. */
  onDelete?: (target: { removed: boolean }) => void | Promise<void>; onPreviewClick?: (e: React.MouseEvent) => void;
  onSaved?: () => void;
  /** A save removed the file (headings only) or brought it back. */
  onRemovedChange?: () => void;
  /** The file is not there (deleted elsewhere): the page closes this editor. */
  onGone?: () => void;
}) {
  const { text } = useTranslation();
  const api = useMemoryUrl();
  const [draft] = useState(() => memoryDraft(url));
  const [state, setState] = useState(draft.state);
  const [mode, setMode] = useState<"preview" | "edit" | "history">("preview");
  const [entries, setEntries] = useState<Revision[]>([]);
  const [more, setMore] = useState(false);
  const [revision, setRevision] = useState("");
  const [diff, setDiff] = useState("");
  const [error, setError] = useState("");
  const [busy, setBusy] = useState(false);
  const [restoring, setRestoring] = useState(false);
  const [latest, setLatest] = useState<string | null>(null);
  // Initial origins come from `draft.load()` in the same GET that loads the
  // document. Only re-fetch origins after an actual save or restore lands.
  useEffect(() => {
    if (state.saveCount === 0) return;
    let active = true;
    fetch(url)
      .then(async response => (response.ok ? await response.json() as FileReply : null))
      .then(data => { if (active) draft.publish({ origins: parseMemoryOrigins(data) }); })
      .catch(() => { /* keep existing origins if refresh fails */ });
    return () => { active = false; };
  }, [url, draft, state.saveCount]);
  useEffect(() => {
    const listener = () => setState(draft.state);
    draft.listeners.add(listener);
    void draft.load();
    const leaving = () => { void draft.flush(); };
    const beforeUnload = (event: BeforeUnloadEvent) => {
      leaving();
      if (draft.unsaved) { event.preventDefault(); event.returnValue = ""; }
    };
    window.addEventListener("pagehide", leaving);
    window.addEventListener("beforeunload", beforeUnload);
    return () => {
      draft.listeners.delete(listener);
      window.removeEventListener("pagehide", leaving);
      window.removeEventListener("beforeunload", beforeUnload);
      void draft.flush();
    };
  }, [draft]);
  useEffect(() => {
    if (state.loaded && !state.saving && state.content === state.base) onSaved?.();
  }, [state.base, state.saving, state.loaded, onSaved, state.content]);
  useEffect(() => { if (state.gone) onGone?.(); }, [state.gone, onGone]);
  const removed = useRef(state.removed);
  useEffect(() => {
    if (removed.current === state.removed) return;
    removed.current = state.removed;
    onRemovedChange?.();
  }, [state.removed, onRemovedChange]);
  useEffect(() => {
    if (mode !== "history") return;
    let active = true;
    setBusy(true); setError(""); setEntries([]); setRevision(""); setDiff("");
    fetch(api("/api/memory/history?" + new URLSearchParams({ path })))
      .then(readHistory)
      .then(data => { if (active) { const list = data.entries ?? []; setEntries(list); setMore(data.has_more === true); setRevision(list[0]?.revision || ""); } })
      .catch(error => { if (active) setError(String(error)); })
      .finally(() => { if (active) setBusy(false); });
    return () => { active = false; };
  }, [api, mode, path, state.base]);
  useEffect(() => {
    if (mode !== "history" || (!revision && latest === null)) return;
    let active = true;
    setDiff(""); setBusy(true); setError("");
    const request = latest !== null
      ? fetch(api("/api/memory/diff"), { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify({ before: latest, after: state.content }) })
      : fetch(api("/api/memory/history?" + new URLSearchParams({ path, revision })));
    request.then(readHistory)
      .then(data => { if (active) setDiff(data.diff ?? ""); })
      .catch(error => { if (active) setError(String(error)); })
      .finally(() => { if (active) setBusy(false); });
    return () => { active = false; };
  }, [api, mode, path, revision, state.content, latest]);
  async function older() {
    setBusy(true); setError("");
    try {
      const response = await fetch(api("/api/memory/history?" + new URLSearchParams({ path, offset: String(entries.length) })));
      const data = await readHistory(response);
      setEntries(previous => [...previous, ...(data.entries ?? [])]); setMore(data.has_more === true);
    } catch (error) { setError(String(error)); } finally { setBusy(false); }
  }
  async function reviewLatest() {
    try {
      const response = await fetch(url);
      const data = await response.json() as FileReply;
      if (!response.ok) throw new Error(errorDetailText(data.error, text("Could not load memory", "无法加载记忆")));
      setLatest(data.content ?? ""); setMode("history");
    } catch (error) { setError(String(error)); }
  }
  async function restore() {
    if (draft.state.saving || draft.unsaved) return;
    setRestoring(true); draft.publish({ restoring: true }); setError("");
    try {
      const response = await fetch(api("/api/memory/restore"), {
        method: "POST", headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ path, revision, base_content: draft.state.base }),
      });
      const data = await response.json() as FileReply & { warning?: unknown };
      if (!response.ok) throw new Error(errorDetailText(data.error, text("Could not restore version", "无法恢复版本")));
      draft.undoStack.push(draft.state.content);
      draft.redoStack = [];
      draft.editVersion++;
      const restored = data.content ?? "";
      const nextOrigins = parseMemoryOrigins(data);
      draft.publish({
        content: restored,
        base: restored,
        error: "",
        warning: typeof data.warning === "string" ? data.warning : "",
        ...(nextOrigins ? { origins: nextOrigins } : {}),
        saveCount: draft.state.saveCount + 1,
      });
      draft.persist();
      setMode("preview");
    } catch (error) { setError(String(error)); } finally { setRestoring(false); draft.publish({ restoring: false }); }
  }
  const tools = (
    <Button
      type="button"
      variant="elevated"
      size="sm"
      aria-pressed={mode === "history"}
      onClick={() => {
        setLatest(null);
        setMode((current) => (current === "history" ? "preview" : "history"));
      }}
    >
      {text("History", "历史")}
    </Button>
  );
  const notices = <>
    {state.error && <div role="alert" className={styles.editorNotice}>
      {state.error} <Button type="button" variant="link" size="xs" className="ml-[10px]" onClick={() => draft.retry()}>{text("Retry", "重试")}</Button>{" "}
      <Button type="button" variant="link" size="xs" className="ml-[10px]" onClick={reviewLatest}>{text("Review latest", "查看最新版本")}</Button>
    </div>}
    {state.failing && <div role="status" className={styles.editorNotice}>
      {text("Not saved yet; trying again.", "还没保存，正在重试。")} <Button type="button" variant="link" size="xs" className="ml-[10px]" onClick={() => draft.retry()}>{text("Retry", "重试")}</Button>
    </div>}
    {state.warning && <div role="alert" className={styles.editorNotice}>{state.warning}</div>}
  </>;
  return <>
    <EditorPanel title={title} badge={badge} meta={meta} origins={state.origins} leading={leading} scrollToBlockId={scrollToBlockId}
      state={{ content: state.content, viewMode: mode }}
      onChange={content => draft.edit(content)} onViewMode={setMode} readOnly={restoring || state.restoring}
      onKeyDown={event => {
        if (restoring || state.restoring || event.nativeEvent.isComposing || !(event.metaKey || event.ctrlKey)) return;
        if (event.key.toLowerCase() === "z") { event.preventDefault(); if (event.shiftKey) draft.redo(); else draft.undo(); }
        else if (event.key.toLowerCase() === "y") { event.preventDefault(); draft.redo(); }
      }}
      onDelete={onDelete && state.loaded && !state.saving && !draft.unsaved && !restoring ? () => onDelete({ removed: state.removed }) : undefined}
      onPreviewClick={onPreviewClick} tools={tools} notices={notices} loading={!state.loaded}
      detail={mode === "history" ? <div className={`${styles.historyPanel} flex flex-1 min-h-0 overflow-hidden`}>
        <div className={styles.revisionList}>
          {entries.map(entry => <button type="button" key={entry.revision} aria-pressed={revision === entry.revision && latest === null} className={styles.revisionRow} onClick={() => { setLatest(null); setRevision(entry.revision); }}>
            <time>{dateText(text, entry.timestamp, "exact")}</time>
            <span>{entry.message}</span><code>{entry.revision.slice(0, 8)}</code>
          </button>)}
          {more && <Button type="button" variant="elevated" size="sm" className="mt-2" disabled={busy} onClick={older}>{text("Load older versions", "加载更早版本")}</Button>}
          {!busy && !entries.length && !error && <p className="text-fs-sm text-text-muted">{text("No recorded changes for this file.", "该文件尚无修改记录。")}</p>}
        </div>
        <div className="flex min-w-0 flex-1 flex-col gap-3 overflow-auto p-[16px]">
          {latest !== null ? (
            <Button
              type="button"
              className="self-start"
              disabled={restoring || state.saving}
              onClick={() => {
                draft.publish({ base: latest, error: "" });
                draft.persist();
                setLatest(null);
                draft.schedule();
              }}
            >
              {text("Replace latest with this draft", "用当前草稿替换最新版本")}
            </Button>
          ) : revision ? (
            <Button
              type="button"
              className="self-start"
              disabled={busy || restoring || state.saving || draft.unsaved || !!state.error}
              onClick={restore}
            >
              {text("Restore this version", "恢复此版本")}
            </Button>
          ) : null}
          {error && <p role="alert" className="text-fs-sm text-destructive">{error}</p>}
          {busy ? (
            <DelayedLoading loading rows={4} />
          ) : diff ? (
            <div className="min-w-0 overflow-x-auto">
              <UnifiedDiff diff={diff} />
            </div>
          ) : (
            <p className="text-fs-sm text-text-muted">{text("No changes.", "没有修改。")}</p>
          )}
        </div>
      </div> : undefined}
    />
  </>;
}
