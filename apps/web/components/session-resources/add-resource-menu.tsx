"use client";

import { useState, type ComponentType } from "react";
import { ChevronLeft, FileText, Globe, LayoutDashboard, Plus, Search } from "lucide-react";
import { Button } from "@/components/ui/button";
import { Popover, PopoverContent, PopoverTrigger } from "@/components/ui/popover";
import { useTranslation } from "@/lib/i18n";
import { useCurrentProject } from "@/lib/files/files-shared";
import { useProjectFileSearch } from "@/lib/files/use-project-file-search";
import { jsonFetch } from "@/lib/net/fetch-client";
import { useCenterTabs } from "@/lib/tabs/center-tabs-store";
import { webTabId } from "@/lib/tabs/center-tab-ids";
import { attachWebTabResource } from "@/lib/tabs/transfer/tab-resource-drop";
import { desktopBridge } from "@/lib/desktop/desktop-bridge";
import { recoverSessionResources } from "@/lib/chat/resources/session-resources";
import { createWorkbenchFile } from "@/lib/workbench/create-workbench";
import { pinnedKindFor, pinnedResourceUrl, webAddress, workbenchFileName, WORKBENCH_FOLDER } from "@/lib/chat/resources/pinned-resources";
import styles from "./add-resource-menu.module.css";

type Step = "workbench" | "file" | "web";
type Mode = "menu" | Step;
type Icon = ComponentType<{ size?: number; "aria-hidden"?: boolean | "true" }>;

const STEPS: { step: Step; icon: Icon; tone: string }[] = [
  { step: "workbench", icon: LayoutDashboard, tone: "orange" },
  { step: "file", icon: FileText, tone: "cyan" },
  { step: "web", icon: Globe, tone: "green" },
];

/** Adding to a conversation's Resources by hand: a new workbench, a file
 *  or workbench already in the project, or a webpage. `variant="empty"`
 *  lays the three choices out in the panel itself (nothing is listed yet);
 *  `variant="button"` keeps them behind a small Add button. */
export function AddResourceMenu({ sessionId, variant = "button" }: { sessionId: string; variant?: "button" | "empty" }) {
  const { text } = useTranslation();
  const project = useCurrentProject({ sessionId, chatKey: sessionId });
  const [open, setOpen] = useState(false);
  const [mode, setMode] = useState<Mode>("menu");
  const [value, setValue] = useState("");
  const [busy, setBusy] = useState(false);
  const [failure, setFailure] = useState<string | null>(null);
  const search = useProjectFileSearch(project?.id, value, open && mode === "file");
  const canOpenPages = Boolean(desktopBridge());

  const labels: Record<Step, { title: string; detail: string }> = {
    workbench: { title: text("New workbench", "新建工作台"), detail: text("A board you can put anything on", "一块什么都能放的台面") },
    file: { title: text("File or workbench", "文件或工作台"), detail: text("Already in this project", "从项目里挑一个") },
    web: {
      title: text("Webpage", "网页"),
      detail: canOpenPages ? text("Open a page and keep it here", "打开网页并留在这里") : text("Only in the desktop app", "仅桌面版可用"),
    },
  };

  const go = (next: Mode) => {
    setMode(next);
    setValue(next === "web" ? "https://" : next === "workbench" ? text("Workbench", "工作台") : "");
    setFailure(null);
  };
  const pick = (step: Step) => { go(step); setOpen(true); };
  const close = () => { setOpen(false); go("menu"); };
  const run = async (work: () => Promise<void>) => {
    setBusy(true);
    setFailure(null);
    try { await work(); close(); }
    catch (error) { setFailure(error instanceof Error ? error.message : String(error)); }
    finally { setBusy(false); }
  };

  const noProject = () => new Error(text("This conversation has no project.", "这个会话没有所属项目。"));
  const pin = async (kind: "workbench" | "file", target: string) => {
    if (!project) throw noProject();
    await jsonFetch(pinnedResourceUrl(sessionId), {
      method: "POST", body: JSON.stringify({ kind, target, project_id: project.id }),
    });
    void recoverSessionResources(sessionId).catch(() => undefined);
    useCenterTabs.getState().openFileTab(project.id, target);
  };
  const createWorkbench = () => run(async () => {
    if (!project) throw noProject();
    await pin("workbench", await createWorkbenchFile(project.id, value));
  });
  const addFile = (path: string) => run(() => pin(pinnedKindFor(path), path));
  const openPage = () => run(async () => {
    const url = webAddress(value);
    if (!url) throw new Error(text("Type a web address.", "请输入网址。"));
    useCenterTabs.getState().openWebTab(url);
    const tabId = webTabId(url);
    // The page registers with the native browser a moment after its tab opens.
    let last: unknown = null;
    for (let attempt = 0; attempt < 12; attempt += 1) {
      try { await attachWebTabResource(tabId, sessionId); return; }
      catch (error) { last = error; await new Promise((resolve) => setTimeout(resolve, 500)); }
    }
    throw last instanceof Error ? last : new Error(text("The page could not be added.", "网页没能加入资源。"));
  });

  const options = (
    <div className="flex flex-col gap-0.5">
      {STEPS.map(({ step, icon: StepIcon, tone }) => (
        <button key={step} type="button" className={styles.option} data-tone={tone}
          disabled={step === "web" && !canOpenPages} onClick={() => pick(step)}>
          <span className={styles.tile}><StepIcon size={16} aria-hidden="true" /></span>
          <span className="min-w-0">
            <strong>{labels[step].title}</strong>
            <small>{labels[step].detail}</small>
          </span>
        </button>
      ))}
    </div>
  );

  const step = mode === "menu" ? null : STEPS.find((item) => item.step === mode)!;
  const form = step && (
    <div className="flex flex-col gap-3">
      <div className={`${styles.stepHead} flex items-center gap-2`} data-tone={step.tone}>
        <Button type="button" variant="ghost" size="icon-xs" aria-label={text("Back", "返回")}
          onClick={() => go("menu")}><ChevronLeft aria-hidden="true" /></Button>
        <span className={`${styles.tile} ${styles.tileSmall}`}><step.icon size={14} aria-hidden="true" /></span>
        <strong className={styles.stepTitle}>{labels[step.step].title}</strong>
      </div>
      <form className="flex items-center gap-2" onSubmit={(event) => {
        event.preventDefault();
        if (busy) return;
        if (mode === "workbench") void createWorkbench();
        else if (mode === "web") void openPage();
        else if (search.results[0] || search.offerPath) void addFile(search.results[0] ?? search.offerPath!);
      }}>
        <span className={`${styles.field} flex min-w-0 flex-1 items-center gap-2`}>
          {mode === "file" ? <Search size={14} aria-hidden="true" /> : mode === "web" ? <Globe size={14} aria-hidden="true" /> : <LayoutDashboard size={14} aria-hidden="true" />}
          <input
            autoFocus
            value={value}
            disabled={busy}
            aria-label={mode === "workbench" ? text("Workbench name", "工作台名称") : mode === "file" ? text("File", "文件") : text("Web address", "网址")}
            placeholder={mode === "file" ? text("Search files, or type a path", "搜索文件，或输入路径") : mode === "web" ? "https://" : text("Name", "名称")}
            onFocus={(event) => { if (mode === "workbench") event.currentTarget.select(); }}
            onChange={(event) => setValue(event.target.value)}
            onKeyDown={(event) => { if (event.key === "Escape") { event.preventDefault(); close(); } }}
          />
        </span>
        {mode !== "file" && (
          <Button type="submit" size="sm" disabled={busy}>{mode === "workbench" ? text("Create", "新建") : text("Open", "打开")}</Button>
        )}
      </form>
      {mode === "workbench" && <p className={styles.hint}>{text(
        `Saved as ${WORKBENCH_FOLDER}/${workbenchFileName(value)}`, `保存为 ${WORKBENCH_FOLDER}/${workbenchFileName(value)}`)}</p>}
      {mode === "file" && (search.searching || search.offerPath) && (
        <div className="-mx-1 flex max-h-72 flex-col gap-0.5 overflow-auto">
          {search.offerPath && (
            <button type="button" className={styles.result} disabled={busy} onClick={() => void addFile(search.offerPath!)}>
              <Plus size={14} aria-hidden="true" />
              <span className="min-w-0"><strong>{text("Add this path", "添加这个路径")}</strong><small>{search.offerPath}</small></span>
            </button>
          )}
          {search.results.map((path) => (
            <button key={path} type="button" className={styles.result} disabled={busy} onClick={() => void addFile(path)}>
              {pinnedKindFor(path) === "workbench" ? <LayoutDashboard size={14} aria-hidden="true" /> : <FileText size={14} aria-hidden="true" />}
              <span className="min-w-0"><strong>{path.split("/").pop()}</strong><small>{path}</small></span>
            </button>
          ))}
          {search.error && <p className={styles.hint}>{search.error === "LIMIT_EXCEEDED"
            ? text("This project is too big to search; type the file's path from the project root.", "项目太大搜不了，可以直接输入从项目根开始的路径。")
            : `${text("Search failed: ", "搜索失败：")}${search.error}`}</p>}
          {!search.error && search.searching && !search.results.length && !search.offerPath && <p className={styles.hint}>{text("No files found", "没有找到文件")}</p>}
        </div>
      )}
      {failure && <p role="alert" className={styles.error}>{failure}</p>}
    </div>
  );

  if (variant === "empty") {
    return (
      <div className={`${styles.empty} flex flex-col gap-3`}>
        {mode === "menu" ? (
          <>
            <div>
              <p className={styles.emptyTitle}>{text("Nothing here yet", "这里还空着")}</p>
              <p className={styles.emptyText}>{text(
                "Workbenches, files and pages you add stay with this conversation.",
                "加进来的工作台、文件和网页会一直跟着这个会话。")}</p>
            </div>
            {options}
          </>
        ) : <div className="px-1 pb-1">{form}</div>}
      </div>
    );
  }

  return (
    <Popover open={open} onOpenChange={(next) => { if (next) { go("menu"); setOpen(true); } else close(); }}>
      <PopoverTrigger asChild>
        <button type="button" className={styles.pill} aria-label={text("Add to Resources", "添加到资源")}>
          <Plus size={14} aria-hidden="true" />{text("Add", "添加")}
        </button>
      </PopoverTrigger>
      <PopoverContent align="end" sideOffset={6} className="w-72 p-1.5">{mode === "menu" ? options : <div className="p-1.5">{form}</div>}</PopoverContent>
    </Popover>
  );
}
