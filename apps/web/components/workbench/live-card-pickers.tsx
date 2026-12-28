"use client";

/**
 * Reusable session picker content + Workbench left-rail buttons for adding
 * live Conversation (`session`) and Terminal (`terminal`) cards to a board.
 */

import { useMemo, useState } from "react";
import { MessageSquare, MessageSquarePlus, Plus, TerminalSquare } from "lucide-react";
import { Input } from "@/components/ui/input";
import { itemCls, MENU_NOTE } from "@/components/ui/menu/menu-styles";
import { Popover, PopoverContent, PopoverTrigger } from "@/components/ui/popover";
import { showToast } from "@/lib/format-utils/toast";
import { useTranslation } from "@/lib/i18n";
import { conversationRows } from "@/lib/session-store/conversation-table";
import { useSessionStore } from "@/lib/session-store";
import type { ConvSummary } from "@/lib/session-store/types";
import { makeSessionNode, makeTerminalNode } from "@/lib/workbench/live-cards";
import { cn } from "@/lib/utils";
import type { WorkbenchApi } from "./workbench";
import styles from "./workbench-preview.module.css";

interface CreatedSessionPayload {
  id?: string;
  title?: string;
  agent_id?: string;
  project_id?: string;
  error?: string;
}

/** Create a real persisted conversation bound to `projectId`. */
export async function createProjectConversation(projectId: string): Promise<{ id: string; title: string }> {
  const response = await fetch("/api/sessions/cross/new", {
    method: "POST",
    credentials: "same-origin",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ project_id: projectId, title: "", source: "web" }),
  });
  const data = (await response.json().catch(() => ({}))) as CreatedSessionPayload;
  if (!response.ok || !data.id) {
    throw new Error(data.error || `HTTP ${response.status}`);
  }
  const store = useSessionStore.getState();
  if (!store.conversations[data.id]) {
    store.upsertConversation({
      id: data.id,
      title: data.title || "",
      project_id: data.project_id || projectId,
      updated_at: Date.now() / 1000,
    });
  }
  return { id: data.id, title: data.title || "" };
}

/** Shared search list of project conversations + "New conversation" button. */
export function SessionPickerContent({
  projectId,
  onPick,
}: {
  projectId: string;
  onPick: (session: { id: string; title: string }) => void;
}) {
  const { text } = useTranslation();
  const [query, setQuery] = useState("");
  const [creating, setCreating] = useState(false);
  const allRows = useSessionStore((s) => conversationRows(s.conversations));

  const { projectRows, otherRows } = useMemo(() => {
    const term = query.trim().toLowerCase();
    const matches = (row: ConvSummary) => {
      if (!term) return true;
      const title = (row.title || "").toLowerCase();
      return title.includes(term) || row.id.toLowerCase().includes(term);
    };
    const byRecent = (a: ConvSummary, b: ConvSummary) => (b.sort_at ?? b.updated_at ?? 0) - (a.sort_at ?? a.updated_at ?? 0);
    const inProject = allRows.filter((row) => row.project_id === projectId && matches(row)).sort(byRecent);
    const others = term
      ? allRows.filter((row) => row.project_id !== projectId && matches(row)).sort(byRecent).slice(0, 12)
      : [];
    return { projectRows: inProject.slice(0, 40), otherRows: others };
  }, [allRows, projectId, query]);

  const startNew = async () => {
    if (creating) return;
    setCreating(true);
    try {
      const created = await createProjectConversation(projectId);
      onPick(created);
    } catch (error) {
      showToast(
        error instanceof Error ? error.message : text("Could not create conversation.", "无法新建对话。"),
        { tone: "error" },
      );
    } finally {
      setCreating(false);
    }
  };

  const renderRow = (row: ConvSummary) => {
    const label = row.title?.trim() || text("Untitled conversation", "未命名对话");
    return (
      <button
        key={row.id}
        type="button"
        className={cn(itemCls(false), "h-auto flex-col items-start gap-0.5 py-1.5 text-left")}
        onClick={() => onPick({ id: row.id, title: row.title || "" })}
        data-tip={label}
      >
        <span className="inline-flex max-w-full items-center gap-1.5 truncate">
          <MessageSquare size={14} className="shrink-0 text-text-muted" aria-hidden="true" />
          <span className="truncate">{label}</span>
        </span>
        <span className={cn(styles.muted, "max-w-full truncate")}>{row.id}</span>
      </button>
    );
  };

  return (
    <>
      <Input
        autoFocus
        value={query}
        aria-label={text("Search conversations", "搜索对话")}
        placeholder={text("Find a conversation in this project…", "搜索此项目中的对话…")}
        className="h-(--ui-button-h-sm) bg-bg-input text-fs-sm"
        onChange={(event) => setQuery(event.target.value)}
      />
      <div className="flex max-h-72 flex-col gap-0.5 overflow-y-auto">
        <button
          type="button"
          disabled={creating}
          className={cn(itemCls(false), "justify-start gap-2 text-left font-medium")}
          onClick={() => void startNew()}
        >
          <Plus size={14} className="shrink-0 text-text-muted" aria-hidden="true" />
          <span className="truncate">
            {creating ? text("Creating…", "正在新建…") : text("New conversation", "新建对话")}
          </span>
        </button>
        {projectRows.length > 0 && (
          <>
            <span className={MENU_NOTE}>{text("This project", "当前项目")}</span>
            {projectRows.map(renderRow)}
          </>
        )}
        {otherRows.length > 0 && (
          <>
            <span className={MENU_NOTE}>{text("Other conversations", "其他对话")}</span>
            {otherRows.map(renderRow)}
          </>
        )}
        {projectRows.length === 0 && otherRows.length === 0 && (
          <span className={MENU_NOTE}>
            {query.trim()
              ? text("No matching conversations", "没有匹配的对话")
              : text("No conversations in this project yet", "此项目还没有对话")}
          </span>
        )}
      </div>
    </>
  );
}

/** Left-rail button that opens a picker to place a live conversation card. */
export function SessionCardPicker({ projectId, api }: { projectId: string; api: WorkbenchApi }) {
  const { text } = useTranslation();
  const [open, setOpen] = useState(false);

  return (
    <Popover open={open} onOpenChange={setOpen}>
      <PopoverTrigger asChild>
        <button
          type="button"
          className="dag-tool-btn"
          aria-expanded={open}
          aria-pressed={open}
          aria-label={text("Conversation card", "对话卡片")}
          data-tip={open ? undefined : text("Conversation card\nEmbed a live chat", "对话卡片\n嵌入实时对话")}
          data-tip-side="right"
        >
          <MessageSquarePlus size={16} strokeWidth={2} aria-hidden="true" />
        </button>
      </PopoverTrigger>
      <PopoverContent
        side="right"
        align="start"
        sideOffset={12}
        collisionPadding={12}
        className="flex w-[min(320px,calc(100vw-128px))] min-w-[220px] flex-col gap-1 rounded-xl p-1"
      >
        <SessionPickerContent
          projectId={projectId}
          onPick={(session) => {
            api.add([makeSessionNode(session.id, session.title)]);
            setOpen(false);
          }}
        />
      </PopoverContent>
    </Popover>
  );
}

/** Left-rail button that places a live terminal card on the board immediately. */
export function TerminalCardButton({ api }: { api: WorkbenchApi }) {
  const { text } = useTranslation();
  return (
    <button
      type="button"
      className="dag-tool-btn"
      aria-label={text("Terminal card", "终端卡片")}
      data-tip={text("Terminal card\nEmbed a live shell", "终端卡片\n嵌入实时终端")}
      data-tip-side="right"
      onClick={() => api.add([makeTerminalNode({ label: text("Terminal", "终端") })])}
    >
      <TerminalSquare size={16} strokeWidth={2} aria-hidden="true" />
    </button>
  );
}
