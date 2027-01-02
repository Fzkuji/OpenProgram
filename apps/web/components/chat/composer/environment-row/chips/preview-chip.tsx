"use client";

import { useCallback, useEffect, useRef, useState } from "react";

import { SolarIcon } from "@/components/solar-icons";
import { buttonVariants } from "@/components/ui/button";
import { GROUP_LABEL, MENU_NOTE, MENU_NOTE_ERROR, MENU_PANEL, MENU_SEPARATOR, itemCls } from "@/components/ui/menu/menu-styles";
import { Popover, PopoverContent, PopoverTrigger } from "@/components/ui/popover";
import { HoverTip, TipBody } from "@/components/ui/tooltip";
import { desktopBridge } from "@/lib/desktop/bridge/bridge-api";
import { chooseAction } from "@/components/ui/confirm-dialog";
import {
  openWebPreview, previewErrorText, reachesPreviews, readWebPreviews, startWebPreview, stopWithDraft,
  type FoundPreview, type WebPreview,
} from "@/lib/execution/web-preview";
import { showToast } from "@/lib/format-utils/toast";
import { useTranslation } from "@/lib/i18n";
import { stopProcess } from "@/lib/net/execution/process-client";
import { useChanged } from "@/lib/net/ws/changes";
import { useSessionStore } from "@/lib/session-store";
import { cn } from "@/lib/utils";
import { useBoundChat } from "../../../top-bar/bound-chat";

type Previews = { previews: WebPreview[]; found?: FoundPreview[] };

/** How often a starting server is asked for its address. */
const STARTING_MS = 1000;
const RUNNING = new Set(["starting", "ready"]);

/** Serves the conversation's web project and shows its page beside the chat.
 *  The menu lists the commands found in the project (`.claude/launch.json`,
 *  package scripts and the servers of other frameworks); a click starts one,
 *  another shows or stops it. What a project still has to install is
 *  installed first, once the user agrees. Previews the Agent started are the
 *  same ones, and those of a chat that was not sent yet become the
 *  conversation's with its first message.
 *  Drawn only for a project that has such a command, with what its caller read (`given`). */
export function PreviewChip({ given }: { given: Previews | null }) {
  const { sessionId: conversationId, chatKey } = useBoundChat();
  // A draft's key is the id its conversation gets.
  const sessionId = conversationId ?? (chatKey?.startsWith("local_") ? chatKey : null);
  return <ChatPreviews key={sessionId} sessionId={sessionId} conversationId={conversationId} chatKey={chatKey} given={given} />;
}

/** The chip of one chat; another chat gets one of its own. */
function ChatPreviews({ sessionId, conversationId, chatKey, given }: {
  sessionId: string | null; conversationId: string | null; chatKey: string | null; given: Previews | null;
}) {
  const { text } = useTranslation();
  const projectId = useSessionStore((s) => (!conversationId && chatKey ? s.pendingProjectsByChat[chatKey] ?? null : null));
  const [found, setFound] = useState<FoundPreview[]>(given?.found ?? []);
  const [previews, setPreviews] = useState<WebPreview[]>(given?.previews ?? []);
  const [open, setOpen] = useState(false);
  const [busy, setBusy] = useState<string | null>(null);
  const [error, setError] = useState<string | null>(null);
  /** The preview this window started and shows once its server answers. */
  const [awaited, setAwaited] = useState<string | null>(null);
  /** The page to show beside the chat, a new object each time. */
  const [arrived, setArrived] = useState<WebPreview | null>(null);
  /** False once the chat was left: the menu that is drawn then is another one's. */
  const shown = useRef(true);
  useEffect(() => {
    shown.current = true;
    return () => { shown.current = false; };
  }, []);

  const take = useCallback((read: Previews) => {
    if (read.found) setFound(read.found);
    setPreviews(read.previews);
  }, []);
  const refresh = useCallback(async (find: boolean) => {
    if (!sessionId) return;
    const read = await readWebPreviews(sessionId, find, projectId);
    if (shown.current) take(read);
  }, [sessionId, projectId, take]);

  const [drawnProject, setDrawnProject] = useState(projectId);
  if (drawnProject !== projectId) {
    setDrawnProject(projectId);
    setAwaited(null);
  }
  const [taken, setTaken] = useState(given);
  if (taken !== given) {
    setTaken(given);
    if (given) take(given);
  }
  const answered = awaited === null ? undefined : previews.find((item) => item.id === awaited && item.status !== "starting");
  if (answered) {
    setAwaited(null);
    // A browser blocks a window opened without a click; there the menu opens it.
    const opens = answered.status === "ready" && Boolean(desktopBridge());
    setOpen(!opens);
    if (opens) setArrived({ ...answered });
  }
  useEffect(() => { if (sessionId && arrived) openWebPreview(sessionId, arrived); }, [sessionId, arrived]);

  const starting = previews.some((item) => item.status === "starting");
  const running = previews.filter((item) => RUNNING.has(item.status));
  // The server's end is written by its supervisor: a change of the process records.
  useChanged("processes", () => (running.length ? refresh(false) : undefined));
  useEffect(() => {
    if (!starting) return;
    const poll = () => {
      if (typeof document !== "undefined" && document.hidden) return;
      void refresh(false).catch(() => undefined);
    };
    const timer = setInterval(poll, STARTING_MS);
    const onVisibility = () => {
      if (typeof document !== "undefined" && !document.hidden) void refresh(false).catch(() => undefined);
    };
    if (typeof document !== "undefined") document.addEventListener("visibilitychange", onVisibility);
    return () => {
      clearInterval(timer);
      if (typeof document !== "undefined") document.removeEventListener("visibilitychange", onVisibility);
    };
  }, [starting, refresh]);

  useEffect(() => {
    if (!conversationId && sessionId && running.length) stopWithDraft(sessionId);
  }, [conversationId, sessionId, running.length]);

  useEffect(() => {
    const close = () => setOpen(false);
    window.addEventListener("topbar-close-menus", close);
    return () => window.removeEventListener("topbar-close-menus", close);
  }, []);

  if (!sessionId || (!found.length && !running.length)) return null;

  const act = async (key: string, work: () => Promise<unknown>) => {
    if (busy) return;
    setBusy(key);
    setError(null);
    try { await work(); await refresh(false); }
    catch (failure) {
      const reason = previewErrorText(failure, text);
      if (!shown.current) return void showToast(reason, { tone: "error" });
      setError(reason);
      setOpen(true);
    } finally { if (shown.current) setBusy(null); }
  };
  const start = (item: FoundPreview) => act(item.name, async () => {
    let install = false;
    if (item.install) {
      const answer = await chooseAction({
        title: text("Install the project's dependencies first?", "先安装项目的依赖？"),
        description: text(
          `They are not installed. “${item.install}” downloads the packages that ${item.install_from || "the project"} lists, for ${item.folder}. You can stop it from this menu.`,
          `依赖尚未安装。“${item.install}”会为 ${item.folder} 下载 ${item.install_from || "项目"} 中列出的软件包。可以在此菜单中停止。`,
        ),
        confirmLabel: text("Install and start", "安装并启动"),
        alternateLabel: text("Start without installing", "不安装直接启动"),
      });
      if (answer === "cancel") return;
      install = answer === "confirm";
    }
    const { preview } = await startWebPreview(sessionId, item.name, { projectId, install });
    if (!conversationId) stopWithDraft(sessionId, !shown.current);
    if (!shown.current) return;
    setAwaited(preview.id);
    setPreviews((rows) => [preview, ...rows.filter((row) => row.id !== preview.id)]);
  });
  const stop = (item: WebPreview) => act(item.id, () => stopProcess(item.id, sessionId));

  const onOpenChange = (next: boolean) => {
    if (next) {
      window.dispatchEvent(new Event("topbar-close-menus"));
      void refresh(true).catch(() => undefined);
    }
    setOpen(next);
  };

  const active = running[0];
  const label = starting ? previews.some((item) => item.status === "starting" && item.installs)
    ? text("Installing…", "安装中…") : text("Starting…", "启动中…") : active ? text("Previewing", "预览中") : text("Preview", "预览");
  const failed = previews.filter((item) => item.status === "failed");
  const startable = found.filter((item) => !running.some((row) => row.name === item.name && row.folder === item.folder));
  const row = (disabled: boolean) => cn(itemCls(false), disabled && "pointer-events-none opacity-50");

  return (
    <Popover open={open} onOpenChange={onOpenChange}>
      <HoverTip label={<TipBody
        title={active ? text(`Preview: ${active.name}`, `预览：${active.name}`) : text("Preview this web project", "预览这个网页项目")}
        detail={active?.url || text("Start its server and show the page beside the chat", "启动它的服务器，在对话旁显示页面")}
      />}>
        <PopoverTrigger asChild>
          <button type="button" className={cn(buttonVariants({ variant: "elevated", size: "sm" }), "status-badge")}
            data-technical={active ? undefined : ""}
            aria-label={text("Preview this web project", "预览这个网页项目")} data-preview-chip={active?.status ?? "idle"}>
            <SolarIcon name={active ? "window-frame" : "play"} size={16} fit="fill" aria-hidden="true" />
            <span className="badge-short">{label}</span>
          </button>
        </PopoverTrigger>
      </HoverTip>
      <PopoverContent side="top" align="start" sideOffset={10} className="w-auto border-0 bg-transparent p-0 shadow-none">
        <div className={`${MENU_PANEL} w-[320px]`}>
          {running.map((item) => (
            <div key={item.id}>
              <div className={GROUP_LABEL}>{item.name}</div>
              {item.status === "ready" ? (
                reachesPreviews() ? (
                  <button type="button" className={cn(row(false), "w-full text-left")} onClick={() => { setOpen(false); openWebPreview(sessionId, item); }}>
                    <SolarIcon name="window-frame" size={16} fit="fill" aria-hidden="true" />
                    <span className="min-w-0 flex-1 truncate">{text(`Show ${item.url}`, `显示 ${item.url}`)}</span>
                  </button>
                ) : <div className={cn(MENU_NOTE, "whitespace-normal")}>{text(
                  `${item.url} opens on the computer OpenProgram runs on.`, `${item.url} 只能在运行 OpenProgram 的电脑上打开。`)}</div>
              ) : <div className={cn(MENU_NOTE, "whitespace-normal")}>{item.last_line || (item.installs
                ? text("Installing the dependencies, then starting the server…", "正在安装依赖，然后启动服务器…")
                : text("Waiting for the server to answer…", "正在等待服务器响应…"))}</div>}
              <button type="button" className={cn(row(Boolean(busy)), "w-full text-left")} onClick={() => void stop(item)}>
                <SolarIcon name="stop" size={16} fit="fill" aria-hidden="true" />
                <span className="min-w-0 flex-1 truncate">{text("Stop the server", "停止服务器")}</span>
              </button>
            </div>
          ))}
          {running.length && startable.length ? <div className={MENU_SEPARATOR} /> : null}
          {startable.length ? <div className={GROUP_LABEL}>{text("Start a preview", "启动预览")}</div> : null}
          {startable.map((item) => (
            <button key={item.name} type="button" className={cn(row(Boolean(busy)), "w-full text-left")}
              data-tip={`${item.command}\n${item.folder}`} onClick={() => void start(item)}>
              <SolarIcon name="play" size={16} fit="fill" aria-hidden="true" />
              <span className="min-w-0 flex-1 truncate">{item.name}</span>
              <span className="min-w-0 max-w-[55%] truncate text-text-muted">{item.command}</span>
            </button>
          ))}
          {failed.map((item) => {
            const install = found.find((one) => one.name === item.name && one.folder === item.folder)?.install;
            return (
              <div key={item.id} className={cn(MENU_NOTE, MENU_NOTE_ERROR, "whitespace-normal")} role="alert">
                {text(`${item.name} ended (exit code ${item.exit_code ?? "?"})`, `${item.name} 已退出（退出码 ${item.exit_code ?? "?"}）`)}
                {item.last_line ? `: ${item.last_line}` : ""}
                {install && !item.installs ? text(
                  ` Its dependencies are not installed (${install}); start it again to install them.`,
                  ` 依赖尚未安装（${install}），再次启动即可安装。`) : ""}
              </div>
            );
          })}
          {error ? <div className={cn(MENU_NOTE, MENU_NOTE_ERROR, "whitespace-normal")} role="alert">{error}</div> : null}
        </div>
      </PopoverContent>
    </Popover>
  );
}
