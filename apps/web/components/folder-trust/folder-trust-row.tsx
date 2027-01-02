"use client";

import { useState } from "react";

import { Button } from "@/components/ui/button";
import { SettingsRow, SettingsSection } from "@/components/settings/settings-ui";
import { useTranslation } from "@/lib/i18n";
import { reviewWords, useFolderReview } from "@/lib/projects/folder-trust";
import type { FolderTarget } from "@/lib/projects/project-commands";
import { FolderTrustDialog } from "./folder-trust-dialog";

/** What holds for the files a folder brings, with the way to review and change it. Nothing for a folder without such files. */
export function FolderTrustRow({ target }: { target: FolderTarget }) {
  const { text } = useTranslation();
  const state = useFolderReview(target);
  const [open, setOpen] = useState(false);
  const { review } = state;
  if (!review?.folder || (review.state === "ask" && !review.pending.length && !review.agreed.length && !review.declined?.length)) return null;
  return (
    <SettingsSection title={text("Files that instruct the agent or run programs", "向 Agent 下达指令或运行程序的文件")}
      description={text("AGENTS.md, slash commands, agents, OpenProgram's hooks, and the settings, hooks and MCP servers of outside agents that come with this folder.",
        "这个文件夹带有的 AGENTS.md、斜杠命令、Agent、OpenProgram 的 hook，以及外部 Agent 的设置、hook 和 MCP 服务器。")}>
      <SettingsRow label={text("Use them", "是否使用")} description={reviewWords(review, text)}>
        <Button variant="elevated" size="sm" onClick={() => setOpen(true)}>
          {review.pending.length ? text("Review Files", "查看文件") : text("Change", "更改")}
        </Button>
      </SettingsRow>
      {open ? <FolderTrustDialog state={state} onClose={() => setOpen(false)} /> : null}
    </SettingsSection>
  );
}
