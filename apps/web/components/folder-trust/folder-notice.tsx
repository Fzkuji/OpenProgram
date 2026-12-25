"use client";

import { lazy, Suspense, useEffect, useState } from "react";

import { showToast } from "@/lib/format-utils/toast";
import { useTranslation } from "@/lib/i18n";
import { partOf, useChatFolderFacts } from "@/lib/projects/chat-folder";
import { onOpenFolderReview } from "@/lib/projects/open-folder-review";

const FolderTrustNotice = lazy(() => import("./folder-trust-notice").then((m) => ({ default: m.FolderTrustNotice })));

/** Loads the notice about the files of the chat's folder once some wait for
 *  the person's review, or when `/trust` or the command list asks for it. */
export function FolderNotice() {
  const { text } = useTranslation();
  const [ask, setAsk] = useState<{ chat: string | null } | null>(null);
  const { facts, target, place, chat, engine } = useChatFolderFacts(ask !== null);
  const asked = ask?.chat === chat ? ask : null;
  if (ask && !asked) setAsk(null);
  const inFolder = target !== null;
  useEffect(() => onOpenFolderReview(chat, () => {
    if (inFolder) setAsk({ chat });
    else showToast(text("This chat works in no project folder.", "此对话不在任何项目文件夹中工作。"), { tone: "warn" });
  }), [chat, inFolder, text]);
  if (!target || !(asked || facts?.trust?.pending.length)) return null;
  return (
    <Suspense>
      <FolderTrustNotice target={target} place={place} chat={chat} engine={engine} given={partOf(facts, "trust")} ask={asked} />
    </Suspense>
  );
}
