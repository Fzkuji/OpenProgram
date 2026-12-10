"use client";

import { useCallback, useEffect, useMemo, useRef, useState } from "react";
import {
  ArrowUp,
  Check,
  ChevronDown,
  Folder,
  MessageSquare,
  Monitor,
  Plus,
  Sparkles,
  X,
} from "lucide-react";

import { desktopBridge, type QuickEntryAppContext } from "@/lib/desktop/bridge/bridge-api";
import { jsonFetch } from "@/lib/net/fetch-client";
import { useTranslation } from "@/lib/i18n";
import { Button } from "@/components/ui/button";
import { POPOVER_SURFACE } from "@/components/ui/menu/menu-styles";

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

const COLLAPSED_WINDOW_HEIGHT = 220;
const EXPANDED_WINDOW_HEIGHT = 428;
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

  return (
    <div
      className="fixed inset-0 flex flex-col items-center justify-start p-[24px]"
      style={{ background: "transparent" }}
      onPointerDown={(e) => {
        if (menuOpen && e.target === e.currentTarget) setExpanded(false);
      }}
    >
      <div
        className={`flex h-[172px] w-full shrink-0 flex-col justify-between rounded-xl p-[12px] ${POPOVER_SURFACE}`}
      >
        <div
          className="mb-[6px] flex items-center justify-between gap-[8px]"
          style={{ WebkitAppRegion: "drag" } as React.CSSProperties}
        >
          <div
            className="flex min-w-0 items-center gap-[6px]"
            style={{ WebkitAppRegion: "no-drag" } as React.CSSProperties}
          >
            <span
              className="inline-flex shrink-0 items-center gap-[5px] text-[length:var(--fs-xs)] font-medium"
              style={{ color: "var(--text-muted)" }}
            >
              <Sparkles size={12} aria-hidden="true" style={{ color: "var(--accent-blue)" }} />
              <span>{text("Quick Entry", "快捷悬浮输入")}</span>
            </span>

            {appContext && (
              <span
                className="inline-flex max-w-[380px] items-center gap-[5px] rounded-full border px-[8px] py-[2px] text-[length:var(--fs-xs)]"
                style={{
                  borderColor: "var(--border)",
                  background: "var(--bg-secondary)",
                  color: "var(--text-primary)",
                }}
                title={contextLabel}
              >
                <Monitor size={12} aria-hidden="true" style={{ color: "var(--accent-blue)", flexShrink: 0 }} />
                <span className="truncate">{contextLabel}</span>
                <button
                  type="button"
                  onClick={() => setAppContext(null)}
                  aria-label={text("Detach active app context", "移除当前应用上下文")}
                  title={text("Detach active app context", "移除当前应用上下文")}
                  className="cursor-pointer rounded-full p-[1px] opacity-70 hover:opacity-100"
                  style={{ color: "var(--text-muted)" }}
                >
                  <X size={12} aria-hidden="true" />
                </button>
              </span>
            )}
          </div>

          <button
            type="button"
            onClick={dismiss}
            aria-label={text("Close Quick Entry", "关闭快捷输入")}
            title={text("Close (Esc)", "关闭 (Esc)")}
            className="cursor-pointer rounded-sm p-[4px] opacity-70 hover:opacity-100"
            style={{
              color: "var(--text-muted)",
              WebkitAppRegion: "no-drag",
            } as React.CSSProperties}
          >
            <X size={14} aria-hidden="true" />
          </button>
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
          className="w-full flex-1 resize-none border-0 bg-transparent px-[4px] py-[4px] text-[length:var(--fs-md)] leading-[1.45] outline-none placeholder:opacity-60"
          style={{
            color: "var(--text-primary)",
            WebkitAppRegion: "no-drag",
          } as React.CSSProperties}
        />

        <div
          className="mt-[6px] flex items-center justify-between gap-[8px] border-t pt-[8px]"
          style={{
            borderColor: "var(--border)",
            WebkitAppRegion: "no-drag",
          } as React.CSSProperties}
        >
          <button
            type="button"
            onClick={() => setExpanded(!menuOpen)}
            aria-expanded={menuOpen}
            aria-label={text("Choose target project or conversation", "选择发送目标（项目或最近对话）")}
            className="inline-flex max-w-[360px] cursor-pointer items-center gap-[6px] rounded-md border px-[8px] py-[4px] text-[length:var(--fs-xs)] transition-colors"
            style={{
              borderColor: menuOpen ? "var(--accent-blue)" : "var(--border)",
              background: "var(--bg-secondary)",
              color: "var(--text-primary)",
            }}
            title={destinationSummary}
          >
            {activeDest.kind === "session" ? (
              <MessageSquare size={12} aria-hidden="true" style={{ color: "var(--accent-blue)", flexShrink: 0 }} />
            ) : (
              <Plus size={12} aria-hidden="true" style={{ color: "var(--accent-blue)", flexShrink: 0 }} />
            )}
            <span className="truncate font-medium">{destinationSummary}</span>
            <ChevronDown size={12} aria-hidden="true" style={{ color: "var(--text-muted)", flexShrink: 0 }} />
          </button>

          <div className="flex shrink-0 items-center gap-[8px]">
            <span
              className="text-[length:var(--fs-xs)]"
              style={{ color: "var(--text-muted)" }}
            >
              {text("Enter to send · Esc to close", "Enter 发送 · Esc 关闭")}
            </span>
            <Button
              type="button"
              size="sm"
              disabled={!prompt.trim() || submitting}
              onClick={() => void submit()}
              aria-label={text("Send", "发送")}
            >
              <ArrowUp size={14} aria-hidden="true" />
              <span>{text("Send", "发送")}</span>
            </Button>
          </div>
        </div>
      </div>

      {menuOpen && (
        <div
          className={`mt-[8px] max-h-[200px] w-full overflow-y-auto rounded-lg p-[6px] ${POPOVER_SURFACE}`}
          role="listbox"
          aria-label={text("Send destination", "选择发送目标")}
        >
          <div
            className="px-[8px] py-[4px] text-[length:var(--fs-xs)] font-medium"
            style={{ color: "var(--text-muted)" }}
          >
            {text("New chat in project", "新建对话到项目")}
          </div>
          {targets.projects.map((proj) => {
            const selected = activeDest.kind === "new-chat" && activeDest.projectId === proj.id;
            return (
              <button
                key={proj.id}
                type="button"
                role="option"
                aria-selected={selected}
                onClick={() => selectProject(proj)}
                className="flex w-full cursor-pointer items-center justify-between gap-[8px] rounded-md px-[8px] py-[5px] text-left text-[length:var(--fs-xs)] transition-colors hover:bg-[var(--bg-hover)]"
                style={{ color: "var(--text-primary)" }}
              >
                <span className="flex min-w-0 items-center gap-[6px]">
                  <Folder size={12} aria-hidden="true" style={{ color: "var(--accent-blue)", flexShrink: 0 }} />
                  <span className="truncate font-medium">{proj.name}</span>
                  {proj.is_default && (
                    <span
                      className="rounded-sm border px-[4px] py-[1px] text-[length:var(--fs-xs)]"
                      style={{ borderColor: "var(--border)", color: "var(--text-muted)" }}
                    >
                      {text("Default", "默认")}
                    </span>
                  )}
                </span>
                {selected && <Check size={12} aria-hidden="true" style={{ color: "var(--accent-blue)", flexShrink: 0 }} />}
              </button>
            );
          })}

          {targets.recent_sessions.length > 0 && (
            <>
              <div
                className="mt-[4px] border-t px-[8px] pb-[4px] pt-[6px] text-[length:var(--fs-xs)] font-medium"
                style={{ borderColor: "var(--border)", color: "var(--text-muted)" }}
              >
                {text("Continue recent conversation", "继续最近对话")}
              </div>
              {targets.recent_sessions.map((sess) => {
                const selected = activeDest.kind === "session" && activeDest.sessionId === sess.id;
                return (
                  <button
                    key={sess.id}
                    type="button"
                    role="option"
                    aria-selected={selected}
                    onClick={() => selectSession(sess)}
                    className="flex w-full cursor-pointer items-center justify-between gap-[8px] rounded-md px-[8px] py-[5px] text-left text-[length:var(--fs-xs)] transition-colors hover:bg-[var(--bg-hover)]"
                    style={{ color: "var(--text-primary)" }}
                  >
                    <span className="flex min-w-0 items-center gap-[6px]">
                      <MessageSquare size={12} aria-hidden="true" style={{ color: "var(--text-muted)", flexShrink: 0 }} />
                      <span className="truncate">{sess.title}</span>
                    </span>
                    <span className="flex shrink-0 items-center gap-[6px]">
                      <span style={{ color: "var(--text-muted)" }}>{sess.project_name}</span>
                      {selected && <Check size={12} aria-hidden="true" style={{ color: "var(--accent-blue)" }} />}
                    </span>
                  </button>
                );
              })}
            </>
          )}
        </div>
      )}
    </div>
  );
}
