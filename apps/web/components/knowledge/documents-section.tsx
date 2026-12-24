"use client";

import { useDeferredValue, useEffect, useState } from "react";
import { ExternalLink, FileText } from "lucide-react";

import { SettingsSection } from "@/components/settings/settings-ui";
import { Badge } from "@/components/ui/badge";
import { Button } from "@/components/ui/button";
import { DelayedLoading } from "@/components/ui/delayed-skeleton";
import { Dialog, DialogContent, DialogDescription, DialogHeader, DialogTitle } from "@/components/ui/dialog";
import { ManageIconButton, ManageRow } from "@/components/ui/manage-page";
import { SearchInput } from "@/components/ui/search-input";
import { Tabs, TabsList, TabsTrigger } from "@/components/ui/tabs";
import { isAbort } from "@/lib/abilities/kept-read";
import { placeText, type Place } from "@/lib/files/file-place";
import { useTranslation } from "@/lib/i18n";
import {
  documentCount, readDocuments, readPassages, reasonText, refusalText, searchKnowledge,
  type Collection, type Hit, type KnowledgeDocument, type Passage,
} from "@/lib/knowledge/collections";
import { openPlace } from "./open-place";

type View = "documents" | "problems" | "search";
/** Documents and passages the Worker answers at a time. */
const PAGE = 100;

const isAddress = (path: string) => /^https?:\/\//i.test(path);

/** The document at a place: a file in the viewer, a web page in the browser. Nothing for a note, whose text is here. */
function OpenButton({ kind, path, place }: { kind: string; path: string; place: Place }) {
  const { text } = useTranslation();
  if (kind === "note") return null;
  return (
    <ManageIconButton label={text(`Open ${path}`, `打开 ${path}`)} tooltip={text("Open", "打开")}
      onClick={() => { if (isAddress(path)) window.open(path, "_blank", "noopener"); else openPlace(path, place); }}>
      <ExternalLink size={16} aria-hidden />
    </ManageIconButton>
  );
}

/** What was read of one document, as the search finds it. Mounted while it is open. */
function PassagesDialog({ collection, document, kind, onClose }: {
  collection: string; document: KnowledgeDocument; kind: string; onClose: () => void;
}) {
  const { text } = useTranslation();
  const [passages, setPassages] = useState<Passage[] | null>(null);
  const [failure, setFailure] = useState<string | null>(null);
  const [offset, setOffset] = useState(0);
  useEffect(() => {
    let live = true;
    readPassages(collection, document.id, offset).then(
      (answer) => { if (live) setPassages((shown) => offset ? [...shown ?? [], ...answer.passages] : answer.passages); },
      (error) => { if (live) setFailure(refusalText(error, text)); },
    );
    return () => { live = false; };
  }, [collection, document.id, offset, text]);
  return (
    <Dialog open onOpenChange={(open) => { if (!open) onClose(); }}>
      <DialogContent className="flex max-h-[86vh] flex-col overflow-hidden sm:max-w-[720px]">
        <DialogHeader>
          <DialogTitle className="min-w-0 truncate pr-8">{document.title}</DialogTitle>
          <DialogDescription>{text("The text the search reads, passage by passage.", "搜索所使用的文字，按段落列出。")}</DialogDescription>
        </DialogHeader>
        <div className="min-h-0 flex-1 overflow-y-auto">
          {failure ? <p role="alert" className="text-fs-xs text-destructive">{failure}</p> : null}
          {!passages && !failure ? <DelayedLoading label={text("Loading", "正在加载")} /> : null}
          {passages?.map((passage) => (
            <article key={passage.number} className="border-b border-border py-3">
              <div className="flex items-center justify-between gap-2">
                <span className="text-fs-xs text-text-muted">{[placeText(passage.place, text), passage.heading].filter(Boolean).join(" · ")}</span>
                <OpenButton kind={kind} path={document.path} place={passage.place} />
              </div>
              <p className="text-fs-sm whitespace-pre-wrap [overflow-wrap:anywhere]">{passage.content}</p>
            </article>
          ))}
          {passages && passages.length < document.passages ? (
            <Button type="button" variant="elevated" className="mt-3" onClick={() => setOffset(passages.length)}>{text("Show more", "显示更多")}</Button>
          ) : null}
        </div>
      </DialogContent>
    </Dialog>
  );
}

/** The documents of a collection, those that could not be read with the reason, and a search as a conversation makes it. */
export function DocumentsSection({ collection }: { collection: Collection }) {
  const { text } = useTranslation();
  const [view, setView] = useState<View>("documents");
  const [words, setWords] = useState("");
  const asked = useDeferredValue(words.trim());
  const [limit, setLimit] = useState(PAGE);
  const [rows, setRows] = useState<{ total: number; documents: KnowledgeDocument[] } | null>(null);
  const [hits, setHits] = useState<Hit[] | null>(null);
  const [failure, setFailure] = useState<string | null>(null);
  const [opened, setOpened] = useState<KnowledgeDocument | null>(null);

  // Read again when an update ends, and after a pause in typing.
  const stamp = `${collection.documents}:${collection.not_read}:${collection.checked_at}:${collection.status}`;
  useEffect(() => {
    const abort = new AbortController();
    const fail = (error: unknown) => { if (!abort.signal.aborted && !isAbort(error)) setFailure(refusalText(error, text)); };
    const timer = setTimeout(async () => {
      setFailure(null);
      try {
        if (view === "search") {
          const found = asked ? (await searchKnowledge(asked, collection.id, abort.signal)).hits : null;
          if (!abort.signal.aborted) setHits(found);
          return;
        }
        const documents: KnowledgeDocument[] = [];
        let total = 0;
        do {
          const page = await readDocuments(collection.id, { problems: view === "problems", text: asked, offset: documents.length }, abort.signal);
          documents.push(...page.documents);
          total = page.total;
          if (!page.documents.length) break;
        } while (documents.length < Math.min(limit, total));
        if (!abort.signal.aborted) setRows({ total, documents });
      } catch (error) { fail(error); }
    }, asked ? 200 : 0);
    return () => { clearTimeout(timer); abort.abort(); };
  }, [view, asked, limit, collection.id, stamp, text]);

  const kindOf = (source: string) => collection.sources.find((item) => item.id === source)?.kind ?? "file";
  const choose = (next: string) => { setView(next as View); setRows(null); setHits(null); setLimit(PAGE); };

  return (
    <SettingsSection title={text("Content", "内容")} description={text(
      "What was read, and what a conversation finds. Select a document to see its text.",
      "已读取的文档，以及会话能搜索到的内容。选择文档可查看其文字。",
    )}>
      <div className="flex flex-col gap-3 pt-4">
        <div className="flex flex-wrap items-center gap-2">
          <Tabs value={view} onValueChange={choose}>
            <TabsList aria-label={text("Content", "内容")}>
              <TabsTrigger value="documents">{text("Documents", "文档")}</TabsTrigger>
              <TabsTrigger value="problems">{text("Not fully read", "未完整读取")}{collection.not_read ? ` (${collection.not_read})` : ""}</TabsTrigger>
              <TabsTrigger value="search">{text("Try a search", "试搜索")}</TabsTrigger>
            </TabsList>
          </Tabs>
          <SearchInput className="min-w-40 flex-1" value={words} onChange={(value) => { setWords(value); setLimit(PAGE); }}
            placeholder={view === "search" ? text("Search as a conversation does…", "按会话的方式搜索…") : text("Filter by name…", "按名称筛选…")}
            aria-label={view === "search" ? text("Search the collection", "搜索知识库") : text("Filter documents", "筛选文档")} />
        </div>
        {failure ? <p role="alert" className="text-fs-xs text-destructive">{failure}</p> : null}
        {view === "search" ? (
          hits?.length ? hits.map((hit, index) => (
            <article key={index} className="border-b border-border pb-3">
              <div className="flex items-center justify-between gap-2">
                <span className="min-w-0 truncate text-fs-sm font-medium">{hit.title}
                  <span className="font-normal text-text-muted">{[" ", placeText(hit.place, text), hit.heading && hit.heading !== hit.title ? hit.heading : ""].filter(Boolean).join(" · ")}</span></span>
                {hit.state === "gone" ? <Badge variant="warning">{text("File not found", "未找到文件")}</Badge>
                  : hit.state === "changed" ? <Badge variant="muted">{text("Changed since it was read", "读取后已改动")}</Badge> : null}
                {hit.state === "gone" ? null : <OpenButton kind={hit.kind} path={hit.path} place={hit.place} />}
              </div>
              <p className="line-clamp-6 text-fs-xs whitespace-pre-wrap text-text-muted [overflow-wrap:anywhere]">{hit.content}</p>
            </article>
          )) : <p className="text-fs-xs text-text-muted" role="status">{!asked ? text("Enter words or a question.", "请输入词语或问题。")
            : hits ? text("Nothing in this collection matches these words.", "此知识库中没有匹配的内容。") : ""}</p>
        ) : !rows ? (failure ? null : <DelayedLoading label={text("Loading documents", "正在加载文档")} />)
          : rows.documents.length ? (
            <div>
              {rows.documents.map((document) => {
                return <ManageRow key={document.id} icon={<FileText size={16} />} name={document.title}
                  description={<span data-tip={document.path}>{document.reason ? reasonText(document.reason, text) : document.path}</span>}
                  onClick={document.passages ? () => setOpened(document) : undefined}
                  actions={<OpenButton kind={kindOf(document.source)} path={document.path} place={{}} />} />;
              })}
              {rows.documents.length < rows.total ? (
                <div className="flex items-center gap-3 pt-3">
                  <Button type="button" variant="elevated" onClick={() => setLimit(rows.documents.length + PAGE)}>{text("Show more", "显示更多")}</Button>
                  <span className="text-fs-xs text-text-muted">{text(`${rows.documents.length} of ${documentCount(rows.total, text)}`, `已显示 ${rows.documents.length} / ${rows.total}`)}</span>
                </div>
              ) : null}
            </div>
          ) : <p className="text-fs-xs text-text-muted" role="status">{asked ? text("No document matches.", "没有匹配的文档。")
            : view === "problems" ? text("Everything was read.", "全部内容均已读取。") : text("No documents yet.", "还没有文档。")}</p>}
      </div>
      {opened ? <PassagesDialog collection={collection.id} document={opened} kind={kindOf(opened.source)} onClose={() => setOpened(null)} /> : null}
    </SettingsSection>
  );
}
