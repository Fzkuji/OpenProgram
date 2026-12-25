"use client";

/**
 * What the folder and the conversation of a chat bring to its composer, read
 * in one request: the project's commands, the files that wait for a review,
 * the web previews and the secrets hidden from the model. Most chats have none
 * of them, so the controls that show them are loaded once there is something
 * to show (components/chat/composer/environment-row/folder-chips.tsx,
 * components/folder-trust/folder-notice.tsx). `GET /api/chat-folder`
 * (openprogram/interfaces/server/routes/project_folder.py).
 */
import { useEffect, useRef, useState } from "react";
import { QueryObserver, useQueryClient } from "@tanstack/react-query";

import { useSessionAgentSettings } from "@/components/chat/composer/state/use-session-agent-settings";
import { useChatFolder } from "@/components/project-commands/use-chat-folder";
import type { FoundPreview, WebPreview } from "@/lib/execution/web-preview";
import { harnessProvider, isHarnessProvider } from "@/lib/models/harnesses";
import { jsonFetch } from "@/lib/net/fetch-client";
import { onStartupReady } from "@/lib/net/startup-ready";
import type { ConversationSecrets } from "@/lib/settings/request-redaction";
import { useChatShown } from "@/lib/tabs/navigation/chat-shown";
import type { FolderReview } from "./folder-trust";
import type { ProjectCommands } from "./project-commands";

export interface ChatFolderFacts {
  commands: ProjectCommands | null;
  trust: FolderReview | null;
  previews: { previews: WebPreview[]; found: FoundPreview[] } | null;
  secrets: ConversationSecrets | null;
}

/** Nothing could be read: a control that is asked for reads for itself and says why. */
const UNREAD: ChatFolderFacts = { commands: null, trust: null, previews: null, secrets: null };

/** A chat that opens learns its project, its branch and its agent one after the other: one read serves them all. */
const SETTLE_MS = 100;

/** The provider of the outside agent the shown chat is set to, or "". */
export function useChatEngine(): string {
  const settings = useSessionAgentSettings().chat;
  return (settings?.harness && harnessProvider(settings.harness))
    || (settings?.provider && isHarnessProvider(settings.provider) ? settings.provider : "") || "";
}

/** One part for the control that shows it: null while it is read, undefined when the control has to ask itself. */
export const partOf = <K extends keyof ChatFolderFacts>(facts: ChatFolderFacts | null, part: K) =>
  (facts ? facts[part] ?? undefined : null) as NonNullable<ChatFolderFacts[K]> | null | undefined;

const factsOf = (answer?: { data?: ChatFolderFacts; status: string }) => answer?.data ?? (answer?.status === "error" ? UNREAD : null);

/** Whether a control has something to show of them. */
const bringsAnything = ({ commands, trust, previews, secrets }: ChatFolderFacts) => Boolean(commands?.commands.length || commands?.prepare
  || trust?.pending.length || previews?.previews.length || previews?.found.length || secrets?.secrets.length);

/** `facts` is null until they are read, and while they bring nothing: a chat like most is not drawn again for the answer.
 *  With `asked` a control is open all the same, and gets the answer whatever it is.
 *  They are read again when a topic of theirs changes (lib/query-client.ts). */
export function useChatFolderFacts(asked = false) {
  const { target, place, chat } = useChatFolder();
  const engine = useChatEngine();
  // On another page the composer waits out of sight, with an empty chat.
  const shown = useChatShown((s) => s.shown);
  const client = useQueryClient();
  const query = target && new URLSearchParams(Object.entries({ ...target, engine }).filter((entry): entry is [string, string] => Boolean(entry[1])));
  const wanted = query ? `${query}\n${place}` : "";
  const [read, setRead] = useState<{ of: string; facts: ChatFolderFacts } | null>(null);
  const wants = useRef(asked);
  useEffect(() => { wants.current = asked; }, [asked]);
  useEffect(() => {
    if (!shown || !wanted) return;
    let unsubscribe = () => {};
    let timer: ReturnType<typeof setTimeout> | undefined;
    // Not beside the first screen, which shows none of it.
    const cancelWait = onStartupReady(() => { timer = setTimeout(() => {
      const observer = new QueryObserver<ChatFolderFacts>(client, {
        queryKey: ["chat-folder", wanted],
        // Going back to a chat shows its last answer while it is read again; the two readers of a composer share one.
        staleTime: SETTLE_MS,
        queryFn: ({ signal }) => jsonFetch<ChatFolderFacts>(`/api/chat-folder?${wanted.split("\n")[0]}`, { signal, cache: "no-store" }),
      });
      const take = (answer: { data?: ChatFolderFacts; status: string }) => {
        const facts = factsOf(answer);
        if (facts) setRead((held) => (wants.current || held?.of === wanted || bringsAnything(facts) ? { of: wanted, facts } : held));
      };
      unsubscribe = observer.subscribe(take);
      take(observer.getCurrentResult());
    }, SETTLE_MS); });
    return () => { cancelWait(); clearTimeout(timer); unsubscribe(); };
  }, [client, shown, wanted]);
  // An answer that brought nothing was not drawn, and is there for the control that is asked for now.
  const facts = read && read.of === wanted ? read.facts : asked ? factsOf(client.getQueryState<ChatFolderFacts>(["chat-folder", wanted])) : null;
  return { facts, target, place, chat, engine };
}
