"use client";

/** The knowledge collections this composer's conversation searches, for the options menu and the phone's page.
 *
 *  A conversation the server has stores its choice on the branch at once; a draft keeps it in its composer
 *  settings and sends it with the first message (submit/send-chat-message.ts). Read while `open`. */
import { useCallback, useEffect, useMemo, useRef, useState } from "react";

import { useBoundChat } from "@/components/chat/top-bar/bound-chat";
import { conversationAgentId } from "@/lib/agents/settle-agent-invocation";
import { showToast } from "@/lib/format-utils/toast";
import { useChatFilesHere } from "@/lib/files/files-here";
import { useTranslation } from "@/lib/i18n";
import {
  KNOWLEDGE_TOPIC, chooseCollections, readUse, type CollectionChoice, type CollectionUse,
} from "@/lib/knowledge/conversation-use";
import { LOCAL_ID } from "@/lib/machines/machine-form";
import { withoutHostTools } from "@/lib/models/harnesses";
import { useChanged } from "@/lib/net/ws/changes";
import { useSessionStore } from "@/lib/session-store";
import { useSessionScope } from "@/lib/session-store/session-scope";

export function useKnowledgeChoice(open: boolean) {
  const { text } = useTranslation();
  const { sessionId, chatKey } = useBoundChat();
  const persisted = useSessionStore((s) => !!(sessionId && s.conversations[sessionId]));
  const project = useSessionStore((s) => (chatKey ? s.pendingProjectsByChat[chatKey] ?? "" : ""));
  const agent = useSessionStore((s) => conversationAgentId(s, sessionId, chatKey) ?? "");
  const branch = useSessionScope((s) => s.settings?.active_branch_id ?? "");
  const kept = useSessionScope((s) => s.settings?.knowledge);
  const patchSettings = useSessionScope((s) => s.patchSettings);
  const stored = persisted ? sessionId ?? "" : "";
  const [use, setUse] = useState<CollectionUse | null>(null);
  const [failed, setFailed] = useState(false);
  const machine = useSessionStore((s) => (sessionId && s.conversations[sessionId]?.machine_id) || "");
  const filesHere = useChatFilesHere(sessionId);
  /** Whether the conversation can search collections with this agent ("" for OpenProgram's own). Not where another
   *  computer's OpenProgram keeps it, nor with an outside agent that runs on another machine or takes no tools. */
  const available = useCallback((harness: string | null | undefined) =>
    filesHere && !(harness && ((machine && machine !== LOCAL_ID) || withoutHostTools(harness))), [filesHere, machine]);

  // Only the answer to the last question counts: not one for the branch left, nor one sent before a change.
  const asked = useRef(0);
  const read = useCallback(() => {
    const mine = ++asked.current;
    return readUse({ session: stored, branch: stored ? branch : "", agent, project: stored ? "" : project }).then(
      (answer) => {
        if (mine !== asked.current) return;
        setUse(answer);
        setFailed(false);
        if (stored) patchSettings({ knowledge: answer.choice });
      },
      (error) => {
        console.warn("[knowledge] the conversation's collections could not be read", error);
        if (mine === asked.current) setFailed(true);
      },
    );
  }, [stored, branch, agent, project, patchSettings]);
  useEffect(() => { if (open) void read(); }, [open, read]);
  // Closed, only a choice made elsewhere matters (`/knowledge use`, another window); it names the conversation.
  useChanged(KNOWLEDGE_TOPIC, () => (open || stored ? read() : undefined), open ? null : [stored]);

  const choice = kept ?? null;
  const collections: CollectionChoice[] = useMemo(() => use?.collections ?? [], [use]);
  // One that was removed is no longer searched, though the choice still names it.
  const used = useMemo(() => {
    const wanted = new Set(choice ?? use?.default ?? []);
    return collections.filter((item) => wanted.has(item.id));
  }, [choice, use, collections]);

  const choose = useCallback((next: string[] | null) => {
    const before = choice;
    patchSettings({ knowledge: next });
    if (!stored) return;
    asked.current += 1;
    chooseCollections(stored, branch, next).then(
      (answer) => patchSettings({ knowledge: answer.choice }),
      (error) => {
        patchSettings({ knowledge: before });
        void import("@/lib/knowledge/collections").then(({ refusalText }) => showToast(refusalText(error, text), { tone: "error" }));
      },
    );
  }, [stored, branch, choice, patchSettings, text]);
  const toggle = useCallback((id: string) => {
    const now = used.map((item) => item.id);
    choose(now.includes(id) ? now.filter((item) => item !== id) : [...now, id]);
  }, [used, choose]);

  return { ready: use !== null, failed: failed && use === null, available, collections, used, choice, choose, toggle };
}
