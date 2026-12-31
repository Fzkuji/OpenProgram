// The app's two places: the welcome page until a project is open, then the project's workspace.
import { createContext, useCallback, useContext, useEffect, useRef, useState } from "react";
import { showToast } from "@/lib/format-utils/toast";
import { cancel, currentProject, loadSaved, op, setProject, store, type Saved } from "./api";
import { baseName, type Brief, type Overview, type Stand, type Task } from "./model";
import { Welcome } from "./Welcome";
import { Workspace } from "./Workspace";
import { FolderDialog } from "./FolderDialog";

export type Route = { page: "overview" } | { page: "changes" } | { page: "task"; task: string };

export interface Step { key: string; label: string; state: "run" | "done" | "fail"; seconds?: number }
export interface Job {
  id?: string; task: string; kind: "check"; title: string; started: number;
  steps: Step[]; done?: boolean; error?: string; result?: any;
}

export interface ProjectRef { name: string; path: string }

interface Ctx {
  saved: Saved; home: string; projects: ProjectRef[]; view: Overview | null; route: Route; job: Job | null;
  go(route: Route): void; refresh(): Promise<void>;
  openFolder(): void; openProject(path: string): Promise<boolean>; initRepo(path: string): Promise<boolean>;
  closeProject(): void; forget(path: string): void;
  check(task: Task, inputs: Record<string, string>): void;
  stop(): void;
  /** Bumped when the project's files may have changed (a check ran, a reply ended). */
  changes: number; touched(): void;
  /** What the reader is doing now: suggesting the kind of work, or reading where the tasks stand. */
  reading: "kind" | "scan" | null;
  suggestKind(): void; scan(): void;
  setBrief(brief: Partial<Brief>): Promise<boolean>;
  setProgress(change: { task: string; state: Stand } | { confirm: true }): Promise<void>;
}
const AppContext = createContext<Ctx>(null as unknown as Ctx);
export const useApp = () => useContext(AppContext);

export function isFolderProblem(message: string) {
  return /is not a folder|is not a Git repository/.test(message);
}

function isChooserUnavailable(message: string) {
  return /no folder chooser|folder chooser did not open|osascript|Apple events|not authorized/i.test(message);
}

/** The backend's error, in the author's words where it is one the author can act on. */
export function explain(message: string) {
  const protectedDir = message.match(/(?:ValueError:\s*)?(.+?) is a protected folder and cannot be initialized as a Git repository/);
  if (protectedDir) return `「${baseName(protectedDir[1])}」是系统或顶层常用目录，不能直接初始化为 Git 仓库，请选具体的项目文件夹。`;
  const insideRepo = message.match(/(?:ValueError:\s*)?(.+?) is inside an existing Git repository/);
  if (insideRepo) return `「${baseName(insideRepo[1])}」已经位于另一个 Git 仓库内，请直接打开外层仓库或换一个独立文件夹。`;
  const hasRepos = message.match(/(?:ValueError:\s*)?(.+?) contains existing Git repositories/);
  if (hasRepos) return `「${baseName(hasRepos[1])}」下面已包含其他 Git 仓库，请直接打开其中一个子文件夹。`;
  const repo = message.match(/(?:ValueError:\s*)?(.+?) is not a Git repository/);
  if (repo) return `「${baseName(repo[1])}」不是 Git 仓库，没法在里面跑任务。`;
  if (/is not a folder/.test(message)) return "这个文件夹不存在了。";
  // Before the cloud drive's: this message names one too.
  if (/Git did not answer|did not answer in time/.test(message)) return "读取这个项目超时了（Git 没有响应）。如果它在云盘里，请先让文件夹可离线使用。";
  const cloud = message.match(/(?:ValueError:\s*)?(.+?) is in a cloud drive/);
  if (cloud) return `「${baseName(cloud[1])}」在云盘里，文件还没下载到本机，暂时读不了。请启动云盘并把这个文件夹设为可离线使用，或者先打开别的项目。`;
  if (/(application Python environment|application dependency installation|environments\/[^/\s]+\/(?:bin|Scripts)\/python)/i.test(message)) {
    return "应用运行环境异常（Python 解释器或依赖失效），请重启 OpenProgram 或在“应用”页重装依赖。";
  }
  return message.replace(/^\w+Error:\s*/, "");
}

export function App() {
  const [ready, setReady] = useState(false);
  const [saved, setSaved] = useState<Saved>({});
  const [home, setHome] = useState("");
  const [projects, setProjects] = useState<ProjectRef[]>([]);
  const [view, setView] = useState<Overview | null>(null);
  const [route, setRoute] = useState<Route>({ page: "overview" });
  const [job, setJob] = useState<Job | null>(null);
  const [welcomeError, setWelcomeError] = useState("");
  const [initCandidate, setInitCandidate] = useState("");
  const [browsing, setBrowsing] = useState(false);
  const [changes, setChanges] = useState(0);
  const [reading, setReading] = useState<Ctx["reading"]>(null);
  const readingRef = useRef<Ctx["reading"]>(null);
  const jobRef = useRef<Job | null>(null);
  const initRepoRef = useRef<(path: string) => Promise<boolean>>(async () => false);

  const updateJob = (change: (j: Job) => Job) => setJob((j) => (jobRef.current = j ? change(j) : j));

  const openProject = useCallback(async (path: string) => {
    setProject(path);
    try {
      const v = await op<Overview>("overview");
      setView(v); setRoute({ page: "overview" }); setWelcomeError(""); setInitCandidate(""); setReady(true);
      setSaved(await store((s) => ({
        ...s, project: v.project,
        recent: [{ path: v.project, name: baseName(v.project), branch: v.branch, head: v.head, at: new Date().toISOString() },
          ...(s.recent || []).filter((r) => r.path !== v.project)].slice(0, 12),
      })));
      return true;
    } catch (e) {
      const raw = (e as Error).message || "";
      setProject(view?.project || "");
      if (view) {
        showToast(explain(raw), {
          tone: "error",
          action: /is not a Git repository/.test(raw) ? { label: "初始化 Git 仓库", run: () => { void initRepoRef.current(path); } } : undefined,
        });
      } else {
        setWelcomeError(explain(raw));
        setInitCandidate(/is not a Git repository/.test(raw) ? path : "");
      }
      return false;
    }
  }, [view]);

  const initRepo = useCallback(async (path: string) => {
    try {
      const res = await op<{ project: string }>("init_repo", { path });
      const target = res?.project || path;
      setInitCandidate("");
      setWelcomeError("");
      op<{ projects?: ProjectRef[] }>("projects")
        .then((found) => { if (found?.projects) setProjects(found.projects); })
        .catch(() => {});
      return await openProject(target);
    } catch (e) {
      const msg = explain((e as Error).message || "");
      setInitCandidate("");
      if (view) showToast(msg, { tone: "error" });
      else setWelcomeError(msg);
      return false;
    }
  }, [view, openProject]);
  initRepoRef.current = initRepo;

  useEffect(() => {
    (async () => {
      const s = await loadSaved();
      setSaved(s);
      let found: { home: string; bound: string; bound_is_repo: boolean; projects?: ProjectRef[] } | null = null;
      try {
        found = await op<{ home: string; bound: string; bound_is_repo: boolean; projects?: ProjectRef[] }>("projects");
      } catch (e) {
        setWelcomeError(explain((e as Error).message || ""));
      }
      setHome(found?.home || "");
      setProjects(found?.projects || []);
      const start = s.project || (found?.bound_is_repo ? found.bound : "");
      if (start) {
        setProject(start);
        // The page opens whatever state the remembered project is in: one that cannot be read,
        // or does not answer in time, leaves the welcome page with the reason.
        const late = new Promise<never>((_, no) => setTimeout(() => no(new Error("the project did not answer in time")), 45000));
        // Another project may be picked meanwhile (⌘O): this one's answer is then of no use.
        try {
          const last = await Promise.race([op<Overview>("overview"), late]);
          if (currentProject() === start) setView(last);
        } catch (e) {
          if (currentProject() === start) {
            setProject("");
            setWelcomeError(`没能打开上次的项目：${explain((e as Error).message || "")}`);
          }
        }
      }
      setReady(true);
    })();
  }, []);

  const openFolder = useCallback(async () => {
    try {
      const got = await op<{ path?: string; cancelled?: boolean }>("pick_folder", view ? { start: view.project } : {});
      if (got.path) await openProject(got.path);
    } catch (e) {
      const message = (e as Error).message || "";
      if (isChooserUnavailable(message)) {
        setBrowsing(true);              // no system chooser here: the page's own folder browser
      } else if (view) {
        showToast(explain(message), { tone: "error" });
      } else {
        setWelcomeError(explain(message));
      }
    }
  }, [view, openProject]);

  useEffect(() => {
    const onKey = (e: KeyboardEvent) => {
      if ((e.metaKey || e.ctrlKey) && e.key.toLowerCase() === "o") { e.preventDefault(); openFolder(); }
    };
    window.addEventListener("keydown", onKey);
    return () => window.removeEventListener("keydown", onKey);
  }, [openFolder]);

  const refresh = useCallback(async () => {
    try { setView(await op<Overview>("overview")); } catch (e) { showToast(explain((e as Error).message), { tone: "error" }); }
  }, []);

  const closeProject = () => { setView(null); setProject(""); setRoute({ page: "overview" }); store((s) => ({ ...s, project: "" })).then(setSaved); };
  const forget = (path: string) => store((s) => ({ ...s, recent: (s.recent || []).filter((r) => r.path !== path) })).then(setSaved);

  const onEvent = (e: any) => updateJob((j) => {
    const key = `${e.workflow || ""}|${e.stage || ""}`;
    const steps = [...j.steps];
    const open = steps.findIndex((s) => s.key === key && s.state === "run");
    const state: Step["state"] = e.error ? "fail" : e.event === "start" ? "run" : "done";
    if (open >= 0 && state !== "run") steps[open] = { ...steps[open], state, seconds: e.seconds };
    else if (!(e.stage || "").startsWith("run ")) steps.push({ key, label: e.stage || "", state, seconds: e.seconds });
    return { ...j, steps };
  });

  const start = async (task: Task, kind: Job["kind"], name: string, input: object) => {
    if (jobRef.current && !jobRef.current.done) { showToast("还有一个任务在跑，等它结束再开始", { tone: "warn" }); return; }
    const fresh: Job = { task: task.name, kind, title: task.title, started: Date.now(), steps: [] };
    jobRef.current = fresh; setJob(fresh);
    try {
      const result = await op(name, input, onEvent, (id) => updateJob((j) => ({ ...j, id })));
      updateJob((j) => ({ ...j, done: true, result }));
      await refresh();
      setChanges((n) => n + 1);
      showToast(`${task.title}：${result?.status === "FAIL" ? "有问题" : result?.status === "BLOCKED" ? "被挡住" : "通过"}`,
        { action: { label: "查看", run: () => setRoute({ page: "task", task: task.name }) } });
    } catch (e) {
      updateJob((j) => ({ ...j, done: true, error: explain((e as Error).message) }));
      showToast(`${task.title} 没有跑完：${explain((e as Error).message)}`, { tone: "error" });
    }
  };

  /** One reader call at a time; the overview shows it until it ends. */
  const read = async (what: "kind" | "scan", name: string) => {
    if (readingRef.current) return;
    readingRef.current = what; setReading(what);
    try { await op(name); await refresh(); }
    catch (e) { showToast(`${what === "kind" ? "没读完论文" : "没盘点完"}：${explain((e as Error).message)}`, { tone: "error" }); }
    finally { readingRef.current = null; setReading(null); }
  };

  const ctx: Ctx = {
    saved, home, projects, view, route, job, go: setRoute, refresh, openFolder, openProject, initRepo, closeProject, forget,
    check: (task, inputs) => start(task, "check", "run_task", { task: task.name, inputs }),
    changes, touched: () => { setChanges((n) => n + 1); void refresh(); },
    stop: () => { if (jobRef.current?.id) cancel(jobRef.current.id).catch(() => {}); },
    reading, suggestKind: () => read("kind", "suggest_kind"), scan: () => read("scan", "scan"),
    setBrief: async (brief) => {
      try { await op("set_brief", brief); await refresh(); return true; }
      catch (e) { showToast(explain((e as Error).message), { tone: "error" }); return false; }
    },
    setProgress: async (change) => {
      try { await op("set_progress", change); await refresh(); }
      catch (e) { showToast(explain((e as Error).message), { tone: "error" }); }
    },
  };

  if (!ready) return <div className="shadcn-scale grid h-full place-items-center text-sm text-text-muted">正在打开…</div>;
  return (
    <AppContext.Provider value={ctx}>
      {view ? <Workspace /> : (
        <Welcome
          error={welcomeError}
          initCandidate={initCandidate}
          onDismiss={() => { setWelcomeError(""); setInitCandidate(""); }}
        />
      )}
      <FolderDialog
        open={browsing}
        onOpenChange={setBrowsing}
        start={view?.project || home}
        onChoose={async (path) => { if (await openProject(path)) setBrowsing(false); }}
        onInitRepo={async (path) => { if (await initRepo(path)) setBrowsing(false); }}
      />
    </AppContext.Provider>
  );
}
