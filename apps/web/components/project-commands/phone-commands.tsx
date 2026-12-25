"use client";

/** The commands of a conversation's folder and the files it brings, as a page of the phone's details. */
import { useState } from "react";

import { FolderTrustRow } from "@/components/folder-trust/folder-trust-row";
import { MENU_NOTE } from "@/components/ui/menu/menu-styles";
import { useTranslation } from "@/lib/i18n";
import { useProjectCommands } from "@/lib/projects/use-project-commands";
import { cn } from "@/lib/utils";
import { CommandList } from "./command-list";
import { RunDialog } from "./run-dialog";

export function PhoneCommands({ sessionId, onAsk }: { sessionId: string; onAsk: (question: string) => void }) {
  const { text } = useTranslation();
  const target = { session_id: sessionId };
  const state = useProjectCommands(target);
  const [output, setOutput] = useState<string | null>(null);
  const { shown } = state;
  return (
    <div className="flex flex-col gap-1 px-3 pt-[8px] pb-[max(16px,env(safe-area-inset-bottom))]">
      {shown && !shown.commands.length && !shown.prepare?.command ? (
        <p className={cn(MENU_NOTE, "whitespace-normal")}>{text(
          "No commands were found in this project's files. Add your own on the project's page.",
          "没有在此项目的文件中找到命令。可以在项目页面中添加自己的命令。")}</p>
      ) : <CommandList state={state} large onShow={setOutput} />}
      <FolderTrustRow target={target} />
      {output ? <RunDialog state={state} name={output} target={target} onAsk={onAsk} onClose={() => setOutput(null)} /> : null}
    </div>
  );
}
