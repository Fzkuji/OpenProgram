"use client";

/**
 * The open conversation's actions menu: how it is shown, rename, pin, copy
 * its link or the whole conversation, share, export, archive, delete. The chat pane's `…`
 * (view-controls.tsx) and, on a phone, the navigation bar's title
 * (components/layout/phone-title-menu.tsx) open it; the phone puts its own
 * rows first through `leading`.
 */

import { useEffect, useRef, useState, type ReactNode } from "react";

import { autoRenameSession } from "@/lib/chat/session-auto-rename";
import { copyConversation } from "@/lib/chat/copy-conversation";
import { exportConversation } from "@/lib/chat/export-conversation";
import { openShareDialog } from "@/lib/share/share-dialog-state";
import { saveAsRoutine } from "@/lib/routines/menu-actions";
import { copyText } from "@/lib/clipboard";
import {
  DropdownMenu,
  DropdownMenuContent,
  DropdownMenuItem,
  DropdownMenuSeparator,
  DropdownMenuTrigger,
} from "@/components/ui/dropdown-menu";
import { GROUP_LABEL, MENU_ITEM_STATES, MENU_PANEL, MENU_SEPARATOR, itemCls } from "@/components/ui/menu/menu-styles";
import { HoverTip } from "@/components/ui/tooltip";
import { MenuRow, type MenuGlyph } from "@/components/ui/menu/menu-parts";
import { cn } from "@/lib/utils";
import { navigate } from "@/lib/nav/navigate";
import { reportPath, useSessionResearch } from "@/lib/research/session-research";
import { ConfirmDialog } from "@/components/ui/confirm-dialog";
import { RenameDialog } from "@/components/chat/pane/rename-dialog";
import { useTranslation } from "@/lib/i18n";
import { useContinueElsewhere } from "@/lib/own-computers/use-continue-elsewhere";
import { setSimpleView } from "@/lib/interface-view/save";
import { useSimpleView } from "@/lib/interface-view/store";
import { useSessionStore } from "@/lib/session-store";
import type { ConvSummary } from "@/lib/session-store";
import { useSmallWindowAction } from "@/lib/desktop/small-window";
import { useCenterTabs } from "@/lib/tabs/center-tabs-store";
import { deleteSessionAndRefocus } from "@/lib/tabs/navigation/open-session";
import { ExportSubmenu } from "@/components/sidebar/sessions/conv-menu";
import { wsSend } from "@/components/sidebar/sessions/helpers";
import { showToast } from "@/lib/format-utils/toast";
import {
  setDefaultTranscriptView,
  setSessionTranscriptView,
  useDefaultTranscriptView,
  useTranscriptView,
  type TranscriptView,
} from "@/lib/prefs/transcript-view";

/** The open session tab, its saved row and its title. */
export function useOpenSession() {
  const { t } = useTranslation();
  const tab = useCenterTabs((s) => s.tabs.find((x) => x.id === s.activeId));
  const sessionId = tab?.kind === "session" ? tab.sessionId ?? null : null;
  const conv = useSessionStore((s) => (sessionId ? s.conversations[sessionId] : undefined)) as ConvSummary | undefined;
  const title = conv?.title || tab?.title || t("sidebar.untitled");
  // A draft session has no server-side row yet: nothing to rename, pin,
  // link to or delete.
  const saved = !!sessionId && tab?.kind === "session" && !tab.draft;
  return { tab, sessionId, conv, title, saved };
}

type SessionDialog = {
  kind: "rename" | "delete";
  sessionId: string;
  finish: () => boolean;
};

function useSessionDialog(sessionId: string | null, followsTab: boolean) {
  const [dialog, setDialog] = useState<SessionDialog | null>(null);
  const revoke = useRef<(() => void) | null>(null);
  useEffect(() => () => revoke.current?.(), [sessionId, followsTab]);

  // An explicitly targeted phone row can change independently of the tabs.
  if (dialog && dialog.sessionId !== sessionId) setDialog(null);

  function ask(kind: SessionDialog["kind"]) {
    if (!sessionId) return;
    revoke.current?.();

    // Only this request can close or submit its dialog, even if an older
    // callback arrives after another dialog opened for the same chat.
    function invalidate() {
      unsubscribe?.();
      revoke.current = null;
    }
    function finish() {
      if (revoke.current !== invalidate) return false;
      invalidate();
      setDialog(null);
      return true;
    }

    // Observe the first change while a dialog is open. A switch away and
    // back can happen in one React batch with no intermediate render.
    const unsubscribe = followsTab ? useCenterTabs.subscribe(({ activeId, tabs }) => {
      const tab = tabs.find((item) => item.id === activeId);
      if (tab?.kind !== "session" || tab.draft || tab.sessionId !== sessionId) finish();
    }) : undefined;
    revoke.current = invalidate;
    setDialog({ kind, sessionId, finish });
  }

  return { dialog, ask };
}

/** What can be done to the open conversation, and the dialogs those
 *  actions open (render `dialogs` once). Shared by the chat pane's menu
 *  and the phone's details page. */
export function useSessionActions(onDeleted?: () => void, forSessionId?: string | null) {
  const { t, locale } = useTranslation();
  // A given conversation (a row of the phone's list) or the open one.
  const open = useOpenSession();
  const given = useSessionStore((s) => (forSessionId ? s.conversations[forSessionId] : undefined)) as ConvSummary | undefined;
  const sessionId = forSessionId ?? open.sessionId;
  const conv = forSessionId ? given : open.conv;
  const title = forSessionId ? given?.title || t("sidebar.untitled") : open.title;
  const saved = forSessionId ? !!given : open.saved;
  const upsertConversation = useSessionStore((s) => s.upsertConversation);
  const { dialog, ask } = useSessionDialog(saved ? sessionId : null, !forSessionId);
  const transcriptView = useTranscriptView(sessionId);
  const defaultView = useDefaultTranscriptView();

  function patchConv(fields: Partial<ConvSummary>) {
    if (!sessionId) return;
    const prev = useSessionStore.getState().conversations[sessionId];
    if (prev) upsertConversation({ ...prev, ...fields, id: sessionId });
  }

  function rename(next: string) {
    const clean = next.trim();
    if (!sessionId || !clean || clean === title) return;
    patchConv({ title: clean });
    useCenterTabs.getState().renameSessionTab(sessionId, clean);
    wsSend({ action: "rename_session", session_id: sessionId, title: clean });
  }

  function setFlags(fields: { pinned?: boolean; archived?: boolean }) {
    if (!sessionId) return;
    patchConv(fields);
    wsSend({ action: "update_session_flags", session_id: sessionId, ...fields });
  }

  function copyLink() {
    if (!sessionId) return;
    const url = `${location.origin}/s/${encodeURIComponent(sessionId)}`;
    void copyText(url).then(success => showToast(
      success ? t("sidebar.link_copied") : `${t("sidebar.link_copy_failed")} ${url}`,
      success ? undefined : { tone: "error" },
    ));
  }

  function del() {
    if (!sessionId) return;
    void deleteSessionAndRefocus(sessionId, onDeleted);
  }

  // The letters on the rows work while the menu is open, as in the
  // sidebar's chat menu (conv-menu.tsx). A modifier leaves the key alone.
  const actions: Record<"r" | "p" | "c" | "s" | "a" | "d", () => void> = {
    // No list has a private chat: it has no name, pin or archive.
    r: () => { if (!conv?.private) ask("rename"); },
    p: () => { if (!conv?.private) setFlags({ pinned: !conv?.pinned }); },
    c: copyLink,
    s: () => { if (sessionId && !conv?.private) openShareDialog({ kind: "conversation", sessionId }); },
    a: () => { if (!conv?.private) setFlags({ archived: !conv?.archived }); },
    d: () => ask("delete"),
  };
  const dialogs = (
    <>
    {dialog?.kind === "rename" ? (
      <RenameDialog
        initial={title}
        onCancel={dialog.finish}
        onSubmit={(next) => {
          if (dialog.finish()) rename(next);
        }}
      />
    ) : null}
    {dialog?.kind === "delete" ? (
      <ConfirmDialog
        title={t("sidebar.delete_chat")}
        confirmLabel={t("sidebar.delete")}
        destructive
        description={
          locale === "zh"
            ? `确定要删除「${title}」吗？`
            : `Are you sure you want to delete "${title}"?`
        }
        onCancel={dialog.finish}
        onConfirm={() => {
          if (dialog.finish()) del();
        }}
      />
    ) : null}
    </>
  );
  // The phone app asks with its own dialogs (Framework7's) and calls these.
  return { sessionId, conv, title, saved, transcriptView, defaultView, actions, dialogs, rename, remove: del };
}

export function SessionActionsMenu({
  children,
  leading,
  tip,
  compact = false,
  align = "end",
  sessionId: forSessionId,
  onOpenChange,
}: {
  /** The trigger, passed to DropdownMenuTrigger asChild. */
  children: ReactNode;
  /** Rows above the session actions. */
  leading?: ReactNode;
  /** The trigger's hover tip. */
  tip?: string;
  /** A phone's menu: without "Use this view by default", which is a
   *  setting rather than something done to this conversation. */
  compact?: boolean;
  align?: "start" | "center" | "end";
  /** Target a specific session (e.g. a split PeerSessionPane) instead of the active tab. */
  sessionId?: string | null;
  /** Notifies callers (such as `.chat-view-controls`) when the menu opens or closes. */
  onOpenChange?: (open: boolean) => void;
}) {
  const { t, text } = useTranslation();
  const { sessionId, conv, saved, transcriptView, defaultView, actions, dialogs } = useSessionActions(undefined, forSessionId);
  const research = useSessionResearch(sessionId);
  const smallWindow = useSmallWindowAction();
  const elsewhere = useContinueElsewhere(sessionId, conv);
  const [menuOpen, setMenuOpen] = useState(false);
  const simple = useSimpleView();
  const handleOpenChange = (next: boolean) => {
    setMenuOpen(next);
    onOpenChange?.(next);
  };

  function onMenuKey(e: React.KeyboardEvent<HTMLDivElement>) {
    if (e.metaKey || e.ctrlKey || e.altKey) return;
    const action = actions[e.key.toLowerCase() as keyof typeof actions];
    if (!action) return;
    e.preventDefault();
    handleOpenChange(false);
    action();
  }

  return (
    <>
      <DropdownMenu open={menuOpen} onOpenChange={handleOpenChange}>
        {tip ? (
          <HoverTip label={tip} side="bottom">
            <DropdownMenuTrigger asChild>{children}</DropdownMenuTrigger>
          </HoverTip>
        ) : (
          <DropdownMenuTrigger asChild>{children}</DropdownMenuTrigger>
        )}
        {saved ? (
            <DropdownMenuContent align={align} className={MENU_PANEL} onKeyDown={onMenuKey}>
              {leading}
              {leading ? <DropdownMenuSeparator className={MENU_SEPARATOR} /> : null}
              {simple ? (
                <DropdownMenuItem
                  className={cn(itemCls(false), MENU_ITEM_STATES)}
                  onSelect={() => { void setSimpleView(false); }}
                >
                  <MenuRow glyph="document-text" label={text("Show all details (full view)", "显示全部细节（完整视图）")} />
                </DropdownMenuItem>
              ) : (<>
              <div className={GROUP_LABEL}>{text("View", "显示方式")}</div>
              {([
                ["normal", "chat-round-line", text("Normal", "普通")],
                ["thinking", "lightbulb-bolt", text("Thinking", "显示思考")],
                ["verbose", "document-text", text("Verbose", "详细")],
              ] as [TranscriptView, MenuGlyph, string][]).map(([view, glyph, label]) => (
                <DropdownMenuItem
                  key={view}
                  className={cn(itemCls(false), MENU_ITEM_STATES)}
                  onSelect={() => { if (sessionId) setSessionTranscriptView(sessionId, view); }}
                >
                  <MenuRow glyph={glyph} label={label} checked={transcriptView === view} />
                </DropdownMenuItem>
              ))}
              {compact ? null : (
<DropdownMenuItem
                className={cn(itemCls(false), MENU_ITEM_STATES)}
                disabled={transcriptView === defaultView}
                onSelect={() => setDefaultTranscriptView(transcriptView)}
              >
                <MenuRow glyph="check-circle" label={text("Use this view by default", "设为默认显示方式")} />
              </DropdownMenuItem>
              )}
              </>)}
              <DropdownMenuSeparator className={MENU_SEPARATOR} />
              {smallWindow ? (
                <DropdownMenuItem className={cn(itemCls(false), MENU_ITEM_STATES)} onSelect={() => smallWindow.run(sessionId)}>
                  <MenuRow glyph={smallWindow.small ? "window-frame" : "pip-2"} label={smallWindow.label} keys="tabs.smallWindow" />
                </DropdownMenuItem>
              ) : null}
              {conv?.private ? null : (<>
              <DropdownMenuItem className={cn(itemCls(false), MENU_ITEM_STATES)} onSelect={actions.r}>
                <MenuRow glyph="pen" label={t("sidebar.rename")} keys={{ key: "R" }} />
              </DropdownMenuItem>
              <DropdownMenuItem
                className={cn(itemCls(false), MENU_ITEM_STATES)}
                onSelect={() => { if (sessionId) void autoRenameSession(sessionId); }}
              >
                <MenuRow glyph="stars" label={t("sidebar.auto_rename")} />
              </DropdownMenuItem>
              <DropdownMenuItem className={cn(itemCls(false), MENU_ITEM_STATES)} onSelect={actions.p}>
                <MenuRow glyph="pin" label={conv?.pinned ? t("sidebar.unpin") : t("sidebar.pin")} keys={{ key: "P" }} />
              </DropdownMenuItem>
              </>)}
              <DropdownMenuItem className={cn(itemCls(false), MENU_ITEM_STATES)} onSelect={actions.c}>
                <MenuRow glyph="link" label={t("sidebar.copy_link")} keys={{ key: "C" }} />
              </DropdownMenuItem>
              <DropdownMenuItem
                className={cn(itemCls(false), MENU_ITEM_STATES)}
                onSelect={() => { if (sessionId) void copyConversation(sessionId, text); }}
              >
                <MenuRow glyph="copy" label={text("Copy conversation", "复制对话")} />
              </DropdownMenuItem>
              {conv?.private ? null : (<>
              <DropdownMenuItem className={cn(itemCls(false), MENU_ITEM_STATES)} onSelect={actions.s}>
                <MenuRow glyph="square-share-line" label={t("sidebar.share")} keys={{ key: "S" }} />
              </DropdownMenuItem>
              <ExportSubmenu onExport={(format) => { if (sessionId) exportConversation(sessionId, format); }} />
              </>)}
              {research && sessionId ? (
                <DropdownMenuItem className={cn(itemCls(false), MENU_ITEM_STATES)} onSelect={() => navigate(reportPath(sessionId, research.id))}>
                  <MenuRow glyph="book-2" label={research.report ? text("Research report", "研究报告") : text("Research", "研究")} />
                </DropdownMenuItem>
              ) : null}
              <DropdownMenuItem
                className={cn(itemCls(false), MENU_ITEM_STATES)}
                onSelect={() => { if (sessionId) saveAsRoutine(sessionId); }}
              >
                <MenuRow glyph="restart" label={t("sidebar.save_routine")} />
              </DropdownMenuItem>
              {elsewhere ? (
              <DropdownMenuItem className={cn(itemCls(false), MENU_ITEM_STATES)} onSelect={elsewhere.run}>
                <MenuRow glyph="monitor" label={elsewhere.label} />
              </DropdownMenuItem>
              ) : null}
              {conv?.private ? null : (
              <DropdownMenuItem className={cn(itemCls(false), MENU_ITEM_STATES)} onSelect={actions.a}>
                <MenuRow glyph={conv?.archived ? "archive-up" : "archive"} label={conv?.archived ? t("sidebar.unarchive") : t("sidebar.archive")} keys={{ key: "A" }} />
              </DropdownMenuItem>
              )}
              <DropdownMenuSeparator className={MENU_SEPARATOR} />
              <DropdownMenuItem
                className={cn(itemCls(false, true), MENU_ITEM_STATES, "data-[highlighted]:bg-[color-mix(in_srgb,var(--accent-red)_15%,transparent)] data-[highlighted]:text-accent-red")}
                onSelect={actions.d}
              >
                <MenuRow glyph="trash-bin-trash" label={t("sidebar.delete")} keys={{ key: "D" }} danger />
              </DropdownMenuItem>
            </DropdownMenuContent>
        ) : leading ? (
          <DropdownMenuContent align={align} className={MENU_PANEL}>{leading}</DropdownMenuContent>
        ) : null}
      </DropdownMenu>
    {dialogs}
    </>
  );
}
