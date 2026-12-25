"use client";

/**
 * /knowledge — the knowledge collections: files, folders, web pages and notes that conversations search
 * (openprogram/state/knowledge). One of the Abilities tabs (components/capabilities); a collection opens in
 * the place of the list.
 */
import { useCallback, useEffect, useRef, useState } from "react";
import { useSearchParams } from "next/navigation";
import { BookOpenText, RotateCcw, Trash2 } from "lucide-react";

import { PlusIcon, SearchIcon } from "@/components/animated-icons";
import { SchemaSettings } from "@/components/settings/sections/schema-settings";
import { Button } from "@/components/ui/button";
import { confirmAction } from "@/components/ui/confirm-dialog";
import { DelayedLoading } from "@/components/ui/delayed-skeleton";
import { ManageEmptyState, ManageIconButton, ManageRow, managePageStyles as shared } from "@/components/ui/manage-page";
import { isAbort, keep, lastKept, readUntilAnswered } from "@/lib/abilities/kept-read";
import { showToast } from "@/lib/format-utils/toast";
import { useTranslation } from "@/lib/i18n";
import {
  deleteCollection, documentCount, KNOWLEDGE_KEY, KNOWLEDGE_TOPIC, progressText, readKnowledge, refusalText, restoreCollection,
  type Collection, type KnowledgeList, type RemovedCollection,
} from "@/lib/knowledge/collections";
import { useChanged } from "@/lib/net/ws/changes";
import { CollectionDialog } from "./collection-dialog";
import { CollectionView } from "./collection-view";
import { CollectionBadge } from "./state-badge";

export function KnowledgePage({ query = "", reloadNonce }: { query?: string; reloadNonce?: number }) {
  const { text } = useTranslation();
  const [list, setList] = useState<KnowledgeList | null>(() => lastKept<KnowledgeList>(KNOWLEDGE_KEY) ?? null);
  const [refused, setRefused] = useState<string | null>(null);
  const [creating, setCreating] = useState(false);
  const lifetime = useRef<AbortController | null>(null);

  // The address names the collection that is open, for a reload and for links to it.
  const asked = useSearchParams()?.get("collection") ?? null;
  const [opened, setShown] = useState(asked);
  const [followed, setFollowed] = useState(asked);
  if (followed !== asked) {
    setFollowed(asked);
    setShown(asked);
  }
  const setOpened = useCallback((id: string | null) => {
    setShown(id);
    const url = new URL(window.location.href);
    if (id) url.searchParams.set("collection", id); else url.searchParams.delete("collection");
    window.history.replaceState(window.history.state, "", url.pathname + url.search);
  }, []);

  const reload = useCallback(async () => {
    const signal = lifetime.current?.signal;
    try {
      const answer = await readUntilAnswered(KNOWLEDGE_KEY, readKnowledge, signal);
      if (!signal?.aborted) { setList(answer); setRefused(null); }
    } catch (error) {
      // Only a final answer comes here; a connection problem is tried again.
      if (!isAbort(error)) setRefused(refusalText(error, text));
    }
  }, [text]);
  useEffect(() => {
    const abort = new AbortController();
    lifetime.current = abort;
    void reload();
    return () => abort.abort();
  }, [reload, reloadNonce]);
  useChanged(KNOWLEDGE_TOPIC, reload);

  /** Show an action's answer at once, and read the list behind it. */
  const changed = useCallback((next?: Collection) => {
    if (next) setList((shown) => {
      if (!shown) return shown;
      const known = shown.collections.some((item) => item.id === next.id);
      const collections = known ? shown.collections.map((item) => (item.id === next.id ? { ...item, ...next } : item)) : [...shown.collections, next];
      const updated = { ...shown, collections };
      keep(KNOWLEDGE_KEY, updated);
      return updated;
    });
    void reload();
  }, [reload]);

  async function restore(item: RemovedCollection) {
    try { changed(await restoreCollection(item.id)); } catch (error) { showToast(refusalText(error, text), { tone: "error" }); }
  }
  async function erase(item: RemovedCollection) {
    if (!(await confirmAction({
      title: text(`Delete "${item.name}" for good?`, `彻底删除“${item.name}”？`),
      description: text("Its notes and the copies it holds are deleted. The files and folders it read stay.", "其中的笔记和文件副本会被删除，它读取过的文件和文件夹不受影响。"),
      confirmLabel: text("Delete", "删除"),
      destructive: true,
    }))) return;
    try { await deleteCollection(item.id); void reload(); } catch (error) { showToast(refusalText(error, text), { tone: "error" }); }
  }

  if (refused) return <div className={shared.errorBar} role="alert">{refused}</div>;
  if (!list) return <DelayedLoading className="p-5" label={text("Loading collections", "正在加载知识库")} />;
  const dialog = creating ? <CollectionDialog onSaved={(saved) => { changed(saved); setOpened(saved.id); }} onClose={() => setCreating(false)} /> : null;

  const shown = list.collections.find((item) => item.id === opened);
  if (shown) {
    return <div className={shared.body}><CollectionView key={shown.id} collection={shown} keptDays={list.kept_days} onChanged={changed} onBack={() => setOpened(null)} /></div>;
  }

  const words = query.trim().toLowerCase();
  const matching = words ? list.collections.filter((item) => `${item.name}\n${item.description}`.toLowerCase().includes(words)) : list.collections;
  const uses = (item: Collection) => item.everywhere ? text("Every conversation", "所有对话")
    : [
      item.projects.length && text(`${item.projects.length} ${item.projects.length === 1 ? "project" : "projects"}`, `${item.projects.length} 个项目`),
      item.agents.length && text(`${item.agents.length} ${item.agents.length === 1 ? "Agent" : "Agents"}`, `${item.agents.length} 个 Agent`),
    ].filter(Boolean).join(text(", ", "，")) || text("Only conversations that choose it", "仅限选择了它的对话");
  const add = <Button type="button" onClick={() => setCreating(true)}><PlusIcon size={16} />{text("New collection", "新建知识库")}</Button>;

  return (
    <div className={shared.body}>
      <div className="mx-auto flex w-full max-w-4xl flex-col gap-6">
        {list.collections.length ? (
          <section className="flex flex-col gap-2">
            <div className="flex flex-wrap items-center justify-between gap-3">
              <p className="text-fs-sm text-text-muted">{text(
                "Files, folders, web pages and notes that your conversations can search.",
                "对话可以搜索的文件、文件夹、网页和笔记。",
              )}</p>
              {add}
            </div>
            {matching.map((item) => (
              <ManageRow key={item.id} icon={<BookOpenText size={16} />} name={item.name} meta={<CollectionBadge status={item.status} stopped={item.stopped} />}
                description={item.running ? progressText(item.running, text) : [item.description, uses(item)].filter(Boolean).join(" · ")}
                count={documentCount(item.documents, text)} onClick={() => setOpened(item.id)} />
            ))}
            {matching.length ? null : <ManageEmptyState compact icon={<SearchIcon size={20} />} title={text("No matching collections", "没有匹配的知识库")} />}
          </section>
        ) : (
          <ManageEmptyState icon={<BookOpenText size={20} />} title={text("Give your conversations something to look up", "让对话可以查阅你的资料")}
            description={text(
              "A collection holds files, folders, web pages and notes. Conversations search it and link the page, sheet or line an answer comes from.",
              "知识库包含文件、文件夹、网页和笔记。对话会搜索它，并链接到答案所在的页、工作表或行。",
            )} action={add} />
        )}
        {list.unreadable.length ? (
          <p role="alert" className="text-fs-xs text-destructive">{text(
            `The record of ${list.unreadable.length} ${list.unreadable.length === 1 ? "collection" : "collections"} cannot be read: ${list.unreadable.join(", ")}`,
            `有 ${list.unreadable.length} 个知识库的记录无法读取：${list.unreadable.join("，")}`,
          )}</p>
        ) : null}
        {list.removed.length ? (
          <section className="flex flex-col gap-2">
            <h3 className="text-fs-sm font-medium">{text("Removed", "已移除")}</h3>
            <p className="text-fs-xs text-text-muted">{text(`Deleted for good after ${list.kept_days} days.`, `${list.kept_days} 天后彻底删除。`)}</p>
            {list.removed.map((item) => (
              <ManageRow key={item.id} icon={<BookOpenText size={16} />} name={item.name}
                description={text(`${item.sources} ${item.sources === 1 ? "source" : "sources"}`, `${item.sources} 个来源`)}
                actions={<>
                  <ManageIconButton label={text(`Restore ${item.name}`, `恢复 ${item.name}`)} tooltip={text("Restore", "恢复")} onClick={() => void restore(item)}><RotateCcw size={16} aria-hidden /></ManageIconButton>
                  <ManageIconButton label={text(`Delete ${item.name} for good`, `彻底删除 ${item.name}`)} tooltip={text("Delete for good", "彻底删除")} danger onClick={() => void erase(item)}><Trash2 size={16} aria-hidden /></ManageIconButton>
                </>} />
            ))}
          </section>
        ) : null}
        {list.collections.length ? <SchemaSettings group="Knowledge" /> : null}
      </div>
      {dialog}
    </div>
  );
}
