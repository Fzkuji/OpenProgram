"use client";

/**
 * The ONLYOFFICE window: start a blank Word, Excel or PowerPoint file in the
 * current project, or open an Office document already there. The document
 * itself opens in its file tab, where the editor runs.
 */
import { useEffect, useState } from "react";
import { FileText, Presentation, Sheet } from "lucide-react";

import { Button } from "@/components/ui/button";
import { ManageEmptyState, ManagePage, ManagePageHeader, ManageSummary, managePageStyles as shared } from "@/components/ui/manage-page";
import { useCurrentProject } from "@/lib/files/files-shared";
import { searchProblemText } from "@/lib/files/search-problem";
import { useTranslation } from "@/lib/i18n";
import { useApplicationList } from "@/lib/net/application-list";
import { createOfficeDocument, listOfficeDocuments, type OfficeDocumentList, type OfficeKind } from "@/lib/office/office-documents";
import { fileExtension } from "@/lib/documents/file-formats";
import { useCenterTabs } from "@/lib/tabs/center-tabs-store";
import styles from "./windows.module.css";

const KIND_OF: Record<string, OfficeKind> = {
  docx: "docx", doc: "docx", odt: "docx", xlsx: "xlsx", xls: "xlsx", ods: "xlsx", pptx: "pptx", ppt: "pptx", odp: "pptx",
};
const ICONS = { docx: FileText, xlsx: Sheet, pptx: Presentation };

/** Each project's document list as last read: the window opened again shows it at once. */
const documentsRead = new Map<string, OfficeDocumentList>();

export function OfficeWindow() {
  const { text } = useTranslation();
  const project = useCurrentProject();
  const { builtin } = useApplicationList();
  const enabled = builtin.find(item => item.id === "office_editor")?.enabled !== false;
  const [list, setList] = useState<OfficeDocumentList | null>(() => (project ? documentsRead.get(project.id) ?? null : null));
  const documents = list?.paths ?? null;
  const problem = list?.problem ?? null;
  const [listRetry, setListRetry] = useState(0);
  const [busy, setBusy] = useState<OfficeKind | null>(null);
  const [error, setError] = useState("");

  useEffect(() => {
    if (!project) return;
    let live = true;
    let timer: ReturnType<typeof setTimeout> | undefined;
    if (listRetry === 0) setList(documentsRead.get(project.id) ?? null);
    listOfficeDocuments(project.id)
      .then(answer => {
        // A list read before stays when it cannot be read again, with the reason.
        const read = answer.problem ? { ...(documentsRead.get(project.id) ?? answer), problem: answer.problem } : answer;
        documentsRead.set(project.id, read);
        if (live) setList(read);
      })
      .catch((reason: unknown) => {
        // The list on screen stays; the read is asked again, quietly.
        if (!live) return;
        console.warn("office document list read failed; reading again", reason);
        timer = setTimeout(() => setListRetry(n => n + 1), Math.min(30_000, 1000 * 2 ** listRetry));
      });
    return () => { live = false; clearTimeout(timer); };
  }, [project, listRetry]);

  const open = (path: string) => { if (project) useCenterTabs.getState().openFileTab(project.id, path); };
  const create = async (kind: OfficeKind) => {
    if (!project) return;
    setBusy(kind);
    setError("");
    try {
      const path = await createOfficeDocument(project.id, kind);
      setList(before => ({ problem: null, ...before, total: (before?.total ?? 0) + 1, paths: [path, ...(before?.paths ?? [])] }));
      open(path);
    } catch (reason) {
      setError(String((reason as Error)?.message ?? reason));
    } finally {
      setBusy(null);
    }
  };

  const kinds: { kind: OfficeKind; title: string; detail: string }[] = [
    { kind: "docx", title: text("Document", "文档"), detail: "Word · .docx" }, // one language: a product's name
    { kind: "xlsx", title: text("Spreadsheet", "表格"), detail: "Excel · .xlsx" }, // one language: a product's name
    { kind: "pptx", title: text("Presentation", "演示文稿"), detail: "PowerPoint · .pptx" }, // one language: a product's name
  ];

  return <ManagePage>
    <ManagePageHeader
      title="ONLYOFFICE"
      toolbar={project ? <ManageSummary>{project.name}</ManageSummary> : null}
    />
    {error && <div role="alert" className={shared.errorBar}>{error}</div>}
    <div className={shared.body}>
      <div className="mx-auto flex w-full max-w-[760px] flex-col gap-6">
        {!enabled && <p className={styles.notice}>{text(
          "ONLYOFFICE is turned off on the Applications page, so documents show their content alone, read-only and without the layout.",
          "ONLYOFFICE 已在应用页关闭，文档只显示内容，只读且不带版式。",
        )}</p>}
        <section aria-label={text("New", "新建")}>
          <h2 className={styles.heading}>{text("New", "新建")}</h2>
          <div className="grid grid-cols-[repeat(auto-fit,minmax(180px,1fr))] gap-3">
            {kinds.map(({ kind, title, detail }) => {
              const Icon = ICONS[kind];
              return <button key={kind} type="button" className={styles.kind} data-kind={kind} disabled={!project || busy !== null} onClick={() => void create(kind)}>
                <span className={styles.kindIcon}><Icon size={24} aria-hidden /></span>
                <span className={`${styles.kindLabel} grid min-w-0 gap-[3px]`}><strong>{busy === kind ? text("Creating…", "正在新建…") : title}</strong><small>{detail}</small></span>
              </button>;
            })}
          </div>
        </section>
        <section aria-label={text("Documents", "文档")}>
          <h2 className={styles.heading}>{project ? text(`Documents in ${project.name}`, `${project.name} 中的文档`) : text("Documents", "文档")}</h2>
          {project === undefined || (project && documents === null) ? null : !project ? (
            <ManageEmptyState compact icon={<FileText size={20} />} title={text("No project", "没有项目")} description={text("Open a project to create and edit documents in it.", "打开一个项目后，即可在其中新建和编辑文档。")} />
          ) : problem && !documents!.length ? (
            <ManageEmptyState compact icon={<FileText size={20} />} title={problem.code === "LIMIT_EXCEEDED" ? text("This project is too large to list", "这个项目太大，无法列出文档") : text("The documents could not be listed", "无法列出文档")} description={problem.code !== "LIMIT_EXCEEDED" ? searchProblemText(text, problem) : text("Open documents from Files, or work in a smaller project to see them here. New documents still work.", "请从文件里打开文档，或在较小的项目里使用，即可在这里看到。新建文档不受影响。")} />
          ) : documents!.length === 0 ? (
            <ManageEmptyState compact icon={<FileText size={20} />} title={text("No Office documents yet", "还没有 Office 文档")} description={text("Start one above; it is saved at the top of the project.", "在上方新建一个，它会保存在项目根目录。")} />
          ) : (<>
            {problem ? <p role="status" className={styles.notice}>{text("Other documents may be missing.", "可能还有其他文档未列出。")} {searchProblemText(text, problem)}</p>
              : list!.total > documents!.length ? <p className={styles.notice}>{text(
                `The ${documents!.length} last changed of ${list!.total} documents. Open the others from Files.`,
                `共 ${list!.total} 个文档，这里是最近修改的 ${documents!.length} 个。其他文档请从文件里打开。`,
              )}</p> : null}
            <ul className={styles.list}>
              {documents!.map(path => {
                const Icon = ICONS[KIND_OF[fileExtension(path)] ?? "docx"];
                const slash = path.lastIndexOf("/");
                return <li key={path}>
                  <Button variant="ghost" className={styles.row} onClick={() => open(path)}>
                    <Icon size={16} aria-hidden data-kind={KIND_OF[fileExtension(path)] ?? "docx"} className={styles.rowIcon} />
                    <span className={styles.rowName}>{path.slice(slash + 1)}</span>
                    {slash > 0 && <span className={styles.rowDir}>{path.slice(0, slash)}</span>}
                  </Button>
                </li>;
              })}
            </ul>
          </>)}
        </section>
      </div>
    </div>
  </ManagePage>;
}
