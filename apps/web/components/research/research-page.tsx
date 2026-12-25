"use client";

/**
 * The page of one research (`/research?session=…&id=…`): the report with its
 * contents, its marks and its numbered sources, each with the text that was
 * read; before there is a report, the plan and what was read so far.
 */
import { useCallback, useEffect, useMemo, useRef, useState, type MouseEvent, type ReactNode } from "react";
import { usePathname, useSearchParams } from "next/navigation";
import { BookOpen, ChevronDown, ChevronRight, Download, ExternalLink, Trash2 } from "lucide-react";

import { Button } from "@/components/ui/button";
import { confirmAction } from "@/components/ui/confirm-dialog";
import { CopyButton } from "@/components/ui/copy-button";
import { DelayedLoading } from "@/components/ui/delayed-skeleton";
import { DropdownMenu, DropdownMenuContent, DropdownMenuItem, DropdownMenuTrigger } from "@/components/ui/dropdown-menu";
import { ManageEmptyState, ManagePage, ManagePageHeader } from "@/components/ui/manage-page";
import { MotionDrawer } from "@/components/ui/disclosure-motion";
import { MenuRow } from "@/components/ui/menu/menu-parts";
import { itemCls, MENU_ITEM_STATES, MENU_PANEL } from "@/components/ui/menu/menu-styles";
import { SimpleSelect } from "@/components/ui/select";
import { cn } from "@/lib/utils";
import { SECONDS, useNow } from "@/lib/clock/use-now";
import { showToast } from "@/lib/format-utils/toast";
import { useTranslation } from "@/lib/i18n";
import { dateText } from "@/lib/i18n/format";
import { navigate } from "@/lib/nav/navigate";
import {
  changeResearch, downloadReport, EXPORT_FORMATS, noteResearch, progressParts, readResearch, readResearchList, readSourceText, reasonText, refusalText,
  reportPath, statusText, useSessionResearch, type ExportFormat, type Research, type ResearchDetail, type ResearchReport, type ResearchSource,
} from "@/lib/research/research-state";
import { sanitizeHtml } from "@/lib/runtime-bridge/dom/markdown-render";
import { shownResearch, type Shown } from "@/lib/research/shown-research";
import { useCenterTabs } from "@/lib/tabs/center-tabs-store";
import { openSession } from "@/lib/tabs/navigation/open-session";
import styles from "./research.module.css";

export function ResearchPage() {
  const { text } = useTranslation();
  const query = useSearchParams();
  const pathname = usePathname();
  const tab = useCenterTabs((state) => state.activeId);
  const shown = shownResearch(tab, pathname, { session: query?.get("session") ?? "", id: query?.get("id") ?? "" });
  return (
    <ManagePage>
      {shown ? <Loaded key={`${shown.session}/${shown.id}`} {...shown} /> : <>
        <ManagePageHeader title={text("Research", "研究")} />
        <ManageEmptyState
          icon={<BookOpen />}
          title={text("No research is open", "没有打开的研究")}
          description={text("Begin one in a conversation with /research and a question. Its report opens here.", "在对话中输入 /research 和问题即可开始，报告会在这里打开。")}
          action={<Button onClick={() => navigate("/chat")}>{text("New chat", "新对话")}</Button>}
        />
      </>}
    </ManagePage>
  );
}

function Loaded({ session, id }: Shown) {
  const { text } = useTranslation();
  const [detail, setDetail] = useState<ResearchDetail | null>(null);
  const [version, setVersion] = useState<number | undefined>(undefined);
  const [error, setError] = useState("");
  const [gone, setGone] = useState(false);
  const [asked, setAsked] = useState(0);
  const live = useSessionResearch(session);
  const current = live?.id === id ? live : null;
  // Read again when something new was read or written, not for every second of progress.
  const news = current ? `${current.status}/${current.source_count}/${current.report?.version ?? 0}/${current.report?.created_at ?? 0}` : "";

  useEffect(() => {
    const controller = new AbortController();
    readResearch(session, id, version, controller.signal).then((answer) => {
      setDetail(answer);
      setError("");
      noteResearch(session, answer.research);
    }).catch((cause: unknown) => {
      if (controller.signal.aborted) return;
      if ((cause as { status?: number }).status === 404) setGone(true);
      else setError(refusalText(cause, text));
    });
    return () => controller.abort();
  }, [session, id, version, news, asked, text]);

  const header = <ManagePageHeader title={text("Research", "研究")} actions={[
    { label: text("Conversation", "对话"), onClick: () => openSession(session) },
  ]} />;
  if (gone) return <>{header}<ManageEmptyState icon={<BookOpen />} title={text("This research no longer exists", "这项研究已不存在")}
    description={text("It was removed, or its conversation was deleted.", "它已被删除，或者所在的对话已删除。")} /></>;
  if (error && !detail) return <>{header}<ManageEmptyState icon={<BookOpen />} title={text("The research could not be read", "无法读取这项研究")}
    description={error} action={<Button onClick={() => setAsked((count) => count + 1)}>{text("Try again", "重试")}</Button>} /></>;
  if (!detail) return <>{header}<DelayedLoading rows={6} className="p-6" /></>;

  async function remove() {
    const sure = await confirmAction({
      title: text("Delete this research?", "删除这项研究？"),
      description: text("Its reports and the text of its sources are deleted. This cannot be undone. The conversation stays.",
        "报告和来源正文会一并删除，无法撤销。对话会保留。"),
      confirmLabel: text("Delete", "删除"), destructive: true,
    });
    if (!sure) return;
    try {
      await changeResearch(session, id, { action: "delete" }, text);
      setGone(true);
    } catch (cause) {
      showToast(cause instanceof Error ? cause.message : String(cause), { tone: "error" });
    }
  }

  return <>
    {header}
    <div className="min-h-0 flex-1 overflow-auto">
      <OtherResearch session={session} id={id} />
      {detail.report
        ? <Report session={session} detail={detail} report={detail.report} onVersion={setVersion} onDelete={() => void remove()} />
        : <Unfinished session={session} detail={detail} onDelete={() => void remove()} />}
    </div>
  </>;
}

/** The other researches of this conversation, when it has more than one. */
function OtherResearch({ session, id }: Shown) {
  const { text } = useTranslation();
  const [items, setItems] = useState<Research[]>([]);
  useEffect(() => {
    const controller = new AbortController();
    readResearchList(session, controller.signal).then((answer) => setItems(answer.items)).catch(() => { /* the shown one stays */ });
    return () => controller.abort();
  }, [session, id]);
  if (items.length < 2) return null;
  return (
    <div className="mx-auto w-full max-w-[760px] px-6 pt-4">
      <SimpleSelect
        size="sm" className="w-full" aria-label={text("Research of this conversation", "本对话的研究")} value={id}
        options={items.map((one) => ({ value: one.id, label: `${one.title} · ${statusText(one, text)}` }))}
        onValueChange={(next) => navigate(reportPath(session, next), true)}
      />
    </div>
  );
}

const FORMAT_LABELS: Record<ExportFormat, [string, string]> = {
  docx: ["Word (.docx)", "Word（.docx）"], pdf: ["PDF", "PDF"], md: ["Markdown", "Markdown"], html: ["Web page (.html)", "网页（.html）"],
};

function Report({ session, detail, report, onVersion, onDelete }: {
  session: string; detail: ResearchDetail; report: ResearchReport; onVersion: (version: number) => void; onDelete: () => void;
}) {
  const { text } = useTranslation();
  const { research } = detail;
  const body = useRef<HTMLDivElement>(null);
  const [saving, setSaving] = useState(false);
  const [found, setFound] = useState<number | null>(null);
  const place = useRef(-1);
  const html = useMemo(() => sanitizeHtml(report.html), [report.html]);
  const outline = report.headings.filter((heading) => heading.level <= 4);
  const marks = report.unsourced_count + report.own_count + report.figures_count;

  const toHeading = useCallback((index: number) => {
    body.current?.querySelectorAll("h1, h2, h3, h4, h5, h6")[index]?.scrollIntoView({ block: "start" });
  }, []);
  function toMark() {
    const all = [...(body.current?.querySelectorAll<HTMLElement>("[data-mark]") ?? [])];
    if (!all.length) return;
    for (const mark of all) delete mark.dataset.found;
    place.current = (place.current + 1) % all.length;
    const mark = all[place.current];
    mark.dataset.found = "";
    mark.scrollIntoView({ block: "center" });
  }
  function toSource(event: MouseEvent) {
    const link = (event.target as HTMLElement).closest<HTMLElement>("a[data-source]");
    if (!link) return;
    event.preventDefault();
    const k = Number(link.dataset.source);
    setFound(k);
    document.getElementById(`research-source-${k}`)?.scrollIntoView({ block: "center" });
  }
  async function save(format: ExportFormat) {
    setSaving(true);
    try {
      await downloadReport(session, research.id, report.version, format);
    } catch (cause) {
      const body = (cause as { body?: string }).body ?? "";
      const noBrowser = body.includes("no_browser");
      const noPdf = noBrowser || (format === "pdf" && body.includes("export_failed"));
      const print = text("Save the web page instead, open it in a browser and choose Print, then Save as PDF.",
        "可以改为保存网页，在浏览器中打开后选择“打印”，再存为 PDF。");
      showToast(noBrowser ? `${text(
        "A PDF is made with Chrome, Edge or Chromium, and none is installed on the computer OpenProgram runs on.",
        "生成 PDF 需要 Chrome、Edge 或 Chromium，运行 OpenProgram 的电脑上没有安装。",
      )} ${print}` : noPdf ? `${refusalText(cause, text)} ${print}` : refusalText(cause, text), { tone: "error", duration: noPdf ? 9000 : undefined });
    } finally {
      setSaving(false);
    }
  }

  const contents = (
    <ol className="m-0 list-none p-0">
      {report.headings.map((heading, index) => (heading.level <= 4 ? (
        <li key={heading.id}>
          <Button variant="ghost" size="sm" className={styles.entry} data-level={heading.level} onClick={() => toHeading(index)}>{heading.text}</Button>
        </li>
      ) : null))}
    </ol>
  );
  const shownOutline = outline.length > 1;

  return (
    <div className={cn("mx-auto grid w-full max-w-[1120px] grid-cols-[minmax(0,1fr)] gap-x-8 px-6 pt-4 pb-16 max-[760px]:px-3.5", shownOutline && "min-[1000px]:grid-cols-[220px_minmax(0,1fr)]")}>
      {shownOutline ? <nav className="hidden max-h-[calc(100vh-120px)] self-start overflow-auto min-[1000px]:sticky min-[1000px]:top-4 min-[1000px]:block" aria-label={text("Contents", "目录")}>
        <p className={styles.contentsTitle}>{text("Contents", "目录")}</p>{contents}
      </nav> : null}
      <article className="mx-auto w-full min-w-0 max-w-[760px]">
        <h1 className={styles.reportTitle}>{report.title}</h1>
        <p className={styles.about}>{dateText(text, report.created_at, "full")} · {report.about}</p>
        <div className="mb-3 flex flex-wrap items-center gap-1.5">
          <DropdownMenu>
            <DropdownMenuTrigger asChild>
              <Button size="sm" disabled={saving}><Download aria-hidden="true" />{saving ? text("Saving…", "正在保存…") : text("Save as", "另存为")}<ChevronDown aria-hidden="true" /></Button>
            </DropdownMenuTrigger>
            <DropdownMenuContent align="start" className={MENU_PANEL}>
              {EXPORT_FORMATS.map((format) => (
                <DropdownMenuItem key={format} className={cn(itemCls(false), MENU_ITEM_STATES)} onSelect={() => void save(format)}>
                  <MenuRow glyph={format === "html" ? "global" : "document-text"} label={text(...FORMAT_LABELS[format])} />
                </DropdownMenuItem>
              ))}
            </DropdownMenuContent>
          </DropdownMenu>
          {marks ? <Button variant="elevated" size="sm" onClick={toMark}>{text(`Next of ${marks} marks`, `下一处标记（共 ${marks} 处）`)}</Button> : null}
          {research.versions.length > 1 ? (
            <SimpleSelect
              size="sm" className="w-auto" aria-label={text("Version of the report", "报告版本")} value={String(report.version)}
              options={[...research.versions].reverse().map((one) => ({
                value: String(one.version), label: `${text(`Version ${one.version}`, `版本 ${one.version}`)} · ${dateText(text, one.created_at, "full")}`,
              }))}
              onValueChange={(value) => onVersion(Number(value))}
            />
          ) : null}
          <DeleteButton onDelete={onDelete} />
        </div>
        {shownOutline ? <Disclosure className="my-3 min-[1000px]:hidden" label={text("Contents", "目录")}>{contents}</Disclosure> : null}
        {/* Drawn by the Worker from the report's Markdown with raw HTML escaped, and cleaned once more. */}
        <div ref={body} className={styles.report} lang={report.language} onClick={toSource} dangerouslySetInnerHTML={{ __html: html }} />
        <Sources session={session} id={research.id} title={text("Sources", "来源")} sources={report.cited} found={found} />
        <Sources session={session} id={research.id} title={text("Read, but not cited", "已阅读但未引用")} sources={report.others} />
        <Searches detail={detail} />
      </article>
    </div>
  );
}

function Unfinished({ session, detail, onDelete }: { session: string; detail: ResearchDetail; onDelete: () => void }) {
  const { text } = useTranslation();
  const live = useSessionResearch(session);
  const research = live?.id === detail.research.id ? live : detail.research;
  const now = useNow(research.active_since ? SECONDS : null, (research.active_since ?? 0) * 1000);
  const reason = reasonText(research, text);
  return (
    <div className="mx-auto grid w-full max-w-[1120px] grid-cols-[minmax(0,1fr)] gap-x-8 px-6 pt-4 pb-16 max-[760px]:px-3.5">
      <article className="mx-auto w-full min-w-0 max-w-[760px]">
        <h1 className={styles.reportTitle}>{research.title}</h1>
        <p className={styles.about}>{statusText(research, text)} · {progressParts(research, now, text).join(" · ")}</p>
        {reason ? <p className={styles.warn}>{reason}</p> : null}
        <div className="mb-3 flex flex-wrap items-center gap-1.5">
          <Button size="sm" onClick={() => openSession(session)}>{text("Open the conversation", "打开对话")}</Button>
          {["stopped", "cancelled", "planned"].includes(research.status) ? <DeleteButton onDelete={onDelete} /> : null}
        </div>
        {research.plan ? <>
          <h2 className={styles.sectionTitle}>{text("Plan", "计划")}</h2>
          <ol className={styles.questions}>{research.plan.questions.map((question, index) => <li key={index}>{question}</li>)}</ol>
        </> : null}
        <Sources session={session} id={research.id} title={text("Read so far", "目前已阅读")} sources={detail.research.sources} />
        <Searches detail={detail} />
      </article>
    </div>
  );
}

function DeleteButton({ onDelete }: { onDelete: () => void }) {
  const { text } = useTranslation();
  return <Button variant="ghost" size="sm" onClick={onDelete}><Trash2 aria-hidden="true" />{text("Delete", "删除")}</Button>;
}

function Disclosure({ label, className, children }: { label: string; className?: string; children: ReactNode }) {
  const [open, setOpen] = useState(false);
  return (
    <div className={className}>
      <Button variant="ghost" size="sm" className="text-text-muted" aria-expanded={open} onClick={() => setOpen(!open)}>
        <ChevronRight className={cn("op-disclosure-chev", open && "rotate-90")} aria-hidden="true" />{label}
      </Button>
      <MotionDrawer open={open}>{children}</MotionDrawer>
    </div>
  );
}

function Searches({ detail }: { detail: ResearchDetail }) {
  const { text } = useTranslation();
  const { searches } = detail.research;
  if (!searches.length) return null;
  return (
    <Disclosure className="mt-7" label={text(`What was searched (${detail.research.search_count})`, `搜索过的内容（${detail.research.search_count}）`)}>
      <ul className={styles.questions}>{searches.map((search, index) => <li key={index}>{search.query || text("(no query named)", "（未给出查询）")}</li>)}</ul>
    </Disclosure>
  );
}

const KINDS: Record<ResearchSource["kind"], [string, string]> = {
  page: ["", ""], file: ["File", "文件"],
  excerpt: ["Read as an excerpt by the provider's search", "由模型服务商的搜索以摘录方式阅读"],
  opened: ["Opened by the agent; its text is not known here", "Agent 打开过；这里没有它的正文"],
};

function Sources({ session, id, title, sources, found = null }: {
  session: string; id: string; title: string; sources: ResearchSource[]; found?: number | null;
}) {
  if (!sources.length) return null;
  return <>
    <h2 className={styles.sectionTitle}>{title}</h2>
    <ol className="m-0 grid list-none gap-0.5 p-0">
      {sources.map((source) => <Source key={source.n} session={session} id={id} source={source} found={found !== null && found === source.k} />)}
    </ol>
  </>;
}

function Source({ session, id, source, found }: { session: string; id: string; source: ResearchSource; found: boolean }) {
  const { text } = useTranslation();
  const [read, setRead] = useState<string | null>(null);
  const [open, setOpen] = useState(false);
  const web = /^https?:\/\//i.test(source.address);
  const kept = source.kind === "page" || source.kind === "file" || (source.kind === "excerpt" && Boolean(source.length));
  async function toggle() {
    setOpen(!open);
    if (open || read !== null) return;
    try {
      setRead((await readSourceText(session, id, source.n)).text || text("Its text was not kept.", "没有保存它的正文。"));
    } catch (cause) {
      setRead(refusalText(cause, text));
    }
  }
  return (
    <li className={styles.source} id={source.k ? `research-source-${source.k}` : undefined} data-found={found ? "" : undefined}>
      <span className={styles.number}>{source.k ? `[${source.k}]` : "·"}</span>
      <span>
        <span className={styles.sourceTitle}>{source.title || source.address}</span>
        {web ? <a className={styles.address} href={source.address} target="_blank" rel="noopener noreferrer">{source.address} <ExternalLink className="inline size-[11px]" aria-hidden="true" /></a>
          : <span className={styles.address}>{source.address} <CopyButton value={source.address} label={text("Copy path", "复制路径")} /></span>}
        {KINDS[source.kind][0] ? <span className={styles.address}>{text(...KINDS[source.kind])}</span> : null}
      </span>
      {kept ? <Button variant="ghost" size="xs" aria-expanded={open} onClick={() => void toggle()}>{open ? text("Hide", "收起") : text("What was read", "阅读的正文")}</Button> : <span />}
      <MotionDrawer open={open} className="col-[2/-1]"><pre className={styles.sourceText}>{read ?? "…"}</pre></MotionDrawer>
    </li>
  );
}
