"use client";

/**
 * Above the message box of a chat whose folder brings files that would
 * instruct the agent or run something, and that the person has not agreed to
 * yet. Messages can be sent all the same; the files are left out of them. An
 * outside agent that cannot leave them out does not start until then
 * (openprogram/runtime/harnesses/execution.py), which is said here.
 */
import { useEffect, useState } from "react";

import { useChatFolder } from "@/components/project-commands/use-chat-folder";
import { useSessionAgentSettings } from "@/components/chat/composer/state/use-session-agent-settings";
import { Button } from "@/components/ui/button";
import { showToast } from "@/lib/format-utils/toast";
import { useTranslation } from "@/lib/i18n";
import { agentName, harnessOf, harnessProvider, isHarnessProvider } from "@/lib/models/harnesses";
import { refusesToStart, useFolderReview, type PendingFile } from "@/lib/projects/folder-trust";
import { onOpenFolderReview } from "@/lib/projects/open-folder-review";
import { FolderTrustDialog } from "./folder-trust-dialog";
import styles from "../chat/composer/harness-sign-in/harness-sign-in.module.css";

/** Folders whose notice was put aside in this window, with what it was about: another file shows it again. */
const putAside = new Map<string, string>();
const about = (files: readonly PendingFile[]) => files.map((file) => file.path + file.sha256).join("\n");

export function FolderTrustNotice() {
  const { text } = useTranslation();
  const { target, place, chat } = useChatFolder();
  const settings = useSessionAgentSettings().chat;
  const engine = (settings?.harness && harnessProvider(settings.harness))
    || (settings?.provider && isHarnessProvider(settings.provider) ? settings.provider : "") || "";
  const state = useFolderReview(target, engine, place);
  const [open, setOpen] = useState(false);
  const [, setAside] = useState(0);
  const { review } = state;
  useEffect(() => { setOpen(false); }, [chat]);
  const inFolder = target !== null;
  useEffect(() => onOpenFolderReview(chat, () => {
    if (inFolder) setOpen(true);
    else showToast(text("This chat works in no project folder.", "此对话不在任何项目文件夹中工作。"), { tone: "warn" });
  }), [chat, inFolder, text]);

  const waiting = review?.state === "ask" ? review.pending : [];
  const shown = review && waiting.length > 0 && putAside.get(review.folder) !== about(waiting);
  const agent = engine ? agentName(harnessOf(engine) ?? engine) ?? engine : "";
  const changed = waiting.length > 0 && waiting.every((file) => file.changed);
  const count = waiting.length;
  return (
    <>
      {shown ? (
        <section className={styles.card} role="status" data-folder-trust-notice={count}>
          <span className={styles.words}>
            {changed
              ? text(count === 1 ? `${waiting[0].path} has changed since you agreed to it and is not used.` : `${count} files of this folder have changed since you agreed to them and are not used.`,
                count === 1 ? `${waiting[0].path} 在您同意之后有改动，目前不使用。` : `这个文件夹中有 ${count} 个文件在您同意之后有改动，目前不使用。`)
              : text(count === 1 ? `This folder brings a file that instructs the agent or runs programs: ${waiting[0].path}. It is not used until you agree.`
                : `This folder brings ${count} files that instruct the agent or run programs. They are not used until you agree.`,
              count === 1 ? `这个文件夹带有一个会向智能体下达指令或运行程序的文件：${waiting[0].path}。您同意之前不会使用它。`
                : `这个文件夹带有 ${count} 个会向智能体下达指令或运行程序的文件。您同意之前不会使用它们。`)}
            {refusesToStart(engine, waiting) ? text(` ${agent} does not start in this folder before that.`, `在此之前，${agent} 不会在这个文件夹中启动。`) : ""}
          </span>
          <Button variant="ghost" size="xs" onClick={() => { putAside.set(review.folder, about(waiting)); setAside((n) => n + 1); }}>
            {text("Not Now", "以后再说")}
          </Button>
          <Button variant="elevated" size="xs" onClick={() => setOpen(true)}>{text("Review Files", "查看文件")}</Button>
        </section>
      ) : null}
      {open ? <FolderTrustDialog state={state} onClose={() => setOpen(false)} /> : null}
    </>
  );
}
