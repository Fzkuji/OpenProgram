"use client";

import { useCallback, useEffect, useMemo, useRef, useState } from "react";
import { ChevronDown, X } from "lucide-react";

import { desktopBridge, type QuickEntryAppContext } from "@/lib/desktop/bridge/bridge-api";
import { jsonFetch } from "@/lib/net/fetch-client";
import { useTranslation } from "@/lib/i18n";
import { SendIcon } from "@/components/chat/composer/icons";
import { SolarIcon } from "@/components/solar-icons";
import { Button } from "@/components/ui/button";
import { MotionDrawer } from "@/components/ui/disclosure-motion";
import { Kbd } from "@/components/ui/kbd";
import { cn } from "@/lib/utils";
import { MenuCheck } from "@/components/ui/menu/menu-check";
import {
  CHECK_SLOT_PAD,
  GROUP_LABEL,
  itemCls,
  MENU_SEPARATOR,
  MENU_TAG,
  MENU_TRAILING,
} from "@/components/ui/menu/menu-styles";

interface QuickEntryProject {
  id: string;
  name: string;
  path: string;
  is_default: boolean;
}

interface QuickEntrySession {
  id: string;
  title: string;
  project_id: string;
  project_name: string;
  updated_at: number;
}

interface QuickEntryTargetsResponse {
  projects: QuickEntryProject[];
  recent_sessions: QuickEntrySession[];
}

type Destination =
  | { kind: "new-chat"; projectId: string; projectName: string }
  | { kind: "session"; sessionId: string; title: string; projectName: string };

const COLLAPSED_WINDOW_HEIGHT = 172;
const EXPANDED_WINDOW_HEIGHT = 376;
const LAST_PROJECT_STORAGE_KEY = "op:quick-entry:project";

function pathBaseName(p: string): string {
  const parts = p.replace(/\\/g, "/").split("/").filter(Boolean);
  return parts[parts.length - 1] || "";
}

function pickInitialProject(
  projects: QuickEntryProject[],
  appContext: QuickEntryAppContext | null,
  fallbackLabel: string,
): Destination {
  const haystack = `${appContext?.windowTitle || ""} ${appContext?.appName || ""}`.toLowerCase();
  if (haystack.trim()) {
    const matched = projects.find((proj) => {
      if (proj.is_default) return false;
      const name = proj.name.trim().toLowerCase();
      const base = pathBaseName(proj.path).trim().toLowerCase();
      return (name.length >= 2 && haystack.includes(name)) || (base.length >= 2 && haystack.includes(base));
    });
    if (matched) {
      return { kind: "new-chat", projectId: matched.id, projectName: matched.name };
    }
  }

  try {
    const savedId = window.localStorage.getItem(LAST_PROJECT_STORAGE_KEY);
    if (savedId) {
      const saved = projects.find((proj) => proj.id === savedId);
      if (saved) return { kind: "new-chat", projectId: saved.id, projectName: saved.name };
    }
  } catch {
    /* ignore storage errors */
  }

  const def = projects.find((proj) => proj.is_default) || projects[0];
  return def
    ? { kind: "new-chat", projectId: def.id, projectName: def.name }
    : { kind: "new-chat", projectId: "default", projectName: fallbackLabel };
}

export default function QuickEntryOverlayPage() {
  const { text } = useTranslation();
  const [prompt, setPrompt] = useState("");
  const [appContext, setAppContext] = useState<QuickEntryAppContext | null>(null);
  const [targets, setTargets] = useState<QuickEntryTargetsResponse>({ projects: [], recent_sessions: [] });
  const [destination, setDestination] = useState<Destination | null>(null);
  const [menuOpen, setMenuOpen] = useState(false);
  const [submitting, setSubmitting] = useState(false);
  const textareaRef = useRef<HTMLTextAreaElement>(null);
  const appContextRef = useRef<QuickEntryAppContext | null>(null);
  appContextRef.current = appContext;

  const fallbackDefaultName = text("Default", "默认项目");

  const focusInput = useCallback(() => {
    requestAnimationFrame(() => textareaRef.current?.focus());
  }, []);

  const setExpanded = useCallback((open: boolean) => {
    setMenuOpen(open);
    desktopBridge()?.quickEntry?.resize?.(open ? EXPANDED_WINDOW_HEIGHT : COLLAPSED_WINDOW_HEIGHT);
  }, []);

  const refreshTargets = useCallback(async (ctxForDefault: QuickEntryAppContext | null, preserveSelection: boolean) => {
    try {
      const data = await jsonFetch<QuickEntryTargetsResponse>("/api/chat/quick-entry/targets");
      const projects = Array.isArray(data?.projects) ? data.projects : [];
      const recent = Array.isArray(data?.recent_sessions) ? data.recent_sessions : [];
      setTargets({ projects, recent_sessions: recent });
      setDestination((prev) => {
        if (preserveSelection && prev) {
          if (prev.kind === "new-chat" && projects.some((p) => p.id === prev.projectId)) return prev;
          if (prev.kind === "session" && recent.some((s) => s.id === prev.sessionId)) return prev;
        }
        return pickInitialProject(projects, ctxForDefault, fallbackDefaultName);
      });
    } catch {
      setDestination((prev) => prev || { kind: "new-chat", projectId: "default", projectName: fallbackDefaultName });
    }
  }, [fallbackDefaultName]);

  const dismiss = useCallback(() => {
    setMenuOpen(false);
    desktopBridge()?.quickEntry?.resize?.(COLLAPSED_WINDOW_HEIGHT);
    desktopBridge()?.quickEntry?.close();
  }, []);

  useEffect(() => {
    document.documentElement.style.background = "transparent";
    document.body.style.background = "transparent";
    const onWinKey = (e: KeyboardEvent) => {
      if (e.key === "Escape") {
        e.preventDefault();
        setMenuOpen((open) => {
          if (open) {
            desktopBridge()?.quickEntry?.resize?.(COLLAPSED_WINDOW_HEIGHT);
            focusInput();
            return false;
          }
          desktopBridge()?.quickEntry?.resize?.(COLLAPSED_WINDOW_HEIGHT);
          desktopBridge()?.quickEntry?.close();
          return false;
        });
      }
    };
    window.addEventListener("keydown", onWinKey);
    return () => window.removeEventListener("keydown", onWinKey);
  }, [focusInput]);

  useEffect(() => {
    const qe = desktopBridge()?.quickEntry;
    if (!qe) {
      void refreshTargets(null, false);
      focusInput();
      return;
    }
    void qe.getContext().then((ctx) => {
      setAppContext(ctx);
      void refreshTargets(ctx, false);
      focusInput();
    }).catch(() => {
      void refreshTargets(null, false);
    });
    const off = qe.onShow((ctx) => {
      setAppContext(ctx);
      setPrompt("");
      setSubmitting(false);
      setExpanded(false);
      void refreshTargets(ctx, false);
      focusInput();
    });
    return off;
  }, [focusInput, refreshTargets, setExpanded]);

  const selectProject = (proj: QuickEntryProject) => {
    setDestination({ kind: "new-chat", projectId: proj.id, projectName: proj.name });
    try {
      window.localStorage.setItem(LAST_PROJECT_STORAGE_KEY, proj.id);
    } catch {
      /* ignore */
    }
    setExpanded(false);
    focusInput();
  };

  const selectSession = (sess: QuickEntrySession) => {
    setDestination({
      kind: "session",
      sessionId: sess.id,
      title: sess.title,
      projectName: sess.project_name,
    });
    setExpanded(false);
    focusInput();
  };

  const submit = useCallback(async () => {
    const trimmed = prompt.trim();
    if (!trimmed || submitting) return;
    const target = destination || {
      kind: "new-chat" as const,
      projectId: "default",
      projectName: fallbackDefaultName,
    };
    setSubmitting(true);
    setExpanded(false);
    try {
      const ok = await desktopBridge()?.quickEntry?.submit(
        target.kind === "session"
          ? {
              text: trimmed,
              mode: "session",
              sessionId: target.sessionId,
              appContext: appContextRef.current,
              includeContext: Boolean(appContextRef.current),
              autoSend: true,
            }
          : {
              text: trimmed,
              mode: "new-chat",
              projectId: target.projectId,
              appContext: appContextRef.current,
              includeContext: Boolean(appContextRef.current),
              autoSend: true,
            },
      );
      if (ok !== false) {
        setPrompt("");
      }
    } finally {
      setSubmitting(false);
    }
  }, [prompt, submitting, destination, fallbackDefaultName, setExpanded]);

  const onKeyDown = (e: React.KeyboardEvent<HTMLTextAreaElement>) => {
    if (e.nativeEvent.isComposing || e.keyCode === 229) return;
    if (e.key === "Enter" && !e.shiftKey) {
      e.preventDefault();
      void submit();
    }
  };

  const activeDest = destination || {
    kind: "new-chat" as const,
    projectId: "default",
    projectName: fallbackDefaultName,
  };

  const contextLabel = appContext?.appName
    ? (appContext.windowTitle ? `${appContext.appName} · ${appContext.windowTitle}` : appContext.appName)
    : "";

  const destinationSummary = useMemo(() => {
    if (activeDest.kind === "session") {
      return activeDest.title;
    }
    return text(`New chat · ${activeDest.projectName}`, `新对话 · ${activeDest.projectName}`);
  }, [activeDest, text]);

  const sendDisabled = !prompt.trim() || submitting;

  return (
    <div className="fixed inset-0 flex flex-col overflow-hidden rounded-xl bg-popover text-popover-foreground ring-1 ring-inset ring-(color:--popover-ring)">
      <style>{"html, body { background: transparent !important; margin: 0; padding: 0; overflow: hidden; }"}</style>

      <div className="flex h-[172px] w-full shrink-0 flex-col justify-between px-[16px] pt-[12px] pb-[12px]">
        <div
          className="flex items-center justify-between gap-[8px]"
          style={{ WebkitAppRegion: "drag" } as React.CSSProperties}
        >
          <div
            className="flex min-w-0 items-center gap-[8px]"
            style={{ WebkitAppRegion: "no-drag" } as React.CSSProperties}
          >
            <span className="inline-flex shrink-0 items-center gap-[6px] text-fs-xs font-medium text-text-muted">
              <SolarIcon name="stars" size={14} className="text-primary shrink-0" />
              <span>{text("Quick Entry", "快捷悬浮输入")}</span>
            </span>

            {appContext && (
              <span
                className="inline-flex h-(--ui-button-h-xs) max-w-[360px] items-center gap-[6px] rounded-md bg-bg-input pl-[8px] pr-[2px] text-fs-xs text-text-primary shadow-raised"
              >
                <SolarIcon name="monitor" size={14} className="text-text-secondary shrink-0" />
                <span className="truncate">{contextLabel}</span>
                <Button
                  type="button"
                  variant="ghost"
                  size="icon-xs"
                  onClick={() => setAppContext(null)}
                  aria-label={text("Detach active app context", "移除当前应用上下文")}
                  title={text("Detach active app context", "移除当前应用上下文")}
                  className="shrink-0 text-text-muted hover:text-text-primary"
                >
                  <X size={12} aria-hidden="true" />
                </Button>
              </span>
            )}
          </div>

          <Button
            type="button"
            variant="ghost"
            size="icon-xs"
            onClick={dismiss}
            aria-label={text("Close Quick Entry", "关闭快捷输入")}
            title={text("Close (Esc)", "关闭 (Esc)")}
            className="shrink-0 text-text-muted hover:text-text-primary"
            style={{ WebkitAppRegion: "no-drag" } as React.CSSProperties}
          >
            <X size={14} aria-hidden="true" />
          </Button>
        </div>

        <textarea
          ref={textareaRef}
          value={prompt}
          onChange={(e) => setPrompt(e.target.value)}
          onKeyDown={onKeyDown}
          rows={2}
          autoFocus
          placeholder={appContext
            ? text(`Ask OpenProgram about ${appContext.appName}…`, `向 OpenProgram 提问（携带 ${appContext.appName} 上下文）…`)
            : text("Ask OpenProgram anything…", "随时向 OpenProgram 提问…")}
          className="mt-[6px] w-full flex-1 resize-none border-0 bg-transparent px-[2px] py-[4px] text-fs-base leading-relaxed text-text-primary outline-none placeholder:text-text-muted"
          style={{ WebkitAppRegion: "no-drag" } as React.CSSProperties}
        />

        <div
          className="mt-[6px] flex items-center justify-between gap-[10px]"
          style={{ WebkitAppRegion: "no-drag" } as React.CSSProperties}
        >
          <Button
            type="button"
            variant="elevated"
            size="sm"
            aria-expanded={menuOpen}
            aria-label={text("Choose target project or conversation", "选择发送目标（项目或最近对话）")}
            title={destinationSummary}
            onClick={() => setExpanded(!menuOpen)}
            className="max-w-[340px] justify-start font-medium"
          >
            <SolarIcon
              name={activeDest.kind === "session" ? "chat-round-line" : "add-square"}
              size={14}
              className="text-text-secondary shrink-0"
            />
            <span className="truncate">{destinationSummary}</span>
            <ChevronDown
              size={12}
              aria-hidden="true"
              className={cn("op-disclosure-chev ml-[2px] shrink-0 text-text-muted", menuOpen && "rotate-180")}
            />
          </Button>

          <div className="flex shrink-0 items-center gap-[8px]">
            <span className="hidden sm:inline-flex items-center gap-[4px] text-fs-xs text-text-muted">
              <Kbd>Enter</Kbd>
              <span>{text("Send", "发送")}</span>
              <span>·</span>
              <Kbd>Esc</Kbd>
              <span>{text("Close", "关闭")}</span>
            </span>
            <Button
              type="button"
              variant={sendDisabled ? "ghost" : "default"}
              size="icon-sm"
              disabled={sendDisabled}
              onClick={() => void submit()}
              aria-label={text("Send", "发送")}
              title={text("Send (Enter)", "发送（Enter）")}
            >
              <SendIcon />
            </Button>
          </div>
        </div>
      </div>

      <MotionDrawer open={menuOpen} className="min-h-0 flex-1" innerClassName="flex h-full flex-col">
        <div
          className="flex max-h-[204px] flex-1 flex-col overflow-y-auto border-t border-[var(--border)] p-1"
          role="listbox"
          aria-label={text("Send destination", "选择发送目标")}
        >
          <div className={GROUP_LABEL}>{text("New chat in project", "新建对话到项目")}</div>
          {targets.projects.map((proj) => {
            const selected = activeDest.kind === "new-chat" && activeDest.projectId === proj.id;
            return (
              <button
                key={proj.id}
                type="button"
                role="option"
                aria-selected={selected}
                onClick={() => selectProject(proj)}
                className={itemCls(false)}
              >
                <SolarIcon name="folder" size={16} className="text-text-secondary shrink-0" />
                <span className="min-w-0 flex-1 truncate text-left font-medium">{proj.name}</span>
                {proj.is_default && <span className={MENU_TAG}>{text("Default", "默认")}</span>}
                <span className={MENU_TRAILING}>
                  {selected ? <MenuCheck /> : <span className={CHECK_SLOT_PAD} />}
                </span>
              </button>
            );
          })}

          {targets.recent_sessions.length > 0 && (
            <>
              <div className={MENU_SEPARATOR} />
              <div className={GROUP_LABEL}>{text("Continue recent conversation", "继续最近对话")}</div>
              {targets.recent_sessions.map((sess) => {
                const selected = activeDest.kind === "session" && activeDest.sessionId === sess.id;
                return (
                  <button
                    key={sess.id}
                    type="button"
                    role="option"
                    aria-selected={selected}
                    onClick={() => selectSession(sess)}
                    className={itemCls(false)}
                  >
                    <SolarIcon name="chat-round-dots" size={16} className="text-text-secondary shrink-0" />
                    <span className="min-w-0 flex-1 truncate text-left">{sess.title}</span>
                    <span className={MENU_TAG}>{sess.project_name}</span>
                    <span className={MENU_TRAILING}>
                      {selected ? <MenuCheck /> : <span className={CHECK_SLOT_PAD} />}
                    </span>
                  </button>
                );
              })}
            </>
          )}
        </div>
      </MotionDrawer>
    </div>
  );
}
