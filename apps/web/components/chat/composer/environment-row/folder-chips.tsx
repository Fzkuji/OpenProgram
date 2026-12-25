"use client";

import { lazy, Suspense, useEffect, useState } from "react";

import { onOpenProjectCommands, openProjectCommands } from "@/components/project-commands/open-commands";
import { useShortcut } from "@/lib/keybindings/use-keybindings";
import { partOf, useChatFolderFacts } from "@/lib/projects/chat-folder";
import { useSessionStore } from "@/lib/session-store";

const PreviewChip = lazy(() => import("./chips/preview-chip").then((m) => ({ default: m.PreviewChip })));
const CommandsChip = lazy(() => import("./chips/commands-chip").then((m) => ({ default: m.CommandsChip })));
const HiddenSecretsChip = lazy(() => import("./chips/hidden-secrets-chip").then((m) => ({ default: m.HiddenSecretsChip })));

/** Kept by lib/execution/web-preview.ts while an unsent chat has a preview. */
const PREVIEWS_KEPT = "op.previewDrafts";

/** The chips of what the chat's folder and conversation bring. Each is loaded
 *  once there is something for it to show; the commands also when `/run`, the
 *  command list or the shortcut asks for them. `quiet`: the phone's row, which
 *  holds the commands alone. */
export function FolderChips({ quiet = false }: { quiet?: boolean }) {
  const [ask, setAsk] = useState<{ name: string; chat: string | null } | null>(null);
  const { facts, target, place, chat } = useChatFolderFacts(ask !== null);
  const asked = ask?.chat === chat ? ask : null;
  if (ask && !asked) setAsk(null);
  useEffect(() => onOpenProjectCommands(chat, (name) => setAsk({ name, chat })), [chat]);
  const focused = useSessionStore((s) => chat !== null && chat === (s.activeChatKey ?? s.currentSessionId));
  useShortcut("chat.projectCommands", () => focused && openProjectCommands(), focused);
  useEffect(() => {
    if (sessionStorage.getItem(PREVIEWS_KEPT)) void import("@/lib/execution/web-preview").then((m) => m.followKeptDrafts());
  }, []);

  const { commands, previews, secrets } = facts ?? {};
  return (
    <Suspense>
      {!quiet && previews && (previews.found.length || previews.previews.length) ? <PreviewChip given={previews} /> : null}
      {asked || commands?.commands.length || commands?.prepare
        ? <CommandsChip quiet={quiet} target={target} place={place} chat={chat} given={partOf(facts, "commands")} ask={asked} /> : null}
      {!quiet && secrets?.secrets.length ? <HiddenSecretsChip given={secrets} /> : null}
    </Suspense>
  );
}
