"use client";

import { useMemo } from "react";

import { useBoundChat } from "@/components/chat/top-bar/bound-chat";
import { useChatProject } from "@/components/chat/top-bar/use-chat-project";
import type { FolderTarget } from "@/lib/projects/project-commands";
import { useSessionStore } from "@/lib/session-store";
import { useBranchWorktree } from "@/lib/worktrees/session-worktrees";

/** The folder the shown chat works in, as requests name it. `place` changes
 *  with it: another branch, or a worktree that was made or merged. */
export function useChatFolder(): { target: FolderTarget | null; place: string; chat: string | null } {
  const { sessionId, chatKey } = useBoundChat();
  const project = useChatProject();
  const branchId = useSessionStore((s) => (sessionId ? s.composerSettingsBySession[sessionId]?.active_branch_id ?? null : null));
  const worktree = useBranchWorktree(sessionId, branchId);
  const projectId = project?.id ?? "";
  // The id a draft has is the one its conversation gets, so what it starts stays with it.
  const chat = sessionId ?? chatKey;
  const target = useMemo<FolderTarget | null>(() => (sessionId ? { session_id: sessionId }
    : projectId ? { project_id: projectId, ...(chat ? { session_id: chat } : {}) } : null), [sessionId, projectId, chat]);
  return { target, chat, place: `${projectId}\n${branchId ?? ""}\n${worktree?.id ?? ""}\n${worktree?.status ?? ""}` };
}
